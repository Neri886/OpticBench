# Plugin & Skill SDK

选择最小扩展：只描述步骤写 Skill；固定远端请求用 HTTP 插件；接入已有工具服务用 MCP；只提供指标优先用声明式包。确需 Python 时按本机应用代码审查。参阅[安全边界](../SECURITY.md)。

## Python 工具插件

[加载器](../opticbench/harness/plugins.py) 扫描 `plugins/*.py` 和 `plugins/*/plugin.py`，跳过以下划线开头的单文件或插件目录。示例保存为 `plugins/wavelength.py`：

```python
PLUGIN_META = {
    "id": "wavelength-units", "name": "波长单位",
    "version": "1.0.0", "description": "将纳米换算为微米",
}


def register(ctx):
    def convert(args, run_ctx):
        nm = args.get("nm")
        if type(nm) not in (float, int) or not 0 < nm < float("inf"):
            return {"ok": False, "error": "需要正的有限波长"}
        return {"ok": True, "um": nm / 1000}

    ctx.register_tool(
        name="wavelength_nm_to_um", label="波长换算",
        description="输入波长 nm，返回 µm",
        parameters={"type": "object", "properties": {"nm": {"type": "number"}},
                    "required": ["nm"], "additionalProperties": False},
        handler=convert, read_only=True, risk_level="low",
        allowed_phases=frozenset({"general", "phase_a"}),
    )
```

发现时先用 AST 和 `ast.literal_eval` 读取静态 `PLUGIN_META`，再决定是否挂载。禁用插件在发现时不执行模块初始化；挂载才执行代码并调用 `register(ctx)`。不要动态计算元数据，保持 ID 稳定，工具名全局唯一。可用 `enabled: False` 的 Python 字典项使新插件初始不启用。已执行的副作用不会因禁用自动撤销。

在扩展中心点 **热重载外部插件**，核对加载错误和启用状态。示例输入 `{"nm":532}` 应返回 `um=0.532`；再测负值、禁用和重新挂载。加载列表可查 `GET /api/harness/plugins`，热重载为 `POST /api/harness/plugins/reload`。写请求需本机会话令牌。

### 策略与生命周期

[内核](../opticbench/harness/kernel.py) 从 `ctx.register_tool` 参数生成 `ToolPolicyMeta`，不是向 handler 传递一份可自行改写的授权书。

| 字段 | 规则 |
|---|---|
| `read_only`、`risk_level` | 默认 False、low；显式评估 low / medium / high。兼容值 write、external 分别映射 medium、high。只读不代表不外发。 |
| `allowed_phases` | 默认 general、phase_a；phase_b 受额外冻结约束，声明阶段不保证可执行。 |
| `effects` | 按实声明 network_access、engine_mutation、workspace_write、code_execution、external_transfer、billable_operation。 |
| `deferred` | 只用于低风险只读工具，不可含工作区写或引擎变更；通过 `search_tools` 发现、`invoke_deferred_tool` 调用。 |

`ctx.on(event, callback, priority=100)` 的回调接收 payload，返回字典或 None。事件包括 `before_turn`、`before_model_call`、`after_model_call`、`before_tool_call`、`after_tool_call`、`after_turn`、`on_error`。可用 `ctx.register_skill` 注册技能。用 `ctx.on_dispose(client.close)` 登记自己持有的客户端清理函数；卸载时内核清理登记项，线程、外部写入和文件由作者负责。不要把密钥放入事件、输出或异常。

## 声明式 HTTP 插件

例如 `plugins/instrument.plugin.json`。以下 `.invalid` 地址故意不可用，替换为你管理的端点才可测试：

```json
{
  "id": "lab-readout", "name": "仪器读数",
  "tools": [{
    "name": "lab_read_position", "label": "读取位置",
    "endpoint": "https://instrument.example.invalid/position",
    "method": "GET", "timeout_s": 10,
    "parameters": {"type": "object", "properties": {}}
  }]
}
```

