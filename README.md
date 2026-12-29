# OpticBench · 光学设计与科研工作台

**Python 3.10–3.12** · **Windows Desktop + WebView2** · [MIT License](LICENSE) · **Dual Optical Engines** · **Scientific Agent Harness**

## English overview / Quick facts

OpticBench is a local optical workbench for building prescriptions, comparing simulations, and tracing scientific claims back to quantitative measurements. Start immediately with the built-in Fast Rail preview, 7 built-in axicons, and `.zmx` import—then validate candidates with LensBench or Ansys Zemax OpticStudio. The AI agent proposes experiments; host code verifies the evidence. A fast preview is never a certified result.

- **Desktop:** Windows, Python 3.10–3.12, and Edge WebView2. Install dependencies below and run `python launch_opticbench.pyw`.
- **Engines & privacy:** External optical engines and commercial lens catalogs are not bundled (see [Third-Party Notices](THIRD_PARTY_NOTICES.md)). External LLM calls and literature searches send requests off-device.
- **Start here:** [Usage](USAGE.md) · [Research protocol](RESEARCH.md) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md)

## 可以做什么

| 工作 | 操作与边界 |
|---|---|
| 搭光路 | 在可视化光具座编辑元件与间距，拖动交互式滑轨看快速预览，再运行体检。可导入序列 `.zmx`。 |
| 选引擎 | 自动查找 LensBench 的 `lb.exe`；Zemax 通过 ZOS-API Standalone 独立工作进程运行，受管事务采用单写者、基线回读和异常锁止。 |
| 比方案 | 保存方案快照，载入 A/B，选择指标并用滚轮缩放比较图（`scrollZoom`）。快照比较不是受控实验。 |
| 做研究 | Phase A 用 Optical CodeAct 探索；以十项哈希的 `ResearchSnapshot` 冻结，Phase B 做确认。跨修订 `ExposureRecord` 记录已看条件，Claim–Evidence Graph 追溯结论。五角色指标、`ComparisonContract` 和 L1/L2 确定性图像诊断约束解释。 |
| 积累知识 | SQLite + FTS5 全局与项目双层知识库；检索论文、读取附件，核对原文后入库。 |
| 扩展 | Harness 微内核接入 Python/HTTP 插件、Skill、MCP 和自定义指标包。 |

```mermaid
flowchart TD
  UI["WebView2 / 浏览器"] --> API["本机 FastAPI"]
  API --> H["Harness · 工具策略与审批"]
  API --> E["光学服务"]
  H --> X["插件 / Skill / MCP"]
  H --> R["科研控制器 · 合同与证据"]
  H --> B["CodeAct 沙箱与能力代理"]
  B --> F["Fast Rail"]
  R --> E
  E --> L["LensBench worker"]
  E --> Z["Zemax 单写者事务 / worker"]
  R --> S["实验清单与数据分片"]
  H --> K["项目 / 全局知识库"]
```

## Windows 快速开始

准备 Python 3.10–3.12 和 Edge WebView2 Runtime。二选一获取源码：

- **Git**：在目标父目录运行：
  ```powershell
  git clone https://github.com/Neri886/OpticBench.git
  cd OpticBench
  ```
