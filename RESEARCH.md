# OpticBench Research Mode Specification & User Guide

**科研不变量：LLM 提出假设与候选，数值代码负责搜索，宿主负责核验。** 模型文本、漂亮的图、工具调用成功和科学结论成立是四件不同的事。这里的认证仅指通过当前协议，不是对真实仪器、任意光路或论文结论的担保。

## 保真度与证据用途

以下是选择证据的层级，不是五个可切换的引擎或自动执行流水线。

| 层级 | 适合回答的问题 | 不能替代 |
|---|---|---|
| F0 Analytic | 解析极限、量纲与合成参考是否正确？ | 实际处方采集 |
| F1 Fast Rail / Optical CodeAct | 哪些间隔、候选范围值得重算？ | 原生光线或波动证据 |
| F2 Native Ray | 原生光线落点、有效性与遮拦如何？ | 衍射强度分布 |
| F3 Wave Huygens / POP | 指定视场、波长和 z 面的强度指标是否收敛？ | 任意复振幅或绝对标定 |
| F4 Independent Verification | 独立条件、重放或另一条可信测量链能否支持主张？ | 自动双引擎一致性保证；重复读同一份数据不算独立实验 |

## 实验操作协议

在助手勾选“科研”。下面的名称是工具和动作，不是终端命令。以[控制器](opticbench/research/controller.py)和[合同校验](opticbench/research/validation.py)为准。

1. **Phase A / Exploration**：用 `research_protocol` 的 `start` 提交 `contract`。明确扫描轴、范围、目标、固定条件、视场波长、探测面、采样、容差、参考答案和预算。先验证单变量测法；不要把探索过的点留作盲测。
2. 用 `collect_optical_dataset` 指定 `experiment_id` 和 `values`，先采一个原型点。用 `run_python_calc` 传 `experiment_id`、`dataset_ids`、`code`。每份数据独立执行，`DATA['intensity']` 顺序为 z,y,x；`x_um`、`y_um` 用 µm，`z_mm` 用 mm。探针通过 `RESULT` 返回指标，不可测时返回 `{'valid': False}`，不要补零。合成参考用于检查测法，不算确认曝光。
3. **freeze**：显式 `freeze` 或由 `validate` 触发冻结与验证。用 `inspect` 看实际状态；试冻结验证失败可退回探索，不能凭请求已发出推定进入 Phase B。
4. **Phase B / Confirmatory Domain**：只按冻结方法采集、重放、比较。受控协议动作由宿主调度，不是对模型开放任意 Phase B 工具。检查加密、扩窗与独立条件；`review` 提交限定范围的主张，续审使用 `resume_review`。改变处方、阈值或代码时用 `parent_id` 开新修订。预算不足、暂停和无法判断都不是成功。
5. 在“实证”展开 Claim 徽章，核对主张与原始数据。在台账复核后再发布；双臂结论使用 `compare_arms`，不要从两张截图推导。

### Optical CodeAct：探索而非裁判

`run_python_calc(enable_optical_broker=True)` 表示调用工具时打开光学代理，还需给出代码。例如在探索脚本中写 `RESULT = get_parameter_space()` 查看参数。`trace_fast`、`trace_fast_batch` 请求快速追迹，`read_dataset` 只读已提供的数据，`emit_candidate` 提交候选而不直接写光路。数据集测量和快速探索是不同用途。

[代理](opticbench/harness/codeact.py)用两条专用匿名管道收发请求与响应，不把标准输出当 RPC。宿主同时核算 RPC 次数、字节、截止时间和物理工作量（批次数、批大小、累计候选与工作量单位）。把一万次调用合成一批不能免除成本。检查 `budget_usage` 和 `budget_exceeded`；超限不应把部分结果当完整搜索。隔离限制见[安全政策](SECURITY.md)。

### 冻结身份与跨修订防泄漏

[ResearchSnapshot](opticbench/research/snapshot.py) 将下列十项哈希再次汇总为 `snapshot_digest`。实验 ID 与冻结时间是元数据，不是第十一项。

| 身份 | 字段 |
|---|---|
| 光路与研究约定 | `prescription_hash`、`contract_hash` |
| 探针与执行环境 | `probe_code_hash`、`runtime_dependencies_hash`、`backend_version_hash` |
| 测量与解释 | `sampling_config_hash`、`thresholds_hash`、`comparison_contract_hash` |
| 规则与曝光边界 | `validation_policy_hash`、`exposure_cutoff_hash` |

