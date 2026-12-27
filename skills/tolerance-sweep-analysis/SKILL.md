---
name: tolerance-sweep-analysis
description: 光学装调公差（偏心/倾斜/间距）与样品皿参数自动化 1D 敏感度扫描标准流程
triggers: ["公差", "敏感度", "扫描", "偏心", "倾斜", "容差", "sweep", "样品皿"]
tools: ["run_parameter_sweep", "zemax_core_analysis"]
---

# 装调公差与敏感度自动扫描流程

当用户需要评估元件倾斜、偏心、间距误差或样品皿厚度/折射率变化对成像质量的影响时：

1. **确认当前光路**：直接参考上下文注入的完整工作台元件列表（ID、波长、物距、样品室模式与像面设置）。
2. **选择准确扫描参数与引擎**：调用 `run_parameter_sweep`（默认 `engine: "auto"`，LensBench 不可用时自动切 Zemax）：
   - `element`: `spacing_before_mm`（仅限第 2 片及之后元件；物距改扫 `source.object_distance_mm`）、`pose.dx_mm`/`pose.dy_mm`/`pose.tx_deg`/`pose.ty_deg`/`pose.tz_deg`、`params.f_mm`、`params.base_angle_deg`；
   - `chamber`: `air_gap_before_mm`、`depth_in_medium_mm`、`wall.thickness_mm`、`wall.tilt_x_deg`/`wall.tilt_y_deg`、`custom_medium_nd`；
   - `image_plane`: `distance_mm`；`source`: `wavelength_um`、`aperture_value`、`object_distance_mm`。
3. **合理设定范围并直读最值**：倾斜常用 `-1.0° ~ +1.0°`（7–11 点），偏心常用 `-0.5 ~ +0.5 mm`，优先观测 `rms_spot_um`、`strehl`、`wavefront_rms_waves`；直接读取返回的 `axis_values`、`values` 与 `min_at`/`max_at` 给出定量结论，无需重复二分重扫。
4. **结论归纳**：明确指出最敏感自由度、可接受公差窗口（如 Strehl ≥ 0.8 对应区间），以及优先精密调节建议。
