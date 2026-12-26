"""Bounded, transcript-free delegation. No project turn, replay, or offline fallback."""
from __future__ import annotations

import inspect
import json
import threading
import time
import uuid

from ..ai_tools import AgentRunContext
from ..models import BenchSpec
from .compaction import estimate_tokens
from .kernel import denial
from .model_adapter import valid_call_identities
from .telemetry import StepTelemetry

TIMEOUT_S = 120.0
SAFE_TOOLS = {
    "kb_search": "knowledge-base", "read_spool": "knowledge-base",
    "read_attachment": "python-sandbox", "run_python_calc": "python-sandbox",
    "search_catalog": "optical-bench-core", "fast_rail_preview": "optical-bench-core",
    "web_search_optics": "web-catalog-plugin", "web_fetch_page": "web-catalog-plugin",
    "inspect_metric_rules": "metric-packs-plugin",
    "search_literature": "literature-research", "fetch_literature": "literature-research",
    "list_skills": "skill-manager-plugin", "read_skill": "skill-manager-plugin",
}


def delegate_subtask(args, run):
    if run.subagent_depth or not run.delegate:
        return {"ok": False, "error": "子任务不可递归委派，且需要已配置的模型"}
    return run.delegate(role=str(args["role"])[:100], task=str(args["task"]),
                        max_steps=max(1, min(12, int(args.get("max_steps", 8)))),
                        include_bench=bool(args.get("include_bench", True)))


def run_child(kernel, adapter, parent, model_options, *, role, task, max_steps, include_bench, on_step=None):
    start = time.monotonic()
    deadline = start + TIMEOUT_S
    info = {"subagent_id": uuid.uuid4().hex, "role": role}
    emit = parent.event_cb
    emit("subagent_start", {**info, "max_steps": max_steps})
    child = AgentRunContext(
        spec=parent.spec.model_copy(deep=True) if include_bench else BenchSpec(),
        services=parent.services, project_id=parent.project_id, allow_auto_apply=False,
        cancel_event=threading.Event(), subagent_depth=1, run_id=parent.run_id,
        approval_mode=parent.approval_mode, run_approvals=parent.run_approvals,
        approval_lock=parent.approval_lock, event_cb=emit, phase=parent.phase,
        research_phase=parent.research_phase,
    )
    tools = {}
    allowed = parent.allowed_tools
    if parent.research_mode:
        from ..research.controller import ALLOWED
        allowed = ALLOWED if allowed is None else ALLOWED & allowed
    for name, owner in SAFE_TOOLS.items():
        if allowed is not None and name not in allowed:
            continue
        tool = kernel.get_tool(name)
        if (tool and tool.plugin_id == owner and owner not in kernel.get_disabled_plugins()
                and tool.read_only and tool.policy.risk_level == "low" and not tool.hidden_alias
                and parent.phase in tool.allowed_phases
                and "phase_b" not in (parent.phase, parent.research_phase)):
            tools[name] = tool
    child.allowed_tools = frozenset(tools)
    system = "你是只读研究助手。仅使用提供的工具，不可委派。请简明总结结论与证据，不要输出对话记录。"
    if include_bench:
        spec = child.spec
        snapshot = dict(title=spec.title, wavelengths_um=spec.source.wavelengths_um,
                        aperture=spec.source.aperture_value,
                        elements=[(e.name, e.kind, e.spacing_before_mm) for e in spec.elements[:60]])
        system += "\n工作台：" + json.dumps(snapshot, ensure_ascii=False)[:4000]
    messages = [{"role": "system", "content": system},
                {"role": "user", "content": f"角色：{role}\n任务：{task}"}]
    traces = []
    steps = 0
    client = None
    finished = threading.Event()
    result = {}

    def bind(value):
        nonlocal client
        client = value
        if value and child.cancel_event.is_set():
            value.close()

    def react():
        nonlocal steps
        schemas = [t.to_openai_schema() for t in tools.values()]
        schema_tokens = estimate_tokens(schemas)
        current = None
        try:
            options = dict(model_options)
            if "cancel_event" in inspect.signature(adapter.chat_completion).parameters:
                options["cancel_event"] = child.cancel_event
            for steps in range(1, max_steps + 1):
                if child.cancel_event.is_set() or time.monotonic() >= deadline:
                    return
                if current and on_step:
                    on_step(current, info)
                    current = None
                started = time.perf_counter()
                data = adapter.chat_completion(**options, messages=list(messages),
                    tools=schemas,
                    tool_choice="none" if steps == max_steps else "auto",
                    timeout=min(95.0, deadline - time.monotonic()), on_client_ready=bind)
                current = StepTelemetry.from_response(data, model_options.get("model"), schema_tokens,
                                                      (time.perf_counter() - started) * 1000)
                if data["choices"][0].get("finish_reason") == "length":
                    result.update(ok=False, summary="复核输出达到上限，不能签收；可续审")
                    return
                msg = data["choices"][0]["message"]
                calls = msg.get("tool_calls") or []
                if not valid_call_identities(calls):
                    result.update(ok=False, summary="工具调用标识无效")
                    return
                if not calls:
                    summary = str(msg.get("content") or "").strip()[:1600]
                    result.update(ok=bool(summary), summary=summary or "复核返回空答复")
                    return
                if steps == max_steps:
                    return
                messages.append({**msg, "role": "assistant"})
                for call in calls:
                    if child.cancel_event.is_set() or time.monotonic() >= deadline:
                        return
                    fn = call["function"]
                    name = fn["name"]
                    args = fn.get("arguments", "{}")
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except ValueError:
                            args = None
                    current.tool_calls += 1
                    if not isinstance(args, dict):
                        current.schema_errors += 1
                        res = denial("invalid_arguments", "工具参数必须是 JSON 对象")
                    else:
                        current.schema_errors += int(kernel.get_tool(name) is None)
                        res = kernel.execute_tool(name, args, child, expected=tools.get(name))
                    current.tool_errors += int(not res.get("ok"))
                    traces.append({"tool": name[:64], "ok": bool(res.get("ok"))})
                    messages.append({"role": "tool", "tool_call_id": call["id"],
                                     "content": json.dumps(res, ensure_ascii=False, default=str)[:10000]})
        except Exception as exc:
            if current is None and getattr(exc, "http_attempts", 0):
                current = StepTelemetry(schema_tokens=schema_tokens, http_attempts=exc.http_attempts,
                                        latency_ms=(time.perf_counter() - started) * 1000)
            result.update(ok=False, summary=f"子任务失败: {type(exc).__name__}")
        finally:
            if current and on_step and not child.cancel_event.is_set():
                on_step(current, info)
            finished.set()

    # A transport timeout alone doesn't bound slow streams or blocking tools.
    threading.Thread(target=react, daemon=True, name="opticbench-child").start()
    while not finished.is_set() and not parent.cancel_event.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        finished.wait(min(0.05, remaining))
    if parent.cancel_event.is_set() or time.monotonic() >= deadline:
        child.cancel_event.set()
        if client is not None:
            threading.Thread(target=client.close, daemon=True).start()
        result = {"ok": False, "summary": "子任务已取消" if parent.cancel_event.is_set() else "子任务超时"}
    output = {"ok": False, "summary": "子任务达到步骤上限", **result, "role": role,
              "steps_used": steps, "tool_traces": traces[:24],
              "elapsed_ms": int((time.monotonic() - start) * 1000)}
    emit("subagent_done", {**info, "ok": output["ok"], "steps_used": steps, "elapsed_ms": output["elapsed_ms"]})
    return output
