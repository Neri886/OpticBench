"""Canonical optical bench intermediate representation (BenchSpec) and API schemas."""

from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, Field, field_validator, model_validator


class FieldPoint(BaseModel):
    x: float = 0.0
    y: float = 0.0
    weight: float = Field(default=1.0, gt=0)


class SourceSpec(BaseModel):
    wavelengths_um: list[float] = Field(default_factory=lambda: [0.532], min_length=1)
    wavelength_weights: list[float] | None = None
    primary_index: int = Field(default=0, ge=0)
    aperture_type: Literal["EPD", "NA", "FNO", "float"] = "EPD"
    aperture_value: float = Field(default=12.7, gt=0)
    apodization_type: Literal["uniform", "gaussian", "cosine_cubed"] = "uniform"
    apodization_factor: float = Field(default=0.0, ge=0.0, le=20.0)
    object_distance_mm: float | Literal["inf"] = "inf"
    field_type: Literal["angle", "object_height", "paraxial_image_height", "real_image_height"] = "angle"
    fields: list[FieldPoint] = Field(default_factory=lambda: [FieldPoint(x=0.0, y=0.0)])
    ray_aim: Literal["off", "real", "robust", "real_stop"] = "off"
    telecentric: bool = False
    afocal_image: bool = False

    def effective_wavelength_weights(self) -> list[float]:
        if self.wavelength_weights and len(self.wavelength_weights) == len(self.wavelengths_um):
            return [float(w) for w in self.wavelength_weights]
        return [1.0] * len(self.wavelengths_um)

    @model_validator(mode="after")
    def validate_optical_consistency(self) -> "SourceSpec":
        if self.primary_index >= len(self.wavelengths_um):
            raise ValueError(
                f"primary_index ({self.primary_index}) 超出波长列表长度 ({len(self.wavelengths_um)})"
            )
        if self.wavelength_weights is not None:
            if len(self.wavelength_weights) != len(self.wavelengths_um):
                raise ValueError(
                    f"wavelength_weights 长度 ({len(self.wavelength_weights)}) 必须与 wavelengths_um ({len(self.wavelengths_um)}) 一致"
                )
            for wt in self.wavelength_weights:
                if wt <= 0:
                    raise ValueError(f"波长权重 {wt} 必须大于 0")
        for w in self.wavelengths_um:
            if w <= 0.1 or w > 20.0:
                raise ValueError(f"波长 {w} µm 超出合理光学范围 (0.1–20 µm)")
        if self.object_distance_mm == "inf":
            if self.field_type == "object_height":
                raise ValueError("无穷远物距 (object_distance_mm='inf') 不能使用 object_height 视场，请改用 angle 视场或指定有限物距")
            if self.aperture_type == "NA":
                raise ValueError("无穷远物距不能使用物方 NA 孔径，请改用 EPD (入瞳直径) 或指定有限物距")
            if self.telecentric:
                raise ValueError("物方远心 (telecentric) 仅适用于有限物距系统")
        else:
            if isinstance(self.object_distance_mm, (int, float)) and self.object_distance_mm <= 0:
                raise ValueError("有限物距必须大于 0 mm")
            if self.telecentric and self.aperture_type not in ("NA", "float"):
                raise ValueError("物方远心仅支持 NA 或 float 孔径类型，不支持 EPD/FNO")
        if not self.fields:
            raise ValueError("至少需要一个视场点")
        return self


class SurfaceSegment(BaseModel):
    """Single optical surface inside an element.

    `thickness_after` and `glass_after` belong to the segment *after* this surface.
    For the last surface of an element, `thickness_after` and `glass_after` are None
    (the element's trailing air gap is controlled by the next element's spacing or chamber).
    """
    surf_type: Literal["standard", "evenasph", "oddasph", "paraxial", "toroidal", "tilted"] = "standard"
    radius_mm: float | None = None  # None or 0 => flat (inf)
    conic: float = 0.0
    asphere_coeffs: dict[str, float] = Field(default_factory=dict)  # e.g. {"a2": ..., "a4": ...}
    paraxial_f_mm: float | None = None
    toroidal_rx_mm: float | None = None
    tilt_tanx: float | None = None
    tilt_tany: float | None = None
    semi_dia_mm: float | None = None
    thickness_after_mm: float | None = None
    glass_after: str | None = None
    comment: str = ""


