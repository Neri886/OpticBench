"""Transparent, inspectable & exportable calculation/extraction rules for every OpticBench metric.

Allows users (via the UI rule viewer & .py export) and the LLM Agent (via `inspect_metric_rules`)
to audit the exact mathematical definition, every physical/code symbol meaning & unit, underlying
engine data extraction path, wavelength handling, applicability gates, and fully annotated
executable Python reference implementation of any metric.
"""

from __future__ import annotations

import textwrap
from typing import TYPE_CHECKING, Any

from .base import MetricSpec

if TYPE_CHECKING:
    from .registry import MetricRegistry


def _sym(symbol: str, meaning: str, unit: str = "无量纲") -> dict[str, str]:
    """Helper to build a structured symbol definition entry."""
    return {"symbol": symbol, "meaning": meaning, "unit": unit}


# Canonical transparent Python rules for all 30 built-in metrics (17 general + 13 bessel_beam)
BUILTIN_METRIC_RULES: dict[str, dict[str, Any]] = {
    # ---------------- General Imaging Metrics (17) ----------------
    "effl_mm": {
        "formula": "主波长：paraxial['EFFL']；分波长近轴直算：EFFL(λ) = -y_in / tan(θ'_out) = -y_in × (N / M)（py=0.001 近轴光线，无穷远物距）",
        "data_source": "LensBench `paraxial` (EFFL) + 分波长近轴光线 `ray(hx=0, hy=0, px=0, py=0.001, wave=λ)`",
        "wavelength_policy": "主值取主波长 EFFL；多波长系统同步按各波长近轴光线分别计算 EFFL(λ) 展示分项。",
        "applicability": "仅适用于单焦点、非无焦、非轴锥面系统。",
        "symbols": [
            _sym("paraxial_data['EFFL']", "光学引擎直接给出的主波长近轴有效焦距", "mm"),
            _sym("epd_mm", "系统入瞳直径（Entrance Pupil Diameter）", "mm"),
            _sym("py = 0.001", "归一化光瞳子午坐标（0.1% 孔径处的近轴边缘光线，避免大孔径球差）", "无量纲 [-1, 1]"),
            _sym("y_in", "近轴光线在入瞳处的入射高度，y_in = py × (epd_mm / 2)", "mm"),
            _sym("M, N", "光线经最后一个光学面折射出射后的方向余弦（M 为 y 方向分量，N 为光轴 z 方向分量，tan θ'_out = M / N）", "无量纲"),
            _sym("wave_um / primary_wave_um", "当前计算的波长 / 系统设定的主波长", "µm"),
            _sym("per_wave", "以波长(µm)为键、对应近轴有效焦距 EFFL(λ) 为值的字典", "mm"),
        ],
        "python_code": textwrap.dedent("""\
            def calc_effl_mm(
                paraxial_data: dict,               # 引擎近轴基点结果字典，含 "EFFL" 等字段
                per_wave_rays: dict[float, dict],  # 各波长追迹 py=0.001 近轴光线的末面出射数据 {波长_um: {"M": ..., "N": ...}}
                epd_mm: float,                     # 系统入瞳直径 EPD (mm)
                primary_wave_um: float,            # 主波长 (µm)
            ) -> dict:
                \"\"\"计算主波长及各分波长的近轴有效焦距 EFFL (mm)。

                符号约定：
                  - y_in > 0 表示光轴上方入射；会聚系统出射光线向光轴倾斜，故 M < 0、N > 0，
                    从而 EFFL = -y_in * (N / M) > 0（正焦距）。
                \"\"\"
                # primary_val: 主波长有效焦距 (mm)，直接取光学引擎近轴模块结果
                primary_val = float(paraxial_data["EFFL"])
                # y_in: py=0.001 近轴光线在入瞳面上的真实入射高度 (mm)
                y_in = 0.001 * (epd_mm / 2.0)

                per_wave = {}  # 存放各波长 EFFL(λ) (mm)
                for wave_um, exit_row in per_wave_rays.items():
                    if abs(wave_um - primary_wave_um) < 1e-6:
                        # 主波长直接复用引擎近轴 EFFL，保证口径完全一致
                        per_wave[wave_um] = primary_val
                    else:
                        M = float(exit_row["M"])  # 出射光线 y 方向方向余弦
                        N = float(exit_row["N"])  # 出射光线 z 方向(光轴)方向余弦
                        # 由近轴几何关系 tan(θ'_out) = M / N，得 EFFL(λ) = -y_in / tan(θ'_out)
                        per_wave[wave_um] = (-y_in * N / M) if abs(M) > 1e-11 else None
                return {"value": primary_val, "per_wavelength": per_wave}
        """),
    },
    "bfl_mm": {
        "formula": "主波长：paraxial['BFL']；分波长近轴直算：BFL(λ) = (z_exit - y_exit × N / M) - z_last_vertex（py=0.001 近轴光线）",
        "data_source": "LensBench `paraxial` (BFL) + 分波长近轴光线 `ray(py=0.001, wave=λ)`",
        "wavelength_policy": "主值取主波长 BFL；多波长系统同步输出每个波长各自的近轴后截距 BFL(λ)。",
        "applicability": "仅适用于单焦点、非无焦、非轴锥面系统。",
        "symbols": [
            _sym("paraxial_data['BFL']", "光学引擎直接给出的主波长近轴后截距（末光学面顶点至近轴焦点）", "mm"),
            _sym("y, z", "py=0.001 近轴光线在最后一个光学面出射点处的全局子午高度 y 与轴向坐标 z", "mm"),
            _sym("M, N", "近轴光线离开最后一个光学面后的方向余弦（y 向分量 M、z 向分量 N）", "无量纲"),
            _sym("z_focus_global", "出射光线直线外推与光轴 (y=0) 的交点全局 z 坐标，z_focus = z - y × (N / M)", "mm"),
            _sym("z_last_vertex", "最后一个光学面顶点在全局坐标系中的 z 坐标（由 py=0 轴上光线锚定）", "mm"),
            _sym("wave_um / primary_wave_um", "当前计算波长 / 主波长", "µm"),
        ],
        "python_code": textwrap.dedent("""\
            def calc_bfl_mm(
                paraxial_data: dict,               # 引擎近轴基点结果字典，含 "BFL" 字段
                per_wave_rays: dict[float, dict],  # 各波长 py=0.001 近轴光线的末面出射行 {"y","z","M","N"}
                z_last_vertex: float,              # 最后一个光学面顶点的全局轴向坐标 z (mm)
                primary_wave_um: float,            # 主波长 (µm)
            ) -> dict:
                \"\"\"计算主波长及各分波长的近轴后截距 BFL (mm)。

                正负号约定：BFL > 0 表示近轴焦点位于末光学面顶点右侧（像方实焦点）；
                BFL < 0 表示焦点位于末面顶点左侧（虚焦点）。
                \"\"\"
                primary_val = float(paraxial_data["BFL"])  # 主波长后截距 (mm)
                per_wave = {}  # 存放各波长 BFL(λ) (mm)
                for wave_um, exit_row in per_wave_rays.items():
                    if abs(wave_um - primary_wave_um) < 1e-6:
                        per_wave[wave_um] = primary_val
                    else:
                        y = float(exit_row["y"])  # 末面出射点子午高度 (mm)
                        z = float(exit_row["z"])  # 末面出射点全局轴向坐标 (mm)
                        M = float(exit_row["M"])  # 出射光线 y 方向余弦
                        N = float(exit_row["N"])  # 出射光线 z 方向余弦
                        # 直线方程 y(t)=y+M*t=0 => t=-y/M => z_focus_global = z - y*(N/M)
                        z_focus_global = (z - y * N / M) if abs(M) > 1e-11 else None
                        # 减去末面顶点全局坐标，得到相对末面顶点的后截距 BFL(λ)
                        per_wave[wave_um] = (z_focus_global - z_last_vertex) if z_focus_global is not None else None
                return {"value": primary_val, "per_wavelength": per_wave}
        """),
    },
    "totr_mm": {
        "formula": "TOTR = Σ thickness(surface_1 .. surface_N)（第 1 面顶点到像面的几何轴向总长）",
        "data_source": "LensBench `paraxial` (TOTR)",
        "wavelength_policy": "纯机械/几何轴向总长，与波长无关。",
        "applicability": "适用于全部序列光路系统。",
        "symbols": [
            _sym("paraxial_data['TOTR']", "从第 1 个光学面顶点累加到像面(Image)的几何轴向总厚度", "mm"),
            _sym("thickness(surface_i)", "第 i 个光学面到第 i+1 个光学面之间的轴向间距（玻璃厚度或空气间隔）", "mm"),
        ],
        "python_code": textwrap.dedent("""\
            def calc_totr_mm(
                paraxial_data: dict,  # 引擎近轴结果字典，含 "TOTR" 字段
            ) -> float:
                \"\"\"读取系统几何总长 TOTR (mm)：第 1 光学面顶点至像面的轴向距离之和（与波长无关）。\"\"\"
                return float(paraxial_data["TOTR"])
        """),
    },
    "rms_spot_um": {
        "formula": "RMS = sqrt( (1/N) × Σ [(x_i - x_ref)² + (y_i - y_ref)²] )，单波长读 spot['rms'][field][wave]，复色总值读 spot['poly_rms'][field]",
        "data_source": "LensBench `spot` -> `poly_rms[field_idx]`（复色主值）及 `rms[field_idx][wave_idx]`（分波长矩阵）",
        "wavelength_policy": "主值显示当前视场复色 RMS（或单波长 RMS）；多波长时自动展示各单波长 RMS(λ)。",
        "applicability": "适用于全部序列光路系统。",
        "symbols": [
            _sym("(x_i, y_i)", "第 i 条采样光线落在像面上的实际横向坐标", "µm"),
            _sym("(x_ref, y_ref)", "参考中心点坐标（质心 Centroid 或主光线 Chief Ray 落点）", "µm"),
            _sym("N", "当前视场通过光瞳且未渐晕的有效追迹光线总数", "条"),
            _sym("field_idx", "当前评估视场的 0 起始索引（如 0 表示第一个视场）", "索引"),
            _sym("w_idx / waves_um", "波长 0 起始索引 / 系统配置的工作波长列表", "索引 / µm"),
            _sym("poly_rms[field_idx]", "该视场下全部工作波长合并统计的复色点列图均方根半径", "µm"),
            _sym("rms[field_idx][w_idx]", "该视场、第 w_idx 个单波长的点列图均方根半径", "µm"),
        ],
        "python_code": textwrap.dedent("""\
            def calc_rms_spot_um(
                spot_data: dict,        # 引擎 spot 工具返回字典，含 "poly_rms" 与二维矩阵 "rms"
                field_idx: int,         # 目标视场索引（0 表示第 1 视场）
                waves_um: list[float],  # 系统配置的所有工作波长列表 (µm)
            ) -> dict:
                \"\"\"提取指定视场的复色及各单波长 RMS 弥散斑半径 (µm)。\"\"\"
                # poly_val: 当前视场全部波长合在一起计算的复色 RMS 弥散斑半径 (µm)
                poly_val = float(spot_data["poly_rms"][field_idx])
                # rms_matrix: 二维数组，行对应视场 field_idx，列对应波长 w_idx
                rms_matrix = spot_data.get("rms") or []
                per_wave = {}  # 存放各单波长 RMS(λ) (µm)
                if field_idx < len(rms_matrix) and isinstance(rms_matrix[field_idx], list):
                    for w_idx, w_um in enumerate(waves_um):
                        if w_idx < len(rms_matrix[field_idx]):
                            per_wave[w_um] = float(rms_matrix[field_idx][w_idx])
                return {"value": poly_val, "per_wavelength": per_wave}
        """),
    },
    "geo_spot_um": {
        "formula": "GEO = max_i sqrt( (x_i - x_ref)² + (y_i - y_ref)² )，单波长读 spot['geo'][field][wave]，复色读 spot['poly_geo'][field]",
        "data_source": "LensBench `spot` -> `poly_geo[field_idx]` 及 `geo[field_idx][wave_idx]`",
        "wavelength_policy": "主值显示复色最大几何半径；多波长时同步输出各单波长 GEO(λ)。",
        "applicability": "适用于全部序列光路系统。",
        "symbols": [
            _sym("(x_i, y_i)", "第 i 条采样光线落在像面上的坐标", "µm"),
            _sym("(x_ref, y_ref)", "参考中心点坐标（质心或主光线落点）", "µm"),
            _sym("field_idx", "当前评估视场的 0 起始索引", "索引"),
            _sym("poly_geo[field_idx]", "复色最大几何弥散斑半径（距参考中心最远光线的距离）", "µm"),
            _sym("geo[field_idx][w_idx]", "单波长 w_idx 下的最大几何弥散斑半径", "µm"),
            _sym("waves_um", "系统配置的工作波长列表", "µm"),
        ],
        "python_code": textwrap.dedent("""\
            def calc_geo_spot_um(
                spot_data: dict,        # 引擎 spot 工具返回字典，含 "poly_geo" 与二维矩阵 "geo"
                field_idx: int,         # 目标视场索引（0 起始）
                waves_um: list[float],  # 系统配置的工作波长列表 (µm)
            ) -> dict:
                \"\"\"提取指定视场的复色及各单波长 GEO 最大几何弥散斑半径 (µm)。\"\"\"
                # poly_val: 复色最外围光线距参考中心的最大半径 (µm)
                poly_val = float(spot_data["poly_geo"][field_idx])
                # geo_matrix: 二维数组 [视场索引][波长索引]
                geo_matrix = spot_data.get("geo") or []
                per_wave = {}  # 存放各单波长 GEO(λ) (µm)
                if field_idx < len(geo_matrix) and isinstance(geo_matrix[field_idx], list):
                    for w_idx, w_um in enumerate(waves_um):
                        if w_idx < len(geo_matrix[field_idx]):
                            per_wave[w_um] = float(geo_matrix[field_idx][w_idx])
                return {"value": poly_val, "per_wavelength": per_wave}
        """),
    },
    "strehl": {
        "formula": "Strehl(λ) = I_peak_actual(λ) / I_peak_diffraction_limited(λ)（FFT 点扩散函数 PSF 峰值比）",
        "data_source": "LensBench `psf(field=field_1, wave=w_idx+1, sampling=N)` -> `strehl`",
        "wavelength_policy": "主值取主波长 Strehl 比；多波长系统按每个波长分别调用 PSF 输出 Strehl(λ)。",
        "applicability": "仅适用于常规圆瞳成像系统；轴锥面环形角谱系统自动门控屏蔽。",
        "symbols": [
            _sym("I_peak_actual(λ)", "真实系统在波长 λ 下的衍射点扩散函数 (PSF) 中心最高光强", "相对光强"),
            _sym("I_peak_diffraction_limited(λ)", "同数值孔径无像差理想系统在波长 λ 下的衍射极限 PSF 峰值光强", "相对光强"),
            _sym("Strehl(λ)", "斯特列尔比（0~1，≥0.80 通常认为达到衍射极限，越接近 1 成像越理想）", "无量纲 [0, 1]"),
            _sym("psf_by_wave", "按波长键索引的引擎 PSF 返回结果字典 {波长_um: {...}}", "字典"),
            _sym("primary_wave_um", "主波长（用于确定卡片顶部主显示值）", "µm"),
        ],
        "python_code": textwrap.dedent("""\
            def calc_strehl(
                psf_by_wave: dict[float, dict],  # 各波长调用引擎 psf 工具返回的结果字典 {波长_um: {"strehl": ...}}
                primary_wave_um: float,          # 系统主波长 (µm)
            ) -> dict:
                \"\"\"提取主波长及各分波长的 FFT PSF 斯特列尔比 Strehl(λ)（范围 0~1，无量纲）。\"\"\"
                per_wave = {}  # 存放各波长 Strehl(λ)
                for w_um, d in psf_by_wave.items():
                    v = d.get("strehl")
                    per_wave[w_um] = float(v) if v is not None else None
                # 主值取主波长对应的 Strehl 比
                return {"value": per_wave.get(primary_wave_um), "per_wavelength": per_wave}
        """),
    },
    "wavefront_rms_waves": {
        "formula": "OPD_RMS(λ) = sqrt( mean( (OPD(x,y) - mean(OPD))² ) )，单位为对应波长 λ（网格回退仅去均值）",
        "data_source": "LensBench `wavefront(field=field_1, wave=w_idx+1, detail='full')` -> `rms` 或有效光瞳 OPD 网格",
        "wavelength_policy": "按每个波长分别计算真实出瞳波前 OPD RMS(λ)，主值取主波长。",
        "applicability": "适用于全部序列光路系统（使用真实光瞳 OPD，不用 Zernike 截断近似）。",
        "symbols": [
            _sym("OPD(x, y)", "出瞳归一化坐标 (x, y) 处的真实光程差（Optical Path Difference）", "波数 (λ)"),
            _sym("mean(OPD)", "有效光瞳内所有采样点光程差的均值（扣除常相位平移 Piston 项）", "波数 (λ)"),
            _sym("OPD_RMS(λ)", "波前光程差的均方根误差（Maréchal 判据：≤ 0.07 λ 接近衍射极限）", "波数 (λ)"),
            _sym("wf_by_wave", "按波长键索引的引擎 wavefront 返回结果字典 {波长_um: {'rms': ..., 'opd': 2D列表}}", "字典"),
            _sym("pts", "从二维 OPD 网格展平并过滤无效瞳外点(None/NaN)后得到的一维有效采样数组", "波数 (λ)"),
            _sym("primary_wave_um", "主波长", "µm"),
        ],
        "python_code": textwrap.dedent("""\
            import numpy as np

            def calc_wavefront_rms_waves(
                wf_by_wave: dict[float, dict],  # 各波长波前分析返回字典 {波长_um: {"rms": ..., "opd": [[...]]}}
                primary_wave_um: float,         # 系统主波长 (µm)
            ) -> dict:
                \"\"\"计算主波长及各分波长的出瞳波前光程差均方根 OPD RMS (单位：对应波长 λ)。\"\"\"
                per_wave = {}  # 存放各波长 OPD_RMS(λ) (波数 λ)
                for w_um, d in wf_by_wave.items():
                    if d.get("rms") is not None:
                        # 引擎已直接给出波前 RMS
                        per_wave[w_um] = float(d["rms"])
                    elif isinstance(d.get("opd"), list):
                        # 兜底：从二维出瞳 OPD 矩阵抽取全部有效数值点
                        pts = np.asarray([float(v) for row in d["opd"] for v in row if isinstance(v, (int, float))])
                        pts = pts - np.mean(pts)  # 扣除光瞳平均光程差（去 Piston 直流分量）
                        # 至少 9 个有效光瞳点才认为采样可靠
                        per_wave[w_um] = float(np.sqrt(np.mean(pts * pts))) if len(pts) >= 9 else None
                return {"value": per_wave.get(primary_wave_um), "per_wavelength": per_wave}
        """),
    },
    "wavefront_pv_waves": {
        "formula": "OPD_PV(λ) = max(OPD) - min(OPD)，单位为对应波长 λ（网格回退仅去均值）",
        "data_source": "LensBench `wavefront(field=field_1, wave=w_idx+1, detail='full')` -> `pv` 或有效光瞳 OPD 网格",
        "wavelength_policy": "按每个波长分别计算真实出瞳波前 OPD PV(λ)，主值取主波长。",
        "applicability": "适用于全部序列光路系统。",
        "symbols": [
            _sym("OPD(x, y)", "出瞳有效区域内各采样点的真实光程差", "波数 (λ)"),
            _sym("OPD_PV(λ)", "波前峰谷值 Peak-to-Valley（最高波峰与最低波谷之差；瑞利判据 ≤ 0.25 λ）", "波数 (λ)"),
            _sym("wf_by_wave", "各波长波前分析返回字典 {波长_um: {'pv': ..., 'opd': 2D列表}}", "字典"),
            _sym("pts", "二维出瞳网格中有效光瞳点的光程差一维数组", "波数 (λ)"),
            _sym("primary_wave_um", "主波长", "µm"),
        ],
        "python_code": textwrap.dedent("""\
            import numpy as np

            def calc_wavefront_pv_waves(
                wf_by_wave: dict[float, dict],  # 各波长波前分析返回字典 {波长_um: {"pv": ..., "opd": [[...]]}}
                primary_wave_um: float,         # 系统主波长 (µm)
            ) -> dict:
                \"\"\"计算主波长及各分波长的出瞳波前峰谷值 OPD PV (单位：对应波长 λ)。\"\"\"
                per_wave = {}  # 存放各波长 OPD_PV(λ) (波数 λ)
                for w_um, d in wf_by_wave.items():
                    if d.get("pv") is not None:
                        per_wave[w_um] = float(d["pv"])
                    elif isinstance(d.get("opd"), list):
                        # 兜底：从有效光瞳采样点直接求 max - min
                        pts = np.asarray([float(v) for row in d["opd"] for v in row if isinstance(v, (int, float))])
                        per_wave[w_um] = float(np.max(pts) - np.min(pts)) if len(pts) >= 9 else None
                return {"value": per_wave.get(primary_wave_um), "per_wavelength": per_wave}
        """),
    },
    "mtf_t": {
        "formula": "MTF_T(f, λ) = |OTF_tangential(f, λ)| / |OTF(0, λ)|，在指定空间频率 f (lp/mm) 处取表或线性插值",
        "data_source": "LensBench `mtf(freqs=[f], wave=w_idx+1)` -> `table[field]['tan']` 或 `np.interp(f, freq, fields[field]['tan'])`",
        "wavelength_policy": "主值取复色（或单波长）MTF_T；多波长系统按各单波长分别调用输出 MTF_T(λ)。",
        "applicability": "适用于全部序列光路系统。",
        "symbols": [
            _sym("f / freq_lpmm", "用户设定的目标空间频率（每毫米线对数）", "lp/mm"),
            _sym("OTF_tangential(f, λ)", "子午方向（包含光轴与视场点的平面内）光学传递函数", "复数，无量纲"),
            _sym("MTF_T(f, λ)", "子午调制传递函数（对比度传递率，0 表示完全不可分辨，1 表示无衰减）", "无量纲 [0, 1]"),
            _sym("field_idx", "目标视场索引（0 起始）", "索引"),
            _sym("direction = 'tan'", "采样方向标识：'tan' 表示子午方向，'sag' 表示弧矢方向", "枚举字符串"),
            _sym("tbl / freqs / vals", "引擎返回的指定频率表 / 完整频率坐标轴数组 / 对应 MTF 曲线数值数组", "字典/列表"),
        ],
        "python_code": textwrap.dedent("""\
            import numpy as np

            def extract_mtf(
                mtf_data: dict,           # 引擎 mtf 工具返回字典（复色或指定单波长）
                field_idx: int,           # 目标视场索引（0 起始）
                freq_lpmm: float,         # 目标评估空间频率 (lp/mm)
                direction: str = "tan",   # 方向："tan"=子午方向，"sag"=弧矢方向
            ) -> float | None:
                \"\"\"从引擎 MTF 结果中提取指定视场、指定频率处的子午/弧矢对比度值 (0~1)。\"\"\"
                # 路径 1：若引擎按 freqs=[freq_lpmm] 返回了精确查表项 "table"，直接读取
                tbl = mtf_data.get("table")
                if isinstance(tbl, list) and field_idx < len(tbl):
                    v = tbl[field_idx].get(direction)
                    if isinstance(v, (int, float)):
                        return float(v)
                # 路径 2：否则从连续 MTF 曲线 (freqs, vals) 上线性插值得到 freq_lpmm 处的值
                freqs = mtf_data.get("freq") or []      # 横轴：空间频率数组 (lp/mm)
                fields = mtf_data.get("fields") or []   # 各视场曲线列表
                if freqs and field_idx < len(fields):
                    vals = fields[field_idx].get(direction) or []  # 纵轴：该视场对应方向的 MTF 值
                    if len(vals) == len(freqs):
                        return float(np.interp(freq_lpmm, freqs, vals))
                return None
        """),
    },
    "mtf_s": {
        "formula": "MTF_S(f, λ) = |OTF_sagittal(f, λ)| / |OTF(0, λ)|，在指定空间频率 f (lp/mm) 处取表或线性插值",
        "data_source": "LensBench `mtf(freqs=[f], wave=w_idx+1)` -> `table[field]['sag']` 或 `np.interp(f, freq, fields[field]['sag'])`",
        "wavelength_policy": "主值取复色（或单波长）MTF_S；多波长系统按各单波长分别调用输出 MTF_S(λ)。",
        "applicability": "适用于全部序列光路系统。",
        "symbols": [
            _sym("f / freq_lpmm", "用户设定的目标空间频率（每毫米线对数）", "lp/mm"),
            _sym("OTF_sagittal(f, λ)", "弧矢方向（垂直于子午平面）的光学传递函数", "复数，无量纲"),
            _sym("MTF_S(f, λ)", "弧矢调制传递函数（对比度传递率，0~1）", "无量纲 [0, 1]"),
            _sym("mtf_poly", "引擎返回的复色 MTF 结果字典", "字典"),
            _sym("mtf_by_wave", "按波长键索引的单波长 MTF 结果字典 {波长_um: {...}}", "字典"),
            _sym("field_idx", "目标视场索引（0 起始）", "索引"),
        ],
        "python_code": textwrap.dedent("""\
            def calc_mtf_s(
                mtf_poly: dict,                  # 复色 MTF 返回字典
                mtf_by_wave: dict[float, dict],  # 各单波长 MTF 返回字典 {波长_um: {...}}
                field_idx: int,                  # 目标视场索引（0 起始）
                freq_lpmm: float,                # 目标评估空间频率 (lp/mm)
            ) -> dict:
                \"\"\"复用 extract_mtf(..., direction='sag') 计算复色及各单波长弧矢 MTF (0~1)。\"\"\"
                return {
                    # value: 复色弧矢 MTF 主值
                    "value": extract_mtf(mtf_poly, field_idx, freq_lpmm, "sag"),
                    # per_wavelength: 各单波长弧矢 MTF_S(λ)
                    "per_wavelength": {
                        w_um: extract_mtf(d, field_idx, freq_lpmm, "sag")
                        for w_um, d in mtf_by_wave.items()
                    },
                }
        """),
    },
    "field_curvature_t_mm": {
        "formula": "FC_T(λ) = field_curvature['tan'][wave_idx][-1]（最大边缘视场子午焦面轴向偏移，mm）",
        "data_source": "LensBench `field_curvature` -> `tan[wave_idx][-1]`",
        "wavelength_policy": "直接从 `tan` 矩阵按波长索引读取全部工作波长各自的子午场曲，主值取主波长。",
        "applicability": "适用于全部序列光路系统。",
        "symbols": [
            _sym("fc_data['tan']", "二维矩阵 [波长索引][视场采样索引]，存放各波长各视场子午焦面相对近轴像面的轴向偏移", "mm"),
            _sym("tan_m[i][-1]", "第 i 个波长在最大边缘视场（数组末尾 -1 处）的子午场曲值", "mm"),
            _sym("waves_um", "系统工作波长列表", "µm"),
            _sym("primary_idx", "主波长在 waves_um 中的 0 起始索引", "索引"),
        ],
        "python_code": textwrap.dedent("""\
            def calc_field_curvature_t(
                fc_data: dict,          # 引擎 field_curvature 工具返回字典，含 "tan" 二维矩阵
                waves_um: list[float],  # 系统配置的工作波长列表 (µm)
                primary_idx: int,       # 主波长在 waves_um 中的索引（0 起始）
            ) -> dict:
                \"\"\"提取主波长及各分波长在最大边缘视场处的子午场曲 FC_T(λ) (mm)。\"\"\"
                tan_m = fc_data.get("tan") or []  # tan_m[波长索引][视场采样点索引] (mm)
                per_wave = {
                    w_um: float(tan_m[i][-1])     # [-1] 取最大边缘视场处的子午焦面轴向偏移量
                    for i, w_um in enumerate(waves_um)
                    if i < len(tan_m) and tan_m[i]
                }
                return {"value": per_wave.get(waves_um[primary_idx]), "per_wavelength": per_wave}
        """),
    },
    "field_curvature_s_mm": {
        "formula": "FC_S(λ) = field_curvature['sag'][wave_idx][-1]（最大边缘视场弧矢焦面轴向偏移，mm）",
        "data_source": "LensBench `field_curvature` -> `sag[wave_idx][-1]`",
        "wavelength_policy": "直接从 `sag` 矩阵按波长索引读取全部工作波长各自的弧矢场曲，主值取主波长。",
        "applicability": "适用于全部序列光路系统。",
        "symbols": [
            _sym("fc_data['sag']", "二维矩阵 [波长索引][视场采样索引]，存放各波长各视场弧矢焦面相对近轴像面的轴向偏移", "mm"),
            _sym("sag_m[i][-1]", "第 i 个波长在最大边缘视场（数组末尾 -1 处）的弧矢场曲值", "mm"),
            _sym("waves_um", "系统工作波长列表", "µm"),
            _sym("primary_idx", "主波长在 waves_um 中的 0 起始索引", "索引"),
        ],
        "python_code": textwrap.dedent("""\
            def calc_field_curvature_s(
                fc_data: dict,          # 引擎 field_curvature 工具返回字典，含 "sag" 二维矩阵
                waves_um: list[float],  # 系统配置的工作波长列表 (µm)
                primary_idx: int,       # 主波长在 waves_um 中的索引（0 起始）
            ) -> dict:
                \"\"\"提取主波长及各分波长在最大边缘视场处的弧矢场曲 FC_S(λ) (mm)。\"\"\"
                sag_m = fc_data.get("sag") or []  # sag_m[波长索引][视场采样点索引] (mm)
                per_wave = {
                    w_um: float(sag_m[i][-1])     # [-1] 取最大边缘视场处的弧矢焦面轴向偏移量
                    for i, w_um in enumerate(waves_um)
                    if i < len(sag_m) and sag_m[i]
                }
                return {"value": per_wave.get(waves_um[primary_idx]), "per_wavelength": per_wave}
        """),
    },
    "astigmatism_mm": {
        "formula": "Astig(λ) = |FC_T(λ) - FC_S(λ)|（最大边缘视场子午与弧矢焦面差值，mm）",
        "data_source": "LensBench `field_curvature` -> `abs(tan[wave_idx][-1] - sag[wave_idx][-1])`",
        "wavelength_policy": "按每个波长分别计算 |T(λ) - S(λ)|，主值取主波长。",
        "applicability": "适用于全部序列光路系统。",
        "symbols": [
            _sym("FC_T(λ) / tan_m[i][-1]", "第 i 个波长在最大边缘视场的子午焦面偏移", "mm"),
            _sym("FC_S(λ) / sag_m[i][-1]", "第 i 个波长在最大边缘视场的弧矢焦面偏移", "mm"),
            _sym("Astig(λ)", "子午焦面与弧矢焦面之间的轴向间距绝对值（像散量，越小越好）", "mm"),
            _sym("waves_um / primary_idx", "系统工作波长列表 / 主波长索引", "µm / 索引"),
        ],
        "python_code": textwrap.dedent("""\
            def calc_astigmatism_mm(
                fc_data: dict,          # 引擎 field_curvature 返回字典，含 "tan" 与 "sag" 矩阵
                waves_um: list[float],  # 系统配置的工作波长列表 (µm)
                primary_idx: int,       # 主波长索引（0 起始）
            ) -> dict:
                \"\"\"计算主波长及各分波长在最大边缘视场的像散 |FC_T(λ) - FC_S(λ)| (mm)。\"\"\"
                tan_m = fc_data.get("tan") or []  # 子午场曲矩阵 [波长][视场] (mm)
                sag_m = fc_data.get("sag") or []  # 弧矢场曲矩阵 [波长][视场] (mm)
                per_wave = {}
                for i, w_um in enumerate(waves_um):
                    if i < len(tan_m) and i < len(sag_m) and tan_m[i] and sag_m[i]:
                        # 同一波长、最大边缘视场下，子午焦面与弧矢焦面之差的绝对值
                        per_wave[w_um] = abs(float(tan_m[i][-1]) - float(sag_m[i][-1]))
                return {"value": per_wave.get(waves_um[primary_idx]), "per_wavelength": per_wave}
        """),
    },
    "distortion_pct": {
        "formula": "Dist(λ) = argmax_{|d|} distortion[wave_idx]（各视场最大相对畸变百分比，保留正负号）",
        "data_source": "LensBench `field_curvature` -> `distortion[wave_idx]`",
        "wavelength_policy": "按每个波长分别计算最大相对畸变(%)，主值取主波长。",
        "applicability": "适用于全部序列光路系统。",
        "symbols": [
            _sym("distortion[wave_idx]", "该波长下各视场的相对畸变数组：((y_real - y_ref) / y_ref) × 100%", "%"),
            _sym("Dist(λ)", "绝对值最大的相对畸变（保留正负号：正值表示枕形畸变，负值表示桶形畸变）", "%"),
            _sym("waves_um / primary_idx", "系统工作波长列表 / 主波长索引", "µm / 索引"),
        ],
        "python_code": textwrap.dedent("""\
            def calc_distortion_pct(
                fc_data: dict,          # 引擎 field_curvature 返回字典，含 "distortion"
                waves_um: list[float],  # 系统工作波长列表 (µm)
                primary_idx: int,       # 主波长索引（0 起始）
            ) -> dict:
                \"\"\"提取主波长及各分波长的最大相对畸变 (%)，保留正负号（正=枕形，负=桶形）。\"\"\"
                dist = fc_data.get("distortion") or []  # 二维 [波长][视场] 或一维 [视场] 畸变数组 (%)
                per_wave = {}
                if dist and isinstance(dist[0], list):
                    for i, w_um in enumerate(waves_um):
                        if i < len(dist) and dist[i]:
                            # 按绝对值找畸变最严重的视场，同时保留原始正负号
                            per_wave[w_um] = max((float(x) for x in dist[i]), key=abs)
                elif dist:
                    v = max((float(x) for x in dist), key=abs)
                    per_wave[waves_um[primary_idx]] = v
                return {"value": per_wave.get(waves_um[primary_idx]), "per_wavelength": per_wave}
        """),
    },
    "focal_shift_um": {
        "formula": "Δz_chrom = max(shift_um(λ)) - min(shift_um(λ))（工作波段内近轴焦点最大轴向漂移峰谷值，µm）",
        "data_source": "LensBench `focal_shift` -> `shift_um`；分波长读取 `system_shift_um` 与 `system_waves_um`",
        "wavelength_policy": "跨全部工作波长的色差聚合指标。",
        "applicability": "仅适用于多波长（≥2 波长）、单焦点、非无焦、非轴锥面系统。",
        "symbols": [
            _sym("shift_um(λ)", "工作波段内各采样波长近轴焦点相对主波长焦点的轴向偏移量", "µm"),
            _sym("Δz_chrom", "全波段轴向色差范围（最远焦点与最近焦点的峰谷差值，越小说明消色差越好）", "µm"),
        ],
        "python_code": textwrap.dedent("""\
            def calc_focal_shift_um(
                fs_data: dict,  # 引擎 focal_shift 工具返回字典，含各采样波长的 "shift_um" 列表
            ) -> float | None:
                \"\"\"计算工作波段内的近轴轴向色焦移峰谷范围 Δz_chrom (µm)。\"\"\"
                from opticbench.metrics.extraction import _first, _shift_range
                return _first(_shift_range(fs_data.get("shift_um")), fs_data.get("max_range_um"),
                              _shift_range(fs_data.get("system_shift_um")))
        """),
    },
    **{
        f"encircled_{pct}_um": {
            "formula": f"R_{pct} = min {{ r : EE(r) ≥ {pct}% }}（首次达到目标能量，区间内线性插值）",
            "data_source": f"LensBench encircled_energy: fields[i].r{pct} 或 radius_um 与 fields[i].ee；兼容 ee/energy/curves[field_idx]。",
            "wavelength_policy": "主值取复色，另按波长分别计算。",
            "applicability": "仅适用于非无焦有限像距成像系统。未达目标或视场缺失时无结果。",
            "symbols": [
                _sym("radius_um", "光斑采样半径", "µm"),
                _sym("EE(r)", "累积包围能量比例", "无量纲 [0, 1]"),
                _sym("field_idx", "目标视场索引（对应 field = field_idx + 1）", "索引"),
            ],
            "python_code": textwrap.dedent(f"""
                from opticbench.metrics.extraction import _extract_ee_radius_um

                def extract_ee{pct}(ee_data: dict, field_idx: int) -> float | None:
                    return _extract_ee_radius_um(ee_data, field_idx, 0.{pct})
            """),
        }
        for pct in (80, 99)
    },
    "relative_illumination": {
        "formula": "RI_min(λ) = min_field RI(field, λ)（最暗边缘视场相对轴上照度比）",
        "data_source": "LensBench `relative_illumination(wave=w_idx+1)` -> `min(ri)`",
        "wavelength_policy": "按主波长与各单波长分别读取边缘相对照度。",
        "applicability": "仅适用于非无焦成像系统。",
        "symbols": [
            _sym("RI(field, λ)", "各视场像面照度与轴上视场 (0 视场) 照度之比（轴上通常归一化为 1.0）", "无量纲 [0, 1]"),
            _sym("RI_min(λ)", "全视场中的最低相对照度（反映暗角/渐晕与 cos⁴θ 照度衰减程度）", "无量纲 [0, 1]"),
        ],
        "python_code": textwrap.dedent("""\
            def extract_min_ri(
                ri_data: dict,  # 引擎 relative_illumination 返回字典，含 "ri" 相对照度列表
            ) -> float | None:
                \"\"\"提取全视场中的最低相对照度 RI_min（0~1，越接近 1 边缘越亮、暗角越轻）。\"\"\"
                # vals: 各视场相对轴上照度的比值列表 (无量纲)
                vals = [float(x) for x in (ri_data.get("ri") or []) if isinstance(x, (int, float))]
                return min(vals) if vals else None
        """),
    },

    # ---------------- Bessel Beam Pack Metrics (13) ----------------
    "bessel_geo_start_mm": {
        "formula": "d₀(λ) = z_cross(py=0.001, λ) - z_last_vertex（若 py=0.001 丢失则回退对称估算 z(1.0)-2[z(1.0)-z(0.5)]，仍不足则取有效环带首点；保留正负号）",
        "data_source": "LensBench `ray(hx=0, hy=0, px=0, py=0.0)` 锚定末面顶点 + 各波长 `ray(py=0.001/0.5/1.0, wave=λ)`",
        "wavelength_policy": "对全部工作波长分别追迹并输出 d₀(λ)，主值显示主波长。",
        "applicability": "仅适用于含轴锥面 (oddasph a1≠0) 且非无焦系统。",
        "symbols": [
            _sym("py = 0.001", "归一化光瞳子午坐标（紧贴光轴 0.1% 孔径处的近轴光线，直测交汇区理论起点）", "无量纲 [-1, 1]"),
            _sym("y, z", "光线从最后一个光学面出射时的全局子午高度 y 与轴向坐标 z", "mm"),
            _sym("M, N", "该光线离开末光学面后的方向余弦（y 向分量 M，光轴 z 向分量 N）", "无量纲"),
            _sym("z_axis_global", "出射光线直线延长后与光轴 (y=0) 的交点全局 z 坐标：z - y × (N / M)", "mm"),
            _sym("z_last_vertex", "最后一个光学面顶点在全局坐标系中的 z 坐标（由轴上光线 py=0 锚定）", "mm"),
            _sym("z_050 / z_100 / ring_crossings", "近轴光线缺失时的三级回退输入：中环交点 z(0.5)、边缘交点 z(1.0) 与各有效环带交点字典 {py: z_mm}", "mm"),
            _sym("d₀(λ)", "相对末光学面顶点的几何交汇起始工作距（正值=实像空间起焦，负值=虚交点在末面之前）", "mm"),
        ],
        "python_code": textwrap.dedent("""\
            def calc_bessel_geo_start_mm(
                exit_row_py001: dict | None,                 # 近轴光线 py=0.001 末面出射行 {"y","z","M","N"}（缺失时传 None）
                z_last_vertex: float,                        # 末光学面顶点的全局轴向坐标 z (mm)，由 py=0 轴上光线确定
                z_050: float | None = None,                  # 回退输入：中环光线 py=0.5 相对末面顶点的交点 (mm)
                z_100: float | None = None,                  # 回退输入：边缘光线 py=1.0 相对末面顶点的交点 (mm)
                ring_crossings: dict[float, float] | None = None,  # 回退输入：其余有效环带交点字典 {py: z_mm}
            ) -> float | None:
                \"\"\"近轴直测几何交汇起始工作距 d₀ (mm)，含与程序完全一致的三级回退逻辑，保留正负号。

                回退顺序（与 BesselBeamPack.evaluate 严格一致）：
                  1. 首选近轴直测：z_cross(py=0.001) - z_last_vertex；
                  2. 若 py=0.001 缺失但 z(0.5) 与 z(1.0) 有效：对称回退 z(1.0) - 2*(z(1.0) - z(0.5))；
                  3. 若上述均不足但至少有 2 个有效环带：取最小归一化光瞳 py 对应的交点。
                \"\"\"
                if exit_row_py001 is not None and abs(float(exit_row_py001["M"])) > 1e-11:
                    y = float(exit_row_py001["y"])  # 末面出射点高度 (mm)
                    z = float(exit_row_py001["z"])  # 末面出射点全局轴向坐标 (mm)
                    M = float(exit_row_py001["M"])  # 出射光线 y 方向余弦
                    N = float(exit_row_py001["N"])  # 出射光线 z 方向余弦
                    z_axis_global = z - y * (N / M)  # 与光轴 y=0 的全局交点
                    return z_axis_global - z_last_vertex
                if z_050 is not None and z_100 is not None:
                    return z_100 - 2.0 * (z_100 - z_050)
                if ring_crossings and len(ring_crossings) >= 2:
                    return [v for _, v in sorted(ring_crossings.items())][0]
                return None
        """),
    },
    "bessel_geo_end_mm": {
        "formula": "z_end(λ) = z_cross(py=1.0, λ) - z_last_vertex（若 py=1.0 缺失则回退最大有效环带交点，mm）",
        "data_source": "LensBench 各波长边缘光线 `ray(hx=0, hy=0, px=0, py=1.0, wave=λ)`",
        "wavelength_policy": "对全部工作波长分别追迹并输出 z_end(λ)，主值显示主波长。",
        "applicability": "仅适用于含轴锥面且非无焦系统。",
        "symbols": [
            _sym("py = 1.0", "归一化光瞳最外缘坐标（100% 孔径边缘光线，决定贝塞尔交汇区的最远端）", "无量纲 [-1, 1]"),
            _sym("y, z", "py=1.0 边缘光线在末光学面出射点处的全局高度 y 与轴向坐标 z", "mm"),
            _sym("M, N", "边缘光线离开末光学面后的方向余弦（y 向分量 M，光轴 z 向分量 N）", "无量纲"),
            _sym("z_last_vertex", "最后一个光学面顶点的全局轴向坐标 z", "mm"),
            _sym("ring_crossings", "边缘光线丢失时的回退输入：各有效环带相对末面顶点的交点字典 {py: z_mm}", "mm"),
            _sym("z_end(λ)", "边缘光线与光轴交点相对末面顶点的距离（交汇区末端位置）", "mm"),
        ],
        "python_code": textwrap.dedent("""\
            def calc_bessel_geo_end_mm(
                exit_row_py100: dict | None,                 # 最外边缘光线 py=1.0 末面出射行 {"y","z","M","N"}（缺失时传 None）
                z_last_vertex: float,                        # 末光学面顶点的全局轴向坐标 z (mm)
                ring_crossings: dict[float, float] | None = None,  # 回退输入：有效环带交点字典 {py: z_mm}
            ) -> float | None:
                \"\"\"计算几何轴向交汇区末端位置 z_end (mm)，与程序运行回退逻辑严格一致。\"\"\"
                if exit_row_py100 is not None and abs(float(exit_row_py100["M"])) > 1e-11:
                    y = float(exit_row_py100["y"])  # 边缘光线末面出射高度 (mm)
                    z = float(exit_row_py100["z"])  # 边缘光线末面全局轴向坐标 (mm)
                    M = float(exit_row_py100["M"])  # 出射方向 y 余弦
                    N = float(exit_row_py100["N"])  # 出射方向 z 余弦
                    return (z - y * (N / M)) - z_last_vertex
                if ring_crossings and len(ring_crossings) >= 2:
                    return [v for _, v in sorted(ring_crossings.items())][-1]
                return None
        """),
    },
    "bessel_geo_span_mm": {
        "formula": "L(λ) = |z(1.0) - z(0.001)|（近轴直测；若 py=0.001 丢失则回退 2|z(1.0)-z(0.5)|；若仍不足且 ≥2 环带有效则回退环带包络 |z_max_py - z_min_py|）",
        "data_source": "LensBench 各波长 `ray(py=0.001/0.5/1.0, wave=λ)` 与环带追迹序列",
        "wavelength_policy": "对全部工作波长分别计算 L(λ)，主值显示主波长。",
        "applicability": "仅适用于含轴锥面且非无焦系统。",
        "symbols": [
            _sym("z_001", "近轴光线 py=0.001 与光轴交点相对末面顶点的位置 d₀(λ)（缺失时为 None）", "mm"),
            _sym("z_100", "最外边缘光线 py=1.0 与光轴交点相对末面顶点的位置 z_end(λ)（缺失时为 None）", "mm"),
            _sym("z_050", "回退输入：中环光线 py=0.5 相对末面顶点的交点位置（py=0.001 缺失时启用对称回退）", "mm"),
            _sym("ring_crossings", "回退输入：各有效环带交点字典 {py: z_mm}（前两级缺失且 ≥2 环带有效时启用包络回退）", "mm"),
            _sym("L(λ)", "完整光瞳几何轴向交汇区总跨度（与程序运行时三层回退结果逐比特一致）", "mm"),
        ],
        "python_code": textwrap.dedent("""\
            def calc_bessel_geo_span_mm(
                z_001: float | None,                         # 近轴光线 py=0.001 交点位置 d₀(λ) (mm)，缺失可传 None
                z_100: float | None,                         # 边缘光线 py=1.0 交点位置 z_end(λ) (mm)，缺失可传 None
                z_050: float | None = None,                  # 回退输入：中环光线 py=0.5 交点位置 (mm)
                ring_crossings: dict[float, float] | None = None,  # 回退输入：其余有效环带交点字典 {py: z_mm}
            ) -> float | None:
                \"\"\"计算几何轴向交汇区总跨度 L(λ) (mm)，与 BesselBeamPack 运行逻辑完全一致。

                三级口径：
                  1. 首选近轴直测：|z_100 - z_001|；
                  2. py=0.001 缺失时对称回退：2 * |z_100 - z_050|；
                  3. 上述缺失但至少有 2 条有效环带时：环带首尾包络 |z_last_ring - z_first_ring|。
                \"\"\"
                if z_001 is not None and z_100 is not None:
                    return abs(z_100 - z_001)
                if z_050 is not None and z_100 is not None:
                    return 2.0 * abs(z_100 - z_050)
                if ring_crossings and len(ring_crossings) >= 2:
                    ordered = [v for _, v in sorted(ring_crossings.items())]
                    return abs(ordered[-1] - ordered[0])
                return None
        """),
    },
    "bessel_geo_overlap_span_mm": {
        "formula": "L_overlap = max(0, min_λ z_hi(λ) - max_λ z_lo(λ))，其中 [z_lo(λ), z_hi(λ)] = [min(d₀(λ), z_end(λ)), max(d₀(λ), z_end(λ))]",
        "data_source": "由各波长 `bessel_geo_start_mm(λ)` 与 `bessel_geo_end_mm(λ)` 区间求交集",
        "wavelength_policy": "跨全部工作波长的公共重叠无衍射区长度（附起止区间与重叠率 %）。",
        "applicability": "仅适用于多波长（≥2 波长）含轴锥面且非无焦系统。",
        "symbols": [
            _sym("intervals", "各工作波长几何交汇区间列表 [(d₀(λ₁), z_end(λ₁)), (d₀(λ₂), z_end(λ₂)), ...]", "mm"),
            _sym("z_lo(λ) / z_hi(λ)", "单个波长交汇区间的左端点 min(d₀, z_end) 与右端点 max(d₀, z_end)", "mm"),
            _sym("ov_start", "所有波长交汇区交集的起点（取各波长左端点的最大值）", "mm"),
            _sym("ov_end", "所有波长交汇区交集的终点（取各波长右端点的最小值）", "mm"),
            _sym("overlap_span_mm", "多波长同时存在贝塞尔光束的公共轴向重叠长度，无交集时为 0", "mm"),
        ],
        "python_code": textwrap.dedent("""\
            def calc_bessel_overlap_span_mm(
                intervals: list[tuple[float, float]],  # 各波长的几何交汇起止区间列表 [(d₀, z_end), ...] (mm)
            ) -> dict:
                \"\"\"计算所有工作波长几何轴向交汇区的公共重叠区起止位置与总长度 (mm)。\"\"\"
                # ov_start: 所有波长区间左端点的最大值（最后一个进入交汇区的波长起点）
                ov_start = max(min(a, b) for a, b in intervals)
                # ov_end: 所有波长区间右端点的最小值（最早离开交汇区的波长终点）
                ov_end = min(max(a, b) for a, b in intervals)
                return {
                    "overlap_span_mm": max(0.0, ov_end - ov_start),  # 公共重叠长度 (mm)，不重叠则为 0
                    "overlap_start_mm": ov_start,                    # 公共重叠区起点 (mm)
                    "overlap_end_mm": ov_end,                        # 公共重叠区终点 (mm)
                }
        """),
    },
    "bessel_cone_angle_deg": {
        "formula": "θ_B(λ) = mean_{py∈[0.1..1.0]} atan2(|M(py,λ)|, |N(py,λ)|) × (180 / π)",
        "data_source": "LensBench 各波长 10 环带出射方向余弦 `(M, N)`（py=0.1..1.0）",
        "wavelength_policy": "对全部工作波长分别计算平均像方半锥角 θ_B(λ)。",
        "applicability": "仅适用于含轴锥面且非无焦系统。",
        "symbols": [
            _sym("ring_MN", "10 个归一化光瞳环带 (py = 0.1, 0.2, ..., 1.0) 末面出射光线的方向余弦对列表 [(M, N), ...]", "无量纲"),
            _sym("M, N", "单条环带光线离开末光学面后的 y 向与光轴 z 向方向余弦", "无量纲"),
            _sym("atan2(|M|, |N|)", "单条环带光线与光轴之间的夹角（弧度，即局部像方半锥角）", "rad"),
            _sym("θ_B(λ)", "10 环带平均像方半锥角（决定贝塞尔主瓣宽度 r₀ ≈ 0.383λ / sin θ_B）", "°（度）"),
        ],
        "python_code": textwrap.dedent("""\
            import math

            def calc_bessel_cone_angle_deg(
                ring_MN: list[tuple[float, float]],  # py=0.1..1.0 共 10 个环带末面出射方向余弦 [(M, N), ...]
            ) -> float:
                \"\"\"计算像方平均半锥角 θ_B (度)：各光瞳环带出射光线与光轴夹角的均值。\"\"\"
                # 逐环带由方向余弦 (M, N) 求与光轴 z 的夹角，并由弧度转换为角度 (°)
                angles = [math.degrees(math.atan2(abs(M), abs(N))) for M, N in ring_MN]
                # 返回全光瞳 10 环带的平均像方半锥角 (°)
                return sum(angles) / len(angles)
        """),
    },
    "bessel_cone_uniformity_pct": {
        "formula": "Uniformity(λ) = (max θ - min θ) / mean(θ) × 100%（环带 py=0.1..1.0）",
        "data_source": "LensBench 各波长 10 环带出射半锥角分布",
        "wavelength_policy": "对全部工作波长分别计算锥角离散度(%)。",
        "applicability": "仅适用于含轴锥面且非无焦系统。",
        "symbols": [
            _sym("angles_deg", "光瞳 10 个环带 (py = 0.1..1.0) 各自的像方半锥角列表", "°（度）"),
            _sym("mean_th", "10 个环带半锥角的平均值 θ_B(λ)", "°（度）"),
            _sym("Uniformity(λ)", "半锥角峰谷相对离散度（理想平锥为 0%；越大说明受球差/透镜畸变导致沿轴主瓣尺寸变化越明显）", "%"),
        ],
        "python_code": textwrap.dedent("""\
            def calc_cone_uniformity_pct(
                angles_deg: list[float],  # 10 个环带 (py=0.1..1.0) 各自的像方半锥角列表 (°)
            ) -> float:
                \"\"\"计算环带像方半锥角的相对峰谷离散度 (%)，越小说明沿轴光斑宽度越均匀。\"\"\"
                mean_th = sum(angles_deg) / len(angles_deg)  # 全环带平均半锥角 (°)
                # (最大环带角 - 最小环带角) / 平均半锥角 × 100%
                return (max(angles_deg) - min(angles_deg)) / mean_th * 100.0
        """),
    },
    "bessel_geo_chromatic_shift_um": {
        "formula": "Δz_center = (max_λ z_cross(py=0.5, λ) - min_λ z_cross(py=0.5, λ)) × 1000 µm",
        "data_source": "LensBench 各波长中环光线 `ray(py=0.5, wave=λ)` 与光轴交点",
        "wavelength_policy": "跨全部工作波长的中心交点轴向漂移峰谷值（µm），明细列出各波长 z(0.5)。",
        "applicability": "仅适用于多波长（≥2 波长）含轴锥面且非无焦系统。",
        "symbols": [
            _sym("py = 0.5", "归一化光瞳中环坐标（50% 孔径光线，代表交汇区几何中心位置）", "无量纲 [-1, 1]"),
            _sym("z_half_by_wave_mm", "各工作波长中环光线与光轴交点相对末面顶点的轴向位置 {波长_um: z(0.5)}", "mm"),
            _sym("Δz_center", "不同波长中环交点位置的最大峰谷漂移量（×1000 由 mm 转为 µm）", "µm"),
        ],
        "python_code": textwrap.dedent("""\
            def calc_bessel_chromatic_shift_um(
                z_half_by_wave_mm: dict[float, float],  # 各波长中环光线 py=0.5 与光轴交点位置 {波长_um: z_mm}
            ) -> float:
                \"\"\"计算多波长在 50% 中环处的轴向中心交点色差峰谷值 Δz_center (µm)。\"\"\"
                zs = list(z_half_by_wave_mm.values())  # 提取全部工作波长的中环交点位置 (mm)
                # 最远与最近中环交点之差，乘以 1000 换算为微米 (µm)
                return (max(zs) - min(zs)) * 1000.0
        """),
    },
    "bessel_legacy_sym_len_mm": {
        "formula": "L_sym(λ) = 2 × |z(py=1.0, λ) - z(py=0.5, λ)|；对应对称起始距 d₀_sym = z(1.0) - 2[z(1.0) - z(0.5)]",
        "data_source": "LensBench 各波长 `ray(py=0.5, wave=λ)` 与 `ray(py=1.0, wave=λ)`",
        "wavelength_policy": "按全部工作波长分别计算对称估算跨度，便于与近轴直测 z(0.001) 对比球差影响。",
        "applicability": "仅适用于含轴锥面且非无焦系统。",
        "symbols": [
            _sym("z_050", "50% 中环光线 (py=0.5) 与光轴交点相对末面顶点的位置", "mm"),
            _sym("z_100", "100% 边缘光线 (py=1.0) 与光轴交点相对末面顶点的位置", "mm"),
            _sym("span_mm / L_sym(λ)", "假设 z(py) 随光瞳线性分布时，由外半光瞳对称外推的总跨度 2|z(1)-z(0.5)|", "mm"),
            _sym("start_mm / d₀_sym", "由对称外推得到的等效起始工作距 z(1) - 2[z(1)-z(0.5)]（与近轴直测 d₀ 对比可直观看出非线性球差）", "mm"),
        ],
        "python_code": textwrap.dedent("""\
            def calc_bessel_sym_len_mm(
                z_050: float,  # 中环光线 py=0.5 与光轴交点位置 (mm)
                z_100: float,  # 边缘光线 py=1.0 与光轴交点位置 (mm)
            ) -> dict:
                \"\"\"用线性对称外推公式估算跨度与起始工作距，用于与近轴直测法对比球差非线性。\"\"\"
                span = 2.0 * abs(z_100 - z_050)        # 对称估算总跨度 L_sym (mm)
                start = z_100 - 2.0 * (z_100 - z_050)  # 对称外推起始工作距 d₀_sym (mm)
                return {"span_mm": span, "start_mm": start}
        """),
    },
    "bessel_wave_fwhm_um": {
        "formula": "FWHM(λ) = 2 × r_half，其中 I(r_half) = 0.5 × I(0)（固定正像素步长 delta 的惠更斯 PSF 剖面线性亚像素插值）",
        "data_source": "LensBench `huygens_psf(wave=w_idx+1, delta=delta_um, pixels=64)` 原生相对光强剖面（y=0 插值，±x 对称平均）",
        "wavelength_policy": "主波长在多 z 扫面峰值面读取，其他波长在各自实像空间中心面分别计算 FWHM(λ)。",
        "applicability": "仅适用于含轴锥面且非无焦系统（需点击计算波动层）。",
        "symbols": [
            _sym("r_axis_um", "从光轴中心向两侧对称展开的一维径向坐标数组（r ≥ 0，步长由固定采样间距 delta 决定）", "µm"),
            _sym("profile / I(r)", "惠更斯 PSF 沿径向的一维光强剖面，profile[0] = I(0) 为中心轴上峰值光强", "相对光强"),
            _sym("pk / I(0)", "贝塞尔中心主瓣的轴上最高光强", "相对光强"),
            _sym("k", "光强首次跌落到 ≤ 0.5×I(0) 处的离散像素下标", "像素索引"),
            _sym("frac", "在第 k-1 与第 k 个像素之间求半高点精确位置的线性插值比例 (0~1)", "无量纲"),
            _sym("r_half / FWHM", "半高半径 r_half (µm) 与中心主瓣半高全宽 FWHM = 2 × r_half", "µm"),
        ],
        "python_code": textwrap.dedent("""\
            import numpy as np

            def calc_psf_fwhm_um(
                r_axis_um: np.ndarray,  # 从主瓣中心向外递增的径向坐标数组 (µm)
                profile: np.ndarray,    # 对应各径向位置的惠更斯 PSF 光强剖面 I(r)
            ) -> float | None:
                \"\"\"通过线性亚像素插值计算贝塞尔中心主瓣的半高全宽 FWHM (µm)。\"\"\"
                pk = float(profile[0])  # 中心轴上光强峰值 I(0)
                # 查找光强首次降到峰值一半 (0.5 * pk) 及以下的位置索引
                hits = np.where(profile <= 0.5 * pk)[0]
                if len(hits) == 0 or hits[0] == 0 or np.any(profile[:hits[0]] > pk * (1 + 1e-12)):
                    return None
                k = int(hits[0])  # 跨越半高线的右侧像素索引
                y0, y1 = float(profile[k - 1]), float(profile[k])  # 半高点左右相邻两像素光强
                # 在 [r[k-1], r[k]] 区间内线性插值求精确半高半径 r_half
                frac = (0.5 * pk - y0) / (y1 - y0)
                r_half = float(r_axis_um[k - 1] + frac * (r_axis_um[k] - r_axis_um[k - 1]))
                return 2.0 * r_half  # 直径（全宽）= 2 × 半高半径 (µm)
        """),
    },
    "bessel_wave_sidelobe_ratio": {
        "formula": "SidelobeRatio(λ) = first_local_max_{r > r_first_min} I(r) / I(0)（理想零阶贝塞尔 J₀² 约 0.162）",
        "data_source": "LensBench `huygens_psf` 径向剖面首个极小值之后的首个局部峰值比（单调到窗边时取余段最大值）",
        "wavelength_policy": "对全部工作波长分别计算第一旁瓣峰比。",
        "applicability": "仅适用于含轴锥面且非无焦系统（需点击计算波动层）。",
        "symbols": [
            _sym("profile / I(r)", "惠更斯 PSF 从主瓣中心向外的一维径向光强剖面", "相对光强"),
            _sym("pk / I(0)", "中心主瓣峰值光强", "相对光强"),
            _sym("k (首个极小值)", "主瓣与第一旁瓣环之间的第一暗环（局部极小值点 r_first_min）下标", "像素索引"),
            _sym("SidelobeRatio(λ)", "第一暗环以外的第一旁瓣峰值与主瓣峰值之比（理想 J₀² 贝塞尔光束约为 0.162）", "无量纲"),
        ],
        "python_code": textwrap.dedent("""\
            import numpy as np

            def calc_sidelobe_ratio(
                profile: np.ndarray,  # 惠更斯 PSF 从中心向外的一维径向光强剖面 I(r)
            ) -> float | None:
                \"\"\"计算第一旁瓣峰值与中心主瓣峰值之比（理想零阶贝塞尔 J₀² 理论值 ≈ 0.162）。\"\"\"
                pk = float(profile[0])  # 主瓣中心峰值光强 I(0)
                if pk <= 0:
                    return None
                # 从中心向外搜索第一个暗环（局部极小值点 k）
                for k in range(1, len(profile) - 1):
                    if profile[k] <= profile[k - 1] and profile[k] <= profile[k + 1]:
                        for j in range(k + 1, len(profile) - 1):
                            if profile[j] >= profile[j - 1] and profile[j] >= profile[j + 1]:
                                return float(profile[j]) / pk
                        return float(np.max(profile[k:])) / pk
                return None
        """),
    },
    "bessel_wave_core_energy_frac": {
        "formula": "η_core(λ) = (∬_{r ≤ r_win} I(x,y) dx dy) / (∬_window I(x,y) dx dy)，r_win = max(1.25·r₀, 2·delta)",
        "data_source": "LensBench `huygens_psf` 2D 网格面积积分（within_window，仅对当前窗口求占比，不代表全场）",
        "wavelength_policy": "对全部工作波长分别计算固定窗口主瓣能量占比。",
        "applicability": "仅适用于含轴锥面且非无焦系统（需点击计算波动层）。",
        "symbols": [
            _sym("x_um, y_um", "惠更斯 PSF 二维探测窗口的 x、y 坐标轴网格（以主瓣中心为原点）", "µm"),
            _sym("dx, dy", "二维 PSF 采样网格在 x、y 方向的单像素物理步长（固定值 delta）", "µm"),
            _sym("psf_2d / I(x,y)", "二维像面光强分布矩阵", "相对光强"),
            _sym("core_r_um / r_win", "固定主瓣统计圆窗半径：max(1.25 × 理论第一暗环半径 r₀, 2 × 像素步长 delta)", "µm"),
            _sym("core / total", "圆窗 r ≤ r_win 内的积分光功率 / 整个 PSF 窗口总积分光功率", "能量积分"),
            _sym("η_core(λ)", "中心主瓣能量占比（范围 0~1，越高说明中心主瓣能量越集中、旁瓣漏能越少）", "无量纲 [0, 1]"),
        ],
        "python_code": textwrap.dedent("""\
            import numpy as np

            def calc_core_energy_frac(
                x_um: np.ndarray,    # PSF 二维窗口横向坐标轴 x (µm)
                y_um: np.ndarray,    # PSF 二维窗口纵向坐标轴 y (µm)
                psf_2d: np.ndarray,  # 二维光强矩阵 I(y, x)
                core_r_um: float,    # 主瓣积分统计半径 r_win (µm)
            ) -> float | None:
                \"\"\"计算二维 PSF 固定主瓣圆窗内的能量占整个统计窗口总能量的比例 η_core (0~1)。\"\"\"
                dx = abs(float(x_um[1] - x_um[0]))  # x 方向单像素宽度 (µm)
                dy = abs(float(y_um[1] - y_um[0]))  # y 方向单像素高度 (µm)
                total = float(np.sum(psf_2d) * dx * dy)  # 整个探测窗口的总光通量积分
                XX, YY = np.meshgrid(x_um, y_um)         # 构造每个像素到中心的坐标网格
                # 仅对半径 hypot(XX, YY) <= core_r_um 的主瓣圆内像素做面积积分
                core = float(np.sum(psf_2d[np.hypot(XX, YY) <= core_r_um]) * dx * dy)
                return core / total if total > 0 else None
        """),
    },
    "bessel_wave_eff_len_mm": {
        "formula": "L_eff = peak_connected_span { z : I_axis(z) ≥ 0.5·I_axis,max 且 FWHM(z) ≤ 1.25·W_ref }",
        "data_source": "主波长多 z 平面 `huygens_psf` 原生相对轴向强度与 FWHM 序列；缺面截断，两判据线性插值取较近交点",
        "wavelength_policy": "主波长多 z 平面连续有效无衍射区长度（起始面自动限幅于 z > 0.05 mm 实像空间）。",
        "applicability": "仅适用于含轴锥面且非无焦系统（需点击计算波动层）。",
        "symbols": [
            _sym("planes", "沿光轴 z 扫描的各探测平面结果序列，每项含 z_mm、axis_irrad、fwhm_um", "列表"),
            _sym("z_mm", "当前探测平面相对末光学面顶点的轴向工作距", "mm"),
            _sym("axis_irrad / I_axis(z)", "原生网格在 (0,0) 双线性插值的相对光强，不除以窗口通量", "相对光强"),
            _sym("max_i / I_axis,max", "整个轴向扫描范围内达到的最高中心轴上光强", "相对光强"),
            _sym("fwhm_um / FWHM(z)", "该探测面上实测的中心主瓣半高全宽", "µm"),
            _sym("W_ref", "轴上光强峰值面的主瓣半高全宽", "µm"),
            _sym("L_eff", "同时满足光强 ≥ 50% 峰值且主瓣展宽 ≤ 1.25×W_ref 且与峰值面连通的轴向区段长度", "mm"),
        ],
        "python_code": textwrap.dedent("""\
            def calc_wave_eff_len_mm(planes: list[dict | None]) -> float | None:
                # 按 z 递增，缺面保留 None，不跨越。单个无交点的孤立面不可测长。
                valid = [i for i, p in enumerate(planes) if p is not None]
                if not valid:
                    return None
                peak = max(valid, key=lambda i: planes[i]["axis_irrad"])
                if planes[peak]["fwhm_um"] is None:
                    return None
                half = 0.5 * planes[peak]["axis_irrad"]
                limit = 1.25 * planes[peak]["fwhm_um"]

                def boundary(step):
                    i = peak
                    while 0 <= i + step < len(planes) and planes[i + step] is not None:
                        q, n = planes[i], planes[i + step]
                        crossings = []
                        if n["axis_irrad"] < half:
                            crossings.append((q["axis_irrad"] - half) / (q["axis_irrad"] - n["axis_irrad"]))
                        if n["fwhm_um"] is not None and n["fwhm_um"] > limit:
                            crossings.append((limit - q["fwhm_um"]) / (n["fwhm_um"] - q["fwhm_um"]))
                        if crossings:
                            return q["z_mm"] + min(crossings) * (n["z_mm"] - q["z_mm"])
                        if n["fwhm_um"] is None:
                            break
                        i += step
                    return planes[i]["z_mm"]

                length = boundary(1) - boundary(-1)
                return length if length > 0 else None
        """),
    },
    "bessel_legacy_r1pct_um": {
        "formula": "R_1%(λ) = min { r > 0 : I(r) < 0.01 × I(0) }（1% 峰值截断主瓣半径，µm）",
        "data_source": "LensBench `huygens_psf` 中心主瓣两侧平均强度首次跌破 1% 峰值处半径",
        "wavelength_policy": "对全部工作波长分别计算 1% 峰值截断半径，仅作对照参考。",
        "applicability": "仅适用于含轴锥面且非无焦系统（需点击计算波动层）。",
        "symbols": [
            _sym("r_axis_um", "从主瓣中心对称展开的径向坐标数组", "µm"),
            _sym("profile / I(r)", "惠更斯 PSF 一维径向光强剖面，profile[0] = I(0) 为中心峰值", "相对光强"),
            _sym("0.01 × I(0)", "1% 峰值光强截断阈值（近似对应主瓣底部第一暗环边界）", "相对光强"),
            _sym("R_1%(λ)", "光强从中心向外首次跌破峰值 1% 时对应的径向半径", "µm"),
        ],
        "python_code": textwrap.dedent("""\
            import numpy as np

            def calc_r1pct_um(
                r_axis_um: np.ndarray,  # 从主瓣中心向外递增的径向坐标数组 (µm)
                profile: np.ndarray,    # 惠更斯 PSF 一维径向光强剖面 I(r)
            ) -> float | None:
                \"\"\"计算中心主瓣光强首次跌破峰值 1% 时的截断半径 R_1% (µm)。\"\"\"
                # 找出所有光强低于 1% 中心峰值的像素索引，取最内侧的第一个位置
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
                def calc_{spec.id}(
                    metrics: dict[str, float],  # 已计算的基础观测指标结果字典 {{指标ID: 数值}}
                ) -> float:
                    \"\"\"自定义安全公式指标：{spec.name}（单位：{spec.unit or '无量纲'}）。\"\"\"
                    # 在禁用内置函数的沙箱环境中，仅引用已注册指标值计算表达式：
                    # 表达式: {recipe.expression}
                    return eval({recipe.expression!r}, {{"__builtins__": {{}}}}, metrics)
            """)
            formula = f"自定义公式: {recipe.expression}"
            data_source = "依赖已注册观测指标（安全数学公式求值）"
            symbols = [
                _sym("metrics", "同一次仿真已算出的基础指标键值字典 {指标ID: 数值}", "各指标对应单位"),
                _sym("expression", f"自定义数学公式：{recipe.expression}", spec.unit or "无量纲"),
            ]
        else:
            py_code = textwrap.dedent(f"""\
                def calc_{spec.id}(
                    worker,  # 当前已连接的 LensBench 光学仿真引擎会话句柄
                ) -> float:
                    \"\"\"自定义光学操作数指标：{spec.name}（单位：{spec.unit or '无量纲'}）。\"\"\"
                    # 调用 LensBench 白名单操作数求值工具 calc
                    # 表达式: {recipe.expression}
                    res = worker.call_tool_raw("calc", {{"expr": {recipe.expression!r}}})
                    return float(res["value"])  # 返回光学操作数计算标量值
            """)
            formula = f"光学操作数表达式: {recipe.expression}"
            data_source = f"LensBench `calc` ({recipe.expression})"
            symbols = [
                _sym("worker", "LensBench 光学引擎计算会话对象", "引擎句柄"),
                _sym("expr", f"白名单光学操作数表达式：{recipe.expression}", spec.unit or "无量纲"),
                _sym("res['value']", "光学引擎返回的该操作数标量计算结果", spec.unit or "无量纲"),
            ]
    else:
        py_code = f"# 外部插件指标 `{spec.id}`（由插件包 `{spec.pack}` 动态计算）\n"
        formula = spec.description or f"插件包 {spec.pack} 自定义指标"
        data_source = f"插件包 `{spec.pack}`"
        symbols = [
            _sym(spec.id, spec.description or f"由外部插件 `{spec.pack}` 动态计算的指标值", spec.unit or "无量纲"),
        ]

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
        "symbols": symbols,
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
        '"""OpticBench 观测指标计算与底层读取规则（自动导出，含完整变量物理量释义）.',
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
        syms = r.get("symbols") or []
        if syms:
            lines.append("# 变量与物理量释义:")
            for s in syms:
                lines.append(f"#   - {s['symbol']} [{s['unit']}]: {s['meaning']}")
        lines.append("# " + "=" * 76)
        lines.append(r["python_code"].rstrip())
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
