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
    "FSILICA": "SILICA",
    "F_SILICA": "SILICA",
    "SIO2": "SILICA",
    "UVFS": "SILICA",
    "CORNING 7980": "SILICA",
    "JGS1": "SILICA",
    "JGS2": "SILICA",
    "JGS3": "SILICA",
    "FEP": "ideal(1.344)",
    "PBS": "WATER",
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


def normalize_material(
    material: str | None,
    *,
    custom_nd: float | None = None,
    custom_vd: float | None = None,
) -> str | None:
    if material is None:
        return None
    m = material.strip()
    if not m or m.upper() == "AIR":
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


def expand_element_surfaces(el: ElementSpec) -> list[SurfaceSegment]:
    """Return physical surface segments for an element (expanding shorthand kinds)."""
    if el.surfaces:
        return [copy.deepcopy(s) for s in el.surfaces]

    p = el.params or {}
    semi = el.clear_semi_dia_mm or (p.get("diameter_mm") / 2.0 if p.get("diameter_mm") else None)

    if el.kind == "paraxial_objective":
        mag = float(p.get("mag", 10.0))
        tube_f = float(p.get("tube_f_mm", 200.0))
        f_mm = float(p.get("efl_mm", tube_f / mag))
        if abs(f_mm) < 1e-6:
            raise ValueError(f"元件 {el.id}: 物镜焦距不能为 0")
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
        f_mm = float(p.get("f_mm", 100.0))
        if abs(f_mm) < 1e-6:
            raise ValueError(f"元件 {el.id}: 理想透镜焦距不能为 0")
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
        f_mm = float(p.get("f_mm", 100.0))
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


def compile_bench(spec: BenchSpec) -> CompiledBench:
    """Compile a validated BenchSpec into a LensBench .lens text document."""
    warnings: list[str] = []
    canonical_json = json.dumps(spec.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
    spec_sha = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()[:16]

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
    wall_has_tilt = (
        chamber.mode == "dish_liquid"
        and (abs(chamber.wall.tilt_x_deg) > 1e-12 or abs(chamber.wall.tilt_y_deg) > 1e-12)
    )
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
                if norm_glass == "MIRROR":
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
            if has_coordbreak and spec.elements and spec.elements[-1].pose.is_nonzero():
                # CB cannot carry glass; add a flat interface at nominal rear vertex
                n_iface = _add_raw(
                    lambda n, t, g, m=med: f'surf {n}  T={t if isinstance(t, str) else _fmt_num(t)}  glass={m}  comment="Immersion Medium"'
                )
                chamber_surfaces.append(n_iface)
            else:
                emitted[-1]["trailing_glass"] = med
            if use_solve_focus:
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
        warnings=warnings,
    )


def make_air_baseline_spec(spec: BenchSpec) -> BenchSpec:
    """Clone spec with chamber switched to pure air for Air vs Chamber comparison."""
    air_spec = copy.deepcopy(spec)
    air_spec.image_plane.chamber = ChamberSpec(mode="air")
    return air_spec