class PoseSpec(BaseModel):
    dx_mm: float = 0.0
    dy_mm: float = 0.0
    tx_deg: float = 0.0
    ty_deg: float = 0.0
    tz_deg: float = 0.0
    order: Literal["decenter_then_tilt", "tilt_then_decenter"] = "decenter_then_tilt"
    pivot: Literal["front_vertex", "element_center"] = "element_center"

    def is_nonzero(self) -> bool:
        return any(
            abs(v) > 1e-12
            for v in (self.dx_mm, self.dy_mm, self.tx_deg, self.ty_deg, self.tz_deg)
        )


class CatalogRef(BaseModel):
    vendor: str
    part_no: str
    source_file: str = ""
    source_sha256: str = ""
    ref_wavelength_um: float | None = None
    catalog_efl_mm: float | None = None
    catalog_bfl_mm: float | None = None
    orientation_note: str = "as_catalog"


class ElementSpec(BaseModel):
    id: str
    name: str
    kind: Literal[
        "stock_zmf",
        "custom_zmx",
        "paraxial_objective",
        "paraxial_lens",
        "mirror",
        "plate",
        "axicon",
        "stop",
        "formula_approx",
    ]
    fidelity: Literal["exact_vendor", "user_zmx", "paraxial_ideal", "formula_approx"] = "exact_vendor"
    catalog_ref: CatalogRef | None = None
    spacing_before_mm: float = Field(default=20.0)
    flipped: bool = False
    bypassed: bool = False
    is_stop: bool = False
    clear_semi_dia_mm: float | None = None
    pose: PoseSpec = Field(default_factory=PoseSpec)
    # Element-specific shorthand params (compiled to surfaces if surfaces list is empty)
    params: dict[str, Any] = Field(default_factory=dict)
    surfaces: list[SurfaceSegment] = Field(default_factory=list)
    catalogs: list[str] = Field(default_factory=list)


class ChamberWallSpec(BaseModel):
    material: str = "SILICA"  # SILICA, N-BK7, POLYSTYR, PMMA, POLYCARB, custom
    custom_nd: float | None = None
    custom_vd: float | None = None
    thickness_mm: float = Field(default=1.0, ge=0.0)
    radius_mm: float | None = None  # None => flat window; non-zero => cylindrical/curved dish wall
    tilt_x_deg: float = 0.0
    tilt_y_deg: float = 0.0
    semi_dia_mm: float | None = None


class ChamberSpec(BaseModel):
    """Sample / imaging environment at the end of the optical bench."""
    mode: Literal["air", "dish_liquid", "immersion"] = "air"
    air_gap_before_mm: float = Field(default=20.0, ge=0.0)
    wall: ChamberWallSpec = Field(default_factory=ChamberWallSpec)
    medium: str = "WATER"  # WATER, GLYCEROL, CARGILLE_TYPE_A/B/FF/HF/LDF/37, IMMOIL_ISO8036, custom
    custom_medium_nd: float | None = None
    custom_medium_vd: float | None = None
    depth_in_medium_mm: float = Field(default=5.0, ge=0.0)


class SensorSpec(BaseModel):
    pixel_um: float = Field(gt=0)
    res_x: int = Field(gt=0)
    res_y: int = Field(gt=0)


class ImagePlaneSpec(BaseModel):
    distance_mm: float = Field(default=50.0)
    auto_focus: bool = True
    chamber: ChamberSpec = Field(default_factory=ChamberSpec)
    sensor: SensorSpec | None = None


class BenchSpec(BaseModel):
    title: str = "Lab Optical Bench"
    source: SourceSpec = Field(default_factory=SourceSpec)
    elements: list[ElementSpec] = Field(default_factory=list)
    image_plane: ImagePlaneSpec = Field(default_factory=ImagePlaneSpec)

    @model_validator(mode="after")
    def validate_bench(self) -> "BenchSpec":
        stop_count = sum(1 for e in self.elements if e.is_stop and not e.bypassed)
        if stop_count > 1:
            raise ValueError(f"系统中标记了 {stop_count} 个光阑元件，最多只能有 1 个")
        if self.source.aperture_type == "float":
            stop_el = next((e for e in self.elements if e.is_stop and not e.bypassed), None)
            if stop_el is None:
                raise ValueError("孔径类型为 float 时，必须指定一个未旁路的光阑元件 (is_stop=true)")
            if stop_el.clear_semi_dia_mm is None and not (stop_el.params.get("semi_dia_mm")):
                raise ValueError("孔径类型为 float 时，光阑元件必须显式设置半口径 clear_semi_dia_mm")
        ids = [e.id for e in self.elements]
        if len(ids) != len(set(ids)):
            raise ValueError("元件 id 必须唯一")
        return self


