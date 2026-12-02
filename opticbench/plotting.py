"""Native data-space optical plotting backend (Plotly-ready JSON, zero screenshot overlap).

Provides:
- `compute_layout_data`: exact surface sag curves, translucent glass/liquid polygons, and meridional ray traces (z, y).
- `compute_spot_data`:
  - `scatter` mode: exact (x_um, y_um) ray hits per field & wavelength via vectorized `calc`, with honest failure/out-of-box accounting.
  - `density` mode: native LensBench `spot_density(detail="full")` 2D matrix at auto box, OR custom `box_um` ROI re-binning via NumPy histogram2d.
"""

from __future__ import annotations

import math
import uuid
from pathlib import Path
from typing import Any

import numpy as np

from .compiler import CompiledBench, compile_bench
from .metrics.base import has_axicon_surface
from .models import BenchSpec, PlotOptions

LIQUID_SET = {
    "WATER", "GLYCEROL",
    "CARGILLE_TYPE_A", "CARGILLE_TYPE_B", "CARGILLE_TYPE_FF",
    "CARGILLE_TYPE_HF", "CARGILLE_TYPE_LDF", "CARGILLE_TYPE_37",
    "IMMOIL_ISO8036",
}


def _parse_lens_surface_meta(lens_text: str) -> list[dict[str, Any]]:
    """Extract surface numbers, types, glasses, and comments from compiled .lens text."""
    surfs: list[dict[str, Any]] = []
    for raw in lens_text.splitlines():
        line = raw.strip()
        if not line.startswith("surf "):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        label = parts[1]
        if label in ("OBJ", "IMA"):
            continue
        try:
            num = int(label)
        except ValueError:
            continue
        stype = "standard"
        glass = ""
        is_stop = False
        semi = None
        for tok in parts[2:]:
            if tok == "stop":
                is_stop = True
            elif tok.startswith("type="):
                stype = tok[5:]
            elif tok.startswith("glass="):
                glass = tok[6:]
            elif tok.startswith("semi="):
                try:
                    semi = float(tok[5:])
                except ValueError:
                    pass
        surfs.append({
            "surf_num": num,
            "type": stype,
            "glass": glass,
            "is_stop": is_stop,
            "semi": semi,
        })
    return surfs


