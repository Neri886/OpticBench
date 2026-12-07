# OpticBench — 实验室可视化光路搭台、双引擎仿真与开放式 AI 光学工作台

面向光学实验室的 Windows 桌面 / 本地 Web 一体化平台：支持**积木式光路搭建、88 款轴锥镜与 20,000+ 现货镜头库、联网光学模型下载入库、样品培养皿环境建模、LensBench + Zemax OpticStudio (ZOS-API / POP Z-Scan) 双仿真引擎、双引擎 1D/2D 自动化参数扫描、可扩展专项指标包，以及基于 DeepSeek-Harness 微内核架构的开放式 AI 光学 Agent（支持热插拔 Plugins 与 `SKILL.md`）**。

> 完整操作指南、AI 提示词示例、插件/Skill 开发方式与错误码速查请直接阅读 👉 [**USAGE.md（详细使用说明书）**](USAGE.md)

## 环境要求

- Windows 10/11（桌面模式依赖系统自带 Edge WebView2）
- Python 3.10+（推荐 3.12）
- 仿真引擎（可独立使用）：
  - **Zemax OpticStudio**（用于深度仿真、POP 物理光学传播与 Zemax 扫描，需本机已安装 OpticStudio 及 `pythonnet`）
  - **LensBench**（可选，默认 `E:\LensBench\bridge\lb.exe`，可用环境变量 `LENSBENCH_EXE` 覆盖）

安装 Python 依赖：

```powershell
pip install -r requirements.txt
```

## 快速启动

### 方式一：原生桌面应用（推荐）

直接双击根目录下的 [`OpticBench.vbs`](OpticBench.vbs) 即可无黑框启动并置顶显示独立桌面窗口（100% 本地离线静态资源）。

如需生成桌面快捷方式：

```powershell
powershell -ExecutionPolicy Bypass -File .\create_shortcut.ps1
```

### 方式二：命令行 + 浏览器模式

```powershell
python run_opticbench.py
```

启动后访问 `http://127.0.0.1:8765`。

## 核心能力一览

1. **积木式光路搭台与样品环境建模**：支持单/多波长光源、多视场、内置 7 款实验室单片/消色差胶合轴锥镜，并支持导入外部厂商商业现货镜头库（导入 Thorlabs/Edmund/Asphericon 等 `.ZMF` 后可扩展至 20,000+ 型号与 88+ 轴锥镜）、理想物镜/基础件、上传 `.zmx` 自动拆系统、以及 **空气 / 培养皿+溶液 / 直接液浸** 三模式一键对比。

> **说明（关于外部厂商镜头库数据）**：为尊重第三方版权并保持发布包轻量，本仓库与 `OpticBench.zip` 不捆绑商业厂商 `.ZMF` 数据库。首次在新机器启动时自动包含 7 款内置轴锥镜；在界面点击「＋ 添加元件」即可一键同步本机 Zemax `Stockcat`、上传厂商 `.ZMF`/`.zip` 或通过「🌐 联网搜/下载模型」按需入库。
2. **双引擎深度仿真（LensBench + Zemax OpticStudio ZOS-API）**：
   - 纯 Python 原生 `.zmx` 编译器（完全不依赖 LensBench 登录状态）；
   - Zemax 原生核心复核（Hexapolar 点列图 + Airy 圆、2D 波前 OPD、真 Strehl Huygens PSF、FFT/Huygens MTF、色焦移）与 **Zemax vs LensBench 并排对比表**；
   - Zemax 异步 **POP 物理光学传播与轴向多平面 Z-Scan**（$I(x,z)$ 热图、$\text{FWHM}(z)$ 演化曲线、2D/1D 交互剖面与 CSV 导出）。
3. **1 nm 高精度色差分析 & 双引擎 1D/2D 自动化参数扫描**：支持任意元件偏心/倾斜/间距与样品皿参数扫描，内置 **自动回退引擎（LensBench → Zemax）** 与统一错误码追踪（`OB-SWEEP-*`）。
4. **DeepSeek-Harness 微内核 AI 光学 Agent**：
   - 20 项全站工具（搭台、双引擎仿真、POP、色差、扫描、专项包热创建、联网找镜头与下载入库、解析速算、技能管理）；
   - 6 档模型思考强度调节、连接实测诊断、多行自适应输入框、可复制 Markdown 干净中文输出与 Append-Only JSONL 会话日志；
   - **开放扩展生态**：支持热插拔外部 Python / HTTP 插件（见 [`plugins/README.md`](plugins/README.md)）与可复用 Markdown Skills（`skills/*/SKILL.md`）。

## 运行测试

```powershell
python tests\test_golden.py
python tests\test_v2_gates.py
python tests\test_zemax_engine.py
python tests\test_ai_agent.py
python tests\test_harness_and_sweep.py
```