class SweepAxis(BaseModel):
    target: Literal["element", "source", "chamber", "image_plane"]
    element_id: str | None = None
    param: str  # e.g., spacing_before_mm, pose.dx_mm, pose.dy_mm, pose.tx_deg, pose.ty_deg, wavelength_um, aperture_value, air_gap_before_mm, wall.thickness_mm, wall.tilt_y_deg, custom_medium_nd, depth_in_medium_mm, distance_mm
    start: float
    stop: float
    steps: int = Field(default=11, ge=2, le=41)


class SweepRequest(BaseModel):
    spec: BenchSpec
    axis1: SweepAxis
    axis2: SweepAxis | None = None
    metrics: list[str] = Field(default_factory=lambda: ["rms_spot_um", "bfl_mm", "strehl"])
    mtf_freq_lpmm: float = Field(default=30.0, gt=0)
    field_index: int = Field(default=0, ge=0)
    psf_sampling: int = Field(default=64)
    engine: Literal["auto", "lensbench", "zemax"] = "auto"


class PlotOptions(BaseModel):
    layout_rays: int = Field(default=9, ge=3, le=31)
    layout_color: Literal["field", "wave"] = "field"
    layout_fold: bool = False
    spot_mode: Literal["scatter", "psf", "density", "spot", "spot_density"] = "scatter"
    spot_pattern: Literal["hexapolar", "grid"] = "hexapolar"
    spot_rings: int = Field(default=6, ge=1, le=20)
    spot_density_rays: int = Field(default=201, ge=51, le=801)
    spot_density_scale: Literal["sqrt", "linear", "log"] = "sqrt"
    spot_ref: Literal["chief", "centroid"] = "chief"
    spot_box_um: float | None = Field(default=None, gt=0)
    psf_sampling: int = Field(default=64, ge=32, le=128)
    psf_pixels: int = Field(default=96, ge=32, le=128)
    field_index: int = Field(default=0, ge=0)
    enable_wave_layer: bool = False


class FastRailRequest(BaseModel):
    spec: BenchSpec
    num_rays: Literal[5, 7, 9] = 7
    wave_index: int | None = None
    field_index: int = Field(default=0, ge=0)


class AnalyzeRequest(BaseModel):
    spec: BenchSpec
    options: PlotOptions = Field(default_factory=PlotOptions)


class PlotDataRequest(BaseModel):
    spec: BenchSpec
    options: PlotOptions = Field(default_factory=PlotOptions)


class RenderPlotRequest(BaseModel):
    spec: BenchSpec
    kind: Literal["layout", "spot", "spot_density"]
    options: PlotOptions = Field(default_factory=PlotOptions)


class EvaluateMetricsRequest(BaseModel):
    spec: BenchSpec
    pack_ids: list[str] | None = None
    metric_ids: list[str] | None = None
    enable_wave_layer: bool = False
    wave_z_planes: int = Field(default=7, ge=3, le=11)
    field_index: int = Field(default=0, ge=0)
    mtf_freq_lpmm: float = Field(default=30.0, gt=0)


class ConvertPackRequest(BaseModel):
    pack_id: str
    pack_name: str
    description: str = ""
    author: str = "User"
    recipe_ids: list[str] | None = None
    install_locally: bool = True