def compute_layout_data(
    spec: BenchSpec,
    worker: Any,
    jobs_root: Path,
    options: PlotOptions | None = None,
) -> dict[str, Any]:
    """Compute exact 2D (z, y) ray-trace polylines and lens surface contours for interactive Plotly rendering."""
    opts = options or PlotOptions()
    compiled: CompiledBench = compile_bench(spec)
    job_id = f"lay-{uuid.uuid4().hex[:8]}"
    job_dir = jobs_root / job_id

    surf_meta = _parse_lens_surface_meta(compiled.lens_text)
    phys_surfs = [s for s in surf_meta if s["type"] != "coordbreak"]

    waves = spec.source.wavelengths_um
    p_wave = waves[spec.source.primary_index]
    fields = spec.source.fields
    max_fy = max((abs(f.y) for f in fields), default=0.0)
    max_fx = max((abs(f.x) for f in fields), default=0.0)

    n_rays = max(3, min(opts.layout_rays, 31))
    pys = np.linspace(-1.0, 1.0, n_rays).tolist()

    # Build batch: layout check (for yz_planar & violations) + sag per physical surface + rays
    calls: list[tuple[str, dict[str, Any]]] = [
        ("layout", {"out": str(job_dir / "check_only.png"), "rays": 3}),
    ]
    sag_surfs: list[int] = []
    for s in phys_surfs:
        if s["type"] != "paraxial":
            calls.append(("sag", {"surface": s["surf_num"], "num": 25, "detail": "full"}))
            sag_surfs.append(s["surf_num"])

    ray_tags: list[dict[str, Any]] = []
    # Always trace an axial reference ray (0,0,0,0) first to get exact global vertex z of every surface
    calls.append(("ray", {"hx": 0.0, "hy": 0.0, "px": 0.0, "py": 0.0, "wave": p_wave, "detail": "full"}))
    ray_tags.append({"role": "vertex_ref", "field_idx": 0, "wave_um": p_wave, "py": 0.0})

    if opts.layout_color == "wave":
        # Color by wavelength: trace all wavelengths for primary/on-axis field (plus edge if multiple fields)
        f_indices = [0] if len(fields) == 1 else [0, len(fields) - 1]
        for fi in f_indices:
            hy = (fields[fi].y / max_fy) if max_fy > 1e-12 else 0.0
            hx = (fields[fi].x / max_fx) if max_fx > 1e-12 else 0.0
            for wi, w_um in enumerate(waves):
                for py in pys:
                    calls.append(("ray", {"hx": hx, "hy": hy, "px": 0.0, "py": float(py), "wave": w_um, "detail": "full"}))
                    ray_tags.append({"role": "trace", "field_idx": fi, "wave_idx": wi, "wave_um": w_um, "py": float(py)})
    else:
        # Color by field: trace all fields at primary wavelength
        for fi, fpt in enumerate(fields):
            hy = (fpt.y / max_fy) if max_fy > 1e-12 else 0.0
            hx = (fpt.x / max_fx) if max_fx > 1e-12 else 0.0
            for py in pys:
                calls.append(("ray", {"hx": hx, "hy": hy, "px": 0.0, "py": float(py), "wave": p_wave, "detail": "full"}))
                ray_tags.append({"role": "trace", "field_idx": fi, "wave_idx": spec.source.primary_index, "wave_um": p_wave, "py": float(py)})

    raw_list = worker.run_session_batch(compiled.lens_text, job_dir, calls)
    ev_ids: list[str] = []

    layout_meta = raw_list[0]
    if layout_meta.get("evidence"):
        ev_ids.append(str(layout_meta["evidence"]))
    ld = layout_meta.get("data") or {}
    yz_planar = bool(ld.get("yz_planar", True))
    violations = ld.get("violations") or []

    sag_map: dict[int, dict[str, Any]] = {}
    offset = 1
    for snum, r in zip(sag_surfs, raw_list[offset : offset + len(sag_surfs)]):
        if not r.get("isError") and isinstance(r.get("data"), dict):
            sag_map[snum] = r["data"]
    offset += len(sag_surfs)

    ray_results = raw_list[offset:]
    vertex_z: dict[str, float] = {}
    vertex_y: dict[str, float] = {}
    max_ray_y_by_surf: dict[str, float] = {}
    traced_rays: list[dict[str, Any]] = []

    for tag, r in zip(ray_tags, ray_results):
        if r.get("evidence"):
            ev_ids.append(str(r["evidence"]))
        d = r.get("data") or {}
        rows = d.get("rows") or []
        if tag["role"] == "vertex_ref":
            for row in rows:
                sname = str(row.get("surface"))
                if isinstance(row.get("z"), (int, float)):
                    vertex_z[sname] = float(row["z"])
                if isinstance(row.get("y"), (int, float)):
                    vertex_y[sname] = float(row["y"])
            continue

        z_pts: list[float] = []
        y_pts: list[float] = []
        for row in rows:
            sname = str(row.get("surface"))
            if sname == "OBJ" and spec.source.object_distance_mm == "inf":
                # Start incoming collimated ray slightly ahead of surface 1
                z1 = vertex_z.get("1", 0.0)
                if isinstance(row.get("y"), (int, float)):
                    z_pts.append(z1 - max(10.0, spec.source.aperture_value * 0.8))
                    y_pts.append(float(row["y"]))
                continue
            zv, yv = row.get("z"), row.get("y")
            if isinstance(zv, (int, float)) and isinstance(yv, (int, float)):
                z_pts.append(float(zv))
                y_pts.append(float(yv))
                if sname not in vertex_z:
                    vertex_z[sname] = float(zv)
                prev_my = max_ray_y_by_surf.get(sname, 0.0)
                if abs(float(yv)) > prev_my:
                    max_ray_y_by_surf[sname] = abs(float(yv))

        if z_pts:
            traced_rays.append({
                "field_idx": tag["field_idx"],
                "wave_idx": tag["wave_idx"],
                "wave_um": tag["wave_um"],
                "py": round(tag["py"], 4),
                "z_mm": [round(v, 5) for v in z_pts],
                "y_mm": [round(v, 5) for v in y_pts],
                "lost_at": d.get("lost_at"),
            })

    # Build surface curves (z_mm, y_mm) and glass/liquid fill polygons
    # Map surf_num -> element_id for hover labels
    surf_to_el: dict[int, str] = {}
    for eid, snums in compiled.element_surface_map.items():
        for sn in snums:
            surf_to_el[sn] = eid

    surfaces_out: list[dict[str, Any]] = []
    surf_curves_by_num: dict[int, tuple[list[float], list[float], str]] = {}

    for s in phys_surfs:
        sn = s["surf_num"]
        z0 = vertex_z.get(str(sn))
        if z0 is None:
            continue
        y0 = vertex_y.get(str(sn), 0.0) if not yz_planar else 0.0
        sd = sag_map.get(sn)
        if sd and isinstance(sd.get("r_mm"), list) and isinstance(sd.get("sag_mm"), list) and len(sd["r_mm"]) >= 2:
            r_arr = [float(v) for v in sd["r_mm"]]
            sag_arr = [float(v) for v in sd["sag_mm"]]
            # Full meridian from -r_max to +r_max
            y_curve = [y0 - v for v in reversed(r_arr[1:])] + [y0 + v for v in r_arr]
            z_curve = [z0 + v for v in reversed(sag_arr[1:])] + [z0 + v for v in sag_arr]
        else:
            semi = s["semi"] or max(max_ray_y_by_surf.get(str(sn), 5.0) * 1.15, 3.0)
            y_curve = [y0 - semi, y0 + semi]
            z_curve = [z0, z0]

        surf_curves_by_num[sn] = (z_curve, y_curve, s["glass"])
        surfaces_out.append({
            "surf_num": sn,
            "element_id": surf_to_el.get(sn, "chamber" if sn in compiled.chamber_surfaces else ""),
            "type": s["type"],
            "glass_after": s["glass"],
            "is_stop": s["is_stop"],
            "z_mm": [round(v, 5) for v in z_curve],
            "y_mm": [round(v, 5) for v in y_curve],
        })

    # Add Image plane line
    z_ima = vertex_z.get("IMA")
    if z_ima is not None:
        ima_h = max(max_ray_y_by_surf.get("IMA", 2.0) * 1.5, 2.0)
        surfaces_out.append({
            "surf_num": compiled.image_surface,
            "element_id": "IMA",
            "type": "image",
            "glass_after": "",
            "is_stop": False,
            "z_mm": [round(z_ima, 5), round(z_ima, 5)],
            "y_mm": [round(-ima_h, 5), round(ima_h, 5)],
        })

    # Build translucent polygons for solid glasses & liquid chambers
    polygons: list[dict[str, Any]] = []
    for idx, s in enumerate(phys_surfs):
        g = s["glass"]
        if not g or g.upper() == "MIRROR":
            continue
        sn = s["surf_num"]
        if sn not in surf_curves_by_num:
            continue
        z1, y1, _ = surf_curves_by_num[sn]
        is_liquid = g.upper() in LIQUID_SET or g.lower().startswith(("ideal(", "model(")) and sn in compiled.chamber_surfaces

        # Find next physical surface or IMA
        if idx + 1 < len(phys_surfs) and phys_surfs[idx + 1]["surf_num"] in surf_curves_by_num:
            z2, y2, _ = surf_curves_by_num[phys_surfs[idx + 1]["surf_num"]]
        elif z_ima is not None:
            z2 = [z_ima, z_ima]
            y2 = [y1[0], y1[-1]]
        else:
            continue

        poly_z = z1 + list(reversed(z2)) + [z1[0]]
        poly_y = y1 + list(reversed(y2)) + [y1[0]]
        polygons.append({
            "surf_from": sn,
            "glass": g,
            "kind": "liquid" if is_liquid else "glass",
            "z_mm": [round(v, 5) for v in poly_z],
            "y_mm": [round(v, 5) for v in poly_y],
        })

    projection_note = (
        "YZ 截面光路（共面）"
        if yz_planar
        else "⚠ YZ 投影视图（系统含离面 3D 偏心/倾斜，非共面截面）"
    )

    return {
        "spec_sha256": compiled.spec_sha256,
        "yz_planar": yz_planar,
        "projection_note": projection_note,
        "color_by": opts.layout_color,
        "rays_per_field": n_rays,
        "surfaces": surfaces_out,
        "polygons": polygons,
        "rays": traced_rays,
        "violations": violations,
        "evidence_ids": sorted(set(ev_ids)),
    }


