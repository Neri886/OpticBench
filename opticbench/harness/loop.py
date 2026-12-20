"""Pluggable ReAct Agent Loop running on top of `HarnessKernel`, `SkillManager`, and `SessionStore`."""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
from functools import partial
from typing import Any

from ..ai_tools import AGENT_SYSTEM_PROMPT, AgentRunContext, build_bench_spec_from_args
from ..models import AiChatRequest
from .compaction import estimate_tokens, infer_context_window, is_context_overflow
from .kernel import HarnessKernel
from .subagent import run_child
from .model_adapter import OpenAICompatibleAdapter, diagnose_http_error, is_local_host, normalize_chat_endpoint, vision_unsupported


def _user_content(req, projects, pid):
    text, images, metadata = req.message, [], []
    image_bytes = 0
    for aid in dict.fromkeys(req.attachment_ids):
        if projects is None:
            raise ValueError("附件需要项目上下文")
        store = projects.attachments
        item = store.get(pid, aid)
        metadata.append({k: item[k] for k in ("id", "name", "kind", "media_type", "size_bytes")})
        text += f"\n[attachment_id={aid} {item['name']} {item['media_type']} {item['size_bytes']} bytes]"
        if item["kind"] == "image":
            image_bytes += item["size_bytes"]
            if image_bytes > 32 * 1024 * 1024:
                raise ValueError("每轮图片总量不得超过 32 MB")
            images.append({"type": "image_url", "image_url": {"url": store.to_image_data_url(pid, aid)}})
        else:
            text += "\n预览（可用 read_attachment 或 run_python_calc 读取）：\n" + item["preview_text"][:1500]
    return ([{"type": "text", "text": text}, *images] if images else text), metadata


def extract_json_block(text: str) -> dict[str, Any] | None:
    m = re.search(r"```json\s*(\{.*?\})\s*```", text, re.DOTALL | re.IGNORECASE)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except Exception:
        return None


def strip_json_block(text: str) -> str:
    cleaned = re.sub(r"```json\s*\{.*?\}\s*```", "", text, flags=re.DOTALL | re.IGNORECASE)
    # Strip any leaked DeepSeek DSML / XML tool-call markup (full-width or ASCII bars)
    cleaned = re.sub(r"<[｜|]\s*DSML\s*[｜|][^>]*>.*", "", cleaned, flags=re.DOTALL | re.IGNORECASE)
    cleaned = re.sub(r"<(?:tool_call|function_calls|invoke)\b[^>]*>.*?</(?:tool_call|function_calls|invoke)>", "", cleaned, flags=re.DOTALL | re.IGNORECASE)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _summarize_tool_result(tool_name: str, res: dict[str, Any]) -> str:
    if not res.get("ok"):
        return f"失败：{str(res.get('error') or '未知错误')[:120]}"
    if tool_name == "search_catalog":
        return f"本地库找到 {res.get('count', 0)} 个元件"
    if tool_name == "build_or_modify_bench":
        cnt = res.get("element_count")
        if cnt is None:
            b = res.get("bench") or res.get("spec") or {}
            cnt = len(b.get("elements") or [])
        action = "已生成预览" if res.get("applied_to_workbench") is False else "已更新工作台"
        names = "、".join(str(e.get("name", "")) for e in res.get("elements_overview", []))
        return f"{action}（{cnt} 个元件）{names[:260]}"
    if tool_name == "zemax_core_analysis":
        s = res.get("summary") or {}
        effl = s.get("effl_mm", res.get("effl_mm"))
        rms = s.get("rms_spot_um", res.get("rms_spot_um"))
        strehl = s.get("strehl", res.get("strehl"))
        return f"EFFL={effl}mm, RMS={rms}µm, Strehl={strehl}"
    if tool_name == "zemax_run_pop":
        s = res.get("summary") or {}
        fwhm = s.get("min_fwhm_um", res.get("min_fwhm_um"))
        return f"POP 完成（最窄 FWHM={fwhm}µm）" if fwhm is not None else "POP 传播完成"
    if tool_name == "fast_rail_preview":
        return (res.get("diagnostics") or {}).get("status_text") or "极速追迹完成"
    if tool_name == "zemax_run_huygens_psf":
        length = (res.get("axial_summary") or {}).get("bessel_fwhm_length_mm")
        return f"惠更斯 PSF 完成（轴向半高长度 {length:.3g} mm）" if length is not None else "惠更斯 PSF 分析完成"
    if tool_name == "manage_scheme_comparison":
        if res.get("action") == "compare":
            return f"已对比「{res['name_a']}」与「{res['name_b']}」"
        if res.get("action") == "save":
            return f"已保存「{res['snapshot']['name']}」"
        if res.get("action") == "set_metrics":
            return f"已写入「{res['snapshot']['name']}」自定义指标"
        if res.get("action") == "catalog":
            return f"可选对比指标 {len(res.get('metrics', []))} 项"
        return "已删除方案快照" if res.get("action") == "delete" else f"列出 {len(res.get('snapshots', []))} 个方案"
    if tool_name == "run_lensbench_analyze":
        s = res.get("summary") or {}
        effl = s.get("effl_mm", res.get("effl_mm"))
        rms = s.get("rms_spot_um", res.get("rms_spot_um"))
        return f"EFFL={effl}mm, RMS={rms}µm"
    if tool_name == "run_parameter_sweep":
        return f"扫描完成（{res.get('engine_used', '')}, {res.get('ok_points', 0)} 点）"
    if tool_name == "inspect_metric_rules":
        return f"已读取 {res.get('count', 0)} 条指标计算规则"
    if tool_name == "create_and_load_metric_pack":
        return f"已加载专项包「{res.get('pack_name')}」"
    if tool_name == "web_search_optics":
        return f"联网找到 {res.get('count', 0)} 条结果（{res.get('provider')}）"
    if tool_name == "download_and_import_lens":
        item = res.get("item") or {}
        return f"已下载入库 {item.get('vendor', '')} {item.get('part_no', '')}"
    if tool_name == "import_lens_from_datasheet":
        item = res.get("item") or {}
        return f"已按规格书入库 {item.get('vendor', '')} {item.get('part_no', '')}"
    if tool_name == "read_skill":
        return f"已读取技能「{res.get('name')}」"
    if tool_name == "create_skill":
        return f"已创建技能「{res.get('name')}」"
    return str(res.get("message") or "执行成功")[:100]


