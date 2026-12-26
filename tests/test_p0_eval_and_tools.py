import json
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from opticbench.ai_tools import AgentRunContext
from opticbench.harness import OpenAICompatibleAdapter, PluginContext, PluginMeta
from opticbench.harness.compaction import estimate_tokens
from opticbench.harness.context_builder import summarize_tool_payload_on_write
from opticbench.harness.kernel import ToolPolicyMeta
from opticbench.harness.model_adapter import _parse_sse
from opticbench.harness.subagent import SAFE_TOOLS, run_child
from opticbench.harness.telemetry import RunTelemetry, StepTelemetry, extract_usage_metrics
from opticbench.models import AiChatRequest, BenchSpec
from tests.evals.runner import ScriptedAdapter, denial_check, fixture, run


class AccountingTests(unittest.TestCase):
    def test_usage_and_weighted_totals(self):
        totals = RunTelemetry()
        for usage in (dict(prompt_tokens=100, prompt_tokens_details={"cached_tokens": 30}),
                      dict(prompt_tokens=100, prompt_cache_hit_tokens=30),
                      dict(input_tokens=65, cache_creation_input_tokens=5, cache_read_input_tokens=30),
                      dict(prompt_tokens=100, cache_read_input_tokens=30)):
            self.assertEqual(extract_usage_metrics(dict(usage, output_tokens=4)),
                             dict(prompt_tokens=100, completion_tokens=4, cached_tokens=30,
                                  uncached_prompt_tokens=70, total_tokens=104))
            totals.add(StepTelemetry.from_response({"usage": usage}, "deepseek-chat", 25, 12))
        self.assertGreater(totals.estimated_cost_usd, 0)
        totals.add(StepTelemetry.from_response({"usage": {"prompt_tokens": 200}}, "unpriced", 20, 3))
        self.assertIsNone(totals.estimated_cost_usd)
        self.assertEqual((totals.prompt_tokens, totals.cached_tokens, totals.uncached_prompt_tokens,
                          totals.cache_hit_ratio, totals.ttft_ms, totals.schema_tokens), (600, 120, 480, .2, 51, 120))

    def test_ttft_and_retry(self):
        for delta in ({"content": "a"}, {"reasoning": "b"}, {"tool_calls": [{"index": 0, "id": "x"}]}):
            response = Mock()
            response.iter_lines.return_value = [
                'data: {"choices":[{"delta":{"role":"assistant","content":""}}]}',
                "data: " + json.dumps({"choices": [{"delta": delta}]}), "data: [DONE]"]
            with patch("opticbench.harness.model_adapter.time.perf_counter", side_effect=[1, 1.25, 2]):
                self.assertEqual(_parse_sse(response, Mock())["_telemetry"],
                                 dict(ttft_ms=250, latency_ms=1000, http_attempts=1))
        payload = dict(model="test", usage={"total_tokens": 3}, choices=[])
        responses = iter([httpx.Response(400, text="temperature"), httpx.Response(200, json=payload)])
        transport = httpx.MockTransport(lambda request: next(responses))
        client = httpx.Client(transport=transport)
        with patch("opticbench.harness.model_adapter.httpx.Client", return_value=Mock(
                __enter__=Mock(return_value=client), __exit__=Mock(return_value=False))), client:
            data = OpenAICompatibleAdapter().chat_completion(endpoint="http://localhost", headers={},
                                                             model="test", messages=[])
        timing = data.pop("_telemetry")
        self.assertEqual(data, payload)
        self.assertEqual(timing["http_attempts"], 2)
        self.assertEqual(timing["latency_ms"], timing["ttft_ms"])


class GovernanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.harness = fixture(Path(tmp.name))
        self.k = self.harness.kernel
        self.pid = self.k.services.project_store.get_active_project_id()
        self.ctx = AgentRunContext(BenchSpec(), self.k.services, project_id=self.pid,
                                   cancel_event=threading.Event(), event_cb=Mock())
        self.req = AiChatRequest(message="optics", model="fixture", api_base="http://localhost",
                                 project_id=self.pid, spec=self.ctx.spec, session_id="wave")

    def test_registration(self):
        ctx = PluginContext(self.k, "invalid")
        for ro, risk in ((False, "low"), (True, "write"), (True, "external"), (True, "medium"), (True, "high")):
            with self.assertRaises(ValueError):
                ctx.register_tool(name="bad", label="bad", description="", parameters={}, handler=Mock(),
                                  read_only=ro, risk_level=risk, deferred=True)
        self.assertIsNone(self.k.get_tool("bad"))
        for opts in ({"allowed_phases": {"invalid"}}, {"effects": {"unknown"}}, {"effects": {"workspace_write"}}):
            with self.assertRaises(ValueError):
                ToolPolicyMeta(True, "low", deferred=True, **opts)
        self.assertEqual(self.k.get_tool("kb_save").policy.risk_level, "medium")
        self.assertEqual(self.k.get_tool("download_and_import_lens").policy.risk_level, "high")

    def test_visibility_and_legacy_execution(self):
        full = self.k.get_openai_tool_schemas(include_hidden=True)
        active = self.k.get_model_tool_schemas()
        self.assertLessEqual(estimate_tokens(active), .65 * estimate_tokens(full))
        self.assertLessEqual(len(json.dumps(active, ensure_ascii=False)), .65 * 32361)
        names = {t["function"]["name"] for t in active}
        aliases = {"search_stock_catalog", "fast_rail_trace", "list_metric_rules", "read_metric_rule",
                   "web_fetch_optics", "web_download_and_import_lens", "memory_save", "memory_search", "memory_delete"}
        self.assertEqual(aliases, {t["name"] for t in self.k.list_tools_meta(True) if t["hidden_alias"]})
        self.assertFalse(aliases & names)
        self.assertFalse(aliases & {t["name"] for t in self.k.list_tools_meta()})
        for name in aliases:
            tool = self.k.get_tool(name)
            self.assertTrue(self.k.get_tool(tool.alias_target))
            with patch.object(tool, "handler", return_value={"ok": True}) as handler:
                self.assertTrue(self.k.execute_tool(name, {}, self.ctx)["ok"])
                handler.assert_called_once()
        deferred = {t["name"] for t in self.k.search_tools(deferred_only=True)}
        self.assertEqual(deferred, {"inspect_metric_rules", "web_search_optics", "web_fetch_page", "list_skills",
                                    "read_skill", "read_spool", "read_attachment", "analyze_lab_beam_image",
                                    "search_literature", "fetch_literature"})
        self.assertFalse(names & deferred)
        self.assertTrue({"kb_delete", "create_skill", "download_and_import_lens", "export_current_zmx",
                         "create_and_load_metric_pack", "import_lens_from_datasheet"} <= names)

    def test_gateway_policy(self):
        self.assertTrue(denial_check(self.k, self.ctx))
        def invoke(name):
            return self.k.execute_tool("invoke_deferred_tool", {"tool_name": name}, self.ctx)
        for name in ("absent", "memory_search", "kb_search", "kb_save", "invoke_deferred_tool"):
            self.assertEqual(invoke(name)["deny_code"], "deferred_policy_denied")
        self.assertTrue(invoke("list_skills")["ok"])
        tool = self.k.get_tool("list_skills")
        with patch.object(tool, "for_args", return_value=replace(tool, deferred=False, read_only=False)):
            self.assertEqual(invoke("list_skills")["deny_code"], "deferred_policy_denied")
        self.ctx.phase = "phase_b"
        self.assertEqual({t["function"]["name"] for t in self.k.get_model_tool_schemas(phase="phase_b")},
                         {"search_tools", "invoke_deferred_tool"})
        self.assertEqual(invoke("list_skills")["deny_code"], "phase_forbidden")
        self.ctx.phase = "general"
        with patch.object(self.k.approval_manager, "before_tool_call",
                          side_effect=lambda tool, *_: "no" if tool.name == "list_skills" else None):
            self.assertEqual(invoke("list_skills")["deny_code"], "approval_denied")
        self.assertEqual(self.k.execute_tool("list_skills", {}, self.ctx, expected=replace(tool))["deny_code"],
                         "tool_changed")
        self.ctx.cancel_event.set()
        self.assertEqual(invoke("list_skills")["deny_code"], "cancelled")

    def test_child_intersection_and_denial(self):
        for allowed, phase, expected in ((None, "general", set(SAFE_TOOLS)),
                                         ({"read_skill", "kb_save"}, "general", {"read_skill"}),
                                         (set(), "general", set()), (None, "phase_b", set())):
            self.ctx.allowed_tools = allowed
            self.ctx.phase = phase
            adapter = ScriptedAdapter([("kb_save", {})])
            with patch.object(adapter, "chat_completion", wraps=adapter.chat_completion) as chat:
                run_child(self.k, adapter, self.ctx, {}, role="review", task="check", max_steps=2, include_bench=False)
                self.assertEqual({t["function"]["name"] for t in chat.call_args.kwargs["tools"]}, expected)
                result = json.loads(chat.call_args.kwargs["messages"][-1]["content"])
                self.assertTrue(result["denied"])
                self.assertEqual(result["deny_code"], "deferred_policy_denied")

    def test_first_write_and_events(self):
        spool = self.k.services.project_store.spool(self.pid)
        data = dict(ok=True, metrics={"width_um": 2}, artifact_id="raw", grid=[[1]*20]*20)
        raw = json.dumps(data)
        summary = json.loads(summarize_tool_payload_on_write("grid", raw, spool))
        self.assertEqual(spool.text(summary["spool_id"]), raw)
        self.assertEqual(summary["metrics"], data["metrics"])
        self.assertEqual(summary["artifact_id"], "raw")
        self.k.register_plugin(PluginMeta("matrix", "matrix"), lambda c: c.register_tool(
            name="matrix", label="grid", description="grid", parameters={}, handler=lambda *_: data))
        plan = [("matrix", {})]*4 + [("build_or_modify_bench", {"title": "changed"})] + [("matrix", {})]*4
        adapter = ScriptedAdapter(plan)
        self.harness.loop.adapter = adapter
        events = []
        out = self.harness.loop.run_turn(self.req, lambda k, d: events.append((k, d)), stream_model=False)
        self.assertFalse(out["error"])
        self.assertEqual(len(adapter.prefixes), 10)
        for a, b in zip(adapter.prefixes, adapter.prefixes[1:]):
            self.assertEqual(a, b[:len(a)])
        first = json.loads(json.loads(adapter.prefixes[1][-1])["content"])
        self.assertEqual(spool.text(first["spool_id"]), raw)
        self.assertNotIn("bench_hash", json.loads(adapter.prefixes[0][0])["content"])
        self.assertEqual(sum("工作台变化" in row.decode() for row in adapter.prefixes[-1]), 1)
        self.assertEqual(sum(k == "telemetry_step" for k, _ in events), 10)
        self.assertEqual(events[-1], ("run_telemetry", out["telemetry"]))
        self.assertEqual(out["telemetry"]["tool_calls"], 9)
        self.assertEqual(out["telemetry"]["completion_tokens"], 100)
        rec = next(e for e in self.harness.session_store.read_session("wave") if e["type"] == "run_telemetry")
        self.assertEqual(rec["data"]["cached_tokens"], 360)

    def test_invalid_args_and_unknown(self):
        adapter = Mock(spec=["chat_completion"])
        self.harness.loop.adapter = adapter
        calls = [dict(id=name, function=dict(name=name, arguments=args))
                 for name, args in (("kb_delete", "{"), ("missing", "{}"))]
        adapter.chat_completion.side_effect = [{"choices": [{"message": {"tool_calls": calls}}]},
                                               {"choices": [{"message": {"content": "done"}}]}]
        with patch.object(self.k.get_tool("kb_delete"), "handler") as handler:
            out = self.harness.run_chat(self.req)
            handler.assert_not_called()
        self.assertEqual(out["telemetry"]["schema_errors"], 2)
        self.assertEqual(out["telemetry"]["tool_errors"], 2)

    def test_all_tasks(self):
        rows = run("all")
        self.assertEqual(len(rows), 10)
        self.assertEqual([row for row in rows if not row["passed"]], [])
