"""Transparent, inspectable & exportable calculation/extraction rules for every OpticBench metric.

Allows users (via the UI rule viewer & .py export) and the LLM Agent (via `inspect_metric_rules`)
to audit the exact mathematical definition, underlying engine data extraction path, wavelength
handling, applicability gates, and executable Python reference implementation of any metric.
"""

from __future__ import annotations

import textwrap
from typing import TYPE_CHECKING, Any

from .base import MetricSpec

if TYPE_CHECKING:
    from .registry import MetricRegistry


# Canonical transparent Python rules for all built-in metrics (general + bessel_beam)
BUILTIN_METRIC_RULES: dict[str, dict[str, str]] = {
    # ---------------- General Imaging Metrics ----------------
    "effl_mm": {
        "formula": "主波长：paraxial['EFFL']；分波长近轴直算：EFFL(λ) = -y_in / tan(θ'_out) = -y_in * (N / M)（py=0.001 近轴光线，无穷远物距）",
        "data_source": "LensBench `paraxial` (EFFL) + 分波长近轴光线 `ray(hx=0, hy=0, px=0, py=0.001, wave=λ)`",
        "wavelength_policy": "主值取主波长 EFFL；多波长系统同步按各波长近轴光线分别计算 EFFL(λ) 展示分项。",
        "applicability": "仅适用于单焦点、非无焦、非轴锥面系统。",
        "python_code": textwrap.dedent("""\
            def calc_effl_mm(paraxial_data: dict, per_wave_rays: dict[float, dict], epd_mm: float, primary_wave_um: float) -> dict:
                # 1. 主波长近轴有效焦距（直接读取光学引擎近轴基点）
                primary_val = float(paraxial_data["EFFL"])
                # 2. 各波长近轴有效焦距：追 py=0.001 平行入射近轴光线
                y_in = 0.001 * (epd_mm / 2.0)
                per_wave = {}
                for wave_um, exit_row in per_wave_rays.items():
                    if abs(wave_um - primary_wave_um) < 1e-6:
                        per_wave[wave_um] = primary_val
                    else:
                        M, N = float(exit_row["M"]), float(exit_row["N"])
                        per_wave[wave_um] = (-y_in * N / M) if abs(M) > 1e-11 else None
                return {"value": primary_val, "per_wavelength": per_wave}
        """),
    },
    "bfl_mm": {
        "formula": "主波长：paraxial['BFL']；分波长近轴直算：BFL(λ) = (z_exit - y_exit * N / M) - z_last_vertex（py=0.001 近轴光线）",
        "data_source": "LensBench `paraxial` (BFL) + 分波长近轴光线 `ray(py=0.001, wave=λ)`",
        "wavelength_policy": "主值取主波长 BFL；多波长系统同步输出每个波长各自的近轴后截距 BFL(λ)。",
        "applicability": "仅适用于单焦点、非无焦、非轴锥面系统。",
        "python_code": textwrap.dedent("""\
            def calc_bfl_mm(paraxial_data: dict, per_wave_rays: dict[float, dict], z_last_vertex: float, primary_wave_um: float) -> dict:
                primary_val = float(paraxial_data["BFL"])
                per_wave = {}
                for wave_um, exit_row in per_wave_rays.items():
                    if abs(wave_um - primary_wave_um) < 1e-6:
                        per_wave[wave_um] = primary_val
                    else:
                        y, z, M, N = float(exit_row["y"]), float(exit_row["z"]), float(exit_row["M"]), float(exit_row["N"])
                        per_wave[wave_um] = ((z - y * N / M) - z_last_vertex) if abs(M) > 1e-11 else None
                return {"value": primary_val, "per_wavelength": per_wave}
        """),
    },
    "totr_mm": {
        "formula": "TOTR = Σ thickness(surface_1 .. surface_N)（第 1 面顶点到像面的几何轴向总长）",
        "data_source": "LensBench `paraxial` (TOTR)",
        "wavelength_policy": "纯机械/几何轴向总长，与波长无关。",
        "applicability": "适用于全部序列光路系统。",
        "python_code": textwrap.dedent("""\
            def calc_totr_mm(paraxial_data: dict) -> float:
                # 第 1 个光学面顶点至像面的几何总长（与波长无关）
                return float(paraxial_data["TOTR"])
        """),
    },
    "rms_spot_um": {
        "formula": "RMS = sqrt( (1/N) * Σ [(x_i - x_ref)² + (y_i - y_ref)²] )，单波长从 spot['rms'][field][wave] 读取，复色总值从 spot['poly_rms'][field] 读取",
        "data_source": "LensBench `spot` -> `poly_rms[field_idx]`（复色主值）及 `rms[field_idx][wave_idx]`（分波长矩阵）",
        "wavelength_policy": "主值显示当前视场复色 RMS（或单波长 RMS）；多波长时自动展示各单波长 RMS(λ)。",
        "applicability": "适用于全部序列光路系统。",
        "python_code": textwrap.dedent("""\
            def calc_rms_spot_um(spot_data: dict, field_idx: int, waves_um: list[float]) -> dict:
                poly_val = float(spot_data["poly_rms"][field_idx])
                per_wave = {}
                rms_matrix = spot_data.get("rms") or []
                if field_idx < len(rms_matrix) and isinstance(rms_matrix[field_idx], list):
                    for w_idx, w_um in enumerate(waves_um):
                        if w_idx < len(rms_matrix[field_idx]):
                            per_wave[w_um] = float(rms_matrix[field_idx][w_idx])
                return {"value": poly_val, "per_wavelength": per_wave}
        """),
    },
    "geo_spot_um": {
        "formula": "GEO = max_i sqrt( (x_i - x_ref)² + (y_i - y_ref)² )，单波长读取 spot['geo'][field][wave]，复色读取 spot['poly_geo'][field]",
        "data_source": "LensBench `spot` -> `poly_geo[field_idx]` 及 `geo[field_idx][wave_idx]`",
        "wavelength_policy": "主值显示复色最大几何半径；多波长时同步输出各单波长 GEO(λ)。",
        "applicability": "适用于全部序列光路系统。",
        "python_code": textwrap.dedent("""\
            def calc_geo_spot_um(spot_data: dict, field_idx: int, waves_um: list[float]) -> dict:
                poly_val = float(spot_data["poly_geo"][field_idx])
                per_wave = {}
                geo_matrix = spot_data.get("geo") or []
                if field_idx < len(geo_matrix) and isinstance(geo_matrix[field_idx], list):
                    for w_idx, w_um in enumerate(waves_um):
                        if w_idx < len(geo_matrix[field_idx]):
                            per_wave[w_um] = float(geo_matrix[field_idx][w_idx])
                return {"value": poly_val, "per_wavelength": per_wave}
        """),
    },
    "strehl": {
        "formula": "Strehl(λ) = I_peak_actual(λ) / I_peak_diffraction_limited(λ)（FFT PSF 峰值比）",
        "data_source": "LensBench `psf(field=field_1, wave=w_idx+1, sampling=N)` -> `strehl` / `peak`",
        "wavelength_policy": "主值取主波长 Strehl 比；多波长系统按每个波长分别调用 PSF 输出 Strehl(λ)。",
        "applicability": "仅适用于常规圆瞳成像系统；轴锥面环形角谱系统自动门控屏蔽。",
        "python_code": textwrap.dedent("""\
            def calc_strehl(psf_by_wave: dict[float, dict], primary_wave_um: float) -> dict:
                per_wave = {}
                for w_um, d in psf_by_wave.items():
                    v = d.get("strehl") if d.get("strehl") is not None else d.get("peak")
                    per_wave[w_um] = float(v) if v is not None else None
                return {"value": per_wave.get(primary_wave_um), "per_wavelength": per_wave}
        """),
    },
    "wavefront_rms_waves": {
        "formula": "OPD_RMS(λ) = sqrt( mean( (OPD(x,y) - mean(OPD))² ) )，单位为对应波长 λ（去 Piston/Tilt）",
        "data_source": "LensBench `wavefront(field=field_1, wave=w_idx+1, detail='full')` -> `rms` 或有效光瞳 OPD 网格",
        "wavelength_policy": "按每个波长分别计算真实出瞳波前 OPD RMS(λ)，主值取主波长。",
        "applicability": "适用于全部序列光路系统（使用真实光瞳 OPD，不用 Zernike 截断近似）。",
        "python_code": textwrap.dedent("""\
            import numpy as np

            def calc_wavefront_rms_waves(wf_by_wave: dict[float, dict], primary_wave_um: float) -> dict:
                per_wave = {}
                for w_um, d in wf_by_wave.items():
                    if d.get("rms") is not None:
                        per_wave[w_um] = float(d["rms"])
                    elif isinstance(d.get("opd"), list):
                        pts = np.asarray([float(v) for row in d["opd"] for v in row if isinstance(v, (int, float))])
                        pts = pts - np.mean(pts)
                        per_wave[w_um] = float(np.sqrt(np.mean(pts * pts))) if len(pts) >= 9 else None
                return {"value": per_wave.get(primary_wave_um), "per_wavelength": per_wave}
        """),
    },
    "wavefront_pv_waves": {
        "formula": "OPD_PV(λ) = max(OPD) - min(OPD)，单位为对应波长 λ（去 Piston/Tilt）",
        "data_source": "LensBench `wavefront(field=field_1, wave=w_idx+1, detail='full')` -> `pv` 或有效光瞳 OPD 网格",
        "wavelength_policy": "按每个波长分别计算真实出瞳波前 OPD PV(λ)，主值取主波长。",
        "applicability": "适用于全部序列光路系统。",
        "python_code": textwrap.dedent("""\
            import numpy as np

            def calc_wavefront_pv_waves(wf_by_wave: dict[float, dict], primary_wave_um: float) -> dict:
                per_wave = {}
                for w_um, d in wf_by_wave.items():
                    if d.get("pv") is not None:
                        per_wave[w_um] = float(d["pv"])
                    elif isinstance(d.get("opd"), list):
                        pts = np.asarray([float(v) for row in d["opd"] for v in row if isinstance(v, (int, float))])
                        per_wave[w_um] = float(np.max(pts) - np.min(pts)) if len(pts) >= 9 else None
                return {"value": per_wave.get(primary_wave_um), "per_wavelength": per_wave}
        """),
    },
    "mtf_t": {
        "formula": "MTF_T(f, λ) = |OTF_tangential(f, λ)| / |OTF(0, λ)|，在指定空间频率 f (lp/mm) 处插值/取表",
        "data_source": "LensBench `mtf(freqs=[f], wave=w_idx+1)` -> `table[field]['tan']` 或 `np.interp(f, freq, fields[field]['tan'])`",
        "wavelength_policy": "主值取复色（或单波长）MTF_T；多波长系统按各单波长分别调用输出 MTF_T(λ)。",
        "applicability": "适用于全部序列光路系统。",
        "python_code": textwrap.dedent("""\
            import numpy as np

            def extract_mtf(mtf_data: dict, field_idx: int, freq_lpmm: float, direction: str = "tan") -> float | None:
                tbl = mtf_data.get("table")
                if isinstance(tbl, list) and field_idx < len(tbl):
                    v = tbl[field_idx].get(direction)
                    if isinstance(v, (int, float)):
                        return float(v)
                freqs = mtf_data.get("freq") or []
                fields = mtf_data.get("fields") or []
                if freqs and field_idx < len(fields):
                    vals = fields[field_idx].get(direction) or []
                    if len(vals) == len(freqs):
                        return float(np.interp(freq_lpmm, freqs, vals))
                return None
        """),
    },
    "mtf_s": {
        "formula": "MTF_S(f, λ) = |OTF_sagittal(f, λ)| / |OTF(0, λ)|，在指定空间频率 f (lp/mm) 处插值/取表",
        "data_source": "LensBench `mtf(freqs=[f], wave=w_idx+1)` -> `table[field]['sag']` 或 `np.interp(f, freq, fields[field]['sag'])`",
        "wavelength_policy": "主值取复色（或单波长）MTF_S；多波长系统按各单波长分别调用输出 MTF_S(λ)。",
        "applicability": "适用于全部序列光路系统。",
        "python_code": textwrap.dedent("""\
            # 复用 extract_mtf(..., direction="sag")，分别对复色与各单波长 wave=1..Nw 提取弧矢 MTF
            def calc_mtf_s(mtf_poly: dict, mtf_by_wave: dict[float, dict], field_idx: int, freq_lpmm: float) -> dict:
                return {
                    "value": extract_mtf(mtf_poly, field_idx, freq_lpmm, "sag"),
                    "per_wavelength": {w: extract_mtf(d, field_idx, freq_lpmm, "sag") for w, d in mtf_by_wave.items()},
                }
        """),
    },
    "field_curvature_t_mm": {
        "formula": "FC_T(λ) = field_curvature['tan'][wave_idx][-1]（最大边缘视场子午焦面轴向偏移，mm）",
        "data_source": "LensBench `field_curvature` -> `tan[wave_idx][-1]`",
        "wavelength_policy": "直接从 `tan` 矩阵按波长索引读取全部工作波长各自的子午场曲，主值取主波长。",
        "applicability": "适用于全部序列光路系统。",
        "python_code": textwrap.dedent("""\
            def calc_field_curvature_t(fc_data: dict, waves_um: list[float], primary_idx: int) -> dict:
                tan_m = fc_data.get("tan") or []
                per_wave = {w: float(tan_m[i][-1]) for i, w in enumerate(waves_um) if i < len(tan_m) and tan_m[i]}
                return {"value": per_wave.get(waves_um[primary_idx]), "per_wavelength": per_wave}
        """),
    },
    "field_curvature_s_mm": {
        "formula": "FC_S(λ) = field_curvature['sag'][wave_idx][-1]（最大边缘视场弧矢焦面轴向偏移，mm）",
        "data_source": "LensBench `field_curvature` -> `sag[wave_idx][-1]`",
        "wavelength_policy": "直接从 `sag` 矩阵按波长索引读取全部工作波长各自的弧矢场曲，主值取主波长。",
        "applicability": "适用于全部序列光路系统。",
        "python_code": textwrap.dedent("""\
            def calc_field_curvature_s(fc_data: dict, waves_um: list[float], primary_idx: int) -> dict:
                sag_m = fc_data.get("sag") or []
                per_wave = {w: float(sag_m[i][-1]) for i, w in enumerate(waves_um) if i < len(sag_m) and sag_m[i]}
                return {"value": per_wave.get(waves_um[primary_idx]), "per_wavelength": per_wave}
        """),
    },
    "astigmatism_mm": {
        "formula": "Astig(λ) = |FC_T(λ) - FC_S(λ)|（最大边缘视场子午与弧矢焦面差值，mm）",
        "data_source": "LensBench `field_curvature` -> `abs(tan[wave_idx][-1] - sag[wave_idx][-1])`",
        "wavelength_policy": "按每个波长分别计算 |T(λ) - S(λ)|，主值取主波长。",
        "applicability": "适用于全部序列光路系统。",
        "python_code": textwrap.dedent("""\
            def calc_astigmatism_mm(fc_data: dict, waves_um: list[float], primary_idx: int) -> dict:
                tan_m, sag_m = fc_data.get("tan") or [], fc_data.get("sag") or []
                per_wave = {}
                for i, w in enumerate(waves_um):
                    if i < len(tan_m) and i < len(sag_m) and tan_m[i] and sag_m[i]:
                        per_wave[w] = abs(float(tan_m[i][-1]) - float(sag_m[i][-1]))
                return {"value": per_wave.get(waves_um[primary_idx]), "per_wavelength": per_wave}
        """),
    },
    "distortion_pct": {
        "formula": "Dist(λ) = argmax_{|d|} distortion[wave_idx]（各视场最大相对畸变百分比，保留正负号）",
        "data_source": "LensBench `field_curvature` -> `distortion[wave_idx]`",
        "wavelength_policy": "按每个波长分别计算最大相对畸变(%)，主值取主波长。",
        "applicability": "适用于全部序列光路系统。",
        "python_code": textwrap.dedent("""\
            def calc_distortion_pct(fc_data: dict, waves_um: list[float], primary_idx: int) -> dict:
                dist = fc_data.get("distortion") or []
                per_wave = {}
                if dist and isinstance(dist[0], list):
                    for i, w in enumerate(waves_um):
                        if i < len(dist) and dist[i]:
                            per_wave[w] = max((float(x) for x in dist[i]), key=abs)
                elif dist:
                    v = max((float(x) for x in dist), key=abs)
                    per_wave[waves_um[primary_idx]] = v
                return {"value": per_wave.get(waves_um[primary_idx]), "per_wavelength": per_wave}
        """),
    },
    "focal_shift_um": {
        "formula": "Δz_chrom = max(shift_um(λ)) - min(shift_um(λ))（工作波段内近轴焦点最大轴向漂移峰谷值，µm）",
        "data_source": "LensBench `focal_shift` -> `shift_um`",
        "wavelength_policy": "跨全部工作波长的色差聚合指标。",
        "applicability": "仅适用于多波长（≥2 波长）、单焦点、非无焦、非轴锥面系统。",
        "python_code": textwrap.dedent("""\
            def calc_focal_shift_um(fs_data: dict) -> float | None:
                shifts = [float(x) for x in (fs_data.get("shift_um") or []) if isinstance(x, (int, float))]
                return (max(shifts) - min(shifts)) if shifts else None
        """),
    },
    "encircled_80_um": {
        "formula": "R_80(λ) = min { r : EE(r, λ) ≥ 0.80 }（衍射包围能量首次达到 80% 时的半径，µm）",
        "data_source": "LensBench `encircled_energy(wave=w_idx+1)` -> `radius_um` 与 `ee[field_idx]`",
        "wavelength_policy": "主值取复色（或主波长）R_80；多波长系统按各波长分别输出 R_80(λ)。",
        "applicability": "仅适用于非无焦有限像距成像系统。",
        "python_code": textwrap.dedent("""\
            def extract_ee80(ee_data: dict, field_idx: int) -> float | None:
                radii = ee_data.get("radius_um") or []
                curves = ee_data.get("ee") or ee_data.get("energy") or ee_data.get("curves") or []
                if not radii or field_idx >= len(curves):
                    return None
                for r_um, frac in zip(radii, curves[field_idx]):
                    if isinstance(frac, (int, float)) and frac >= 0.80:
                        return float(r_um)
                return None
        """),
    },
    "relative_illumination": {
        "formula": "RI_min(λ) = min_field RI(field, λ)（最暗边缘视场相对轴上照度比）",
        "data_source": "LensBench `relative_illumination(wave=w_idx+1)` -> `min(ri)`",
        "wavelength_policy": "按主波长与各单波长分别读取边缘相对照度。",
        "applicability": "仅适用于非无焦成像系统。",
        "python_code": textwrap.dedent("""\
            def extract_min_ri(ri_data: dict) -> float | None:
                vals = [float(x) for x in (ri_data.get("ri") or []) if isinstance(x, (int, float))]
                return min(vals) if vals else None
        """),
    },
    # ---------------- Bessel Beam Pack Metrics ----------------
    "bessel_geo_start_mm": {
        "formula": "d₀(λ) = z_cross(py=0.001, λ) - z_last_vertex，其中 z_cross = z_exit - y_exit * (N / M)（保留正负号，胶合锥镜可为负值）",
        "data_source": "LensBench `ray(hx=0, hy=0, px=0, py=0.0)` 锚定末面顶点 + 各波长 `ray(py=0.001, wave=λ)`",
        "wavelength_policy": "对全部工作波长分别追迹并输出 d₀(λ)，主值显示主波长。",
        "applicability": "仅适用于含轴锥面 (oddasph a1≠0) 且非无焦系统。",
        "python_code": textwrap.dedent("""\
            def calc_bessel_geo_start_mm(exit_row_py001: dict, z_last_vertex: float) -> float:
                # 近轴直测起始工作距（相对最后一个光学面顶点，保留正负号）
                y, z = float(exit_row_py001["y"]), float(exit_row_py001["z"])
                M, N = float(exit_row_py001["M"]), float(exit_row_py001["N"])
                z_axis_global = z - y * (N / M)
                return z_axis_global - z_last_vertex
        """),
    },
    "bessel_geo_end_mm": {
        "formula": "z_end(λ) = z_cross(py=1.0, λ) - z_last_vertex（边缘光线与光轴交点相对末面顶点距离，mm）",
        "data_source": "LensBench 各波长边缘光线 `ray(hx=0, hy=0, px=0, py=1.0, wave=λ)`",
        "wavelength_policy": "对全部工作波长分别追迹并输出 z_end(λ)，主值显示主波长。",
        "applicability": "仅适用于含轴锥面且非无焦系统。",
        "python_code": textwrap.dedent("""\
            def calc_bessel_geo_end_mm(exit_row_py100: dict, z_last_vertex: float) -> float:
                y, z = float(exit_row_py100["y"]), float(exit_row_py100["z"])
                M, N = float(exit_row_py100["M"]), float(exit_row_py100["N"])
                return (z - y * (N / M)) - z_last_vertex
        """),
    },
    "bessel_geo_span_mm": {
        "formula": "L(λ) = |z_cross(py=1.0, λ) - z_cross(py=0.001, λ)|（近轴直测全跨度，若 py=0.001 丢失则回退 2|z(1.0)-z(0.5)|）",
        "data_source": "LensBench 各波长 `ray(py=0.001, wave=λ)` 与 `ray(py=1.0, wave=λ)`",
        "wavelength_policy": "对全部工作波长分别计算 L(λ)，主值显示主波长。",
        "applicability": "仅适用于含轴锥面且非无焦系统。",
        "python_code": textwrap.dedent("""\
            def calc_bessel_geo_span_mm(z_001: float, z_100: float) -> float:
                # 完整光瞳 (py=0.001 -> 1.0) 几何轴向交汇区跨度
                return abs(z_100 - z_001)
        """),
    },
    "bessel_geo_overlap_span_mm": {
        "formula": "L_overlap = max(0, min_λ z_hi(λ) - max_λ z_lo(λ))，其中 [z_lo(λ), z_hi(λ)] = [min(d₀(λ), z_end(λ)), max(d₀(λ), z_end(λ))]",
        "data_source": "由各波长 `bessel_geo_start_mm(λ)` 与 `bessel_geo_end_mm(λ)` 区间求交集",
        "wavelength_policy": "跨全部工作波长的公共重叠无衍射区长度（附起止区间与重叠率 %）。",
        "applicability": "仅适用于多波长（≥2 波长）含轴锥面且非无焦系统。",
        "python_code": textwrap.dedent("""\
            def calc_bessel_overlap_span_mm(intervals: list[tuple[float, float]]) -> dict:
                ov_start = max(min(a, b) for a, b in intervals)
                ov_end = min(max(a, b) for a, b in intervals)
                return {
                    "overlap_span_mm": max(0.0, ov_end - ov_start),
                    "overlap_start_mm": ov_start,
                    "overlap_end_mm": ov_end,
                }
        """),
    },
    "bessel_cone_angle_deg": {
        "formula": "θ_B(λ) = mean_{py∈[0.1..1.0]} atan2(|M(py,λ)|, |N(py,λ)|) × (180 / π)",
        "data_source": "LensBench 各波长 10 环带出射方向余弦 `(M, N)`（py=0.1..1.0）",
        "wavelength_policy": "对全部工作波长分别计算平均像方半锥角 θ_B(λ)。",
        "applicability": "仅适用于含轴锥面且非无焦系统。",
        "python_code": textwrap.dedent("""\
            import math

            def calc_bessel_cone_angle_deg(ring_MN: list[tuple[float, float]]) -> float:
                angles = [math.degrees(math.atan2(abs(M), abs(N))) for M, N in ring_MN]
                return sum(angles) / len(angles)
        """),
    },
    "bessel_cone_uniformity_pct": {
        "formula": "Uniformity(λ) = (max θ - min θ) / mean(θ) × 100%（环带 py=0.1..1.0）",
        "data_source": "LensBench 各波长 10 环带出射半锥角分布",
        "wavelength_policy": "对全部工作波长分别计算锥角离散度(%)。",
        "applicability": "仅适用于含轴锥面且非无焦系统。",
        "python_code": textwrap.dedent("""\
            def calc_cone_uniformity_pct(angles_deg: list[float]) -> float:
                mean_th = sum(angles_deg) / len(angles_deg)
                return (max(angles_deg) - min(angles_deg)) / mean_th * 100.0
        """),
    },
    "bessel_geo_chromatic_shift_um": {
        "formula": "Δz_center = (max_λ z_cross(py=0.5, λ) - min_λ z_cross(py=0.5, λ)) × 1000 µm",
        "data_source": "LensBench 各波长中环光线 `ray(py=0.5, wave=λ)` 与光轴交点",
        "wavelength_policy": "跨全部工作波长的中心交点轴向漂移峰谷值（µm），明细列出各波长 z(0.5)。",
        "applicability": "仅适用于多波长（≥2 波长）含轴锥面且非无焦系统。",
        "python_code": textwrap.dedent("""\
            def calc_bessel_chromatic_shift_um(z_half_by_wave_mm: dict[float, float]) -> float:
                zs = list(z_half_by_wave_mm.values())
                return (max(zs) - min(zs)) * 1000.0
        """),
    },
    "bessel_legacy_sym_len_mm": {
        "formula": "L_sym(λ) = 2 × |z(py=1.0, λ) - z(py=0.5, λ)|；对应对称起始距 d0_sym = z(1.0) - 2[z(1.0) - z(0.5)]",
        "data_source": "LensBench 各波长 `ray(py=0.5, wave=λ)` 与 `ray(py=1.0, wave=λ)`",
        "wavelength_policy": "按全部工作波长分别计算对称估算跨度，便于与近轴直测 z(0.001) 对比球差影响。",
        "applicability": "仅适用于含轴锥面且非无焦系统。",
        "python_code": textwrap.dedent("""\
            def calc_bessel_sym_len_mm(z_050: float, z_100: float) -> dict:
                span = 2.0 * abs(z_100 - z_050)
                start = z_100 - 2.0 * (z_100 - z_050)
                return {"span_mm": span, "start_mm": start}
        """),
    },
    "bessel_wave_fwhm_um": {
        "formula": "FWHM(λ) = 2 × r_half，其中 I(r_half) = 0.5 × I(0)（固定正像素步长 delta 的惠更斯 PSF 剖面线性亚像素插值）",
        "data_source": "LensBench `huygens_psf(wave=w_idx+1, delta=delta_um, pixels=64)` 跨面通量归一剖面",
        "wavelength_policy": "主波长在多 z 扫面峰值面读取，其他波长在各自实像空间中心面分别计算 FWHM(λ)。",
        "applicability": "仅适用于含轴锥面且非无焦系统（需点击计算波动层）。",
        "python_code": textwrap.dedent("""\
            import numpy as np

            def calc_psf_fwhm_um(r_axis_um: np.ndarray, profile: np.ndarray) -> float | None:
                pk = float(profile[0])
                hits = np.where(profile <= 0.5 * pk)[0]
                if len(hits) == 0 or hits[0] == 0:
                    return None
                k = int(hits[0])
                y0, y1 = float(profile[k - 1]), float(profile[k])
                frac = (0.5 * pk - y0) / (y1 - y0) if abs(y1 - y0) > 1e-18 else 0.0
                return 2.0 * float(r_axis_um[k - 1] + frac * (r_axis_um[k] - r_axis_um[k - 1]))
        """),
    },
    "bessel_wave_sidelobe_ratio": {
        "formula": "SidelobeRatio(λ) = max_{r > r_first_min} I(r) / I(0)（理想零阶贝塞尔 J₀² 约 0.162）",
        "data_source": "LensBench `huygens_psf` 径向剖面首个极小值之后的最高旁瓣峰值比",
        "wavelength_policy": "对全部工作波长分别计算第一旁瓣峰比。",
        "applicability": "仅适用于含轴锥面且非无焦系统（需点击计算波动层）。",
        "python_code": textwrap.dedent("""\
            import numpy as np

            def calc_sidelobe_ratio(profile: np.ndarray) -> float | None:
                pk = float(profile[0])
                for k in range(1, len(profile) - 1):
                    if profile[k] <= profile[k - 1] and profile[k] <= profile[k + 1]:
                        return float(np.max(profile[k:])) / pk
                return None
        """),
    },
    "bessel_wave_core_energy_frac": {
        "formula": "η_core(λ) = (∬_{r ≤ r_win} I(x,y) dx dy) / (∬_window I(x,y) dx dy)，r_win = max(1.25·r₀, 2·delta)",
        "data_source": "LensBench `huygens_psf` 2D 网格面积积分（通量归一化）",
        "wavelength_policy": "对全部工作波长分别计算固定窗口主瓣能量占比。",
        "applicability": "仅适用于含轴锥面且非无焦系统（需点击计算波动层）。",
        "python_code": textwrap.dedent("""\
            import numpy as np

            def calc_core_energy_frac(x_um: np.ndarray, y_um: np.ndarray, psf_2d: np.ndarray, core_r_um: float) -> float:
                dx, dy = abs(float(x_um[1] - x_um[0])), abs(float(y_um[1] - y_um[0]))
                total = float(np.sum(psf_2d) * dx * dy)
                XX, YY = np.meshgrid(x_um, y_um)
                core = float(np.sum(psf_2d[np.hypot(XX, YY) <= core_r_um]) * dx * dy)
                return min(max(core / total, 0.0), 1.0)
        """),
    },
    "bessel_wave_eff_len_mm": {
        "formula": "L_eff = max_contiguous_span { z : I_axis(z) ≥ 0.5·I_axis,max 且 FWHM(z) ≤ 1.25·FWHM_min }",
        "data_source": "主波长多 z 平面 `huygens_psf` 跨面通量归一轴向强度与 FWHM 序列",
        "wavelength_policy": "主波长多 z 平面连续有效无衍射区长度（起始面自动限幅于 z > 0.05 mm 实像空间）。",
        "applicability": "仅适用于含轴锥面且非无焦系统（需点击计算波动层）。",
        "python_code": textwrap.dedent("""\
            def calc_wave_eff_len_mm(planes: list[dict]) -> float | None:
                max_i = max(p["axis_irrad"] for p in planes)
                min_w = min(p["fwhm_um"] for p in planes if p["fwhm_um"] is not None)
                cur, best = [], []
                for p in planes:
                    if p["axis_irrad"] >= 0.5 * max_i and p["fwhm_um"] is not None and p["fwhm_um"] <= 1.25 * min_w:
                        cur.append(p["z_mm"])
                        if len(cur) > len(best):
                            best = list(cur)
                    else:
                        cur = []
                return (best[-1] - best[0]) if len(best) >= 2 else (0.0 if len(best) == 1 else None)
        """),
    },
    "bessel_legacy_r1pct_um": {
        "formula": "R_1%(λ) = min { r > 0 : I(r) < 0.01 × I(0) }（1% 峰值截断主瓣半径，µm）",
        "data_source": "LensBench `huygens_psf` 中心主瓣右侧强度首次跌破 1% 峰值处半径",
        "wavelength_policy": "对全部工作波长分别计算 1% 峰值截断半径，仅作对照参考。",
        "applicability": "仅适用于含轴锥面且非无焦系统（需点击计算波动层）。",
        "python_code": textwrap.dedent("""\
            import numpy as np

            def calc_r1pct_um(r_axis_um: np.ndarray, profile: np.ndarray) -> float | None:
                hits = np.where(profile < 0.01 * float(profile[0]))[0]
                return float(r_axis_um[int(hits[0])]) if len(hits) > 0 else None
        """),
    },
}


