# OpticBench 使用说明书

> **OpticBench** 是面向光学实验室的桌面应用：集**积木式光路搭台、样品池环境建模、双仿真引擎（LensBench + Zemax OpticStudio ZOS-API）、自动化敏感度扫描、可扩展指标专项包，以及基于 DeepSeek-Harness 微内核的开放式 AI 光学 Agent** 于一体。

---

## 目录

1. [环境准备与启动](#1-环境准备与启动)
2. [镜头库与联网模型导入](#2-镜头库与联网模型导入)
3. [工作台：积木式搭光路与样品环境](#3-工作台积木式搭光路与样品环境)
4. [单点体检、色差分析与双引擎自动化扫描](#4-单点体检色差分析与双引擎自动化扫描)
5. [Zemax OpticStudio 深度仿真与 POP Z-Scan](#5-zemax-opticstudio-深度仿真与-pop-z-scan)
6. [AI 光学助手（Harness 微内核 Agent）](#6-ai-光学助手harness-微内核-agent)
7. [开放扩展：自定义 Skills 与 Plugins 开发](#7-开放扩展自定义-skills-与-plugins-开发)
8. [常见错误码速查（`OB-*`）与故障排查](#8-常见错误码速查ob--与故障排查)

---

## 1. 环境准备与启动

### 1.1 运行环境
- **操作系统**：Windows 10 / 11（桌面窗口依赖系统自带 Edge WebView2）。
- **Python**：3.10+（推荐 3.12），执行一次依赖安装：
  ```powershell
  pip install -r requirements.txt
  ```
- **仿真引擎（双引擎可独立使用，互不强制依赖）**：
  - **Zemax OpticStudio（推荐深度仿真/POP）**：本机已安装 OpticStudio 且已安装 `pythonnet`，软件通过 `ZOSAPI_NetHelper.dll` 自动发现本机安装目录，按需连接、关闭时自动释放授权。
  - **LensBench（快速几何/色差引擎）**：默认路径 `E:\LensBench\bridge\lb.exe`，可通过环境变量 `LENSBENCH_EXE` 指定自定义路径；若离线或授权过期，纯 Python `.zmx` 导出、Zemax 面板与双引擎自动扫描仍可 100% 正常工作。

### 1.2 启动方式
- **原生桌面应用**：直接双击根目录的 `OpticBench.vbs` 即可无黑框弹出独立桌面窗口（自动置顶，单实例防重开；如需桌面快捷方式可运行 `powershell -ExecutionPolicy Bypass -File .\create_shortcut.ps1`）。
也可运行 `python launch_opticbench.pyw`。两个入口都启动同一个桌面应用：本机回环后端随窗口启动和退出，界面使用 pywebview + Edge WebView2，缓存位于 `data/webview2_cache`。窗口启动失败时请按弹窗提示修复依赖。

### 1.3 统一桌面与项目工作区（0.4.0）

拖动左右分隔条调整项目、光路和 AI 三栏宽度，双击还原。左栏可收起，点击顶部项目名重新展开。悬停元件间的箭头，点「＋」插入；「旁路」暂跳过元件但保留参数与间距。用「撤销 / 重做」回看修改。

- **交报告**：项目卡片点 📄 导出可离线打印的 HTML，按住 Shift 点击导出 Markdown。报告含处方、快轨、最近分析、方案、项目知识及有限的 AI 结论，不含完整日志。
- **迁移项目**：点 ⬇ 下载 `.obproj.zip`。侧栏「⬆ 导入」校验后新建并切换，不覆盖原项目。上限：压缩 50 MiB、解压 120 MiB、300 项。包内含会话、附件和项目局部知识库，不含全局知识库与 Spool；分享前检查敏感信息，只导入可信来源。
- **使用 AI**：SSE 流式显示回复；可添加多模态附件，切换全局光学知识库与项目局部知识库。按 Token 预算滚动压缩历史，超长工具输出写入 Spool，可用 `read_spool` 分段读取。Python 沙箱只读取显式指定的附件与暂存输出；还可接入 MCP 客户端、委派只读 Subagent。

首次启动自动创建“默认项目”。切换项目后，对比工具和 AI 接续该项目的记录。也可通过带 `X-OpticBench-Token` 的本机 API 管理。

1. 用 `GET /api/projects` 查看项目及活动 ID。用 `POST /api/projects` 提交名称 `name`；指定 `copy_from_id` 可独立复制原工作区、快照、对话和记忆。新建后通过 `POST /api/projects/{id}/activate` 切换并读取完整状态。
2. 在 `/api/projects/{id}` 下用 `PUT /workspace` 局部保存光路、分析和界面状态。AI 实际应用的光路及分析会自动保存，预览不覆盖原光路。大矩阵不作为原始实验数据归档。
3. AI 可用 `memory_save` 记录光学约束、已核实选型及仿真结论，用 `memory_search` 回顾，用 `memory_delete` 删除失效记录。通过 `/memories` 可检索、修改或置顶；每个项目最多 200 条，优先保留置顶项。
4. 长对话自动压缩，也可 `POST /session/compact`。摘要仅影响后续模型上下文，不删除原对话；`POST /session/clear` 清空项目对话，但保留光路、快照和长期记忆。项目数据在 `data/projects/`；删除项目前请先备份。

---

## 2. 镜头库与联网模型导入

点击工作台 **「＋ 添加元件」** 打开元件库弹窗，共提供 4 个入口：

1. **厂商现货库检索（支持 20,000+ 型号与 88 款专属轴锥镜）**
   - 类别下拉框已独立开设 **「轴锥镜 (Axicon)」** 分类，内含 Thorlabs / Asphericon / Eksma / Ross Optical 等厂商现货轴锥镜，以及 7 款实验室预置轴锥镜（含 3 片/2 片消色差胶合轴锥镜与 0.5°～10° 单片轴锥镜）。
   - 支持按焦距、口径、厂商与模糊关键词筛选；底部折叠面板可一键上传厂商 `.ZMF` / `.zip` 镜头包，或同步本机 Zemax `Stockcat` 目录（默认 `Documents\Zemax\Stockcat`，可用环境变量 `ZEMAX_STOCKCAT_DIR` 覆盖）。
2. **物镜 / 实验室基础件**
   - 快速插入理想等效物镜（倍率/管镜焦距/NA）、公式近似单透镜、参数化轴锥镜（自定义底角/厚度/口径）、平板滤光片、光阑、理想薄透镜。
3. **上传自有 `.zmx`**
   - 上传任意 Zemax 序列 `.zmx` 文件，自动识别并允许选择 **「拆分为独立元件载入整套光路」** 或 **「作为单个复合元件插入当前光路」**。
4. **🌐 联网搜/下载模型（当本地库缺型号时）**
   - 直接输入型号关键词联网搜索，或粘贴厂商页面 / `.zmx` / `.zmf` / `.zip` 链接，点击 **「⬇ 下载入库」** 即可自动追踪处方、校验有效性并永久写入本地 `data/catalog.sqlite`。
   - **可选搜索 API 加速**：配置以下任意环境变量即可获得更稳定快速的公网检索（不配置也可使用内置开源仓库与厂商直达检索）：
     - `TAVILY_API_KEY`（推荐，国内免翻墙且提供免费额度）
     - `SERPER_API_KEY` / `BRAVE_API_KEY` / `SEARXNG_URL`

---

## 3. 工作台：积木式搭光路与样品环境

1. **光源设置**：支持单/多波长（µm）、主波长选择、多视场角/物高、入瞳类型（EPD / NA / F#）、无穷远或有限物距、远心与无焦像方模式。
2. **元件链操作**：
   - 每个元件支持调整**前空气隙**、**一键左右翻转**、**设为光阑**、**装调误差（偏心 dx/dy、倾斜 tx/ty/tz，自动管理坐标断点）** 以及上下排序与删除。
3. **样品成像环境（培养皿 / 样品池）**：
   - 支持 **`空气`**、**`培养皿壁 + 溶液`**、**`直接液浸`** 三种模式，可调皿壁厚度/倾角/材料、溶液折射率 $n_d$ 与液内像面深度。
   - 支持一键执行 **「空气 vs 样品环境对比」**，直接列出 EFFL、BFL、RMS 弥散斑、Strehl 与色焦移的偏差 $\Delta$。
4. **导出处方**：顶部工具栏 **「⬇ 导出 .zmx」** 采用纯 Python 原生编译器，**不依赖 LensBench 登录状态**，导出的 `.zmx` 可直接在 Zemax OpticStudio 打开。

---

## 4. 单点体检、色差分析与双引擎自动化扫描

### 4.1 单点体检与原位视图
- 点击 **「▶ 运行系统体检」** 查看 2D 光路截面图（支持 1:1 物理比例与自适应纵轴切换）、Hexapolar 点列图、相干波动衍射光斑（Huygens PSF）以及通用/专项评价指标。
- 专项指标包支持折叠展开（内置**贝塞尔无衍射光束几何 + 波动层评价包**），并支持导入/导出免代码 `.obpack.json` 专项包。

### 4.2 高精度色差分析
- 支持自定义起止波长（如 405～660 nm）与步长（最细 1 nm），输出轴向焦移、衍射焦深带、EFFL/BFL、垂轴色差、固定像面 RMS/GEO、波前 OPD/Strehl、球色差与贝塞尔色漂移曲线，支持 CSV 导出。

### 4.3 自动化因素敏感度扫描（1D 曲线 / 2D 热力图）
- 可任意组合扫描轴：**元件偏心/倾斜/前间距、光源波长/孔径、样品皿壁厚/倾角/溶液折射率/液深、像面离焦**。
- **双引擎下拉选择**（位于扫描按钮左侧）：
  - **`自动 (LB优先→Zemax)`**：优先使用 LensBench，如检测到 LensBench 离线或授权过期，首点自动无缝切换至 Zemax OpticStudio 继续完成全部点位；
  - **`Zemax OpticStudio`**：直接调用本机 Zemax 引擎逐点扫描；
  - **`LensBench`**：强制使用 LensBench 引擎（适合跑贝塞尔专项自定义指标包）。
- **注意事项**：含轴锥镜的无衍射光路没有单一近轴焦点，扫描时请勾选 `rms_spot_um`、`strehl` 或贝塞尔专项指标，避免勾选单焦点专用的 `bfl_mm`（否则会清晰提示 `OB-SWEEP-301`）。

---

## 5. Zemax OpticStudio 深度仿真与 POP Z-Scan

> **无 Zemax 电脑也能正常使用**：OpticBench 启动时会自动检测本机是否安装了 Zemax OpticStudio（检查 `ZEMAX_DIR`、注册表 `ZemaxRoot` 及常见安装目录）。若未检测到，将自动关闭 Zemax 集成并隐藏顶部 Zemax 页签、扫描回退和 AI Zemax 工具，不产生任何报错。你随时可以通过顶部导航栏的 **「Zemax 开/关」** 开关手动切换（状态保存在 `data/app_settings.json`，也可通过环境变量 `OPTICBENCH_ENABLE_ZEMAX=0` 或 `1` 强制锁定）。

点击顶部导航栏切换至 **「Zemax 深度仿真」**（与工作台共享同一套光路）：

1. **按需连接与光路同步**
   - 支持 **Standalone（独立后台进程，推荐）** 与 **Interactive Extension（连接已打开的 OpticStudio 界面）** 两种模式。
   - 点击 **「⇄ 同步工作台光路到 Zemax」** 即可将当前积木光路无损写入 OpticStudio；也可直接上传外部 `.zmx` 文件（系统会自动补齐 `SCHOTT` / `CDGM` / `OHARA` 等常用玻璃库）。
   - 使用完毕后建议点击 **「断开连接」**（关闭窗口时也会自动安全释放 OpticStudio 授权）。
2. **原生核心复核 & 双引擎对比**
   - 一次运行输出 Zemax 原生 **Hexapolar 点列图（含 Airy 圆）、2D 波前 OPD 图、未归一化真 Strehl Huygens PSF、FFT/Huygens MTF、色焦移曲线（µm）**，并可并排生成 **Zemax vs LensBench 逐项对比表**。
3. **POP 物理光学传播（单平面 / 轴向多平面 Z-Scan）**
   - 内置 **「✦ 贝塞尔轴向扫描预设」** 与高斯/平顶入射光束配置。
   - 开启 **「启用轴向多平面 Z-Scan」** 后，后台异步执行多平面物理光学传播（带实时进度条与随时取消），输出：
     - 轴向截面热图 $I(x, z)$；
     - 主瓣半高全宽 $\text{FWHM}(z)$、峰值光强与第一旁瓣比随轴向位置变化曲线；
     - 滑块式 2D 截斑 + 中心 1D 剖面交互浏览器与 CSV 导出。

---

## 6. AI 光学助手（Harness 微内核 Agent）

点击右上角 **「✦ AI 助手」** 展开右侧固定抽屉（对话区独立滚动，输入框自适应多行高度，`Enter` 发送、`Shift+Enter` 换行，支持选中复制与单条复制）。

### 6.1 配置模型 API 与思考强度
1. 点击 AI 抽屉顶部 **「⚙ API」**，填入任意 OpenAI 兼容接口（如 DeepSeek、OpenAI、硅基流动、本地 Ollama/vLLM 等；本地接口 Key 可留空）。
2. 点击 **「🔌 测试连接」** 或 **「✓ 测试并保存」**，系统会实时探测接口可用性并给出明确的中文诊断（401 鉴权 / 404 路径或模型名 / 429 限流 / 超时等）。
3. 底部可按需调节 **🧠 思考强度**（`默认` / `关闭` / `低` / `中` / `高` / `极高`），推理过程折叠在「💭 思考过程」中；勾选 **「⚡ 自动同步面板」** 后，AI 搭好的光路、仿真结果、新加载的专项包和入库模型会直接同步刷新到主界面（支持一键撤回）。

### 6.2 AI 已接入的全站 20 项能力
- **光路搭台与改台**：查本地 20,000+ 元件库 → 直接搭台/改台/调像面/改样品池 → 导出 `.zmx`。
- **联网补库**：本地库搜不到某型号时，自动联网检索厂商页面或 `.zmx` 下载入库，或读取网页规格书参数建模入库。
- **双引擎仿真与分析**：自主调用 LensBench 体检、空气 vs 样品对比、色差扫描、1D/2D 参数扫描、Zemax 核心复核与 Zemax POP Z-Scan。
- **指标专项包共创**：和你讨论确定评价指标公式后，直接热创建并加载 `.obpack.json` 专项包并立即运行评估。
- **光学解析速算与技能管理**：支持艾里斑/高斯束腰/瑞利长度/轴锥镜焦深解析速算，并可读取或沉淀新的 `SKILL.md`。

### 6.3 典型对话示例
- `帮我搭建一套 532nm 入瞳 4mm、2° 轴锥镜 + f=150mm 和 f=40mm 组成 4f 缩束的光路，用 Zemax 跑核心复核和 POP 轴向扫描`
- `本地库如果没有 Thorlabs AC254-075-A，帮我在网上搜一下下载模型并加入元件库`
- `/tolerance-sweep-analysis 扫描第一片透镜 Y 方向倾斜 ±1° 对弥散斑和 Strehl 的影响`
- `按我们刚讨论的公式建一个贝塞尔光束专项评价包，热加载并分析当前光路`

---

## 7. 开放扩展：自定义 Skills 与 Plugins 开发

点击 AI 助手顶部 **「⚡ 扩展」** 打开 **Harness 开放扩展中心**，包含三大模块：

### 7.1 开放插件（`plugins/` 目录）
- **Python SDK 插件**：在 `plugins/` 放入任意 `my_plugin.py` 或 `my_plugin/plugin.py`，定义 `PLUGIN_META` 与 `register(ctx)` 即可通过 `ctx.register_tool(...)` 注册新工具、`ctx.on(...)` 挂载生命周期钩子（`before_turn` / `before_tool_call` / `after_tool_call` / `after_turn` / `on_error`），详见 [plugins/README.md](plugins/README.md) 与内置示例 [plugins/optical_calculator_example.py](plugins/optical_calculator_example.py)。
- **零代码 HTTP / Webhook 插件**：放入 `plugins/*.plugin.json` 即可把外部微服务或实验室电控设备 API 暴露为 AI 工具。
- 支持在扩展中心里**热挂载 / 热卸载**（卸载时自动清理该插件注册的全部工具与钩子，无状态残留）及一键 **「↻ 热重载外部插件」**。

### 7.2 开放技能（`skills/*/SKILL.md` 目录）
- 采用标准 YAML Frontmatter + Markdown 格式，支持**关键词自动激活**或直接在对话框输入 `/技能名` 显式调用：
  - `lab-beam-diagnostics`：上传未饱和相机图（PNG/JPEG/WEBP/BMP/TIFF，需 Pillow）或无表头二维强度 CSV/TSV，输入「实拍光斑诊断，目标面每像素 1.2 µm」。工具 `analyze_lab_beam_image` 给出主瓣 FWHM、暗环、旁瓣、椭圆率与不对称度；未标定时用 px。先核对轴锥 Nyquist 采样和 PSF 窗口警告，再和同波长、同探测面的 Huygens / POP 对比。空心环不当作中心主瓣，排障建议须逐项复测。
  - `bessel-beam-design`：轴锥镜贝塞尔光束设计与 POP 评估流程
  - `web-lens-sourcing`：本地缺件时的联网检索与模型入库流程
  - `tolerance-sweep-analysis`：装调公差与敏感度扫描流程
- 可在扩展中心在线新建、编辑、启停、删除或重新扫描，也可让 AI 助手调用 `create_skill` 自动沉淀团队 SOP。

### 7.3 Append-Only 会话日志
- 项目对话从 `data/projects/<id>/session.jsonl` 恢复，模型读取压缩摘要和此后的对话、工具执行摘要。清空项目对话不删除下述独立诊断日志。
- 所有对话的技能激活、工具调用参数、耗时与输出自动追加记录到 `data/sessions/*.jsonl`，可在 **「📜 会话日志」** 中随时回放排障。

---

## 8. 常见错误码速查（`OB-*`）与故障排查

所有核心报错均采用 `[OB-模块-编号 | #6位追踪号]` 格式，完整堆栈自动记录于 `data/opticbench_errors.jsonl`（接口 `GET /api/errors/recent` 可查询最近记录）：

| 错误码 | 含义 | 推荐处理方式 |
| :--- | :--- | :--- |
| `OB-SWEEP-101` | 扫描参数或观测指标校验失败 | 检查扫描起止范围、点数（≥2）及无焦模式禁用指标 |
| `OB-SWEEP-201` | LensBench 授权过期或离线不可用 | 将扫描栏引擎切为 **Zemax OpticStudio**，或在终端执行 `lb login` 刷新授权 |
| `OB-SWEEP-202` | Zemax 引擎扫描连接或计算失败 | 确认本机 OpticStudio 可正常启动且授权未被占用 |
| `OB-SWEEP-301` | 全部扫描点未产出有效数值 | 检查所选指标是否适用当前光路（如轴锥镜不适用单焦点 `bfl_mm`） |
| `OB-SWEEP-500` | 自动化扫描内部未预期异常 | 凭 `#追踪号` 查看 `data/opticbench_errors.jsonl` 堆栈 |
| `OB-LB-201` / `500` | LensBench 引擎不可用或运行异常 | 检查 `lb.exe` 路径与登录态，或改用 Zemax 深度仿真面板 |
| `OB-ZMX-201` / `500` | Zemax ZOS-API 连接或计算异常 | 检查 `pythonnet` 安装及 OpticStudio 进程状态，尝试断开重连 |
| `OB-ZMX-403` | Zemax 集成开关已关闭 | 如本机已安装 OpticStudio，请在顶部导航栏打开「Zemax」开关；否则请使用 LensBench 引擎 |
| `OB-AI-500` | AI 助手请求或执行异常 | 检查「⚙ API」配置测试结果，或查看 `data/sessions/` 日志 |
| `OB-WEB-400` | 联网检索或在线模型导入失败 | 确认 URL 为公开可访问的 `.zmx`/`.zmf`/`.zip` 或厂商页；国内建议配置 `TAVILY_API_KEY` |
