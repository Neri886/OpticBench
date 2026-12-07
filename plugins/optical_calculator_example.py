"""Example External Python Plugin for OpticBench Harness.

Provides fast analytical optical formulas (Airy disk, Gaussian beam waist / Rayleigh range,
and axicon Bessel beam DOF / central-lobe FWHM) as a native LLM tool.
"""

from __future__ import annotations

import math
from typing import Any

PLUGIN_META = {
    "id": "optical-formulas-example",
    "name": "光学解析速算插件（示例）",
    "version": "1.0.0",
    "author": "OpticBench SDK",
    "description": "提供高斯光束束腰/瑞利长度、艾里斑衍射极限与轴锥镜贝塞尔焦深理论公式速算，演示外部 Python 插件写法。",
}


def register(ctx: Any) -> None:
    def _calc_optical_formula(args: dict[str, Any], _run_ctx: Any) -> dict[str, Any]:
        mode = str(args.get("mode") or "diffraction_limit").strip().lower()
        wl_nm = float(args.get("wavelength_nm") or 532.0)
        wl_mm = wl_nm * 1e-6

        if mode == "diffraction_limit":
            efl_mm = float(args.get("efl_mm") or 100.0)
            epd_mm = float(args.get("epd_mm") or 12.7)
            if epd_mm <= 0 or efl_mm <= 0:
                return {"ok": False, "error": "焦距与入瞳直径必须为正数。"}
            fno = efl_mm / epd_mm
            na = 1.0 / (2.0 * fno)
            airy_radius_um = 1.22 * wl_mm * fno * 1000.0
            dof_um = 2.0 * wl_mm * (fno ** 2) * 1000.0
            return {
                "ok": True,
                "mode": mode,
                "f_number": round(fno, 3),
                "na_approx": round(na, 4),
                "airy_radius_um": round(airy_radius_um, 3),
                "diffraction_dof_um": round(dof_um, 3),
            }

        if mode == "gaussian_focus":
            efl_mm = float(args.get("efl_mm") or 100.0)
            beam_d_mm = float(args.get("beam_diameter_mm") or 5.0)
            m2 = float(args.get("m2") or 1.0)
            if beam_d_mm <= 0 or efl_mm <= 0:
                return {"ok": False, "error": "焦距与入射光束直径必须为正数。"}
            # Focused 1/e^2 waist radius w0 = M^2 * lambda * f / (pi * w_in)
            w_in_mm = beam_d_mm / 2.0
            w0_mm = m2 * wl_mm * efl_mm / (math.pi * w_in_mm)
            zr_mm = math.pi * (w0_mm ** 2) / (m2 * wl_mm)
            return {
                "ok": True,
                "mode": mode,
                "waist_radius_um": round(w0_mm * 1000.0, 3),
                "waist_diameter_um": round(w0_mm * 2000.0, 3),
                "rayleigh_range_mm": round(zr_mm, 4),
                "confocal_parameter_mm": round(2.0 * zr_mm, 4),
            }

        if mode == "axicon_bessel":
            alpha_deg = float(args.get("base_angle_deg") or 2.0)
            n_glass = float(args.get("refractive_index") or 1.519)
            beam_r_mm = float(args.get("beam_diameter_mm") or 10.0) / 2.0
            alpha_rad = math.radians(alpha_deg)
            # Snell small-angle approximation for deflection half-angle beta = (n - 1) * alpha
            beta_rad = math.asin(min(0.999, n_glass * math.sin(alpha_rad))) - alpha_rad
            if beta_rad <= 0:
                return {"ok": False, "error": "底角或折射率不合法。"}
            z_max_mm = beam_r_mm / math.tan(beta_rad)
            # First zero of J0(k r sin(beta)) is 2.4048; FWHM of J0^2 is ~ 2.253 / (k sin(beta))
            k_sin = (2.0 * math.pi / wl_mm) * math.sin(beta_rad)
            r0_um = (2.4048 / k_sin) * 1000.0
            fwhm_um = (2.253 / k_sin) * 1000.0
            return {
                "ok": True,
                "mode": mode,
                "deflection_half_angle_deg": round(math.degrees(beta_rad), 4),
                "theoretical_dof_mm": round(z_max_mm, 3),
                "central_lobe_first_zero_radius_um": round(r0_um, 3),
                "central_lobe_fwhm_um": round(fwhm_um, 3),
            }

        return {"ok": False, "error": f"不支持的计算模式: {mode}"}

    ctx.register_tool(
        name="optical_formula_calc",
        label="光学解析速算",
        category="外部插件",
        description="快速解析计算：1) diffraction_limit（艾里斑与衍射焦深）；2) gaussian_focus（高斯聚焦束腰与瑞利长度）；3) axicon_bessel（轴锥镜贝塞尔理论主瓣宽度与焦深）。",
        parameters={
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["diffraction_limit", "gaussian_focus", "axicon_bessel"],
                    "description": "计算公式类型",
                },
                "wavelength_nm": {"type": "number", "description": "波长 (nm)，默认 532"},
                "efl_mm": {"type": "number", "description": "有效焦距 (mm)"},
                "epd_mm": {"type": "number", "description": "入瞳直径 (mm)"},
                "beam_diameter_mm": {"type": "number", "description": "入射光束 1/e² 直径 (mm)"},
                "m2": {"type": "number", "description": "光束质量因子 M²，默认 1.0"},
                "base_angle_deg": {"type": "number", "description": "轴锥镜底角 (°)"},
                "refractive_index": {"type": "number", "description": "锥镜玻璃折射率，默认 1.519"},
            },
            "required": ["mode"],
        },
        handler=_calc_optical_formula,
    )
