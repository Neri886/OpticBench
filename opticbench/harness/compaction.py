"""Prompt accounting, project-local tool paging and offline rolling summaries."""
from __future__ import annotations

import json
import math
import os
import threading
import re
from uuid import uuid4

import httpx

from ..knowledge import resolve_no_links


def extract_model_context_window(entry: dict) -> int | None:
    for path in ("context_length", "context_window", "max_model_len", "max_context_length",
                 "loaded_context_length", "input_token_limit", "max_input_tokens",
                 "top_provider.context_length", "limits.context", "limits.max_context_tokens",
                 "architecture.context_length", "meta.context_length"):
        value = entry
        for key in path.split("."):
            value = value.get(key) if isinstance(value, dict) else None
        if isinstance(value, str) and re.fullmatch(r"[0-9]{1,8}", value.strip()):
            value = int(value)
        if type(value) is int and 1024 <= value <= 10_000_000:
            return value
    return None


# Keep in sync with inferModelContextWindowClient.
_MODEL_WINDOWS = (
    (r"gemini-(?:1\.5|[23])|gpt-4\.1|llama-?4|qwen(?:-long|-?2\.5-1m)", 1_000_000),
    (r"gemini|qwen-?3|kimi-k2\.5|grok-4", 256_000),
    (r"gpt-[56]", 400_000),
    (r"claude|\bo[134]\b", 200_000),
    (r"moonshot-v1-32k", 32_000),
    (r"moonshot-v1-8k", 8_192),
    (r"deepseek|gpt-4o|gpt-4-turbo|qwen|glm-4|kimi|moonshot-v1-128k|grok-3|llama-?3", 128_000),
)


def resolve_context_window_info(model_name: str, configured: int | None = None,
                                discovered: int | None = None) -> dict:
    if configured and configured > 0:
        return dict(context_window=configured, source="manual", source_label="手动设置")
    if discovered and discovered > 0:
        return dict(context_window=discovered, source="api_metadata", source_label="接口返回")
    name = (model_name or "").lower()
    for pattern, window in _MODEL_WINDOWS:
        if re.search(pattern, name):
            return dict(context_window=window, source="model_rule", source_label="按模型识别")
    return dict(context_window=128_000, source="default", source_label="默认兜底")


def infer_context_window(model_name: str, configured: int | None = None, discovered: int | None = None) -> int:
    return resolve_context_window_info(model_name, configured, discovered)["context_window"]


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
        try:
            text = exc.response.text
        except httpx.ResponseNotRead:
            text = str(exc)
    else:
        text = str(exc)
    return any(k in text.lower() for k in (
        "context_length_exceeded", "context_window_exceeded", "maximum context length",
        "too many tokens", "token limit", "prompt is too long", "context window exceeded",
    ))


class ToolSpool:
    _lock = threading.Lock()
    _last_mtime_ns = 0

    def __init__(self, directory, max_files=60):
        self.max_files = max(1, max_files)
        self.directory = resolve_no_links(directory, "Invalid spool path")

    def save(self, text: str) -> str:
        spool_id = uuid4().hex
        self.directory.mkdir(exist_ok=True, parents=True)
        with self._lock:
            target = self.directory / (spool_id + ".json")
            temp = target.with_suffix(".tmp")
            try:
                temp.write_text(text, encoding="utf8")
                temp.replace(target)
            finally:
                temp.unlink(missing_ok=True)
            older = [p for p in self.directory.glob("*.json")
                     if p != target and re.fullmatch("[0-9a-f]{32}", p.stem) and p.is_file()]
            max_existing = max((p.stat().st_mtime_ns for p in older), default=0)
            now_ns = max(target.stat().st_mtime_ns, ToolSpool._last_mtime_ns + 1_000, max_existing + 1_000)
            ToolSpool._last_mtime_ns = now_ns
            os.utime(target, ns=(now_ns, now_ns))
            for path in sorted(older, key=lambda p: p.stat().st_mtime_ns)[:max(0, len(older) + 1 - self.max_files)]:
                path.unlink(missing_ok=True)
        return spool_id

    def preview(self, text, size=4000):
        if len(text) <= size:
            return text
        spool_id = self.save(text)
        return json.dumps(dict(_spooled=True, spool_id=spool_id, total_chars=len(text),
                               preview=text[:min(size, 1400)], hint="可用 read_spool 按需读取完整片段"),
                          ensure_ascii=False)

    def fold(self, message):
        text = message["content"]
        if len(text) <= 350:
            return
        data = json.loads(text)
        if isinstance(data, dict) and data.get("spool_id") and "content_preview" in data:
            message["content"] = json.dumps(dict(_spooled=True, spool_id=data["spool_id"],
                                                  preview=data["content_preview"][:350]), ensure_ascii=False)
        elif isinstance(data, dict) and data.get("_spooled") and data.get("spool_id"):
            data["preview"] = data.get("preview", "")[:350]
            message["content"] = json.dumps(data, ensure_ascii=False)
        else:
            message["content"] = self.preview(text, 350)

    def text(self, spool_id):
        if not re.fullmatch("[0-9a-f]{32}", spool_id):
            raise ValueError("Invalid spool id or range")
        path = self.directory / (spool_id + ".json")
        if not path.is_file() or path.resolve() != path:
            raise ValueError("未找到该项目的输出")
        return path.read_text(encoding="utf8")

    def read(self, spool_id, offset=0, limit=4000):
        if offset < 0 or not 1 <= limit <= 4000:
            raise ValueError(f"Invalid spool range: offset={offset}, limit={limit} (require offset>=0 and 1<=limit<=4000)")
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


