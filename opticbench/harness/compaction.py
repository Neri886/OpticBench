"""Prompt accounting, project-local tool paging and offline rolling summaries."""
from __future__ import annotations

import json
import math
from pathlib import Path
import re
from uuid import uuid4

import httpx


def infer_context_window(model_name: str, configured: int | None = None) -> int:
    if configured and configured > 0:
        return configured
    name = (model_name or "").lower()
    if "gemini" in name:
        return 256000
    if re.search(r"gpt-[56]|claude|\bo[34]\b", name):
        return 200000
    return 128000


def estimate_tokens(text_or_messages) -> int:
    if isinstance(text_or_messages, list):
        return sum(4 + estimate_tokens(m) for m in text_or_messages)
    if isinstance(text_or_messages, dict) and isinstance(text_or_messages.get("content"), list):
        return 4 + sum(1024 if isinstance(part, dict) and part.get("type") == "image_url" else estimate_tokens(part)
                       for part in text_or_messages["content"])
    text = text_or_messages if isinstance(text_or_messages, str) else json.dumps(
        text_or_messages, ensure_ascii=False, default=str)
    wide = len(re.findall(r"[^\x00-\x7f]", text)) if not text.isascii() else 0
    return math.ceil(wide / 1.35 + (len(text) - wide) / 3.6)


def is_context_overflow(exc):
    if isinstance(exc, httpx.HTTPStatusError):
        if exc.response.status_code not in (400, 413, 422):
            return False
        text = exc.response.text
    else:
        text = str(exc)
    return any(k in text.lower() for k in (
        "context_length_exceeded", "context_window_exceeded", "maximum context length",
        "too many tokens", "token limit", "prompt is too long", "context window exceeded",
    ))


class ToolSpool:
    def __init__(self, directory):
        self.directory = Path(directory).absolute()
        if self.directory.resolve() != self.directory.absolute():
            raise ValueError("Invalid spool path")

    def preview(self, text, size=4000):
        if len(text) <= size:
            return text
        spool_id = uuid4().hex
        self.directory.mkdir(exist_ok=True, parents=True)
        (self.directory / (spool_id + ".json")).write_text(text, encoding="utf8")
        return json.dumps(dict(_spooled=True, spool_id=spool_id, total_chars=len(text),
                               preview=text[:min(size, 1400)], hint="可用 read_spool 按需读取完整片段"),
                          ensure_ascii=False)

    def fold(self, message):
        text = message["content"]
        if len(text) <= 350:
            return
        data = json.loads(text)
        if isinstance(data, dict) and data.get("_spooled") and data.get("spool_id"):
            data["preview"] = data.get("preview", "")[:350]
            message["content"] = json.dumps(data, ensure_ascii=False)
        else:
            message["content"] = self.preview(text, 350)

    def text(self, spool_id):
        if not re.fullmatch("[0-9a-f]{32}", spool_id):
            raise ValueError("Invalid spool id or range")
        path = self.directory / (spool_id + ".json")
        if not path.is_file() or path.resolve() != path.absolute():
            raise ValueError("未找到该项目的输出")
        return path.read_text(encoding="utf8")

    def read(self, spool_id, offset=0, limit=4000):
        if offset < 0 or not 1 <= limit <= 4000:
            raise ValueError("Invalid spool range")
        text = self.text(spool_id)
        return dict(ok=True, spool_id=spool_id, offset=offset, total_chars=len(text),
                    content=text[offset:offset + limit])


_HEADERS = ["专业光学知识与已确认物理结论", "用户目标与硬约束", "已排查的错误与避坑记录", "当前光路状态与下一步待办"]
_DOMAIN = re.compile(
    r"波长|口径|焦距|透镜|轴锥|实测|选用|标定|RMS|EFFL|Strehl|FWHM|PSF|POP|"
    r"\d\s*(?:nm|mm|[μµu]m|°)|\b[A-Z]{2,}\d{2,}[-\w]*", re.I)
_ERROR = re.compile(r"排查|错误|失败|避免|修正|误差|故障|解决|error|failed|修复", re.I)
_EVIDENCE = re.compile(r"\d|采用|选用|确定|已确认|测得|实测|验证|measured|verified|selected", re.I)
_UNCERTAIN = re.compile(r"[?？]|假设|待验证|可能|未确认|建议|考虑|计划|拟用|能否|是否|could|maybe|propose", re.I)
_SECRET = re.compile(r"密钥|api[_ -]?key|Bearer |sk-[\w-]{12,}", re.I)


def roll_summary(previous, turns, summary_text=None):
    """Merge section by section, reserving space for both old and recent evidence."""
    sections = [[] for _ in _HEADERS]
    section = 0
    for line in previous.splitlines():
        if line.startswith("### ") and line[4:] in _HEADERS:
            section = _HEADERS.index(line[4:])
        elif line.strip():
            sections[section].append(line)
    facts = {}
    if summary_text:
        sections[0].append(summary_text.strip())
    for turn in turns:
        for field in ("tools", "user", "reply"):
            for line in re.split(r"[\n。；]+", turn[field]):
                line = line.strip()
                if not line or _SECRET.search(line):
                    continue
                error = _ERROR.search(line)
                domain = _DOMAIN.search(line)
                evidence = domain and _EVIDENCE.search(line)
                if (error or evidence) and not _UNCERTAIN.search(line):
                    match = error or domain
                    start = max(0, match.start() - 100)
                    fact = line[start:start + 480]
                    facts[fact] = None
                    if not summary_text:
                        sections[2 if error else 0].append(fact)
                elif not summary_text:
                    sections[1 if field == "user" else 3].append(line[:400])
    parts = []
    for name, lines, budget in zip(_HEADERS, sections, (3550, 1550, 1300, 1400)):
        body = "\n".join(dict.fromkeys(lines))
        if len(body) > budget:
            body = body[:budget // 3] + "\n…\n" + body[-(budget * 2 // 3):]
        parts.append(f"### {name}\n{body}")
    return "\n".join(parts)[:8000], list(facts)
