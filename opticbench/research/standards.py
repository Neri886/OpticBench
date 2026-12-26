"""Independent numerical fixtures, provenance and constrained plot output."""

import math
import sys
from importlib.metadata import version, PackageNotFoundError
import numpy as np
from ..harness.sandbox import run_python_sandbox
from .store import digest


def runtime():
    deps = {"python": sys.version.split()[0], "protocol": 2}
    for name in ("numpy", "scipy"):
        try:
            deps[name] = version(name)
        except PackageNotFoundError:
            deps[name] = None
    return deps


def probe_hash(code):
    return digest([code, runtime()])


def finite(x):
    return type(x) in (int, float) and math.isfinite(x)


def multi_metrics(out, c) -> dict[str, float]:
    values = out.get("metrics", {})
    declared = c.get("metrics_spec", [])
    if not isinstance(values, dict) or not all(isinstance(k, str) and finite(v) for k, v in values.items()):
        raise ValueError("RESULT.metrics must contain finite scalars")
    for spec in declared:
        if spec["name"] not in values:
            raise ValueError("Missing metric: " + spec["name"])
    return {k: float(v) for k, v in values.items()}


def scalar(out, c, z=None):
    if c["focus"] != "fixed" and z is not None:
        curve = out.get("through_focus", []) if isinstance(out, dict) else []
        if (
            not isinstance(curve, list)
            or len(curve) != len(z)
            or not all(map(finite, curve))
        ):
            raise ValueError("须返回所有 z 位置的 through_focus 标量列表")
        best = (min if c["focus"] == "best_z_min" else max)(curve)
        if best in (curve[0], curve[-1]) or curve.count(best) != 1:
            raise ValueError("调焦峰未包围或多解")
        if out.get("metric") != best:
            raise ValueError("metric 必须为调焦曲线极值")
    if (
        not isinstance(out, dict)
        or out.get("valid", True) is not True
        or not finite(out.get("metric"))
    ):
        raise ValueError("测量缺失，须返回有限 metric；无极值等情况拒算而不是补零")
    if c["boundary_required"] and out.get("bounded") is not True:
        raise ValueError("未见两端边界，只能报告界限")
    return out["metric"]


def plots(out):
    rows = out.get("plot_specs", [])
    if not isinstance(rows, list) or len(rows) > 2:
        raise ValueError("最多两张诊断图")
    checked = []
    for row in rows:
        x, y = row["x"], row["y"]
        if not (
            isinstance(x, list)
            and isinstance(y, list)
            and 2 <= len(x) == len(y) <= 256
            and all(map(finite, x + y))
        ):
            raise ValueError("曲线需要2–256对有限样本")
        checked.append(dict(x=x, y=y, label=str(row.get("label", ""))[:80]))
    return checked


def _j0(u):
    theta = np.linspace(0.0, math.pi, 64, endpoint=False)
    return np.cos(np.asarray(u)[..., None] * np.sin(theta)).mean(axis=-1)


def _j1(u):
    # -J0'(u), using the same pi-periodic quadrature.
    theta = np.linspace(0.0, math.pi, 64, endpoint=False)
    return (np.sin(np.asarray(u)[..., None] * np.sin(theta)) * np.sin(theta)).mean(axis=-1)


def _fixtures(x, c):
    if c["reference"] == "sidelobe_ratio":
        r = np.hypot(x, x[:, None])
        yield _j0(0.25 * r) ** 2, 0.1622151308266857
        u = 0.25 * np.hypot(x - 3.0, x[:, None] + 2.0)
        airy = np.divide(2 * _j1(u), u, out=np.ones_like(u), where=u != 0)
        yield 2.5 * airy**2, 0.017497667
        yield np.exp(-r**2 / (2 * 3.0**2)), None
        yield np.ones_like(r), None
        return
    for i, (center, sigma, amp) in enumerate([(0, 2, 1), (3, 3, 2), (0, 0, 1)]):
        a = (
            np.exp(-((x - center) ** 2 + x[:, None] ** 2) / (2 * sigma**2)) * amp
            if sigma
            else np.ones((128, 128))
        )
        expected = dict(
            variance_x=sigma**2 if sigma else np.var(x),
            second_moment_x=sigma**2 + center**2 if sigma else np.mean(x * x),
            sigma_x=sigma if sigma else np.std(x),
            fwhm_x=math.sqrt(8 * math.log(2)) * sigma if sigma else None,
            centroid_x=center if sigma else np.mean(x),
            peak=amp,
        )
        ref = c["reference"]
        target = c["reference_values"][i] if ref == "custom" else expected[ref]
        yield a, target


def references(code, c):
    """Never use the candidate to generate its own answer."""
    x = (np.arange(128) - 64) * 0.5
    zs = np.array(c["z_mm"], dtype=float)
    checks = []
    atol, rtol = c["atol"], c["rtol"]
    if c["reference"] == "sidelobe_ratio":
        atol, rtol = min(atol, 0.015), min(rtol, 0.15)
    for i, (a, target) in enumerate(_fixtures(x, c)):
        data = dict(intensity=np.stack([a] * len(zs)), x_um=x, y_um=x, z_mm=zs)
        result = run_python_sandbox(code, dataset=data, timeout_s=15)
        out = result["result"]
        if not result["ok"]:
            raise ValueError("合成参考执行异常：" + result["stderr"][:350])
        if target is None:
            if (
                not isinstance(out, dict)
                or out.get("valid") is not False
                or out.get("metric") is not None
            ):
                raise ValueError("参考场不可测时须返回 {'valid':False}，不能补零")
            actual = None
        else:
            actual = scalar(out, c)
            if abs(actual - target) > atol + rtol * abs(target):
                raise ValueError(f"合成场{i + 1}不通过：实得{actual}，参考{target}")
        checks.append(dict(fixture=i + 1, target=target, actual=actual))
    return checks
