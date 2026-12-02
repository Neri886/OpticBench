"""Audited General Imaging Metrics Pack (with strict applicability gates & real pupil OPD)."""

from __future__ import annotations

from typing import Any

import numpy as np

from ..base import MetricContext, MetricPlugin, MetricResult, MetricSpec, has_axicon_surface
from ...models import BenchSpec


def _first_num(obj: Any, keys: list[str]) -> float | None:
    if isinstance(obj, dict):
        for k in keys:
            if k in obj and isinstance(obj[k], (int, float)) and np.isfinite(obj[k]):
                return float(obj[k])
    return None


class GeneralImagingPack(MetricPlugin):
    pack_id = "general"
    pack_name = "通用成像体检指标"
    pack_version = "1.1.0"
    pack_author = "OpticBench"
    pack_description = "经光学口径体检的通用几何/衍射/波前指标（含轴锥/无焦/非空气像方适用性门控）"
    pack_kind = "builtin"

    def specs(self) -> list[MetricSpec]:
        return [
            MetricSpec(id="effl_mm", pack=self.pack_id, name="有效焦距 EFFL", unit="mm", description="主波长近轴有效焦距（仅适用于单焦点非无焦系统）", default_on=False, required_tools=["paraxial"]),
            MetricSpec(id="bfl_mm", pack=self.pack_id, name="后截距 BFL", unit="mm", description="末面到主波长近轴焦点距离（仅适用于单焦点非无焦系统）", default_on=True, required_tools=["paraxial"]),
            MetricSpec(id="totr_mm", pack=self.pack_id, name="系统总长 TOTR", unit="mm", description="第 1 面顶点到像面的轴向总长", default_on=False, required_tools=["paraxial"]),
            MetricSpec(id="rms_spot_um", pack=self.pack_id, name="RMS 弥散斑", unit="µm", description="指定视场的复色几何点列图 RMS 半径", default_on=True, required_tools=["spot"]),
            MetricSpec(id="geo_spot_um", pack=self.pack_id, name="GEO 几何斑", unit="µm", description="指定视场的复色最大几何半径", default_on=False, required_tools=["spot"]),
            MetricSpec(id="strehl", pack=self.pack_id, name="Strehl 比 (FFT PSF)", unit="", description="相对理想衍射极限峰值的 Strehl 比", default_on=True, required_tools=["psf"]),
            MetricSpec(id="wavefront_rms_waves", pack=self.pack_id, name="波前 OPD RMS", unit="λ", description="有效光瞳真 OPD 的 RMS 波像差（去 Piston/Tilt）", default_on=False, required_tools=["wavefront"]),
            MetricSpec(id="wavefront_pv_waves", pack=self.pack_id, name="波前 OPD PV", unit="λ", description="有效光瞳真 OPD 的峰谷值（去 Piston/Tilt）", default_on=False, required_tools=["wavefront"]),
            MetricSpec(id="mtf_t", pack=self.pack_id, name="子午 MTF (T)", unit="", description="指定空间频率与视场的子午 FFT MTF", default_on=False, required_tools=["mtf"]),
            MetricSpec(id="mtf_s", pack=self.pack_id, name="弧矢 MTF (S)", unit="", description="指定空间频率与视场的弧矢 FFT MTF", default_on=False, required_tools=["mtf"]),
            MetricSpec(id="field_curvature_t_mm", pack=self.pack_id, name="子午场曲 T", unit="mm", description="主波长边缘视场子午焦面偏移", default_on=False, required_tools=["field_curvature"]),
            MetricSpec(id="field_curvature_s_mm", pack=self.pack_id, name="弧矢场曲 S", unit="mm", description="主波长边缘视场弧矢焦面偏移", default_on=False, required_tools=["field_curvature"]),
            MetricSpec(id="astigmatism_mm", pack=self.pack_id, name="像散 |T-S|", unit="mm", description="主波长边缘视场子午与弧矢焦面差值", default_on=False, required_tools=["field_curvature"]),
            MetricSpec(id="distortion_pct", pack=self.pack_id, name="最大畸变", unit="%", description="主波长视场最大相对畸变", default_on=False, required_tools=["field_curvature"]),
            MetricSpec(id="focal_shift_um", pack=self.pack_id, name="色焦移范围", unit="µm", description="多波长近轴焦点轴向漂移范围（仅单焦点多波长系统）", default_on=False, required_tools=["focal_shift"]),
            MetricSpec(id="encircled_80_um", pack=self.pack_id, name="80% 包围能量半径", unit="µm", description="衍射包围能量达 80% 的半径", default_on=False, required_tools=["encircled_energy"]),
            MetricSpec(id="relative_illumination", pack=self.pack_id, name="边缘相对照度", unit="", description="边缘视场相对轴上的照度比", default_on=False, required_tools=["relative_illumination"]),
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
        if metric_id in ("encircled_80_um", "relative_illumination") and is_afocal:
            return False, "无焦像方模式不支持按长度定义的包围能量/相对照度"
        if metric_id == "strehl" and is_ax:
            return False, "轴锥光束为环形角谱非圆瞳艾里成像，单面圆瞳 Strehl 易误导（请用贝塞尔波动层指标）"
        return True, ""

    def compute(self, ctx: MetricContext, metric_ids: list[str] | None = None) -> list[MetricResult]:
        spec_map = {s.id: s for s in self.specs()}
        wanted = [m for m in (metric_ids or list(spec_map.keys())) if m in spec_map]
        results: list[MetricResult] = []
        primary_wave = ctx.spec.source.wavelengths_um[ctx.spec.source.primary_index]
        field_1 = ctx.field_index + 1
        img_medium = "AIR" if ctx.spec.image_plane.chamber.mode == "air" else ctx.spec.image_plane.chamber.medium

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
            qual: dict[str, Any] = {"image_medium": img_medium}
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
                    qual.update({"field_idx": ctx.field_index, "waves_um": ctx.spec.source.wavelengths_um, "ref": d.get("reference", "chief")})

                elif mid == "strehl":
                    r = ctx.get_tool("psf", {"field": field_1, "sampling": ctx.psf_sampling})
                    if r.get("evidence"):
                        ev_ids.append(str(r["evidence"]))
                    d = r.get("data") or {}
                    val = _first_num(d, ["strehl", "peak"])
                    qual.update({"field": field_1, "sampling": ctx.psf_sampling})

                elif mid in ("wavefront_rms_waves", "wavefront_pv_waves"):
                    # Use real pupil OPD from LensBench `wavefront` tool (never Zernike coef approximation!)
                    r = ctx.get_tool("wavefront", {"field": field_1, "wave": ctx.spec.source.primary_index + 1, "detail": "full"})
                    if r.get("evidence"):
                        ev_ids.append(str(r["evidence"]))
                    d = r.get("data") or {}
                    val = _first_num(d, ["rms", "rms_waves"] if mid == "wavefront_rms_waves" else ["pv", "pv_waves"])
                    if val is None and isinstance(d.get("opd"), list):
                        # Compute exact RMS / PV over valid pupil OPD samples with piston removed
                        flat = [float(v) for row in d["opd"] if isinstance(row, list) for v in row if isinstance(v, (int, float))]
                        if len(flat) >= 9:
                            arr = np.asarray(flat, dtype=np.float64)
                            arr = arr - np.mean(arr)
                            val = float(np.sqrt(np.mean(arr * arr))) if mid == "wavefront_rms_waves" else float(np.max(arr) - np.min(arr))
                    qual.update({"field": field_1, "wave_um": primary_wave, "remove": d.get("remove", "piston"), "reference": d.get("reference", "chief")})

                elif mid in ("mtf_t", "mtf_s"):
                    r = ctx.get_tool("mtf", {"freqs": [ctx.mtf_freq_lpmm]})
                    if r.get("evidence"):
                        ev_ids.append(str(r["evidence"]))
                    d = r.get("data") or {}
                    is_t = mid == "mtf_t"
                    tbl = d.get("table")
                    if isinstance(tbl, list) and tbl:
                        row = tbl[min(ctx.field_index, len(tbl) - 1)]
                        if isinstance(row, dict):
                            val = _first_num(row, ["tan", "T", "t"] if is_t else ["sag", "S", "s"])
                    if val is None:
                        freqs = d.get("freq") or []
                        fields = d.get("fields") or []
                        if isinstance(freqs, list) and isinstance(fields, list) and fields:
                            fobj = fields[min(ctx.field_index, len(fields) - 1)]
                            vals = fobj.get("tan" if is_t else "sag") if isinstance(fobj, dict) else None
                            if isinstance(vals, list) and len(vals) == len(freqs) and freqs:
                                val = float(np.interp(ctx.mtf_freq_lpmm, np.asarray(freqs, float), np.asarray(vals, float)))
                    qual.update({"field_idx": ctx.field_index, "freq_lpmm": ctx.mtf_freq_lpmm, "direction": "T" if is_t else "S"})

                elif mid in ("field_curvature_t_mm", "field_curvature_s_mm", "astigmatism_mm", "distortion_pct"):
                    r = ctx.get_tool("field_curvature")
                    if r.get("evidence"):
                        ev_ids.append(str(r["evidence"]))
                    d = r.get("data") or {}
                    p_idx = min(ctx.spec.source.primary_index, len(d.get("tan") or [[]]) - 1) if d.get("tan") else 0
                    if mid == "distortion_pct":
                        dist = d.get("distortion")
                        if isinstance(dist, list) and dist:
                            flat = dist[p_idx] if isinstance(dist[0], list) else dist
                            nums = [float(x) for x in flat if isinstance(x, (int, float))]
                            if nums:
                                val = max(nums, key=abs)
                    else:
                        tan_m, sag_m = d.get("tan"), d.get("sag")
                        tv = float(tan_m[p_idx][-1]) if (isinstance(tan_m, list) and tan_m and tan_m[p_idx]) else None
                        sv = float(sag_m[p_idx][-1]) if (isinstance(sag_m, list) and sag_m and sag_m[p_idx]) else None
                        if mid == "field_curvature_t_mm":
                            val = tv
                        elif mid == "field_curvature_s_mm":
                            val = sv
                        elif tv is not None and sv is not None:
                            val = abs(tv - sv)
                    qual.update({"wave_um": primary_wave, "field": "max_edge"})

                elif mid == "focal_shift_um":
                    r = ctx.get_tool("focal_shift")
                    if r.get("evidence"):
                        ev_ids.append(str(r["evidence"]))
                    d = r.get("data") or {}
                    shifts = d.get("shift_um")
                    if isinstance(shifts, list) and shifts:
                        nums = [float(x) for x in shifts if isinstance(x, (int, float))]
                        if nums:
                            val = float(max(nums) - min(nums))
                    qual.update({"waves_um": ctx.spec.source.wavelengths_um})

                elif mid == "encircled_80_um":
                    r = ctx.get_tool("encircled_energy")
                    if r.get("evidence"):
                        ev_ids.append(str(r["evidence"]))
                    d = r.get("data") or {}
                    radii = d.get("radius_um")
                    curves = d.get("ee") or d.get("energy") or d.get("curves")
                    if isinstance(radii, list) and isinstance(curves, list) and curves:
                        curve = curves[min(ctx.field_index, len(curves) - 1)]
                        if isinstance(curve, list) and len(curve) == len(radii):
                            for rv, ev in zip(radii, curve):
                                if isinstance(ev, (int, float)) and ev >= 0.80:
                                    val = float(rv)
                                    break
                    qual.update({"field_idx": ctx.field_index, "fraction": 0.80, "method": d.get("method", "diffraction")})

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
