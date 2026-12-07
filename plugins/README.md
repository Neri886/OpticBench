# OpticBench 开放插件与 Skill 开发指南（Harness Microkernel SDK）

OpticBench 的 AI 助手采用仿照 **DeepSeek Harness (`dsh`) / Cordis 微内核** 的开放插件架构：
核心工具、外部 Python 插件、声明式 HTTP 插件与 Markdown Skills 均通过统一的微内核接口热挂载/热卸载，无需修改核心代码。

---

## 1. 开发 Python 插件（放入 `plugins/` 目录）

在 `plugins/` 目录下新建任意 `my_plugin.py` 或 `my_plugin/plugin.py`，导出 `PLUGIN_META` 与 `register(ctx)` 即可自动发现并热加载：

```python
from typing import Any

PLUGIN_META = {
    "id": "my-custom-plugin",
    "name": "我的自定义光学插件",
    "version": "1.0.0",
    "author": "Your Name",
    "description": "为 AI 助手提供自定义光学计算或外部仪器控制工具",
}


def register(ctx) -> None:
    """ctx 是 OpticBench Harness 分配的可逆 PluginContext。
    卸载插件时，所有在此注册的工具、钩子与 Skill 会自动清理，无状态残留。
    """

    def my_tool_handler(args: dict[str, Any], run_ctx: Any) -> dict[str, Any]:
        # 可直接访问核心服务：
        # ctx.services.catalog / sim_service / zemax_service / registry
        val = float(args.get("wavelength_nm", 532.0))
        return {"ok": True, "wavelength_um": val / 1000.0}

    ctx.register_tool(
        name="my_custom_calc",
        label="自定义光学计算",
        category="外部插件",
        description="描述何时让 AI 调用此工具",
        parameters={
            "type": "object",
            "properties": {
                "wavelength_nm": {"type": "number", "description": "波长 (nm)"},
            },
            "required": ["wavelength_nm"],
        },
        handler=my_tool_handler,
    )

    # 可选：挂载生命周期钩子（before_turn / before_tool_call / after_tool_call / after_turn / on_error）
    ctx.on("after_tool_call", lambda payload: payload)
```

---

## 2. 开发声明式 HTTP / Webhook 插件（零 Python 代码）

在 `plugins/` 下新建 `*.plugin.json`，即可把任意外部微服务或局域网仪器 API 暴露为 AI 工具：

```json
{
  "id": "lab-stage-http",
  "name": "实验室电控位移台接口",
  "version": "1.0.0",
  "description": "通过 HTTP 接口读取或控制电动位移台",
  "tools": [
    {
      "name": "read_stage_position",
      "label": "读取位移台位置",
      "description": "查询实验室电动平移台当前 Z 轴坐标 (mm)",
      "endpoint": "http://192.168.1.50:9000/api/position",
      "method": "GET",
      "parameters": { "type": "object", "properties": {} }
    }
  ]
}
```

---

## 3. 编写可复用 Skill（放入 `skills/<名称>/SKILL.md`）

遵循标准 YAML Frontmatter + Markdown 格式，支持自动关键词触发、`/skill-name` 显式调用以及 AI 助手通过 `create_skill` 自主沉淀：

```markdown
---
name: my-lab-sop
description: 一句话说明该技能解决什么光学任务
triggers: ["关键词1", "关键词2"]
tools: ["search_catalog", "run_zemax_core_analysis"]
---

# 标准操作步骤
1. ...
2. ...
```

修改后点击 AI 助手右上角 **「⚡ 扩展」→「↻ 热重载」**，即可秒级生效。