class AgentLoop:
    """DeepSeek-Harness-style ReAct agent loop backed by `HarnessKernel`."""

    def __init__(
        self,
        kernel: HarnessKernel,
        model_adapter: OpenAICompatibleAdapter | None = None,
        max_steps: int = 30,
    ):
        self.kernel = kernel
        self.adapter = model_adapter or OpenAICompatibleAdapter()
        self.max_steps = max_steps
        self._runs_lock = threading.Lock()
        self._runs: dict[str, dict[str, Any]] = {}

    def _register_run(self, run_id: str) -> threading.Event:
        ev = threading.Event()
        now = time.time()
        with self._runs_lock:
            if self._runs.get(run_id, {}).get("status") == "running":
                raise ValueError("run_id already active")
            # Keep bounded history of recent runs
            if len(self._runs) > 24:
                finished = [
                    (k, v.get("started_at", 0.0))
                    for k, v in self._runs.items()
                    if v.get("status") != "running"
                ]
                finished.sort(key=lambda x: x[1])
                for k, _ in finished[: max(0, len(self._runs) - 16)]:
                    self._runs.pop(k, None)
            self._runs[run_id] = {
                "run_id": run_id,
                "status": "running",
                "phase": "starting",
                "step": 0,
                "max_steps": self.max_steps,
                "current_tool": None,
                "current_label": "正在准备上下文...",
                "sub_progress": "",
                "sub_progress_pct": None,
                "live_sync_rev": 0,
                "live_bench_spec": None,
                "live_fast_rail": None,
                "steps_done": [],
                "started_at": now,
                "updated_at": now,
                "cancel_event": ev,
                "active_http_client": None,
                "pending_approval": None,
            }
        return ev

    def _update_run(self, run_id: str, **fields: Any) -> None:
        with self._runs_lock:
            r = self._runs.get(run_id)
            if r is not None:
                if "phase" in fields or r["cancel_event"].is_set():
                    fields.update(sub_progress="", sub_progress_pct=None)
                r.update(fields)
                r["updated_at"] = time.time()

    def _append_run_step(self, run_id: str, entry: dict[str, Any]) -> None:
        with self._runs_lock:
            r = self._runs.get(run_id)
            if r is not None:
                r["steps_done"] = list(r.get("steps_done") or [])[-11:] + [entry]
                r["updated_at"] = time.time()

    def get_run_status(self, run_id: str) -> dict[str, Any]:
        with self._runs_lock:
            r = self._runs.get(run_id)
            if r is None:
                return {"found": False, "run_id": run_id, "status": "unknown"}
            out = {k: v for k, v in r.items() if k not in ("cancel_event", "active_http_client")}
            out["found"] = True
            out["elapsed_s"] = round(max(0.0, time.time() - float(r.get("started_at", time.time()))), 1)
            return out

    def cancel_run(self, run_id: str) -> dict[str, Any]:
        active_client = None
        already_finished = False
        with self._runs_lock:
            r = self._runs.get(run_id)
            if r is None:
                return {"ok": False, "found": False, "run_id": run_id}
            # Completed/already-cancelled runs MUST be a strict no-op (never affect other jobs!)
            if r.get("status") != "running":
                already_finished = True
            else:
                ev = r.get("cancel_event")
                if isinstance(ev, threading.Event):
                    ev.set()
                active_client = r.get("active_http_client")
                r.update(phase="cancelling", sub_progress="", sub_progress_pct=None)
                r["current_label"] = "正在停止本轮任务..."
                r["updated_at"] = time.time()

        if already_finished:
            return {"ok": True, "already_finished": True, **self.get_run_status(run_id)}

        # Abort only the HTTP transport owned by this run_id (if currently awaiting LLM response)
        if active_client is not None:
            try:
                active_client.close()
            except Exception:
                pass

        # Abort LensBench subprocess ONLY if the active RPC is owned by this exact run_id
        try:
            worker = getattr(getattr(self.kernel.services, "sim_service", None), "worker", None)
            if worker is not None and hasattr(worker, "abort_inflight"):
                worker.abort_inflight(owner_id=run_id)
        except Exception:
            pass
        return {"ok": True, **self.get_run_status(run_id)}

    def run_turn(self, req: AiChatRequest, on_event=None, *, stream_model=True) -> dict[str, Any]:
        projects = getattr(self.kernel.services, "project_store", None)
        if projects is None:
            return self._run_turn(req, req.project_id, None, on_event, stream_model)
        with projects.turn_scope(req.project_id) as pid:
            return self._run_turn(req, pid, projects, on_event, stream_model)

    def _run_turn(self, req: AiChatRequest, pid: str | None, projects: Any, on_event, stream_model) -> dict[str, Any]:
        services = self.kernel.services
        content, attachments = _user_content(req, projects, pid)
        vision_notice = ""
        replay = projects.get_chat_transcript(pid, limit=0) if projects else None
        run_id = (getattr(req, "run_id", None) or "").strip() or f"airun-{uuid.uuid4().hex[:10]}"
        cancel_event = self._register_run(run_id)
        live_sync_rev = 0

        def emit(kind, payload):
            if kind in ("approval_required", "approval_resolved"):
                pending = payload if kind == "approval_required" else None
                self._update_run(run_id, pending_approval=pending)
            if on_event:
                on_event(kind, payload)

        emit("run_start", {"run_id": run_id, "project_id": pid, "max_steps": self.max_steps})

        def progress(msg, pct):
            self._update_run(run_id, sub_progress=str(msg)[:160], sub_progress_pct=pct)
            emit("tool_progress", {"message": str(msg)[:160], "pct": pct})

        ctx = AgentRunContext(
            spec=req.spec,
            project_id=pid,
            services=services,
            allow_auto_apply=req.allow_auto_apply,
            cancel_event=cancel_event,
            progress_cb=progress,
            event_cb=emit,
            run_id=run_id,
            approval_mode=req.approval_mode or "auto",
        )
        session_id = (
            self.kernel.session_store.normalize_session_id(req.session_id)
            if self.kernel.session_store
            else (req.session_id or "default")
        )
        endpoint = normalize_chat_endpoint(req.api_base or "")
        has_endpoint = bool(endpoint) and bool((req.model or "").strip()) and (
            bool((req.api_key or "").strip()) or is_local_host(endpoint)
        )

        headers = {"Content-Type": "application/json"}
        if (req.api_key or "").strip():
            headers["Authorization"] = f"Bearer {req.api_key.strip()}"

        if has_endpoint:
            ctx.delegate = partial(run_child, self.kernel, self.adapter, ctx, dict(
                endpoint=endpoint, headers=headers, model=req.model.strip(),
                reasoning_effort=req.reasoning_effort, temperature=0.2))

        def _bind_http_client(cli: Any) -> None:
            with self._runs_lock:
                rr = self._runs.get(run_id)
                if rr is not None:
                    rr["active_http_client"] = cli

        compacted = None
        window = infer_context_window(req.model, req.context_window_tokens)
        threshold = int(window * req.compact_trigger_ratio)
        spool = projects.spool(pid) if projects else None
        bootstrap = req.history
        summary_limit = 8000
        tool_messages = []
        flight = [{"role": "user", "content": content}]

        def prompt(system):
            messages = []
            if replay and (replay["recent_turns"] or replay["compaction"]):
                if replay["compaction_summary"]:
                    system += "\n\n## 本项目历史摘要（仅供参考）\n" + replay["compaction_summary"][:summary_limit]
                for turn in replay["recent_turns"]:
                    messages.append({"role": "user", "content": turn["user"]})
                    traces = "\n[工具执行] " + turn["tools"] if turn["tools"] else ""
                    messages.append({"role": "assistant", "content": turn["reply"] + traces})
            else:
                messages = [{"role": h["role"], "content": h["content"]} for h in bootstrap
                            if h.get("role") in ("user", "assistant") and h.get("content")]
            return [{"role": "system", "content": system}, *messages, *flight]

        def usage(tokens, source):
            emit("context_usage", {"prompt_tokens": tokens, "context_window": window, "source": source})

        def compact(emergency=False):
            nonlocal compacted, replay, bootstrap, summary_limit
            if emergency:
                # Reduce only this run's prompt; keep the full rolling record on disk.
                summary_limit = 2400
            turns = replay["recent_turns"] if replay else []
            keep = min(2 if emergency else 6, max(0, len(turns) - 1))
            while keep and estimate_tokens(turns[-keep:]) > threshold // 2:
                keep -= 1
            if turns:
                compacted = projects.compact_session(pid, keep_recent_turns=keep)
                replay = projects.get_chat_transcript(pid, limit=0)
            elif bootstrap:
                bootstrap = bootstrap[-4:] if len(bootstrap) > 4 else []
            if spool:
                for _, message in tool_messages:
                    spool.fold(message)
            if emergency or turns or tool_messages or req.history:
                emit("compacted", {**(compacted or {}), "emergency": emergency})

        def record(kind, payload):
            if kind == "tool_call":
                tool = self.kernel.get_tool(payload["tool"])
                emit("tool_start", {"step": payload["step"], "tool": payload["tool"],
                                    "tool_call_id": payload.get("tool_call_id"),
                                    "label": tool.label if tool else payload["tool"]})
            elif kind == "tool_result":
                emit("tool_result", payload)
            if self.kernel.session_store:
                self.kernel.session_store.append(session_id, kind, payload)
            if projects:
                projects.append_session_event(pid, kind, {**payload, "run_id": run_id})

        def finish(output):
            if vision_notice:
                output["reply"] = vision_notice + "\n\n" + output["reply"]
            output.update(run_id=run_id, project_id=pid, compacted=compacted)
            if projects:
                changed = ctx.spec != req.spec or "bench_spec" in ctx.ui_sync
                patch = {}
                if changed and ctx.allow_auto_apply:
                    patch["bench_spec"] = ctx.spec.model_dump(mode="json")
                if not changed or ctx.allow_auto_apply:
                    for key in ("last_analysis", "last_zemax_core", "last_fast_rail"):
                        if changed or getattr(ctx, key) is not None:
                            patch[key] = getattr(ctx, key)
                if patch:
                    projects.save_workspace(pid, patch)
                    projects.append_session_event(pid, "workspace_checkpoint", {"run_id": run_id, "fields": list(patch)})
                projects.append_session_event(pid, "turn_end", {
                    "run_id": run_id, "reply": output["reply"], "reasoning": output.get("reasoning"),
                    "tool_traces": output["tool_trace"], "mode": output["mode"],
                })
            self._finish_turn(session_id, output, ctx)

        record("turn_start", {"user_message": req.message, "attachments": attachments, "model": req.model or "",
                              "reasoning_effort": req.reasoning_effort})

        self.kernel.emit(
            "before_turn",
            {"session_id": session_id, "message": req.message, "run_ctx": ctx},
        )

        # Match Skills (explicit `/skill-name` or trigger keywords)
        active_skills = (
            self.kernel.skill_manager.match_skills(req.message)
            if self.kernel.skill_manager
            else []
        )
        active_skill_names = [s.name for s in active_skills]
        for sk in active_skills:
            record("skill_loaded", {"name": sk.name, "triggers": sk.triggers})

        if not has_endpoint:
            count = estimate_tokens(prompt(AGENT_SYSTEM_PROMPT))
            if count > threshold:
                compact()
                count = estimate_tokens(prompt(AGENT_SYSTEM_PROMPT))
            usage(count, "estimate")
            self._update_run(run_id, phase="tool", step=1, current_label="运行本地规则引擎...")
            out = self._run_offline_fallback(req, ctx, session_id, active_skill_names, record)
            finish(out)
            status = "cancelled" if cancel_event.is_set() else "done"
            self._update_run(run_id, status=status, phase=status, current_tool=None,
                             current_label="已中止" if cancel_event.is_set() else "已完成")
            return out

        # Build compact bench snapshot
        bench_summary = {"elements": [], "wavelengths_nm": [], "aperture_mm": None}
        if req.spec is not None:
            bench_summary = {
                "title": req.spec.title,
                "wavelengths_nm": [round(w * 1000.0, 1) for w in req.spec.source.wavelengths_um],
                "aperture_mm": req.spec.source.aperture_value,
                "chamber_mode": req.spec.image_plane.chamber.mode,
                "auto_focus": req.spec.image_plane.auto_focus,
                "elements": [
                    {
                        "id": e.id,
                        "name": e.name,
                        "kind": e.kind,
                        "spacing_before_mm": e.spacing_before_mm,
                    }
                    for e in req.spec.elements
                ],
            }

        system_parts = [AGENT_SYSTEM_PROMPT]
        if self.kernel.skill_manager:
            sk_catalog = self.kernel.skill_manager.build_prompt_catalog()
            if sk_catalog:
                system_parts.append(sk_catalog)
        for sk in active_skills:
            system_parts.append(
                f"## 当前已激活技能：`{sk.name}`\n说明：{sk.description}\n\n{sk.body}"
            )
        z_enabled = bool(getattr(services.zemax_service, "enabled", True))
        if z_enabled:
            z_line = (
                f"\n当前 Zemax 集成：已开启（连接状态："
                f"{'已连接' if services.zemax_service.status().get('connected') else '未连接，调用 Zemax 工具可自动连接'}）"
            )
        else:
            z_line = (
                "\n当前 Zemax 集成：已关闭（用户未开启或本机未安装 OpticStudio）。"
                "请仅使用 LensBench 引擎与本地/联网光学元件库工具，不要尝试调用任何 Zemax 工具，也不要建议用户切换到 Zemax 面板。"
            )
        worker = getattr(getattr(services, "sim_service", None), "worker", None)
        lb_tripped, lb_reason = (
            worker.is_breaker_open() if (worker is not None and hasattr(worker, "is_breaker_open")) else (False, "")
        )
        lb_line = (
            f"\n当前 LensBench 引擎状态：不可用/已熔断（{lb_reason}）。"
            "请勿调用 run_lensbench_analyze / compare_air_vs_chamber / run_chromatic_analysis / list_and_evaluate_metrics(evaluate_now=True)，请改用 Zemax 工具或直接基于已知数据答复。"
            if lb_tripped
            else "\n当前 LensBench 引擎状态：正常可用（若调用后返回超时或熔断，请立即停止调用其余 LensBench 工具，直接切 Zemax 或收尾总结）。"
        )
        system_parts.append(
            "当前工作台状态摘要："
            + json.dumps(bench_summary, ensure_ascii=False)
            + z_line
            + lb_line
            + f"\n已挂载插件数：{self.kernel.status().get('plugins_loaded', 0)}，可用工具数：{self.kernel.status().get('tools_total', 0)}"
        )

        system = "\n\n".join(system_parts)
        tools_schema = self.kernel.get_openai_tool_schemas()
        schema_tokens = estimate_tokens(tools_schema)
        calibration = 0

        def request_completion(messages):
            options = dict(endpoint=endpoint, headers=headers, model=req.model.strip(), messages=messages,
                           tools=tools_schema, tool_choice="none" if is_final_step else "auto",
                           reasoning_effort=req.reasoning_effort, temperature=0.2, timeout=95.0,
                           on_client_ready=_bind_http_client)
            if stream_model and on_event and hasattr(self.adapter, "stream_chat_completion"):
                return self.adapter.stream_chat_completion(**options, on_event=emit)
            return self.adapter.chat_completion(**options)

        def call_model(messages):
            nonlocal vision_notice
            try:
                return request_completion(messages)
            except Exception as exc:
                if not isinstance(flight[0]["content"], list) or not vision_unsupported(exc):
                    raise
                vision_notice = "⚠ 当前模型不支持图片输入，已仅发送文字和附件描述，未分析图片内容。"
                emit("tool_progress", {"message": vision_notice, "pct": 0})
                flight[0] = {"role": "user", "content": content[0]["text"] + "\n" + vision_notice}
                return request_completion(prompt(system))

        def execute(call, parallel=False):
            _, name, args, tool = call
            t0 = time.perf_counter()
            owner = worker.track_owner(run_id) if hasattr(worker, "track_owner") else nullcontext()
            # Some readers cache previews or emit plan progress. Stage those
            # per call so a faster later answer cannot overwrite an earlier one.
            local = ctx
            with owner:
                if parallel:
                    local = replace(ctx, ui_sync={}, tool_trace=[])
                    if name == "update_plan":
                        local.event_cb = None
                    res = self.kernel.execute_tool(name, args, local, expected=tool, parallel=True)
                else:
                    res = self.kernel.execute_tool(name, args, ctx)
            return res, int((time.perf_counter() - t0) * 1000), local

        def dispatch(calls, step_no):
            # A write is a barrier on both sides. Only the coordinator records
            # events and appends results; map yields in input, not finish, order.
            batches = []
            readers = []
            for i, call in enumerate(calls):
                fn = call.get("function") or {}
                name = str(fn.get("name") or "")
                raw = fn.get("arguments") or "{}"
                try:
                    args = json.loads(raw) if isinstance(raw, str) else raw
                    if not isinstance(args, dict):
                        args = {}
                except ValueError:
                    args = {}
                tool = self.kernel.get_tool(name)
                item = (call.get("id") or f"call_{step_no}_{i}", name, args, tool)
                if tool and tool.for_args(args).read_only:
                    if not readers:
                        batches.append(readers)
                    readers.append(item)
                else:
                    batches.append([item])
                    readers = []
            for batch in batches:
                for call_id, name, args, tool in batch:
                    if cancel_event.is_set():
                        return
                    label = tool.label if tool else name
                    self._update_run(run_id, phase="tool", step=step_no, current_tool=name,
                                     current_label=f"第 {step_no}/{self.max_steps} 步 · 正在执行「{label}」...")
                    record("tool_call", {"step": step_no, "tool": name, "tool_call_id": call_id,
                                         "plugin_id": tool.plugin_id if tool else "unknown", "args": args})
                if len(batch) == 1:
                    yield batch[0], execute(batch[0])
                else:
                    with ThreadPoolExecutor(max_workers=4) as pool:
                        yield from zip(batch, pool.map(partial(execute, parallel=True), batch))

        tool_traces: list[dict[str, Any]] = []
        reasoning_parts: list[str] = []
        final_reply = ""

        try:
            cancelled = False
            for step in range(self.max_steps):
                if cancel_event.is_set():
                    cancelled = True
                    break
                is_final_step = step == self.max_steps - 1
                self._update_run(
                    run_id,
                    phase="thinking",
                    step=step + 1,
                    current_tool=None,
                    current_label=f"第 {step + 1}/{self.max_steps} 步 · 模型思考决策中...",
                )
                if is_final_step:
                    flight.append(
                        {
                            "role": "user",
                            "content": "工具调用已达本轮上限，请不要再调用任何工具，直接用简洁清晰的中文总结已完成的光路搭建、关键实测数值（带单位）与下一步建议。",
                        }
                    )
                self.kernel.emit(
                    "before_model_call",
                    {"session_id": session_id, "step": step + 1, "tool_count": len(tools_schema)},
                )
                try:
                    if spool:
                        for tool_step, message in tool_messages:
                            if tool_step == step - 5:
                                spool.fold(message)
                    messages = prompt(system)
                    estimate = estimate_tokens(messages) + schema_tokens
                    if estimate + calibration > threshold:
                        compact()
                        messages = prompt(system)
                        estimate = estimate_tokens(messages) + schema_tokens
                        calibration = 0
                    usage(max(0, estimate + calibration), "estimate")
                    try:
                        data = call_model(messages)
                    except Exception as exc:
                        if cancel_event.is_set() or not is_context_overflow(exc):
                            raise
                        compact(emergency=True)
                        messages = prompt(system)
                        estimate = estimate_tokens(messages) + schema_tokens
                        calibration = 0
                        usage(estimate, "estimate")
                        data = call_model(messages)
                    actual = (data.get("usage") or {}).get("prompt_tokens")
                    if actual:
                        usage(actual, "api")
                        calibration = actual - estimate
                        if actual > threshold:
                            compact()
                            calibration = 0
                except Exception:
                    if cancel_event.is_set():
                        cancelled = True
                        break
                    raise
                self.kernel.emit(
                    "after_model_call",
                    {"session_id": session_id, "step": step + 1},
                )
                if cancel_event.is_set():
                    cancelled = True
                    break
                choice = (data.get("choices") or [{}])[0]
                msg = choice.get("message") or {}

                step_reasoning = msg.get("reasoning_content") or msg.get("reasoning") or ""
                if isinstance(step_reasoning, list):
                    step_reasoning = "\n".join(str(x) for x in step_reasoning)
                if str(step_reasoning).strip():
                    reasoning_parts.append(str(step_reasoning).strip())

                tool_calls = msg.get("tool_calls") or []
                content_text = (msg.get("content") or "").strip()

                if not tool_calls or is_final_step:
                    final_reply = content_text
                    break

                # Preserve assistant message (including DeepSeek `reasoning_content`)
                assistant_msg: dict[str, Any] = {
                    "role": "assistant",
                    "content": content_text or None,
                    "tool_calls": tool_calls,
                }
                if msg.get("reasoning_content") is not None:
                    assistant_msg["reasoning_content"] = msg.get("reasoning_content")
                flight.append(assistant_msg)

                for (tc_id, t_name, _, tdef), (res, elapsed_ms, local) in dispatch(tool_calls, step + 1):
                    if local is not ctx:
                        ctx.tool_trace.extend(local.tool_trace)
                        if t_name == "update_plan" and res.get("ok"):
                            ctx.plan = local.plan
                            emit("plan_update", {"steps": ctx.plan})
                        if "fast_rail" in local.ui_sync:
                            ctx.last_fast_rail = local.last_fast_rail
                        for assist in local.ui_sync.pop("manual_download_assist", []):
                            entries = ctx.ui_sync.setdefault("manual_download_assist", [])
                            if len(entries) < 3 and assist not in entries:
                                entries.append(assist)
                        ctx.ui_sync.update(local.ui_sync)
                    t_label = tdef.label if tdef else t_name
                    t_plugin = tdef.plugin_id if tdef else "unknown"
                    sync = ctx.ui_sync
                    if (req.allow_auto_apply and not cancel_event.is_set()
                            and res.get("ok") and t_name in ("build_or_modify_bench", "fast_rail_preview",
                                                           "fast_rail_trace", "zemax_run_huygens_psf")
                            and (sync.get("bench_spec") or sync.get("fast_rail"))):
                        live_sync_rev += 1
                        self._update_run(
                            run_id, live_sync_rev=live_sync_rev,
                            live_bench_spec=deepcopy(sync.get("bench_spec")),
                            live_fast_rail=deepcopy(sync.get("fast_rail")),
                        )
                        emit("live_sync", {"live_sync_rev": live_sync_rev,
                                          "live_bench_spec": sync.get("bench_spec"),
                                          "live_fast_rail": sync.get("fast_rail")})
                    summary = _summarize_tool_result(t_name, res)

                    trace_item = {
                        "tool_call_id": tc_id,
                        "step": step + 1,
                        "tool": t_name,
                        "label": t_label,
                        "plugin_id": t_plugin,
                        "ok": bool(res.get("ok")),
                        "brief": summary,
                        "summary": summary,
                        "elapsed_ms": elapsed_ms,
                    }
                    record("tool_result", trace_item)
                    tool_traces.append(trace_item)
                    self._append_run_step(run_id, trace_item)

                    res_json = json.dumps(res, ensure_ascii=False, default=str)
                    if spool and t_name != "read_spool":
                        res_json = spool.preview(res_json)
                    tool_message = {"role": "tool", "tool_call_id": tc_id, "name": t_name, "content": res_json}
                    tool_messages.append((step, tool_message))
                    flight.append(tool_message)
                cancelled = cancel_event.is_set()
                if cancelled:
                    break
            else:
                final_reply = final_reply or "已完成全部工具步骤，请查看工作台与分析面板中的最新结果。"

            if cancelled:
                done_cnt = len(tool_traces)
                final_reply = (
                    f"已按你的要求中止本轮 AI 执行（已完成 {done_cnt} 个工具步骤，已生成的光路与仿真结果均已保留；如模型请求已发出，实际计费以上游服务商为准）。"
                    if done_cnt > 0
                    else "已中止本轮 AI 本地等待（如模型请求已发出，实际计费以上游服务商为准）。"
                )

            # Backward-compatible fallback if model emitted legacy JSON block
            if not ctx.ui_sync.get("bench_spec") and final_reply:
                prop = extract_json_block(final_reply)
                if (isinstance(prop, dict) and prop.get("elements") and req.allow_auto_apply
                        and ctx.approval_mode != "auto"):
                    # Legacy JSON must not bypass a denied tool invocation.
                    if not any(t["tool"] == "build_or_modify_bench" for t in tool_traces):
                        res = self.kernel.execute_tool("build_or_modify_bench", prop, ctx)
                        if not res.get("ok"):
                            final_reply += "\n光路未应用：" + str(res.get("error"))
                        cancelled = cancel_event.is_set()
                elif isinstance(prop, dict) and prop.get("elements"):
                    try:
                        built = build_bench_spec_from_args(prop, ctx.spec, ctx.services.catalog)
                        new_spec_obj = built.pop("validated_obj")
                        ctx.last_proposal = built
                        if req.allow_auto_apply:
                            ctx.replace_spec(new_spec_obj)
                            ctx.ui_sync["bench_spec"] = built["spec"]
                        else:
                            ctx.ui_sync["bench_preview_only"] = True
                        action = "已自动应用" if req.allow_auto_apply else "待确认"
                        tool_traces.append(
                            {
                                "step": len(tool_traces) + 1,
                                "tool": "build_or_modify_bench",
                                "label": "搭台/改光路",
                                "plugin_id": "optical-bench-core",
                                "ok": True,
                                "brief": f"{action}光路方案（{len(new_spec_obj.elements)} 个元件）",
                                "summary": f"{action}光路方案（{len(new_spec_obj.elements)} 个元件）",
                                "elapsed_ms": 0,
                            }
                        )
                    except Exception:
                        pass

            clean_reply = strip_json_block(final_reply)
            if not clean_reply:
                clean_reply = "已通过工具完成操作，请查看左侧工作台与右侧分析结果。"

            out = {
                "mode": "llm_harness",
                "model": (req.model or "").strip(),
                "run_id": run_id,
                "cancelled": cancelled,
                "session_id": session_id,
                "active_skills": active_skill_names,
                "reply": clean_reply,
                "reasoning": "\n\n".join(reasoning_parts) or None,
                "reasoning_effort": req.reasoning_effort,
                "tool_trace": tool_traces,
                "tool_calls": tool_traces,
                "ui_sync": ctx.ui_sync,
                "proposal": ctx.last_proposal,
                "proposed_bench": ctx.ui_sync.get("bench_spec"),
                "candidates": [],
                "suggested_metrics": [],
                "error": None,
            }
        except Exception as exc:
            err_msg = diagnose_http_error(exc, endpoint, (req.model or "").strip())
            self.kernel.emit("on_error", {"stage": "loop", "session_id": session_id, "error": err_msg})
            fallback = self._run_offline_fallback(req, ctx, session_id, active_skill_names, record)
            fallback["tool_trace"] = fallback["tool_calls"] = tool_traces + fallback["tool_trace"]
            fallback["reply"] = f"⚠ 模型调用失败：{err_msg}\n\n已切换本地规则引擎为你处理：\n\n" + fallback["reply"]
            fallback["error"] = err_msg
            finish(fallback)
            self._update_run(run_id, status="error", phase="error", current_tool=None, current_label=f"失败：{err_msg[:80]}")
            return fallback

        finish(out)
        self._update_run(
            run_id,
            status="cancelled" if cancelled else "done",
            phase="cancelled" if cancelled else "done",
            current_tool=None,
            current_label="已中止" if cancelled else "已完成",
        )
        return out

    def _finish_turn(self, session_id: str, out: dict[str, Any], ctx: AgentRunContext) -> None:
        if self.kernel.session_store:
            self.kernel.session_store.append(
                session_id,
                "turn_end",
                {
                    "mode": out.get("mode"),
                    "tool_count": len(out.get("tool_calls") or []),
                    "active_skills": out.get("active_skills") or [],
                    "reply_preview": str(out.get("reply") or "")[:180],
                },
            )
        self.kernel.emit("after_turn", {"session_id": session_id, "output": out, "run_ctx": ctx})

    def _run_offline_fallback(
        self,
        req: AiChatRequest,
        ctx: AgentRunContext,
        session_id: str,
        active_skill_names: list[str],
        record,
    ) -> dict[str, Any]:
        """Rule-based offline fallback that still calls real Harness tools (catalog, web search, build, Zemax)."""
        msg = req.message.strip()
        msg_l = msg.lower()
        traces: list[dict[str, Any]] = []
        reply_lines: list[str] = []
        denials = []

        def _invoke(tname: str, targs: dict[str, Any]) -> dict[str, Any]:
            tdef = self.kernel.get_tool(tname)
            t0_tool = __import__("time").perf_counter()
            record("tool_call", {"step": len(traces) + 1, "tool": tname, "args": targs})
            res = self.kernel.execute_tool(tname, targs, ctx)
            if res.get("denied"):
                denials.append(res["error"])
            elapsed_ms = int((__import__("time").perf_counter() - t0_tool) * 1000)
            summary = _summarize_tool_result(tname, res)
            traces.append(
                {
                    "step": len(traces) + 1,
                    "tool": tname,
                    "label": tdef.label if tdef else tname,
                    "plugin_id": tdef.plugin_id if tdef else "core",
                    "ok": bool(res.get("ok")),
                    "brief": summary,
                    "summary": summary,
                    "elapsed_ms": elapsed_ms,
                }
            )
            record("tool_result", traces[-1])
            return res

        # 1. Explicit web search / online model download request
        if any(k in msg_l for k in ("联网", "上网", "搜索下载", "网上找", "下载模型", "web search", "http://", "https://")):
            url_m = re.search(r"https?://\S+", msg)
            if url_m:
                res = _invoke("download_and_import_lens", {"url": url_m.group(0).rstrip(".,;)")})
                if res.get("ok"):
                    item = res.get("item") or {}
                    reply_lines.append(f"已在线下载并永久入库：**{item.get('vendor', '')} {item.get('part_no', '')}**。")
                else:
                    reply_lines.append(f"在线导入失败：{res.get('error')}")
            else:
                res = _invoke("web_search_optics", {"query": msg, "max_results": 5})
                if res.get("ok"):
                    reply_lines.append(f"已为你联网搜索光学模型（来源：{res.get('provider')}，共 {res.get('count')} 条）：")
                    for r in (res.get("results") or [])[:4]:
                        reply_lines.append(f"- **{r['title']}** — {r['url']}")
                    reply_lines.append("\n如需下载入库，请直接贴出链接或配置 LLM API 让助手自动追踪下载。")
                else:
                    reply_lines.append(f"联网搜索暂未返回结果：{res.get('errors')}")

        # 2. Axicon / Bessel setup
        elif any(k in msg_l for k in ("锥镜", "axicon", "贝塞尔", "bessel")):
            cat_res = _invoke("search_catalog", {"category": "axicon", "limit": 5})
            items = cat_res.get("items") or []
            if any(k in msg_l for k in ("搭", "建", "放", "添加", "组", "生成", "做")):
                chosen = items[0] if items else None
                elements = [
                    {
                        "source": "catalog",
                        "vendor": chosen["vendor"],
                        "part_no": chosen["part_no"],
                        "spacing_before_mm": 0.0,
                    }
                ] if chosen else [{"source": "axicon_param", "base_angle_deg": 2.0, "diameter_mm": 25.4}]
                _invoke(
                    "build_or_modify_bench",
                    {
                        "mode": "replace",
                        "title": "轴锥镜贝塞尔光束光路",
                        "wavelengths_nm": [532.0],
                        "aperture_mm": 10.0,
                        "auto_focus": False,
                        "image_distance_mm": 80.0,
                        "elements": elements,
                    },
                )
                reply_lines.append(
                    f"已为你直接搭建轴锥镜光路（选用 **{chosen['vendor']} {chosen['part_no']}**，532 nm，入瞳 10 mm）。"
                    if chosen
                    else "已为你搭建 2° 参数化轴锥镜光路。"
                )
                if getattr(ctx.services.zemax_service, "enabled", True):
                    reply_lines.append("- 下一步建议：直接切换「Zemax 深度仿真」运行 POP 轴向 Z-Scan，查看无衍射贝塞尔焦深与主瓣宽度。")
                else:
                    reply_lines.append("- 下一步建议：点击顶部「▶ 运行体检」查看几何光斑与专项指标（如需 POP 物理光学传播，可在顶栏开启 Zemax 开关）。")
            else:
                reply_lines.append(f"本地元件库现有轴锥镜匹配 {len(items)} 款（含 88 款标准/消色差轴锥镜）：")
                for it in items[:4]:
                    glass = it.get("glass") or it.get("glass_summary") or "—"
                    reply_lines.append(f"- **{it.get('vendor', '')} {it.get('part_no', '')}**（口径 Ø{it.get('diameter_mm', '—')} mm，{glass}）")

        # 3. General catalog search or build
        else:
            q_match = re.search(r"(?:f\s*=?\s*|焦距\s*)(\d+(?:\.\d+)?)", msg_l)
            target_efl = float(q_match.group(1)) if q_match else None
            cat = "achromat" if any(k in msg_l for k in ("消色差", "双胶合", "achromat")) else (
                "plano_convex" if any(k in msg_l for k in ("平凸", "聚焦", "透镜")) else None
            )
            cat_res = _invoke("search_catalog", {"category": cat, "target_efl_mm": target_efl, "limit": 5})
            items = cat_res.get("items") or []
            if items and any(k in msg_l for k in ("搭", "建", "放", "添加", "做")):
                chosen = items[0]
                _invoke(
                    "build_or_modify_bench",
                    {
                        "mode": "replace",
                        "title": f"{chosen['part_no']} 聚焦光路",
                        "wavelengths_nm": [532.0],
                        "aperture_mm": min(12.7, float(chosen.get("diameter_mm") or 12.7)),
                        "auto_focus": True,
                        "elements": [{"source": "catalog", "vendor": chosen["vendor"], "part_no": chosen["part_no"]}],
                    },
                )
                reply_lines.append(f"已为你从本地库选取 **{chosen['vendor']} {chosen['part_no']}** 并直接搭建到工作台。")
            else:
                reply_lines.append("当前为本地规则模式（配置右上角 API 后将解锁完整多步推理与全自动工具链）。")
                if items:
                    reply_lines.append("本地元件库推荐候选：")
                    for it in items[:4]:
                        reply_lines.append(f"- **{it['vendor']} {it['part_no']}**（焦距 {it['efl_mm']} mm，口径 Ø{it['diameter_mm']} mm）")

        if denials:
            reply_lines = ["操作未执行：" + "；".join(denials)]
        if ctx.cancel_event.is_set():
            reply_lines = ["已中止本轮 AI 执行。"]
        return {
            "mode": "offline_harness",
            "cancelled": ctx.cancel_event.is_set(),
            "model": None,
            "session_id": session_id,
            "active_skills": active_skill_names,
            "reply": "\n".join(reply_lines),
            "reasoning": None,
            "reasoning_effort": req.reasoning_effort,
            "tool_trace": traces,
            "tool_calls": traces,
            "ui_sync": ctx.ui_sync,
            "proposed_bench": ctx.ui_sync.get("bench"),
            "candidates": [],
            "suggested_metrics": [],
            "error": None,
        }