[ExposureRecord](opticbench/research/exposure.py) 在项目内跨修订追加，记录曝光 ID、物理条件摘要、数据摘要、暴露对象、修订和用途。条件键取**实际施加变体后的处方**、视场、波长、z 和采样配置；不另用扫描标签值区分。去除 `id/name/title`，整数值浮点转整数，包括 `-0.0` 与 `+0.0`。换名字或新建修订不能洗掉同条件的 `exploration / selection / calibration` 历史；它们不能冒充未见过的 `confirmation`。账本只覆盖宿主实际记录的项目曝光，不证明人或外部系统从未接触数据。

## Claim–Evidence Graph

[图模型](opticbench/research/claims.py)分开记录证据的 **origin**（`exploratory` / `confirmatory`）、生产者和某条链接的 **role**（`support`、`background`、`counter`、`diagnostic`）。给探索数据贴 support 标签不会改变来源。

- `PROPOSED` 尚无足够材料；`EXPLORATORY` 有探索线索；`SUPPORTED` 有支持但不等于 `VERIFIED`。确认要求可信宿主或引擎证据、对应快照及曝光、验证记录、审查通过和已验证的前置主张。
- `CONTRADICTED` 有反证，`INCONCLUSIVE` 证据不足或失效，`SUPERSEDED` 表示被替代。依赖图拒绝环；按受影响证据或主张向下游精确传播失效，清除验证记录，记录 `invalidated_by`，不把无关分支一起作废。
- [发布门禁](opticbench/research/library.py)重查版本、快照、曝光前缀与追加记录、证据身份及 Claim 状态。旧徽章和审查文案不是通行证；不一致时先查清变化。

## 五角色指标与双臂比较

[ComparisonContract](opticbench/research/comparison.py) 要求名称唯一且至少一个 `primary`（主结论）；`constraint` 是必须满足的限制，`secondary` 提供补充结果，`diagnostic` 判断数据质量，`exploratory` 只产生线索。方向为越低越好、越高越好、`report_only` 或 `match_target`；后者须给 `target_value`，比较的是绝对偏差而非原始数值。

1. 预先约定共享条件、坐标系、允许差异和锁定不变量。宿主递归比较完整光学处方，包括嵌套列表、增删字段；未声明的差异不能忽略。当前取证要求每臂有可明确识别的测点、视场和波长。
2. 例如先匹配光斑宽度再比较旁瓣；宽度是匹配前提，不能再用作主、次优势。匹配失败或 `matched_premise_violation` 必须处理，不可改写成胜出。
3. 主指标互有胜负且无预注册权重时报告 `tradeoff`，不能事后挑权重宣布总体更好。`pre_registered_composite_weights` 要覆盖全部且仅主指标，非负、总和为正。
4. 宿主按采集链确定能力上限，依次为 `peak_normalized → unit_integral → common_input_power → absolute_calibrated`。当前 Zemax POP 上限为同输入功率，其余为单位积分；两者都不提供宿主验证的绝对标定。声明政策、双臂与指标最低要求必须相容。峰值归一图不能证明绝对功率增益。

## L1/L2 确定性图像诊断

按[诊断实现](opticbench/research/diagnostics.py)理解两层检查：L1 检查物理网格与单面质量，包括边缘能量、边界梯度、饱和、质心及峰值偏离；L2 检查角向起伏、高频谱、轴向连续性和有细化参考时的跨分辨率变化。这里的层级不是两个独立 UI 开关，也不要与差分中的 L1/L2 范数混淆。

宿主不允许移除或放宽三项强制阻断阈值：边界能量占比（`general` 默认 0.09 / 上限 0.16、`gaussian_spot` 默认 0.035 / 上限 0.05、`bessel_ring` 默认 0.16 / 上限 0.35）、饱和占比（上限 0.25）、高频谱占比（上限 0.40）。查看 `INFO / WARN / BLOCK`、指标及摘要；遇到 `BLOCK` 时应先检查裁切、采样和坐标，再开新修订，不要删除失败面。

## Zemax 单写者事务

[服务](opticbench/zemax_service.py)在进程锁与 [CrossProcessMutex](opticbench/zemax_tx.py) 下取得资源所有权。`ZemaxTransactionJournal` 记录开始、恢复和完成；研究采集使用同步的 Standalone，由 [worker](opticbench/zemax_worker.py) 回读完整受检光学状态，不以文件名或面数替代处方摘要。中断、互斥锁遗弃或恢复摘要不符可进入 `DIRTY`，后续受管操作被锁止。用原处方经 `POST /api/zemax/recover-dirty` 重载并验证，详见[恢复步骤](USAGE.md)。互斥只约束遵守该协议的写者。
