"""Deterministic optical checks on physical, uniformly sampled intensity planes."""

from typing import Any, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from .store import digest


class DiagnosticFinding(BaseModel):
    code: str
    level: Literal["INFO", "WARN", "BLOCK"]
    metric: str
    value: float
    threshold: float | None
    message: str


class DiagnosticReport(BaseModel):
    passed: bool
    regime: str
    blocking_codes: list[str]
    warning_codes: list[str]
    metrics: dict[str, Any]
    findings: list[DiagnosticFinding]
    digest: str

    def compact(self):
        return self.model_dump(exclude={"findings"})


class DiagnosticPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    warn: float | None = Field(default=None, ge=0)
    block: float | None = Field(default=None, ge=0)


def _limits(regime, max_edge, overrides):
    edge, ceiling = {
        "general": (0.09, 0.16),
        "gaussian_spot": (0.035, 0.05),
        "bessel_ring": (0.16, 0.35),
    }[regime]
    if max_edge is not None:
        edge = max_edge if regime == "bessel_ring" else min(edge, max_edge)
    if not 0 <= edge <= ceiling:
        raise ValueError("Boundary energy exceeds the host ceiling")
    ring = regime == "bessel_ring"
    defaults = {
        "boundary_energy_fraction": (0.8 * edge, edge),
        "boundary_gradient_ratio": (0.15 if ring else 0.08, 0.65 if ring else 0.4),
        "saturation_fraction": (0.02, 0.25),
        "centroid_offset_ratio": (0.12, 0.75),
        "peak_centroid_ratio": (0.35, 2),
        "azimuthal_variance": (0.08 if ring else 0.04, 0.75),
        "high_freq_spectrum_ratio": (0.08, 0.4),
        "multi_resolution_delta": (0.1, 0.5),
        "axial_continuity_max_jump": (0.45, 1.5),
    }
    policies = {k: {"warn": w, "block": b} for k, (w, b) in defaults.items()}
    for k, v in (overrides or {}).items():
        policies.setdefault(k, {}).update(v)
    limits = {k: DiagnosticPolicy.model_validate(v) for k, v in policies.items()}
    for name in ("boundary_energy_fraction", "saturation_fraction", "high_freq_spectrum_ratio"):
        block = limits[name].block
        if block is None or block > defaults[name][1]:
            raise ValueError("Cannot weaken mandatory diagnostic: " + name)
    return limits


def _center(a, x, y):
    total = a.sum()
    cx, cy = (a.sum(axis=0) @ x) / total, (a.sum(axis=1) @ y) / total
    r = np.hypot(x - cx, y[:, None] - cy).ravel()
    order = np.argsort(r)
    cumulative = np.cumsum(a.ravel()[order])
    radii = r[order[np.searchsorted(cumulative, total * np.array([0.5, 0.8, 0.9]))]]
    return cx, cy, radii


def _angular(a, x, y, cx, cy, pitch):
    # Sample complete circles; avoid conflating radial falloff with asymmetry.
    radius = min(cx - x[0], x[-1] - cx, cy - y[0], y[-1] - cy)
    r = np.arange(pitch, radius, pitch)[:, None]
    theta = np.arange(96) * (2 * np.pi / 96)
    u = (cx - x[0] + r * np.cos(theta)) / pitch
    v = (cy - y[0] + r * np.sin(theta)) / (y[1] - y[0])
    j = np.clip(u.astype(int), 0, len(x) - 2)
    i = np.clip(v.astype(int), 0, len(y) - 2)
    du, dv = u - j, v - i
    rings = (1 - dv) * ((1 - du) * a[i, j] + du * a[i, j + 1]) + dv * (
        (1 - du) * a[i + 1, j] + du * a[i + 1, j + 1]
    )
    power = (rings**2).sum()
    return np.square(rings - rings.mean(axis=1, keepdims=True)).sum() / power if power else 0.0


def _grid(grid):
    if isinstance(grid, dict):
        return tuple(np.asarray(grid[k], dtype=float) for k in ("intensity", "x_um", "y_um"))
    a = np.asarray(grid, dtype=float)
    return a, np.linspace(-1, 1, a.shape[-1]), np.linspace(-1, 1, a.shape[-2])


def _uniform(x, y):
    return (all(t.ndim == 1 and t.size >= 3 and np.isfinite(t).all()
                and (np.diff(t) > 0).all() for t in (x, y))
            and all(np.allclose(np.diff(t), x[1] - x[0], rtol=1e-4, atol=1e-10) for t in (x, y)))