def _build_custom_rule(spec: MetricSpec, pack_obj: Any) -> dict[str, Any]:
    recipe = None
    if hasattr(pack_obj, "recipes"):
        for r in getattr(pack_obj, "recipes", []):
            if getattr(r, "id", None) == spec.id:
                recipe = r
                break
    if recipe is not None:
        if recipe.source_kind == "formula":
            py_code = textwrap.dedent(f"""\
                def calc_{spec.id}(metrics: dict[str, float]) -> float:
                    # 沙箱安全公式（基于已有指标值求值）
                    # 原始表达式: {recipe.expression}
                    return eval({recipe.expression!r}, {{"__builtins__": {{}}}}, metrics)
            """)
            formula = f"自定义公式: {recipe.expression}"
            data_source = "依赖已注册观测指标（安全数学公式求值）"
        else:
            py_code = textwrap.dedent(f"""\
                def calc_{spec.id}(worker) -> float:
                    # LensBench 白名单光学操作数表达式
                    # 表达式: {recipe.expression}
                    res = worker.call_tool_raw("calc", {{"expr": {recipe.expression!r}}})
                    return float(res["value"])
            """)
            formula = f"光学操作数表达式: {recipe.expression}"
            data_source = f"LensBench `calc` ({recipe.expression})"
    else:
        py_code = f"# 外部插件指标 `{spec.id}`（由插件包 `{spec.pack}` 动态计算）\n"
        formula = spec.description or f"插件包 {spec.pack} 自定义指标"
        data_source = f"插件包 `{spec.pack}`"

    return {
        "metric_id": spec.id,
        "name": spec.name,
        "pack": spec.pack,
        "pack_name": getattr(pack_obj, "pack_name", spec.pack),
        "unit": spec.unit,
        "layer": spec.layer,
        "description": spec.description,
        "formula": formula,
        "data_source": data_source,
        "wavelength_policy": "按自定义配方依赖指标或所调工具的波长口径计算。",
        "applicability": spec.caveat or "遵循所在专项包的适用性条件。",
        "python_code": py_code,
    }


