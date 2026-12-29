# 贡献 OpticBench

先在 [上游仓库](https://github.com/Neri886/OpticBench) 说明要解决的问题和可复现的验收条件。涉及安全问题请走[私下披露](SECURITY.md)，协作遵循[行为准则](CODE_OF_CONDUCT.md)。

## 开发环境

从仓库根目录使用 Python 3.10–3.12 和 Node.js。在 Windows PowerShell：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m pip install ruff
```

桌面调试需要 Windows 和 WebView2，入口见 [README](README.md)。非 Windows 环境可用虚拟环境和同样的测试命令运行不依赖桌面、DPAPI 与商业引擎的跨平台离线测试，但不能将其等同于 Windows 端到端验收。`pywin32` 与 `pythonnet` 在 `requirements.txt` 中均带有 `sys_platform == "win32"` 平台条件；科学拟合可按需另装 `scipy`。

可选本地条件：`LENSBENCH_EXE` 指向 `lb.exe`，`OPTICSTUDIO_DIR` 指向 OpticStudio 安装目录，`OPTICBENCH_TEST_AXICON_ZMX` 指向有权使用的轴锥 `.zmx` 样本。不要提交这些路径、许可、项目数据或密钥。没有必要条件时标明跳过或未验证。

## 从哪里开始

| 范围 | 文件 |
|---|---|
| HTTP、项目、知识库 | [server.py](opticbench/server.py)、[projects.py](opticbench/projects.py)、[knowledge.py](opticbench/knowledge.py) |
| 工具与上下文 | [微内核](opticbench/harness/kernel.py)、[扩展 SDK](docs/PLUGIN_AND_SKILL_SDK.md) |
| 光学与科研 | [引擎](opticbench/engine.py)、[事务](opticbench/zemax_tx.py)、[控制器](opticbench/research/controller.py)、[指标](opticbench/metrics/registry.py) |
| 桌面与界面 | [启动器](launch_opticbench.pyw)、[HTML](web/index.html)、[样式](web/styles.css)、[交互](web/app.js) |
| 测试、评估、打包 | [回归示例](tests/test_audit_remediation_b.py)、[评估入口](tests/evals/runner.py)、[构建器](scripts/build_release.py) |

## 验证顺序

先用最小用例复现问题，再修复并跑全套。下列命令来自仓库根目录；`public` 用于快速反馈，提交前跑 `all`，不要针对保留任务特判。

```powershell
python -u -m unittest tests.test_audit_remediation_b -q
python -u -m tests.evals.runner --split public
python -u -m unittest discover -s tests -p "test_*.py"
python -u -m tests.evals.runner --split all
ruff check --no-cache --target-version py310 --select F401,F811,F821,F841 opticbench/
node --check web/app.js
```

[CI 工作流](.github/workflows/ci.yml) 在 Windows（Python 3.10 / 3.12）上执行静态检查、全量单测、评估和打包解压冒烟，并在 Linux（Python 3.12）上执行跨平台打包与核心离线单测。离线模拟评估不能替代真实模型或商业引擎验证。

## 发布预检

在干净 Git 检出中运行：

```powershell
python scripts/build_release.py --no-catalog --verify-extract
```

默认以 Git 跟踪列表选文件，再过滤不应发布的路径；`--no-catalog` 排除本地目录库。构建器在 `dist/` 生成 `OpticBench.zip`、`OpticBench-update-v<version>.zip` 和 `latest.json`，核对 Python 源、静态引用等，并在临时目录解压两包执行隔离导入。缺文件时先检查跟踪状态。`--include-working-tree` 只适合本地排查指定源码范围的未跟踪文件，不能替代干净检出验收。

核对 [版本元数据](opticbench/version.json) 与 `v<version>` 标签。[发布工作流](.github/workflows/release.yml) 会先运行 Windows 全量预发布门禁（`verify-windows`），通过后再在 Ubuntu 上构建并上传清单与更新包（不上传含目录库的本地完整包）。发布签名须单独配置，见[更新信任模型](SECURITY.md)。

## PR 审查清单

- [ ] 范围最小，记录复现、修复前后结果、跳过项与回退方法；用户界面变更附脱敏复现材料。
- [ ] 模型提议、数值搜索、宿主核验分离；不把缺测补为零，不弱化冻结、曝光、归一化及诊断门禁。
- [ ] 直接、延迟和子代理路径权限不扩大；未知写入不重放；Zemax 保持单写者与基线回读。
- [ ] 更新对应[架构](docs/ARCHITECTURE.md)、[科研规范](RESEARCH.md)或用户文档；确认测试、评估、Ruff、JS 及打包结果。
- [ ] 不夹带私有样本、个人目录、令牌、运行数据、构建物或无关格式化。