def transaction_units(messages):
    """Only compact a fully balanced flight. A malformed tail must never be sliced."""
    units = []
    pending = set()
    for msg in messages:
        if pending:
            if msg["role"] != "tool" or msg.get("tool_call_id") not in pending:
                return []
            pending.remove(msg["tool_call_id"])
            units[-1].append(msg)
        elif msg["role"] == "tool":
            return []
        else:
            units.append([msg])
            calls = msg.get("tool_calls") or []
            pending = {call.get("id") for call in calls}
            if None in pending or len(pending) != len(calls):
                return []
    return [] if pending else units


def semantic_note(middle, previous, summarizer):
    turns = []
    for msg in middle:
        turn = dict(user="", reply="", tools="")
        field = {"assistant": "reply", "tool": "tools"}.get(msg["role"], "user")
        turn[field] = str(msg.get("content") or msg.get("tool_calls") or "")[:1200]
        turns.append(turn)
    fallback = roll_summary(previous, turns)[0]
    if summarizer:
        # Only bounded text crosses the callback boundary, never the live state or tools.
        result = []

        def summarize():
            try:
                text = summarizer(fallback[:6000])
                if isinstance(text, str) and text.strip():
                    result.append(text[:900])
            except Exception:
                pass

        worker = threading.Thread(target=summarize, daemon=True)
        worker.start()
        worker.join(timeout=2)
        if result:
            return result[0]
    return fallback if len(fallback) <= 900 else fallback[:450] + "…" + fallback[-449:]


def deterministic_state(ctx, checkpoint, refs, spools, failures):
    from .doom_loop import state_revision
    info = ctx.ui_sync.get("research") or {}
    pending = info.get("pending") or {}
    pending_id = pending.get("request_id") if isinstance(pending, dict) else str(pending)
    objections = [*failures.values(), info.get("error"), info.get("unresolved_objections")]
    visuals = [v.get("id") or v.get("visual_id") for v in ctx.ui_sync.get("custom_visuals", [])]
    return dict(
        current_phase=info.get("phase") or ctx.phase,
        snapshot_digest=dict(bench=state_revision(ctx, 0)[0], baseline=info.get("baseline"),
                             revision=info.get("revision")),
        completed_operation_ids=checkpoint.completed,
        pending_operation_ids=list(checkpoint.uncertain) + ([pending_id] if pending_id else []),
        uncertain_operation_ids=list(checkpoint.uncertain) + ([pending_id] if pending_id else []),
        active_plan=ctx.plan,
        exposure_ledger_ref=dict(experiment_id=info.get("id"), revision=info.get("revision"),
                                 exposure_id=(info.get("job") or {}).get("request_id")) if info else None,
        unresolved_objections=[x for x in objections if x],
        invalidated_claim_ids=info.get("invalidated_claim_ids", []),
        artifact_refs=sorted(refs.union(filter(None, visuals))), spool_ids=sorted(spools),
    )
