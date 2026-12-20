"""Camera-plane beam diagnostics. Distances are in image pixels until calibrated."""
from __future__ import annotations

import io
import math
from typing import Any

import numpy as np


def _decode(data, filename):
    prefix = data[:256]
    if filename.lower().endswith((".csv", ".tsv")) or (
            not filename and b"\0" not in prefix and (b"," in prefix or b"\t" in prefix)):
        text = data.decode("utf-8-sig")
        a = np.loadtxt(io.StringIO(text), delimiter="\t" if "\t" in text else ",")
    else:
        try:
            from PIL import Image
        except ImportError as exc:
            raise ValueError("图像解码需要 Pillow；也可上传 CSV/TSV 强度矩阵") from exc
        try:
            with Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "WEBP", "BMP", "TIFF")) as image:
                if image.width * image.height > 16_777_216 or max(image.size) > 16384:
                    raise ValueError("图像过大，请裁剪光斑区域")
                if image.mode not in ("I", "F", "L") and not image.mode.startswith("I;16"):
                    image = image.convert("RGB").convert("F")
                a = np.array(image, dtype=np.float64)
        except (OSError, Image.DecompressionBombError) as exc:
            raise ValueError("无法解码光斑图像") from exc
    if a.ndim != 2 or min(a.shape) < 2 or max(a.shape) > 16384 or not np.isfinite(a).all():
        raise ValueError("需要有限数值的二维强度矩阵（至少 2 × 2）")
    return a


def _moments(a):
    # Exclude faint wings and the first ideal J0² sidelobe from the core fit.
    core = np.where(a >= 0.2, a, 0.0)
    x, y = np.arange(a.shape[1], dtype=float), np.arange(a.shape[0], dtype=float)
    wx, wy = core.sum(axis=0), core.sum(axis=1)
    mass = wx.sum()
    cx, cy = x @ wx / mass, y @ wy / mass
    x -= cx
    y -= cy
    xy = y @ (core @ x)
    cov = np.array([[(x*x) @ wx, xy], [xy, (y*y) @ wy]]) / mass
    values, axes = np.linalg.eigh(cov)
    minor, major = np.sqrt(np.maximum(values, 0))
    angle = math.degrees(math.atan2(axes[1, 1], axes[0, 1])) % 180
    return float(cx), float(cy), dict(sigma_major_px=float(major), sigma_minor_px=float(minor),
        ellipticity=float(1 - minor / major) if major else 0.0, orientation_deg=angle)


def _radial(a, cx, cy):
    # Accumulate actual mean sample radii, not nominal bin edges. Work in strips
    # to avoid allocating several full-resolution coordinate images.
    height, width = a.shape
    size = math.ceil(math.hypot(height, width)) + 1
    count, radii, energy = np.zeros((3, size))
    x = np.arange(width) - cx
    odd = total = 0.0
    u = cx - x
    col = u.astype(int).clip(0, width - 2)
    fx = u - col
    for start in range(0, height, 128):
        part = a[start:start + 128]
        y = np.arange(start, start + len(part)) - cy
        radius = np.hypot(x, y[:, None]).ravel()
        bins = np.rint(radius).astype(int)
        count += np.bincount(bins, minlength=size)
        radii += np.bincount(bins, radius, minlength=size)
        energy += np.bincount(bins, part.ravel(), minlength=size)
        # Bilinear samples at the diametrically opposite points; ignore missing pairs.
        v = cy - y
        row = v.astype(int).clip(0, height - 2)[:, None]
        fy = v[:, None] - row
        opposite = ((1 - fy) * ((1 - fx) * a[row, col] + fx * a[row, col + 1])
                    + fy * ((1 - fx) * a[row + 1, col] + fx * a[row + 1, col + 1]))
        valid = ((u >= 0) & (u <= width - 1)) & ((v >= 0) & (v <= height - 1))[:, None]
        odd += np.abs(part - opposite).sum(where=valid)
        total += (part + opposite).sum(where=valid)
    keep = count > 0
    return radii[keep] / count[keep], energy[keep] / count[keep], energy[keep], float(odd / total) if total else None


def _lobes(r, intensity):
    peak = int(intensity.argmax())
    hollow = peak >= 2 and intensity[0] < 0.5 * intensity[peak] and intensity[peak] > 0.25
    if hollow or intensity[0] < 0.5 * intensity[peak]:
        return bool(hollow), None, None, None
    below = np.flatnonzero(intensity < 0.5 * intensity[0])
    if not below.size:
        return False, None, None, None
    i = int(below[0])
    half = np.interp(0.5 * intensity[0], intensity[i-1:i+1][::-1], r[i-1:i+1][::-1])
    # Only accept a dark minimum followed by a resolved rise, not a Gaussian tail.
    low = i
    for j in range(i + 1, len(r)):
        if intensity[j] < intensity[low]:
            low = j
        if intensity[low] < 0.25 and intensity[j] > intensity[low] + 0.01:
            for k in range(j, len(r) - 1):
                if intensity[k + 1] <= intensity[k]:
                    return False, float(2 * half), float(r[low]), float(intensity[k])
            break
    return False, float(2 * half), None, 0.0


