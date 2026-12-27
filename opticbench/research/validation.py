"""Checks independent of the probe's self-reported success."""

import math
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .diagnostics import _limits
from .comparison import acquisition_capability, is_normalization_allowed, ComparisonContract, MetricSpec, NormalizationPolicy
from ..models import SweepAxis


class Contract(BaseModel):
    model_config = ConfigDict(
        extra="forbid", allow_inf_nan=False, str_strip_whitespace=True
    )
    metrics_spec: list[MetricSpec] = Field(default_factory=list)
    comparison_contract: ComparisonContract | None = None
    normalization_policy: NormalizationPolicy = "peak_normalized"
    diagnostic_regime: Literal["gaussian_spot", "bessel_ring", "general"] = "general"
    diagnostic_policy: dict[str, Any] = Field(default_factory=dict)
    parent_id: str = Field(default="", pattern="^([0-9a-f]{32})?$")
    goal: Literal["trend", "min", "max"] = "trend"
    propagation: Literal["huygens", "pop"] = "huygens"
    beam: Literal["gaussian", "tophat"] = "gaussian"
    waist_mm: float = Field(default=1, gt=0.001, le=500)
    input_width_mm: float = Field(default=6, gt=0.01, le=1000)
    ray_rings: int = Field(default=0, ge=0, le=3)
    min_ray_fraction: float = Field(default=0, ge=0, le=1)
    reference: Literal[
        "custom",
        "sidelobe_ratio",
        "second_moment_x",
        "variance_x",
        "centroid_x",
        "fwhm_x",
        "peak",
        "sigma_x",
    ] = "custom"
    reference_values: list[float | None] = Field(default_factory=list, max_length=3)
    reference_basis: str = Field(default="", max_length=600)
    boundary_required: bool = False
    fixed_detector: bool = False
    focus: Literal["fixed", "best_z_min", "best_z_max"] = "fixed"
    engine_seconds: int = Field(default=600, ge=1, le=3600)
    question: str = Field(min_length=3, max_length=1000)
    hypothesis: str = Field(min_length=3, max_length=1000)
    controls: str = Field(min_length=3, max_length=1000)
    scope: Literal["beam_psf", "imaging"]
    backend: Literal["zemax", "lensbench"]
    axis: SweepAxis
    metric: str = Field(min_length=2, max_length=500)
    unit: str = Field(min_length=1, max_length=40)
    atol: float = Field(ge=0)
    rtol: float = Field(ge=0, lt=1)
    max_edge: float = Field(gt=0, lt=1)
    pixels: Literal[32, 64, 128] = 64
    pupil: Literal[32, 64, 128] = 64
    pitch_um: float = Field(gt=0, le=500)
    z_mm: list[float] = Field(min_length=1, max_length=21)
    plane_budget: int = Field(default=128, ge=1, le=512)

    @model_validator(mode="after")
    def valid(self):
        _limits(self.diagnostic_regime, self.max_edge, self.diagnostic_policy)
        cap = acquisition_capability(self.propagation, self.backend)
        if not is_normalization_allowed(cap, self.normalization_policy) or (
            self.comparison_contract and not is_normalization_allowed(cap, self.comparison_contract.normalization_policy)
        ):
            raise ValueError("normalization_incompatible: acquisition supports " + cap)
        if self.fixed_detector and not (
            self.axis.target == "element" and self.axis.param == "spacing_before_mm"
        ):
            raise ValueError("固定探测器联动仅支持元件间距")
        if self.focus != "fixed" and (
            len(self.z_mm) < 3 or self.axis.target == "image_plane"
        ):
            raise ValueError("逐点调焦须至少三个 z 面且不以像距作变量")
        if self.propagation == "pop":
            if self.backend != "zemax" or self.scope != "beam_psf" or self.pixels < 64:
                raise ValueError(
                    "capability_missing: POP 只支持 Zemax 光束传播，至少64采样"
                )
            if self.input_width_mm <= 2 * self.waist_mm:
                raise ValueError("入射窗口过小")
        if self.backend == "lensbench" and self.pupil > 64:
            raise ValueError(
                "LensBench 后端 pupil 上限为 64（validate 加密复核需 2×pupil ≤ 128），请将 pupil 设为 32 或 64"
            )
        if self.min_ray_fraction and not self.ray_rings:
            raise ValueError("须启用光线采样")
        if self.reference == "custom" and (
            len(self.reference_values) != 3
            or len(self.reference_basis) < 5
            or all(v is None for v in self.reference_values[:2])
        ):
            raise ValueError("自定义测法须预注册三个独立参考答案与依据；不可测写 null")
        if self.z_mm != sorted(set(self.z_mm)) or max(map(abs, self.z_mm)) > 500:
            raise ValueError("z_mm 应严格递增，范围 ±500 mm")
        if self.axis.start == self.axis.stop or not all(
            map(math.isfinite, (self.axis.start, self.axis.stop))
        ):
            raise ValueError("须指定非零有限参数范围")
        return self


def settings(c, field, wave):
    base = dict(
        field=field,
        wave=wave,
        **{k: c[k] for k in ("pixels", "pupil", "pitch_um", "z_mm")},
    )
    base.update(
        {
            k: c[k]
            for k in ("propagation", "beam", "waist_mm", "input_width_mm", "ray_rings")
        }
    )
    yield "base", base
    yield "pixel", dict(base, pixels=2 * c["pixels"], pitch_um=c["pitch_um"] / 2)
    yield "window", dict(base, pixels=2 * c["pixels"])
    if c["propagation"] == "huygens":
        yield "pupil", dict(base, pupil=2 * c["pupil"])
    else:
        # POP couples the propagation and image grid. Check input clipping separately.
        yield "input", dict(base, input_width_mm=c["input_width_mm"] * 1.25)
    zs = c["z_mm"]
    if len(zs) > 1:
        yield (
            "axial",
            dict(base, z_mm=sorted(zs + [(a + b) / 2 for a, b in zip(zs, zs[1:])])),
        )


def check(c, ref, rows):
    failures = []
    relaxed = c.get("diagnostic_regime") == "bessel_ring" and c["max_edge"] > 0.16
    if relaxed:
        required = ["pixel", "window"]
        if c.get("propagation", "huygens") == "huygens":
            required.append("pupil")
        failures.extend(tag + ": 缺少收敛复核" for tag in required if tag not in rows)
    for tag, row in rows.items():
        if row["edge"] > c["max_edge"]:
            failures.append(tag + ": 窗口边缘能量超过约定，扩大视窗")
        tolerance = c["atol"] + c["rtol"] * abs(row["metric"])
        if relaxed:
            tolerance = c["atol"] + min(c["rtol"], 0.10) * abs(ref)
        if not abs(row["metric"] - ref) <= tolerance:
            failures.append(tag + ": 指标漂移超出容差")
    return failures