- **Release ZIP**：在 [GitHub Releases](https://github.com/Neri886/OpticBench/releases) 下载对应版本的 **Source code (zip)**，解压后进入包含 `requirements.txt` 的目录。当前[发布工作流](.github/workflows/release.yml)还会上传用于应用内更新的 `latest.json` 与 `OpticBench-update-v<version>.zip`；更新包仅含源码与前端资源，不是附带 Python 或光学引擎的安装器。

在项目根目录执行：

```powershell
python -m pip install -r requirements.txt
python launch_opticbench.pyw
```

也可双击 `OpticBench.vbs` 启动（请确保系统默认 Python 与安装依赖的环境一致）。`requirements.txt` 中的 `pywin32`（沙箱 Job 资源限制）与 `pythonnet`（Zemax ZOS-API 集成）均带有 `sys_platform == "win32"` 平台条件，仅在 Windows 上安装。需要 SciPy 拟合时可另装 `python -m pip install scipy`（未列入默认依赖，沙箱仅开放白名单接口）。

开发调试时也可直接启动后端：`python -m uvicorn opticbench.server:app --host 127.0.0.1 --port 8000`，再访问 <http://127.0.0.1:8000/>（请勿绑定到公网地址）。配置外部引擎后，建议先运行一次[工作台体检](USAGE.md)，再配置 AI 助手。

## 无外部引擎起步与数据边界

本仓库和发布压缩包**不附带** LensBench (`lb.exe`)、Zemax OpticStudio 或商业厂商 `.ZMF` 镜头库（如 Zemax `Stockcat`）。首次安装后即使尚未配置外部引擎，也可直接体验：

- **立即可用**：可视化光具座搭台、内置 **Fast Rail** 实时交互式滑轨追迹预览、7 个内置实验室轴锥镜（`OPTICBENCH_LAB`）、导入自有 `.zmx` 处方、项目管理与本地双层知识库。
- **需配置外部条件**：
  - 完整光线追迹、点列图、色差、Huygens PSF 与自动化扫描：需本机另行安装 LensBench（使 `lb.exe` 位于 `PATH`、环境变量 `LENSBENCH_EXE` 或在界面弹窗中指定路径）；
  - Zemax 深度仿真（POP / 原生 Huygens PSF）：需本机 Windows 已安装并获授权的 Ansys Zemax OpticStudio（启用 ZOS-API）；若本机存在 Zemax `Stockcat` 目录，首次启动时会自动导入常见厂商 `.ZMF` 一次；
  - AI 助手对话与智能搭台：需在右侧助手面板配置可用的 OpenAI 兼容模型接口与 API Key（未配置时仅运行本地基础规则回退）。
- **科学边界**：内置 Fast Rail 仅作交互式几何快速估算，**不可替代** LensBench / Zemax 实算或科研模式下的冻结验证。

## 更新与信任

解压安装默认可直连 GitHub Releases 或导入可信离线 `.zip`，无需自行设置签名。Git 克隆默认走 Git 快进更新。镜像清单必须通过 Ed25519 认证：已安装版本的 [version.json](opticbench/version.json) 要预置 `release_public_key`，发布工作流也要配置签名。**当前公钥为空，工作流未注入签名密钥，未认证镜像清单会被拒绝。** SHA-256 校验不等于发布者认证。详见[安全说明](SECURITY.md)。

Optical CodeAct 使用 AST 检查、受限内建函数、审计钩子和可用的 Job/RLIMIT 限制；不是隔离恶意原生代码的虚拟机。

## 测试与评估

从仓库根目录执行，需另备 Ruff 和 Node.js。评估入口为 [runner.py](tests/evals/runner.py)。

```powershell
python -u -m unittest discover -s tests -p "test_*.py"
python -u -m tests.evals.runner --split all
ruff check --no-cache --target-version py310 --select F401,F811,F821,F841 opticbench/
node --check web/app.js
```

## 文档索引

| 入口 | 内容 |
|---|---|
| [使用手册](USAGE.md) | 从搭台到更新、排错 |
| [科研规范](RESEARCH.md) | 冻结、验证、比较、证据 |
| [架构](docs/ARCHITECTURE.md) | 调用链、持久化与恢复 |
| [扩展 SDK](docs/PLUGIN_AND_SKILL_SDK.md) · [插件目录](plugins/README.md) | 工具、技能、MCP、指标 |
| [贡献指南](CONTRIBUTING.md) · [CI 工作流](.github/workflows/ci.yml) | 开发、测试、双平台 CI 与构建 |
| [安全政策](SECURITY.md) · [行为准则](CODE_OF_CONDUCT.md) | 信任边界与报告 |
| [变更记录](CHANGELOG.md) · [许可](LICENSE) · [第三方声明](THIRD_PARTY_NOTICES.md) | 版本、授权与内置库声明 |
| [缺陷表单](.github/ISSUE_TEMPLATE/bug_report.yml) · [功能建议](.github/ISSUE_TEMPLATE/feature_request.yml) · [PR 模板](.github/PULL_REQUEST_TEMPLATE.md) | 参与协作 |