class ChromaticRequest(BaseModel):
    spec: BenchSpec
    wmin_nm: float = Field(default=405.0, gt=100.0, lt=20000.0)
    wmax_nm: float = Field(default=660.0, gt=100.0, lt=20000.0)
    step_nm: float = Field(default=1.0, ge=0.2, le=100.0)
    ref_nm: float | None = Field(default=None, gt=100.0, lt=20000.0)
    field_index: int = Field(default=0, ge=0)
    metrics: list[str] = Field(default_factory=lambda: ["axial_focal_shift_um", "rms_spot_um", "geo_spot_um"])
    spot_rings: int = Field(default=6, ge=2, le=12)

    @model_validator(mode="after")
    def _validate_range(self) -> "ChromaticRequest":
        if self.wmax_nm <= self.wmin_nm:
            raise ValueError("终止波长必须大于起始波长")
        n_pts = int(round((self.wmax_nm - self.wmin_nm) / self.step_nm)) + 1
        if n_pts > 601:
            raise ValueError(f"波长采样点数过多 ({n_pts} > 601)，请调大步长或缩小波段范围")
        return self


class ProjectCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=4000)
    bench_spec: dict[str, Any] | None = None
    copy_from_id: str | None = None


class ProjectUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=4000)


class WorkspaceSaveRequest(BaseModel):
    bench_spec: dict[str, Any] | None = None
    last_analysis: dict[str, Any] | None = None
    last_zemax_core: dict[str, Any] | None = None
    last_zemax_huygens: dict[str, Any] | None = None
    last_zemax_pop: dict[str, Any] | None = None
    last_fast_rail: dict[str, Any] | None = None
    last_scheme_comparison: dict[str, Any] | None = None
    custom_visuals: list[dict[str, Any]] = Field(default_factory=list)
    ui_state: dict[str, Any] = Field(default_factory=dict)


MemoryCategory = Literal["goal", "constraint", "design", "finding", "preference", "note"]


class MemorySaveRequest(BaseModel):
    title: str
    content: str
    category: MemoryCategory = "finding"
    key: str | None = None
    pinned: bool = False


class MemoryUpdateRequest(BaseModel):
    title: str | None = None
    content: str | None = None
    category: MemoryCategory | None = None
    key: str | None = None
    pinned: bool | None = None


class SessionCompactRequest(BaseModel):
    summary_text: str | None = None
    keep_recent_turns: int = Field(default=6, ge=0)


class ContextSettings(BaseModel):
    context_window_tokens: int = Field(default=0, ge=0)
    compact_trigger_ratio: float = Field(default=0.70, allow_inf_nan=False)

    @field_validator("compact_trigger_ratio")
    @classmethod
    def clamp_ratio(cls, v):
        return min(0.92, max(0.50, v))


ApprovalMode = Literal["auto", "auto_review", "ask_write", "ask_all"]


class ApprovalDecision(BaseModel):
    decision: Literal["allow_once", "allow_run", "deny"]
    reason: str = Field(default="", max_length=1000)


class UISettingsRequest(ContextSettings):
    approval_mode: ApprovalMode = "auto"
    project_sidebar_width: int = Field(default=260, ge=180, le=460)
    ai_drawer_width: int = Field(default=420, ge=320, le=780)
    ai_auto_apply: bool = True
    ai_reasoning_effort: Literal["auto", "none", "low", "medium", "high", "xhigh"] = "auto"
    ai_drawer_open: bool = False
    project_sidebar_open: bool = True
    main_tab: str = Field(default="bench", min_length=1, max_length=64)


class AiChatRequest(ContextSettings):
    research_mode: bool = False
    approval_mode: ApprovalMode | None = None
    attachment_ids: list[str] = Field(default_factory=list, max_length=60)
    project_id: str | None = None
    message: str
    spec: BenchSpec
    api_base: str | None = None
    api_key: str | None = None
    model: str | None = None
    model_context_window: int = Field(default=0, ge=0, le=10_000_000)
    reasoning_effort: Literal["auto", "none", "low", "medium", "high", "xhigh"] = "auto"
    allow_auto_apply: bool = True
    session_id: str | None = None
    run_id: str | None = None
    history: list[dict[str, str]] = Field(default_factory=list)
    last_analysis: dict[str, Any] | None = None


class HarnessToggleRequest(BaseModel):
    enabled: bool


class ZemaxSettingUpdateRequest(BaseModel):
    enabled: bool | None = None
    refresh_detect: bool = False


class SkillSaveRequest(BaseModel):
    name: str
    description: str
    body: str
    triggers: list[str] = Field(default_factory=list)
    tools: list[str] = Field(default_factory=list)


class WebCatalogSearchRequest(BaseModel):
    query: str
    max_results: int = Field(default=6, ge=1, le=12)
    optics_bias: bool = True


