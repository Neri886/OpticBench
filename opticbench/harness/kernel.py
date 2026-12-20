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
from typing import Any, Callable

from .approval import ApprovalManager

logger = logging.getLogger(__name__)


ToolHandler = Callable[[dict[str, Any], Any], dict[str, Any]]
HookCallback = Callable[[dict[str, Any]], dict[str, Any] | None]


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

    def for_args(self, args):
        if ((self.name == "list_and_evaluate_metrics" and args.get("evaluate_now", True))
                or (self.name == "fast_rail_preview" and args.get("auto_align_image_plane"))):
            return replace(self, read_only=False, risk_level="write")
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
            risk_level=risk_level,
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

    def list_tools_meta(self) -> list[dict[str, Any]]:
        with self._lock:
            return [t.to_meta() for t in self._tools.values()]

    def get_openai_tool_schemas(self) -> list[dict[str, Any]]:
        with self._lock:
            return [t.to_openai_schema() for t in self._tools.values()]

    def list_plugins(self) -> list[dict[str, Any]]:
        with self._lock:
            order = {"core": 0, "external_py": 1, "external_http": 2}
            items = sorted(self._plugins.values(), key=lambda m: (order.get(m.kind, 9), m.id))
            return [m.to_dict() for m in items]

    def execute_tool(self, name: str, args: dict[str, Any], run_ctx: Any, *,
                     expected: ToolDef | None = None, parallel: bool = False) -> dict[str, Any]:
        tdef = self.get_tool(name)
        if tdef is None:
            return {"ok": False, "error": f"未知或已禁用的工具: {name}"}

        cancel = getattr(run_ctx, "cancel_event", None)
        if cancel and cancel.is_set():
            return {"ok": False, "error": "已取消"}
        if expected is not None and tdef is not expected:
            return {"ok": False, "error": "工具已变更，请重新调用"}
        if getattr(run_ctx, "subagent_depth", 0) and name not in getattr(run_ctx, "allowed_tools", ()):
            return {"ok": False, "error": "子任务无权调用此工具"}

        pre = self.emit(
            "before_tool_call",
            {"tool": name, "plugin_id": tdef.plugin_id, "args": args, "run_ctx": run_ctx, "cancel": False},
        )
        if pre.get("cancel"):
            return {"ok": False, "error": pre.get("cancel_reason") or f"工具 {name} 被策略插件拦截"}

        eff_args = pre.get("args", args)
        effective = tdef.for_args(eff_args)
        if (parallel or getattr(run_ctx, "subagent_depth", 0)) and not effective.read_only:
            return {"ok": False, "error": "此调用不允许写操作"}
        # Mandatory final before_tool_call hook: inspect the actual post-plugin
        # arguments; never swallow a gate failure in the optional hook bus.
        blocked = self.approval_manager.before_tool_call(effective, eff_args, run_ctx)
        if blocked:
            return {"ok": False, "error": blocked, "denied": True}
        if self.get_tool(name) is not tdef:
            return {"ok": False, "error": "工具已变更，请重新调用"}
        if cancel and cancel.is_set():
            return {"ok": False, "error": "已取消"}
        t0 = time.perf_counter()
        try:
            res = tdef.handler(eff_args, run_ctx)
            if not isinstance(res, dict):
                res = {"ok": True, "result": res}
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
        return post.get("result", res)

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