def _generate_hexapolar_pupil(rings: int) -> tuple[list[float], list[float]]:
    """Zemax standard Hexapolar pupil coordinates: center (0,0) + k=1..rings with 6*k rays at r=k/rings."""
    pxs: list[float] = [0.0]
    pys: list[float] = [0.0]
    n_rings = max(1, int(rings))
    for k in range(1, n_rings + 1):
        r = k / n_rings
        n_ang = 6 * k
        for j in range(n_ang):
            th = (2.0 * math.pi * j) / n_ang
            pxs.append(round(r * math.cos(th), 6))
            pys.append(round(r * math.sin(th), 6))
    return pxs, pys


def compute_spot_data(
    spec: BenchSpec,
    worker: Any,
    jobs_root: Path,
    options: PlotOptions | None = None,
    *,
    mode: str = "scatter",
    field_index: int = 0,
    box_um: float | None = None,
) -> dict[str, Any]:
    """Compute exact data-space spot scatter (x_um, y_um) OR 2D density grid with optional custom box_um re-binning."""
    opts = options or PlotOptions()
    compiled: CompiledBench = compile_bench(spec)
    job_id = f"spt-{uuid.uuid4().hex[:8]}"
    job_dir = jobs_root / job_id

    waves = spec.source.wavelengths_um
    fields = spec.source.fields
    fi = min(max(field_index, 0), len(fields) - 1)
    max_fy = max((abs(f.y) for f in fields), default=0.0)
    max_fx = max((abs(f.x) for f in fields), default=0.0)
    hy = (fields[fi].y / max_fy) if max_fy > 1e-12 else 0.0
    hx = (fields[fi].x / max_fx) if max_fx > 1e-12 else 0.0

    is_axicon = has_axicon_surface(spec)
    is_afocal = spec.source.afocal_image

    # Determine Airy disk applicability (Codex rule: no bogus circular-pupil Airy for axicon/afocal!)
    airy_um: float | None = None
    airy_note = ""
    if is_axicon:
        airy_note = "轴锥/环形角谱系统不适用圆瞳艾里斑参考"
    elif is_afocal:
        airy_note = "无焦像方系统不适用长度单位艾里斑"

    ev_ids: list[str] = []

    # --- Mode 0: Coherent Wave-Optics Diffraction PSF (Huygens PSF — shows real Bessel rings & diffraction Airy/coma!) ---
    if mode == "psf":
        p_wave = waves[spec.source.primary_index]
        p_wave_1based = spec.source.primary_index + 1
        pixels = max(32, min(int(opts.psf_pixels), 128))
        sampling = max(32, min(int(opts.psf_sampling), 128))
        delta_um = 0.0
        if box_um is not None and box_um > 0:
            delta_um = round(max(float(box_um) / pixels, 0.02), 4)
        elif is_axicon:
            # Auto-size window (~12 * r0) from marginal ray cone angle so Bessel core + 4-6 rings fill the square frame!
            probe = worker.run_session_batch(
                compiled.lens_text,
                job_dir / "psf_probe",
                [("ray", {"hx": hx, "hy": hy, "px": 0.0, "py": 0.8, "wave": p_wave, "detail": "full"})],
            )[0]
            rows = (probe.get("data") or {}).get("rows") or []
            sin_th = 0.05
            if len(rows) >= 2:
                exit_row = rows[-2]
                M = float(exit_row.get("M", 0.0))
                N = float(exit_row.get("N", 1.0))
                norm = math.hypot(M, N)
                if norm > 1e-9 and abs(M) > 1e-6:
                    sin_th = max(abs(M) / norm, 0.005)
            r0_est = (2.4048 * p_wave) / (2.0 * math.pi * sin_th)
            delta_um = round(min(max((r0_est * 12.0) / pixels, 0.08), 5.0), 3)

        h_args: dict[str, Any] = {
            "field": fi + 1,
            "wave": p_wave_1based,
            "sampling": sampling,
            "pixels": pixels,
            "detail": "full",
        }
        if delta_um > 0:
            h_args["delta"] = delta_um
        res = worker.run_session_batch(compiled.lens_text, job_dir, [("huygens_psf", h_args)])[0]
        if res.get("isError"):
            raise RuntimeError(res.get("text") or "惠更斯衍射 PSF 计算失败")
        if res.get("evidence"):
            ev_ids.append(str(res["evidence"]))
        d = res.get("data") or {}
        xs = d.get("x_um") or []
        ys = d.get("y_um") or []
        grid_2d = d.get("psf") or []
        if not (isinstance(xs, list) and isinstance(ys, list) and isinstance(grid_2d, list) and grid_2d):
            raise RuntimeError("huygens_psf 未返回有效二维光强分布")

        arr = np.asarray(grid_2d, dtype=np.float64)
        pk = float(np.max(arr)) if arr.size else 0.0
        norm_arr = (arr / pk) if pk > 1e-18 else arr

        # Estimate central lobe FWHM along horizontal slice through peak
        fwhm_um: float | None = None
        if arr.ndim == 2 and pk > 1e-18 and len(xs) == arr.shape[1]:
            xarr = np.asarray(xs, dtype=np.float64)
            r_pk, c_pk = np.unravel_index(int(np.argmax(norm_arr)), norm_arr.shape)
            prof = norm_arr[r_pk, c_pk:]
            r_ax = np.abs(xarr[c_pk:] - xarr[c_pk])
            below = np.where(prof <= 0.5)[0]
            if len(below) > 0 and below[0] > 0:
                k = int(below[0])
                y0, y1 = float(prof[k - 1]), float(prof[k])
                frac = (0.5 - y0) / (y1 - y0) if abs(y1 - y0) > 1e-12 else 0.0
                fwhm_um = round(float(2.0 * (r_ax[k - 1] + frac * (r_ax[k] - r_ax[k - 1]))), 4)

        dx_um = abs(float(xs[1] - xs[0])) if len(xs) > 1 else (delta_um or 1.0)
        eff_box = abs(float(xs[-1] - xs[0])) + dx_um if len(xs) > 1 else (delta_um * pixels)
        if not is_axicon and not is_afocal and isinstance(d.get("airy_um"), (int, float)):
            airy_um = float(d["airy_um"])

        return {
            "mode": "psf",
            "source": "huygens_psf",
            "field_idx": fi,
            "wave_um": p_wave,
            "scale": opts.spot_density_scale,
            "box_um": round(eff_box, 4),
            "bin_size_um": round(dx_um, 4),
            "pixels": len(xs),
            "x_um": [round(float(v), 4) for v in xs],
            "y_um": [round(float(v), 4) for v in ys],
            "z_2d": np.round(norm_arr, 6).tolist(),
            "fwhm_um": fwhm_um,
            "strehl": d.get("strehl") if (not is_axicon and not is_afocal) else None,
            "airy_um": airy_um,
            "airy_note": airy_note,
            "evidence_ids": ev_ids,
        }

    # --- Mode 1: Density Heatmap at Auto Box (uses LensBench native up-to-200k-ray spot_density!) ---
    if mode == "density" and (box_um is None or box_um <= 0):
        calls = [("spot_density", {"rays": opts.spot_density_rays, "ref": opts.spot_ref, "detail": "full"})]
        res = worker.run_session_batch(compiled.lens_text, job_dir, calls)[0]
        if res.get("isError"):
            raise RuntimeError(res.get("text") or "spot_density 计算失败")
        if res.get("evidence"):
            ev_ids.append(str(res["evidence"]))
        d = res.get("data") or {}
        field_grids = d.get("fields") or []
        if not isinstance(field_grids, list) or not field_grids:
            raise RuntimeError("spot_density 未返回有效二维密度数据")
        f_entry = field_grids[min(fi, len(field_grids) - 1)]
        grid_2d = f_entry.get("grid") or f_entry.get("density") or f_entry.get("hist") or f_entry
        if isinstance(f_entry, dict) and not isinstance(grid_2d, list):
            # Find the 2D list field dynamically
            for v in f_entry.values():
                if isinstance(v, list) and v and isinstance(v[0], list):
                    grid_2d = v
                    break

        x_um = d.get("x_um") or []
        y_um = d.get("y_um") or []
        auto_box = float(d.get("box_um") or (abs(x_um[-1] - x_um[0]) if len(x_um) > 1 else 100.0))
        bins = int(d.get("bins") or len(x_um) or 129)
        if not is_axicon and not is_afocal and isinstance(d.get("airy_um"), (int, float)):
            airy_um = float(d["airy_um"])

        return {
            "mode": "density",
            "source": "lensbench_native",
            "field_idx": fi,
            "ref": opts.spot_ref,
            "scale": opts.spot_density_scale,
            "box_um": round(auto_box, 4),
            "bin_size_um": round(auto_box / max(bins, 1), 4),
            "bins": bins,
            "n_pupil": d.get("n_pupil"),
            "x_um": x_um,
            "y_um": y_um,
            "z_2d": grid_2d,
            "airy_um": airy_um,
            "airy_note": airy_note,
            "clipped_fraction": None,
            "out_of_box_fraction": (1.0 - float(f_entry["in_box_fraction"])) if isinstance(f_entry, dict) and isinstance(f_entry.get("in_box_fraction"), (int, float)) else None,
            "rms_um": f_entry.get("rms_um") if isinstance(f_entry, dict) else None,
            "r995_um": f_entry.get("r995_um") if isinstance(f_entry, dict) else None,
            "evidence_ids": ev_ids,
        }

    # --- Mode 2: Scatter (Zemax Hexapolar or Grid) OR Custom-Box Density Re-binning via Vectorized `calc` ---
    ima = compiled.image_surface

    calls: list[tuple[str, dict[str, Any]]] = [
        ("spot", {"rings": opts.spot_rings, "ref": opts.spot_ref}),
    ]
    if not is_axicon and not is_afocal:
        calls.append(("psf", {"field": fi + 1, "sampling": 32}))

    # Reference chief ray at primary wave
    p_wave_1based = spec.source.primary_index + 1
    calls.append(("calc", {"expr": f"REAX({ima}, Hx={hx:.6g}, Hy={hy:.6g}, Px=0, Py=0, wave={p_wave_1based})"}))
    calls.append(("calc", {"expr": f"REAY({ima}, Hx={hx:.6g}, Hy={hy:.6g}, Px=0, Py=0, wave={p_wave_1based})"}))

    slice_meta: list[tuple[int, int]] = []  # (wave_idx, n_pts_launched)
    use_hexapolar = (mode == "scatter" and opts.spot_pattern == "hexapolar")

    if use_hexapolar:
        hex_px, hex_py = _generate_hexapolar_pupil(opts.spot_rings)
        # Pack (Px, Py) pairs into vectorized chunks strictly under LensBench's 400-char calc expr limit
        chunks: list[tuple[list[str], list[str]]] = []
        cur_x: list[str] = []
        cur_y: list[str] = []
        base_overhead = len(f"REAX({ima}, Hx={hx:.6g}, Hy={hy:.6g}, Px=[], Py=[], wave={len(waves)})") + 16
        cur_len = base_overhead
        for px_v, py_v in zip(hex_px, hex_py):
            sx = f"{round(px_v, 5):.5g}"
            sy = f"{round(py_v, 5):.5g}"
            add_len = len(sx) + len(sy) + 4  # ", " for each
            if cur_x and (cur_len + add_len > 355 or len(cur_x) >= 24):
                chunks.append((cur_x, cur_y))
                cur_x, cur_y = [], []
                cur_len = base_overhead
            cur_x.append(sx)
            cur_y.append(sy)
            cur_len += add_len
        if cur_x:
            chunks.append((cur_x, cur_y))

        for wi in range(len(waves)):
            w1 = wi + 1
            for c_px, c_py in chunks:
                if len(c_px) == 1:
                    px_expr = c_px[0]
                    py_expr = c_py[0]
                else:
                    px_expr = "[" + ",".join(c_px) + "]"
                    py_expr = "[" + ",".join(c_py) + "]"
                calls.append(("calc", {"expr": f"REAX({ima}, Hx={hx:.6g}, Hy={hy:.6g}, Px={px_expr}, Py={py_expr}, wave={w1})"}))
                calls.append(("calc", {"expr": f"REAY({ima}, Hx={hx:.6g}, Hy={hy:.6g}, Px={px_expr}, Py={py_expr}, wave={w1})"}))
                slice_meta.append((wi, len(c_px)))
    else:
        # Area-uniform circular pupil slices: used for custom-box density re-binning or explicit grid scatter
        n_grid_side = (2 * opts.spot_rings + 1) if mode == "scatter" else min(max(int(opts.spot_density_rays // 4), 31), 65)
        if n_grid_side % 2 == 0:
            n_grid_side += 1
        step = 2.0 / (n_grid_side - 1)
        py_vals = np.linspace(-1.0, 1.0, n_grid_side)
        for wi in range(len(waves)):
            w1 = wi + 1
            for py in py_vals:
                r2 = 1.0 - float(py * py)
                if r2 < -1e-9:
                    continue
                rmax = math.sqrt(max(r2, 0.0))
                if rmax < step * 0.4:
                    px_expr = "0"
                    n_pts = 1
                else:
                    n_half = max(1, int(math.floor(rmax / step)))
                    lo = -n_half * step
                    hi = n_half * step
                    px_expr = f"{lo:.6f}:{step:.6f}:{hi:.6f}"
                    n_pts = 2 * n_half + 1
                calls.append(("calc", {"expr": f"REAX({ima}, Hx={hx:.6g}, Hy={hy:.6g}, Px={px_expr}, Py={py:.6f}, wave={w1})"}))
                calls.append(("calc", {"expr": f"REAY({ima}, Hx={hx:.6g}, Hy={hy:.6g}, Px={px_expr}, Py={py:.6f}, wave={w1})"}))
                slice_meta.append((wi, n_pts))

    raw_list = worker.run_session_batch(compiled.lens_text, job_dir, calls)
    idx_cur = 0
    spot_res = raw_list[idx_cur]; idx_cur += 1
    if spot_res.get("evidence"):
        ev_ids.append(str(spot_res["evidence"]))
    spot_data = spot_res.get("data") or {}

    if not is_axicon and not is_afocal:
        psf_res = raw_list[idx_cur]; idx_cur += 1
        if psf_res.get("evidence"):
            ev_ids.append(str(psf_res["evidence"]))
        pd = psf_res.get("data") or {}
        if isinstance(pd.get("airy_um"), (int, float)):
            airy_um = float(pd["airy_um"])

    rx_chief = raw_list[idx_cur]; idx_cur += 1
    ry_chief = raw_list[idx_cur]; idx_cur += 1
    ref_x_mm = float((rx_chief.get("data") or {}).get("value") or 0.0) if not rx_chief.get("isError") else 0.0
    ref_y_mm = float((ry_chief.get("data") or {}).get("value") or 0.0) if not ry_chief.get("isError") else 0.0

    # Collect per-wave hits
    hits_x: dict[int, list[float]] = {wi: [] for wi in range(len(waves))}
    hits_y: dict[int, list[float]] = {wi: [] for wi in range(len(waves))}
    total_launched = 0
    total_valid = 0
    total_failed = 0
    batch_had_error = False

    for wi, n_pts in slice_meta:
        rx = raw_list[idx_cur]; ry = raw_list[idx_cur + 1]; idx_cur += 2
        total_launched += n_pts
        if rx.get("isError") or ry.get("isError"):
            batch_had_error = True
            total_failed += n_pts
            continue
        vx = (rx.get("data") or {}).get("value")
        vy = (ry.get("data") or {}).get("value")
        xs = vx if isinstance(vx, list) else ([vx] if isinstance(vx, (int, float)) else [])
        ys = vy if isinstance(vy, list) else ([vy] if isinstance(vy, (int, float)) else [])
        for xval, yval in zip(xs, ys):
            if isinstance(xval, (int, float)) and isinstance(yval, (int, float)) and math.isfinite(xval) and math.isfinite(yval):
                hits_x[wi].append(float(xval))
                hits_y[wi].append(float(yval))
                total_valid += 1
            else:
                total_failed += 1

    # Compute reference point (chief vs centroid)
    all_x_mm = [x for arr in hits_x.values() for x in arr]
    all_y_mm = [y for arr in hits_y.values() for y in arr]
    if opts.spot_ref == "centroid" and all_x_mm:
        ref_x_mm = float(np.mean(all_x_mm))
        ref_y_mm = float(np.mean(all_y_mm))

    # Convert to µm relative to reference
    series = []
    all_x_um: list[float] = []
    all_y_um: list[float] = []
    for wi, w_um in enumerate(waves):
        x_um = [round((x - ref_x_mm) * 1000.0, 4) for x in hits_x[wi]]
        y_um = [round((y - ref_y_mm) * 1000.0, 4) for y in hits_y[wi]]
        all_x_um.extend(x_um)
        all_y_um.extend(y_um)
        # Official LensBench RMS/GEO for this field & wave
        rms_mat = spot_data.get("rms") or []
        geo_mat = spot_data.get("geo") or []
        rms_w = rms_mat[fi][wi] if (fi < len(rms_mat) and wi < len(rms_mat[fi])) else None
        geo_w = geo_mat[fi][wi] if (fi < len(geo_mat) and wi < len(geo_mat[fi])) else None
        series.append({
            "wave_idx": wi,
            "wave_um": w_um,
            "x_um": x_um,
            "y_um": y_um,
            "n_valid": len(x_um),
            "rms_um": rms_w,
            "geo_um": geo_w,
        })

    # Honest status accounting (Codex Rule: never guess NaN == aperture clip!)
    unknown_fail_fraction = (
        None if batch_had_error else (round(total_failed / total_launched, 6) if total_launched > 0 else None)
    )

    if mode == "density":
        # Custom ROI box_um re-binning!
        half_b = float(box_um) / 2.0
        bins = 96
        x_arr = np.asarray(all_x_um, dtype=np.float64)
        y_arr = np.asarray(all_y_um, dtype=np.float64)
        in_mask = (np.abs(x_arr) <= half_b) & (np.abs(y_arr) <= half_b) if len(x_arr) else np.array([], dtype=bool)
        out_of_box_frac = float(1.0 - np.mean(in_mask)) if len(x_arr) > 0 else None
        H, xedges, yedges = np.histogram2d(
            x_arr[in_mask] if len(x_arr) else [],
            y_arr[in_mask] if len(y_arr) else [],
            bins=bins,
            range=[[-half_b, half_b], [-half_b, half_b]],
        )
        xc = ((xedges[:-1] + xedges[1:]) / 2.0).tolist()
        yc = ((yedges[:-1] + yedges[1:]) / 2.0).tolist()
        return {
            "mode": "density",
            "source": "custom_roi_rebin",
            "field_idx": fi,
            "ref": opts.spot_ref,
            "scale": opts.spot_density_scale,
            "box_um": round(float(box_um), 4),
            "bin_size_um": round(float(box_um) / bins, 4),
            "bins": bins,
            "n_pupil": total_launched,
            "n_valid": total_valid,
            "x_um": [round(v, 4) for v in xc],
            "y_um": [round(v, 4) for v in yc],
            "z_2d": H.T.tolist(),
            "airy_um": airy_um,
            "airy_note": airy_note,
            "clipped_fraction": None,
            "unknown_fail_fraction": unknown_fail_fraction,
            "out_of_box_fraction": round(out_of_box_frac, 6) if out_of_box_frac is not None else None,
            "evidence_ids": sorted(set(ev_ids)),
        }

    # Scatter mode: cap display points only if huge (metrics stay untouched from LensBench `spot`)
    display_decimated = False
    max_pts_per_wave = 3000
    for s in series:
        if len(s["x_um"]) > max_pts_per_wave:
            step_dec = max(1, len(s["x_um"]) // max_pts_per_wave)
            s["x_um"] = s["x_um"][::step_dec]
            s["y_um"] = s["y_um"][::step_dec]
            display_decimated = True

    poly_rms = (spot_data.get("poly_rms") or [None])[min(fi, len(spot_data.get("poly_rms") or [None]) - 1)]
    poly_geo = (spot_data.get("poly_geo") or [None])[min(fi, len(spot_data.get("poly_geo") or [None]) - 1)]

    return {
        "mode": "scatter",
        "pattern": "hexapolar" if use_hexapolar else "grid",
        "field_idx": fi,
        "ref": opts.spot_ref,
        "rings": opts.spot_rings,
        "ref_x_mm": round(ref_x_mm, 6),
        "ref_y_mm": round(ref_y_mm, 6),
        "airy_um": airy_um,
        "airy_note": airy_note,
        "poly_rms_um": poly_rms,
        "poly_geo_um": poly_geo,
        "total_launched": total_launched,
        "total_valid": total_valid,
        "clipped_fraction": None,
        "unknown_fail_fraction": unknown_fail_fraction,
        "display_decimated": display_decimated,
        "series": series,
        "evidence_ids": sorted(set(ev_ids)),
    }
