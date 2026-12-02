"""Bessel / Non-Diffracting Beam Evaluation Pack (Geometric Multi-Ring + Multi-Z Wave Layer).

Designed jointly with optical physics review:
- Layer 1 (Geometric): multi-ring pupil ray crossings [z_start, z_end], span, cone half-angle & uniformity,
  chromatic overlap shift across wavelengths, PLUS legacy 0.5/1.0-pupil symmetry comparison metric.
- Layer 2 (Wave / Diffraction): multi-z Huygens PSF cross-sections with FIXED positive pixel pitch `delta`,
  fixed physical axis center, cross-plane comparable flux-normalized intensity scaling, area-integrated core
  energy fraction, main-lobe FWHM, sidelobe-to-peak ratio, continuous effective length, PLUS legacy 1% peak radius.
  Explicitly declares boundary: sequential exit-pupil Huygens integral (not intermediate-aperture POP).
"""

from __future__ import annotations

import copy
import math
from pathlib import Path
from typing import Any

import numpy as np

from ..base import MetricContext, MetricPlugin, MetricResult, MetricSpec, has_axicon_surface
from ...compiler import compile_bench
from ...models import BenchSpec


class BesselBeamPack(MetricPlugin):
    pack_id = "bessel_beam"
    pack_name = "贝塞尔 / 无衍射光束专项包"
    pack_version = "1.0.0"
    pack_author = "OpticBench"
    pack_description = "面向轴锥镜与无衍射光束的双层评价：几何多环带交汇层（快）+ 多 z 面惠更斯波动层（含旧口径对照）"
    pack_kind = "builtin"

    def specs(self) -> list[MetricSpec]:
        return [
            # --- Geometric Layer ---
            MetricSpec(
                id="bessel_geo_start_mm", pack=self.pack_id, name="几何交汇起始工作距", unit="mm",
                layer="geometric", default_on=True,
                description="多环带 (py=0.1..1.0) 出射光线与光轴最早交点（相对末面顶点）",
            ),
            MetricSpec(
                id="bessel_geo_end_mm", pack=self.pack_id, name="几何交汇结束位置", unit="mm",
                layer="geometric", default_on=False,
                description="多环带 (py=0.1..1.0) 出射光线与光轴最远交点（相对末面顶点）",
            ),
            MetricSpec(
                id="bessel_geo_span_mm", pack=self.pack_id, name="几何轴向交汇区跨度", unit="mm",
                layer="geometric", default_on=True,
                description="z_end - z_start（多环带几何交汇总长度，不等同于波动有效无衍射长度）",
            ),
            MetricSpec(
                id="bessel_cone_angle_deg", pack=self.pack_id, name="像方半锥角 θ_B", unit="°",
                layer="geometric", default_on=True,
                description="多环带平均出射半锥角（决定理论贝塞尔主瓣尺度 r0 = 2.4048λ / (2π n sinθ)）",
            ),
            MetricSpec(
                id="bessel_cone_uniformity_pct", pack=self.pack_id, name="环带锥角离散度", unit="%",
                layer="geometric", default_on=False,
                description="各光瞳环带出射锥角相对均值的峰谷偏差百分比（越低说明轴锥球差越小）",
            ),
            MetricSpec(
                id="bessel_geo_chromatic_shift_um", pack=self.pack_id, name="多波长中心交点色差", unit="µm",
                layer="geometric", default_on=True,
                description="各波长在 py=0.5 处与光轴交点的最大轴向漂移（对应 untitled.m 中心位置色差）",
            ),
            MetricSpec(
                id="bessel_legacy_sym_len_mm", pack=self.pack_id, name="旧口径对称长度 2|z(1)-z(0.5)|", unit="mm",
                layer="geometric", default_on=False, is_legacy=True,
                description="兼容旧脚本 (analysis.m / untitled.m) 的 0.5/1.0 光瞳对称估算，仅作历史对照",
                caveat="旧口径对照：未考虑非对称环带畸变与衍射边界，不等同于真实无衍射长度",
            ),
            # --- Wave / Diffraction Layer ---
            MetricSpec(
                id="bessel_wave_fwhm_um", pack=self.pack_id, name="主瓣半高全宽 FWHM", unit="µm",
                layer="wave", default_on=False,
                description="中心 z 面惠更斯 PSF 剖面主瓣半高全宽（锁定固定正 delta）",
                caveat="基于序列出瞳惠更斯积分，不含中间光阑 POP 自由空间传输",
            ),
            MetricSpec(
                id="bessel_wave_sidelobe_ratio", pack=self.pack_id, name="第一旁瓣峰比", unit="",
                layer="wave", default_on=False,
                description="惠更斯 PSF 剖面最大旁瓣峰值 / 主瓣峰值（理想 J0 贝塞尔约 0.162）",
                caveat="基于序列惠更斯积分",
            ),
            MetricSpec(
                id="bessel_wave_core_energy_frac", pack=self.pack_id, name="固定窗口主瓣能量占比", unit="",
                layer="wave", default_on=False,
                description="按像素面积积分：固定主瓣半径内能量 / 收敛验证总窗能量",
                caveat="基于序列惠更斯积分",
            ),
            MetricSpec(
                id="bessel_wave_eff_len_mm", pack=self.pack_id, name="波动连续有效区长度", unit="mm",
                layer="wave", default_on=False,
                description="多 z 面固定 delta 扫描：满足跨面可比轴向强度 ≥ 50% 峰值且 FWHM ≤ 1.25× 最小值的连续长度",
                caveat="基于多面序列惠更斯积分（非 POP），高 NA/强中间挡光场景需 Zemax POP 复核",
            ),
            MetricSpec(
                id="bessel_legacy_r1pct_um", pack=self.pack_id, name="旧口径 1% 峰值主瓣半径", unit="µm",
                layer="wave", default_on=False, is_legacy=True,
                description="兼容旧脚本 analysis.m：中心主瓣右侧首次低于 1% 峰值的半径，仅作对照",
                caveat="旧口径对照：受旁瓣与采样像素影响较大，推荐以 FWHM 和旁瓣峰比为主",
            ),
        ]

    def applicable(self, spec: BenchSpec, metric_id: str) -> tuple[bool, str]:
        if spec.source.afocal_image:
            return False, "无焦像方模式下不适用贝塞尔实空间交汇/PSF 指标"
        if not has_axicon_surface(spec):
            return False, "当前系统未检测到轴锥面 (oddasph a1≠0)，贝塞尔光束包仅适用于轴锥/无衍射系统"
        if metric_id == "bessel_geo_chromatic_shift_um" and len(spec.source.wavelengths_um) < 2:
            return False, "单波长系统无多波长中心色差"
        return True, ""

    def _compute_geometric(self, ctx: MetricContext) -> tuple[dict[str, float | None], dict[str, Any], list[str]]:
        """Trace multi-ring rays py=[0.1..1.0] across wavelengths and compute exact axis crossings."""
        waves = ctx.spec.source.wavelengths_um
        p_idx = ctx.spec.source.primary_index
        p_wave = waves[p_idx]
        rings_py = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0]
        last_opt_surf = ctx.compiled.image_surface - 1
        ev_ids: list[str] = []

        # Batch trace primary wave across all rings + secondary waves at py=0.5, 1.0
        calls: list[tuple[str, dict[str, Any]]] = []
        call_tags: list[tuple[float, float]] = []
        for py in rings_py:
            calls.append(("ray", {"hx": 0.0, "hy": 0.0, "px": 0.0, "py": py, "wave": p_wave}))
            call_tags.append((p_wave, py))
        for w in waves:
            if abs(w - p_wave) < 1e-6:
                continue
            for py in (0.5, 1.0):
                calls.append(("ray", {"hx": 0.0, "hy": 0.0, "px": 0.0, "py": py, "wave": w}))
                call_tags.append((w, py))

        raw_list = ctx.worker.run_session_batch(ctx.compiled.lens_text, ctx.job_dir / "bessel_geo", calls)

        z_cross_primary: dict[float, float] = {}
        theta_primary: dict[float, float] = {}
        z_cross_half_by_wave: dict[float, float] = {}
        z_last_vertex: float | None = None

        for (w_um, py), r in zip(call_tags, raw_list):
            if r.get("evidence"):
                ev_ids.append(str(r["evidence"]))
            d = r.get("data") or {}
            if d.get("lost_at") is not None:
                continue
            rows = d.get("rows") or []
            # Find exit row at last_opt_surf (or row immediately before IMA)
            exit_row = None
            for row in rows:
                if str(row.get("surface")) == str(last_opt_surf):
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
                # Approximate vertex z from axial ray or surface z
                z_last_vertex = z
            if abs(M) < 1e-9:
                continue
            # Intersection with optical axis (y = 0) relative to z_exit
            z_axis_global = z - y * (N / M)
            z_rel = z_axis_global - z_last_vertex
            theta_deg = math.degrees(math.atan2(abs(M), abs(N)))

            if abs(w_um - p_wave) < 1e-6:
                z_cross_primary[py] = z_rel
                theta_primary[py] = theta_deg
            if abs(py - 0.5) < 1e-6:
                z_cross_half_by_wave[w_um] = z_rel

        vals: dict[str, float | None] = {
            "bessel_geo_start_mm": None,
            "bessel_geo_end_mm": None,
            "bessel_geo_span_mm": None,
            "bessel_cone_angle_deg": None,
            "bessel_cone_uniformity_pct": None,
            "bessel_geo_chromatic_shift_um": None,
            "bessel_legacy_sym_len_mm": None,
        }
        if len(z_cross_primary) >= 2:
            zs = list(z_cross_primary.values())
            z_start = min(zs)
            z_end = max(zs)
            vals["bessel_geo_start_mm"] = z_start
            vals["bessel_geo_end_mm"] = z_end
            vals["bessel_geo_span_mm"] = z_end - z_start

        if theta_primary:
            th_arr = np.asarray(list(theta_primary.values()), dtype=float)
            mean_th = float(np.mean(th_arr))
            vals["bessel_cone_angle_deg"] = mean_th
            if mean_th > 1e-9:
                vals["bessel_cone_uniformity_pct"] = float((np.max(th_arr) - np.min(th_arr)) / mean_th * 100.0)

        if 0.5 in z_cross_primary and 1.0 in z_cross_primary:
            vals["bessel_legacy_sym_len_mm"] = float(2.0 * abs(z_cross_primary[1.0] - z_cross_primary[0.5]))

        if len(z_cross_half_by_wave) >= 2:
            zh = list(z_cross_half_by_wave.values())
            vals["bessel_geo_chromatic_shift_um"] = float((max(zh) - min(zh)) * 1000.0)

        meta = {
            "wave_um": p_wave,
            "rings_py": sorted(z_cross_primary.keys()),
            "z_cross_by_py_mm": {str(k): round(v, 4) for k, v in sorted(z_cross_primary.items())},
            "z_half_by_wave_mm": {str(k): round(v, 4) for k, v in sorted(z_cross_half_by_wave.items())},
            "ref_surface": last_opt_surf,
        }
        return vals, meta, sorted(set(ev_ids))

    def _compute_wave_layer(
        self,
        ctx: MetricContext,
        geo_vals: dict[str, float | None],
    ) -> tuple[dict[str, float | None], dict[str, Any], list[str]]:
        """Multi-z Huygens PSF scan with FIXED positive delta, fixed physical axis center,
        cross-plane flux-comparable axial intensity, and area-integrated energy fraction."""
        vals: dict[str, float | None] = {
            "bessel_wave_fwhm_um": None,
            "bessel_wave_sidelobe_ratio": None,
            "bessel_wave_core_energy_frac": None,
            "bessel_wave_eff_len_mm": None,
            "bessel_legacy_r1pct_um": None,
        }
        p_wave = ctx.spec.source.wavelengths_um[ctx.spec.source.primary_index]
        theta_deg = geo_vals.get("bessel_cone_angle_deg") or 2.0
        # Estimate expected Bessel core radius r0 = 2.4048*lambda / (2*pi*sin(theta))
        sin_th = max(math.sin(math.radians(theta_deg)), 0.005)
        r0_est_um = (2.4048 * p_wave) / (2.0 * math.pi * sin_th)
        # Lock positive fixed pixel spacing delta_um (~ r0 / 6, clamped to sensible bounds)
        delta_um = round(min(max(r0_est_um / 6.0, 0.2), 5.0), 3)
        pixels = 64  # total window = 64 * delta_um (~10.6 * r0)
        core_window_um = max(1.25 * r0_est_um, 2.0 * delta_um)

        z_start = geo_vals.get("bessel_geo_start_mm")
        z_end = geo_vals.get("bessel_geo_end_mm")
        if z_start is None or z_end is None or z_end <= z_start:
            # Fallback to current image distance +/- 2mm
            z_mid = ctx.spec.image_plane.distance_mm if ctx.spec.image_plane.chamber.mode == "air" else ctx.spec.image_plane.chamber.depth_in_medium_mm
            z_positions = [z_mid]
        else:
            n_planes = max(3, min(ctx.wave_z_planes, 11))
            margin = 0.1 * (z_end - z_start)
            z_positions = np.linspace(max(0.5, z_start - margin), z_end + margin, n_planes).tolist()

        ev_ids: list[str] = []
        plane_records: list[dict[str, Any]] = []

        for idx, z_pos in enumerate(z_positions):
            s_z = copy.deepcopy(ctx.spec)
            s_z.image_plane.auto_focus = False
            if s_z.image_plane.chamber.mode == "air":
                s_z.image_plane.distance_mm = float(z_pos)
            else:
                s_z.image_plane.chamber.depth_in_medium_mm = float(z_pos)
            comp_z = compile_bench(s_z)
            r = ctx.worker.run_session_batch(
                comp_z.lens_text,
                ctx.job_dir / f"bessel_wave_z{idx}",
                [(
                    "huygens_psf",
                    {
                        "field": 1,
                        "wave": ctx.spec.source.primary_index + 1,
                        "sampling": min(ctx.psf_sampling, 64),
                        "pixels": pixels,
                        "delta": delta_um,
                        "detail": "full",
                    },
                )],
            )[0]
            if r.get("isError"):
                continue
            if r.get("evidence"):
                ev_ids.append(str(r["evidence"]))
            d = r.get("data") or {}
            xs = d.get("x_um")
            ys = d.get("y_um")
            psf_grid = d.get("psf")
            if not (isinstance(xs, list) and isinstance(ys, list) and isinstance(psf_grid, list) and psf_grid):
                continue

            arr = np.asarray(psf_grid, dtype=np.float64)
            xarr = np.asarray(xs, dtype=np.float64)
            yarr = np.asarray(ys, dtype=np.float64)
            if arr.ndim != 2 or arr.shape[0] != len(yarr) or arr.shape[1] != len(xarr):
                continue

            # Flux-normalized cross-plane comparable irradiance density:
            # Divide by integrated pixel-area flux so total beam power across the fixed window is comparable across z-planes!
            dx = float(abs(xarr[1] - xarr[0])) if len(xarr) > 1 else delta_um
            dy = float(abs(yarr[1] - yarr[0])) if len(yarr) > 1 else delta_um
            total_flux = float(np.sum(arr) * dx * dy)
            if total_flux <= 1e-18:
                continue
            irrad = arr / total_flux  # unit: 1 / um^2 (flux-normalized comparable across z!)

            # Physical optical axis center (x=0, y=0)
            cx = int(np.argmin(np.abs(xarr)))
            cy = int(np.argmin(np.abs(yarr)))
            # On-axis peak irradiance & radial slice along +x from axis
            axis_irrad = float(irrad[cy, cx])
            profile = irrad[cy, cx:]
            r_axis = np.abs(xarr[cx:] - xarr[cx])
            pk = float(profile[0]) if len(profile) else 0.0
            if pk <= 0:
                continue

            # Main-lobe FWHM (half-max crossing on right side * 2)
            half_idx = np.where(profile <= 0.5 * pk)[0]
            fwhm_um = None
            if len(half_idx) > 0 and half_idx[0] > 0:
                k = int(half_idx[0])
                # Linear interpolation for sub-pixel FWHM
                y0, y1 = float(profile[k - 1]), float(profile[k])
                frac = (0.5 * pk - y0) / (y1 - y0) if abs(y1 - y0) > 1e-18 else 0.0
                r_half = float(r_axis[k - 1] + frac * (r_axis[k] - r_axis[k - 1]))
                fwhm_um = 2.0 * r_half

            # First minimum (valley) & first sidelobe peak ratio
            sidelobe_ratio = None
            first_min_k = None
            for k in range(1, len(profile) - 1):
                if profile[k] <= profile[k - 1] and profile[k] <= profile[k + 1]:
                    first_min_k = k
                    break
            if first_min_k is not None and first_min_k + 1 < len(profile):
                sidelobe_pk = float(np.max(profile[first_min_k:]))
                sidelobe_ratio = sidelobe_pk / pk

            # Legacy 1% peak radius
            idx_1pct = np.where(profile < 0.01 * pk)[0]
            r1pct_um = float(r_axis[int(idx_1pct[0])]) if len(idx_1pct) > 0 else None

            # Area-integrated fixed-window core energy fraction
            XX, YY = np.meshgrid(xarr, yarr)
            RR = np.hypot(XX, YY)
            core_flux = float(np.sum(irrad[RR <= core_window_um]) * dx * dy)
            core_frac = min(max(core_flux, 0.0), 1.0)

            plane_records.append({
                "z_mm": round(float(z_pos), 4),
                "axis_irrad": axis_irrad,
                "fwhm_um": fwhm_um,
                "sidelobe_ratio": sidelobe_ratio,
                "core_energy_frac": core_frac,
                "r1pct_um": r1pct_um,
            })

        if plane_records:
            # Pick central / peak-intensity plane for representative cross-section metrics
            best = max(plane_records, key=lambda r: r["axis_irrad"])
            vals["bessel_wave_fwhm_um"] = best["fwhm_um"]
            vals["bessel_wave_sidelobe_ratio"] = best["sidelobe_ratio"]
            vals["bessel_wave_core_energy_frac"] = best["core_energy_frac"]
            vals["bessel_legacy_r1pct_um"] = best["r1pct_um"]

            # Continuous effective zone: axis_irrad >= 50% max AND fwhm <= 1.25 * min_fwhm
            max_i = best["axis_irrad"]
            valid_fwhms = [r["fwhm_um"] for r in plane_records if r["fwhm_um"] is not None]
            min_fwhm = min(valid_fwhms) if valid_fwhms else None
            good_z: list[float] = []
            best_run: list[float] = []
            for pr in plane_records:
                ok_i = pr["axis_irrad"] >= 0.5 * max_i
                ok_w = (min_fwhm is None) or (pr["fwhm_um"] is not None and pr["fwhm_um"] <= 1.25 * min_fwhm)
                if ok_i and ok_w:
                    good_z.append(pr["z_mm"])
                    if len(good_z) > len(best_run):
                        best_run = list(good_z)
                else:
                    good_z = []
            if len(best_run) >= 2:
                vals["bessel_wave_eff_len_mm"] = float(best_run[-1] - best_run[0])
            elif len(best_run) == 1:
                vals["bessel_wave_eff_len_mm"] = 0.0

        meta = {
            "wave_um": p_wave,
            "fixed_delta_um": delta_um,
            "pixels": pixels,
            "core_window_um": round(core_window_um, 3),
            "r0_theory_um": round(r0_est_um, 3),
            "z_planes": plane_records,
            "boundary_note": "基于多 z 面固定 delta 序列惠更斯积分（跨面通量归一）；不含中间口径 POP 自由空间衍射传输。",
        }
        return vals, meta, sorted(set(ev_ids))

    def compute(self, ctx: MetricContext, metric_ids: list[str] | None = None) -> list[MetricResult]:
        spec_map = {s.id: s for s in self.specs()}
        wanted = [m for m in (metric_ids or list(spec_map.keys())) if m in spec_map]

        results: list[MetricResult] = []
        geo_ids = [m for m in wanted if spec_map[m].layer == "geometric"]
        wave_ids = [m for m in wanted if spec_map[m].layer == "wave"]

        # First evaluate applicability for each requested metric
        applicable_geo: list[str] = []
        applicable_wave: list[str] = []
        for mid in wanted:
            ms = spec_map[mid]
            ok, reason = self.applicable(ctx.spec, mid)
            if not ok:
                results.append(
                    MetricResult(
                        metric_id=mid, version=ms.version, pack=self.pack_id, name=ms.name,
                        value=None, unit=ms.unit, status="not_applicable", reason=reason,
                        is_legacy=ms.is_legacy, caveat=ms.caveat,
                    )
                )
            elif mid in geo_ids:
                applicable_geo.append(mid)
            elif mid in wave_ids:
                applicable_wave.append(mid)

        geo_vals: dict[str, float | None] = {}
        geo_meta: dict[str, Any] = {}
        geo_ev: list[str] = []
        if applicable_geo or applicable_wave:
            geo_vals, geo_meta, geo_ev = self._compute_geometric(ctx)

        for mid in applicable_geo:
            ms = spec_map[mid]
            v = geo_vals.get(mid)
            results.append(
                MetricResult(
                    metric_id=mid, version=ms.version, pack=self.pack_id, name=ms.name,
                    value=round(v, 6) if v is not None else None,
                    unit=ms.unit,
                    status="ok" if v is not None else "failed",
                    reason="" if v is not None else "几何多环带光线交汇不足，无法计算",
                    qualifiers=geo_meta,
                    evidence_ids=geo_ev,
                    is_legacy=ms.is_legacy,
                    caveat=ms.caveat,
                )
            )

        if applicable_wave:
            if not ctx.enable_wave_layer and metric_ids is None:
                for mid in applicable_wave:
                    ms = spec_map[mid]
                    results.append(
                        MetricResult(
                            metric_id=mid, version=ms.version, pack=self.pack_id, name=ms.name,
                            value=None, unit=ms.unit, status="not_applicable",
                            reason="勾选「开启多 z 面波动衍射层」后计算（需约 2–5 秒）",
                            is_legacy=ms.is_legacy, caveat=ms.caveat,
                        )
                    )
            else:
                wave_vals, wave_meta, wave_ev = self._compute_wave_layer(ctx, geo_vals)
                for mid in applicable_wave:
                    ms = spec_map[mid]
                    v = wave_vals.get(mid)
                    results.append(
                        MetricResult(
                            metric_id=mid, version=ms.version, pack=self.pack_id, name=ms.name,
                            value=round(v, 6) if v is not None else None,
                            unit=ms.unit,
                            status="ok" if v is not None else "failed",
                            reason="" if v is not None else "多面惠更斯积分未得到有效有效主瓣（缺测不填零）",
                            qualifiers=wave_meta,
                            evidence_ids=wave_ev,
                            is_legacy=ms.is_legacy,
                            caveat=ms.caveat,
                        )
                    )
        return results
