---
name: bessel-beam-design
description: 轴锥镜（Axicon）贝塞尔光束设计与 Zemax POP 物理光学轴向焦深评估标准流程
triggers: ["贝塞尔", "bessel", "轴锥镜", "锥镜", "axicon", "无衍射"]
tools: ["search_catalog", "build_or_modify_bench", "zemax_run_pop", "zemax_core_analysis"]
---

# 贝塞尔光束设计与评估流程

当用户要求搭建或分析轴锥镜 / 贝塞尔光束光路时，按以下顺序执行：

1. **元件选型**：先调用 `search_catalog(category="axicon")` 从本地 88 款轴锥镜库检索（包含内置消色差胶合轴锥镜与 0.5°～10° 标准单锥镜）；若指定型号本地缺失，则转入 `web-lens-sourcing` 联网检索并导入。
2. **光路搭建**：调用 `build_or_modify_bench` 搭上工作台。注意：轴锥镜并非传统单点聚焦系统，**务必设置 `auto_focus: false`**，将像面距离设为预估贝塞尔区中段（参考 $Z_{\max} \approx \frac{R}{\tan[(n-1)\alpha]}$）。
3. **物理光学仿真**：优先调用 `zemax_run_pop`（开启 `z_scan: true`，扫描 9～15 个轴向平面覆盖预期无衍射区），获取主瓣半高全宽（FWHM）、第一旁瓣比以及轴向有效焦深分布。
4. **多波长色差评估**：若涉及多波长（如 405/488/532/638 nm），优先推荐三片式/双片式消色差胶合轴锥镜，对比单波长与复色主瓣中心偏移。
5. **输出要求**：用清晰中文汇报主瓣宽度（µm）、轴向有效焦深（mm）、旁瓣占比，以及 1～2 条可执行调优建议（如底角、束腰或扩束倍率的调整）。
