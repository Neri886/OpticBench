# OpticBench · 光学设计与科研工作台

**Python 3.10–3.12** · **Windows Desktop + WebView2** · [MIT License](LICENSE) · **Dual Optical Engines** · **Scientific Agent Harness**

## English overview / Quick facts

OpticBench is a local optical workbench for building prescriptions, comparing simulations and tracing scientific claims back to measurements. Use the interactive rail for fast exploration, then test candidates with LensBench or Zemax OpticStudio. The agent proposes experiments; host code checks the evidence. A fast preview is not a certified result.

- **Desktop:** Windows, Python and WebView2. Install dependencies below and run `python launch_opticbench.pyw`.
- **Engines:** external installations and applicable licenses are separate. Model calls and literature searches can send data off-device.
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
- **Release ZIP**：在 [GitHub Releases](https://github.com/Neri886/OpticBench/releases) 选择对应版本的 **Source code (zip)**，解压后进入包含 `requirements.txt` 的目录。当前[发布工作流](.github/workflows/release.yml)另上传 `latest.json` 和 `OpticBench-update-v<version>.zip`；不要把更新包当作含 Python 和引擎的安装器。

在项目根目录执行：

```powershell
python -m pip install -r requirements.txt
python launch_opticbench.pyw
```

也可双击 `OpticBench.vbs`，确保启动器与安装依赖使用同一环境。Windows 的 `pywin32` 用于沙箱 Job 资源限制；`pythonnet` 用于 Zemax。需要 SciPy 拟合时另装 `python -m pip install scipy`（未列入当前依赖，沙箱只开放部分接口）。

开发时可替代桌面入口，运行 `python -m uvicorn opticbench.server:app --host 127.0.0.1 --port 8000`，打开 <http://127.0.0.1:8000/>。不要绑定公网。配置引擎后，先完成一次[工作台体检](USAGE.md)，再配置 AI。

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
| [贡献指南](CONTRIBUTING.md) · [Windows CI](.github/workflows/ci.yml) | 开发、测试与构建 |
| [安全政策](SECURITY.md) · [行为准则](CODE_OF_CONDUCT.md) | 信任边界与报告 |
| [变更记录](CHANGELOG.md) · [许可](LICENSE) | 版本与授权 |
| [缺陷表单](.github/ISSUE_TEMPLATE/bug_report.yml) · [功能建议](.github/ISSUE_TEMPLATE/feature_request.yml) · [PR 模板](.github/PULL_REQUEST_TEMPLATE.md) | 参与协作 |
