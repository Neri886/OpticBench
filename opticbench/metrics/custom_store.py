"""Safe declarative custom metric store + one-click conversion to shareable/importable Metric Packs."""

from __future__ import annotations

import ast
import json
import math
import os
import re
import tempfile
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import Any

from .base import CustomMetricRecipe, MetricContext, MetricPlugin, MetricResult, MetricSpec, has_axicon_surface
from ..models import BenchSpec

# Strict whitelist for `lb calc` expressions (no semicolons, quotes, file access, shell chars, or dunder)
FORBIDDEN_CALC_PATTERNS = re.compile(r"[;\"'`\\$@{}|\[\]<>]|__|import|exec|eval|open|file|system|os\.", re.I)
ALLOWED_CALC_IDENTS = {
    # Common Zemax/LensBench safe operands & math functions
    "EFFL", "BFL", "FNO", "WFNO", "TOTR", "PMAG", "AMAG", "ENPD", "EXPD", "ENPP", "EXPP",
    "REAX", "REAY", "REAZ", "REAA", "REAB", "REAC", "RAGX", "RAGY", "RAGZ",
    "PARX", "PARY", "PARA", "PARB", "TRAX", "TRAY", "TRAR", "TRAC",
    "OPDC", "OPDX", "RSCE", "RSCH", "RWCE", "RWCH", "CENX", "CENY",
    "SPHA", "COMA", "ASTI", "FCUR", "DIST", "DISC", "LACL", "AXCL", "OSCD",
    "CTVA", "ETVA", "MNCT", "MXCT", "MNSD", "MXSD", "THDF", "THDM",
    "IMA", "OBJ", "STO", "Hx", "Hy", "Px", "Py", "wave", "surf", "field", "ring", "freq", "temp",
    "abs", "min", "max", "mean", "sum", "sqrt", "sin", "cos", "tan", "asin", "acos", "atan", "log", "log10", "exp", "pi",
}

ALLOWED_FORMULA_FUNCS = {
    "abs": abs,
    "sqrt": math.sqrt,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "log": math.log,
    "log10": math.log10,
    "exp": math.exp,
    "min": min,
    "max": max,
}


def formula_dependencies(expr: str) -> list[str]:
    return list(dict.fromkeys(
        node.id for node in ast.walk(ast.parse(expr.strip(), mode="eval"))
        if isinstance(node, ast.Name) and node.id not in ALLOWED_FORMULA_FUNCS and node.id != "pi"
    ))


def validate_recipe_safety(recipe: CustomMetricRecipe, known_metric_ids: set[str]) -> None:
    """Strictly validate a declarative CustomMetricRecipe before trial-run or persistence."""
    expr = recipe.expression.strip()
    if FORBIDDEN_CALC_PATTERNS.search(expr):
        raise ValueError("表达式包含非法字符或受限关键字（禁止文件/路径/命令注入）")

    if recipe.source_kind == "lb_calc":
        tokens = re.findall(r"[A-Za-z_][A-Za-z0-9_]*", expr)
        if not tokens:
            raise ValueError("lb calc 表达式必须包含至少一个合法光学操作数")
        unsupported_hints = {
            "BFL": "lb calc 不支持 BFL()，请改用 source_kind='formula' 直接引用内置指标 bfl_mm",
            "FNO": "lb calc 不支持 FNO()，请改用 WFNO() 或 formula 引用内置指标",
            "ENPD": "lb calc 不支持 ENPD()，请用光源入瞳或 formula 计算",
            "REAZ": "lb calc 不支持 REAZ()，请改用 REAX()/REAY() 或 TOTR()",
        }
        for t in tokens:
            tu = t.upper()
            if tu in unsupported_hints and re.search(rf"\b{re.escape(t)}\s*\(", expr):
                raise ValueError(unsupported_hints[tu])
        unknown = [t for t in tokens if t not in ALLOWED_CALC_IDENTS and t.upper() not in ALLOWED_CALC_IDENTS
                   and not re.fullmatch(r"[RTK]\d+", t)]
        if unknown:
            raise ValueError(f"表达式包含未在白名单中的标识符: {', '.join(sorted(set(unknown)))}")
        return

    # source_kind == "formula": strict AST check over safe math + known_metric_ids
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"公式语法错误: {exc}")

    for node in ast.walk(tree):
        if isinstance(node, (ast.Expression, ast.BinOp, ast.UnaryOp, ast.Constant, ast.Load)):
            if isinstance(node, ast.Constant) and not isinstance(node.value, (int, float)):
                raise ValueError("公式仅允许数值常量")
            continue
        if isinstance(node, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow, ast.USub, ast.UAdd)):
            continue
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in ALLOWED_FORMULA_FUNCS:
                raise ValueError("公式仅允许白名单数学函数 (abs, sqrt, sin, cos, tan, log, log10, exp, min, max)")
            continue
        if isinstance(node, ast.Name):
            if node.id not in known_metric_ids and node.id not in ALLOWED_FORMULA_FUNCS and node.id != "pi":
                raise ValueError(f"公式引用了未知指标: {node.id}")
            continue
        raise ValueError(f"公式包含不允许的语法节点: {type(node).__name__}")


