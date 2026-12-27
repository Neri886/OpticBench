"""Chromatic Aberration Spectral Analysis Engine (1nm-step axial focal shift,
multi-metric spectral curves, lateral color, longitudinal spherochromatism,
and axicon/Bessel chromatic drift).
"""

from __future__ import annotations

import copy
import math
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import numpy as np

from .compiler import CompiledBench, compile_bench
from .metrics.base import has_axicon_surface
from .models import BenchSpec, ChromaticRequest

CHROMATIC_METRIC_CATALOG: list[dict[str, Any]] = [
    # Group 1: Focus / Position
    {
        "id": "axial_focal_shift_um",
        "name": "轴向色焦移 Δf(λ)",
        "unit": "µm",
        "group": "focus",
        "default_on": True,
        "description": "相对参考波长的轴向焦点移动（常规系统走近轴色焦移含衍射焦深带；轴锥系统自动切为无衍射中心交点色移）",
    },
    {
        "id": "effl_mm",
        "name": "有效焦距 EFFL(λ)",
        "unit": "mm",
        "group": "focus",
        "default_on": False,
        "description": "各波长对应的近轴有效焦距（仅适用于单焦点非无焦系统）",
    },
    {
        "id": "bfl_mm",
        "name": "后截距 BFL(λ)",
        "unit": "mm",
        "group": "focus",
        "default_on": False,
        "description": "各波长对应的末面到近轴焦点距离（仅适用于单焦点非无焦系统）",
    },
    {
        "id": "lateral_shift_um",
        "name": "垂轴像高色移 Δy(λ)",
        "unit": "µm",
        "group": "focus",
        "default_on": False,
        "description": "指定视场下各波长主光线像高相对参考波长的偏移（适用于离轴视场）",
    },
    # Group 2: Spot & Image Quality on Fixed Reference Plane
    {
        "id": "rms_spot_um",
        "name": "RMS 弥散斑(λ)",
        "unit": "µm",
        "group": "quality",
        "default_on": True,
        "description": "固定参考波长像面上各单波长的几何点列图 RMS 半径",
    },
    {
        "id": "geo_spot_um",
        "name": "GEO 几何光斑半径(λ)",
        "unit": "µm",
        "group": "quality",
        "default_on": True,
        "description": "固定参考波长像面上各单波长的最大几何光斑半径",
    },
    {
        "id": "wavefront_rms_waves",
        "name": "波前 OPD RMS(λ)",
        "unit": "λ",
        "group": "quality",
        "default_on": False,
        "description": "固定像面上各单波长的真实出瞳 OPD RMS（去倾斜）",
    },
    {
        "id": "wavefront_pv_waves",
        "name": "波前 OPD PV(λ)",
        "unit": "λ",
        "group": "quality",
        "default_on": False,
        "description": "固定像面上各单波长的真实出瞳 OPD 峰谷值（去倾斜）",
    },
    {
        "id": "strehl",
        "name": "Strehl 比(λ)",
        "unit": "",
        "group": "quality",
        "default_on": False,
        "description": "固定像面上各单波长的 FFT PSF Strehl 比（仅适用于常规圆瞳非无焦系统）",
    },
    # Group 3: Aberrations & Axicon / Bessel Chromatic Drift
    {
        "id": "longitudinal_sa_mm",
        "name": "纵向球色差 LSA(λ)",
        "unit": "mm",
        "group": "aberration",
        "default_on": False,
        "description": "每个波长下边缘光线 (Py=1) 与近轴光线 (Py≈0) 轴向交点差（反映色球差）",
    },
    {
        "id": "bessel_center_shift_um",
        "name": "贝塞尔中心位置色移 Δz₀(λ)",
        "unit": "µm",
        "group": "bessel",
        "default_on": False,
        "description": "轴锥无衍射区中心 (Py=0.5 交轴点) 相对参考波长的轴向色移",
    },
    {
        "id": "bessel_wd_mm",
        "name": "贝塞尔起始工作距离 d₀(λ)",
        "unit": "mm",
        "group": "bessel",
        "default_on": False,
        "description": "轴锥无衍射区近轴直测起始工作距 z(py=0.001) 随波长变化（支持负值，缺失时回退对称公式）",
    },
    {
        "id": "bessel_span_mm",
        "name": "贝塞尔无衍射跨度 L(λ)",
        "unit": "mm",
        "group": "bessel",
        "default_on": False,
        "description": "轴锥近轴直测全跨度 |z(1.0) - z(0.001)| 随波长变化（与贝塞尔专项包完全同口径）",
    },
    {
        "id": "bessel_cone_angle_deg",
        "name": "轴锥出射锥角 θ(λ)",
        "unit": "°",
        "group": "bessel",
        "default_on": False,
        "description": "轴锥系统主光环 (Py=0.5) 出射半锥角随波长变化",
    },
]

