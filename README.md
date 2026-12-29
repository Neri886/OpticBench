# OpticBench · 光学设计与科研工作台

[![CI](https://github.com/Neri886/OpticBench/actions/workflows/ci.yml/badge.svg)](https://github.com/Neri886/OpticBench/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.10–3.12](https://img.shields.io/badge/Python-3.10%E2%80%933.12%20(CI%3A%203.10%20%26%203.12)-3776AB.svg)](#windows-快速开始)
[![Platform: Windows](https://img.shields.io/badge/Platform-Windows%20Desktop%20(WebView2)-0078D6.svg)](#windows-快速开始)

> **OpticBench** is a local Windows optical workbench and scientific AI agent harness for building optical prescriptions, running LensBench / Zemax OpticStudio simulations, comparing candidates, and tracing conclusions back to quantitative evidence.

[快速开始](#windows-快速开始) · [可以做什么](#可以做什么) · [使用手册](USAGE.md) · [科研规范](RESEARCH.md) · [安全说明](SECURITY.md) · [开源许可](#开源许可引用与免责声明)

---

## 可以做什么

| 场景 | 你能完成的工作 |
|---|---|
| 光路搭台与快速预览 | 在可视化光具座上增删元件、调整间距、导入序列 `.zmx` 处方，并通过内置 **Fast Rail** 交互式滑轨实时预览光束走势（快速几何估算，不替代引擎实算）。 |
| 双引擎深度仿真 | 接入本机 **LensBench** 运行工作台体检、光线追迹、点列图、色差、Huygens PSF 与自动化参数扫描；接入本机 **Ansys Zemax OpticStudio**（ZOS-API）开展 POP 物理光学传播与原生 PSF 分析。 |
| 多方案快照对比 | 保存不同光路版本的方案快照，加载 A/B 对比并自定义观测指标，支持图表滚轮缩放复核（快照对比用于快速初筛，不等同于受控验证）。 |
| AI 科研闭环分析 | 围绕实验目标提出方案、运行仿真与参数探索、复核定量指标与图像诊断结果，并把结论追溯到具体实算证据（详见[科研规范](RESEARCH.md)）。 |
| 项目与知识库沉淀 | 以项目为单位管理光路、会话与实验记录；支持全局/项目双层知识库、文献检索与附件读取，核对原文后沉淀可复用的光学与实验知识。 |
| 插件与技能扩展 | 支持接入自定义 Python/HTTP 插件、Skill、MCP 服务与自定义指标包，按实验室需求扩展工具与评价指标。 |

---

## Windows 快速开始

### 1. 环境准备

- **操作系统**：Windows（桌面端需 Edge WebView2 Runtime）
- **Python**：3.10 – 3.12（CI 在 Windows 上对 Python 3.10 与 3.12 运行全量测试，在 Linux 上对 Python 3.12 运行跨平台打包与离线核心单测）

### 2. 获取代码并启动

任选一种方式获取源码：

- **方式 A · Git 克隆**（推荐，便于应用内 Git 快进更新）：
  ```powershell
  git clone https://github.com/Neri886/OpticBench.git
  cd OpticBench
  ```
- **方式 B · Release 压缩包**：前往 [GitHub Releases](https://github.com/Neri886/OpticBench/releases) 下载对应版本的 **Source code (zip)** 并解压，进入包含 `requirements.txt` 的目录（Release 附件中的 `latest.json` 与 `OpticBench-update-v<version>.zip` 供应用内更新使用，不包含 Python 运行时或外部光学引擎）。

在项目根目录安装依赖并启动桌面端：

```powershell
python -m pip install -r requirements.txt
python launch_opticbench.pyw
```

也可双击 `OpticBench.vbs` 启动（请确认系统默认 Python 与安装依赖的环境一致）。需要 SciPy 拟合时可按需另装 `python -m pip install scipy`。

> **开发调试**：也可直接运行 `python -m uvicorn opticbench.server:app --host 127.0.0.1 --port 8000` 并访问 <http://127.0.0.1:8000/>（请勿绑定公网地址）。

---

## 开箱即用与外部前提

本仓库与发布包**不附带**外部光学引擎或商业厂商镜头库（如 Zemax `Stockcat` `.ZMF`）。首次安装后即可直接体验基础能力，按需再接入外部工具：

| 能力级别 | 包含功能 | 前提条件 |
|---|---|---|
| **零引擎立即可用** | 可视化光具座搭台、内置 **Fast Rail** 实时滑轨预览、7 件内置实验室轴锥镜（`OPTICBENCH_LAB`）、导入自有 `.zmx` 处方、项目管理与本地双层知识库 | 仅需安装本仓库 `requirements.txt` |
| **LensBench 仿真** | 工作台体检、完整光线追迹、点列图、色差、Huygens PSF 与自动化参数扫描 | 本机另行安装 LensBench，并使 `lb.exe` 位于 `PATH`、环境变量 `LENSBENCH_EXE` 或在界面弹窗中指定路径 |
| **Zemax 深度仿真** | ZOS-API Standalone 联动、POP 物理光学传播与原生 Huygens PSF；首次启动若检测到本机 `Stockcat` 目录会自动导入常见厂商 `.ZMF` 一次 | Windows 本机已安装并获授权的 Ansys Zemax OpticStudio（启用 ZOS-API） |
| **AI 助手与文献** | 对话式搭台、科研闭环分析与学术文献调研（外部模型与文献请求会将所需内容发往配置的外部接口） | 在右侧助手面板配置 OpenAI 兼容 API 与 Key（未配置时仅运行本地基础规则回退） |

---

## 更新与安全说明

- **应用内更新**：Git 克隆默认走 Git 快进更新（`--ff-only`）；免 Git 解压安装默认直连 GitHub Releases，按 `latest.json` 的 **SHA-256** 校验官方更新包（`OpticBench-update-v<version>.zip`）并自动保留本地 `data/`。网络受限更新失败时，界面会直接提供可点击的 GitHub 仓库/Releases 链接供离线 `.zip` 导入。
- **签名与镜像边界**：第三方镜像清单必须通过 Ed25519 签名认证；当前 [version.json](opticbench/version.json) 未预置 `release_public_key` 且发布工作流未配置签名私钥，因此未认证镜像清单会被自动拒绝（SHA-256 校验仅核对内容完整性，不等同于发布者签名认证）。
- **本机与沙箱边界**：服务默认仅监听 `127.0.0.1` 回环；Optical CodeAct 沙箱与外部插件/MCP 的完整安全模型与漏洞私密报告方式见 [安全政策](SECURITY.md)。

---

## 测试与参与贡献

在仓库根目录执行（需已安装 `ruff` 与 Node.js）：

```powershell
python -u -m unittest discover -s tests -p "test_*.py"
python -u -m tests.evals.runner --split all
ruff check --no-cache --target-version py310 --select F401,F811,F821,F841 opticbench/
node --check web/app.js
```

欢迎通过 [Issues](https://github.com/Neri886/OpticBench/issues) 和 Pull Request 参与改进，提交前请先阅读 [贡献指南](CONTRIBUTING.md) 与 [行为准则](CODE_OF_CONDUCT.md)。

## 文档索引

| 入口 | 内容 |
|---|---|
| [使用手册](USAGE.md) | 搭台、体检、对比、科研模式、Zemax 恢复与排错 |
| [科研规范](RESEARCH.md) | 冻结验证、对比协议、曝光记录与证据追溯 |
| [架构说明](docs/ARCHITECTURE.md) | 系统分层、调用链、持久化与恢复机制 |
| [扩展 SDK](docs/PLUGIN_AND_SKILL_SDK.md) · [插件目录](plugins/README.md) | Python/HTTP 插件、Skill、MCP 与自定义指标包 |
| [贡献指南](CONTRIBUTING.md) · [CI 工作流](.github/workflows/ci.yml) | 开发环境、测试顺序、双平台 CI 与发包预检 |
| [安全政策](SECURITY.md) · [行为准则](CODE_OF_CONDUCT.md) | 信任边界、更新验签模型与私密披露 |
| [变更记录](CHANGELOG.md) · [第三方声明](THIRD_PARTY_NOTICES.md) | 版本历史与第三方库/非随包资产声明 |
| [缺陷表单](.github/ISSUE_TEMPLATE/bug_report.yml) · [功能建议](.github/ISSUE_TEMPLATE/feature_request.yml) · [PR 模板](.github/PULL_REQUEST_TEMPLATE.md) | 社区协作模板 |

---

## 开源许可、引用与免责声明

- **开源许可**：本项目源代码采用 [MIT License](LICENSE) 开源。仓库内置的前端离线资源许可全文见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
- **学术引用**：如果在科研或工程工作流中使用了 OpticBench，可通过仓库根目录的 [CITATION.cff](CITATION.cff)（GitHub 页面右侧 **Cite this repository**）获取引用信息。
- **非关联与商标声明**：OpticBench 为独立开源项目，与 Ansys, Inc. / Zemax OpticStudio、LensBench、Thorlabs、Edmund Optics、Schott 等商业软件或厂商无任何隶属、赞助或背书关系；文中提及的所有第三方产品名称与商标均归其各自权利人所有。
