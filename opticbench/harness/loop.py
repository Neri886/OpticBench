"""Pluggable ReAct Agent Loop running on top of `HarnessKernel`, `SkillManager`, and `SessionStore`."""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from typing import Any

from ..ai_tools import AgentRunContext, build_bench_spec_from_args
from ..models import AiChatRequest
from .kernel import HarnessKernel
from .model_adapter import OpenAICompatibleAdapter, diagnose_http_error, is_local_host, normalize_chat_endpoint


AGENT_SYSTEM_PROMPT = """你是 OpticBench 智能光学实验室总控助手（基于 Harness 微内核架构）。
你可以通过已挂载插件提供的全部工具，直接操作整个光路工作台、双仿真引擎、指标专项包、网页光学搜索引擎、以及可热加载的 Skills / 插件生态。

## 工作原则（必须严格遵守）
1. **主动调用工具完成任务，不要纸上谈兵**：
   - 搭建/修改光路：先 `search_catalog` 查本地库；如果本地镜头库没有该型号，**主动调用 `web_search_optics` 在网上搜索厂商页面、GitHub 公开 `.zmx`/`.zmf` 链接或 PDF 规格书，再调用 `download_and_import_lens`（或用 `web_fetch_page` 读取页面内嵌 JSON 规格或静态 PDF 规格书后再调用 `import_lens_from_datasheet`）永久入库**；若网页返回动态渲染空壳或反爬且无直链，绝不编造参数，直接给出官方产品页链接指引用户下载 `.zmx` 拖入导入框或粘贴曲率/厚度/材料参数，随后再 `build_or_modify_bench` 真正搭上工作台。
   - 仿真与分析：需要数据就主动调用 `run_lensbench_analyze`、`zemax_core_analysis`、`zemax_run_pop`、`run_parameter_sweep`、`run_chromatic_analysis` 或 `list_and_evaluate_metrics`。若 LensBench 返回授权错误（E-LICENSE），请立即无缝改用 Zemax 工具或带 `engine="zemax"` 的参数扫描完成分析。
   - 指标专项包与规则核验：与用户讨论定稿后，直接调用 `create_and_load_metric_pack` 热加载并立即计算；当用户询问或质疑任意观测指标的计算公式、单位、分波长口径是否准确时，**主动调用 `inspect_metric_rules`** 读取等价 Python 计算规则源码再给出专业核验结论。
   - 技能（Skills）：若某个技能适用于当前任务且尚未自动注入，可调用 `read_skill` 读取标准作业流程；用户希望固化某个工作流时可调用 `create_skill`。
2. **绝不编造参数与结果**：所有型号、曲率、焦距和仿真数值必须来自工具真实返回；无有效数据时坦诚说明并给出下一步操作。
3. **回复极其简洁、说人话、直接给结论**：
   - **禁止**在面向用户的回复中暴露内部代码字段名、英文下划线指标 ID（如 `bessel_geo_chromatic_shift_um`、`rms_spot_um`、`effective_fwhm` 等）、JSON 代码块或函数调用细节；一律翻译成清晰的中文光学名称（如"均方根弥散斑半径""主瓣半高全宽""多波长色移""Strehl 比"）。
   - 控制在 3～6 行要点或简明小表，结构顺序：**做了什么 → 关键实测结论（带单位）→ 1～2 条可执行建议**。
"""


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
        return f"已更新工作台（{cnt} 个元件）"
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
        max_steps: int = 10,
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
                "steps_done": [],
                "started_at": now,
                "updated_at": now,
                "cancel_event": ev,
                "active_http_client": None,
            }
        return ev

    def _update_run(self, run_id: str, **fields: Any) -> None:
        with self._runs_lock:
            r = self._runs.get(run_id)
            if r is not None:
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
                r["phase"] = "cancelling"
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

    def run_turn(self, req: AiChatRequest) -> dict[str, Any]:
        services = self.kernel.services
        run_id = (getattr(req, "run_id", None) or "").strip() or f"airun-{uuid.uuid4().hex[:10]}"
        cancel_event = self._register_run(run_id)
        ctx = AgentRunContext(
            spec=req.spec,
            services=services,
            allow_auto_apply=req.allow_auto_apply,
            cancel_event=cancel_event,
        )
        session_id = (
            self.kernel.session_store.normalize_session_id(req.session_id)
            if self.kernel.session_store
            else (req.session_id or "default")
        )
        if self.kernel.session_store:
            self.kernel.session_store.append(
                session_id,
                "turn_start",
                {
                    "user_message": req.message,
                    "model": req.model or "",
                    "reasoning_effort": req.reasoning_effort,
                },
            )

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
            if self.kernel.session_store:
                self.kernel.session_store.append(
                    session_id, "skill_loaded", {"name": sk.name, "triggers": sk.triggers}
                )

        endpoint = normalize_chat_endpoint(req.api_base or "")
        has_endpoint = bool(endpoint) and bool((req.model or "").strip()) and (
            bool((req.api_key or "").strip()) or is_local_host(endpoint)
        )

        if not has_endpoint:
            self._update_run(run_id, phase="tool", step=1, current_label="运行本地规则引擎...")
            out = self._run_offline_fallback(req, ctx, session_id, active_skill_names)
            out["run_id"] = run_id
            self._finish_turn(session_id, out, ctx)
            self._update_run(run_id, status="done", phase="done", current_tool=None, current_label="已完成")
            return out

        headers = {"Content-Type": "application/json"}
        if (req.api_key or "").strip():
            headers["Authorization"] = f"Bearer {req.api_key.strip()}"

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

        messages: list[dict[str, Any]] = [{"role": "system", "content": "\n\n".join(system_parts)}]

        for h in (req.history or [])[-8:]:
            role = h.get("role")
            content = str(h.get("content") or "").strip()
            if role in ("user", "assistant") and content:
                messages.append({"role": role, "content": content[:2500]})
        messages.append({"role": "user", "content": req.message})

        tools_schema = self.kernel.get_openai_tool_schemas()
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
                    messages.append(
                        {
                            "role": "user",
                            "content": "工具调用已达本轮上限，请不要再调用任何工具，直接用简洁清晰的中文总结已完成的光路搭建、关键实测数值（带单位）与下一步建议。",
                        }
                    )
                self.kernel.emit(
                    "before_model_call",
                    {"session_id": session_id, "step": step + 1, "tool_count": len(tools_schema)},
                )
                def _bind_http_client(cli: Any) -> None:
                    with self._runs_lock:
                        rr = self._runs.get(run_id)
                        if rr is not None:
                            rr["active_http_client"] = cli

                try:
                    data = self.adapter.chat_completion(
                        endpoint=endpoint,
                        headers=headers,
                        model=(req.model or "").strip(),
                        messages=messages,
                        tools=tools_schema,
                        tool_choice="none" if is_final_step else "auto",
                        reasoning_effort=req.reasoning_effort,
                        temperature=0.2,
                        timeout=95.0,
                        on_client_ready=_bind_http_client,
                    )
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

                if not tool_calls:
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
                messages.append(assistant_msg)

                for tc in tool_calls:
                    if cancel_event.is_set():
                        cancelled = True
                        break
                    tc_id = tc.get("id") or f"call_{step}_{len(tool_traces)}"
                    fn = tc.get("function") or {}
                    t_name = str(fn.get("name") or "")
                    raw_args = fn.get("arguments") or "{}"
                    try:
                        t_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                    except Exception:
                        t_args = {}

                    tdef = self.kernel.get_tool(t_name)
                    t_label = tdef.label if tdef else t_name
                    t_plugin = tdef.plugin_id if tdef else "unknown"
                    self._update_run(
                        run_id,
                        phase="tool",
                        step=step + 1,
                        current_tool=t_name,
                        current_label=f"第 {step + 1}/{self.max_steps} 步 · 正在执行「{t_label}」...",
                    )

                    if self.kernel.session_store:
                        self.kernel.session_store.append(
                            session_id,
                            "tool_call",
                            {"step": step + 1, "tool": t_name, "plugin_id": t_plugin, "args": t_args},
                        )

                    t0_tool = time.perf_counter()
                    worker = getattr(getattr(self.kernel.services, "sim_service", None), "worker", None)
                    if worker is not None and hasattr(worker, "track_owner"):
                        with worker.track_owner(run_id):
                            res = self.kernel.execute_tool(t_name, t_args, ctx)
                    else:
                        res = self.kernel.execute_tool(t_name, t_args, ctx)
                    elapsed_ms = int((time.perf_counter() - t0_tool) * 1000)
                    summary = _summarize_tool_result(t_name, res)

                    if self.kernel.session_store:
                        self.kernel.session_store.append(
                            session_id,
                            "tool_result",
                            {"step": step + 1, "tool": t_name, "ok": bool(res.get("ok")), "summary": summary, "elapsed_ms": elapsed_ms},
                        )

                    trace_item = {
                        "step": step + 1,
                        "tool": t_name,
                        "label": t_label,
                        "plugin_id": t_plugin,
                        "ok": bool(res.get("ok")),
                        "brief": summary,
                        "summary": summary,
                        "elapsed_ms": elapsed_ms,
                    }
                    tool_traces.append(trace_item)
                    self._append_run_step(run_id, trace_item)

                    res_json = json.dumps(res, ensure_ascii=False, default=str)
                    if len(res_json) > 7000:
                        res_json = res_json[:7000] + '..."}'
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc_id,
                            "name": t_name,
                            "content": res_json,
                        }
                    )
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
                if isinstance(prop, dict) and prop.get("elements"):
                    try:
                        built = build_bench_spec_from_args(prop, ctx.spec, ctx.services.catalog)
                        new_spec_obj = built.pop("validated_obj")
                        ctx.spec = new_spec_obj
                        ctx.last_proposal = built
                        ctx.ui_sync["bench_spec"] = built["spec"]
                        tool_traces.append(
                            {
                                "step": len(tool_traces) + 1,
                                "tool": "build_or_modify_bench",
                                "label": "搭台/改光路",
                                "plugin_id": "optical-bench-core",
                                "ok": True,
                                "brief": f"已自动应用光路方案（{len(new_spec_obj.elements)} 个元件）",
                                "summary": f"已自动应用光路方案（{len(new_spec_obj.elements)} 个元件）",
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
            self._finish_turn(session_id, out, ctx)
            self._update_run(
                run_id,
                status="cancelled" if cancelled else "done",
                phase="cancelled" if cancelled else "done",
                current_tool=None,
                current_label="已中止" if cancelled else "已完成",
            )
            return out
        except Exception as exc:
            err_msg = diagnose_http_error(exc, endpoint, (req.model or "").strip())
            self.kernel.emit("on_error", {"stage": "loop", "session_id": session_id, "error": err_msg})
            fallback = self._run_offline_fallback(req, ctx, session_id, active_skill_names)
            fallback["run_id"] = run_id
            fallback["reply"] = f"⚠ 模型调用失败：{err_msg}\n\n已切换本地规则引擎为你处理：\n\n" + fallback["reply"]
            fallback["error"] = err_msg
            self._finish_turn(session_id, fallback, ctx)
            self._update_run(run_id, status="error", phase="error", current_tool=None, current_label=f"失败：{err_msg[:80]}")
            return fallback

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
    ) -> dict[str, Any]:
        """Rule-based offline fallback that still calls real Harness tools (catalog, web search, build, Zemax)."""
        msg = req.message.strip()
        msg_l = msg.lower()
        traces: list[dict[str, Any]] = []
        reply_lines: list[str] = []

        def _invoke(tname: str, targs: dict[str, Any]) -> dict[str, Any]:
            tdef = self.kernel.get_tool(tname)
            t0_tool = __import__("time").perf_counter()
            res = self.kernel.execute_tool(tname, targs, ctx)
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

        return {
            "mode": "offline_harness",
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
