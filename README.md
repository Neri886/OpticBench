# OpticBench — 实验室可视化光路搭台、双引擎仿真与开放式 AI 光学工作台

面向光学实验室的 Windows 桌面应用：支持**积木式光路搭建、88 款轴锥镜与 21,000+ 现货镜头库、联网光学模型检索与入库、样品培养皿环境建模、LensBench + Zemax OpticStudio (ZOS-API / POP Z-Scan) 双仿真引擎、双引擎 1D/2D/3D 自动化参数扫描、可导出代码规则的可扩展专项指标包、界面一键检测更新，以及基于 DeepSeek-Harness 微内核架构的开放式 AI 光学 Agent（支持热插拔 Plugins 与 `SKILL.md`）**。

> 完整操作指南、AI 提示词示例、插件/Skill 开发方式与错误码速查请阅读 👉 [**USAGE.md（详细使用说明书）**](USAGE.md)

---

## 环境要求

- **操作系统**：Windows 10 / 11（桌面模式依赖系统自带 Edge WebView2）
- **Python**：**原生兼容 Python 3.10（含 3.10.11）– 3.12**（若本机已有 3.10+ / Conda 环境且受安全策略限制无法升级，无需升级，直接复用即可；若未加入 PATH，可通过环境变量 `OPTICBENCH_PYTHON` 指定 `python.exe` / `pythonw.exe` 路径）
- **Git**（推荐）：用于拉取代码与界面顶部「一键检测更新」
- **仿真引擎**（按需配置，可独立使用）：
  - **LensBench**（推荐日常仿真与快速扫描）：默认路径 `E:\LensBench\bridge\lb.exe`，可通过环境变量 `LENSBENCH_EXE` 指定自定义位置
  - **Zemax OpticStudio**（可选，用于深度复核、POP 物理光学传播与 Zemax 扫描）：需本机已安装 OpticStudio 及 `pythonnet`

---

## 新电脑完整安装步骤（Windows）

### 第 1 步：安装 Python 与 Git

在 PowerShell 中可直接用 `winget` 一键安装（若本机已有可跳过）：

```powershell
# 安装 Python 3.12（推荐）
winget install -e --id Python.Python.3.12

# 安装 Git（用于克隆仓库与后续一键更新）
winget install -e --id Git.Git
```

> **重要**：安装完成后**必须关闭并重新打开一个新的 PowerShell 窗口**，再运行下方命令验证环境变量已生效：
>
> ```powershell
> where.exe pythonw
> python --version
> git --version
> ```
>
> 若系统弹出 Microsoft Store 提示，请到 Windows「设置 → 应用 → 高级应用设置 → 应用执行别名」中关闭 `python.exe` / `python3.exe`。

### 第 2 步：获取 OpticBench

#### 方式 A：通过 Git 克隆（推荐，支持界面一键检查/拉取更新）

```powershell
git clone https://github.com/Neri886/OpticBench.git
cd OpticBench
```

#### 方式 B：解压发布包 `OpticBench.zip`（离线开箱即用）

直接将 `OpticBench.zip` 解压到本地目录（例如 `D:\Neri\OpticBench`）。

