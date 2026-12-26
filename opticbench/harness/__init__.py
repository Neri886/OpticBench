"""OpticBench Harness — DeepSeek-Harness (dsh) inspired microkernel runtime."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .builtin_plugins import mount_builtin_plugins
from .kernel import HarnessKernel, PluginContext, PluginMeta, ToolDef
from .loop import AgentLoop
from .model_adapter import OpenAICompatibleAdapter
from .plugins import ExternalPluginLoader
from .session import SessionStore
from .skills import SkillManager


class OpticBenchHarness:
    """High-level facade wiring HarnessKernel, SkillManager, ExternalPluginLoader, SessionStore, and AgentLoop."""

    def __init__(self, services: Any, root_dir: Path, data_dir: Path):
        self.root_dir = root_dir.resolve()
        self.data_dir = data_dir.resolve()
        self.state_file = self.data_dir / "harness_state.json"

        self.session_store = SessionStore(self.data_dir / "sessions")
        self.skill_manager = SkillManager(self.root_dir / "skills", self.state_file)
        self.plugin_loader = ExternalPluginLoader(self.root_dir / "plugins", self.state_file)
        self.kernel = HarnessKernel(
            services=services,
            skill_manager=self.skill_manager,
            session_store=self.session_store,
        )
        self.kernel.set_disabled_plugins(self.plugin_loader.load_disabled_plugins())
        self.model_adapter = OpenAICompatibleAdapter()
        self.loop = AgentLoop(kernel=self.kernel, model_adapter=self.model_adapter, max_steps=45)

        mount_builtin_plugins(self.kernel, self.data_dir)
        self.plugin_loader.discover_and_load(self.kernel)
        zemax_svc = getattr(services, "zemax_service", None)
        if zemax_svc is not None and not getattr(zemax_svc, "enabled", True):
            self.sync_zemax_plugin(False, persist=False)

    def sync_zemax_plugin(self, enabled: bool, *, persist: bool = False) -> dict[str, Any] | None:
        """Mount or unmount the built-in Zemax ZOS-API plugin in lockstep with the global switch."""
        try:
            meta = self.kernel.toggle_plugin("zemax-zosapi-plugin", bool(enabled))
        except KeyError:
            return None
        if persist:
            self.plugin_loader.save_disabled_plugins(self.kernel.get_disabled_plugins())
        return meta.to_dict()

    def reload_plugins(self) -> list[dict[str, Any]]:
        return self.plugin_loader.discover_and_load(self.kernel)

    def toggle_plugin(self, plugin_id: str, enabled: bool) -> dict[str, Any]:
        meta = self.kernel.toggle_plugin(plugin_id, enabled)
        self.plugin_loader.save_disabled_plugins(self.kernel.get_disabled_plugins())
        return meta.to_dict()

    def list_models(self, api_base: str, api_key: str = "") -> dict[str, Any]:
        return self.model_adapter.list_models(api_base, api_key)

    def test_connection(
        self, api_base: str, api_key: str, model: str, reasoning_effort: str = "auto"
    ) -> dict[str, Any]:
        return self.model_adapter.test_connection(api_base, api_key, model, reasoning_effort)

    def run_chat(self, req: Any) -> dict[str, Any]:
        return self.loop.run_turn(req)

    def get_chat_run_status(self, run_id: str) -> dict[str, Any]:
        return self.loop.get_run_status(run_id)

    def cancel_chat_run(self, run_id: str) -> dict[str, Any]:
        return self.loop.cancel_run(run_id)

    def status(self) -> dict[str, Any]:
        st = self.kernel.status()
        st["skills_dir"] = str(self.skill_manager.skills_dir)
        st["plugins_dir"] = str(self.plugin_loader.plugins_dir)
        st["sessions_dir"] = str(self.session_store.sessions_dir)
        return st


__all__ = [
    "OpticBenchHarness",
    "HarnessKernel",
    "PluginContext",
    "PluginMeta",
    "ToolDef",
    "SkillManager",
    "ExternalPluginLoader",
    "SessionStore",
    "AgentLoop",
    "OpenAICompatibleAdapter",
]
