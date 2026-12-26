"""Run-scoped permission policy and interruptible approval rendezvous."""
from __future__ import annotations

import json
import re
import threading
import time
import uuid
from dataclasses import asdict, dataclass


@dataclass
class ApprovalRecord:
    approval_id: str
    run_id: str
    tool: str
    label: str
    risk_level: str
    args_preview: str
    status: str = "pending"
    reason: str = ""


def _redact(value):
    if isinstance(value, dict):
        return {k: "***" if re.search("password|secret|token|api[_-]?key|authorization|cookie", k, re.I)
                else _redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v) for v in value]
    return value


class ApprovalManager:
    def __init__(self):
        self._lock = threading.Lock()
        self._pending = {}

    _AUTO_REVIEW_SAFE_TOOLS = frozenset({
        "research_protocol",
        "collect_optical_dataset",
        "run_python_calc",
        "update_plan",
    })

    @staticmethod
    def evaluate(tool_def, args, mode, run_approvals):
        if mode == "auto":
            return "allow"
        if mode == "auto_review":
            if tool_def.name in run_approvals:
                return "allow"
            if tool_def.name in ApprovalManager._AUTO_REVIEW_SAFE_TOOLS:
                return "allow"
            if tool_def.for_args(args).read_only and tool_def.policy.risk_level == "low":
                return "allow"
            return "ask"
        if tool_def.name == "run_python_calc" and "dataset_ids" in args and args.get("code"):
            return "ask"
        if tool_def.name in run_approvals:
            return "allow"
        if mode == "ask_all":
            return "allow" if tool_def.name == "update_plan" else "ask"
        if mode == "ask_write" and tool_def.for_args(args).read_only and tool_def.policy.risk_level == "low":
            return "allow"
        return "ask"

    def pending(self):
        with self._lock:
            return [asdict(record) for record, _ in self._pending.values()]

    def resolve(self, approval_id, decision, reason=""):
        if decision not in ("allow_once", "allow_run", "deny"):
            raise ValueError("Invalid approval decision")
        with self._lock:
            record, ready = self._pending.pop(approval_id)
            record.status, record.reason = decision, reason
            ready.set()
            return asdict(record)

    def request_approval(self, run_id, tool_name, label, risk_level, args, cancel_event,
                         on_event, timeout_s=180.0):
        preview = json.dumps(_redact(args), ensure_ascii=False, indent=2, default=str)
        limit = 24000 if tool_name == "run_python_calc" and "dataset_ids" in args else 3000
        record = ApprovalRecord(uuid.uuid4().hex, run_id, tool_name, label, risk_level,
                                preview[:limit] + ("…" if len(preview) > limit else ""))
        ready = threading.Event()
        deadline = time.monotonic() + timeout_s
        with self._lock:
            self._pending[record.approval_id] = record, ready
        try:
            if on_event:
                on_event("approval_required", asdict(record))
            while not ready.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0 or (cancel_event and cancel_event.is_set()):
                    with self._lock:
                        if self._pending.pop(record.approval_id, None):
                            record.status = "timeout" if remaining <= 0 else "cancelled"
                    break
                ready.wait(min(0.15, remaining))
        finally:
            with self._lock:
                self._pending.pop(record.approval_id, None)
            if on_event:
                on_event("approval_resolved", asdict(record))
        return record

    def before_tool_call(self, tool, args, ctx):
        mode = getattr(ctx, "approval_mode", "auto")
        if mode == "auto" or self.evaluate(tool, args, mode, ctx.run_approvals) == "allow":
            return
        # One prompt per run, including parallel readers and their children.
        while not ctx.approval_lock.acquire(timeout=0.15):
            if ctx.cancel_event and ctx.cancel_event.is_set():
                return "已取消"
        try:
            if ctx.cancel_event and ctx.cancel_event.is_set():
                return "已取消"
            if self.evaluate(tool, args, mode, ctx.run_approvals) == "allow":
                return
            record = self.request_approval(ctx.run_id, tool.name, tool.label, tool.risk_level,
                                           args, ctx.cancel_event, ctx.event_cb)
            if record.status == "allow_run":
                ctx.run_approvals.add(tool.name)
            elif record.status != "allow_once":
                return record.reason or f"审批未通过: {record.status}"
        finally:
            ctx.approval_lock.release()