> **关于本地镜头库 (`data/catalog.sqlite`)**：
> - `OpticBench.zip` 发布包已内置整理好的 21,000+ 现货镜头库（`data/catalog.sqlite`），解压即用；
> - Git 仓库默认不跟踪 `data/`（避免把本地凭据、会话日志和大型数据库提交进历史）。使用 `git clone` 首次部署时，可从发布包或旧电脑复制 `data\catalog.sqlite` 到新目录的 `data\` 下，或在软件内点击「＋ 添加元件」同步本机 Zemax `Stockcat` / 导入 `.ZMF` / 使用「🌐 联网搜/下载模型」。
>
> **从旧目录迁移 `data/` 到新目录（PowerShell 示例）**：
> ```powershell
> Copy-Item D:\Neri\OpticBench_old\data D:\Neri\OpticBench\data -Recurse -Force
> ```
> *(注意：源路径末尾不要加 `\*`，否则目标 `data` 目录尚未存在时会报 `CopyContainerItemToLeafError`。)*

### 第 3 步：安装 Python 依赖

进入项目根目录后，使用 **`python -m pip`** 安装（确保与 `OpticBench.vbs` 调用的是同一个 Python 解释器；国内环境推荐清华镜像源）：

```powershell
# 标准安装（包含 Zemax ZOS-API 所需的 pythonnet）
python -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt
```

如果本机**不需要 Zemax**，或某些 Python 版本安装 `pythonnet` 报错，可仅安装核心依赖：

```powershell
python -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple fastapi uvicorn pydantic httpx numpy python-multipart pywebview
```

安装完成后可快速自检核心模块：

```powershell
python -c "import fastapi, uvicorn, webview, httpx, numpy; print('Dependencies OK')"
```

### 第 4 步：配置 LensBench 仿真引擎（全自动发现，无需手配环境变量）

1. 将完整的 **`bridge/`** 目录整体拷贝到本机任意磁盘位置（例如 `D:\LensBench\bridge\`）。**注意**：不能只拷贝单个 `lb.exe`，必须保留同目录下的 `engine/`、`python311.dll`、`libssl-3-x64.dll` 等全部依赖文件。
2. **启动 OpticBench 后会自动检索本机固定磁盘定位 `lb.exe` 并记住路径**，后续启动 0 毫秒直连；你也可以随时点击顶部状态栏的引擎状态胶囊，手动「🔍 扫描本机查找 lb.exe」或直接填入路径热切换（也继续兼容 `LENSBENCH_EXE` 环境变量覆盖）。

---

## 启动方式

### 方式一：原生桌面应用

直接双击根目录下的 [`OpticBench.vbs`](OpticBench.vbs) 即可无黑框启动并置顶显示独立桌面窗口（100% 本地离线静态资源）。

如需在桌面创建快捷方式：

```powershell
powershell -ExecutionPolicy Bypass -File .\create_shortcut.ps1
```

也可运行 `python launch_opticbench.pyw`。两个入口都启动同一个桌面应用：本机回环后端随窗口启动和退出，界面使用 pywebview + Edge WebView2，缓存位于 `data/webview2_cache`。窗口启动失败时请按弹窗提示修复依赖。

### 项目工作区与长期记忆

首次启动自动创建“默认项目”。切换项目后，对比工具和 AI 接续该项目的记录。可从左侧项目栏管理，也可使用带 `X-OpticBench-Token` 的本机 API 管理。

每个项目独立保存光路、分析摘要、界面状态、方案快照、AI 对话和长期记忆。复制项目会一并复制这些数据，之后互不影响。可让 AI 记住设计约束和已验证的仿真结论；清空对话不会清除这些记忆。详见 [使用手册](USAGE.md)。

---

## 日常更新（自动分流：普通用户免 Git 一键更新 / 协作开发者 Git 快进同步）

点击顶部右侧的 **版本状态胶囊按钮** 即可安全更新（全程严格保护本地 `data/` 与 `.venv/`）：

- **压缩包部署（普通开源用户，免 Git / 免登录）**：自动走内置的 **GitHub Releases + 国内加速镜像自动回退**（`ghfast.top` / `gh-proxy.com` / `ghproxy.net`），强制校验 SHA-256，点击「🔍 检查更新」→「⬇ 一键下载更新」→「↻ 立即重启应用生效」。
- **Git 克隆部署（作者与受邀协作老师维护测试）**：目录包含 `.git` 时自动切换为 **Git 模式**，直接复用本机 Git 凭据连接私有或公开仓库，执行 `git fetch` 与安全的 `git pull --ff-only`（有未提交修改自动阻止覆盖）。
- **离线更新包 / 自定义更新源（断网或内网兜底）**：展开更新弹窗底部的「⚙ 高级选项」，支持直接导入本地 `OpticBench-update-v*.zip` 或填写自定义只读 `latest.json` 地址。

> **维护者自动发版**：已配置 [`.github/workflows/release.yml`](.github/workflows/release.yml)，更新 `opticbench/version.json` 版本号并推送标签即可全自动构建并发布 GitHub Release：
> ```powershell
> git tag v0.4.0
> git push origin main --tags
> ```
> 本地手工构建三件套（完整包 + 轻量更新包 + `latest.json`）：`python scripts/build_release.py`。

---

## 常见启动报错速查

| 现象 / 报错信息 | 常见原因 | 解决方法 |
| --- | --- | --- |
| 弹出 Windows Script Host 错误 **`80070002`** 或 **`Python Not Found`** | 找不到 `pythonw.exe`（未安装 Python，或受限主机上的已有 Python 3.10+ / Conda 未加入 PATH） | 1. 新机安装 Python 3.10–3.12 并勾选 Add to PATH；<br>2. 受限服务器若已有 Python（如 3.10.11 / Conda），直接执行 `setx OPTICBENCH_PYTHON "你的路径\pythonw.exe"`，无需升级即可双击启动 |
| 启动异常：**`No module named 'uvicorn'`**（或 `fastapi` / `webview`） | 1. 尚未安装依赖；<br>2. 本机装了多个 Python，`pip` 装到的环境与 `OpticBench.vbs` 调用的 `pythonw.exe` 不是同一个 | 先运行 `where.exe pythonw` 记下第一行路径，再用该路径同目录的 `python.exe` 安装依赖，例如：<br>`& "C:\...\Python312\python.exe" -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt` |
| 界面提示**未找到 lb.exe / 连接不上 LensBench** | 本机未放置完整 `bridge/` 目录，或目录被移动 | 确认完整拷贝了 `bridge/`（含 `engine/` 与运行 DLL），点击顶部状态栏的引擎状态按钮 →「🔍 扫描本机查找 lb.exe」即可自动定位并热重连 |
| 首次连接 LensBench 等待时间较长（约 30–60 秒） | LensBench 冷启动首次预热 | 正常现象，界面会显示实时预热秒数，完成后后续仿真秒级响应 |
| 提示**`git` 无法识别为 cmdlet/程序** | 未安装 Git 或安装后未重开终端 | 执行 `winget install -e --id Git.Git` 并关闭重开 PowerShell |

> 更多运行日志位于项目目录的 `data\opticbench_desktop.log`。

---

## 0.4.0 · 统一桌面工作台

- 三栏可拖动调宽，左侧项目栏可折叠。悬停光路间隙插入元件，旁路保留间距，支持撤销 / 重做。
- 全局光学知识库与项目局部知识库分离。AI 支持 SSE 流式回复、多模态附件、按 Token 预算滚动压缩、长输出暂存（Spool）、Python 沙箱、MCP 客户端与只读 Subagent。
- 轴锥分析提供 Nyquist 采样与 PSF 窗口保护。上传实拍照片或二维 CSV/TSV，用 `lab-beam-diagnostics` 对照 Huygens / POP 排查光斑。
- 项目卡片 **📄** 下载离线 HTML 报告，Shift + 点击下载 Markdown；**⬇** 导出 `.obproj.zip`，侧栏 **⬆ 导入** 恢复为独立新项目。

## 核心能力一览

1. **积木式光路搭台与样品环境建模**：支持单/多波长光源（含权重）、多视场（角度 / 物高 / 近轴像高 / 实际像高）、内置 7 款实验室单片/消色差胶合轴锥镜、21,000+ 商用现货镜头库导入与检索、上传 `.zmx` 自动拆系统、以及 **空气 / 培养皿+溶液 / 直接液浸** 三模式一键对比。
2. **双引擎深度仿真（LensBench + Zemax OpticStudio ZOS-API）**：
   - 纯 Python 原生 `.zmx` 编译器（完全不依赖 LensBench 登录状态）；
   - Zemax 原生核心复核（Hexapolar 点列图 + Airy 圆、2D 波前 OPD、真 Strehl Huygens PSF、FFT/Huygens MTF、色焦移）与 **Zemax vs LensBench 并排对比表**；
   - Zemax 异步 **POP 物理光学传播与轴向多平面 Z-Scan**（$I(x,z)$ 热图、$\text{FWHM}(z)$ 演化曲线、2D/1D 交互剖面与 CSV 导出）。
3. **透明可审的指标规则 & 1D/2D/3D 自动化参数扫描**：支持分波长通用指标与贝塞尔等专项指标包，所有指标均可在界面查看带中文物理量释义的等效 Python 计算规则并一键导出 `.py`；支持双元件耦合偏差的 3D 曲面/网格与热图扫描。
4. **DeepSeek-Harness 微内核 AI 光学 Agent**：
   - 全站工具闭环（搭台、双引擎仿真、POP、色差、扫描、专项包热创建、规则自查、联网找镜头/解析 PDF 规格书与下载入库、解析速算、技能管理）；
   - 6 档模型思考强度调节、连接实测诊断、独立 DPAPI 加密凭据、实时进度与可中断取消；
   - **开放扩展生态**：支持热插拔外部 Python / HTTP 插件（见 [`plugins/README.md`](plugins/README.md)）与可复用 Markdown Skills（`skills/*/SKILL.md`）。

## 运行测试

```powershell
python tests\test_golden.py
python tests\test_v2_gates.py
python tests\test_zemax_engine.py
python tests\test_ai_agent.py
python tests\test_harness_and_sweep.py
python tests\test_audit_fixes.py
```