def get_metric_rule(registry: MetricRegistry, metric_id: str) -> dict[str, Any] | None:
    for pack in registry.all_plugins():
        for spec in pack.specs():
            if spec.id == metric_id:
                builtin = BUILTIN_METRIC_RULES.get(metric_id)
                if builtin:
                    return {
                        "metric_id": spec.id,
                        "name": spec.name,
                        "pack": spec.pack,
                        "pack_name": pack.pack_name,
                        "unit": spec.unit,
                        "layer": spec.layer,
                        "description": spec.description,
                        **builtin,
                    }
                return _build_custom_rule(spec, pack)
    return None


def list_metric_rules(
    registry: MetricRegistry,
    *,
    pack_id: str | None = None,
    metric_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    wanted_set = set(metric_ids) if metric_ids else None
    out: list[dict[str, Any]] = []
    for pack in registry.all_plugins():
        if pack_id and pack.pack_id != pack_id:
            continue
        for spec in pack.specs():
            if wanted_set is not None and spec.id not in wanted_set:
                continue
            rule = get_metric_rule(registry, spec.id)
            if rule:
                out.append(rule)
    return out


def export_metric_rules_python(
    registry: MetricRegistry,
    *,
    pack_id: str | None = None,
    metric_ids: list[str] | None = None,
) -> str:
    rules = list_metric_rules(registry, pack_id=pack_id, metric_ids=metric_ids)
    lines: list[str] = [
        '"""OpticBench 观测指标计算与底层读取规则（自动导出）.',
        "",
        "可用于人工复核、课题组算法对齐或交由 LLM 判别各指标计算口径是否准确。",
        '"""',
        "",
        "from __future__ import annotations",
        "import math",
        "import numpy as np",
        "",
    ]
    for r in rules:
        lines.append("# " + "=" * 76)
        lines.append(f"# [{r['pack']}] {r['name']} ({r['metric_id']})  单位: {r['unit'] or '无量纲'}")
        lines.append(f"# 数学口径: {r['formula']}")
        lines.append(f"# 数据来源: {r['data_source']}")
        lines.append(f"# 波长区分: {r['wavelength_policy']}")
        lines.append(f"# 适用边界: {r['applicability']}")
        lines.append("# " + "=" * 76)
        lines.append(r["python_code"].rstrip())
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
