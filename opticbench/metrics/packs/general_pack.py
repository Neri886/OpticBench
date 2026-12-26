"""Audited General Imaging Metrics Pack (with strict applicability gates, real pupil OPD & per-wavelength breakdown)."""

from __future__ import annotations

import math
from typing import Any

import numpy as np

from ..base import MetricContext, MetricPlugin, MetricResult, MetricSpec, has_axicon_surface
from ..extraction import _extract_ee_radius_um, _first, _shift_range, _valid_num
from ...models import BenchSpec


def _first_num(obj: Any, keys: list[str]) -> float | None:
    if isinstance(obj, dict):
        for k in keys:
            if k in obj and _valid_num(obj[k]):
                return float(obj[k])
    return None


def _extract_last_opt_surface(ctx: MetricContext) -> int:
    if ctx.compiled.chamber_surfaces:
        return ctx.compiled.chamber_surfaces[-1]
    all_s = [s for snums in ctx.compiled.element_surface_map.values() for s in snums]
    return max(all_s) if all_s else max(1, ctx.compiled.image_surface - 1)


def _format_per_wave(
    waves_um: list[float],
    primary_idx: int,
    vals_by_w: dict[float, float | None],
    digits: int = 4,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for idx, w in enumerate(waves_um):
        v = vals_by_w.get(w)
        out.append(
            {
                "wave_nm": round(w * 1000.0, 1),
                "wave_um": w,
                "value": round(float(v), digits) if (v is not None and math.isfinite(v)) else None,
                "is_primary": idx == primary_idx,
            }
        )
    return out


def _extract_mtf_val(d: dict[str, Any], field_idx: int, freq_lpmm: float, is_t: bool) -> float | None:
    val = None
    tbl = d.get("table")
    if isinstance(tbl, list) and tbl:
        row = tbl[min(field_idx, len(tbl) - 1)]
        if isinstance(row, dict):
            val = _first_num(row, ["tan", "T", "t"] if is_t else ["sag", "S", "s"])
    if val is None:
        freqs = d.get("freq") or []
        fields = d.get("fields") or []
        if isinstance(freqs, list) and isinstance(fields, list) and fields:
            fobj = fields[min(field_idx, len(fields) - 1)]
            vals = fobj.get("tan" if is_t else "sag") if isinstance(fobj, dict) else None
            if isinstance(vals, list) and len(vals) == len(freqs) and freqs:
                val = float(np.interp(freq_lpmm, np.asarray(freqs, float), np.asarray(vals, float)))
    return val


def _wavefront_scalar(d: dict[str, Any], is_rms: bool) -> float | None:
    return _first_num(d, ["rms", "rms_waves"] if is_rms else ["pv", "pv_waves"])


def _extract_wf_val(d: dict[str, Any], is_rms: bool) -> float | None:
    val = _wavefront_scalar(d, is_rms)
    if val is None and isinstance(d.get("opd"), list):
        flat = [float(v) for row in d["opd"] if isinstance(row, list) for v in row if _valid_num(v)]
        if len(flat) >= 9:
            arr = np.asarray(flat, dtype=np.float64)
            arr = arr - np.mean(arr)
            val = float(np.sqrt(np.mean(arr * arr))) if is_rms else float(np.max(arr) - np.min(arr))
    return val


class GeneralImagingPack(MetricPlugin):
    pack_id = "general"
    pack_name = "通用成像体检指标"
    pack_version = "1.2.0"
    pack_author = "OpticBench"
    pack_description = "经光学口径体检的通用几何/衍射/波前指标（支持多波长分项对比与轴锥/无焦门控）"
    pack_kind = "builtin"

    def specs(self) -> list[MetricSpec]:
        return [
            MetricSpec(id="effl_mm", pack=self.pack_id, name="有效焦距 EFFL", unit="mm", description="各波长近轴有效焦距（主值显示主波长，多波长附分项对比）", default_on=False, required_tools=["paraxial"]),
            MetricSpec(id="bfl_mm", pack=self.pack_id, name="后截距 BFL", unit="mm", description="末面顶点到各波长近轴焦点距离（多波长附分项对比）", default_on=True, required_tools=["paraxial"]),
            MetricSpec(id="totr_mm", pack=self.pack_id, name="系统总长 TOTR", unit="mm", description="第 1 面顶点到像面的几何轴向总长（与波长无关）", default_on=False, required_tools=["paraxial"]),
            MetricSpec(id="rms_spot_um", pack=self.pack_id, name="RMS 弥散斑", unit="µm", description="指定视场复色与各单波长几何点列图 RMS 半径", default_on=True, required_tools=["spot"]),
            MetricSpec(id="geo_spot_um", pack=self.pack_id, name="GEO 几何斑", unit="µm", description="指定视场复色与各单波长最大几何半径", default_on=False, required_tools=["spot"]),
            MetricSpec(id="strehl", pack=self.pack_id, name="Strehl 比 (FFT PSF)", unit="", description="相对理想衍射极限峰值的 Strehl 比（按各波长分别计算）", default_on=True, required_tools=["psf"]),
            MetricSpec(id="wavefront_rms_waves", pack=self.pack_id, name="波前 OPD RMS", unit="λ", description="有效光瞳真 OPD 的 RMS 波像差（网格回退仅去均值，分波长计算）", default_on=False, required_tools=["wavefront"]),
            MetricSpec(id="wavefront_pv_waves", pack=self.pack_id, name="波前 OPD PV", unit="λ", description="有效光瞳真 OPD 的峰谷值（网格回退仅去均值，分波长计算）", default_on=False, required_tools=["wavefront"]),
            MetricSpec(id="mtf_t", pack=self.pack_id, name="子午 MTF (T)", unit="", description="指定空间频率与视场的复色及各单波长子午 FFT MTF", default_on=False, required_tools=["mtf"]),
            MetricSpec(id="mtf_s", pack=self.pack_id, name="弧矢 MTF (S)", unit="", description="指定空间频率与视场的复色及各单波长弧矢 FFT MTF", default_on=False, required_tools=["mtf"]),
            MetricSpec(id="field_curvature_t_mm", pack=self.pack_id, name="子午场曲 T", unit="mm", description="各波长边缘视场子午焦面偏移", default_on=False, required_tools=["field_curvature"]),
            MetricSpec(id="field_curvature_s_mm", pack=self.pack_id, name="弧矢场曲 S", unit="mm", description="各波长边缘视场弧矢焦面偏移", default_on=False, required_tools=["field_curvature"]),
            MetricSpec(id="astigmatism_mm", pack=self.pack_id, name="像散 |T-S|", unit="mm", description="各波长边缘视场子午与弧矢焦面差值", default_on=False, required_tools=["field_curvature"]),
            MetricSpec(id="distortion_pct", pack=self.pack_id, name="最大畸变", unit="%", description="各波长视场最大相对畸变", default_on=False, required_tools=["field_curvature"]),
            MetricSpec(id="focal_shift_um", pack=self.pack_id, name="色焦移范围", unit="µm", description="多波长近轴焦点轴向漂移峰谷值（仅单焦点多波长系统）", default_on=False, required_tools=["focal_shift"]),
            MetricSpec(id="encircled_80_um", pack=self.pack_id, name="80% 包围能量半径", unit="µm", description="复色与各单波长衍射包围能量达 80% 的半径", default_on=False, required_tools=["encircled_energy"]),
            MetricSpec(id="encircled_99_um", pack=self.pack_id, name="99% 包围能量半径", unit="µm", description="复色与各单波长衍射包围能量达 99% 的半径", default_on=False, required_tools=["encircled_energy"]),
            MetricSpec(id="relative_illumination", pack=self.pack_id, name="边缘相对照度", unit="", description="各波长边缘视场相对轴上的照度比", default_on=False, required_tools=["relative_illumination"]),
        ]

    def applicable(self, spec: BenchSpec, metric_id: str) -> tuple[bool, str]:
        is_ax = has_axicon_surface(spec)
        is_afocal = spec.source.afocal_image

        if metric_id in ("effl_mm", "bfl_mm", "focal_shift_um"):
            if is_ax:
                return False, "含轴锥面系统无单一近轴焦点，单值焦距/焦移不适用（请使用贝塞尔光束专项包）"
            if is_afocal:
                return False, "无焦像方系统无有限像方焦距"
        if metric_id == "focal_shift_um" and len(spec.source.wavelengths_um) < 2:
            return False, "单波长系统无色焦移"
        if metric_id in ("encircled_80_um", "encircled_99_um", "relative_illumination") and is_afocal:
            return False, "无焦像方模式不支持按长度定义的包围能量/相对照度"
        if metric_id == "strehl" and is_ax:
            return False, "轴锥光束为环形角谱非圆瞳艾里成像，单面圆瞳 Strehl 易误导（请用贝塞尔波动层指标）"
        return True, ""

    @staticmethod
    def _compute_paraxial_per_wave(
        ctx: MetricContext,
        waves: list[float],
        primary_idx: int,
        par_effl: float | None,
        par_bfl: float | None,
    ) -> tuple[dict[float, float | None], dict[float, float | None]]:
        """Compute per-wavelength near-axis EFFL(λ) and BFL(λ) in one fast batched ray call."""
        effl_by_w: dict[float, float | None] = {w: None for w in waves}
        bfl_by_w: dict[float, float | None] = {w: None for w in waves}
        p_wave = waves[primary_idx]
        effl_by_w[p_wave] = par_effl
        bfl_by_w[p_wave] = par_bfl
        if len(waves) < 2:
            return effl_by_w, bfl_by_w

        last_surf = _extract_last_opt_surface(ctx)
        calls: list[tuple[str, dict[str, Any]]] = [
            ("ray", {"hx": 0.0, "hy": 0.0, "px": 0.0, "py": 0.0, "wave": p_wave, "detail": "full"})
        ]
        for w in waves:
            calls.append(("ray", {"hx": 0.0, "hy": 0.0, "px": 0.0, "py": 0.001, "wave": w, "detail": "full"}))
        try:
            raw_list = ctx.worker.run_session_batch(ctx.compiled.lens_text, ctx.job_dir / "gen_par_waves", calls)
        except Exception:
            return effl_by_w, bfl_by_w

        z_last_vertex: float | None = None
        if raw_list:
            for row in (raw_list[0].get("data") or {}).get("rows") or []:
                if str(row.get("surface")) == str(last_surf) and isinstance(row.get("z"), (int, float)):
                    z_last_vertex = float(row["z"])
                    break

        is_inf_obj = ctx.spec.source.object_distance_mm == "inf"
        for w, r in zip(waves, raw_list[1:]):
            if abs(w - p_wave) < 1e-6:
                continue
            d = r.get("data") or {}
            if d.get("lost_at") is not None:
                continue
            rows = d.get("rows") or []
            exit_row = None
            first_opt_row = None
            for row in rows:
                s_str = str(row.get("surface"))
                if first_opt_row is None and s_str not in ("0", "OBJ", "obj"):
                    first_opt_row = row
                if s_str == str(last_surf):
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
            if z_last_vertex is None:
                z_last_vertex = z
            if abs(M) < 1e-11:
                continue
            bfl_by_w[w] = (z - y * (N / M)) - z_last_vertex
            if is_inf_obj and first_opt_row is not None:
                y_in = float(first_opt_row.get("y", 0.0))
                if abs(y_in) > 1e-12:
                    effl_by_w[w] = -y_in * (N / M)
        return effl_by_w, bfl_by_w

    def compute(self, ctx: MetricContext, metric_ids: list[str] | None = None) -> list[MetricResult]:
        spec_map = {s.id: s for s in self.specs()}
        wanted = [m for m in (metric_ids or list(spec_map.keys())) if m in spec_map]
        results: list[MetricResult] = []
        waves = list(ctx.spec.source.wavelengths_um)
        p_idx = min(max(0, int(ctx.spec.source.primary_index)), len(waves) - 1)
        primary_wave = waves[p_idx]
        multi_wave = len(waves) >= 2
        field_1 = ctx.field_index + 1
        img_medium = "AIR" if ctx.spec.image_plane.chamber.mode == "air" else ctx.spec.image_plane.chamber.medium

        # Lazy shared per-wave paraxial cache so effl_mm & bfl_mm only trace once
        par_wave_cache: tuple[dict[float, float | None], dict[float, float | None]] | None = None

        for mid in wanted:
            mspec = spec_map[mid]
            ok, reason = self.applicable(ctx.spec, mid)
            if not ok:
                results.append(
                    MetricResult(
                        metric_id=mid, version=mspec.version, pack=self.pack_id, name=mspec.name,
                        value=None, unit=mspec.unit, status="not_applicable", reason=reason,
                    )
                )
                continue

            val: float | None = None
            ev_ids: list[str] = []
            qual: dict[str, Any] = {
                "image_medium": img_medium,
                "primary_wave_nm": round(primary_wave * 1000.0, 1),
            }
            err_reason = ""

            try:
                if mid in ("effl_mm", "bfl_mm", "totr_mm"):
                    r = ctx.get_tool("paraxial")
                    if r.get("evidence"):
                        ev_ids.append(str(r["evidence"]))
                    d = r.get("data") or {}
                    key_map = {"effl_mm": ["EFFL"], "bfl_mm": ["BFL"], "totr_mm": ["TOTR"]}
                    val = _first_num(d, key_map[mid])
                    qual.update({"wave_um": primary_wave, "ref": "paraxial_last_surface"})
                    if multi_wave and mid in ("effl_mm", "bfl_mm"):
                        if par_wave_cache is None:
                            par_wave_cache = self._compute_paraxial_per_wave(
                                ctx,
                                waves,
                                p_idx,
                                _first_num(d, ["EFFL"]),
                                _first_num(d, ["BFL"]),
                            )
                        wmap = par_wave_cache[0] if mid == "effl_mm" else par_wave_cache[1]
                        if any(v is not None for k, v in wmap.items() if abs(k - primary_wave) > 1e-6):
                            qual["per_wavelength"] = _format_per_wave(waves, p_idx, wmap, digits=4)

                elif mid in ("rms_spot_um", "geo_spot_um"):
                    r = ctx.get_tool("spot")
                    if r.get("evidence"):
                        ev_ids.append(str(r["evidence"]))
                    d = r.get("data") or {}
                    arr = d.get("poly_rms" if mid == "rms_spot_um" else "poly_geo")
                    if isinstance(arr, list) and arr:
                        idx = min(ctx.field_index, len(arr) - 1)
                        if isinstance(arr[idx], (int, float)):
                            val = float(arr[idx])
                    # Extract per-wavelength spot matrix directly (zero extra engine calls!)
                    mat = d.get("rms" if mid == "rms_spot_um" else "geo")
                    if multi_wave and isinstance(mat, list) and mat:
                        f_row = mat[min(ctx.field_index, len(mat) - 1)]
                        if isinstance(f_row, list) and len(f_row) >= len(waves):
                            wmap = {
                                w: (float(f_row[wi]) if isinstance(f_row[wi], (int, float)) else None)
                                for wi, w in enumerate(waves)
                            }
                            qual["per_wavelength"] = _format_per_wave(waves, p_idx, wmap, digits=3)
                            qual["value_mode"] = "polychromatic"
                    qual.update({"field_idx": ctx.field_index, "waves_um": waves, "ref": d.get("reference", "chief")})

                elif mid == "strehl":
                    wmap: dict[float, float | None] = {}
                    for wi, w in enumerate(waves):
                        rw = ctx.get_tool("psf", {"field": field_1, "wave": wi + 1, "sampling": ctx.psf_sampling})
                        if rw.get("evidence"):
                            ev_ids.append(str(rw["evidence"]))
                        wmap[w] = _first_num(rw.get("data") or {}, ["strehl"])
                    val = wmap.get(primary_wave)
                    if val is None:
                        r = ctx.get_tool("psf", {"field": field_1, "sampling": ctx.psf_sampling})
                        if r.get("evidence"):
                            ev_ids.append(str(r["evidence"]))
                        val = _first_num(r.get("data") or {}, ["strehl"])
                        wmap[primary_wave] = val
                    if multi_wave and any(v is not None for v in wmap.values()):
                        qual["per_wavelength"] = _format_per_wave(waves, p_idx, wmap, digits=4)
                    qual.update({"field": field_1, "sampling": ctx.psf_sampling})

                elif mid in ("wavefront_rms_waves", "wavefront_pv_waves"):
                    is_rms = mid == "wavefront_rms_waves"
                    wmap = {}
                    last_d: dict[str, Any] = {}
                    for wi, w in enumerate(waves):
                        rw = ctx.get_tool("wavefront", {"field": field_1, "wave": wi + 1, "detail": "full"})
                        if rw.get("evidence"):
                            ev_ids.append(str(rw["evidence"]))
                        dw = rw.get("data") or {}
                        if wi == p_idx:
                            last_d = dw
                        wmap[w] = _extract_wf_val(dw, is_rms)
                    val = wmap.get(primary_wave)
                    if multi_wave and any(v is not None for v in wmap.values()):
                        qual["per_wavelength"] = _format_per_wave(waves, p_idx, wmap, digits=4)
                    qual.update({
                        "field": field_1,
                        "wave_um": primary_wave,
                        "remove": (last_d.get("remove", "piston")
                                   if _wavefront_scalar(last_d, is_rms) is not None else "piston"),
                        "reference": last_d.get("reference", "chief"),
                    })

                elif mid in ("mtf_t", "mtf_s"):
                    is_t = mid == "mtf_t"
                    r = ctx.get_tool("mtf", {"freqs": [ctx.mtf_freq_lpmm]})
                    if r.get("evidence"):
                        ev_ids.append(str(r["evidence"]))
                    val = _extract_mtf_val(r.get("data") or {}, ctx.field_index, ctx.mtf_freq_lpmm, is_t)
                    if multi_wave:
                        wmap = {}
                        for wi, w in enumerate(waves):
                            rw = ctx.get_tool("mtf", {"freqs": [ctx.mtf_freq_lpmm], "wave": wi + 1})
                            if rw.get("evidence"):
                                ev_ids.append(str(rw["evidence"]))
                            wmap[w] = _extract_mtf_val(rw.get("data") or {}, ctx.field_index, ctx.mtf_freq_lpmm, is_t)
                        if any(v is not None for v in wmap.values()):
                            qual["per_wavelength"] = _format_per_wave(waves, p_idx, wmap, digits=4)
                            qual["value_mode"] = "polychromatic"
                    qual.update({"field_idx": ctx.field_index, "freq_lpmm": ctx.mtf_freq_lpmm, "direction": "T" if is_t else "S"})

                elif mid in ("field_curvature_t_mm", "field_curvature_s_mm", "astigmatism_mm", "distortion_pct"):
                    r = ctx.get_tool("field_curvature")
                    if r.get("evidence"):
                        ev_ids.append(str(r["evidence"]))
                    d = r.get("data") or {}
                    wmap = {}
                    if mid == "distortion_pct":
                        dist = d.get("distortion")
                        if isinstance(dist, list) and dist:
                            if isinstance(dist[0], list):
                                for wi, w in enumerate(waves):
                                    if wi < len(dist) and isinstance(dist[wi], list):
                                        nums = [float(x) for x in dist[wi] if isinstance(x, (int, float))]
                                        wmap[w] = max(nums, key=abs) if nums else None
                                val = wmap.get(primary_wave)
                            else:
                                nums = [float(x) for x in dist if isinstance(x, (int, float))]
                                val = max(nums, key=abs) if nums else None
                    else:
                        tan_m, sag_m = d.get("tan"), d.get("sag")
                        for wi, w in enumerate(waves):
                            tv = float(tan_m[wi][-1]) if (isinstance(tan_m, list) and wi < len(tan_m) and tan_m[wi]) else None
                            sv = float(sag_m[wi][-1]) if (isinstance(sag_m, list) and wi < len(sag_m) and sag_m[wi]) else None
                            if mid == "field_curvature_t_mm":
                                wmap[w] = tv
                            elif mid == "field_curvature_s_mm":
                                wmap[w] = sv
                            elif tv is not None and sv is not None:
                                wmap[w] = abs(tv - sv)
                            else:
                                wmap[w] = None
                        val = wmap.get(primary_wave)
                    if multi_wave and any(v is not None for v in wmap.values()):
                        qual["per_wavelength"] = _format_per_wave(waves, p_idx, wmap, digits=4)
                    qual.update({"wave_um": primary_wave, "field": "max_edge"})

                elif mid == "focal_shift_um":
                    r = ctx.get_tool("focal_shift")
                    if r.get("evidence"):
                        ev_ids.append(str(r["evidence"]))
                    d = r.get("data") or {}
                    shifts = d.get("shift_um")
                    system = d.get("system_shift_um")
                    val = _first(_shift_range(shifts), d.get("max_range_um"), _shift_range(system))
                    labels = d.get("system_waves_um") or waves
                    if not isinstance(system, list) or not system or len(system) != len(labels):
                        system, labels = shifts, waves
                    if isinstance(system, list) and len(system) == len(labels):
                        wmap = {w: _first(v) for w, v in zip(labels, system)}
                        qual["per_wavelength"] = _format_per_wave(waves, p_idx, wmap, digits=2)
                        qual["per_wavelength_unit"] = "µm (相对主波长焦移)"
                    qual.update({"waves_um": waves})

                elif mid in ("encircled_80_um", "encircled_99_um"):
                    fraction = 0.80 if mid == "encircled_80_um" else 0.99
                    r = ctx.get_tool("encircled_energy")
                    if r.get("evidence"):
                        ev_ids.append(str(r["evidence"]))
                    d = r.get("data") or {}
                    val = _extract_ee_radius_um(d, ctx.field_index, fraction)
                    if multi_wave:
                        wmap = {}
                        for wi, w in enumerate(waves):
                            rw = ctx.get_tool("encircled_energy", {"wave": wi + 1})
                            wmap[w] = _extract_ee_radius_um(rw.get("data") or {}, ctx.field_index, fraction)
                        if any(v is not None for v in wmap.values()):
                            qual["per_wavelength"] = _format_per_wave(waves, p_idx, wmap, digits=3)
                            qual["value_mode"] = "polychromatic"
                    qual.update({"field_idx": ctx.field_index, "fraction": fraction, "method": d.get("method", "diffraction")})

                elif mid == "relative_illumination":
                    r = ctx.get_tool("relative_illumination")
                    if r.get("evidence"):
                        ev_ids.append(str(r["evidence"]))
                    d = r.get("data") or {}
                    ri = d.get("ri")
                    if isinstance(ri, list) and ri:
                        nums = [float(x) for x in ri if isinstance(x, (int, float))]
                        if nums:
                            val = float(min(nums))
                    if multi_wave:
                        wmap = {}
                        for wi, w in enumerate(waves):
                            rw = ctx.get_tool("relative_illumination", {"wave": wi + 1})
                            ri_w = (rw.get("data") or {}).get("ri")
                            if isinstance(ri_w, list) and ri_w:
                                nums_w = [float(x) for x in ri_w if isinstance(x, (int, float))]
                                wmap[w] = float(min(nums_w)) if nums_w else None
                        if any(v is not None for v in wmap.values()):
                            qual["per_wavelength"] = _format_per_wave(waves, p_idx, wmap, digits=4)
                    qual.update({"wave_um": primary_wave})
            except Exception as exc:
                err_reason = str(exc)

            results.append(
                MetricResult(
                    metric_id=mid,
                    version=mspec.version,
                    pack=self.pack_id,
                    name=mspec.name,
                    value=round(val, 6) if val is not None else None,
                    unit=mspec.unit,
                    status="ok" if val is not None else "failed",
                    reason="" if val is not None else (err_reason or "引擎未返回有效数值（缺测不填零）"),
                    qualifiers=qual,
                    evidence_ids=ev_ids,
                )
            )
        return results