class WebCatalogImportRequest(BaseModel):
    url: str
    vendor: str | None = None
    part_no: str | None = None


class AiTestRequest(BaseModel):
    api_base: str | None = None
    api_key: str | None = None
    model: str | None = None
    reasoning_effort: Literal["auto", "none", "low", "medium", "high", "xhigh"] = "auto"


class AiModelsRequest(BaseModel):
    api_base: str | None = None
    api_key: str | None = None


class AiConfigSaveRequest(BaseModel):
    model_context_window: int = Field(default=0, ge=0, le=10_000_000)
    api_base: str = ""
    api_key: str | None = None
    keep_existing_key: bool = True
    model: str = ""
    reasoning_effort: Literal["auto", "none", "low", "medium", "high", "xhigh"] = "auto"


class ZemaxConnectRequest(BaseModel):
    mode: Literal["standalone", "extension"] = "standalone"


class ZemaxCoreRequest(BaseModel):
    spec: BenchSpec | None = None
    sync_from_spec: bool = False
    compare_lensbench: bool = True
    field_index: int = Field(default=1, ge=1)
    wave_index: int = Field(default=1, ge=1)
    include_spot: bool = True
    include_wavefront: bool = True
    include_huygens: bool = True
    include_mtf: bool = True
    include_chromatic: bool = True
    mtf_type: Literal["fft", "huygens"] = "fft"
    psf_sampling: Literal[32, 64, 128, 256] = 64


class ZemaxPopRequest(BaseModel):
    spec: BenchSpec | None = None
    sync_from_spec: bool = False
    expected_spec_sha256: str | None = None
    start_surface: int = Field(default=1, ge=1)
    end_surface: int | None = None
    wave_index: int = Field(default=1, ge=1)
    field_index: int = Field(default=1, ge=1)
    sampling: Literal[64, 128, 256, 512] = 256
    beam_type: Literal["gaussian", "tophat"] = "gaussian"
    waist_mm: float = Field(default=1.0, gt=0.001, le=500.0)
    init_width_mm: float = Field(default=6.0, gt=0.01, le=1000.0)
    data_type: Literal["irradiance", "phase"] = "irradiance"
    output_box_um: float | None = Field(default=None, gt=0.1, le=500000.0)
    auto_resample_intermediate: bool = True
    use_angular_spectrum: bool = False
    z_scan: bool = False
    dz_start_mm: float = Field(default=-0.5, ge=-200.0, le=200.0)
    dz_end_mm: float = Field(default=0.5, ge=-200.0, le=200.0)
    num_planes: int = Field(default=9, ge=1, le=41)


class ZemaxHuygensRequest(BaseModel):
    spec: BenchSpec | None = None
    sync_from_spec: bool = False
    expected_spec_sha256: str | None = None
    wave_index: int = Field(default=1, ge=1)
    field_index: int = Field(default=1, ge=1)
    pupil_sampling: Literal[32, 64, 128, 256] = 64
    image_sampling: Literal[32, 64, 128, 256] = 128
    image_delta_um: float = Field(default=0.0, ge=0.0, le=500.0)
    normalize: bool = False
    use_centroid: bool = False
    z_scan: bool = True
    dz_start_mm: float = Field(default=-5.0, ge=-500.0, le=500.0)
    dz_end_mm: float = Field(default=5.0, ge=-500.0, le=500.0)
    num_planes: int = Field(default=11, ge=1, le=51)


class SchemeSnapshotSaveRequest(BaseModel):
    name: str = Field(max_length=120)
    spec: BenchSpec
    fast_rail: dict[str, Any] | None = None
    huygens: dict[str, Any] | None = None
    pop: dict[str, Any] | None = None
    analysis: dict[str, Any] | None = None
    zemax_core: dict[str, Any] | None = None
    custom_metrics: list[dict[str, Any]] | dict[str, Any] | None = None
    notes: str = Field(default="", max_length=2000)


class SchemeCustomMetricsRequest(BaseModel):
    custom_metrics: list[dict[str, Any]] | dict[str, Any] = Field(default_factory=list)
    replace: bool = False
    remove_keys: list[str] = Field(default_factory=list)
    source: str = Field(default="user", max_length=24)


class SchemeCompareRequest(BaseModel):
    id_a: str
    id_b: str
    metrics: list[str] | None = None
