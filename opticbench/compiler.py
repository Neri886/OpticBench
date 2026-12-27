"""Compile canonical BenchSpec IR into LensBench .lens DSL text.

Implements strict optical rules:
- Segment-wise media/thickness reversal on flip (never blind row reversal)
- Rotationally-symmetric sag scope check on flip
- Paired coordinate breaks with full pose restoration to parent-axis nominal rear vertex
- Sample environment / chamber (air, dish+liquid, direct immersion)
- Automatic handling of LensBench coordbreak constraints (no glass on CB, no solve with CB)
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from dataclasses import dataclass, field
from typing import Any

from .models import BenchSpec, ChamberSpec, ElementSpec, SurfaceSegment

BUILTIN_MATERIALS = {
    "SILICA", "F_SILICA", "CAF2", "MGF2", "LIF", "SAPPHIRE",
    "ZNSE", "ZNS", "GERMANIUM", "SILICON",
    "POLYCARB", "PMMA", "POLYSTYR", "E48R", "OPTOREZ1330", "NAS-21",
    "WATER", "GLYCEROL",
    "CARGILLE_TYPE_A", "CARGILLE_TYPE_B", "CARGILLE_TYPE_FF",
    "CARGILLE_TYPE_HF", "CARGILLE_TYPE_LDF", "CARGILLE_TYPE_37",
    "IMMOIL_ISO8036", "MIRROR",
}

GLASS_ALIASES = {
    "FUSED SILICA": "SILICA",
    "FUSED_SILICA": "SILICA",
    "FUSED-SILICA": "SILICA",
    "FSILICA": "SILICA",
    "F_SILICA": "SILICA",
    "SIO2": "SILICA",
    "UVFS": "SILICA",
    "QUARTZ": "SILICA",
    "FUSED QUARTZ": "SILICA",
    "FUSED_QUARTZ": "SILICA",
    "CORNING 7980": "SILICA",
    "CORNING7980": "SILICA",
    "C79-80": "SILICA",
    "JGS1": "SILICA",
    "JGS2": "SILICA",
    "JGS3": "SILICA",
    "熔石英": "SILICA",
    "熔融石英": "SILICA",
    "石英": "SILICA",
    "石英玻璃": "SILICA",
    "NBK7": "N-BK7",
    "FEP": "ideal(1.344)",
    "PBS": "WATER",
    "水": "WATER",
    "纯水": "WATER",
    "去离子水": "WATER",
    "超纯水": "WATER",
    "蒸馏水": "WATER",
    "生理盐水": "WATER",
    "甘油": "GLYCEROL",
    "丙三醇": "GLYCEROL",
    "IMMERSION OIL": "IMMOIL_ISO8036",
    "IMMERSION_OIL": "IMMOIL_ISO8036",
    "镜油": "IMMOIL_ISO8036",
    "浸油": "IMMOIL_ISO8036",
    "香柏油": "IMMOIL_ISO8036",
    "ACRYLIC": "PMMA",
    "亚克力": "PMMA",
    "有机玻璃": "PMMA",
    "聚苯乙烯": "POLYSTYR",
    "聚碳酸酯": "POLYCARB",
    "AL2O3": "SAPPHIRE",
    "蓝宝石": "SAPPHIRE",
    "氟化钙": "CAF2",
    "氟化镁": "MGF2",
    "硒化锌": "ZNSE",
    "硅": "SILICON",
    "锗": "GERMANIUM",
}

KNOWN_CATALOGS = {
    "SCHOTT", "OHARA", "CDGM", "HOYA", "HIKARI", "SUMITA", "CORNING", "NHG", "ZEON",
}

SYMMETRIC_FLIP_TYPES = {"standard", "evenasph", "oddasph", "paraxial"}


@dataclass
class CompiledBench:
    lens_text: str
    spec_sha256: str
    element_surface_map: dict[str, list[int]]
    chamber_surfaces: list[int]
    image_surface: int
    has_coordbreak: bool
    warnings: list[str] = field(default_factory=list)
    effective_auto_focus: bool = False


def normalize_material(
    material: str | None,
    *,
    custom_nd: float | None = None,
    custom_vd: float | None = None,
) -> str | None:
    if material is None:
        return None
    m = " ".join(str(material).strip().split())
    if not m or m.upper() == "AIR" or m == "空气":
        return None
    if m.lower() == "custom":
        if custom_nd is None or custom_nd < 1.0 or custom_nd > 5.0:
            raise ValueError("自定义材料需要提供有效折射率 nd (1.0–5.0)")
        if custom_vd is not None and custom_vd > 0:
            return f"model({custom_nd:.6g}, {custom_vd:.6g})"
        return f"ideal({custom_nd:.6g})"
    if m.lower().startswith(("model(", "ideal(", "file(")):
        return m
    up = m.upper()
    if up in GLASS_ALIASES:
        return GLASS_ALIASES[up]
    if up in BUILTIN_MATERIALS:
        return up
    return m


def canonical_focal_param(kind: str) -> str | None:
    if kind == "paraxial_objective":
        return "efl_mm"
    if kind in ("paraxial_lens", "formula_approx"):
        return "f_mm"
    return None


def focal_length_mm(el: ElementSpec) -> float:
    p = el.params
    key = canonical_focal_param(el.kind)
    value = p.get(key)
    if value is None:
        value = p.get("f_mm" if key == "efl_mm" else "efl_mm")
    if value is None:
        value = float(p.get("tube_f_mm", 200)) / float(p.get("mag", 10)) if key == "efl_mm" else 100
    if abs(float(value)) < 1e-6:
        raise ValueError(f"元件 {el.id}: 焦距不能为 0")
    return float(value)


def expand_element_surfaces(el: ElementSpec) -> list[SurfaceSegment]:
    """Return physical surface segments for an element (expanding shorthand kinds)."""
    if el.surfaces:
        return [copy.deepcopy(s) for s in el.surfaces]

    p = el.params or {}
    semi = el.clear_semi_dia_mm or (p.get("diameter_mm") / 2.0 if p.get("diameter_mm") else None)

    if el.kind == "paraxial_objective":
        mag = float(p.get("mag", 10.0))
        f_mm = focal_length_mm(el)
        na = p.get("na")
        if semi is None and na:
            semi = abs(f_mm) * float(na)
        return [
            SurfaceSegment(
                surf_type="paraxial",
                paraxial_f_mm=f_mm,
                semi_dia_mm=semi,
                comment=f"Ideal Objective {mag}x f={f_mm:.2f}mm",
            )
        ]

    if el.kind == "paraxial_lens":
        f_mm = focal_length_mm(el)
        return [
            SurfaceSegment(
                surf_type="paraxial",
                paraxial_f_mm=f_mm,
                semi_dia_mm=semi,
                comment=f"Paraxial Lens f={f_mm:.2f}mm",
            )
        ]

    if el.kind == "mirror":
        r_mm = p.get("radius_mm")
        return [
            SurfaceSegment(
                surf_type="standard",
                radius_mm=float(r_mm) if r_mm else None,
                semi_dia_mm=semi,
                glass_after="MIRROR",
                comment="Mirror",
            )
        ]

    if el.kind == "plate":
        thick = float(p.get("thickness_mm", 2.0))
        mat = normalize_material(
            p.get("material", "SILICA"),
            custom_nd=p.get("custom_nd"),
            custom_vd=p.get("custom_vd"),
        )
        return [
            SurfaceSegment(
                surf_type="standard",
                semi_dia_mm=semi,
                thickness_after_mm=thick,
                glass_after=mat,
                comment="Plate Front",
            ),
            SurfaceSegment(
                surf_type="standard",
                semi_dia_mm=semi,
                comment="Plate Back",
            ),
        ]

    if el.kind == "axicon":
        # Plano-axicon: flat entry -> conical exit (or flippable!)
        base_deg = float(p.get("base_angle_deg", 2.0))
        thick = float(p.get("thickness_mm", 5.0))
        mat = normalize_material(
            p.get("material", "SILICA"),
            custom_nd=p.get("custom_nd"),
            custom_vd=p.get("custom_vd"),
        )
        # Sag z(r) = -r * tan(alpha) on exit face makes a convex cone protruding along +z
        a1 = -math.tan(math.radians(base_deg))
        return [
            SurfaceSegment(
                surf_type="standard",
                semi_dia_mm=semi,
                thickness_after_mm=thick,
                glass_after=mat,
                comment="Axicon Plano Face",
            ),
            SurfaceSegment(
                surf_type="oddasph",
                asphere_coeffs={"a1": a1},
                semi_dia_mm=semi,
                comment=f"Axicon Cone {base_deg}deg",
            ),
        ]

    if el.kind == "stop":
        s_val = el.clear_semi_dia_mm or p.get("semi_dia_mm") or (p.get("diameter_mm", 10.0) / 2.0)
        return [
            SurfaceSegment(
                surf_type="standard",
                semi_dia_mm=float(s_val),
                comment="Aperture Stop",
            )
        ]

    if el.kind == "formula_approx":
        f_mm = focal_length_mm(el)
        dia = float(p.get("diameter_mm", 25.4))
        shape = p.get("shape", "plano_convex")
        mat = normalize_material(p.get("material", "N-BK7"), custom_nd=p.get("custom_nd"), custom_vd=p.get("custom_vd"))
        n_est = float(p.get("custom_nd") or (1.4585 if mat == "SILICA" else 1.5168))
        r_semi = dia / 2.0
        if shape == "plano_convex":
            r1 = (n_est - 1.0) * abs(f_mm)
            r2 = None
            sag = r1 - math.sqrt(max(r1 * r1 - r_semi * r_semi, 1e-6))
            tc = round(max(2.0, sag + 2.0), 3)
        elif shape == "plano_concave":
            r1 = -(n_est - 1.0) * abs(f_mm)
            r2 = None
            tc = 2.5
        elif shape == "biconvex":
            r1 = 2.0 * (n_est - 1.0) * abs(f_mm)
            r2 = -r1
            sag = r1 - math.sqrt(max(r1 * r1 - r_semi * r_semi, 1e-6))
            tc = round(max(2.5, 2.0 * sag + 2.0), 3)
        elif shape == "biconcave":
            r1 = -2.0 * (n_est - 1.0) * abs(f_mm)
            r2 = -r1
            tc = 2.5
        else:
            raise ValueError(f"不支持的近似透镜形状: {shape}")
        return [
            SurfaceSegment(
                surf_type="standard",
                radius_mm=round(r1, 4),
                semi_dia_mm=r_semi,
                thickness_after_mm=tc,
                glass_after=mat,
                comment=f"Approx {shape} f={f_mm}",
            ),
            SurfaceSegment(
                surf_type="standard",
                radius_mm=round(r2, 4) if r2 is not None else None,
                semi_dia_mm=r_semi,
                comment="Approx Back",
            ),
        ]

    raise ValueError(f"元件 {el.id} ({el.kind}) 缺少表面数据")


def flip_surfaces_segment_wise(surfaces: list[SurfaceSegment], element_id: str) -> list[SurfaceSegment]:
    """Reverse an element physically: reverse surfaces (R->-R, a_n->-a_n, k unchanged)
    and reverse inter-surface segments (thickness & glass between surfaces)."""
    if len(surfaces) <= 1:
        # Single surface (e.g. paraxial thin lens or single mirror)
        out = [copy.deepcopy(s) for s in surfaces]
        if out and out[0].surf_type not in SYMMETRIC_FLIP_TYPES:
            raise ValueError(f"元件 {element_id} 含非旋转对称面 ({out[0].surf_type})，禁止自动翻转")
        if out and out[0].radius_mm is not None:
            out[0].radius_mm = -out[0].radius_mm
        if out and out[0].asphere_coeffs:
            out[0].asphere_coeffs = {k: -v for k, v in out[0].asphere_coeffs.items()}
        return out

    for s in surfaces:
        if s.surf_type not in SYMMETRIC_FLIP_TYPES:
            raise ValueError(f"元件 {element_id} 含非旋转对称面 ({s.surf_type})，暂不支持自动翻转")

    m = len(surfaces)
    # Segments between surfaces: seg[j] sits between surfaces[j] and surfaces[j+1]
    segments = [(surfaces[j].thickness_after_mm, surfaces[j].glass_after) for j in range(m - 1)]
    rev_segments = list(reversed(segments))

    flipped: list[SurfaceSegment] = []
    for j in range(m):
        orig = surfaces[m - 1 - j]
        ns = copy.deepcopy(orig)
        if ns.radius_mm is not None and abs(ns.radius_mm) < 1e9:
            ns.radius_mm = -ns.radius_mm
        if ns.asphere_coeffs:
            ns.asphere_coeffs = {k: -v for k, v in ns.asphere_coeffs.items()}
        if j < m - 1:
            ns.thickness_after_mm, ns.glass_after = rev_segments[j]
        else:
            ns.thickness_after_mm = None
            ns.glass_after = None
        flipped.append(ns)
    return flipped


def _fmt_num(v: float) -> str:
    if abs(v) < 1e-12:
        return "0"
    return f"{v:.8g}"


def _format_surface_line(
    surf_num: int,
    s: SurfaceSegment,
    *,
    thickness: float | str | None,
    glass: str | None,
    is_stop: bool = False,
    semi_override: float | None = None,
    comment_override: str | None = None,
) -> str:
    tokens = [f"surf {surf_num}"]
    if is_stop:
        tokens.append("stop")
    if s.surf_type != "standard":
        tokens.append(f"type={s.surf_type}")
    if s.surf_type == "paraxial":
        tokens.append(f"f={_fmt_num(s.paraxial_f_mm or 100.0)}")
    else:
        if s.radius_mm is not None and abs(s.radius_mm) < 1e8:
            tokens.append(f"R={_fmt_num(s.radius_mm)}")
        if abs(s.conic) > 1e-12:
            tokens.append(f"k={_fmt_num(s.conic)}")
        if s.surf_type == "toroidal" and s.toroidal_rx_mm is not None and abs(s.toroidal_rx_mm) > 1e-12:
            tokens.append(f"rx={_fmt_num(s.toroidal_rx_mm)}")
        if s.surf_type == "tilted":
            if s.tilt_tanx:
                tokens.append(f"tanx={_fmt_num(s.tilt_tanx)}")
            if s.tilt_tany:
                tokens.append(f"tany={_fmt_num(s.tilt_tany)}")
        for k, v in sorted(s.asphere_coeffs.items()):
            if abs(v) > 0:
                tokens.append(f"{k}={_fmt_num(v)}")

    if isinstance(thickness, str):
        tokens.append(f"T={thickness}")
    elif thickness is not None:
        tokens.append(f"T={_fmt_num(thickness)}")

    if glass:
        tokens.append(f"glass={glass}")

    semi = semi_override if semi_override is not None else s.semi_dia_mm
    if semi is not None and semi > 0:
        tokens.append(f"semi={_fmt_num(semi)}")

    cmt = comment_override if comment_override is not None else s.comment
    if cmt:
        safe_cmt = cmt.replace('"', "'").replace("\n", " ")[:60]
        tokens.append(f'comment="{safe_cmt}"')
    return "  ".join(tokens)


def _format_cb_line(
    surf_num: int,
    *,
    dx: float = 0.0,
    dy: float = 0.0,
    tx: float = 0.0,
    ty: float = 0.0,
    tz: float = 0.0,
    order: int = 0,
    thickness: float = 0.0,
    comment: str = "",
) -> str:
    tokens = [f"surf {surf_num}", "type=coordbreak"]
    if abs(dx) > 1e-12:
        tokens.append(f"dx={_fmt_num(dx)}")
    if abs(dy) > 1e-12:
        tokens.append(f"dy={_fmt_num(dy)}")
    if abs(tx) > 1e-12:
        tokens.append(f"tx={_fmt_num(tx)}")
    if abs(ty) > 1e-12:
        tokens.append(f"ty={_fmt_num(ty)}")
    if abs(tz) > 1e-12:
        tokens.append(f"tz={_fmt_num(tz)}")
    if order != 0:
        tokens.append(f"order={order}")
    tokens.append(f"T={_fmt_num(thickness)}")
    if comment:
        tokens.append(f'comment="{comment}"')
    return "  ".join(tokens)


def materialize_active_bench(spec: BenchSpec) -> tuple[BenchSpec, list[str]]:
    """Return a BenchSpec with bypassed elements skipped while preserving total axial air path."""
    if not any(el.bypassed for el in spec.elements):
        return spec, []

    active_elements: list[ElementSpec] = []
    bypassed_names: list[str] = []
    carried_air = 0.0

    for el in spec.elements:
        if el.bypassed:
            bypassed_names.append(el.name)
            surfs = expand_element_surfaces(el)
            axial_len = sum(abs(s.thickness_after_mm or 0.0) for s in surfs[:-1])
            carried_air += float(el.spacing_before_mm) + axial_len
            continue
        if abs(carried_air) > 1e-12:
            active_elements.append(el.model_copy(update={"spacing_before_mm": float(el.spacing_before_mm) + carried_air}))
            carried_air = 0.0
        else:
            active_elements.append(el)

    ip = spec.image_plane
    if abs(carried_air) > 1e-12 and active_elements:
        ch = ip.chamber
        if ch.mode == "dish_liquid":
            ip = ip.model_copy(update={"chamber": ch.model_copy(update={"air_gap_before_mm": float(ch.air_gap_before_mm) + carried_air})})
        elif ch.mode == "air" and not ip.auto_focus:
            ip = ip.model_copy(update={"distance_mm": float(ip.distance_mm) + carried_air})

    active_spec = spec.model_copy(update={"elements": active_elements, "image_plane": ip})
    note = f"已旁路跳过 {len(bypassed_names)} 个元件（保留轴向空气距）：{', '.join(bypassed_names[:4])}"
    return active_spec, [note]


def compile_bench(spec: BenchSpec) -> CompiledBench:
    """Compile a validated BenchSpec into a LensBench .lens text document."""
    warnings: list[str] = []
    canonical_json = json.dumps(spec.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
    spec_sha = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()[:16]
    spec, bypass_notes = materialize_active_bench(spec)
    warnings.extend(bypass_notes)

    lines: list[str] = []
    safe_title = spec.title.replace('"', "'").replace("\n", " ")
    lines.append(f'title "{safe_title}"')

    # Gather glass catalogs
    cat_list = ["SCHOTT", "CDGM", "OHARA", "HOYA", "HIKARI", "SUMITA"]
    for el in spec.elements:
        for c in el.catalogs:
            cu = c.strip().upper()
            if cu in KNOWN_CATALOGS and cu not in cat_list:
                cat_list.append(cu)
    lines.append(f"catalogs {', '.join(cat_list)}")

    # Aperture
    src = spec.source
    ap_parts = ["aperture", src.aperture_type]
    if src.aperture_type != "float":
        ap_parts.append(_fmt_num(src.aperture_value))
    if src.telecentric:
        ap_parts.append("telecentric")
    lines.append(" ".join(ap_parts))
    if src.apodization_type == "cosine_cubed" or (src.apodization_type == "gaussian" and src.apodization_factor > 0):
        warnings.append("LensBench 几何光线不按光瞳切趾加权；请用 Zemax Huygens PSF / POP 分析切趾的波动效应。")

    # Wavelengths
    for idx, w in enumerate(src.wavelengths_um):
        star = "*" if idx == src.primary_index else ""
        lines.append(f"wave {_fmt_num(w)}{star}")

    # Fields
    for fpt in src.fields:
        if abs(fpt.x) > 1e-12:
            coord = f"({_fmt_num(fpt.x)}, {_fmt_num(fpt.y)})"
        else:
            coord = _fmt_num(fpt.y)
        w_str = f" w={_fmt_num(fpt.weight)}" if abs(fpt.weight - 1.0) > 1e-9 else ""
        lines.append(f"field {src.field_type} {coord}{w_str}")

    if src.ray_aim != "off":
        lines.append(f"ray_aim {src.ray_aim}")
    if src.afocal_image:
        lines.append("afocal image")

    if spec.image_plane.sensor is not None:
        sen = spec.image_plane.sensor
        lines.append(f"sensor pixel={_fmt_num(sen.pixel_um)}um res={sen.res_x}x{sen.res_y}")

    # Check if any coordinate break will be emitted
    chamber = spec.image_plane.chamber
    wall_has_tilt = wall_is_tilted(chamber)
    has_coordbreak = any(el.pose.is_nonzero() for el in spec.elements) or wall_has_tilt

    lines.append("")
    # Object surface
    if src.object_distance_mm == "inf":
        lines.append("surf OBJ  T=inf")
    else:
        lines.append(f"surf OBJ  T={_fmt_num(float(src.object_distance_mm))}")

    # Decide which surface is STOP if user didn't mark any element as stop
    explicit_stop_idx = next((i for i, e in enumerate(spec.elements) if e.is_stop), None)
    default_stop_idx = 0 if (explicit_stop_idx is None and len(spec.elements) > 0) else explicit_stop_idx

    surf_idx = 1
    element_surface_map: dict[str, list[int]] = {}
    # We keep a list of mutable surface dicts so we can cleanly assign trailing air gaps
    emitted: list[dict[str, Any]] = []
    prop_sign = 1.0  # flips after MIRROR
    last_is_mirror = False

    def _add_raw(line_builder) -> int:
        nonlocal surf_idx
        n = surf_idx
        emitted.append({"num": n, "build": line_builder, "trailing_t": 0.0, "trailing_glass": None})
        surf_idx += 1
        return n

    for e_i, el in enumerate(spec.elements):
        surfs = expand_element_surfaces(el)
        if el.flipped:
            surfs = flip_surfaces_segment_wise(surfs, el.id)

        # Element axial thickness along local z
        axial_len = sum(abs(s.thickness_after_mm or 0.0) for s in surfs[:-1])
        use_cb = el.pose.is_nonzero()
        half_len = (axial_len / 2.0) if (use_cb and el.pose.pivot == "element_center") else 0.0

        # Apply spacing_before_mm onto the previous surface (if any)
        gap_before = prop_sign * el.spacing_before_mm
        if e_i == 0:
            # First element: if object is finite, OBJ already has object_distance_mm;
            # if object is inf and spacing_before_mm > 0, no dummy needed unless pose shifts pivot.
            if use_cb and half_len > 0:
                _add_raw(lambda n, t, g, hl=half_len * prop_sign: f"surf {n}  T={_fmt_num(hl)}  comment=\"Pivot shift\"")
        else:
            if emitted:
                emitted[-1]["trailing_t"] = emitted[-1]["trailing_t"] + gap_before + (half_len * prop_sign)

        el_surf_nums: list[int] = []
        if use_cb:
            ent_order = 0 if el.pose.order == "decenter_then_tilt" else 1
            n_cb_in = _add_raw(
                lambda n, t, g, pose=el.pose, o=ent_order, hl=-half_len * prop_sign, eid=el.id: _format_cb_line(
                    n,
                    dx=pose.dx_mm,
                    dy=pose.dy_mm,
                    tx=pose.tx_deg,
                    ty=pose.ty_deg,
                    tz=pose.tz_deg,
                    order=o,
                    thickness=hl,
                    comment=f"{eid} pose enter",
                )
            )
            el_surf_nums.append(n_cb_in)

        # Emit element's physical surfaces
        for s_i, s in enumerate(surfs):
            is_first_phys = s_i == 0
            is_last_phys = s_i == len(surfs) - 1
            is_stop_here = (e_i == default_stop_idx) and is_first_phys
            norm_glass = normalize_material(s.glass_after)
            semi_ov = el.clear_semi_dia_mm if (el.clear_semi_dia_mm is not None and len(surfs) == 1) else None

            if not is_last_phys:
                t_seg = prop_sign * (s.thickness_after_mm or 0.0)
                n_s = _add_raw(
                    lambda n, t, g, seg=s, ts=t_seg, gs=norm_glass, st=is_stop_here, so=semi_ov: _format_surface_line(
                        n, seg, thickness=ts, glass=gs, is_stop=st, semi_override=so
                    )
                )
            else:
                # Last physical surface of element
                last_is_mirror = norm_glass == "MIRROR"
                if last_is_mirror:
                    prop_sign = -prop_sign
                if use_cb:
                    # Return along tilted local axis from tilted rear vertex back to tilted pivot
                    t_back = -half_len * prop_sign
                    n_s = _add_raw(
                        lambda n, t, g, seg=s, tb=t_back, gs=norm_glass, st=is_stop_here, so=semi_ov: _format_surface_line(
                            n, seg, thickness=tb, glass=gs, is_stop=st, semi_override=so
                        )
                    )
                else:
                    n_s = _add_raw(
                        lambda n, t, g, seg=s, gs=norm_glass, st=is_stop_here, so=semi_ov: _format_surface_line(
                            n, seg, thickness=t, glass=(g or gs), is_stop=st, semi_override=so
                        )
                    )
            el_surf_nums.append(n_s)

        if use_cb:
            # Reverse order & negate pose at tilted pivot -> back on parent axis at pivot,
            # then advance +half_len along parent axis to nominal rear vertex (+ next air gap via trailing_t)
            exit_order = 1 if el.pose.order == "decenter_then_tilt" else 0
            n_cb_out = _add_raw(
                lambda n, t, g, pose=el.pose, o=exit_order, eid=el.id: _format_cb_line(
                    n,
                    dx=-pose.dx_mm,
                    dy=-pose.dy_mm,
                    tx=-pose.tx_deg,
                    ty=-pose.ty_deg,
                    tz=-pose.tz_deg,
                    order=o,
                    thickness=t,
                    comment=f"{eid} pose return",
                )
            )
            emitted[-1]["trailing_t"] = half_len * prop_sign
            el_surf_nums.append(n_cb_out)

        element_surface_map[el.id] = el_surf_nums

    # Handle Sample Environment / Chamber and Image Plane
    chamber_surfaces: list[int] = []
    use_solve_focus = spec.image_plane.auto_focus and (not has_coordbreak) and (not src.afocal_image)
    if spec.image_plane.auto_focus and has_coordbreak:
        warnings.append(
            "当前系统含偏心/倾斜坐标断点，LensBench 不支持同时使用自动追焦 solve(focus)，"
            "已按设定像面距离/液内深度固定像面（便于准确评估偏心倾斜引入的离焦与像差）。"
        )

    if chamber.mode == "air":
        if emitted:
            if use_solve_focus:
                emitted[-1]["trailing_t"] = "solve(focus)"
            else:
                emitted[-1]["trailing_t"] = emitted[-1]["trailing_t"] + prop_sign * spec.image_plane.distance_mm

    elif chamber.mode == "immersion":
        med = normalize_material(
            chamber.medium,
            custom_nd=chamber.custom_medium_nd,
            custom_vd=chamber.custom_medium_vd,
        )
        if emitted:
            if last_is_mirror or spec.elements[-1].pose.is_nonzero():
                # Add a flat liquid boundary without replacing the mirror or pose return.
                n_iface = _add_raw(
                    lambda n, t, g, m=med: f'surf {n}  T={t if isinstance(t, str) else _fmt_num(t)}  glass={m}  comment="Immersion Medium"'
                )
                chamber_surfaces.append(n_iface)
            else:
                emitted[-1]["trailing_glass"] = med
            if use_solve_focus and not last_is_mirror:
                emitted[-1]["trailing_t"] = "solve(focus)"
            else:
                emitted[-1]["trailing_t"] = emitted[-1]["trailing_t"] + prop_sign * chamber.depth_in_medium_mm

    elif chamber.mode == "dish_liquid":
        wall = chamber.wall
        wall_mat = normalize_material(wall.material, custom_nd=wall.custom_nd, custom_vd=wall.custom_vd)
        med = normalize_material(
            chamber.medium,
            custom_nd=chamber.custom_medium_nd,
            custom_vd=chamber.custom_medium_vd,
        )
        if emitted:
            emitted[-1]["trailing_t"] = emitted[-1]["trailing_t"] + prop_sign * chamber.air_gap_before_mm

        if wall_has_tilt:
            n_w_in = _add_raw(
                lambda n, t, g, tx=wall.tilt_x_deg, ty=wall.tilt_y_deg: _format_cb_line(
                    n, tx=tx, ty=ty, order=0, thickness=0.0, comment="Chamber Wall Tilt"
                )
            )
            chamber_surfaces.append(n_w_in)

        r_front = wall.radius_mm if (wall.radius_mm is not None and abs(wall.radius_mm) > 1e-6) else None
        r_back = None
        if r_front is not None:
            # Concentric curved dish wall
            sign_r = 1.0 if r_front > 0 else -1.0
            if abs(r_front) > wall.thickness_mm:
                r_back = r_front - sign_r * wall.thickness_mm
            else:
                r_back = r_front

        w_front_seg = SurfaceSegment(
            surf_type="standard",
            radius_mm=r_front,
            semi_dia_mm=wall.semi_dia_mm,
            comment=f"Chamber Wall Front ({wall.material})",
        )
        n_wf = _add_raw(
            lambda n, t, g, seg=w_front_seg, wt=prop_sign * wall.thickness_mm, wm=wall_mat: _format_surface_line(
                n, seg, thickness=wt, glass=wm
            )
        )
        chamber_surfaces.append(n_wf)

        w_back_seg = SurfaceSegment(
            surf_type="standard",
            radius_mm=r_back,
            semi_dia_mm=wall.semi_dia_mm,
            comment=f"Chamber Liquid ({chamber.medium})",
        )
        if wall_has_tilt:
            # Put liquid on wall back with T=0, then restore CB (inherits liquid medium automatically!)
            n_wb = _add_raw(
                lambda n, t, g, seg=w_back_seg, m=med: _format_surface_line(
                    n, seg, thickness=0.0, glass=m
                )
            )
            chamber_surfaces.append(n_wb)
            n_w_out = _add_raw(
                lambda n, t, g, tx=-wall.tilt_x_deg, ty=-wall.tilt_y_deg: _format_cb_line(
                    n, tx=tx, ty=ty, order=1, thickness=t, comment="Chamber Tilt Return"
                )
            )
            chamber_surfaces.append(n_w_out)
            emitted[-1]["trailing_t"] = prop_sign * chamber.depth_in_medium_mm
        else:
            n_wb = _add_raw(
                lambda n, t, g, seg=w_back_seg, m=med: _format_surface_line(
                    n, seg, thickness=t, glass=m
                )
            )
            chamber_surfaces.append(n_wb)
            if use_solve_focus:
                emitted[-1]["trailing_t"] = "solve(focus)"
            else:
                emitted[-1]["trailing_t"] = prop_sign * chamber.depth_in_medium_mm

    for item in emitted:
        lines.append(item["build"](item["num"], item["trailing_t"], item["trailing_glass"]))

    lines.append("surf IMA")
    image_surface = surf_idx

    return CompiledBench(
        lens_text="\n".join(lines) + "\n",
        spec_sha256=spec_sha,
        element_surface_map=element_surface_map,
        chamber_surfaces=chamber_surfaces,
        image_surface=image_surface,
        has_coordbreak=has_coordbreak,
        effective_auto_focus=any(item["trailing_t"] == "solve(focus)" for item in emitted),
        warnings=warnings,
    )


def wall_is_tilted(chamber: ChamberSpec) -> bool:
    return (
        chamber.mode == "dish_liquid"
        and (abs(chamber.wall.tilt_x_deg) > 1e-12 or abs(chamber.wall.tilt_y_deg) > 1e-12)
    )


def make_air_baseline_spec(spec: BenchSpec) -> BenchSpec:
    """Clone spec with chamber switched to pure air for Air vs Chamber comparison."""
    air_spec = copy.deepcopy(spec)
    ch = spec.image_plane.chamber
    if not spec.image_plane.auto_focus:
        if ch.mode == "immersion":
            air_spec.image_plane.distance_mm = ch.depth_in_medium_mm
        elif ch.mode == "dish_liquid" and not wall_is_tilted(ch):
            air_spec.image_plane.distance_mm = ch.air_gap_before_mm + ch.wall.thickness_mm + ch.depth_in_medium_mm
    air_spec.image_plane.chamber = ChamberSpec(mode="air")
    return air_spec


# Pure-Python BenchSpec -> Zemax OpticStudio (.zmx) compiler (zero LensBench dependency)
_ZMX_MODEL_GLASS_FALLBACK: dict[str, tuple[float, float]] = {
    "GLYCEROL": (1.4746, 58.6),
    "CARGILLE_TYPE_A": (1.5150, 43.0),
    "CARGILLE_TYPE_B": (1.5150, 42.5),
    "CARGILLE_TYPE_FF": (1.4790, 56.0),
    "CARGILLE_TYPE_HF": (1.5150, 45.0),
    "CARGILLE_TYPE_LDF": (1.5150, 45.0),
    "CARGILLE_TYPE_37": (1.5160, 43.0),
    "IMMOIL_ISO8036": (1.5180, 44.0),
    "E48R": (1.5311, 56.0),
    "OPTOREZ1330": (1.5094, 52.0),
    "NAS-21": (1.5644, 34.8),
}

_ZMX_GLASS_ALIAS: dict[str, str] = {
    "SILICA": "F_SILICA",
    "F_SILICA": "F_SILICA",
    "WATER": "WATER",
    "CAF2": "CAF2",
    "MGF2": "MGF2",
    "LIF": "LIF",
    "SAPPHIRE": "SAPPHIRE",
    "ZNSE": "ZNSE",
    "ZNS": "ZNS_BROAD",
    "GERMANIUM": "GERMANIUM",
    "SILICON": "SILICON",
    "PMMA": "PMMA",
    "POLYCARB": "POLYCARB",
    "POLYSTYR": "POLYSTYR",
    "MIRROR": "MIRROR",
}


def _format_zmx_glass(mat: str | None) -> str | None:
    if not mat:
        return None
    m = mat.strip()
    if not m or m.upper() == "AIR":
        return None
    low = m.lower()
    if low.startswith("ideal(") and low.endswith(")"):
        nd = float(m[6:-1].strip())
        return f"  GLAS ___BLANK 1 0 {nd:.8g} 0 0 0 0 0 0 0"
    if low.startswith("model(") and low.endswith(")"):
        parts = [p.strip() for p in m[6:-1].split(",")]
        nd = float(parts[0])
        vd = float(parts[1]) if len(parts) > 1 else 0.0
        return f"  GLAS ___BLANK 1 0 {nd:.8g} {vd:.8g} 0 0 0 0 0 0 0"
    up = m.upper()
    if up in _ZMX_MODEL_GLASS_FALLBACK:
        nd, vd = _ZMX_MODEL_GLASS_FALLBACK[up]
        return f"  GLAS ___BLANK 1 0 {nd:.8g} {vd:.8g} 0 0 0 0 0 0 0"
    zname = _ZMX_GLASS_ALIAS.get(up, m)
    return f"  GLAS {zname} 0 0 1.5 50 0 0 0 0 0 0"


def _emit_zmx_surface(
    idx: int,
    *,
    stype: str = "STANDARD",
    radius_mm: float | None = None,
    thickness: float | str = 0.0,
    glass: str | None = None,
    conic: float = 0.0,
    semi_dia: float | None = None,
    is_stop: bool = False,
    comment: str = "",
    parms: dict[int, float] | None = None,
    auto_focus_solve: bool = False,
) -> list[str]:
    out = [f"SURF {idx}", f"  TYPE {stype}"]
    if is_stop:
        out.append("  STOP")
    if comment:
        safe = comment.replace("\r", " ").replace("\n", " ")[:60]
        out.append(f"  COMM {safe}")
    curv = 0.0 if (radius_mm is None or abs(radius_mm) < 1e-12 or abs(radius_mm) > 1e8) else (1.0 / radius_mm)
    out.append(f"  CURV {curv:.12g} 0 0 0 0 \"\"")
    if isinstance(thickness, str):
        out.append(f"  DISZ {thickness}")
    else:
        out.append(f"  DISZ {float(thickness):.10g}")
    if auto_focus_solve:
        out.append("  MAZH 0 0")
    gline = _format_zmx_glass(glass)
    if gline:
        out.append(gline)
    if abs(conic) > 1e-12:
        out.append(f"  CONI {conic:.12g}")
    if semi_dia is not None and semi_dia > 0:
        out.append(f"  DIAM {semi_dia:.10g} 1 0 0 1 \"\"")
    else:
        out.append("  DIAM 0 0 0 0 1 \"\"")
    if parms:
        for p_idx in sorted(parms.keys()):
            out.append(f"  PARM {p_idx} {parms[p_idx]:.12g}")
    return out


def compile_bench_to_zmx(spec: BenchSpec) -> str:
    """Compile BenchSpec directly to an OpticStudio-compatible .zmx file (pure Python, offline)."""
    spec, _ = materialize_active_bench(spec)
    lines: list[str] = [
        "VERS 240100 1 1",
        "MODE SEQ",
        f"NAME {spec.title.replace(chr(10), ' ').strip()}",
        "UNIT MM X W X CM MR CPMM",
    ]
    src = spec.source
    # Aperture
    if src.aperture_type == "EPD":
        lines.append(f"ENPD {src.aperture_value:.10g}")
    elif src.aperture_type == "NA":
        lines.append(f"OBNA {src.aperture_value:.10g} 0")
    elif src.aperture_type == "FNO":
        lines.append(f"FNUM {src.aperture_value:.10g} 0")
    else:
        lines.append("FLOA")

    if src.apodization_type == "cosine_cubed" or (src.apodization_type == "gaussian" and src.apodization_factor > 0):
        apod_code = 1 if src.apodization_type == "gaussian" else 2
        lines.append(f"APOD {apod_code} {src.apodization_factor:.10g}")
        # OpticStudio's native ZMX record stores the same settings in reverse order.
        lines.append(f"GFAC {src.apodization_factor:.10g} {apod_code}")

    if src.afocal_image:
        lines.append("AFOC 1")

    # Glass catalogs
    cat_list = ["SCHOTT", "CDGM", "OHARA", "HOYA", "CORNING", "MISC", "INFRARED", "HIKARI", "SUMITA"]
    for el in spec.elements:
        for c in el.catalogs:
            cu = c.strip().upper()
            if cu and cu not in cat_list:
                cat_list.append(cu)
    lines.append("GCAT " + " ".join(cat_list))

    # Fields & system flags (FTYP: type, telecentric, n_fields, n_waves, norm, -, afocal)
    ftyp_map = {
        "angle": 0,
        "object_height": 1,
        "paraxial_image_height": 2,
        "real_image_height": 3,
    }
    ftyp = ftyp_map.get(src.field_type, 0)
    tele_flag = 1 if src.telecentric else 0
    afoc_flag = 1 if src.afocal_image else 0
    n_fields = len(src.fields)
    n_waves = len(src.wavelengths_um)
    lines.append(f"FTYP {ftyp} {tele_flag} {n_fields} {n_waves} 0 0 {afoc_flag}")
    lines.append("XFLN " + " ".join(f"{f.x:.8g}" for f in src.fields))
    lines.append("YFLN " + " ".join(f"{f.y:.8g}" for f in src.fields))
    lines.append("FWGN " + " ".join(f"{f.weight:.8g}" for f in src.fields))

    # Wavelengths
    lines.append(f"PWAV {src.primary_index + 1}")
    wave_weights = src.effective_wavelength_weights()
    for i, (w, wt) in enumerate(zip(src.wavelengths_um, wave_weights), start=1):
        lines.append(f"WAVM {i} {w:.8g} {wt:.8g}")

    # Build sequential surface list mirroring compile_bench()
    raw_surfs: list[dict[str, Any]] = []
    obj_t: float | str = "INFINITY" if src.object_distance_mm == "inf" else float(src.object_distance_mm)
    raw_surfs.append({"stype": "STANDARD", "thickness": obj_t, "comment": "OBJ"})

    explicit_stop_idx = next((i for i, e in enumerate(spec.elements) if e.is_stop), None)
    default_stop_idx = 0 if (explicit_stop_idx is None and len(spec.elements) > 0) else explicit_stop_idx
    prop_sign = 1.0

    def _seg_to_zmx_dict(
        seg: SurfaceSegment,
        *,
        thickness: float,
        glass: str | None,
        is_stop: bool,
        semi_override: float | None = None,
    ) -> dict[str, Any]:
        parms: dict[int, float] = {}
        stype = "STANDARD"
        if seg.surf_type == "paraxial":
            stype = "PARAXIAL"
            parms[1] = float(seg.paraxial_f_mm or 100.0)
            parms[2] = 0.0
        elif seg.surf_type == "evenasph":
            stype = "EVENASPH"
            even_map = {"a2": 1, "a4": 2, "a6": 3, "a8": 4, "a10": 5, "a12": 6, "a14": 7, "a16": 8}
            for k, v in seg.asphere_coeffs.items():
                if k in even_map and abs(v) > 0:
                    parms[even_map[k]] = float(v)
        elif seg.surf_type == "oddasph":
            stype = "ODDASPHE"
            odd_map = {f"a{k}": k for k in range(1, 9)}
            for k, v in seg.asphere_coeffs.items():
                if k in odd_map and abs(v) > 0:
                    parms[odd_map[k]] = float(v)
        elif seg.surf_type == "toroidal":
            stype = "TOROIDAL"
            parms[1] = float(seg.toroidal_rx_mm or 0.0)
        elif seg.surf_type == "tilted":
            stype = "TILTSURF"
            parms[1] = float(seg.tilt_tanx or 0.0)
            parms[2] = float(seg.tilt_tany or 0.0)
        elif seg.surf_type != "standard":
            raise ValueError(f"Unsupported ZMX surface: {seg.surf_type}")
        return {
            "stype": stype,
            "radius_mm": seg.radius_mm if stype != "PARAXIAL" else None,
            "thickness": thickness,
            "glass": glass,
            "conic": seg.conic if stype != "PARAXIAL" else 0.0,
            "semi_dia": semi_override if semi_override is not None else seg.semi_dia_mm,
            "is_stop": is_stop,
            "comment": seg.comment,
            "parms": parms,
        }

    for e_i, el in enumerate(spec.elements):
        surfs = expand_element_surfaces(el)
        if el.flipped:
            surfs = flip_surfaces_segment_wise(surfs, el.id)
        axial_len = sum(abs(s.thickness_after_mm or 0.0) for s in surfs[:-1])
        use_cb = el.pose.is_nonzero()
        half_len = (axial_len / 2.0) if (use_cb and el.pose.pivot == "element_center") else 0.0
        gap_before = prop_sign * el.spacing_before_mm

        if e_i == 0:
            if use_cb and half_len > 0:
                raw_surfs.append({"stype": "STANDARD", "thickness": half_len * prop_sign, "comment": "Pivot shift"})
        else:
            if len(raw_surfs) > 1:
                raw_surfs[-1]["thickness"] = float(raw_surfs[-1]["thickness"]) + gap_before + (half_len * prop_sign)

        if use_cb:
            ent_order = 0.0 if el.pose.order == "decenter_then_tilt" else 1.0
            raw_surfs.append(
                {
                    "stype": "COORDBRK",
                    "thickness": -half_len * prop_sign,
                    "comment": f"{el.id} pose enter",
                    "parms": {
                        1: el.pose.dx_mm,
                        2: el.pose.dy_mm,
                        3: el.pose.tx_deg,
                        4: el.pose.ty_deg,
                        5: el.pose.tz_deg,
                        6: ent_order,
                    },
                }
            )

        for s_i, seg in enumerate(surfs):
            is_first_phys = s_i == 0
            is_last_phys = s_i == len(surfs) - 1
            is_stop_here = (e_i == default_stop_idx) and is_first_phys
            norm_glass = normalize_material(seg.glass_after)
            semi_ov = el.clear_semi_dia_mm if (el.clear_semi_dia_mm is not None and len(surfs) == 1) else None
            if not is_last_phys:
                t_seg = prop_sign * (seg.thickness_after_mm or 0.0)
                raw_surfs.append(
                    _seg_to_zmx_dict(seg, thickness=t_seg, glass=norm_glass, is_stop=is_stop_here, semi_override=semi_ov)
                )
            else:
                if norm_glass == "MIRROR":
                    prop_sign = -prop_sign
                t_end = (-half_len * prop_sign) if use_cb else 0.0
                raw_surfs.append(
                    _seg_to_zmx_dict(seg, thickness=t_end, glass=norm_glass, is_stop=is_stop_here, semi_override=semi_ov)
                )

        if use_cb:
            exit_order = 1.0 if el.pose.order == "decenter_then_tilt" else 0.0
            raw_surfs.append(
                {
                    "stype": "COORDBRK",
                    "thickness": half_len * prop_sign,
                    "comment": f"{el.id} pose return",
                    "parms": {
                        1: -el.pose.dx_mm,
                        2: -el.pose.dy_mm,
                        3: -el.pose.tx_deg,
                        4: -el.pose.ty_deg,
                        5: -el.pose.tz_deg,
                        6: exit_order,
                    },
                }
            )

    # Sample Chamber / Image plane
    chamber = spec.image_plane.chamber
    wall_has_tilt = wall_is_tilted(chamber)
    has_coordbreak = any(el.pose.is_nonzero() for el in spec.elements) or wall_has_tilt
    use_solve_focus = spec.image_plane.auto_focus and (not has_coordbreak) and (not src.afocal_image)
    last_is_mirror = bool(raw_surfs) and str(raw_surfs[-1].get("glass") or "").upper() == "MIRROR"
    if chamber.mode == "air":
        if len(raw_surfs) > 1:
            raw_surfs[-1]["thickness"] = float(raw_surfs[-1]["thickness"]) + prop_sign * spec.image_plane.distance_mm
            if use_solve_focus:
                raw_surfs[-1]["auto_focus_solve"] = True
    elif chamber.mode == "immersion":
        med = normalize_material(
            chamber.medium,
            custom_nd=chamber.custom_medium_nd,
            custom_vd=chamber.custom_medium_vd,
        )
        if len(raw_surfs) > 1:
            if raw_surfs[-1]["stype"] == "COORDBRK" or raw_surfs[-1].get("glass") == "MIRROR":
                raw_surfs.append(
                    {
                        "stype": "STANDARD",
                        "thickness": prop_sign * chamber.depth_in_medium_mm,
                        "glass": med,
                        "comment": "Immersion Medium",
                    }
                )
            else:
                raw_surfs[-1]["glass"] = med
                raw_surfs[-1]["thickness"] = float(raw_surfs[-1]["thickness"]) + prop_sign * chamber.depth_in_medium_mm
            if use_solve_focus and not last_is_mirror:
                raw_surfs[-1]["auto_focus_solve"] = True
    elif chamber.mode == "dish_liquid":
        wall = chamber.wall
        wall_mat = normalize_material(wall.material, custom_nd=wall.custom_nd, custom_vd=wall.custom_vd)
        med = normalize_material(
            chamber.medium,
            custom_nd=chamber.custom_medium_nd,
            custom_vd=chamber.custom_medium_vd,
        )
        if len(raw_surfs) > 1:
            raw_surfs[-1]["thickness"] = float(raw_surfs[-1]["thickness"]) + prop_sign * chamber.air_gap_before_mm
        if wall_has_tilt:
            raw_surfs.append(
                {
                    "stype": "COORDBRK",
                    "thickness": 0.0,
                    "comment": "Chamber Wall Tilt",
                    "parms": {3: wall.tilt_x_deg, 4: wall.tilt_y_deg, 6: 0.0},
                }
            )
        r_front = wall.radius_mm if (wall.radius_mm is not None and abs(wall.radius_mm) > 1e-6) else None
        r_back = None
        if r_front is not None:
            sign_r = 1.0 if r_front > 0 else -1.0
            r_back = (r_front - sign_r * wall.thickness_mm) if abs(r_front) > wall.thickness_mm else r_front
        raw_surfs.append(
            {
                "stype": "STANDARD",
                "radius_mm": r_front,
                "thickness": prop_sign * wall.thickness_mm,
                "glass": wall_mat,
                "semi_dia": wall.semi_dia_mm,
                "comment": f"Chamber Wall Front ({wall.material})",
            }
        )
        if wall_has_tilt:
            raw_surfs.append(
                {
                    "stype": "STANDARD",
                    "radius_mm": r_back,
                    "thickness": 0.0,
                    "glass": med,
                    "semi_dia": wall.semi_dia_mm,
                    "comment": f"Chamber Liquid ({chamber.medium})",
                }
            )
            raw_surfs.append(
                {
                    "stype": "COORDBRK",
                    "thickness": prop_sign * chamber.depth_in_medium_mm,
                    "comment": "Chamber Tilt Return",
                    "parms": {3: -wall.tilt_x_deg, 4: -wall.tilt_y_deg, 6: 1.0},
                }
            )
        else:
            raw_surfs.append(
                {
                    "stype": "STANDARD",
                    "radius_mm": r_back,
                    "thickness": prop_sign * chamber.depth_in_medium_mm,
                    "glass": med,
                    "semi_dia": wall.semi_dia_mm,
                    "comment": f"Chamber Liquid ({chamber.medium})",
                    "auto_focus_solve": use_solve_focus,
                }
            )

    # Image surface
    raw_surfs.append({"stype": "STANDARD", "thickness": 0.0, "comment": "IMA"})

    for idx, sd in enumerate(raw_surfs):
        lines.extend(
            _emit_zmx_surface(
                idx,
                stype=sd.get("stype", "STANDARD"),
                radius_mm=sd.get("radius_mm"),
                thickness=sd.get("thickness", 0.0),
                glass=sd.get("glass"),
                conic=float(sd.get("conic", 0.0)),
                semi_dia=sd.get("semi_dia"),
                is_stop=bool(sd.get("is_stop", False)),
                comment=str(sd.get("comment", "")),
                parms=sd.get("parms"),
                auto_focus_solve=bool(sd.get("auto_focus_solve", False)),
            )
        )
    return "\n".join(lines) + "\n"
