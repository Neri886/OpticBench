---
name: bessel-beam-design
description: 轴锥镜（Axicon）贝塞尔光束设计与惠更斯 PSF / POP 物理光学轴向焦深评估标准流程
triggers: ["贝塞尔", "bessel", "轴锥镜", "锥镜", "axicon", "无衍射"]
tools: ["search_catalog", "build_or_modify_bench", "fast_rail_preview", "zemax_run_huygens_psf", "zemax_run_pop", "manage_scheme_comparison"]
---

# 贝塞尔光束设计与评估流程

当用户要求搭建或分析轴锥镜 / 贝塞尔光束光路时，按以下顺序执行：

1. **元件选型**：先调用 `search_catalog(category="axicon")` 从本地元件库检索（默认内置 7 款实验室轴锥镜，包含消色差胶合轴锥镜与 0.5°～10° 标准单锥镜；若已导入 Zemax / 厂商镜头库则会一并检索）；若指定型号本地缺失，则转入 `web-lens-sourcing` 联网检索并导入，严禁私自替换其他型号。
2. **光路搭建与极速定位**：调用 `build_or_modify_bench` 搭上工作台（**务必设置 `auto_focus: false`**），再调用 `fast_rail_preview` 毫秒级确认初始贝塞尔区、成环区与中继贝塞尔区跨度；几何跨度仅作定位参考，不等同于波动有效长度。
3. **物理光学仿真**：比较主瓣宽度与旁瓣能量分布时，除非用户明确指定 POP，优先调用 `zemax_run_huygens_psf`（`z_scan: true`、`normalize: false`，必要时设合适 `image_delta_um` 保证主瓣至少覆盖 5 像素并核查轴锥 Nyquist 下限）；如用户指定物理光束传播或有限孔径衍射效应再调用 `zemax_run_pop`。若对比两套方案，确保波长、视场、切趾、像面采样与像素间距完全一致并保存方案快照。
4. **多波长色差评估**：若涉及多波长（如 405/488/532/638 nm），优先推荐三片式/双片式消色差胶合轴锥镜，对比单波长与复色主瓣中心偏移。
5. **输出要求**：用清晰中文汇报主瓣半高全宽（µm）、第一旁瓣比、主瓣/旁瓣能量占比与轴向有效焦深（mm），以及 1～2 条可执行调优建议。
