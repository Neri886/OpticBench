"""Central Metric Registry auto-loading builtin packs, user custom recipes, and imported .obpack.json packs."""

from __future__ import annotations

import importlib
import inspect
import pkgutil
from pathlib import Path
from typing import Any

from .base import CustomMetricRecipe, MetricContext, MetricPackMeta, MetricPlugin, MetricResult, MetricSpec
from .custom_store import CustomMetricStore, DeclarativePackPlugin, validate_recipe_safety
from . import packs as packs_pkg


class MetricRegistry:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.store = CustomMetricStore(data_dir)
        self._builtin_plugins: list[MetricPlugin] = []
        self._discover_builtin_packs()

    def _discover_builtin_packs(self) -> None:
        self._builtin_plugins.clear()
        for mod_info in pkgutil.iter_modules(packs_pkg.__path__):
            mod = importlib.import_module(f"{packs_pkg.__name__}.{mod_info.name}")
            for _, obj in inspect.getmembers(mod, inspect.isclass):
                if issubclass(obj, MetricPlugin) and obj is not MetricPlugin and obj is not DeclarativePackPlugin:
                    try:
                        self._builtin_plugins.append(obj())
                    except TypeError:
                        self._builtin_plugins.append(obj(registry_ref=self))
        self._builtin_plugins.sort(key=lambda p: (0 if p.pack_id == "general" else 1, p.pack_id))

    def all_plugins(self) -> list[MetricPlugin]:
        plugins: list[MetricPlugin] = list(self._builtin_plugins)
        # Imported .obpack.json packs
        for p in self.store.load_imported_packs():
            plugins.append(
                DeclarativePackPlugin(
                    pack_id=p["pack_id"],
                    pack_name=p["pack_name"],
                    pack_version=p["version"],
                    pack_author=p["author"],
                    pack_description=p["description"],
                    pack_kind="imported_pack",
                    recipes=p["recipes"],
                    registry_ref=self,
                )
            )
        # User custom recipes pack (from UI / AI assistant)
        custom_recipes = self.store.load_custom_recipes()
        if custom_recipes:
            plugins.append(
                DeclarativePackPlugin(
                    pack_id="custom_user",
                    pack_name="我的自定义 / AI 共创指标",
                    pack_version="1.0.0",
                    pack_author="User + AI",
                    pack_description="与 AI 助手共创或手动添加的增量指标，支持一键打包为专项指标包",
                    pack_kind="user_custom",
                    recipes=custom_recipes,
                    registry_ref=self,
                )
            )
        return plugins

    def list_packs(self) -> list[MetricPackMeta]:
        return [p.meta() for p in self.all_plugins()]

    def all_metric_specs(self) -> dict[str, MetricSpec]:
        out: dict[str, MetricSpec] = {}
        for p in self.all_plugins():
            for s in p.specs():
                out[s.id] = s
        return out

    def evaluate(
        self,
        ctx: MetricContext,
        metric_ids: list[str] | None = None,
        pack_ids: list[str] | None = None,
    ) -> list[MetricResult]:
        plugins = self.all_plugins()
        results: list[MetricResult] = []
        for p in plugins:
            if pack_ids is not None and p.pack_id not in pack_ids:
                continue
            p_ids = {s.id for s in p.specs()}
            if metric_ids is not None:
                sub = [m for m in metric_ids if m in p_ids]
                if not sub:
                    continue
                results.extend(p.compute(ctx, sub))
            else:
                results.extend(p.compute(ctx, None))
        return results

    def trial_and_save_custom_recipe(
        self,
        recipe: CustomMetricRecipe,
        ctx: MetricContext,
        *,
        save: bool = True,
    ) -> dict[str, Any]:
        """Validate safety, trial-compute on current bench, and optionally persist to custom_metrics.json."""
        known_ids = set(self.all_metric_specs().keys())
        validate_recipe_safety(recipe, known_ids)
        plugin = DeclarativePackPlugin(
            pack_id=recipe.pack,
            pack_name="Trial",
            pack_version=recipe.version,
            pack_author="Trial",
            pack_description="",
            pack_kind="user_custom",
            recipes=[recipe],
            registry_ref=self,
        )
        trial_res = plugin.compute(ctx, [recipe.id])[0]
        if trial_res.status == "failed":
            raise ValueError(f"试算未通过，已拒绝落盘: {trial_res.reason}")
        if save:
            self.store.save_custom_recipe(recipe)
        return {"recipe": recipe.model_dump(), "trial_result": trial_res.model_dump(), "saved": save}


_DEFAULT_REGISTRY: MetricRegistry | None = None


def get_default_registry(data_dir: Path) -> MetricRegistry:
    global _DEFAULT_REGISTRY
    if _DEFAULT_REGISTRY is None or _DEFAULT_REGISTRY.data_dir != data_dir:
        _DEFAULT_REGISTRY = MetricRegistry(data_dir)
    return _DEFAULT_REGISTRY
