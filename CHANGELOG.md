# Changelog

按 [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) 分类。已标版本依据仓库版本元数据；未发布部分不表示已经进入下载包。

## [Unreleased]

### Added
- P0.0–P1.3 科研助手升级：工具策略、评估、步骤遥测、轮内压缩与未决写入恢复。
- Optical CodeAct、Phase A/B、十哈希快照、跨修订曝光账本、Claim–Evidence Graph、五角色指标、双臂比较和确定性图像诊断。
- 开源许可、使用和贡献指南、扩展 SDK、社区模板与 Windows 双版本 CI。
- AI 助手模型列表自动获取与动态上下文窗口、科研参考夹具（含 `sidelobe_ratio` 解析基准）及 `OpticalBroker` 引导。

### Changed
- 精密暗色工作区、分区跳转、可调整三栏、Claim 来源展示；方案比较图启用滚轮缩放。
- Zemax 受管事务引入跨进程单写者、光学回读、DIRTY 锁止与显式恢复。
- 自定义指标包改为先内存事务试跑校验再原子落盘，支持包内顺序依赖与 AST 依赖分析。

### Fixed
- 开源前审计修复涉及故障重试、过期响应、版本与引擎发现、项目导出边界、归档完整性、科学主张重验和诊断门禁。
- 双引擎（LensBench / Zemax）仿真与指标精度修复：ZMX `MAZH 0 0` 自动对焦求解、Zernike RMS/PV 与 EE80/99 提取、ZMF 培养皿/反射镜解析、轴锥波光无衍射区提取与近顶奇点防护、科研 Broker 波长/面号解析。
- AI 助手可用性修复：`uncertain_write` 写入边界与误锁止、Phase B `read_spool` 权限、参数扫描前置校验、沙箱 `json.dumps(BENCH_SPEC)` 序列化与快速问答路由。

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