def _covers(x, y, u, v):
    return (_uniform(u, v) and u[0] <= x[0] and u[-1] >= x[-1]
            and v[0] <= y[0] and v[-1] >= y[-1])


def _same_z(z, other):
    other = np.atleast_1d(np.asarray(other, dtype=float))
    return (other.ndim == 1 and other.shape == z.shape and np.isfinite(other).all()
            and (np.diff(other) > 0).all() and np.allclose(other, z, atol=1e-10, rtol=0))


def compute_multi_resolution_delta(coarse_grid, fine_grid):
    """Compare unit-mass shapes on the coarse coordinates; drift uses native grids."""
    a, x, y = _grid(coarse_grid)
    b, u, v = _grid(fine_grid)
    if isinstance(coarse_grid, dict) and isinstance(fine_grid, dict):
        z = np.atleast_1d(np.asarray(coarse_grid.get("z_mm", 0), dtype=float))
        if z.size != 1 or not _same_z(z, fine_grid.get("z_mm", 0)):
            raise ValueError("Mismatched refinement positions")
    if (not _uniform(x, y) or not _covers(x, y, u, v)
            or a.shape != (y.size, x.size) or b.shape != (v.size, u.size)):
        raise ValueError("Invalid refinement grid")
    horizontal = np.array([np.interp(x, u, row) for row in b])
    sampled = np.array([np.interp(y, v, col) for col in horizontal.T]).T
    if not sampled.sum() > 0:
        raise ValueError("No refinement energy within the coarse sampling grid")
    p, q = a / a.sum(), sampled / sampled.sum()
    r = _center(a, x, y)[2][0]
    s = _center(b, u, v)[2][0]
    return {
        "l1": float(np.abs(p - q).sum()),
        "l2": float(np.linalg.norm(p - q) / np.linalg.norm(p)),
        "peak_relative_drift": float(abs(a.max() - b.max()) / max(a.max(), b.max())),
        "r50_relative_drift": float(abs(r - s) / max(r, s, x[1] - x[0])),
    }


