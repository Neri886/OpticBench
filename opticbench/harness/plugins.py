"""External Plugin Loader: Python SDK plugins (`plugins/*.py`, `plugins/*/plugin.py`)
and declarative HTTP/Webhook JSON plugins (`plugins/*.plugin.json`).
"""

from __future__ import annotations

import ast
import importlib.util
import json
import logging
import sys
from pathlib import Path
from typing import Any

import httpx

from .kernel import HarnessKernel, PluginContext, PluginMeta

logger = logging.getLogger(__name__)


class ExternalPluginLoader:
    """Discovers and hot-reloads external plugins from `plugins/` into `HarnessKernel`."""

    def __init__(self, plugins_dir: Path, state_file: Path):
        self.plugins_dir = plugins_dir.resolve()
        self.plugins_dir.mkdir(parents=True, exist_ok=True)
        self.state_file = state_file.resolve()

    def load_disabled_plugins(self) -> set[str]:
        if not self.state_file.exists():
            return set()
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            return set(data.get("disabled_plugins") or [])
        except Exception:
            return set()

    def save_disabled_plugins(self, disabled_ids: set[str]) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        data: dict[str, Any] = {}
        if self.state_file.exists():
            try:
                data = json.loads(self.state_file.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        data["disabled_plugins"] = sorted(disabled_ids)
        self.state_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def discover_and_load(self, kernel: HarnessKernel) -> list[dict[str, Any]]:
        kernel.remove_external_plugins()

        # 1. Python plugins: plugins/*.py (skip private _*.py) and plugins/*/plugin.py
        py_files: list[Path] = []
        for p in sorted(self.plugins_dir.glob("*.py")):
            if not p.name.startswith("_"):
                py_files.append(p)
        for p in sorted(self.plugins_dir.glob("*/plugin.py")):
            if not p.parent.name.startswith("_"):
                py_files.append(p)

        for py_path in py_files:
            self._load_python_plugin(kernel, py_path)

        # 2. Declarative HTTP/Webhook JSON plugins: plugins/*.plugin.json
        for json_path in sorted(self.plugins_dir.glob("*.plugin.json")):
            self._load_http_plugin(kernel, json_path)

        return kernel.list_plugins()

    def _load_python_plugin(self, kernel: HarnessKernel, py_path: Path) -> None:
        default_id = py_path.parent.name if py_path.name == "plugin.py" else py_path.stem
        mod_name = f"opticbench_ext_plugin_{default_id}"
        try:
            # Resolve metadata without importing. Compile the same bytes on explicit mount.
            tree = ast.parse(py_path.read_bytes(), filename=str(py_path))
            raw_meta = {}
            for node in tree.body:
                if isinstance(node, (ast.Assign, ast.AnnAssign)):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    if any(isinstance(t, ast.Name) and t.id == "PLUGIN_META" for t in targets):
                        raw_meta = ast.literal_eval(node.value)

            def reg_fn(ctx):
                spec = importlib.util.spec_from_file_location(mod_name, str(py_path))
                if spec is None or spec.loader is None:
                    raise RuntimeError("无法解析模块加载规范")
                mod = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = mod
                exec(compile(tree, str(py_path), "exec"), mod.__dict__)
                if (getattr(mod, "PLUGIN_META", {}) or {}) != raw_meta:
                    raise ValueError("PLUGIN_META must be static")
                mod.register(ctx)

            pid = str(raw_meta.get("id") or default_id).strip()
            meta = PluginMeta(
                id=pid,
                name=str(raw_meta.get("name") or pid),
                version=str(raw_meta.get("version") or "1.0.0"),
                author=str(raw_meta.get("author") or "External"),
                description=str(raw_meta.get("description") or ""),
                kind="external_py",
                source_path=str(py_path),
                enabled=bool(raw_meta.get("enabled", True)),
            )
            kernel.register_plugin(meta, reg_fn, auto_mount=pid not in kernel.get_disabled_plugins())
        except Exception as exc:
            logger.warning("Failed to load external plugin %s: %s", py_path, exc)
            err_meta = PluginMeta(
                id=default_id,
                name=default_id,
                description=f"加载失败: {py_path.name}",
                kind="external_py",
                source_path=str(py_path),
                enabled=False,
                loaded=False,
                error=str(exc),
            )
            kernel.register_plugin(err_meta, lambda _ctx: None, auto_mount=False)

    def _load_http_plugin(self, kernel: HarnessKernel, json_path: Path) -> None:
        default_id = json_path.name.replace(".plugin.json", "")
        try:
            cfg = json.loads(json_path.read_text(encoding="utf-8"))
            pid = str(cfg.get("id") or default_id).strip()
            tools_cfg = cfg.get("tools") or []
            if not isinstance(tools_cfg, list):
                raise ValueError("`tools` 必须是数组")

            meta = PluginMeta(
                id=pid,
                name=str(cfg.get("name") or pid),
                version=str(cfg.get("version") or "1.0.0"),
                author=str(cfg.get("author") or "HTTP Plugin"),
                description=str(cfg.get("description") or "声明式 HTTP/Webhook 工具插件"),
                kind="external_http",
                source_path=str(json_path),
                enabled=bool(cfg.get("enabled", True)),
            )

            def _register_http(ctx: PluginContext) -> None:
                for t in tools_cfg:
                    t_name = str(t["name"])
                    t_url = str(t["endpoint"])
                    t_method = str(t.get("method") or "POST").upper()
                    t_headers = dict(t.get("headers") or {})
                    t_timeout = float(t.get("timeout_s") or 20.0)

                    def _make_handler(url: str, method: str, headers: dict[str, str], timeout_s: float):
                        def _handler(args: dict[str, Any], _run_ctx: Any) -> dict[str, Any]:
                            with httpx.Client(timeout=timeout_s) as client:
                                if method == "GET":
                                    resp = client.get(url, params=args, headers=headers)
                                else:
                                    resp = client.request(method, url, json=args, headers=headers)
                                resp.raise_for_status()
                                try:
                                    return {"ok": True, "data": resp.json()}
                                except Exception:
                                    return {"ok": True, "text": resp.text[:4000]}

                        return _handler

                    ctx.register_tool(
                        name=t_name,
                        label=str(t.get("label") or t_name),
                        category=str(t.get("category") or "HTTP 插件"),
                        description=str(t.get("description") or f"外部 HTTP 工具 {t_name}"),
                        parameters=t.get("parameters") or {"type": "object", "properties": {}},
                        handler=_make_handler(t_url, t_method, t_headers, t_timeout),
                    )

            kernel.register_plugin(meta, _register_http, auto_mount=True)
        except Exception as exc:
            logger.warning("Failed to load HTTP plugin %s: %s", json_path, exc)
            err_meta = PluginMeta(
                id=default_id,
                name=default_id,
                description=f"HTTP 插件配置无效: {json_path.name}",
                kind="external_http",
                source_path=str(json_path),
                enabled=False,
                loaded=False,
                error=str(exc),
            )
            kernel.register_plugin(err_meta, lambda _ctx: None, auto_mount=False)
