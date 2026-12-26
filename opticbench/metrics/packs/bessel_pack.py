"""Bessel / Non-Diffracting Beam Evaluation Pack (Geometric Multi-Ring + Multi-Z Wave Layer).

Key conventions:
- Layer 1 (Geometric, per-wavelength):
  * Uses exact axial reference ray (`py=0`) to anchor the last optical surface vertex `z_last_vertex`.
  * Traces near-axis `py=0.001` plus rings `py=0.1..1.0` for EVERY configured wavelength.
  * Direct paraxial start distance: `d0(λ) = z(0.001)` (signed, preserves negative virtual start in
    cemented/achromatic axicons), end position `z_end(λ) = z(1.0)`, span `L(λ) = |z(1.0) - z(0.001)|`.
  * Also records symmetric comparison `2*|z(1.0)-z(0.5)|` and `z(1.0)-2*(z(1.0)-z(0.5))` per wavelength,
    plus multi-wavelength common overlap zone length `L_overlap`.
- Layer 2 (Wave / Diffraction, per-wavelength):
  * Multi-z Huygens PSF scan on primary wavelength (fixed positive pixel pitch `delta`, native
    relative irradiance without per-window normalization, clamped to physical `z > 0.05 mm` planes when `d0 < 0`).
  * Representative central-plane Huygens PSF evaluated for every secondary wavelength so FWHM, sidelobe
    ratio, and core energy fraction are distinguished per wavelength.
"""

from __future__ import annotations

import copy
import math
from typing import TYPE_CHECKING, Any

import numpy as np

from ..base import MetricContext, MetricPlugin, MetricResult, MetricSpec, has_axicon_surface
from ...compiler import compile_bench
from ...fast_rail import analyze_axicon_huygens_guard

if TYPE_CHECKING:
    from ...models import BenchSpec


def _extract_last_opt_surface(ctx: MetricContext) -> int:
    if ctx.compiled.chamber_surfaces:
        return ctx.compiled.chamber_surfaces[-1]
    all_s = [s for snums in ctx.compiled.element_surface_map.values() for s in snums]
    return max(all_s) if all_s else max(1, ctx.compiled.image_surface - 1)