`tools` 为数组，每项需 `name` 和 `endpoint`。GET 用查询参数，其他方法用 JSON 请求体，默认 POST、20 秒。可配 `headers`；切勿提交真实凭据。成功响应优先返回 `data`，非 JSON 则返回截断的 `text`。此加载器不会按 GET 自动授予只读资格，也不解析任意 Python 策略字段。端点是受信任配置，不享有文献下载器的公共地址限制。

## MCP 客户端

通过 `/api/harness/mcp` 管理（GET 列表、POST 保存）；`PATCH /api/harness/mcp/{server_id}` 修改，`POST /api/harness/mcp/{server_id}/reconnect` 重连。以下为两份**独立**配置示例，需替换为已审核的本地命令或服务地址，不随仓库提供：

```json
{"id":"lab_stdio","transport":"stdio","command":"lab-mcp","args":[],"enabled":false}
```

```json
{"id":"lab_http","transport":"http","url":"https://instrument.example.invalid/mcp","enabled":false}
```

stdio 使用命令与参数数组，可传 `env`；http 使用 POST，可传 `headers`，只接受允许的回环或公共地址。`timeout_s` 为 2–60 秒。先检查启动程序、目标和数据范围，再启用。客户端初始化并发现工具，调用经 `tools/call` 转发。[信任策略](../opticbench/harness/mcp_client.py) 由宿主管理：`trusted_annotations` 默认 False，只有宿主显式信任且远端 `readOnlyHint` 严格为 true 才按只读低风险注册，否则按外部风险处理。不要让服务器自行决定授权。

## 编写 Skill

新建 `skills/spot-review/SKILL.md`，参考[文献技能](../skills/literature-research/SKILL.md)：

```markdown
---
name: spot-review
description: 复核光斑指标的测量条件
triggers: ["复核光斑", "检查光斑单位"]
tools: ["kb_search"]
---

1. 在当前项目检索已有测量约定。
2. 列出波长、坐标、单位及缺失条件；没有证据时不报告数值。
```

[解析器](../opticbench/harness/skills.py) 只支持简化 frontmatter，数组写成单行。名称用 2–49 个小写字母、数字、下划线或连字符，首字符为字母或数字。重启后用 `/spot-review` 显式调用，再试触发词。显式匹配优先，`tools` 是技能说明，不会扩大内核权限。

## 指标包

**声明式**：在专项面板导出已有配方，或按下例准备 `ray_sample.obpack.json` 并用“导入专项包”加载：

```json
{
  "format": "opticbench_metric_pack_v1",
  "pack_id": "ray_sample", "pack_name": "像面示例", "version": "1.0.0",
  "author": "Example", "description": "比较两条光线",
  "recipes": [{
    "id": "sample_ray_delta", "name": "像面 Y 差", "unit": "mm",
    "source_kind": "lb_calc",
    "expression": "REAY(IMA, Hy=0, Py=1) - REAY(IMA, Hy=0, Py=0.5)"
  }]
}
```

[配方校验](../opticbench/metrics/custom_store.py) 对 `lb_calc` 限制操作数与标识符，对 `formula` 检查算术 AST、允许函数和已知指标 ID。导入通过只表示格式与表达式通过检查，仍需确认处方单位、光线有效性及引擎结果。

**Python**：在 `opticbench/metrics/packs/` 新增模块，参考 [bessel_pack.py](../opticbench/metrics/packs/bessel_pack.py)，继承 [MetricPlugin](../opticbench/metrics/base.py)，定义包元数据、`specs()`、`compute(ctx, metric_ids=None)`，按需实现 `applicable`。返回 `MetricResult` 列表，区分不适用与零值。[MetricRegistry](../opticbench/metrics/registry.py) 启动时枚举模块并实例化类。重启验证注册、参考值、缺测和重复 ID；这里不是外部插件热重载目录，也没有禁用前静态发现的保护。
