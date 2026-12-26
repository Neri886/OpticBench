"""DeepSeek-Harness (dsh) / Cordis-inspired reversible plugin microkernel for OpticBench.

Design principles:
- "Agent = Model + Harness": no hardcoded privileged monolith; tools, skills, hooks,
  and loops are registered through a shared microkernel (`HarnessKernel`).
- Reversible effects: every plugin receives a scoped `PluginContext` that tracks
  every tool, hook listener, and skill it registers. Calling `unmount(plugin_id)`
  reverses all registrations cleanly with zero state leaks.
- Typed event bus: plugins and policies can intercept `before_turn`,
  `before_model_call`, `after_model_call`, `before_tool_call`, `after_tool_call`,
  `after_turn`, and `on_error`.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Literal

from .approval import ApprovalManager

logger = logging.getLogger(__name__)


ToolHandler = Callable[[dict[str, Any], Any], dict[str, Any]]
HookCallback = Callable[[dict[str, Any]], dict[str, Any] | None]


PHASES = frozenset({"general", "phase_a", "phase_b"})
DEFAULT_PHASES = PHASES - {"phase_b"}
EFFECTS = {"network_access", "engine_mutation", "workspace_write", "code_execution",
           "external_transfer", "billable_operation"}


SNAPSHOT_READ_ACTIONS = ("list", "catalog", "compare")


def denial(code, error):
    return {"ok": False, "denied": True, "outcome": "not_applied", "deny_code": code, "error": error}


@dataclass(frozen=True)
class ToolPolicyMeta:
    read_only: bool
    risk_level: Literal["low", "medium", "high"]
    effects: frozenset[str] = frozenset()
    allowed_phases: frozenset[str] = DEFAULT_PHASES
    deferred: bool = False
    hidden_alias: bool = False
    alias_target: str | None = None

    def __post_init__(self):
        object.__setattr__(self, "effects", frozenset(self.effects))
        object.__setattr__(self, "allowed_phases", frozenset(self.allowed_phases))
        if self.risk_level not in {"low", "medium", "high"}:
            raise ValueError("Invalid risk level")
        if not self.effects <= EFFECTS or not self.allowed_phases <= PHASES:
            raise ValueError("Invalid tool effects or phases")
        if self.deferred and (not self.read_only or self.risk_level != "low"
                              or self.effects & {"workspace_write", "engine_mutation"}):
            raise ValueError("Deferred tools must be low-risk and read-only")


@dataclass
class ToolDef:
    name: str
    label: str
    category: str
    description: str
    parameters: dict[str, Any]
    handler: ToolHandler
    plugin_id: str = "core"
    requires_approval: bool = False
    read_only: bool = False
    risk_level: str = "low"
    effects: frozenset[str] = frozenset()
    allowed_phases: frozenset[str] = DEFAULT_PHASES
    deferred: bool = False
    hidden_alias: bool = False
    alias_target: str | None = None
    policy: ToolPolicyMeta = field(init=False)

    def __post_init__(self):
        risk = {"write": "medium", "external": "high"}.get(self.risk_level, self.risk_level)
        self.effects = frozenset(self.effects)
        self.allowed_phases = frozenset(self.allowed_phases)
        self.policy = ToolPolicyMeta(self.read_only, risk, self.effects, self.allowed_phases,
                                     self.deferred, self.hidden_alias, self.alias_target)

    def for_args(self, args):
        if ((self.name == "manage_scheme_comparison" and args.get("action") in SNAPSHOT_READ_ACTIONS)
                or (self.name == "research_protocol" and args.get("action") == "list")):
            return replace(self, read_only=True, risk_level="low", effects=frozenset(), allowed_phases=PHASES)
        if self.name == "run_python_calc" and args.get("enable_optical_broker"):
            return replace(self, read_only=False, risk_level="write", deferred=False,
                           allowed_phases=DEFAULT_PHASES, effects=self.effects | {"workspace_write"})
        if ((self.name == "run_python_calc" and ("dataset_ids" in args or "experiment_id" in args))
                or (self.name == "list_and_evaluate_metrics" and args.get("evaluate_now", True))
                or (self.name == "fast_rail_preview" and args.get("auto_align_image_plane"))):
            return replace(self, read_only=False, risk_level="write", deferred=False,
                           effects=self.effects | {"workspace_write"})
        return self

    def to_openai_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }

    def to_meta(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": self.label,
            "category": self.category,
            "plugin_id": self.plugin_id,
            "requires_approval": self.requires_approval,
            "read_only": self.read_only,
            "risk_level": self.risk_level,
            "policy_risk_level": self.policy.risk_level,
            "effects": sorted(self.effects),
            "allowed_phases": sorted(self.allowed_phases),
            "deferred": self.deferred,
            "hidden_alias": self.hidden_alias,
            "alias_target": self.alias_target,
        }


@dataclass
class PluginMeta:
    id: str
    name: str
    version: str = "1.0.0"
    author: str = "OpticBench"
    description: str = ""
    kind: str = "core"  # "core" | "external_py" | "external_http" | "mcp"
    source_path: str | None = None
    enabled: bool = True
    loaded: bool = False
    error: str | None = None
    mounted_at: float | None = None
    tool_names: list[str] = field(default_factory=list)
    hook_events: list[str] = field(default_factory=list)
    skill_names: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "author": self.author,
            "description": self.description,
            "kind": self.kind,
            "source_path": self.source_path,
            "enabled": self.enabled,
            "loaded": self.loaded,
            "error": self.error,
            "tool_count": len(self.tool_names),
            "tool_names": list(self.tool_names),
            "hook_count": len(self.hook_events),
            "hook_events": list(self.hook_events),
            "skill_count": len(self.skill_names),
            "skill_names": list(self.skill_names),
        }


@dataclass
class _HookEntry:
    plugin_id: str
    event: str
    priority: int
    callback: HookCallback


class PluginContext:
    """Scoped registration handle passed to a plugin's `register(ctx)` entry point.

    Every effect performed through `PluginContext` is recorded so `HarnessKernel`
    can reverse it atomically on `unmount(plugin_id)`.
    """

    def __init__(self, kernel: "HarnessKernel", plugin_id: str):
        self._kernel = kernel
        self.plugin_id = plugin_id
        self.services = kernel.services
        self._registered_tools: list[str] = []
        self._registered_hooks: list[_HookEntry] = []
        self._registered_skills: list[str] = []
        self._disposers: list[Callable[[], None]] = []

    def register_tool(
        self,
        *,
        name: str,
        label: str,
        description: str,
        parameters: dict[str, Any],
        handler: ToolHandler,
        category: str = "插件扩展",
        requires_approval: bool = False,
        read_only: bool = False,
        risk_level: str = "low",
        effects: frozenset[str] = frozenset(),
        allowed_phases: frozenset[str] = DEFAULT_PHASES,
        deferred: bool = False,
        hidden_alias: bool = False,
        alias_target: str | None = None,
    ) -> None:
        tdef = ToolDef(
            name=name,
            label=label,
            category=category,
            description=description,
            parameters=parameters,
            handler=handler,
            plugin_id=self.plugin_id,
            requires_approval=requires_approval,
            read_only=read_only,
            risk_level=risk_level, effects=effects, allowed_phases=allowed_phases,
            deferred=deferred, hidden_alias=hidden_alias, alias_target=alias_target,
        )
        self._kernel._register_tool(tdef)
        self._registered_tools.append(name)

    def on(self, event: str, callback: HookCallback, *, priority: int = 100) -> None:
        entry = _HookEntry(plugin_id=self.plugin_id, event=event, priority=priority, callback=callback)
        self._kernel._register_hook(entry)
        self._registered_hooks.append(entry)

    def register_skill(
        self,
        *,
        name: str,
        description: str,
        body: str,
        triggers: list[str] | None = None,
        tools: list[str] | None = None,
    ) -> None:
        if self._kernel.skill_manager is not None:
            self._kernel.skill_manager.register_runtime_skill(
                name=name,
                description=description,
                body=body,
                triggers=triggers or [],
                tools=tools or [],
                plugin_id=self.plugin_id,
            )
            self._registered_skills.append(name)

    def on_dispose(self, fn: Callable[[], None]) -> None:
        self._disposers.append(fn)


class HarnessKernel:
    """Cordis-inspired microkernel coordinating plugins, tools, hooks, skills, and sessions."""

    def __init__(self, services: Any, skill_manager: Any = None, session_store: Any = None):
        self.approval_manager = ApprovalManager()
        self.services = services
        self.skill_manager = skill_manager
        self.session_store = session_store
        self._lock = threading.RLock()
        self._plugins: dict[str, PluginMeta] = {}
        self._plugin_register_fns: dict[str, Callable[[PluginContext], None]] = {}
        self._plugin_contexts: dict[str, PluginContext] = {}
        self._tools: dict[str, ToolDef] = {}
        self._hooks: dict[str, list[_HookEntry]] = {}
        self._disabled_plugins: set[str] = set()

    def set_disabled_plugins(self, disabled_ids: set[str]) -> None:
        with self._lock:
            self._disabled_plugins = set(disabled_ids)

    def get_disabled_plugins(self) -> set[str]:
        with self._lock:
            return set(self._disabled_plugins)

    def _register_tool(self, tdef: ToolDef) -> None:
        self._tools[tdef.name] = tdef

    def _register_hook(self, entry: _HookEntry) -> None:
        bucket = self._hooks.setdefault(entry.event, [])
        bucket.append(entry)
        bucket.sort(key=lambda e: e.priority)

    def register_plugin(
        self,
        meta: PluginMeta,
        register_fn: Callable[[PluginContext], None],
        *,
        auto_mount: bool = True,
    ) -> PluginMeta:
        with self._lock:
            if meta.id in self._disabled_plugins:
                meta.enabled = False
            self._plugins[meta.id] = meta
            self._plugin_register_fns[meta.id] = register_fn
            if auto_mount and meta.enabled:
                self.mount(meta.id)
            return self._plugins[meta.id]

    def mount(self, plugin_id: str) -> PluginMeta:
        with self._lock:
            meta = self._plugins.get(plugin_id)
            reg_fn = self._plugin_register_fns.get(plugin_id)
            if meta is None or reg_fn is None:
                raise KeyError(f"未注册的插件: {plugin_id}")
            if meta.loaded:
                self.unmount(plugin_id)

            ctx = PluginContext(self, plugin_id)
            try:
                reg_fn(ctx)
                self._plugin_contexts[plugin_id] = ctx
                meta.enabled = True
                meta.loaded = True
                meta.error = None
                meta.mounted_at = time.time()
                meta.tool_names = list(ctx._registered_tools)
                meta.hook_events = sorted({h.event for h in ctx._registered_hooks})
                meta.skill_names = list(ctx._registered_skills)
                self._disabled_plugins.discard(plugin_id)
            except Exception as exc:
                # Roll back any partial registrations
                self._cleanup_context(ctx)
                meta.loaded = False
                meta.error = str(exc)
                logger.exception("Failed to mount plugin %s", plugin_id)
            return meta

    def _cleanup_context(self, ctx: PluginContext) -> None:
        for fn in reversed(ctx._disposers):
            try:
                fn()
            except Exception:
                pass
        for tname in ctx._registered_tools:
            if tname in self._tools and self._tools[tname].plugin_id == ctx.plugin_id:
                del self._tools[tname]
        for h in ctx._registered_hooks:
            bucket = self._hooks.get(h.event)
            if bucket and h in bucket:
                bucket.remove(h)
        if self.skill_manager is not None:
            for sname in ctx._registered_skills:
                self.skill_manager.unregister_runtime_skill(sname)

    def unmount(self, plugin_id: str, *, mark_disabled: bool = False) -> PluginMeta | None:
        with self._lock:
            meta = self._plugins.get(plugin_id)
            if meta is None:
                return None
            ctx = self._plugin_contexts.pop(plugin_id, None)
            if ctx is not None:
                self._cleanup_context(ctx)
            meta.loaded = False
            meta.tool_names = []
            meta.hook_events = []
            meta.skill_names = []
            if mark_disabled:
                meta.enabled = False
                self._disabled_plugins.add(plugin_id)
            return meta

    def unregister_plugin(self, plugin_id: str) -> None:
        with self._lock:
            self.unmount(plugin_id)
            self._plugins.pop(plugin_id, None)
            self._plugin_register_fns.pop(plugin_id, None)

    def remove_external_plugins(self) -> None:
        with self._lock:
            ext_ids = [pid for pid, m in self._plugins.items() if m.kind not in ("core", "mcp")]
            for pid in ext_ids:
                self.unregister_plugin(pid)

    def toggle_plugin(self, plugin_id: str, enabled: bool) -> PluginMeta:
        with self._lock:
            if plugin_id not in self._plugins:
                raise KeyError(f"未找到插件: {plugin_id}")
            if enabled:
                return self.mount(plugin_id)
            meta = self.unmount(plugin_id, mark_disabled=True)
            assert meta is not None
            return meta

    def emit(self, event: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Fire typed lifecycle hooks in priority order; hooks may mutate or return updated payload."""
        with self._lock:
            entries = list(self._hooks.get(event, []))
        current = payload
        for entry in entries:
            try:
                res = entry.callback(current)
                if isinstance(res, dict):
                    current = res
            except Exception as exc:
                logger.warning("Harness hook %s (%s) raised: %s", entry.plugin_id, event, exc)
        return current

    def get_tool(self, name: str) -> ToolDef | None:
        with self._lock:
            return self._tools.get(name)

    def _visible(self, include_deferred=True, include_hidden=False, phase=None):
        with self._lock:
            return [t for t in self._tools.values() if t.plugin_id not in self._disabled_plugins
                    and (include_hidden or not t.hidden_alias)
                    and (include_deferred or not t.deferred)
                    and (phase is None or phase in t.allowed_phases)]

    def list_tools_meta(self, include_hidden=False):
        return [t.to_meta() for t in self._visible(include_hidden=include_hidden)]

    def get_openai_tool_schemas(self, include_deferred=True, include_hidden=False, phase=None):
        return [t.to_openai_schema() for t in self._visible(include_deferred, include_hidden, phase)]

    def get_model_tool_schemas(self, *, phase="general", include_deferred=False,
                               allowed_names=None, excluded_names=None):
        return [t.to_openai_schema() for t in self._visible(include_deferred, phase=phase)
                if (allowed_names is None or t.name in allowed_names)
                and not (excluded_names and t.name in excluded_names)]

    def search_tools(self, query="", *, category=None, deferred_only=False, phase=None, limit=12,
                     allowed_names=None):
        query = query.strip().casefold()
        matches = [t for t in self._visible(phase=phase)
                   if (allowed_names is None or t.name in allowed_names)
                   and (not category or category == t.category)
                   and (not deferred_only or t.deferred)
                   and query in " ".join((t.name, t.label, t.category, t.description)).casefold()]
        matches.sort(key=lambda t: query not in t.name.casefold())
        return [dict(t.to_meta(), description=t.description, parameters=t.parameters)
                for t in matches[:max(0, min(100, int(limit)))]]

    def list_plugins(self) -> list[dict[str, Any]]:
        with self._lock:
            order = {"core": 0, "external_py": 1, "external_http": 2}
            items = sorted(self._plugins.values(), key=lambda m: (order.get(m.kind, 9), m.id))
            return [m.to_dict() for m in items]

    def evaluate_tool_policy(self, tool, args, run_ctx, *, phase=None, parallel=False, via_deferred=False):
        if isinstance(tool, str):
            tool = self.get_tool(tool)
        child = getattr(run_ctx, "subagent_depth", 0)
        restricted = parallel or child or via_deferred
        unsafe = denial("deferred_policy_denied", "仅允许符合策略的低风险只读工具")
        if not tool or tool.plugin_id in self.get_disabled_plugins():
            return unsafe if restricted else denial("unknown_tool", "未知或已禁用的工具")
        if self.get_tool(tool.name) is not tool:
            return denial("tool_changed", "工具已变更，请重新调用")
        cancel = getattr(run_ctx, "cancel_event", None)
        if cancel and cancel.is_set():
            return denial("cancelled", "已取消")
        effective = tool.for_args(args)
        # Recheck after before_tool_call hooks, which may rewrite arguments.
        if (getattr(run_ctx, "research_mode", False) and tool.name == "manage_scheme_comparison"
                and args.get("action") not in SNAPSHOT_READ_ACTIONS):
            return denial("tool_not_allowed", "科研模式仅允许只读查询方案快照，禁止修改或删除")
        if (getattr(run_ctx, "research_mode", False) and tool.name == "invoke_deferred_tool"
                and args.get("tool_name") != "read_spool"):
            return denial("tool_not_allowed", "科研模式仅允许通过此入口读取项目 spool")
        domain = getattr(run_ctx, "research_phase", "general")
        frozen = "phase_b" in (phase, domain, getattr(run_ctx, "phase", None))
        if frozen and via_deferred and domain == "phase_b" and "phase_b" not in effective.allowed_phases:
            return denial("phase_denied", "Frozen research domain")
        if frozen and not via_deferred and not child:
            # Registered replay is checked against the persisted snapshot by the controller.
            protocol = tool.name == "research_protocol"
            replay = (tool.name == "collect_optical_dataset" or
                      tool.name == "run_python_calc" and "dataset_ids" in args
                      and not args.get("enable_optical_broker"))
            active = getattr(run_ctx, "ui_sync", {}).get("research", {})
            if not protocol and not (replay and active.get("id") and active["id"] == args.get("experiment_id")
                                     and active.get("phase") == "exploring") and "phase_b" not in effective.allowed_phases:
                return denial("phase_denied", "Frozen research domain")
            if protocol or replay:
                phase = "phase_a"
        if via_deferred and (tool.hidden_alias or not tool.deferred or not effective.deferred):
            return unsafe
        if restricted and (not effective.read_only or effective.policy.risk_level != "low"):
            return unsafe
        if phase is None:
            phase = domain if domain == "phase_a" and not frozen else getattr(run_ctx, "phase", "general")
        if phase not in effective.allowed_phases:
            return denial("phase_forbidden", "当前阶段不可调用此工具")
        allowed = getattr(run_ctx, "allowed_tools", None)
        if (child or allowed is not None) and tool.name not in (allowed or ()):
            return denial("tool_not_allowed", "当前任务无权调用此工具")
        blocked = self.approval_manager.before_tool_call(effective, args, run_ctx)
        if cancel and cancel.is_set():
            return denial("cancelled", "已取消")
        if blocked:
            return denial("approval_denied", blocked)
        if self.get_tool(tool.name) is not tool or tool.plugin_id in self.get_disabled_plugins():
            return denial("tool_changed", "工具已变更，请重新调用")
        return None

    def execute_tool(self, name: str, args: dict[str, Any], run_ctx: Any, *,
                     expected: ToolDef | None = None, parallel: bool = False,
                     via_deferred: bool = False) -> dict[str, Any]:
        tdef = expected or self.get_tool(name)
        if expected and expected.name != name:
            return denial("tool_changed", "工具已变更，请重新调用")
        eff_args = args
        if tdef:
            pre = self.emit("before_tool_call", {"tool": name, "plugin_id": tdef.plugin_id,
                            "args": args, "run_ctx": run_ctx, "cancel": False})
            if pre.get("cancel"):
                return denial("cancelled", pre.get("cancel_reason") or f"工具 {name} 被策略插件拦截")
            eff_args = pre.get("args", args)
        blocked = self.evaluate_tool_policy(tdef, eff_args, run_ctx, parallel=parallel,
                                            via_deferred=via_deferred)
        if blocked:
            return blocked
        writing = not tdef.for_args(eff_args).read_only
        outcome = "unknown"
        t0 = time.perf_counter()
        try:
            res = tdef.handler(eff_args, run_ctx)
            if not isinstance(res, dict):
                res = {"ok": True, "result": res}
            outcome = res.get("outcome", "committed" if res.get("ok") else "unknown")
            cancel = getattr(run_ctx, "cancel_event", None)
            if (cancel and cancel.is_set() or res.get("cancelled") or res.get("timed_out")
                    or outcome not in ("committed", "not_applied", "unknown")):
                outcome = "unknown"
        except Exception as exc:
            res = {"ok": False, "error": f"工具 {name} 执行异常: {exc}"}
            self.emit("on_error", {"stage": "tool", "tool": name, "error": str(exc)})
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)

        post = self.emit(
            "after_tool_call",
            {
                "tool": name,
                "plugin_id": tdef.plugin_id,
                "args": eff_args,
                "result": res,
                "elapsed_ms": elapsed_ms,
                "run_ctx": run_ctx,
            },
        )
        result = post.get("result", res)
        return dict(result, outcome=outcome) if writing else result

    def status(self) -> dict[str, Any]:
        with self._lock:
            plugins = self.list_plugins()
            loaded_plugins = sum(1 for p in plugins if p["loaded"])
            return {
                "runtime": "OpticBench-Harness (dsh-microkernel)",
                "plugins_total": len(plugins),
                "plugins_loaded": loaded_plugins,
                "tools_total": len(self._tools),
                "hooks_registered": sum(len(v) for v in self._hooks.values()),
                "skills_total": len(self.skill_manager.list_skills()) if self.skill_manager else 0,
            }