def _plane(a, x, y, pitch):
    cx, cy, (r50, r80, r90) = _center(a, x, y)
    i, j = np.unravel_index(a.argmax(), a.shape)
    offset = np.hypot(cx, cy)
    separation = np.hypot(x[j] - cx, y[i] - cy)
    k = max(1, min(a.shape) // 20)
    edge = np.ones_like(a, dtype=bool)
    edge[k:-k, k:-k] = False
    grad = np.hypot(*np.gradient(a / a.max()))
    fx, fy = np.fft.fftfreq(len(x)), np.fft.fftfreq(len(y))
    spectrum = np.abs(np.fft.fft2(a / a.max())) ** 2
    spectrum[0, 0] = 0
    high = spectrum[np.hypot(fx, fy[:, None]) >= 0.375].sum()
    metrics = {
        "saturation_fraction": np.mean(a >= 0.9999 * a.max()),
        "boundary_energy_fraction": a[edge].sum() / a.sum(),
        "boundary_gradient_ratio": grad[edge].mean() / max(grad[~edge].max(), 1e-15),
        "centroid_offset_um": offset,
        "centroid_offset_ratio": offset / (min(np.ptp(x), np.ptp(y)) / 2),
        "peak_centroid_distance_um": separation,
        "peak_centroid_ratio": separation / max(r50, pitch),
        "azimuthal_variance": _angular(a / a.max(), x, y, cx, cy, pitch),
        "high_freq_spectrum_ratio": high / spectrum.sum() if spectrum.sum() else 0.0,
        "r50_um": r50,
        "r80_um": r80,
        "r90_um": r90,
    }
    return metrics, (a.max(), cx, cy, r50)


def diagnose_optical_stack(
    intensity,
    x_um,
    y_um,
    z_mm=None,
    *,
    regime="general",
    max_edge=None,
    policy_overrides=None,
    reference_highres=None,
) -> DiagnosticReport:
    findings = []
    metrics = {}

    def finding(name, level, value, limit=None):
        findings.append(
            DiagnosticFinding(
                code=name,
                metric=name,
                level=level,
                value=value,
                threshold=limit,
                message=f"{name}: {value:.5g} ({level})",
            )
        )

    a, x, y = (np.asarray(t, dtype=float) for t in (intensity, x_um, y_um))
    if a.ndim not in (2, 3):
        finding("invalid_shape", "BLOCK", 0, 1)
        return _report(regime, metrics, findings)
    limits = _limits(regime, max_edge, policy_overrides)
    if a.ndim == 2:
        a = a[None]
    z = np.arange(len(a)) if z_mm is None else np.atleast_1d(np.asarray(z_mm, dtype=float))
    shape = (
        a.ndim == 3
        and len(a) > 0
        and x.ndim == y.ndim == 1
        and min(x.size, y.size) >= 3
        and a.shape == (z.size, y.size, x.size)
        and z.ndim == 1
    )
    valid_grid = bool(
        shape
        and _uniform(x, y) and np.isfinite(z).all() and (np.diff(z) > 0).all()
    )
    with np.errstate(invalid="ignore", over="ignore"):
        energy = a.sum(axis=(-2, -1)) if shape else np.array([0.0])
        checks = {
            "all_finite": bool(np.isfinite(a).all()),
            "non_negative": bool((a >= 0).all()),
            "positive_energy": bool(np.isfinite(energy).all() and (energy > 0).all()),
            "uniform_grid": valid_grid,
        }
    metrics.update(checks)
    for name, ok in checks.items():
        if not ok:
            finding(name, "BLOCK", 0, 1)
    if reference_highres is not None and not findings:
        try:
            fine, u, v = _grid(reference_highres)
            rz = z
            if isinstance(reference_highres, dict):
                rz = reference_highres.get("z_mm", z if z_mm is None else None)
            else:
                u = np.linspace(x[0], x[-1], fine.shape[-1])
                v = np.linspace(y[0], y[-1], fine.shape[-2])
            if fine.ndim == 2:
                fine = fine[None]
            valid = (_covers(x, y, u, v) and _same_z(z, rz)
                     and fine.shape == (len(a), v.size, u.size) and np.isfinite(fine).all()
                     and (fine >= 0).all() and np.isfinite(fine.sum()) and (fine.sum(axis=(1, 2)) > 0).all())
        except (KeyError, IndexError, ValueError, TypeError):
            valid = False
        if not valid:
            finding("invalid_refinement", "BLOCK", 0, 1)
    if not findings:
        pitch = x[1] - x[0]
        metrics.update(total_energy=float(energy.min()), axial_continuity_max_jump=0.0)
        previous = None
        for idx, plane in enumerate(a):
            values, current = _plane(plane, x, y, pitch)
            if previous is not None:
                p, cx, cy, r = previous
                q, dx, dy, s = current
                values["axial_continuity_max_jump"] = max(
                    abs(p - q) / max(p, q), np.hypot(cx - dx, cy - dy) / max(r, s, pitch)
                )
            previous = current
            if reference_highres is not None:
                try:
                    drift = compute_multi_resolution_delta(
                        {"intensity": plane, "x_um": x, "y_um": y},
                        {"intensity": fine[idx], "x_um": u, "y_um": v}
                    )
                except ValueError:
                    finding("invalid_refinement", "BLOCK", 0, 1)
                    break
                values["multi_resolution_delta"] = max(drift.values())
                values.update({"resolution_" + k: val for k, val in drift.items()})
            for name, val in values.items():
                metrics[name] = max(metrics.get(name, 0.0), float(val))
        for name, val in metrics.items():
            if isinstance(val, bool):
                continue
            policy = limits.get(name, DiagnosticPolicy())
            for level, limit in (("BLOCK", policy.block), ("WARN", policy.warn), ("INFO", None)):
                if limit is None and level != "INFO":
                    continue
                if limit is None or val > limit:
                    finding(name, level, val, limit)
                    break
    return _report(regime, metrics, findings)


def _report(regime, metrics, findings):
    blocks = [f.code for f in findings if f.level == "BLOCK"]
    payload = {
        "passed": not blocks,
        "regime": regime,
        "metrics": metrics,
        "blocking_codes": blocks,
        "warning_codes": [f.code for f in findings if f.level == "WARN"],
        "findings": [f.model_dump() for f in findings],
    }
    return DiagnosticReport(**payload, digest=digest(payload))


def diagnose(data, contract, reference=None):
    return diagnose_optical_stack(
        data["intensity"],
        data["x_um"],
        data["y_um"],
        data.get("z_mm"),
        regime=contract.get("diagnostic_regime", "general"),
        max_edge=contract.get("max_edge"),
        policy_overrides=contract.get("diagnostic_policy"),
        reference_highres=reference,
    )
