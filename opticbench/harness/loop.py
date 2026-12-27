"""Pluggable ReAct Agent Loop running on top of `HarnessKernel`, `SkillManager`, and `SessionStore`."""

from __future__ import annotations

import inspect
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
from .checkpointer import StepCheckpointer
from .doom_loop import DoomLoopDetector, state_revision
from .compaction import deterministic_state, estimate_tokens, infer_context_window, is_context_overflow
from .context_builder import ContextBuilder, summarize_tool_payload_on_write
from .telemetry import RunTelemetry, StepTelemetry
from .kernel import SNAPSHOT_READ_ACTIONS, HarnessKernel, denial
from .subagent import run_child
from .model_adapter import valid_call_identities, OpenAICompatibleAdapter, diagnose_http_error, is_local_host, normalize_chat_endpoint, vision_unsupported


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
        raw_err = str(res.get("error") or res.get("stderr") or "").strip()
        if not raw_err and isinstance(res.get("failures"), list) and res["failures"]:
            raw_err = "; ".join(str(x) for x in res["failures"][:3])
        if not raw_err:
            raw_err = str(
                res.get("unresolved_objections")
                or (res.get("verdict") or {}).get("review")
                or ""
            ).strip()
        raw_err = raw_err or "未知错误"
        first_line = next((ln.strip() for ln in raw_err.splitlines() if ln.strip()), "未知错误")
        return f"失败：{first_line[:160]}"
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
    if tool_name == "run_chromatic_analysis":
        rng = res.get("range_nm") or []
        nw = res.get("num_waves", 0)
        return f"色差分析 {rng[0]:g}-{rng[1]:g}nm ({nw}点)" if len(rng) == 2 else f"色差分析完成 ({nw}点)"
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
        summarizer=None,
    ):
        self.kernel = kernel
        self.adapter = model_adapter or OpenAICompatibleAdapter()
        self.max_steps = max_steps
        self.summarizer = summarizer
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

    def run_turn(self, req: AiChatRequest, on_event=None, *, stream_model=True, session_label="") -> dict[str, Any]:
        projects = getattr(self.kernel.services, "project_store", None)
        if projects is None:
            return self._run_turn(req, req.project_id, None, on_event, stream_model, session_label)
        with projects.turn_scope(req.project_id) as pid:
            return self._run_turn(req, pid, projects, on_event, stream_model, session_label)

    def _run_turn(self, req: AiChatRequest, pid: str | None, projects: Any, on_event, stream_model, session_label) -> dict[str, Any]:
        run_id = (getattr(req, "run_id", None) or "").strip() or f"airun-{uuid.uuid4().hex[:10]}"
        cancel_event = self._register_run(run_id)
        try:
            checkpoint = StepCheckpointer(projects._dir(pid) if projects and pid else None, run_id)
        except Exception:
            self._update_run(run_id, status="error", phase="error")
            raise
        try:
            output = self._drive(req, pid, projects, on_event, stream_model, session_label, cancel_event, checkpoint)
        except BaseException:
            self._update_run(run_id, status="error", phase="error")
            checkpoint.save("cancelled" if cancel_event.is_set() else "error")
            raise
        checkpoint.save("cancelled" if cancel_event.is_set() else "error" if output.get("error") else "completed")
        return output

    def _drive(self, req, pid, projects, on_event, stream_model, session_label, cancel_event, checkpoint):
        content, attachments = _user_content(req, projects, pid)
        replay = projects.get_chat_transcript(pid, limit=0) if projects else None
        services = self.kernel.services
        run_id = checkpoint.run_id
        vision_notice = ""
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
            research_mode=req.research_mode, research_phase="phase_a" if req.research_mode else "general",
            phase="phase_a" if req.research_mode else "general",
            allow_auto_apply=req.allow_auto_apply and not req.research_mode,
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

        def _bind_http_client(cli: Any) -> None:
            with self._runs_lock:
                rr = self._runs.get(run_id)
                if rr is not None:
                    rr["active_http_client"] = cli

        compacted = None
        window = infer_context_window(req.model, req.context_window_tokens,
                                      discovered=getattr(req, "model_context_window", 0) or None)
        threshold = int(window * req.compact_trigger_ratio)
        spool = projects.spool(pid) if projects else None
        bootstrap = req.history
        summary_limit = 8000
        builder = ContextBuilder(content)
        flight = builder.flight
        detector = DoomLoopDetector()
        refs, spools, failures = set(), set(), {}
        checkpoint.flight = flight
        checkpoint.state = partial(deterministic_state, ctx, checkpoint, refs, spools, failures)
        if checkpoint.uncertain:
            flight.append(dict(role="user", content="[宿主恢复保护] 未确认写入，禁止重放，请先核对台账：" +
                               json.dumps(checkpoint.uncertain, ensure_ascii=False)))
        checkpoint.save()

        incomplete = False

        def guarded_tool(call_id, name, args):
            tool = self.kernel.get_tool(name)
            writing = tool and not tool.for_args(args).read_only
            if writing:
                target = tool.alias_target or name
                if incomplete:
                    return denial("incomplete_response", "截断后禁止自动重试写入")
                if checkpoint.is_uncertain(call_id, target, args):
                    return denial("uncertain_write", "上次写入结果不明，禁止自动重放，请核对台账")
                checkpoint.before_write(call_id, target, args)
            result = self.kernel.execute_tool(name, args, ctx)
            if writing and result.get("outcome", "committed" if result.get("ok") else "unknown") in (
                    "committed", "not_applied"):
                checkpoint.complete(call_id)
            return result

        def offline_tool(name, args):
            checkpoint.step += 1
            return guarded_tool(f"offline_{checkpoint.step}", name, args)

        run_telemetry = RunTelemetry()
        current = None

        accounting_lock = threading.Lock()

        def account(metrics, source):
            with accounting_lock:
                run_telemetry.add(metrics)
                payload = dict(metrics.to_dict(), step=run_telemetry.steps, **source)
            emit("telemetry_step", payload)

        if has_endpoint:
            ctx.delegate = partial(run_child, self.kernel, self.adapter, ctx, dict(
                endpoint=endpoint, headers=headers, model=req.model.strip(),
                reasoning_effort=req.reasoning_effort, temperature=0.2), on_step=account)

        def flush_step():
            nonlocal current
            if current is not None:
                account(current, {})
                current = None

        def prompt(system):
            return builder.messages(system, replay, bootstrap, summary_limit)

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
            stats = builder.compact(checkpoint.state(), keep_recent_units=1 if emergency else 2,
                                    summarizer=self.summarizer)
            if stats:
                emit("in_turn_compacted", dict(stats, emergency=emergency))
                emit("compacted", {**(compacted or {}), **stats, "emergency": emergency})
            elif emergency or turns or req.history:
                emit("compacted", {**(compacted or {}), "emergency": emergency})

        def record(kind, payload):
            if kind == "tool_call":
                if current is None:
                    run_telemetry.tool_calls += 1
                tool = self.kernel.get_tool(payload["tool"])
                emit("tool_start", {"step": payload["step"], "tool": payload["tool"],
                                    "tool_call_id": payload.get("tool_call_id"),
                                    "label": tool.label if tool else payload["tool"]})
            elif kind == "tool_result":
                if current is None:
                    run_telemetry.tool_errors += int(not payload.get("ok"))
                emit("tool_result", payload)
            if self.kernel.session_store:
                self.kernel.session_store.append(session_id, kind, payload)
            if projects:
                projects.append_session_event(pid, kind, {**payload, "run_id": run_id})

        def finish(output):
            flush_step()
            output["telemetry"] = run_telemetry.to_dict()
            if self.kernel.session_store:
                self.kernel.session_store.append(session_id, "run_telemetry",
                                                 dict(output["telemetry"], run_id=run_id))
            emit("run_telemetry", output["telemetry"].copy())
            if vision_notice:
                output["reply"] = vision_notice + "\n\n" + output["reply"]
            output.update(run_id=run_id, project_id=pid, compacted=compacted)
            if projects:
                changed = ctx.spec != req.spec or "bench_spec" in ctx.ui_sync
                patch = {}
                if changed and ctx.allow_auto_apply:
                    patch["bench_spec"] = ctx.spec.model_dump(mode="json")
                if not req.research_mode and (not changed or ctx.allow_auto_apply):
                    for key in ("last_analysis", "last_zemax_core", "last_fast_rail"):
                        if changed or getattr(ctx, key) is not None:
                            patch[key] = getattr(ctx, key)
                    if ctx.ui_sync.get("zemax_huygens") and not (ctx.ui_sync.get("bench_preview_only") or ctx.ui_sync["zemax_huygens"].get("preview_only")):
                        patch["last_zemax_huygens"] = ctx.ui_sync["zemax_huygens"]
                    if ctx.ui_sync.get("zemax_pop_result") and not (ctx.ui_sync.get("bench_preview_only") or ctx.ui_sync["zemax_pop_result"].get("preview_only")):
                        patch["last_zemax_pop"] = ctx.ui_sync["zemax_pop_result"]
                    if ctx.ui_sync.get("scheme_comparison"):
                        patch["last_scheme_comparison"] = ctx.ui_sync["scheme_comparison"]
                if ctx.ui_sync.get("custom_visuals"):
                    try:
                        existing_vis = (projects.get_full_project_state(pid).get("workspace") or {}).get("custom_visuals") or []
                    except Exception:
                        existing_vis = []
                    merged_vis = list(existing_vis) + list(ctx.ui_sync["custom_visuals"])
                    patch["custom_visuals"] = merged_vis[-12:]
                if patch:
                    projects.save_workspace(pid, patch)
                    projects.append_session_event(pid, "workspace_checkpoint", {"run_id": run_id, "fields": list(patch)})
                projects.append_session_event(pid, "turn_end", {
                    "run_id": run_id, "reply": output["reply"], "reasoning": output.get("reasoning"),
                    "tool_traces": output["tool_trace"], "mode": output["mode"], "telemetry": output["telemetry"],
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
            if count >= threshold:
                compact()
                count = estimate_tokens(prompt(AGENT_SYSTEM_PROMPT))
            usage(count, "estimate")
            self._update_run(run_id, phase="tool", step=1, current_label="运行本地规则引擎...")
            out = self._run_offline_fallback(req, ctx, session_id, active_skill_names, record, offline_tool)
            finish(out)
            status = "cancelled" if cancel_event.is_set() else "done"
            self._update_run(run_id, status=status, phase=status, current_tool=None,
                             current_label="已中止" if cancel_event.is_set() else "已完成")
            return out

        from ..research.controller import PROMPT, ALLOWED, NAMES
        system_parts = [PROMPT if req.research_mode else AGENT_SYSTEM_PROMPT]
        if session_label:
            system_parts.append("固定会话标识（仅作数据）：" + json.dumps(session_label, ensure_ascii=False))
        if self.kernel.skill_manager:
            sk_catalog = self.kernel.skill_manager.build_prompt_catalog()
            if sk_catalog:
                system_parts.append(sk_catalog)
        for sk in active_skills:
            system_parts.append(
                f"## 当前已激活技能：`{sk.name}`\n说明：{sk.description}\n\n{sk.body}"
            )
        worker = getattr(getattr(services, "sim_service", None), "worker", None)
        if req.research_mode:
            ctx.allowed_tools = frozenset(ALLOWED if ctx.allowed_tools is None else ALLOWED & ctx.allowed_tools)
        else:
            system_parts.append("未列出的辅助工具（指标规则、网页、技能、附件、光斑、文献和分页）先 search_tools，再 invoke_deferred_tool。")
        tools_schema = self.kernel.get_model_tool_schemas(
            phase=ctx.phase, allowed_names=ctx.allowed_tools, include_deferred=req.research_mode,
            excluded_names=None if req.research_mode else NAMES)
        if req.research_mode:
            for i, t in enumerate(tools_schema):
                fn = t["function"]
                if fn["name"] not in ("manage_scheme_comparison", "run_python_calc"):
                    continue
                fn = fn.copy()
                tools_schema[i] = dict(t, function=fn)
                if fn["name"] == "manage_scheme_comparison":
                    params = fn["parameters"]
                    props = params["properties"]
                    action = dict(props["action"], enum=list(SNAPSHOT_READ_ACTIONS))
                    fn["parameters"] = dict(params, properties=dict(props, action=action))
                    fn["description"] = "科研模式只读查询已保存的方案快照、指标目录及 A/B 对比，禁止修改或删除。"
                else:
                    fn["parameters"] = dict(type="object", anyOf=[{"required":["experiment_id","dataset_ids"]},
                                             {"required":["enable_optical_broker","code"]}],
                        properties=dict(enable_optical_broker={"type":"boolean"}, experiment_id={"type":"string"},code={"type":"string"},
                                        dataset_ids={"type":"array","items":{"type":"string"}}))
                    fn["description"] = "按 DATA 运行冻结测法；A 阶段 enable_optical_broker 可用 get_parameter_space、trace_fast、trace_fast_batch、emit_candidate 探索。"
        system = "\n\n".join(system_parts)
        schema_tokens = estimate_tokens(tools_schema)
        calibration = 0

        def request_completion(messages):
            nonlocal requests
            requests += 1
            options = dict(endpoint=endpoint, headers=headers, model=req.model.strip(), messages=messages,
                           tools=tools_schema, tool_choice="none" if is_final_step else "auto",
                           reasoning_effort=req.reasoning_effort, temperature=0.2, timeout=95.0,
                           on_client_ready=_bind_http_client)
            stream = stream_model and on_event and hasattr(self.adapter, "stream_chat_completion")
            method = self.adapter.stream_chat_completion if stream else self.adapter.chat_completion
            if "cancel_event" in inspect.signature(method).parameters:
                options["cancel_event"] = cancel_event
            try:
                if stream:
                    options["on_event"] = emit
                return method(**options)
            except Exception as exc:
                requests += getattr(exc, "http_attempts", 1) - 1
                raise

        def call_model(messages):
            nonlocal vision_notice
            try:
                return request_completion(messages)
            except Exception as exc:
                if getattr(exc, "emitted_any", False) or not isinstance(flight[0]["content"], list) or not vision_unsupported(exc):
                    raise
                vision_notice = "⚠ 当前模型不支持图片输入，已仅发送文字和附件描述，未分析图片内容。"
                emit("tool_progress", {"message": vision_notice, "pct": 0})
                flight[0] = {"role": "user", "content": flight[0]["content"][0]["text"] + "\n" + vision_notice}
                return request_completion(prompt(system))

        def execute(call, parallel=False):
            call_id, name, args, tool = call
            t0 = time.perf_counter()
            if args is None:
                return denial("invalid_arguments", "工具参数必须是 JSON 对象"), 0, ctx
            if (req.research_mode and name == "manage_scheme_comparison"
                    and args.get("action") not in SNAPSHOT_READ_ACTIONS):
                return denial("tool_not_allowed", "科研模式仅允许只读查询方案快照，禁止修改或删除"), 0, ctx
            if req.research_mode and ctx.research_phase == "phase_b" and name not in ALLOWED:
                return denial("phase_denied", "Frozen research domain"), 0, ctx
            if req.research_mode and (name not in ALLOWED or (name=="run_python_calc" and "dataset_ids" not in args
                                                               and not args.get("enable_optical_broker"))):
                return denial("tool_not_allowed", "科研模式禁止此调用"), 0, ctx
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
                    res = guarded_tool(call_id, name, args)
            return res, int((time.perf_counter() - t0) * 1000), local

        def dispatch(calls, step_no):
            # A write is a barrier on both sides. Only the coordinator records
            # events and appends results; map yields in input, not finish, order.
            batches = []
            readers = []
            for call in calls:
                fn = call.get("function") or {}
                name = str(fn.get("name") or "")
                raw = fn.get("arguments", "{}")
                try:
                    args = json.loads(raw) if isinstance(raw, str) else raw
                    if not isinstance(args, dict):
                        args = None
                except ValueError:
                    args = None
                tool = self.kernel.get_tool(name)
                if not tool or args is None:
                    current.schema_errors += 1
                item = (call["id"], name, args, tool)
                if tool and args is not None and tool.for_args(args).read_only:
                    if any(r[1:3] == item[1:3] for r in readers):
                        readers = []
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
                revision = state_revision(ctx, live_sync_rev)
                keys = [detector.key(name, args, revision) for _, name, args, _ in batch]
                blocked = [detector.blocked(key) for key in keys]
                pending = [item for item, skip in zip(batch, blocked) if not skip]
                if len(batch) > 1:
                    with ThreadPoolExecutor(max_workers=4) as pool:
                        results = pool.map(partial(execute, parallel=True), pending)
                else:
                    results = map(execute, pending)
                for item, key, skip in zip(batch, keys, blocked):
                    if skip:
                        current.doom_loop_triggers += 1
                        emit("doom_loop_detected", dict(step=step_no, tool=item[1], tool_call_id=item[0]))
                        yield item, (dict(ok=False, doom_loop=True,
                                          data=dict(tool=item[1], repeated_calls=3, bench_hash=revision[0]),
                                          error="相同状态下已重复执行三次，无进展",
                                          suggestion="检查错误并改变参数或工作台状态，勿原样重试"), 0, ctx)
                    else:
                        result = next(results)
                        detector.record(key, result[0], state_revision(ctx, live_sync_rev))
                        yield item, result

        tool_traces: list[dict[str, Any]] = []
        reasoning_parts: list[str] = []
        final_reply = ""

        try:
            cancelled = False
            research_redirects = 0
            for step in range(self.max_steps):
                flush_step()
                if cancel_event.is_set():
                    cancelled = True
                    break
                checkpoint.step = step + 1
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
                    requests = 0
                    builder.update(ctx, worker, self.kernel, step=step + 1)
                    messages = prompt(system)
                    estimate = estimate_tokens(messages) + schema_tokens
                    if estimate + max(0, calibration) >= threshold:
                        compact()
                        messages = prompt(system)
                        estimate = estimate_tokens(messages) + schema_tokens
                        calibration = 0
                    usage(max(0, estimate + calibration), "estimate")
                    started = time.perf_counter()
                    try:
                        data = call_model(messages)
                    except Exception as exc:
                        if cancel_event.is_set() or getattr(exc, "emitted_any", False) or not is_context_overflow(exc):
                            raise
                        compact(emergency=True)
                        messages = prompt(system)
                        estimate = estimate_tokens(messages) + schema_tokens
                        calibration = 0
                        usage(estimate, "estimate")
                        data = call_model(messages)
                    current = StepTelemetry.from_response(data, req.model, schema_tokens,
                                                          (time.perf_counter() - started) * 1000)
                    if requests > 1:
                        current.http_attempts += requests - 1
                        elapsed = (time.perf_counter() - started) * 1000
                        current.ttft_ms += max(0, elapsed - current.latency_ms)
                        current.latency_ms = elapsed
                    actual = current.prompt_tokens
                    if actual:
                        usage(actual, "api")
                        calibration = actual - estimate
                        if actual >= threshold:
                            compact()
                            calibration = 0
                except Exception:
                    if requests and current is None:
                        current = StepTelemetry(schema_tokens=schema_tokens,
                            http_attempts=requests,
                            latency_ms=(time.perf_counter() - started) * 1000)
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

                if (choice.get("finish_reason") == "length" or not (tool_calls or content_text)
                        or not valid_call_identities(tool_calls)):
                    # Never dispatch a truncated tool call or label an empty output as success.
                    if not incomplete and not is_final_step:
                        incomplete = True
                        emit("tool_progress", {"message":"模型输出截断或为空，未执行本步，尝试精简重发一次", "pct":0})
                        flight.append({"role":"user","content":"上一步回复截断或为空，该步没有执行任何工具。请简短作答，仅可读取信息，不要重试写入。"})
                        continue
                    final_reply = "模型输出不完整，未执行本步。" + ("研究暂停。" if req.research_mode else "")
                    break
                if not tool_calls or is_final_step:
                    pending = ctx.ui_sync.get("research", {}) if req.research_mode else {}
                    if (not is_final_step and research_redirects < 2 and pending.get("phase") in ("prototype","exploring")
                            and not pending.get("pause_reason") and not pending.get("published")):
                        research_redirects += 1
                        flight.append({"role":"user","content":"科研任务仍处于"+pending["phase"]+"。若非用户要求停止或确需澄清，继续执行："+pending.get("next_action","")+"。无法完成就说明具体缺口，不伪造结果。"})
                        continue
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

                for (tc_id, t_name, t_args, tdef), (res, elapsed_ms, local) in dispatch(tool_calls, step + 1):
                    current.tool_calls += 1
                    current.claims_verified += local.ui_sync.pop("claims_verified", 0)
                    current.tool_errors += int(not res.get("ok"))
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
                        changes = local.ui_sync.pop("knowledge_updated", None)
                        if changes:
                            summary = ctx.ui_sync.setdefault("knowledge_updated", {"scope": changes["scope"], "events": []})
                            summary["events"].extend(changes.get("events", [changes]))
                        vis_items = local.ui_sync.pop("custom_visuals", None)
                        if vis_items:
                            ctx.ui_sync.setdefault("custom_visuals", []).extend(vis_items)
                        ctx.ui_sync.update(local.ui_sync)
                    t_label = tdef.label if tdef else t_name
                    t_plugin = tdef.plugin_id if tdef else "unknown"
                    sync = ctx.ui_sync
                    if (ctx.allow_auto_apply and not cancel_event.is_set()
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
                    if "outcome" in res:
                        trace_item["outcome"] = res["outcome"]
                    record("tool_result", trace_item)
                    tool_traces.append(trace_item)
                    self._append_run_step(run_id, trace_item)

                    # The write acknowledgement belongs to the trace, not the raw artifact.
                    payload = res
                    if res.get("outcome") == "committed":
                        payload = res.copy()
                        payload.pop("outcome")
                    res_json = json.dumps(payload, ensure_ascii=False, default=str)
                    target = (t_args or {}).get("tool_name") if t_name == "invoke_deferred_tool" else t_name
                    res_json = summarize_tool_payload_on_write(target, res_json, spool)
                    tool_message = {"role": "tool", "tool_call_id": tc_id, "name": t_name, "content": res_json}
                    flight.append(tool_message)
                    if res.get("ok"):
                        failures.pop(t_name, None)
                    else:
                        failures[t_name] = t_name + ": " + str(res.get("error") or summary)[:240]
                    for key in ("dataset_id", "artifact_id"):
                        if isinstance(res.get(key), str):
                            refs.add(res[key])
                    for key in ("datasets", "dataset_ids", "artifact_ids"):
                        if not isinstance(res.get(key), (list, dict)):
                            continue
                        for item in res[key]:
                            ref = item.get("dataset_id") or item.get("id") if isinstance(item, dict) else item
                            if isinstance(ref, str):
                                refs.add(ref)
                    if '"spool_id"' in res_json:
                        envelope = json.loads(res_json)
                        for key in ("spool_id", "source_spool_id"):
                            if isinstance(envelope.get(key), str):
                                spools.add(envelope[key])
                    if (tdef and t_args is not None and tdef.for_args(t_args).read_only
                            and not res.get("doom_loop") and tc_id not in checkpoint.uncertain):
                        checkpoint.completed.append(tc_id)
                    checkpoint.save()
                cancelled = cancel_event.is_set()
                if cancelled:
                    break
                if req.research_mode and ctx.ui_sync.get("research",{}).get("pause_reason") in ("paused","blocked","budget_exhausted"):
                    final_reply = "研究已暂停，已保存台账："+str(ctx.ui_sync["research"].get("error"))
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
            if (not req.research_mode and not ctx.ui_sync.get("bench_spec") and final_reply
                    and not incomplete and not checkpoint.uncertain and not cancelled):
                prop = extract_json_block(final_reply)
                if (isinstance(prop, dict) and prop.get("elements") and req.allow_auto_apply
                        and (ctx.approval_mode != "auto" or ctx.allowed_tools is not None or ctx.phase != "general")):
                    # Legacy JSON must not bypass a denied tool invocation.
                    if not any(t["tool"] == "build_or_modify_bench" for t in tool_traces):
                        res = guarded_tool("legacy_build", "build_or_modify_bench", prop)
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
            if req.research_mode:
                info = ctx.ui_sync.get("research",{})
                badge = "仅台账内指定主张已复核" if info.get("phase")=="reviewed" else "探索记录 · 未签收"
                clean_reply = f"【科研模式 · {badge}】{info.get('id','')}\n\n" + clean_reply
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
            flush_step()
            fallback = self._run_offline_fallback(req, ctx, session_id, active_skill_names, record, offline_tool)
            fallback["tool_trace"] = fallback["tool_calls"] = tool_traces + fallback["tool_trace"]
            if req.research_mode:
                fallback["reply"] = f"科研模式已暂停：{err_msg}。请检查实验台账后续跑。"
            else:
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
        offline_tool,
    ) -> dict[str, Any]:
        """Rule-based offline fallback that still calls real Harness tools (catalog, web search, build, Zemax)."""
        if req.research_mode:
            return dict(mode="research_paused",reply="科研模式需要可用的模型。已保留实验，不执行离线搭台。",
                        tool_trace=[],tool_calls=[],ui_sync=ctx.ui_sync,cancelled=ctx.cancel_event.is_set(),
                        session_id=session_id,active_skills=active_skill_names,reasoning=None,error="model unavailable")
        msg = req.message.strip()
        msg_l = msg.lower()
        traces: list[dict[str, Any]] = []
        reply_lines: list[str] = []
        denials = []

        def _invoke(tname: str, targs: dict[str, Any]) -> dict[str, Any]:
            tdef = self.kernel.get_tool(tname)
            t0_tool = __import__("time").perf_counter()
            record("tool_call", {"step": len(traces) + 1, "tool": tname, "args": targs})
            res = offline_tool(tname, targs)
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