CHROMATIC_METRIC_MAP = {m["id"]: m for m in CHROMATIC_METRIC_CATALOG}


def _build_wavelength_grid_nm(wmin_nm: float, wmax_nm: float, step_nm: float) -> list[float]:
    n = int(round((wmax_nm - wmin_nm) / step_nm)) + 1
    n = max(2, min(n, 601))
    arr = np.linspace(wmin_nm, wmax_nm, n)
    return [round(float(v), 4) for v in arr]


def _extract_last_opt_surface(compiled: CompiledBench) -> int:
    # Last optical surface before IMA (excluding coordbreak)
    if compiled.chamber_surfaces:
        return compiled.chamber_surfaces[-1]
    all_s = [s for snums in compiled.element_surface_map.values() for s in snums]
    return max(all_s) if all_s else max(1, compiled.image_surface - 1)


def _compute_bessel_axial_for_waves(
    spec: BenchSpec,
    compiled: CompiledBench,
    worker: Any,
    job_dir: Path,
    waves_um: list[float],
    ref_um: float,
    progress_cb: Any = None,
    cancel_check: Any = None,
) -> dict[str, list[float | None]]:
    """Trace Py=0.001, Py=0.5 & Py=1.0 rays across arbitrary wavelengths in batched calls (no recompile needed!)."""
    last_surf = _extract_last_opt_surface(compiled)
    # Include ref_um first so we get exact reference baseline z0_ref
    all_waves = [ref_um] + list(waves_um)
    chunk_size = 30  # 30 waves * 3 rays = 90 ray calls per session batch (very fast)

    z_near: list[float | None] = [None] * len(all_waves)
    z_half: list[float | None] = [None] * len(all_waves)
    z_full: list[float | None] = [None] * len(all_waves)
    theta_half: list[float | None] = [None] * len(all_waves)

    # Trace an axial reference ray once to get exact vertex z of last_surf
    ref_calls = [("ray", {"hx": 0.0, "hy": 0.0, "px": 0.0, "py": 0.0, "wave": ref_um, "detail": "full"})]
    ref_res = worker.run_session_batch(compiled.lens_text, job_dir / "ax_ref", ref_calls)[0]
    z_last_vertex = 0.0
    for row in (ref_res.get("data") or {}).get("rows") or []:
        if str(row.get("surface")) == str(last_surf) and isinstance(row.get("z"), (int, float)):
            z_last_vertex = float(row["z"])
            break

    for start in range(0, len(all_waves), chunk_size):
        if cancel_check and cancel_check():
            break
        sub = all_waves[start : start + chunk_size]
        calls: list[tuple[str, dict[str, Any]]] = []
        for w_um in sub:
            calls.append(("ray", {"hx": 0.0, "hy": 0.0, "px": 0.0, "py": 0.001, "wave": w_um, "detail": "full"}))
            calls.append(("ray", {"hx": 0.0, "hy": 0.0, "px": 0.0, "py": 0.5, "wave": w_um, "detail": "full"}))
            calls.append(("ray", {"hx": 0.0, "hy": 0.0, "px": 0.0, "py": 1.0, "wave": w_um, "detail": "full"}))
        res_list = worker.run_session_batch(compiled.lens_text, job_dir / f"ax_b{start}", calls)
        for i in range(len(sub)):
            r_near = res_list[3 * i]
            r_half = res_list[3 * i + 1]
            r_full = res_list[3 * i + 2]
            idx_global = start + i
            for r_obj, target_z, target_th in (
                (r_near, z_near, None),
                (r_half, z_half, theta_half),
                (r_full, z_full, None),
            ):
                if r_obj.get("isError"):
                    continue
                rows = (r_obj.get("data") or {}).get("rows") or []
                exit_row = None
                for row in rows:
                    if str(row.get("surface")) == str(last_surf):
                        exit_row = row
                        break
                if exit_row is None and len(rows) >= 2:
                    exit_row = rows[-2]
                if not exit_row:
                    continue
                y = float(exit_row.get("y", 0.0))
                z = float(exit_row.get("z", 0.0))
                M = float(exit_row.get("M", 0.0))
                N = float(exit_row.get("N", 1.0))
                if abs(M) < 1e-11:
                    continue
                z_axis_global = z - y * (N / M)
                target_z[idx_global] = z_axis_global - z_last_vertex
                if target_th is not None:
                    target_th[idx_global] = math.degrees(math.atan2(abs(M), abs(N)))
        if progress_cb:
            progress_cb(min(start + len(sub), len(all_waves)), len(all_waves))

    z0_ref = z_half[0]
    center_shift_um: list[float | None] = []
    wd_mm: list[float | None] = []
    span_mm: list[float | None] = []
    cone_deg: list[float | None] = []

    for i in range(1, len(all_waves)):
        zn = z_near[i]
        zh = z_half[i]
        zf = z_full[i]
        th = theta_half[i]
        if zh is not None and z0_ref is not None:
            center_shift_um.append(round((zh - z0_ref) * 1000.0, 4))
        else:
            center_shift_um.append(None)
        if zn is not None and zf is not None:
            wd_mm.append(round(zn, 5))
            span_mm.append(round(abs(zf - zn), 5))
        elif zh is not None and zf is not None:
            half_span = abs(zf - zh)
            span_mm.append(round(2.0 * half_span, 5))
            wd_mm.append(round(zf - 2.0 * (zf - zh), 5))
        else:
            span_mm.append(None)
            wd_mm.append(None)
        cone_deg.append(round(th, 5) if th is not None else None)

    return {
        "bessel_center_shift_um": center_shift_um,
        "bessel_wd_mm": wd_mm,
        "bessel_span_mm": span_mm,
        "bessel_cone_angle_deg": cone_deg,
    }


