# Changelog

按 [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) 分类。已标版本依据仓库版本元数据；未发布部分不表示已经进入下载包。

## [Unreleased]

## [0.6.0] - 2026-12-29

### Added
- 科研助手核心框架升级：统一工具策略与三路径一致拒绝语义、离线路由评估套件、步骤级遥测、轮内压缩与未决写入检查点恢复。
- Optical CodeAct、Phase A/B、十哈希快照、跨修订曝光账本、Claim–Evidence Graph、五角色指标、双臂比较和确定性图像诊断。
- 开源许可、[第三方许可声明](THIRD_PARTY_NOTICES.md)、[CITATION.cff](CITATION.cff)、使用和贡献指南、扩展 SDK、社区模板、Windows 双版本与 Linux 跨平台 CI，以及发布前 Windows 门禁。
- AI 助手模型列表自动获取与动态上下文窗口、科研参考夹具（含 `sidelobe_ratio` 解析基准）及 `OpticalBroker` 引导。

### Changed
- 精密暗色工作区、分区跳转、可调整三栏、Claim 来源展示；方案比较图启用滚轮缩放；未配置外部 `lb.exe` 时改为「预览模式（未配置 lb.exe）」琥珀色提示并明确零引擎与科研验证边界。
- 应用内更新器默认优先直连 GitHub（免 Git 安装直连 GitHub Releases，Git 克隆走 `origin` 快进）；所有检查、下载或离线包校验失败时均在界面横幅展示可点击的 GitHub 仓库地址、Releases 下载页与一键复制按钮。
- Zemax 受管事务引入跨进程单写者、光学回读、DIRTY 锁止与显式恢复。
- 自定义指标包改为先内存事务试跑校验再原子落盘，支持包内顺序依赖与 AST 依赖分析。
- 扩展 Fast Rail 常见玻璃 Sellmeier/Cauchy 模型与编译器材料别名（目录库未知玻璃回退率由 28.4% 降至 1.2%），强化 AI 搭台、扫描、色差分析与方案对比的数据完整度及按 `spec_sha256` 缓存复现。
- `requirements.txt` 为 `pythonnet` 补充 `sys_platform == "win32"` 平台条件，方便 Linux 环境执行打包与离线单测。

### Fixed
- 开源前审计修复涉及故障重试、过期响应、版本与引擎发现、项目导出边界、归档完整性、科学主张重验和诊断门禁。
- 双引擎（LensBench / Zemax）仿真与指标精度修复：ZMX `MAZH 0 0` 自动对焦求解、Zernike RMS/PV 与 EE80/99 提取、ZMF 培养皿/反射镜解析、轴锥波光无衍射区提取与近顶奇点防护、色差近轴 BFL 计算与科研 Broker 波长/面号解析。
- AI 助手可用性修复：`uncertain_write` 写入边界与误锁止、Phase B `read_spool` 权限、参数扫描前置校验、沙箱 `json.dumps(BENCH_SPEC)` 序列化与快速问答路由。
- Windows CI 与跨版本兼容修复：移除 Research 测试夹具中的 Python 3.11+ `enterContext`；修复 Windows 8.3 短路径（如 `RUNNER~1`）在 `KnowledgeStore`、`ToolSpool`、项目导出与发包校验中的误报（保留符号链接与 NTFS junction 拦截）；修复 Python 3.12 / SQLite 3.45+ 活跃游标或循环归档中重复注册 `norm` UDF 导致的 `OperationalError`；修复 POP CSV 导出平面编号与来源列。
- 修复新安装环境因内置 7 件轴锥镜导致本地 `Stockcat` 现货库首次自动导入永不触发的死代码问题，并增加按排序文件签名防重复解析与瞬时 I/O 可重试保护；同时修复 `CatalogDB._connect` 在 Windows 下未显式关闭 SQLite 连接句柄的问题。

### Security
- 收紧工具授权、外部插件发现、MCP 注解信任、输入解析和更新清单验签。未认证镜像清单拒绝使用；发布工作流尚未配置签名。

## [0.5.0] - 2026-12-23

### Added
- 科研闭环模式、三档审批、学术文献调研入库、科研实证与自定义 Python 可视化持久化、方案快照载入 A/B。

### Fixed
- 沙箱 NumPy 导入拦截、LensBench 居中网格和流式重排卡顿。

## [0.4.0] - 2026-12-20

### Added
- 统一三栏桌面、多项目管理、离线报告、项目包迁移、双层知识库及多模态 AI 工具。
- 实拍光斑诊断和轴锥 PSF 采样保护。
