"""End-to-end verification for the 12-tool Optical AI Agent loop, hot-loaded packs, and live Zemax tool calls."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from opticbench.ai_assistant import run_ai_chat
from opticbench.ai_tools import AgentRunContext, AgentServices, execute_optical_tool, get_openai_tool_schemas
from opticbench.metrics import MetricRegistry
from opticbench.models import AiChatRequest, BenchSpec
from opticbench.server import agent_services, app, zemax_service


def main() -> None:
    # 1. API & schema check
    client = TestClient(app)
    r_tools = client.get("/api/ai/tools")
    assert r_tools.status_code == 200
    tools = r_tools.json()["tools"]
    schemas = get_openai_tool_schemas()
    assert len(tools) == 12 and len(schemas) == 12
    print("[PASS] 12 optical AI tools registered in /api/ai/tools and OpenAI schemas")

    # 2. Isolated registry for safe pack creation test
    tmp_reg = MetricRegistry(data_dir=Path(tempfile.mkdtemp(prefix="ob_ai_pack_")))
    iso_services = AgentServices(
        catalog=agent_services.catalog,
        registry=tmp_reg,
        sim_service=agent_services.sim_service,
        chromatic_service=agent_services.chromatic_service,
        zemax_service=agent_services.zemax_service,
        jobs_root=agent_services.jobs_root,
    )
    ctx = AgentRunContext(spec=BenchSpec(), services=iso_services)

    # Search axicons
    v1 = execute_optical_tool("search_catalog", {"category": "axicon", "limit": 5}, ctx)
    assert v1["ok"] and v1["count"] == 5

    # Build LA1207 bench & modify
    v2 = execute_optical_tool(
        "build_or_modify_bench",
        {
            "mode": "replace",
            "title": "AI 协同测试光路",
            "source": {
                "wavelengths_um": [0.4861327, 0.5875618, 0.6562725],
                "primary_index": 1,
                "aperture_type": "EPD",
                "aperture_value": 10.0,
            },
            "elements": [{"kind": "stock", "role": "主透镜", "query": "LA1207", "spacing_before_mm": 0.0}],
            "image_plane": {"distance_mm": 97.0, "auto_focus": False},
        },
        ctx,
    )
    assert v2["ok"] and "bench_spec" in ctx.ui_sync

    v3 = execute_optical_tool(
        "build_or_modify_bench",
        {"mode": "modify", "element_updates": [{"index": 0, "flipped": True}]},
        ctx,
    )
    assert v3["ok"] and ctx.spec.elements[0].flipped is True
    # Flip back for clean Zemax comparison
    execute_optical_tool("build_or_modify_bench", {"mode": "modify", "element_updates": [{"index": 0, "flipped": False}]}, ctx)
    print("[PASS] search_catalog + build_or_modify_bench (replace & modify)")

    # 3. Create & hot-load a brand-new specialized metric pack via AI tool
    v4 = execute_optical_tool(
        "create_and_load_metric_pack",
        {
            "pack_id": "ai_test_focus_pack",
            "pack_name": "AI 共创专项评价包",
            "description": "端到端验证专项包创建与热加载",
            "recipes": [
                {
                    "id": "ai_spot_ratio",
                    "name": "光斑倍乘参考",
                    "unit": "µm",
                    "source_kind": "formula",
                    "expression": "rms_spot_um * 2.0",
                }
            ],
            "evaluate_immediately": False,
        },
        ctx,
    )
    assert v4["ok"] and v4["loaded_into_registry"] is True
    pack_ids = [p.id for p in tmp_reg.list_packs()]
    assert "ai_test_focus_pack" in pack_ids
    assert "metric_packs_updated" in ctx.ui_sync
    print(f"[PASS] create_and_load_metric_pack hot-loaded: {pack_ids}")

    # 4. Simulated 2-turn OpenAI tool-calling loop
    fake_responses = [
        (
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "tc_1",
                                    "type": "function",
                                    "function": {
                                        "name": "search_catalog",
                                        "arguments": json.dumps({"category": "axicon", "query": "OB-AX-ACHRO3-127"}),
                                    },
                                },
                                {
                                    "id": "tc_2",
                                    "type": "function",
                                    "function": {"name": "export_current_zmx", "arguments": "{}"},
                                },
                            ],
                        }
                    }
                ]
            },
            "medium",
            None,
            True,
        ),
        (
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "### 执行结果\n已检索到 3 片消色差胶合轴锥镜并完成标准 `.zmx` 处方导出。",
                        }
                    }
                ]
            },
            "medium",
            None,
            True,
        ),
    ]
    it = iter(fake_responses)
    with patch("opticbench.ai_assistant._post_chat_with_fallback", side_effect=lambda *a, **kw: next(it)):
        out = run_ai_chat(
            AiChatRequest(
                message="帮我查一下 3 片消色差轴锥镜并导出当前光路的 zmx",
                spec=ctx.spec,
                api_base="https://api.deepseek.com/v1",
                api_key="sk-test-mock",
                model="deepseek-chat",
                reasoning_effort="medium",
                history=[{"role": "user", "content": "你好"}, {"role": "assistant", "content": "你好！"}],
            ),
            iso_services,
        )
    assert out["mode"] == "llm_agent" and len(out["tool_trace"]) == 2
    assert all(t["ok"] for t in out["tool_trace"])
    print("[PASS] Multi-turn OpenAI function-calling loop:", [(t["label"], t["brief"]) for t in out["tool_trace"]])

    # 5. Live Zemax tool calls driven directly by AI tool executor
    try:
        v_z1 = execute_optical_tool(
            "zemax_core_analysis",
            {"sync_before_run": True, "compare_lensbench": False, "psf_sampling": 64},
            ctx,
        )
        assert v_z1["ok"] and v_z1["summary"]["effl_mm"] is not None
        v_z2 = execute_optical_tool(
            "zemax_run_pop",
            {
                "sync_before_run": False,
                "sampling": 128,
                "waist_mm": 4.0,
                "init_width_mm": 20.0,
                "z_scan": True,
                "dz_start_mm": -0.5,
                "dz_end_mm": 0.5,
                "num_planes": 3,
            },
            ctx,
        )
        assert v_z2["ok"] and v_z2["summary"]["planes_ok"] == 3
        assert "zemax_core_result" in ctx.ui_sync and "zemax_pop_result" in ctx.ui_sync
        print(
            f"[PASS] Live Zemax AI tools: EFFL={v_z1['summary']['effl_mm']}mm, "
            f"Strehl={v_z1['summary']['strehl']}, POP 3/3 min_fwhm={v_z2['summary']['min_fwhm_um']}um"
        )
    finally:
        zemax_service.disconnect()
        print("[PASS] Disconnected Zemax cleanly.")


if __name__ == "__main__":
    main()