def run_chromatic_analysis(
    req: ChromaticRequest,
    worker: Any,
    jobs_root: Path,
    *,
    progress_cb: Any = None,
    cancel_check: Any = None,
) -> dict[str, Any]:
    """Execute full chromatic aberration spectral analysis on `req.spec`."""
    spec = copy.deepcopy(req.spec)
    is_axicon = has_axicon_surface(spec)
    is_afocal = spec.source.afocal_image

    waves_nm = _build_wavelength_grid_nm(req.wmin_nm, req.wmax_nm, req.step_nm)
    waves_um = [round(w / 1000.0, 6) for w in waves_nm]
    n_waves = len(waves_nm)

    ref_nm = req.ref_nm if req.ref_nm is not None else round(spec.source.wavelengths_um[spec.source.primary_index] * 1000.0, 3)
    ref_um = round(ref_nm / 1000.0, 6)

    fields = spec.source.fields
    fi = min(max(req.field_index, 0), len(fields) - 1)
    max_fy = max((abs(f.y) for f in fields), default=0.0)
    max_fx = max((abs(f.x) for f in fields), default=0.0)
    hy = (fields[fi].y / max_fy) if max_fy > 1e-12 else 0.0
    hx = (fields[fi].x / max_fx) if max_fx > 1e-12 else 0.0

    selected = list(dict.fromkeys(req.metrics or ["axial_focal_shift_um", "rms_spot_um", "geo_spot_um"]))
    job_dir = jobs_root / f"chr-{uuid.uuid4().hex[:8]}"
    job_dir.mkdir(parents=True, exist_ok=True)

    # Prepare 3-wavelength reference spec [wmin, ref, wmax] for focal_shift / lateral_color / longitudinal / seidel
    tri_waves = sorted({round(req.wmin_nm / 1000.0, 6), ref_um, round(req.wmax_nm / 1000.0, 6)})
    if len(tri_waves) == 1:
        tri_waves = [round(ref_um - 0.05, 6), ref_um, round(ref_um + 0.05, 6)]
    p_idx_tri = min(range(len(tri_waves)), key=lambda i: abs(tri_waves[i] - ref_um))
    spec_tri = copy.deepcopy(spec)
    spec_tri.source.wavelengths_um = tri_waves
    spec_tri.source.primary_index = p_idx_tri
    comp_tri = compile_bench(spec_tri)

    series: dict[str, list[float | None]] = {m: [None] * n_waves for m in selected}
    metric_notes: dict[str, str] = {}
    ev_ids: list[str] = []

    dl_dof_um: float | None = None
    lateral_color_curve: dict[str, Any] | None = None
    longitudinal_curve: dict[str, Any] | None = None
    seidel_summary: dict[str, Any] | None = None

    # Step 1: Fast native LensBench chromatic diagnostics on tri-wave reference model
    init_calls: list[tuple[str, dict[str, Any]]] = []
    init_names: list[str] = []
    if not is_axicon and not is_afocal:
        init_calls.append(("focal_shift", {"wmin": waves_um[0], "wmax": waves_um[-1], "num": n_waves, "detail": "full"}))
        init_names.append("focal_shift")
        init_calls.append(("longitudinal", {"num": 21, "detail": "full"}))
        init_names.append("longitudinal")
        init_calls.append(("seidel", {}))
        init_names.append("seidel")
        if len(fields) > 1 or abs(fields[0].y) > 1e-9 or abs(fields[0].x) > 1e-9:
            init_calls.append(("lateral_color", {"num": 21, "detail": "full"}))
            init_names.append("lateral_color")

    if init_calls:
        raw_init = worker.run_session_batch(comp_tri.lens_text, job_dir / "init", init_calls)
        init_map = dict(zip(init_names, raw_init))
        for r in raw_init:
            if r.get("evidence"):
                ev_ids.append(str(r["evidence"]))

        fs_r = init_map.get("focal_shift")
        if fs_r and not fs_r.get("isError"):
            fs_d = fs_r.get("data") or {}
            if isinstance(fs_d.get("dl_range_um"), (int, float)):
                dl_dof_um = round(float(fs_d["dl_range_um"]), 4)
            fs_w = fs_d.get("wave_um") or []
            fs_s = fs_d.get("shift_um") or []
            if "axial_focal_shift_um" in selected and len(fs_w) == n_waves and len(fs_s) == n_waves:
                series["axial_focal_shift_um"] = [round(float(v), 4) if isinstance(v, (int, float)) and math.isfinite(v) else None for v in fs_s]
            elif "axial_focal_shift_um" in selected and fs_w and fs_s:
                # Interpolate onto exact requested grid if LensBench nudged endpoint count
                interp_vals = np.interp(waves_um, fs_w, fs_s)
                series["axial_focal_shift_um"] = [round(float(v), 4) for v in interp_vals]

        lc_r = init_map.get("lateral_color")
        if lc_r and not lc_r.get("isError"):
            lc_d = lc_r.get("data") or {}
            if isinstance(lc_d.get("field"), list) and isinstance(lc_d.get("dy"), list):
                lateral_color_curve = {
                    "field": lc_d["field"],
                    "field_type": lc_d.get("field_type", "angle"),
                    "waves_um": lc_d.get("waves_um") or tri_waves,
                    "dy_um": lc_d["dy"],
                    "extreme_um": lc_d.get("extreme"),
                    "airy_um": lc_d.get("airy_um"),
                }

        lg_r = init_map.get("longitudinal")
        if lg_r and not lg_r.get("isError"):
            lg_d = lg_r.get("data") or {}
            if isinstance(lg_d.get("pupil"), list) and isinstance(lg_d.get("dz"), list):
                longitudinal_curve = {
                    "pupil": lg_d["pupil"],
                    "waves_um": lg_d.get("waves_um") or tri_waves,
                    "dz_mm": lg_d["dz"],
                }

        sd_r = init_map.get("seidel")
        if sd_r and not sd_r.get("isError"):
            sd_d = sd_r.get("data") or {}
            seidel_summary = {
                "LCA_mm": sd_d.get("LCA"),
                "TCA_mm": sd_d.get("TCA"),
                "CI_mm": (sd_d.get("sum") or {}).get("CI"),
                "CII_mm": (sd_d.get("sum") or {}).get("CII"),
                "W020_waves": (sd_d.get("waves") or {}).get("W020"),
                "W111_waves": (sd_d.get("waves") or {}).get("W111"),
            }

    if progress_cb:
        progress_cb(int(n_waves * 0.15), n_waves)

    # Step 2: Axicon / Bessel 1nm ray-crossing chromatic curves (if requested OR if axicon requested axial_focal_shift_um)
    bessel_keys = {"bessel_center_shift_um", "bessel_wd_mm", "bessel_span_mm", "bessel_cone_angle_deg"}
    need_bessel = bool(bessel_keys.intersection(selected)) or (is_axicon and "axial_focal_shift_um" in selected)
    if need_bessel:
        if is_axicon:
            b_res = _compute_bessel_axial_for_waves(
                spec_tri,
                comp_tri,
                worker,
                job_dir,
                waves_um,
                ref_um,
                cancel_check=cancel_check,
            )
            for bk in bessel_keys:
                if bk in selected:
                    series[bk] = b_res[bk]
            if "axial_focal_shift_um" in selected:
                series["axial_focal_shift_um"] = b_res["bessel_center_shift_um"]
                metric_notes["axial_focal_shift_um"] = "轴锥系统无单一近轴焦点，已自动采用无衍射中心交点 (Py=0.5) 相对参考波长的轴向色移"
        else:
            for bk in bessel_keys:
                if bk in selected:
                    metric_notes[bk] = "当前系统不含轴锥镜，贝塞尔无衍射色差不适用"

    # Gate inapplicable metrics on axicon / afocal
    if is_axicon or is_afocal:
        reason = "轴锥/无焦系统无单一近轴焦距或圆瞳 Strehl，已门控置空"
        for m in ("effl_mm", "bfl_mm", "strehl"):
            if m in selected:
                metric_notes[m] = reason

    # Step 3: 24-wavelength chunked batching on FIXED reference image plane!
    # Pin ref_um as wave #1 (primary) in EVERY chunk so auto_focus/chief-ray stays locked to ref_um!
    need_spot = bool({"rms_spot_um", "geo_spot_um"}.intersection(selected))
    need_effl = ("effl_mm" in selected) and not is_axicon and not is_afocal
    need_bfl = ("bfl_mm" in selected) and not is_axicon and not is_afocal
    need_lat_w = "lateral_shift_um" in selected
    need_wf = bool({"wavefront_rms_waves", "wavefront_pv_waves"}.intersection(selected))
    need_strehl = ("strehl" in selected) and not is_axicon and not is_afocal
    need_lsa = ("longitudinal_sa_mm" in selected) and not is_axicon and not is_afocal

    need_chunking = any([need_spot, need_effl, need_bfl, need_lat_w, need_wf, need_strehl, need_lsa])

    if need_chunking:
        chunk_w = 23  # +1 primary ref_um = 24 wavelengths max per .lens file
        total_chunks = math.ceil(n_waves / chunk_w)
        for c_idx in range(total_chunks):
            if cancel_check and cancel_check():
                break
            start = c_idx * chunk_w
            sub_um = waves_um[start : start + chunk_w]
            k_len = len(sub_um)

            spec_c = copy.deepcopy(spec)
            spec_c.source.wavelengths_um = [ref_um] + sub_um
            spec_c.source.primary_index = 0  # Lock primary focus & chief ray to ref_um!
            comp_c = compile_bench(spec_c)
            ima = comp_c.image_surface

            calls: list[tuple[str, dict[str, Any]]] = []
            tags: list[tuple[str, Any]] = []

            if need_spot:
                calls.append(("spot", {"rings": req.spot_rings, "ref": "chief"}))
                tags.append(("spot", None))
            if need_effl:
                expr = f"EFFL(wave=2:{k_len + 1})" if k_len > 1 else "EFFL(wave=2)"
                calls.append(("calc", {"expr": expr}))
                tags.append(("effl", None))
            if need_bfl:
                # lb.exe calc does not expose BFL(); compute exact paraxial BFL(λ) via py=0.001 ray crossing
                calls.append(("ray", {"hx": 0.0, "hy": 0.0, "px": 0.0, "py": 0.0, "wave": ref_um, "detail": "full"}))
                tags.append(("bfl_ref", None))
                for wi_local, w_um_val in enumerate(sub_um):
                    calls.append(("ray", {"hx": 0.0, "hy": 0.0, "px": 0.0, "py": 0.001, "wave": w_um_val, "detail": "full"}))
                    tags.append(("bfl_ray", wi_local))
            if need_lat_w:
                w_arg = f"2:{k_len + 1}" if k_len > 1 else "2"
                expr = f"(REAY({ima}, Hx={hx:.6g}, Hy={hy:.6g}, Px=0, Py=0, wave={w_arg}) - REAY({ima}, Hx={hx:.6g}, Hy={hy:.6g}, Px=0, Py=0, wave=1)) * 1000"
                calls.append(("calc", {"expr": expr}))
                tags.append(("lat_w", None))
            if need_lsa:
                calls.append(("longitudinal", {"num": 11, "detail": "full"}))
                tags.append(("lsa", None))
            if need_wf:
                for wi_local in range(k_len):
                    calls.append(("wavefront", {"field": fi + 1, "wave": wi_local + 2, "grid": 33, "remove": "tilt"}))
                    tags.append(("wf", wi_local))
            if need_strehl:
                for wi_local in range(k_len):
                    calls.append(("psf", {"field": fi + 1, "wave": wi_local + 2, "sampling": 32}))
                    tags.append(("strehl", wi_local))

            res_list = worker.run_session_batch(comp_c.lens_text, job_dir / f"c{c_idx}", calls)
            last_opt_c = _extract_last_opt_surface(comp_c)
            z_last_vtx_c: float | None = None
            for (tag, payload), r in zip(tags, res_list):
                if r.get("isError"):
                    continue
                d = r.get("data") or {}
                if tag == "bfl_ref":
                    for row in d.get("rows") or []:
                        if str(row.get("surface")) == str(last_opt_c) and isinstance(row.get("z"), (int, float)):
                            z_last_vtx_c = float(row["z"])
                            break
                elif tag == "bfl_ray":
                    wi_local = int(payload)
                    if d.get("lost_at") is not None:
                        continue
                    rows = d.get("rows") or []
                    exit_row = next((row for row in rows if str(row.get("surface")) == str(last_opt_c)), None)
                    if exit_row is None and len(rows) >= 2:
                        exit_row = rows[-2]
                    if exit_row:
                        y_v = float(exit_row.get("y", 0.0))
                        z_v = float(exit_row.get("z", 0.0))
                        m_v = float(exit_row.get("M", 0.0))
                        n_v = float(exit_row.get("N", 1.0))
                        vtx = z_last_vtx_c if z_last_vtx_c is not None else z_v
                        if abs(m_v) > 1e-11:
                            bfl_val = (z_v - y_v * (n_v / m_v)) - vtx
                            if math.isfinite(bfl_val):
                                series["bfl_mm"][start + wi_local] = round(bfl_val, 4)
                elif tag == "spot":
                    rms_mat = d.get("rms") or []
                    geo_mat = d.get("geo") or []
                    if fi < len(rms_mat) and isinstance(rms_mat[fi], list):
                        row = rms_mat[fi]
                        for wi_local in range(k_len):
                            if wi_local + 1 < len(row) and isinstance(row[wi_local + 1], (int, float)) and math.isfinite(row[wi_local + 1]):
                                if "rms_spot_um" in selected:
                                    series["rms_spot_um"][start + wi_local] = round(float(row[wi_local + 1]), 4)
                    if fi < len(geo_mat) and isinstance(geo_mat[fi], list):
                        row = geo_mat[fi]
                        for wi_local in range(k_len):
                            if wi_local + 1 < len(row) and isinstance(row[wi_local + 1], (int, float)) and math.isfinite(row[wi_local + 1]):
                                if "geo_spot_um" in selected:
                                    series["geo_spot_um"][start + wi_local] = round(float(row[wi_local + 1]), 4)
                elif tag in ("effl", "bfl", "lat_w"):
                    val = d.get("value")
                    vals = val if isinstance(val, list) else [val]
                    target_key = "effl_mm" if tag == "effl" else ("bfl_mm" if tag == "bfl" else "lateral_shift_um")
                    digits = 4 if tag != "lat_w" else 3
                    for wi_local, v in enumerate(vals[:k_len]):
                        if isinstance(v, (int, float)) and math.isfinite(v):
                            series[target_key][start + wi_local] = round(float(v), digits)
                elif tag == "lsa":
                    dz_mat = d.get("dz") or []
                    for wi_local in range(k_len):
                        if wi_local + 1 < len(dz_mat):
                            row = dz_mat[wi_local + 1]
                            if isinstance(row, list) and len(row) >= 2:
                                v0, v1 = row[0], row[-1]
                                if isinstance(v0, (int, float)) and isinstance(v1, (int, float)) and math.isfinite(v0) and math.isfinite(v1):
                                    series["longitudinal_sa_mm"][start + wi_local] = round(float(v1 - v0), 5)
                elif tag == "wf":
                    wi_local = int(payload)
                    rms_v = d.get("rms_waves") if isinstance(d.get("rms_waves"), (int, float)) else d.get("rms")
                    pv_v = d.get("pv_waves") if isinstance(d.get("pv_waves"), (int, float)) else d.get("pv")
                    if "wavefront_rms_waves" in selected and isinstance(rms_v, (int, float)) and math.isfinite(rms_v):
                        series["wavefront_rms_waves"][start + wi_local] = round(float(rms_v), 5)
                    if "wavefront_pv_waves" in selected and isinstance(pv_v, (int, float)) and math.isfinite(pv_v):
                        series["wavefront_pv_waves"][start + wi_local] = round(float(pv_v), 5)
                elif tag == "strehl":
                    wi_local = int(payload)
                    st_v = d.get("strehl") if isinstance(d.get("strehl"), (int, float)) else d.get("peak")
                    if isinstance(st_v, (int, float)) and math.isfinite(st_v):
                        series["strehl"][start + wi_local] = round(float(st_v), 5)

            if progress_cb:
                done = int(n_waves * (0.15 + 0.85 * ((c_idx + 1) / total_chunks)))
                progress_cb(min(done, n_waves), n_waves)

    # Build concise summary statistics
    summary: dict[str, Any] = {
        "n_waves": n_waves,
        "wmin_nm": waves_nm[0],
        "wmax_nm": waves_nm[-1],
        "step_nm": req.step_nm,
        "ref_nm": ref_nm,
        "is_axicon": is_axicon,
        "dl_dof_um": dl_dof_um,
        "metric_stats": {},
    }
    for m_id, vals in series.items():
        valid_pairs = [(w, v) for w, v in zip(waves_nm, vals) if v is not None]
        if not valid_pairs:
            summary["metric_stats"][m_id] = None
            continue
        min_w, min_v = min(valid_pairs, key=lambda x: x[1])
        max_w, max_v = max(valid_pairs, key=lambda x: x[1])
        # Value closest to ref_nm
        ref_w, ref_v = min(valid_pairs, key=lambda x: abs(x[0] - ref_nm))
        summary["metric_stats"][m_id] = {
            "min": round(min_v, 4),
            "min_nm": min_w,
            "max": round(max_v, 4),
            "max_nm": max_w,
            "pv_range": round(max_v - min_v, 4),
            "at_ref": round(ref_v, 4),
            "at_ref_nm": ref_w,
        }

    return {
        "spec_sha256": comp_tri.spec_sha256,
        "field_idx": fi,
        "waves_nm": waves_nm,
        "ref_nm": ref_nm,
        "dl_dof_um": dl_dof_um,
        "series": series,
        "metric_notes": metric_notes,
        "summary": summary,
        "lateral_color_curve": lateral_color_curve,
        "longitudinal_curve": longitudinal_curve,
        "seidel_summary": seidel_summary,
        "evidence_ids": sorted(set(ev_ids)),
    }


