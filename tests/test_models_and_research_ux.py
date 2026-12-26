"""Offline model discovery, credential binding and research-mode regression tests."""
import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
from fastapi.testclient import TestClient

from opticbench.ai_tools import AgentRunContext
from opticbench.credentials import AiCredentialStore
from opticbench.harness.builtin_plugins import mount_builtin_plugins
from opticbench.harness.channels import BufferedChannel, HeadlessAgentRunner
from opticbench.harness.compaction import extract_model_context_window, resolve_context_window_info
from opticbench.harness.kernel import HarnessKernel
from opticbench.harness.loop import AgentLoop
from opticbench.harness.model_adapter import OpenAICompatibleAdapter, normalize_models_endpoint
from opticbench.models import AiChatRequest, BenchSpec
from opticbench.projects import ProjectStore
from tests.test_knowledge_and_compaction import call, completion


class DiscoveryTests(unittest.TestCase):
    def test_metadata(self):
        for bad in (True, False, None, float("nan"), 1024.5, 1023, 10000001, "4096.0", "1e5",
                    "128k", "-2048", "2_048", "9" * 5000, [], {}):
            self.assertIsNone(extract_model_context_window({"context_length": bad}))
        for field in ("context_length", "context_window", "max_model_len", "max_context_length",
                      "loaded_context_length", "input_token_limit", "max_input_tokens"):
            self.assertEqual(extract_model_context_window({field: "8192", "limits": {"context": 2048}}), 8192)
        for key, field in (("top_provider", "context_length"), ("limits", "context"),
                           ("limits", "max_context_tokens"), ("architecture", "context_length"),
                           ("meta", "context_length")):
            self.assertEqual(extract_model_context_window({"limits": [], key: {field: 1024}}), 1024)

    def test_resolution(self):
        families = {
            1000000: "google/Gemini-1.5-pro gemini-2.5-pro gemini-3 gpt-4.1-mini llama4 llama-4 qwen-long qwen2.5-1m qwen-2.5-1m",
            400000: "openai/GPT-5 gpt-6",
            256000: "gemini qwen3 qwen-3 kimi-k2.5 grok-4",
            200000: "anthropic/claude openai/o3 o4-mini o1",
            128000: "deepseek/chat gpt-4o gpt-4-turbo glm-4 kimi qwen moonshot-v1-128k grok-3 llama3 llama-3",
            32000: "moonshot-v1-32k",
            8192: "moonshot-v1-8k",
        }
        for size, names in families.items():
            for name in names.split():
                self.assertEqual(resolve_context_window_info(name), dict(
                    context_window=size, source="model_rule", source_label="按模型识别"), name)
        self.assertEqual(resolve_context_window_info("foo3")["source"], "default")
        self.assertEqual(resolve_context_window_info("gpt-5", 0, 8192)["source"], "api_metadata")
        self.assertEqual(resolve_context_window_info("gpt-5", 4096, 8192), dict(
            context_window=4096, source="manual", source_label="手动设置"))

    def test_endpoints(self):
        self.assertEqual(normalize_models_endpoint(""), "")
        for suffix in ("/v1", "/v1beta", "/openai"):
            base = "https://example.org" + suffix
            for tail in ("", "/", "/chat/completions", "/models"):
                self.assertEqual(normalize_models_endpoint(base + tail), base + "/models")
        self.assertEqual(normalize_models_endpoint("http://localhost"), "http://localhost/v1/models")

    def discover(self, handler, base="https://example.org", key="test-secret"):
        client = httpx.Client(transport=httpx.MockTransport(handler))
        with patch("httpx.Client", return_value=client) as factory:
            result = OpenAICompatibleAdapter().list_models(base, key)
        factory.assert_called_once_with(timeout=15.0, trust_env="localhost" not in base)
        return result

    def test_providers(self):
        def handle(req):
            self.assertEqual(req.headers["Authorization"], "Bearer test-secret")
            self.assertEqual(req.url.path, "/v1/models")
            return httpx.Response(200, json={"data": [
                {"id": "gpt-5", "owned_by": "openai"}, {"id": "gpt-5"}, {"id": " "}, {"id": 4},
                {"id": "router", "context_length": 262144}, {"id": "vllm", "max_model_len": 32768}]})

        models = self.discover(handle)["models"]
        self.assertEqual([m["context_window"] for m in models], [400000, 262144, 32768])
        self.assertIsNone(models[0]["api_context_window"])
        self.assertEqual(models[1]["context_source"], "api_metadata")
        result = self.discover(lambda req: httpx.Response(200, json=[{"id": str(i)} for i in range(510)]))
        self.assertEqual(result["count"], 500)

    def test_local(self):
        def handle(req):
            self.assertNotIn("Authorization", req.headers)
            if req.method == "GET":
                return httpx.Response(200, json={"models": [{"id": "a"}, {"id": "b"}]})
            self.assertEqual(req.url.path, "/api/show")
            self.assertLessEqual(req.extensions["timeout"]["read"], 1.5)
            if json.loads(req.content)["model"] == "a":
                return httpx.Response(200, json={"model_info": {"llama.context_length": 65536}})
            return httpx.Response(404)

        models = self.discover(handle, "http://localhost:11434", "")["models"]
        self.assertEqual([m["api_context_window"] for m in models], [65536, None])

    def test_errors(self):
        with patch("httpx.Client") as client:
            for base in ("ftp://localhost", "https://example.org"):
                self.assertFalse(OpenAICompatibleAdapter().list_models(base)["ok"])
            client.assert_not_called()
        result = self.discover(lambda req: httpx.Response(401, json={"error": "bad test-secret"}))
        self.assertFalse(result["ok"])
        self.assertIn("401", result["message"])
        self.assertNotIn("test-secret", str(result))
        self.assertEqual(result["models"], [])


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.creds = AiCredentialStore(self.root / "credentials.json")
        self.base = "http://localhost:1234/v1"
        self.store = ProjectStore(self.root / "projects")
        self.pid = self.store.get_active_project_id()
        self.kernel = HarnessKernel(SimpleNamespace(project_store=self.store, sim_service=None,
                                                    zemax_service=SimpleNamespace(enabled=False)))
        mount_builtin_plugins(self.kernel, self.root)
        self.adapter = Mock(spec=["chat_completion"])
        self.loop = AgentLoop(self.kernel, self.adapter)

    def test_route_key_binding(self):
        from opticbench import server

        client = TestClient(server.app, headers={"X-OpticBench-Token": server.SESSION_TOKEN})
        self.addCleanup(client.close)
        with patch.object(server, "credential_store", self.creds), patch.object(
                server.harness, "list_models", return_value={"ok": True}) as listing:
            saved = client.post("/api/ai/config", json=dict(api_base=self.base, model="a",
                                api_key="test-secret", model_context_window=65536)).json()
            self.assertEqual(saved["resolved_context_window"], 65536)
            self.assertEqual(saved["context_source"], "api_metadata")
            for base, key in ((self.base + "/", "test-secret"), ("https://elsewhere.invalid", ""),
                              (self.base + "/other", "")):
                response = client.post("/api/ai/models", json={"api_base": base, "api_key": ""})
                self.assertTrue(response.json()["ok"])
                listing.assert_called_with(base, key)
        for base, model in ((self.base, "b"), (self.base + "/other", "a")):
            self.creds.save_config(api_base=self.base, model="a", model_context_window=65536)
            self.assertEqual(self.creds.save_config(api_base=base, model=model)["model_context_window"], 0)

    def test_runner_context_usage(self):
        self.creds.save_config(api_base=self.base, model="gpt-5", model_context_window=65536)
        runner = HeadlessAgentRunner(SimpleNamespace(loop=self.loop), credentials=self.creds)
        self.adapter.chat_completion.return_value = completion()
        for options, expected in ((dict(api_base=self.base + "/", context_window_tokens=0), 65536),
                                  (dict(context_window_tokens=88888), 88888),
                                  (dict(model_context_window=77777), 77777),
                                  (dict(api_base="http://localhost:1235"), 400000),
                                  (dict(model="claude"), 200000)):
            channel = BufferedChannel()
            runner.run(channel, project_id=self.pid, message="hello", spec=BenchSpec(), **options)
            windows = [e.data["context_window"] for e in channel.events if e.type == "context_usage"]
            self.assertEqual(set(windows), {expected})

    def test_research_snapshots(self):
        name = "manage_scheme_comparison"
        tool = self.kernel.get_tool(name)
        reads = ["list", "catalog", "compare"]
        writes = ["save", "set_metrics", "delete"]
        for action in reads + writes:
            effective = tool.for_args({"action": action})
            self.assertEqual(effective.read_only, action in reads)
            self.assertEqual(effective.risk_level, "low" if action in reads else "write")
            self.assertEqual(effective.effects, set() if action in reads else {"workspace_write"})
        originals = {n: deepcopy(self.kernel.get_tool(n).parameters) for n in (name, "run_python_calc")}
        with self.store.comparison(self.pid) as store:
            a, b = [store.save_snapshot(label, BenchSpec())["id"] for label in ("A", "B")]
        for phase in ("phase_a", "phase_b"):
            req = AiChatRequest(message="compare", project_id=self.pid, model="stub", spec=BenchSpec(),
                                api_base=self.base, research_mode=True, approval_mode="ask_write")
            calls = [call(name, action="list"), call(name, action="compare", id_a=a, id_b=b)]
            calls.extend(call(name, action=action) for action in writes)
            for i, c in enumerate(calls):
                c["id"] = f"call_{i}"
            self.adapter.chat_completion.side_effect = [completion("", calls), completion()]
            with patch("opticbench.harness.loop.AgentRunContext", side_effect=lambda **kw:
                       AgentRunContext(**dict(kw, research_phase=phase))):
                self.loop.run_turn(req)
            opts = self.adapter.chat_completion.call_args.kwargs
            schema = next(t["function"] for t in opts["tools"] if t["function"]["name"] == name)
            self.assertEqual(schema["parameters"]["properties"]["action"]["enum"], reads)
            for n, params in originals.items():
                self.assertEqual(self.kernel.get_tool(n).parameters, params)
            results = [json.loads(m["content"]) for m in opts["messages"] if m["role"] == "tool"][-5:]
            self.assertEqual(len(results), 5)
            for result in results[:2]:
                self.assertTrue(result["ok"], result)
            for result in results[2:]:
                self.assertEqual(result["deny_code"], "tool_not_allowed")
                self.assertIn("科研模式仅允许只读", result["error"])
