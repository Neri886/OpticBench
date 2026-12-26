# OpticBench 架构：从界面事件到可核验证据

## 入口与所有权

[桌面启动器](../launch_opticbench.pyw) 把本机后端与 WebView 窗口组合起来。浏览器开发模式复用同一个 [FastAPI 应用](../opticbench/server.py)。后端管理项目、引擎、凭据、更新与 Harness；浏览器发送用户意图，不能用界面状态代替权限或验证。先阅读[安全边界](../SECURITY.md)。

| 入口 | 追踪路径 | 权威结果 |
|---|---|---|
| 工作台体检 | `web/app.js` → `server.py` → `engine.py` | 引擎输出及缺测信息 |
| 助手调用 | [loop.py](../opticbench/harness/loop.py) → [kernel.py](../opticbench/harness/kernel.py) → 已挂载 handler | 策略结果、执行结果与检查点 |
| 科研复核 | [controller.py](../opticbench/research/controller.py) → [broker.py](../opticbench/research/broker.py) → [library.py](../opticbench/research/library.py) | 实验清单、数据校验和、曝光与证据图 |

## Harness 微内核

`opticbench/harness/` 中，[builtin_plugins.py](../opticbench/harness/builtin_plugins.py) 注册内建工具；[plugins.py](../opticbench/harness/plugins.py) 发现外部扩展。`PluginContext` 跟踪工具、钩子、技能和清理函数。`ToolDef` 将风险、效果、可用阶段等整理为不可变的 `ToolPolicyMeta`；`for_args` 可按本次参数提升风险。因此模型看到的 schema 和 UI 的可见性都不是授权凭证。

**三条路径使用相同拒绝语义**：直接调用、`invoke_deferred_tool` 网关和子代理调用都要检查实际工具及权限。`evaluate_tool_policy` 还检查并行约束、阶段、取消、允许集合和审批。拒绝形如 `ok=false, denied=true, outcome=not_applied, deny_code=…`，不要误当成执行失败后可安全重试。工具已替换时返回 `tool_changed`。已经发出但尚无回执的写操作属于另一类问题。

- `search_tools` 只负责发现。延迟网关要求真实可延迟、低风险、只读且不是隐藏别名；不能借网关调用写操作。
- [subagent.py](../opticbench/harness/subagent.py) 对父任务授权、科研允许集合、阶段和只读低风险资格取交集，而不是继承所有已注册工具。并行分派同样不能放宽只读要求。
- [approval.py](../opticbench/harness/approval.py) 决定是否向用户询问；`auto` 不是绕过内核。插件自身是受信任进程内代码，策略不限制恶意模块在导入时执行的原生操作。

## 上下文、流式响应与恢复

1. [context_builder.py](../opticbench/harness/context_builder.py) 固定单轮前缀，工具信息按需分页，正常推进采用 append-only 追加。长工具输出可折叠到 spool，保留引用；不要把大数组反复拼回前缀。
2. [compaction.py](../opticbench/harness/compaction.py) 与 builder 协同执行轮内压缩。按事务单元处理模型调用及工具回复，保留最近单元；中段变成**宿主确定性状态**与**非权威语义笔记**。前者携带引用、失败和未决操作，后者帮助模型延续上下文，不能覆盖前者。跨轮会话压缩是另一条路径。
3. [doom_loop.py](../opticbench/harness/doom_loop.py) 结合状态修订和错误类别判断重复调用，避免把改变条件后的重测当成原地循环。[model_adapter.py](../opticbench/harness/model_adapter.py) 的流式重试止于首个语义增量，避免把已展示文本或工具片段重新拼接。
4. [checkpointer.py](../opticbench/harness/checkpointer.py) 在写前记录操作 ID 和指纹，完成后消除未决项。恢复扫描多个检查点，合并仍不确定的写入；不能只看最新文件或改调用 ID 重发。先向真实目标对账。这里没有跨外部服务的恰好一次提交保证。
5. [telemetry.py](../opticbench/harness/telemetry.py) 聚合步骤和整轮用量、耗时等。排查时区分首增量、工具执行、压缩与重试；用量统计不是科学证据。

## 光学执行与隔离

[Fast Rail](../opticbench/fast_rail.py) 为交互预览和低成本搜索服务。[sandbox.py](../opticbench/harness/sandbox.py) 管理脚本检查、子进程、受限作用域与资源状态；[codeact.py](../opticbench/harness/codeact.py) 的 `run_piped` 建立两条匿名管道，`Frames` 限制消息，宿主 `OpticalCapabilityBroker.dispatch` 只分派指定能力。调用数与 IPC 字节之外，追迹成本按 **候选数 × 每候选光线数 × 面数** 计；批处理不改变物理计费。`emit_candidate` 的候选不是处方提交。

[LensBench](../opticbench/engine.py) 持久运行 `lb.exe mcp`。读取线程绑定进程和 generation，换代后旧读循环不应消费新连接。进程故障与超时路径配合看门狗和带冷却的熔断器，快速预览不能伪装成原生结果。

[zemax_service.py](../opticbench/zemax_service.py) 管所有权与基线；[zemax_worker.py](../opticbench/zemax_worker.py) 在专用进程中串行驱动 ZOS-API；[zemax_tx.py](../opticbench/zemax_tx.py) 提供跨进程互斥及事务日志。研究采集只用 Standalone。回读覆盖视场、波长、孔径和逐面参数、半径、厚度、材料、半口径、光阑等。前后摘要和完整性标志是恢复判据，不能只看连接正常。`DIRTY` 后走[基线恢复](../USAGE.md)。

## 科研存储与投影

- [store.py](../opticbench/research/store.py) 以每个实验的 `manifest.json` 为权威状态，`exclusive` 配合进程内锁和跨进程文件锁；写检查点时比较 `manifest_seq` 拒绝旧写者。数值平面分片保存，读取校验摘要。
- [exposure.py](../opticbench/research/exposure.py) 的项目级 `research/exposure_ledger.json` 跨修订记录物理条件；[snapshot.py](../opticbench/research/snapshot.py) 固定十项摘要与曝光截止身份。不能用重命名、换修订或手工修改投影来获得独立性。
- [projects.py](../opticbench/projects.py) 的 `build_claims_index` 汇集普通 `claims.json` 与科研清单，`GET /api/projects/{project_id}/claims` 提供只读投影。科研 Claim 要改源清单并走验证，不向投影回写。项目包排除 `research/` 和 `claims.json`；迁移项目不能替代科研归档。
- [claims.py](../opticbench/research/claims.py) 处理有向无环依赖、状态和精确失效；[comparison.py](../opticbench/research/comparison.py) 与 [diagnostics.py](../opticbench/research/diagnostics.py) 提供比较与质量门禁。发布重验见[科研规范](../RESEARCH.md)。

## 前端约束

[index.html](../web/index.html) 定义工作区、分隔条和对话框；[styles.css](../web/styles.css) 的精密暗色布局用 `@container mainpane` 按主栏实际宽度调整，而不是只看窗口。新增弹窗应保留可访问名称、键盘关闭和焦点管理。

[app.js](../web/app.js) 维护项目、处方、绘图和异步请求。参考滑轨的 `fastRailVersion` 与处方身份检查：切项目、换处方或新请求覆盖旧请求后，迟到响应不能重画当前视图。方案比较等图使用共享 `PLOTLY_CONFIG`（`scrollZoom: true`）。改图后同时测试窄主栏、切项目、快速拖动和键盘操作；JS 语法检查不覆盖这些行为。