def eval_safe_formula(expr: str, values: dict[str, float]) -> float:
    """Safely evaluate a validated arithmetic formula over metric values (rejecting div-by-zero / NaN)."""
    tree = ast.parse(expr.strip(), mode="eval")

    def _ev(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return _ev(node.body)
        if isinstance(node, ast.Constant):
            return float(node.value)  # type: ignore[arg-type]
        if isinstance(node, ast.Name):
            if node.id == "pi":
                return math.pi
            if node.id not in values or values[node.id] is None:
                raise ValueError(f"依赖指标 {node.id} 缺测")
            return float(values[node.id])
        if isinstance(node, ast.UnaryOp):
            v = _ev(node.operand)
            return -v if isinstance(node.op, ast.USub) else +v
        if isinstance(node, ast.BinOp):
            a, b = _ev(node.left), _ev(node.right)
            if isinstance(node.op, ast.Add):
                return a + b
            if isinstance(node.op, ast.Sub):
                return a - b
            if isinstance(node.op, ast.Mult):
                return a * b
            if isinstance(node.op, ast.Div):
                if abs(b) < 1e-15:
                    raise ZeroDivisionError("公式分母为零")
                return a / b
            if isinstance(node.op, ast.Pow):
                if abs(b) > 20:
                    raise ValueError("幂次超出安全上限")
                return a ** b
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            fn = ALLOWED_FORMULA_FUNCS[node.func.id]
            args = [_ev(a) for a in node.args]
            return float(fn(*args))
        raise ValueError("不支持的表达式节点")

    res = _ev(tree)
    if not math.isfinite(res):
        raise ValueError("公式计算结果为 NaN/Inf")
    return res


class DeclarativePackPlugin(MetricPlugin):
    """Runtime MetricPlugin backed by declarative CustomMetricRecipe items (user custom or imported .obpack.json)."""

    def __init__(
        self,
        *,
        pack_id: str,
        pack_name: str,
        pack_version: str,
        pack_author: str,
        pack_description: str,
        pack_kind: str,
        recipes: list[CustomMetricRecipe],
        registry_ref: Any = None,
    ):
        self.pack_id = pack_id
        self.pack_name = pack_name
        self.pack_version = pack_version
        self.pack_author = pack_author
        self.pack_description = pack_description
        self.pack_kind = pack_kind  # type: ignore[assignment]
        self.recipes = {r.id: r for r in recipes}
        self._registry = registry_ref

    def specs(self) -> list[MetricSpec]:
        return [
            MetricSpec(
                id=r.id,
                version=r.version,
                pack=self.pack_id,
                name=r.name,
                unit=r.unit,
                description=f"{r.description} [{r.source_kind}: {r.expression}]".strip(),
                layer="custom",
                default_on=False,
                caveat=r.caveat,
            )
            for r in self.recipes.values()
        ]

    def applicable(self, spec: BenchSpec, metric_id: str) -> tuple[bool, str]:
        r = self.recipes.get(metric_id)
        if not r:
            return False, "未找到该指标配方"
        if r.requires_axicon and not has_axicon_surface(spec):
            return False, "该自定义指标仅适用于含轴锥面系统"
        if r.forbids_afocal and spec.source.afocal_image:
            return False, "该自定义指标不适用于无焦像方系统"
        if r.requires_multi_wave and len(spec.source.wavelengths_um) < 2:
            return False, "该自定义指标需要至少 2 个波长"
        return True, ""

    def compute(self, ctx: MetricContext, metric_ids: list[str] | None = None) -> list[MetricResult]:
        wanted = [m for m in (metric_ids or list(self.recipes.keys())) if m in self.recipes]
        results: list[MetricResult] = []
        for mid in wanted:
            if mid in ctx._eval_cache:
                results.append(ctx._eval_cache[mid])
                continue
            r = self.recipes[mid]
            ok, reason = self.applicable(ctx.spec, mid)
            if not ok:
                results.append(
                    MetricResult(
                        metric_id=mid, version=r.version, pack=self.pack_id, name=r.name,
                        value=None, unit=r.unit, status="not_applicable", reason=reason, caveat=r.caveat,
                    )
                )
                ctx._eval_cache[mid] = results[-1]
                continue

            val: float | None = None
            ev_ids: list[str] = []
            err = ""
            ctx._eval_stack.append(mid)
            try:
                if r.source_kind == "lb_calc":
                    # Replace IMA token with actual compiled image surface number
                    expr = re.sub(r"\bIMA\b", str(ctx.compiled.image_surface), r.expression)
                    res = ctx.get_tool("calc", {"expr": expr})
                    if res.get("isError"):
                        err = res.get("text") or "lb calc 计算错误"
                    else:
                        if res.get("evidence"):
                            ev_ids.append(str(res["evidence"]))
                        raw_v = (res.get("data") or {}).get("value")
                        if isinstance(raw_v, list) and len(raw_v) == 1:
                            raw_v = raw_v[0]
                        if isinstance(raw_v, (int, float)) and not isinstance(raw_v, bool) and math.isfinite(raw_v):
                            val = float(raw_v)
                        else:
                            err = "lb calc 返回非标量或空值（缺测不填零）"
                else:
                    dep_vals: dict[str, float] = {}
                    for d in formula_dependencies(r.expression):
                        if d in ctx._eval_stack:
                            cycle = ctx._eval_stack[ctx._eval_stack.index(d):] + [d]
                            raise ValueError(f"自定义指标存在循环依赖: {' -> '.join(cycle)}")
                        dr = ctx._eval_cache.get(d)
                        if dr is None:
                            if d in self.recipes:
                                dr = self.compute(ctx, [d])[0]
                            elif self._registry is not None:
                                dr = next(iter(self._registry.evaluate(ctx, [d])), None)
                            if dr is None:
                                raise ValueError(f"依赖指标 {d} 缺测")
                            ctx._eval_cache[d] = dr
                        ev_ids.extend(dr.evidence_ids)
                        if dr.status == "failed":
                            raise ValueError(f"依赖指标 {d} 计算失败: {dr.reason}")
                        if dr.status == "ok" and dr.value is not None:
                            dep_vals[d] = dr.value
                    val = eval_safe_formula(r.expression, dep_vals)
            except Exception as exc:
                err = str(exc)
            finally:
                ctx._eval_stack.pop()

            results.append(
                MetricResult(
                    metric_id=mid,
                    version=r.version,
                    pack=self.pack_id,
                    name=r.name,
                    value=round(val, 6) if val is not None else None,
                    unit=r.unit,
                    status="ok" if val is not None else "failed",
                    reason="" if val is not None else err,
                    qualifiers={"source_kind": r.source_kind, "expression": r.expression},
                    evidence_ids=sorted(set(ev_ids)),
                    caveat=r.caveat,
                )
            )
            ctx._eval_cache[mid] = results[-1]
        return results


class CustomMetricStore:
    """Manages user custom recipes and portable imported .obpack.json packs."""

    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.custom_file = data_dir / "custom_metrics.json"
        self.packs_dir = data_dir / "imported_packs"
        self.packs_dir.mkdir(parents=True, exist_ok=True)

    def load_custom_recipes(self) -> list[CustomMetricRecipe]:
        if not self.custom_file.exists():
            return []
        try:
            raw = json.loads(self.custom_file.read_text(encoding="utf-8"))
            return [CustomMetricRecipe(**item) for item in raw]
        except Exception:
            return []

    def save_custom_recipe(self, recipe: CustomMetricRecipe) -> list[CustomMetricRecipe]:
        items = [r for r in self.load_custom_recipes() if r.id != recipe.id]
        items.append(recipe)
        self.custom_file.write_text(
            json.dumps([r.model_dump() for r in items], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return items

    def delete_custom_recipe(self, metric_id: str) -> list[CustomMetricRecipe]:
        items = [r for r in self.load_custom_recipes() if r.id != metric_id]
        self.custom_file.write_text(
            json.dumps([r.model_dump() for r in items], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return items

    def load_imported_packs(self) -> list[dict[str, Any]]:
        packs = []
        for p in sorted(self.packs_dir.glob("*.obpack.json")):
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                recipes = [CustomMetricRecipe(**r) for r in d.get("recipes", [])]
                packs.append({
                    "pack_id": d["pack_id"],
                    "pack_name": d["pack_name"],
                    "version": d.get("version", "1.0.0"),
                    "author": d.get("author", "Community"),
                    "description": d.get("description", ""),
                    "recipes": recipes,
                    "file": p.name,
                })
            except Exception:
                continue
        return packs

    def validate_pack(self, raw_data: dict[str, Any], known_metric_ids: set[str]) -> list[CustomMetricRecipe]:
        pack_id = str(raw_data.get("pack_id", "")).strip()
        if not re.match(r"^[a-z][a-z0-9_]{1,40}$", pack_id):
            raise ValueError("pack_id 必须是小写字母开头的字母/数字/下划线标识")
        recipes_raw = raw_data.get("recipes")
        if not isinstance(recipes_raw, list) or not recipes_raw:
            raise ValueError("专项包内至少需要包含 1 条指标配方")

        validated = [CustomMetricRecipe(**{**item, "pack": pack_id}) for item in recipes_raw]
        new_ids = {r.id for r in validated}
        if len(new_ids) != len(validated):
            raise ValueError("专项包内指标 ID 重复")
        # Converting a saved personal recipe to a pack preserves its identity.
        # Only an exact copy (apart from pack ownership) qualifies.
        by_id = {r.id: r for r in validated}
        existing = []
        owned = set()
        for rec in self.load_custom_recipes():
            if rec.model_copy(update={"pack": pack_id}) == by_id.get(rec.id):
                owned.add(rec.id)
            else:
                existing.append(rec)
        for pack in self.load_imported_packs():
            if pack["pack_id"] == pack_id:
                owned.update(r.id for r in pack["recipes"])
            else:
                existing.extend(pack["recipes"])
        reserved = (known_metric_ids - owned) | {r.id for r in existing}
        if conflicts := new_ids & reserved:
            raise ValueError(f"指标 ID 已被占用: {', '.join(sorted(conflicts))}")
        available = reserved | new_ids
        for rec in validated:
            validate_recipe_safety(rec, available)
        graph = TopologicalSorter()
        for rec in existing + validated:
            if rec.source_kind == "formula":
                graph.add(rec.id, *formula_dependencies(rec.expression))
        try:
            graph.prepare()
        except CycleError as exc:
            raise ValueError(f"自定义指标存在循环依赖: {' -> '.join(exc.args[1])}") from exc
        return validated

    def import_pack_json(self, raw_data: dict[str, Any], known_metric_ids: set[str]) -> dict[str, Any]:
        """Validate and install an .obpack.json pack into imported_packs/."""
        validated = self.validate_pack(raw_data, known_metric_ids)
        pack_id = validated[0].pack
        pack_name = str(raw_data.get("pack_name", pack_id)).strip()
        pack_obj = {
            "format": "opticbench_metric_pack_v1",
            "pack_id": pack_id,
            "pack_name": pack_name,
            "version": str(raw_data.get("version", "1.0.0")),
            "author": str(raw_data.get("author", "User")),
            "description": str(raw_data.get("description", "")),
            "recipes": [r.model_dump() for r in validated],
        }
        out_path = self.packs_dir / f"{pack_id}.obpack.json"
        tmp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.packs_dir, delete=False)
        try:
            with tmp:
                json.dump(pack_obj, tmp, ensure_ascii=False, indent=2)
            os.replace(tmp.name, out_path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
        return pack_obj

    @staticmethod
    def build_obpack_json(
        pack_id: str,
        pack_name: str,
        description: str,
        author: str,
        recipes: list[CustomMetricRecipe],
    ) -> dict[str, Any]:
        if not re.match(r"^[a-z][a-z0-9_]{1,40}$", pack_id):
            raise ValueError("专项包 ID 必须是小写字母/数字/下划线，如 lightsheet_pack")
        if not recipes:
            raise ValueError("至少选择 1 个自定义指标才能打包为专项包")
        return {
            "format": "opticbench_metric_pack_v1",
            "pack_id": pack_id,
            "pack_name": pack_name,
            "version": "1.0.0",
            "author": author or "User",
            "description": description,
            "recipes": [{**r.model_dump(), "pack": pack_id} for r in recipes],
        }

    @staticmethod
    def generate_python_plugin_code(pack_obj: dict[str, Any]) -> str:
        """Convert declarative recipes into a clean open-source Python MetricPlugin file."""
        class_name = "".join(part.capitalize() for part in pack_obj["pack_id"].split("_")) + "Pack"
        recipes_json = json.dumps(pack_obj["recipes"], ensure_ascii=False, indent=4)
        return f'''"""Auto-generated OpticBench Metric Plugin Pack: {pack_obj["pack_name"]}.

Drop this file into `opticbench/metrics/packs/` to register it permanently,
or extend `compute()` with custom optical physics algorithms.
"""

from __future__ import annotations

from ..base import CustomMetricRecipe
from ..custom_store import DeclarativePackPlugin

PACK_RECIPES = [CustomMetricRecipe(**r) for r in {recipes_json}]


class {class_name}(DeclarativePackPlugin):
    def __init__(self, registry_ref=None):
        super().__init__(
            pack_id={pack_obj["pack_id"]!r},
            pack_name={pack_obj["pack_name"]!r},
            pack_version={pack_obj.get("version", "1.0.0")!r},
            pack_author={pack_obj.get("author", "Community")!r},
            pack_description={pack_obj.get("description", "")!r},
            pack_kind="builtin",
            recipes=PACK_RECIPES,
            registry_ref=registry_ref,
        )
'''
