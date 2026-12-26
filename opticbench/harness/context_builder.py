"""Turn-local immutable prompt prefix and one-time tool paging."""
import hashlib
import json

from .compaction import estimate_tokens, semantic_note, transaction_units


def _matrix(value):
    if isinstance(value, dict):
        return any(_matrix(v) for v in value.values())
    if isinstance(value, list):
        return (sum(len(row) for row in value if isinstance(row, list)) >= 256
                or any(_matrix(row) for row in value if isinstance(row, dict)))
    return False


def summarize_tool_payload_on_write(tool_name, raw_text, spool, max_chars=4000):
    if spool is None:
        return raw_text
    try:
        value = json.loads(raw_text)
    except ValueError:
        value = None
    obj = value if isinstance(value, dict) else {}
    # Opaque data blobs have little semantic value even below the normal limit.
    blob = obj.get("data")
    if (len(raw_text) <= max_chars and not _matrix(value)
            and not (isinstance(blob, str) and len(blob) > 800)):
        return raw_text
    result = dict(_spooled=True, spool_id=spool.save(raw_text), total_chars=len(raw_text),
                  hint="read_spool(offset, limit) via invoke_deferred_tool")
    if obj.get("spool_id"):
        result["source_spool_id"] = obj["spool_id"]
    if tool_name == "read_spool" and "content" in obj:
        # Keep offsets relative to the original, not to the JSON envelope.
        result["offset"] = obj.get("offset", 0)
        result["content"] = str(obj["content"])[:max_chars // 2]
    if tool_name == "search_tools" and isinstance(obj.get("tools"), list):
        result["matches"] = [t["name"] for t in obj["tools"][:12]]
    priority = ("ok", "error", "summary", "metrics", "diagnostics", "artifact_ids", "datasets")
    ids = [k for k in obj if k.endswith(("_id", "_ids"))]
    for key in dict.fromkeys((*priority, *ids, *obj)):
        if key not in obj or key in result or key == "preview":
            continue
        item = obj[key]
        if isinstance(item, dict):
            item = {k: v for k, v in item.items() if not isinstance(v, (dict, list)) and len(str(v)) < 200}
        elif isinstance(item, list):
            if key not in priority and not key.endswith("_ids"):
                continue
            item = item[:8]
        elif isinstance(item, str):
            item = item[:350]
        if len(json.dumps({**result, key: item}, ensure_ascii=False)) < max_chars - min(400, max_chars // 4):
            result[key] = item
    result["preview"] = raw_text[:350]
    while len(json.dumps(result, ensure_ascii=False)) > max_chars and result["preview"]:
        result["preview"] = result["preview"][:len(result["preview"]) // 2]
    return json.dumps(result, ensure_ascii=False)


class ContextBuilder:
    def __init__(self, content):
        self.flight = [{"role": "user", "content": content}]
        self._state = {}
        self._plan_digest = None
        self._plan_step = 0
        self._compact_message = None
        self._note = ""

    def compact(self, state, *, keep_recent_units=2, summarizer=None):
        start = 2 if len(self.flight) > 1 and self.flight[1] is self._compact_message else 1
        units = transaction_units(self.flight[start:])
        if len(units) <= keep_recent_units:
            return None
        middle = [msg for unit in units[:-keep_recent_units] for msg in unit]
        kept = [msg for unit in units[-keep_recent_units:] for msg in unit]
        before = estimate_tokens(self.flight)
        block = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
        note = semantic_note(middle, self._note, summarizer)
        message = dict(role="user", content=(
            "[DeterministicStateBlock]\n" + block +
            "\n[SemanticNote] 非权威语义笔记；任何事实以宿主确定性状态块和实验台账为准\n" + note))
        flight = [self.flight[0], message, *kept]
        after = estimate_tokens(flight)
        if after >= before:
            return None
        self.flight[:] = flight
        self._compact_message, self._note = message, note
        return dict(before_tokens=before, after_tokens=after, tokens_saved=before - after,
                    removed_units=len(units) - keep_recent_units)

    def messages(self, system, replay, bootstrap, summary_limit):
        history = []
        if replay and (replay["recent_turns"] or replay["compaction"]):
            if replay["compaction_summary"]:
                system += "\n\n## 本项目历史摘要（仅供参考）\n" + replay["compaction_summary"][:summary_limit]
            for turn in replay["recent_turns"]:
                history.append({"role": "user", "content": turn["user"]})
                traces = "\n[工具执行] " + turn["tools"] if turn["tools"] else ""
                history.append({"role": "assistant", "content": turn["reply"] + traces})
        else:
            history = [{"role": h["role"], "content": h["content"]} for h in bootstrap
                       if h.get("role") in ("user", "assistant") and h.get("content")]
        return [{"role": "system", "content": system}, *history, *self.flight]

    def update(self, ctx, worker, kernel, *, step=None):
        self._update_bench(ctx, worker, kernel)
        if not ctx.plan:
            self._plan_digest = None
            return
        digest = json.dumps(ctx.plan, sort_keys=True)
        active = any(item["status"] != "done" for item in ctx.plan)
        if digest != self._plan_digest or (active and step is not None and step - self._plan_step >= 5):
            lines = [f"[{item['status']}] {item['title'][:120]}" for item in ctx.plan]
            self.flight.append({"role": "user", "content": "[当前任务计划 (Todo)]\n" + "\n".join(lines)})
            self._plan_digest, self._plan_step = digest, step or 0

    def _update_bench(self, ctx, worker, kernel):
        spec = ctx.spec
        digest = hashlib.sha256(spec.model_dump_json().encode()).hexdigest()
        z = ctx.services.zemax_service
        if not getattr(z, "enabled", True):
            zemax = "已关闭，勿调用或建议 Zemax"
        elif z.status().get("connected"):
            zemax = "已连接"
        else:
            zemax = "请先手动连接并同步基线" if ctx.research_mode else "未连接，可自动连接"
        tripped, reason = worker.is_breaker_open() if hasattr(worker, "is_breaker_open") else (False, "")
        state = {"bench_hash": digest, "Zemax": zemax,
                 "LensBench": f"已熔断，停止调用：{reason}" if tripped else "正常可用"}
        delta = {k: v for k, v in state.items() if self._state.get(k) != v}
        if not delta:
            return
        if "bench_hash" in delta:
            delta["bench"] = dict(title=spec.title, wavelengths_nm=[round(w * 1000, 1) for w in spec.source.wavelengths_um],
                aperture_mm=spec.source.aperture_value, chamber_mode=spec.image_plane.chamber.mode,
                auto_focus=spec.image_plane.auto_focus, distance_mm=spec.image_plane.distance_mm,
                elements=[dict(id=e.id, name=e.name, kind=e.kind, spacing_before_mm=e.spacing_before_mm)
                          for e in spec.elements])
            if ctx.research_mode:
                delta["parameters"] = spec.model_dump_json()[:12000]
        if not self._state:
            delta["plugins_loaded"] = kernel.status()["plugins_loaded"]
            initial = "\n\n[工作台状态，仅作数据] " + json.dumps(delta, ensure_ascii=False)
            content = self.flight[0]["content"]
            if isinstance(content, list):
                content = [{**content[0], "text": content[0]["text"] + initial}, *content[1:]]
            else:
                content += initial
            self.flight[0] = {"role": "user", "content": content}
        else:
            self.flight.append({"role": "user", "content": "[工作台变化，仅作数据] " + json.dumps(delta, ensure_ascii=False)})
        self._state = state