def analyze_beam_image(data: bytes, *, filename: str = "", pixel_size_um: float | None = None,
                       background_percentile: float = 10.0) -> dict[str, Any]:
    if pixel_size_um is not None and not 0 < pixel_size_um < math.inf:
        raise ValueError("像素标定必须为正有限数")
    if not 0 <= background_percentile < 100:
        raise ValueError("背景百分位须在 [0, 100) 内")
    a = _decode(data, filename)
    background = float(np.percentile(a, background_percentile))
    a -= background
    np.maximum(a, 0, out=a)
    peak = float(a.max())
    if not math.isfinite(peak) or peak <= 0:
        raise ValueError("扣除背景后无有效光斑")
    a /= peak
    py, px = map(int, np.unravel_index(a.argmax(), a.shape))
    cx, cy, shape = _moments(a)
    r, intensity, energy, asymmetry = _radial(a, cx, cy)
    hollow, width, dark, side = _lobes(r, intensity)
    fraction = None if width is None else (float(energy[r <= dark].sum() / energy.sum()) if dark else 1.0)

    def um(value):
        return value * pixel_size_um if value is not None and pixel_size_um is not None else None

    def section(line):
        samples = np.linspace(0, len(line) - 1, min(79, len(line)), dtype=int)
        indices = np.unique(np.append(samples, line.argmax()))
        return [dict(position_px=int(i), norm_intensity=float(line[i])) for i in indices]

    # Preserve the resolved inner lobes even on a large sensor.
    radial = np.arange(len(r))
    if len(r) > 80:
        radial = np.r_[radial[:32], np.linspace(32, len(r) - 1, 48, dtype=int)]

    return dict(width_px=a.shape[1], height_px=a.shape[0], pixel_size_um=pixel_size_um,
        background=background, peak_intensity=peak, peak_px=[px, py], centroid_px=[cx, cy],
        peak_to_centroid_offset_px=math.hypot(px - cx, py - cy), **shape,
        main_lobe_fwhm_px=width, main_lobe_fwhm_um=um(width),
        first_dark_ring_px=dark, first_dark_ring_um=um(dark), first_sidelobe_ratio=side,
        main_lobe_energy_fraction=fraction, sidelobe_energy_fraction=None if fraction is None else 1 - fraction,
        is_hollow_ring=hollow, asymmetry_index=asymmetry,
        radial_profile=[dict(r_px=float(r[i]), r_um=um(float(r[i])), norm_intensity=float(intensity[i]))
                        for i in radial],
        horizontal_profile=section(a[round(cy)]), vertical_profile=section(a[:, round(cx)]))


def _simulation(sim):
    axial = sim.get("axial_summary") or {}
    index = axial.get("best_plane_index", sim.get("best_plane_index", 0))
    planes = sim.get("planes") or []
    plane = planes[index] if isinstance(index, int) and 0 <= index < len(planes) else {}
    fields = {**sim, **(sim.get("summary") or {}), **axial, **(sim.get("profile") or {}),
              **plane, **(plane.get("profile") or {})}

    def first(*keys):
        return next((fields[k] for k in keys if fields.get(k) is not None), None)

    return dict(main_lobe_fwhm_um=first("main_lobe_fwhm_radial_um", "main_lobe_fwhm_um",
                "best_main_lobe_fwhm_um", "fwhm_um", "fwhm_x_um", "min_fwhm_um"),
                first_sidelobe_ratio=first("first_sidelobe_ratio", "best_first_sidelobe_ratio",
                                           "sidelobe_ratio", "mean_sidelobe_ratio"),
                is_hollow_ring=first("is_hollow_ring"), ellipticity=first("ellipticity"),
                asymmetry_index=first("asymmetry_index"))


def compare_lab_vs_sim(lab_result: dict, sim_huygens: dict | None = None,
                       sim_pop: dict | None = None) -> dict[str, Any]:
    comparisons = {}
    broad = ringing = False
    for engine, result in (("huygens", sim_huygens), ("pop", sim_pop)):
        if not result:
            continue
        differences = comparisons[engine] = {}
        for key, sim in _simulation(result).items():
            measured = lab_result.get(key)
            if measured is None or sim is None:
                continue
            delta = measured != sim if key == "is_hollow_ring" else measured - sim
            differences[key] = dict(lab=measured, sim=sim, delta=delta)
            broad |= key == "main_lobe_fwhm_um" and sim > 0 and measured > 1.2 * sim
            ringing |= key == "first_sidelobe_ratio" and delta > 0.05

    hypotheses = []

    def suggest(fault, reason, adjustment):
        hypotheses.append(dict(id=fault, reason=reason, suggestion=adjustment))

    hollow = lab_result.get("is_hollow_ring")
    strong = ringing or (lab_result.get("first_sidelobe_ratio") or 0) > 0.23
    if broad or hollow:
        suggest("defocus", "主瓣偏宽或中心凹陷，探测面可能偏离目标面。", "沿 Z 正反扫相机，记录中心亮度与半高全宽，核对目标 WD。")
    if (lab_result.get("asymmetry_index") or 0) > 0.10:
        suggest("coma_tilt_decenter", "对径强度不匹配，可能存在离轴彗差。", "用前后两光阑交替微调两反射镜，再逐片平移透镜检查拖尾。")
    if (lab_result.get("ellipticity") or 0) > 0.15:
        suggest("astigmatism", "亮核二阶矩长短轴差异大；椭圆入射也可能导致此现象。", "比较焦前后长轴是否互换，校正透镜倾角、夹持应力并检查入射束。")
    if strong or hollow:
        suggest("axicon_rounded_tip", "若有轴锥，圆钝尖端产生的球面波可能干涉锥面波。", "比较遮挡轴锥中心小区域前后的轴向振荡，核查尖端曲率。")
    if strong:
        suggest("aperture_clipping_ringing", "旁瓣增强可能来自有效孔径突变。", "逐级检查光阑与镜架口径，居中并逐步放大孔径，复测旁瓣。")
    if hollow or broad:
        suggest("bessel_4f_detuning", "若为轴锥中继，环区可能与目标贝塞尔区错位。", "核对两镜主平面间距 f₁+f₂ 和物像共轭，逐步调镜距并重扫 WD。")
    return dict(comparisons=comparisons, hypotheses=hypotheses)