class ChromaticService:
    """Async progress-tracked runner for 1nm-step multi-metric chromatic analysis."""

    def __init__(self, worker: Any, jobs_root: Path):
        self.worker = worker
        self.jobs_root = jobs_root
        self._jobs: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def submit(self, req: ChromaticRequest) -> dict[str, Any]:
        waves_nm = _build_wavelength_grid_nm(req.wmin_nm, req.wmax_nm, req.step_nm)
        job_id = f"chr-{uuid.uuid4().hex[:8]}"
        job = {
            "job_id": job_id,
            "status": "queued",
            "completed_waves": 0,
            "total_waves": len(waves_nm),
            "created_at": time.time(),
            "finished_at": None,
            "error": None,
            "cancel_requested": False,
            "result": None,
        }
        with self._lock:
            self._jobs[job_id] = job

        t = threading.Thread(target=self._run_worker, args=(job_id, req), daemon=True)
        t.start()
        return self.get(job_id)

    def get(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            j = self._jobs.get(job_id)
            if j is None:
                raise KeyError(f"色差分析任务不存在: {job_id}")
            return copy.deepcopy(j)

    def cancel(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            j = self._jobs.get(job_id)
            if j is None:
                raise KeyError(f"色差分析任务不存在: {job_id}")
            j["cancel_requested"] = True
            return copy.deepcopy(j)

    def _run_worker(self, job_id: str, req: ChromaticRequest) -> None:
        with self._lock:
            self._jobs[job_id]["status"] = "running"

        def _prog(done: int, total: int) -> None:
            with self._lock:
                self._jobs[job_id]["completed_waves"] = done
                self._jobs[job_id]["total_waves"] = total

        def _cancelled() -> bool:
            with self._lock:
                return bool(self._jobs[job_id]["cancel_requested"])

        try:
            res = run_chromatic_analysis(
                req,
                self.worker,
                self.jobs_root,
                progress_cb=_prog,
                cancel_check=_cancelled,
            )
            with self._lock:
                if self._jobs[job_id]["cancel_requested"]:
                    self._jobs[job_id]["status"] = "cancelled"
                else:
                    self._jobs[job_id]["status"] = "done"
                    self._jobs[job_id]["completed_waves"] = self._jobs[job_id]["total_waves"]
                    self._jobs[job_id]["result"] = res
                self._jobs[job_id]["finished_at"] = time.time()
        except Exception as exc:
            with self._lock:
                self._jobs[job_id]["status"] = "failed"
                self._jobs[job_id]["error"] = str(exc)
                self._jobs[job_id]["finished_at"] = time.time()