def _format_per_wave_list(
    waves_um: list[float],
    p_wave: float,
    value_by_wave: dict[float, float | None],
    digits: int = 4,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for w in waves_um:
        v = value_by_wave.get(w)
        out.append(
            {
                "wave_nm": round(w * 1000.0, 1),
                "wave_um": w,
                "value": round(float(v), digits) if (v is not None and math.isfinite(v)) else None,
                "is_primary": abs(w - p_wave) < 1e-6,
            }
        )
    return out


def compute_bessel_geo_interval(
    z_001: float | None,
    z_100: float | None,
    z_050: float | None = None,
    ring_crossings: dict[float, float] | None = None,
) -> tuple[float | None, float | None, float | None, str]:
    """Canonical Bessel geometric intersection zone solver shared by runtime & exported rules.

    Returns (z_start_mm, z_end_mm, span_mm, method).
    Fallback cascade:
      1. Direct paraxial: z(0.001) -> z(1.0)
      2. Symmetric fallback (when py=0.001 misses): z_start = z(1.0) - 2*(z(1.0)-z(0.5)), span = 2*|z(1.0)-z(0.5)|
      3. Ring envelope fallback (when >=2 arbitrary rings succeed): min_py -> max_py
    """
    if z_001 is not None and z_100 is not None:
        return z_001, z_100, abs(z_100 - z_001), "direct_py_0.001"
    if z_050 is not None and z_100 is not None:
        z_start = z_100 - 2.0 * (z_100 - z_050)
        return z_start, z_100, 2.0 * abs(z_100 - z_050), "symmetric_fallback"
    if ring_crossings and len(ring_crossings) >= 2:
        ordered = [v for _, v in sorted(ring_crossings.items())]
        return ordered[0], ordered[-1], abs(ordered[-1] - ordered[0]), "ring_envelope_fallback"
    return None, None, None, "insufficient_rays"


def _pupil_sampling(ctx: MetricContext) -> int:
    requested = int(getattr(ctx, "psf_sampling", 64) or 64)
    return next((n for n in (32, 64, 128, 256) if n >= requested), 256)


def _peak_interval(planes, pk_idx):
    """Return peak-connected length and any unbracketed boundaries."""
    peak = planes[pk_idx]
    if peak["fwhm_um"] is None:
        return None, ["峰值面主瓣未分辨"]
    half = 0.5 * peak["axis_irrad"]
    limit = 1.25 * peak["fwhm_um"]
    notes = []

    def boundary(step, side):
        q = peak
        for i in range(pk_idx + step, len(planes) if step > 0 else -1, step):
            n = planes[i]
            if n is None:
                notes.append(side + "缺测")
                return q["z_mm"]
            crossings = []
            if n["axis_irrad"] < half:
                crossings.append((q["axis_irrad"] - half) / (q["axis_irrad"] - n["axis_irrad"]))
            width = n["fwhm_um"]
            if width is not None and width > limit:
                crossings.append((limit - q["fwhm_um"]) / (width - q["fwhm_um"]))
            if crossings:
                return q["z_mm"] + min(crossings) * (n["z_mm"] - q["z_mm"])
            if width is None:
                notes.append(side + "主瓣未分辨")
                return q["z_mm"]
            q = n
        notes.append(side + "到达扫描边界")
        return q["z_mm"]

    left = boundary(-1, "左侧")
    right = boundary(1, "右侧")
    return (right - left if right > left else None), notes


class BesselBeamPack(MetricPlugin):
    pack_id = "bessel_beam"
    pack_name = "贝塞尔 / 无衍射光束专项包"
    pack_version = "1.1.0"
    pack_author = "OpticBench"
    pack_description = "面向轴锥镜与无衍射光束的全波长双层评价：近轴直测 z(0.001) 多环带几何层 + 分波长多 z 面惠更斯波动层"
    pack_kind = "builtin"

    def specs(self) -> list[MetricSpec]:
        return [
            # --- Geometric Layer ---
            MetricSpec(
                id="bessel_geo_start_mm", pack=self.pack_id, name="几何交汇起始工作距", unit="mm",
                layer="geometric", default_on=True,
                description="各波长近轴直测起点 z(py=0.001)（相对末面顶点，胶合锥镜支持负值显示；卡片展示分波长明细）",
            ),
            MetricSpec(
                id="bessel_geo_end_mm", pack=self.pack_id, name="几何交汇结束位置", unit="mm",
                layer="geometric", default_on=False,
                description="各波长边缘光线 (py=1.0) 与光轴交点位置（相对末面顶点）",
            ),
            MetricSpec(
                id="bessel_geo_span_mm", pack=self.pack_id, name="几何轴向交汇区跨度", unit="mm",
                layer="geometric", default_on=True,
                description="各波长近轴直测全跨度 |z(1.0) - z(0.001)|（按波长分别计算）",
            ),
            MetricSpec(
                id="bessel_geo_overlap_span_mm", pack=self.pack_id, name="多波长公共重叠区跨度", unit="mm",
                layer="geometric", default_on=True,
                description="全部工作波长几何交汇区间的公共重叠长度 max(0, min(z_hi) - max(z_lo))",
            ),
            MetricSpec(
                id="bessel_cone_angle_deg", pack=self.pack_id, name="像方半锥角 θ_B", unit="°",
                layer="geometric", default_on=True,
                description="各波长多环带平均出射半锥角（决定理论贝塞尔主瓣尺度 r0 = 2.4048λ / (2π n sinθ)）",
            ),
            MetricSpec(
                id="bessel_cone_uniformity_pct", pack=self.pack_id, name="环带锥角离散度", unit="%",
                layer="geometric", default_on=False,
                description="各波长光瞳环带出射锥角相对均值的峰谷偏差百分比（越低说明轴锥球差越小）",
            ),
            MetricSpec(
                id="bessel_geo_chromatic_shift_um", pack=self.pack_id, name="多波长中心交点色差", unit="µm",
                layer="geometric", default_on=True,
                description="各波长在 py=0.5 处与光轴交点的最大轴向漂移峰谷值",
            ),
            MetricSpec(
                id="bessel_legacy_sym_len_mm", pack=self.pack_id, name="对称公式跨度 2|z(1)-z(0.5)|", unit="mm",
                layer="geometric", default_on=False, is_legacy=True,
                description="兼容脚本对称公式估算 2|z(1.0)-z(0.5)|（明细附对称起始距 z(1)-2[z(1)-z(0.5)]），按波长分别计算",
                caveat="对称外推口径对照：无球差时与近轴直测一致，含厚透镜球差时可与 z(0.001) 直测对比",
            ),
            # --- Wave / Diffraction Layer ---
            MetricSpec(
                id="bessel_wave_fwhm_um", pack=self.pack_id, name="主瓣半高全宽 FWHM", unit="µm",
                layer="wave", default_on=False,
                description="主波长轴上峰值面及其他波长中心 z 面惠更斯 PSF 剖面主瓣半高全宽（锁定固定正 delta，分波长计算）",
                caveat="基于序列出瞳惠更斯积分，不含中间光阑 POP 自由空间传输",
            ),
            MetricSpec(
                id="bessel_wave_sidelobe_ratio", pack=self.pack_id, name="第一旁瓣峰比", unit="",
                layer="wave", default_on=False,
                description="各波长惠更斯 PSF 剖面第一旁瓣峰值 / 主瓣峰值（理想 J0 贝塞尔约 0.162）",
                caveat="基于序列惠更斯积分",
            ),
            MetricSpec(
                id="bessel_wave_core_energy_frac", pack=self.pack_id, name="固定窗口主瓣能量占比", unit="",
                layer="wave", default_on=False,
                description="按像素面积积分：固定主瓣半径内能量 / 当前探测窗口总能量（非全场）（分波长）",
                caveat="基于序列惠更斯积分",
            ),
            MetricSpec(
                id="bessel_wave_eff_len_mm", pack=self.pack_id, name="波动连续有效区长度", unit="mm",
                layer="wave", default_on=False,
                description="主波长多 z 面固定 delta 扫描：满足跨面可比轴向强度 ≥ 50% 峰值且 FWHM ≤ 1.25× 峰值面 FWHM 的峰值连通长度",
                caveat="基于多面序列惠更斯积分（非 POP），高 NA/强中间挡光场景需 Zemax POP 复核",
            ),
            MetricSpec(
                id="bessel_legacy_r1pct_um", pack=self.pack_id, name="1% 峰值截断主瓣半径", unit="µm",
                layer="wave", default_on=False, is_legacy=True,
                description="中心主瓣右侧强度首次低于 1% 峰值时的截断半径（按波长分别计算）",
                caveat="截断半径对照口径：受旁瓣与采样像素影响较大，推荐以 FWHM 和旁瓣峰比为主",
            ),
        ]

    def applicable(self, spec: BenchSpec, metric_id: str) -> tuple[bool, str]:
        if spec.source.afocal_image:
            return False, "无焦像方模式下不适用贝塞尔实空间交汇/PSF 指标"
        if not has_axicon_surface(spec):
            return False, "当前系统未检测到轴锥面 (oddasph a1≠0)，贝塞尔光束包仅适用于轴锥/无衍射系统"
        if metric_id in ("bessel_geo_chromatic_shift_um", "bessel_geo_overlap_span_mm") and len(spec.source.wavelengths_um) < 2:
            return False, "单波长系统无多波长色差/公共重叠区指标"
        return True, ""

    def _compute_geometric(
        self, ctx: MetricContext
    ) -> tuple[dict[str, float | None], dict[str, dict[str, Any]], dict[str, Any], list[str]]:
        """Trace near-axis py=0.001 + multi-ring py=0.1..1.0 across EVERY wavelength."""
        waves = list(ctx.spec.source.wavelengths_um)
        p_idx = min(max(0, int(ctx.spec.source.primary_index)), len(waves) - 1)
        p_wave = waves[p_idx]
        rings_py = [0.001, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0]
        last_opt_surf = _extract_last_opt_surface(ctx)
        ev_ids: list[str] = []

        # 1. Single batched call: axial vertex reference ray (py=0.0) + all rings for every wavelength
        calls: list[tuple[str, dict[str, Any]]] = [
            ("ray", {"hx": 0.0, "hy": 0.0, "px": 0.0, "py": 0.0, "wave": p_wave, "detail": "full"})
        ]
        call_tags: list[tuple[float, float]] = [(p_wave, 0.0)]
        for w in waves:
            for py in rings_py:
                calls.append(("ray", {"hx": 0.0, "hy": 0.0, "px": 0.0, "py": py, "wave": w, "detail": "full"}))
                call_tags.append((w, py))

        raw_list = ctx.worker.run_session_batch(ctx.compiled.lens_text, ctx.job_dir / "bessel_geo", calls)

        # Extract exact vertex z of last optical surface from axial ray
        z_last_vertex: float | None = None
        if raw_list:
            r0 = raw_list[0]
            if r0.get("evidence"):
                ev_ids.append(str(r0["evidence"]))
            for row in (r0.get("data") or {}).get("rows") or []:
                if str(row.get("surface")) == str(last_opt_surf) and isinstance(row.get("z"), (int, float)):
                    z_last_vertex = float(row["z"])
                    break

        z_cross_by_wave: dict[float, dict[float, float]] = {w: {} for w in waves}
        theta_by_wave: dict[float, dict[float, float]] = {w: {} for w in waves}

        for (w_um, py), r in zip(call_tags[1:], raw_list[1:]):
            if r.get("evidence"):
                ev_ids.append(str(r["evidence"]))
            d = r.get("data") or {}
            if d.get("lost_at") is not None:
                continue
            rows = d.get("rows") or []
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
                z_last_vertex = z
            if abs(M) < 1e-11:
                continue
            z_axis_global = z - y * (N / M)
            z_rel = z_axis_global - z_last_vertex
            theta_deg = math.degrees(math.atan2(abs(M), abs(N)))

            z_cross_by_wave[w_um][py] = z_rel
            theta_by_wave[w_um][py] = theta_deg

        # Compute every geometric metric independently per wavelength
        start_by_w: dict[float, float | None] = {}
        end_by_w: dict[float, float | None] = {}
        span_by_w: dict[float, float | None] = {}
        cone_by_w: dict[float, float | None] = {}
        unif_by_w: dict[float, float | None] = {}
        sym_len_by_w: dict[float, float | None] = {}
        sym_start_by_w: dict[float, float | None] = {}
        z_half_by_w: dict[float, float | None] = {}
        method_by_w: dict[float, str] = {}
        intervals: list[tuple[float, float]] = []

        for w in waves:
            zc = z_cross_by_wave.get(w) or {}
            tc = theta_by_wave.get(w) or {}
            z001 = zc.get(0.001)
            z050 = zc.get(0.5)
            z100 = zc.get(1.0)
            z_half_by_w[w] = z050

            # Symmetric formula reference
            if z050 is not None and z100 is not None:
                sym_len = 2.0 * abs(z100 - z050)
                sym_start = z100 - 2.0 * (z100 - z050)
                sym_len_by_w[w] = sym_len
                sym_start_by_w[w] = sym_start
            else:
                sym_len_by_w[w] = None
                sym_start_by_w[w] = None

            # Primary convention + canonical fallback cascade (shared with exported rules)
            z_start, z_end, span, method = compute_bessel_geo_interval(
                z001, z100, z050, ring_crossings=zc
            )
            method_by_w[w] = method

            start_by_w[w] = z_start
            end_by_w[w] = z_end
            span_by_w[w] = span
            if z_start is not None and z_end is not None:
                intervals.append((min(z_start, z_end), max(z_start, z_end)))

            # Cone angle & uniformity across rings py >= 0.1 (avoid near-tip numeric noise)
            ring_thetas = [v for py_k, v in tc.items() if py_k >= 0.1]
            if not ring_thetas and tc:
                ring_thetas = list(tc.values())
            if ring_thetas:
                th_arr = np.asarray(ring_thetas, dtype=float)
                mean_th = float(np.mean(th_arr))
                cone_by_w[w] = mean_th
                unif_by_w[w] = (
                    float((np.max(th_arr) - np.min(th_arr)) / mean_th * 100.0) if mean_th > 1e-9 else None
                )
            else:
                cone_by_w[w] = None
                unif_by_w[w] = None

        # Multi-wavelength chromatic shift & common overlap zone
        valid_zh = [v for v in z_half_by_w.values() if v is not None]
        chrom_shift_um = float((max(valid_zh) - min(valid_zh)) * 1000.0) if len(valid_zh) >= 2 else None

        overlap_span_mm: float | None = None
        overlap_start_mm: float | None = None
        overlap_end_mm: float | None = None
        overlap_ratio_pct: float | None = None
        if len(waves) >= 2 and len(intervals) == len(waves):
            ov_lo = max(lo for lo, _ in intervals)
            ov_hi = min(hi for _, hi in intervals)
            overlap_span_mm = max(0.0, ov_hi - ov_lo)
            overlap_start_mm = round(ov_lo, 4)
            overlap_end_mm = round(ov_hi, 4)
            p_span = span_by_w.get(p_wave)
            if p_span and p_span > 1e-9:
                overlap_ratio_pct = round(overlap_span_mm / p_span * 100.0, 2)

        vals: dict[str, float | None] = {
            "bessel_geo_start_mm": start_by_w.get(p_wave),
            "bessel_geo_end_mm": end_by_w.get(p_wave),
            "bessel_geo_span_mm": span_by_w.get(p_wave),
            "bessel_geo_overlap_span_mm": overlap_span_mm,
            "bessel_cone_angle_deg": cone_by_w.get(p_wave),
            "bessel_cone_uniformity_pct": unif_by_w.get(p_wave),
            "bessel_geo_chromatic_shift_um": chrom_shift_um,
            "bessel_legacy_sym_len_mm": sym_len_by_w.get(p_wave),
        }

        common_meta = {
            "wave_um": p_wave,
            "primary_wave_nm": round(p_wave * 1000.0, 1),
            "method": method_by_w.get(p_wave, "direct_py_0.001"),
            "ref_surface": last_opt_surf,
            "z_last_vertex_mm": round(z_last_vertex, 5) if z_last_vertex is not None else None,
            "rings_py": sorted((z_cross_by_wave.get(p_wave) or {}).keys()),
            "z_cross_by_py_mm": {
                str(k): round(v, 4) for k, v in sorted((z_cross_by_wave.get(p_wave) or {}).items())
            },
            "z_half_by_wave_mm": {
                f"{round(w * 1000.0, 1)}nm": round(v, 4)
                for w, v in z_half_by_w.items()
                if v is not None
            },
            "overlap_start_mm": overlap_start_mm,
            "overlap_end_mm": overlap_end_mm,
            "overlap_ratio_pct": overlap_ratio_pct,
        }

        per_metric_qualifiers: dict[str, dict[str, Any]] = {
            "bessel_geo_start_mm": {
                **common_meta,
                "per_wavelength": _format_per_wave_list(waves, p_wave, start_by_w, digits=4),
                "symmetric_start_by_wave": _format_per_wave_list(waves, p_wave, sym_start_by_w, digits=4),
            },
            "bessel_geo_end_mm": {
                **common_meta,
                "per_wavelength": _format_per_wave_list(waves, p_wave, end_by_w, digits=4),
            },
            "bessel_geo_span_mm": {
                **common_meta,
                "per_wavelength": _format_per_wave_list(waves, p_wave, span_by_w, digits=4),
                "symmetric_span_by_wave": _format_per_wave_list(waves, p_wave, sym_len_by_w, digits=4),
            },
            "bessel_geo_overlap_span_mm": {
                **common_meta,
                "per_wavelength": _format_per_wave_list(waves, p_wave, span_by_w, digits=4),
            },
            "bessel_cone_angle_deg": {
                **common_meta,
                "per_wavelength": _format_per_wave_list(waves, p_wave, cone_by_w, digits=4),
            },
            "bessel_cone_uniformity_pct": {
                **common_meta,
                "per_wavelength": _format_per_wave_list(waves, p_wave, unif_by_w, digits=3),
            },
            "bessel_geo_chromatic_shift_um": {
                **common_meta,
                "per_wavelength": _format_per_wave_list(waves, p_wave, z_half_by_w, digits=4),
                "per_wavelength_unit": "mm (py=0.5 交点)",
            },
            "bessel_legacy_sym_len_mm": {
                **common_meta,
                "per_wavelength": _format_per_wave_list(waves, p_wave, sym_len_by_w, digits=4),
                "symmetric_start_by_wave": _format_per_wave_list(waves, p_wave, sym_start_by_w, digits=4),
            },
        }

        # Extra context for wave layer (per-wavelength geometric bounds & cone angles)
        geo_wave_aux = {
            "start_by_w": start_by_w,
            "end_by_w": end_by_w,
            "cone_by_w": cone_by_w,
            "overlap_start_mm": overlap_start_mm,
            "overlap_end_mm": overlap_end_mm,
        }
        return vals, per_metric_qualifiers, geo_wave_aux, sorted(set(ev_ids))

    @staticmethod
    def _eval_single_psf_plane(
        ctx: MetricContext,
        z_pos: float,
        wave_idx_1based: int,
        wave_um: float,
        theta_deg: float,
        tag: str,
    ) -> tuple[dict[str, Any] | None, str | None]:
        sin_th = max(math.sin(math.radians(theta_deg)), 0.005)
        r0_est_um = (2.4048 * wave_um) / (2.0 * math.pi * sin_th)
        delta_um = round(min(max(r0_est_um / 6.0, 0.2), 5.0), 3)
        pixels = 64
        core_window_um = max(1.25 * r0_est_um, 2.0 * delta_um)

        s_z = copy.deepcopy(ctx.spec)
        s_z.image_plane.auto_focus = False
        if s_z.image_plane.chamber.mode == "air":
            s_z.image_plane.distance_mm = float(z_pos)
        else:
            s_z.image_plane.chamber.depth_in_medium_mm = float(z_pos)
        comp_z = compile_bench(s_z)
        r = ctx.worker.run_session_batch(
            comp_z.lens_text,
            ctx.job_dir / tag,
            [(
                "huygens_psf",
                {
                    "field": 1,
                    "wave": wave_idx_1based,
                    "sampling": _pupil_sampling(ctx),
                    "pixels": pixels,
                    "delta": delta_um,
                    "detail": "full",
                },
            )],
        )[0]
        if r.get("isError"):
            return None, None
        ev = str(r["evidence"]) if r.get("evidence") else None
        d = r.get("data") or {}
        xs = d.get("x_um")
        ys = d.get("y_um")
        psf_grid = d.get("psf")
        if not (isinstance(xs, list) and isinstance(ys, list) and isinstance(psf_grid, list) and psf_grid):
            return None, ev

        arr = np.asarray(psf_grid, dtype=np.float64)
        xarr = np.asarray(xs, dtype=np.float64)
        yarr = np.asarray(ys, dtype=np.float64)
        if not xs or not ys or arr.shape != (len(yarr), len(xarr)):
            return None, ev

        dx = float(abs(xarr[1] - xarr[0])) if len(xarr) > 1 else delta_um
        dy = float(abs(yarr[1] - yarr[0])) if len(yarr) > 1 else delta_um
        if xarr[0] > xarr[-1]:
            xarr, arr = xarr[::-1], arr[:, ::-1]
        if yarr[0] > yarr[-1]:
            yarr, arr = yarr[::-1], arr[::-1]
        window_flux = float(np.sum(arr) * dx * dy)
        if (not math.isfinite(window_flux) or window_flux <= 0
                or not (xarr[0] <= 0 <= xarr[-1] and yarr[0] <= 0 <= yarr[-1])
                or np.any(np.diff(xarr) <= 0) or np.any(np.diff(yarr) <= 0)):
            return None, ev

        # Interpolate at y=0 then x=0, retaining the native cross-plane scale.
        cut = np.array([np.interp(0.0, yarr, col) for col in arr.T])
        pk = float(np.interp(0.0, xarr, cut))
        if pk < 0:
            return None, ev
        radii = np.unique(np.round(np.abs(xarr), 12))  # Merge roundoff-equivalent ±x samples.
        radii = radii[(radii > 0) & (radii <= min(-xarr[0], xarr[-1]) + 1e-12)]
        r_axis = np.r_[0.0, radii]
        profile = (np.interp(r_axis, xarr, cut) + np.interp(-r_axis, xarr, cut)) / 2
        half_idx = np.flatnonzero(profile <= 0.5 * pk)
        fwhm_um = None
        if pk > 0 and half_idx.size and not np.any(profile[:half_idx[0]] > pk * (1 + 1e-12)):
            k = int(half_idx[0])
            frac = (0.5 * pk - profile[k - 1]) / (profile[k] - profile[k - 1])
            fwhm_um = float(2 * (r_axis[k - 1] + frac * (r_axis[k] - r_axis[k - 1])))

        sidelobe_ratio = None
        for k in range(1, len(profile) - 1):
            if pk > 0 and profile[k] <= profile[k - 1] and profile[k] <= profile[k + 1]:
                for j in range(k + 1, len(profile) - 1):
                    if profile[j] >= profile[j - 1] and profile[j] >= profile[j + 1]:
                        sidelobe_ratio = float(profile[j]) / pk
                        break
                else:
                    sidelobe_ratio = float(np.max(profile[k:])) / pk
                break

        idx_1pct = np.where(profile < 0.01 * pk)[0]
        r1pct_um = float(r_axis[int(idx_1pct[0])]) if len(idx_1pct) > 0 else None

        XX, YY = np.meshgrid(xarr, yarr)
        RR = np.hypot(XX, YY)
        core_frac = float(np.sum(arr[RR <= core_window_um]) / np.sum(arr))

        return (
            {
                "z_mm": round(float(z_pos), 4),
                "axis_irrad": pk,
                "window_flux": window_flux,
                "core_energy_scope": "within_window",
                "fwhm_um": fwhm_um,
                "sidelobe_ratio": sidelobe_ratio,
                "core_energy_frac": core_frac,
                "r1pct_um": r1pct_um,
                "delta_um": delta_um,
                "core_window_um": round(core_window_um, 3),
                "r0_theory_um": round(r0_est_um, 3),
            },
            ev,
        )

    def _compute_wave_layer(
        self,
        ctx: MetricContext,
        geo_vals: dict[str, float | None],
        geo_wave_aux: dict[str, Any],
    ) -> tuple[dict[str, float | None], dict[str, dict[str, Any]], list[str]]:
        """Multi-z Huygens PSF scan on primary wave + central-plane per-wavelength comparison."""
        vals: dict[str, float | None] = {
            "bessel_wave_fwhm_um": None,
            "bessel_wave_sidelobe_ratio": None,
            "bessel_wave_core_energy_frac": None,
            "bessel_wave_eff_len_mm": None,
            "bessel_legacy_r1pct_um": None,
        }
        waves = list(ctx.spec.source.wavelengths_um)
        p_idx = min(max(0, int(ctx.spec.source.primary_index)), len(waves) - 1)
        p_wave = waves[p_idx]
        theta_p = geo_vals.get("bessel_cone_angle_deg") or 2.0

        z_start = geo_vals.get("bessel_geo_start_mm")
        z_end = geo_vals.get("bessel_geo_end_mm")
        z_mid_fallback = (
            ctx.spec.image_plane.distance_mm
            if ctx.spec.image_plane.chamber.mode == "air"
            else ctx.spec.image_plane.chamber.depth_in_medium_mm
        )
        if z_start is None or z_end is None or abs(z_end - z_start) < 1e-6:
            z_positions = [max(0.05, float(z_mid_fallback))]
        else:
            z_lo = min(z_start, z_end)
            z_hi = max(z_start, z_end)
            # Avoid near-vertex Huygens singularity (z -> 0 on last optical face) when axicon starts near 0
            z_floor = max(0.05, min(2.0, 0.05 * max(z_hi, 0.0)))
            z_lo_phys = max(z_floor, z_lo)
            if z_hi <= z_lo_phys + 0.05:
                z_positions = [max(z_floor, float(z_mid_fallback))]
            else:
                n_planes = max(3, min(ctx.wave_z_planes, 11))
                margin = 0.08 * (z_hi - z_lo_phys)
                z_positions = np.linspace(max(z_floor, z_lo_phys - margin), z_hi + margin, n_planes).tolist()

        ev_ids: list[str] = []
        plane_records: list[dict[str, Any] | None] = []

        for idx, z_pos in enumerate(z_positions):
            rec, ev = self._eval_single_psf_plane(
                ctx, z_pos, p_idx + 1, p_wave, theta_p, f"bessel_wave_p_z{idx}"
            )
            if ev:
                ev_ids.append(ev)
            plane_records.append(rec)

        fwhm_by_w: dict[float, float | None] = {w: None for w in waves}
        side_by_w: dict[float, float | None] = {w: None for w in waves}
        core_by_w: dict[float, float | None] = {w: None for w in waves}
        r1_by_w: dict[float, float | None] = {w: None for w in waves}
        best_z_primary: float | None = None

        notes = ["无有效扫描面"]
        valid_planes = [p for p in plane_records if p is not None]
        if valid_planes:
            best = max(valid_planes, key=lambda r: r["axis_irrad"])
            best_z_primary = float(best["z_mm"])
            vals["bessel_wave_fwhm_um"] = best["fwhm_um"]
            vals["bessel_wave_sidelobe_ratio"] = best["sidelobe_ratio"]
            vals["bessel_wave_core_energy_frac"] = best["core_energy_frac"]
            vals["bessel_legacy_r1pct_um"] = best["r1pct_um"]

            fwhm_by_w[p_wave] = best["fwhm_um"]
            side_by_w[p_wave] = best["sidelobe_ratio"]
            core_by_w[p_wave] = best["core_energy_frac"]
            r1_by_w[p_wave] = best["r1pct_um"]

            max_i = best["axis_irrad"]
            for plane in valid_planes:
                plane["axis_relative"] = plane["axis_irrad"] / max_i if max_i > 0 else None
            vals["bessel_wave_eff_len_mm"], notes = _peak_interval(plane_records, plane_records.index(best))

        # Evaluate secondary wavelengths at each wavelength's real-space center (or common overlap center)
        start_by_w = geo_wave_aux.get("start_by_w") or {}
        end_by_w = geo_wave_aux.get("end_by_w") or {}
        cone_by_w = geo_wave_aux.get("cone_by_w") or {}
        for w_idx, w in enumerate(waves):
            if abs(w - p_wave) < 1e-6:
                continue
            ws, we = start_by_w.get(w), end_by_w.get(w)
            if ws is not None and we is not None:
                z_lo_w = max(0.05, min(ws, we))
                z_hi_w = max(ws, we)
                z_eval = 0.5 * (z_lo_w + z_hi_w) if z_hi_w > z_lo_w else max(0.05, best_z_primary or z_mid_fallback)
            else:
                z_eval = max(0.05, best_z_primary or z_mid_fallback)
            th_w = cone_by_w.get(w) or theta_p
            rec_w, ev_w = self._eval_single_psf_plane(
                ctx, z_eval, w_idx + 1, w, th_w, f"bessel_wave_w{w_idx}"
            )
            if ev_w:
                ev_ids.append(ev_w)
            if rec_w is not None:
                fwhm_by_w[w] = rec_w["fwhm_um"]
                side_by_w[w] = rec_w["sidelobe_ratio"]
                core_by_w[w] = rec_w["core_energy_frac"]
                r1_by_w[w] = rec_w["r1pct_um"]

        first_rec = valid_planes[0] if valid_planes else {}
        used_sampling = _pupil_sampling(ctx)
        guard = analyze_axicon_huygens_guard(
            ctx.spec, pupil_sampling=used_sampling, image_sampling=64,
            image_delta_um=first_rec.get("delta_um", 0.0), wave_index=p_idx + 1,
        )
        undersampled = used_sampling < guard["min_pupil_sampling"] or guard["exceeds_256"]
        base_meta = {
            "wave_um": p_wave,
            "primary_wave_nm": round(p_wave * 1000.0, 1),
            "fixed_delta_um": first_rec.get("delta_um"),
            "pixels": 64,
            "core_window_um": first_rec.get("core_window_um"),
            "r0_theory_um": first_rec.get("r0_theory_um"),
            "z_planes": plane_records,
            "core_energy_scope": "within_window",
            "pupil_sampling": used_sampling,
            "opd_cycles": guard["opd_cycles"],
            "min_pupil_sampling": guard["min_pupil_sampling"],
            "undersampled": undersampled,
            "sampling_warnings": guard["warnings"],
            "eff_len_truncated": bool(notes),
            "eff_len_boundary_note": "；".join(notes),
            "boundary_note": "固定步长原生相对轴上光强，不按各窗通量归一；主瓣能量仅为窗内占比。有效长度取峰值连通区（半峰强度、峰值面宽度的 1.25 倍），缺测截断。其他波长取各自中心面；非 POP。",
        }

        if undersampled:
            base_meta["caveat"] = "瞳面采样未满足 Nyquist 要求，波动指标可能混叠。"

        per_metric_qualifiers: dict[str, dict[str, Any]] = {
            "bessel_wave_fwhm_um": {
                **base_meta,
                "per_wavelength": _format_per_wave_list(waves, p_wave, fwhm_by_w, digits=3),
            },
            "bessel_wave_sidelobe_ratio": {
                **base_meta,
                "per_wavelength": _format_per_wave_list(waves, p_wave, side_by_w, digits=4),
            },
            "bessel_wave_core_energy_frac": {
                **base_meta,
                "per_wavelength": _format_per_wave_list(waves, p_wave, core_by_w, digits=4),
            },
            "bessel_wave_eff_len_mm": dict(base_meta),
            "bessel_legacy_r1pct_um": {
                **base_meta,
                "per_wavelength": _format_per_wave_list(waves, p_wave, r1_by_w, digits=3),
            },
        }
        return vals, per_metric_qualifiers, sorted(set(ev_ids))

    def compute(self, ctx: MetricContext, metric_ids: list[str] | None = None) -> list[MetricResult]:
        spec_map = {s.id: s for s in self.specs()}
        wanted = [m for m in (metric_ids or list(spec_map.keys())) if m in spec_map]

        results: list[MetricResult] = []
        geo_ids = [m for m in wanted if spec_map[m].layer == "geometric"]
        wave_ids = [m for m in wanted if spec_map[m].layer == "wave"]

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
        geo_qual_map: dict[str, dict[str, Any]] = {}
        geo_wave_aux: dict[str, Any] = {}
        geo_ev: list[str] = []
        if applicable_geo or applicable_wave:
            geo_vals, geo_qual_map, geo_wave_aux, geo_ev = self._compute_geometric(ctx)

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
                    qualifiers=geo_qual_map.get(mid, {}),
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
                wave_vals, wave_qual_map, wave_ev = self._compute_wave_layer(ctx, geo_vals, geo_wave_aux)
                for mid in applicable_wave:
                    ms = spec_map[mid]
                    v = wave_vals.get(mid)
                    results.append(
                        MetricResult(
                            metric_id=mid, version=ms.version, pack=self.pack_id, name=ms.name,
                            value=round(v, 6) if v is not None else None,
                            unit=ms.unit,
                            status="ok" if v is not None else "failed",
                            reason="" if v is not None else "多面惠更斯积分未得到有效主瓣（缺测不填零）",
                            qualifiers=wave_qual_map.get(mid, {}),
                            evidence_ids=wave_ev,
                            is_legacy=ms.is_legacy,
                            caveat=(
                                f"{ms.caveat}；{wave_qual_map[mid]['caveat']}"
                                if (ms.caveat and wave_qual_map[mid].get("caveat"))
                                else (ms.caveat or wave_qual_map[mid].get("caveat", ""))
                            ),
                        )
                    )
        return results
