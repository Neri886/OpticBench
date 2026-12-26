"""Base types and plugin protocol for extensible optical evaluation metrics."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from ..compiler import CompiledBench
from ..models import BenchSpec


class MetricSpec(BaseModel):
    id: str
    version: str = "1.0.0"
    pack: str
    name: str
    unit: str = ""
    description: str = ""
    layer: Literal["general", "geometric", "wave", "custom"] = "general"
    default_on: bool = False
    is_legacy: bool = False
    caveat: str = ""
    required_tools: list[str] = Field(default_factory=list)


class MetricPackMeta(BaseModel):
    id: str
    name: str
    version: str = "1.0.0"
    author: str = "OpticBench"
    description: str = ""
    kind: Literal["builtin", "imported_pack", "user_custom"] = "builtin"
    metrics: list[MetricSpec] = Field(default_factory=list)


class MetricResult(BaseModel):
    metric_id: str
    version: str = "1.0.0"
    pack: str = "general"
    name: str = ""
    value: float | None = None
    unit: str = ""
    status: Literal["ok", "not_applicable", "failed"] = "ok"
    reason: str = ""
    qualifiers: dict[str, Any] = Field(default_factory=dict)
    evidence_ids: list[str] = Field(default_factory=list)
    is_legacy: bool = False
    caveat: str = ""


class CustomMetricRecipe(BaseModel):
    """Safe declarative metric recipe created by user or AI assistant (no arbitrary Python eval)."""
    id: str = Field(pattern=r"^[a-z][a-z0-9_]{0,48}$")
    name: str = Field(min_length=1, max_length=80)
    unit: str = Field(default="", max_length=24)
    description: str = Field(default="", max_length=300)
    pack: str = Field(default="custom_user", pattern=r"^[a-z][a-z0-9_]{1,40}$")
    version: str = "1.0.0"
    source_kind: Literal["lb_calc", "formula"] = "lb_calc"
    # For lb_calc: whitelisted LensBench operand expression, e.g. "REAY(IMA, Hy=0, Py=1) - REAY(IMA, Hy=0, Py=0.5)"
    # For formula: safe arithmetic expression over existing metric_ids, e.g. "bessel_geo_span_mm / (bessel_wave_fwhm_um / 1000)"
    expression: str = Field(min_length=1, max_length=400)
    # Optional applicability constraints
    requires_axicon: bool = False
    forbids_afocal: bool = False
    requires_multi_wave: bool = False
    caveat: str = ""


@dataclass
class MetricContext:
    spec: BenchSpec
    compiled: CompiledBench
    worker: Any  # LensBenchMcpWorker
    job_dir: Path
    tool_cache: dict[str, dict[str, Any]] = field(default_factory=dict)
    field_index: int = 0
    mtf_freq_lpmm: float = 30.0
    psf_sampling: int = 64
    enable_wave_layer: bool = False
    wave_z_planes: int = 7
    _eval_stack: list[str] = field(default_factory=list)
    _eval_cache: dict[str, MetricResult] = field(default_factory=dict)

    def get_tool(self, tool_name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        """Lazy cached MCP tool call within the current compiled lens session."""
        key = f"{tool_name}:{sorted((args or {}).items())}"
        if key not in self.tool_cache:
            res = self.worker.run_session_batch(
                self.compiled.lens_text,
                self.job_dir,
                [(tool_name, args or {})],
            )[0]
            self.tool_cache[key] = res
        return self.tool_cache[key]


class MetricPlugin(ABC):
    """Abstract base class for pluggable optical metric packs (open-source extension point)."""

    pack_id: str = ""
    pack_name: str = ""
    pack_version: str = "1.0.0"
    pack_author: str = "OpticBench"
    pack_description: str = ""
    pack_kind: Literal["builtin", "imported_pack", "user_custom"] = "builtin"

    @abstractmethod
    def specs(self) -> list[MetricSpec]:
        """Declare all metrics provided by this pack."""

    def meta(self) -> MetricPackMeta:
        return MetricPackMeta(
            id=self.pack_id,
            name=self.pack_name,
            version=self.pack_version,
            author=self.pack_author,
            description=self.pack_description,
            kind=self.pack_kind,
            metrics=self.specs(),
        )

    def applicable(self, spec: BenchSpec, metric_id: str) -> tuple[bool, str]:
        """Return (is_applicable, reason_if_not)."""
        return True, ""

    @abstractmethod
    def compute(self, ctx: MetricContext, metric_ids: list[str] | None = None) -> list[MetricResult]:
        """Compute requested metrics (or all metrics in this pack if metric_ids is None)."""


def has_axicon_surface(spec: BenchSpec) -> bool:
    for el in spec.elements:
        if el.kind == "axicon":
            return True
        for s in el.surfaces:
            if s.surf_type == "oddasph" and abs(s.asphere_coeffs.get("a1", 0.0)) > 1e-6:
                return True
    return False
