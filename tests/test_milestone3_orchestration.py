"""Offline orchestration tests. No provider, user project, or optical engine."""
import json
import queue
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from opticbench import server
from opticbench.ai_tools import AgentRunContext
from opticbench.harness.builtin_plugins import mount_builtin_plugins
from opticbench.harness.channels import BufferedChannel, HeadlessAgentRunner, SSEChannel
from opticbench.harness.kernel import HarnessKernel, PluginMeta
from opticbench.harness.loop import AgentLoop
from opticbench.harness.mcp_client import McpClientManager
from opticbench.harness.subagent import SAFE_TOOLS
from opticbench.models import AiChatRequest, BenchSpec, UISettingsRequest
from opticbench.projects import ProjectStore
from opticbench.settings import AppSettingsStore


def call(name, uid, **args):
    return dict(id=uid, type="function", function=dict(name=name, arguments=json.dumps(args)))


def answer(*calls, content="done"):
    return {"choices": [{"message": {"content": content, "tool_calls": list(calls)}}]}


class OrchestrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = ProjectStore(self.root / "projects")
        self.pid = self.store.get_active_project_id()
        self.spec = BenchSpec(title="isolated bench")
        self.store.save_workspace(self.pid, {"bench_spec": self.spec.model_dump(mode="json")})
        self.services = SimpleNamespace(project_store=self.store, zemax_service=SimpleNamespace(enabled=False),
                                        sim_service=None, catalog=SimpleNamespace(search=lambda **kw: []))
        self.kernel = HarnessKernel(self.services)
        mount_builtin_plugins(self.kernel, self.root)
        self.adapter = Mock(spec=["chat_completion"])
        self.loop = AgentLoop(self.kernel, self.adapter)
        self.harness = SimpleNamespace(loop=self.loop, kernel=self.kernel, data_dir=self.root,
                                       root_dir=self.root, get_chat_run_status=self.loop.get_run_status)
        self.req = AiChatRequest(project_id=self.pid, message="parent-private", spec=self.spec,
                                 model="stub", api_key="fake", api_base="http://localhost:4321", run_id="m3")
        self.events = []

    def emit(self, kind, data):
        self.events.append((kind, data))

    def register(self, handler):
        def register(ctx):
            for name in ("read", "write"):
                ctx.register_tool(name=name, label=name, description=name, parameters={}, handler=handler,
                                  read_only=name == "read", risk_level="low" if name == "read" else "write")
        self.kernel.register_plugin(PluginMeta(id="test-plugin", name="test"), register)

    def test_parallel_order_and_write_barriers(self):
        times = {}
        barrier = threading.Barrier(3, timeout=1)

        def handle(args, ctx):
            i = args["i"]
            start = time.monotonic()
            if i < 3:
                barrier.wait()
            time.sleep([0.25, 0.2, 0.15, 0.03, 0.03, 0.01][i])
            times[i] = start, time.monotonic()
            return {"ok": True, "i": i}

        self.register(handle)
        calls = [call(name, f"id{i}", i=i) for i, name in enumerate(
            ("read", "read", "read", "write", "write", "read"))]
        self.adapter.chat_completion.side_effect = [answer(*calls), answer()]
        out = self.loop.run_turn(self.req, self.emit)
        self.assertIsNone(out["error"])
        self.assertLess(max(times[i][1] for i in range(3)) - min(times[i][0] for i in range(3)), 0.55)
        self.assertLessEqual(max(times[i][1] for i in range(3)), times[3][0])
        self.assertLessEqual(times[3][1], times[4][0])
        self.assertLessEqual(times[4][1], times[5][0])
        results = [m for m in self.adapter.chat_completion.call_args.kwargs["messages"] if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in results], [c["id"] for c in calls])
        self.assertEqual([json.loads(m["content"])["i"] for m in results], list(range(6)))

    def test_ordered_parallel_plans_and_cancelled_queue(self):
        plans = [call("update_plan", str(i), steps=[dict(title=str(i), status="done")]) for i in range(5)]
        self.adapter.chat_completion.side_effect = [answer(*plans), answer()]
        self.loop.run_turn(self.req, self.emit)
        self.assertEqual([d["steps"][0]["title"] for k, d in self.events if k == "plan_update"],
                         ["0", "1", "2", "3", "4"])

        started = []
        barrier = threading.Barrier(4, timeout=1)

        def handle(args, ctx):
            started.append(args["i"])
            barrier.wait()
            ctx.cancel_event.set()
            return {"ok": True}

        self.register(handle)
        self.adapter.chat_completion.side_effect = [answer(
            *(call("read", str(i), i=i) for i in range(9)), call("write", "w", i=10))]
        result = self.loop.run_turn(self.req)
        self.assertTrue(result["cancelled"])
        self.assertEqual(sorted(started), [0, 1, 2, 3])

    def test_isolated_child(self):
        self.store.knowledge(self.pid).upsert(title="marker", content="private evidence")
        self.adapter.chat_completion.side_effect = [
            answer(call("delegate_subtask", "a", role="reviewer", task="find marker", max_steps=25)),
            answer(call("kb_search", "b", scope="project", query="marker"),
                   call("delegate_subtask", "c"), call("kb_save", "d", title="bad", content="bad"),
                   call("build_or_modify_bench", "e")),
            answer(content="distilled"), answer(content="parent done")]
        result = self.loop.run_turn(self.req, self.emit)
        self.assertEqual(result["reply"], "parent done")
        parent, child, followup, final = [c.kwargs for c in self.adapter.chat_completion.call_args_list]
        for key in ("endpoint", "headers", "model"):
            self.assertEqual(parent[key], child[key])
        self.assertEqual(len(child["messages"]), 2)
        self.assertNotIn("parent-private", str(child["messages"]))
        self.assertIn(self.spec.title, str(child["messages"]))
        self.assertEqual({s["function"]["name"] for s in child["tools"]}, set(SAFE_TOOLS))
        self.assertIn("private evidence", str(followup["messages"]))
        self.assertNotIn("private evidence", str(final["messages"]))
        payload = json.loads(final["messages"][-1]["content"])
        self.assertEqual(set(payload), {"ok", "role", "summary", "steps_used", "tool_traces", "elapsed_ms"})
        self.assertEqual(payload["summary"], "distilled")
        self.assertEqual([t["ok"] for t in payload["tool_traces"]], [True, False, False, False])
        self.assertEqual(len(self.store.knowledge(self.pid).search()), 1)
        self.assertEqual(result["ui_sync"], {})
        self.assertEqual(dict(self.events)["subagent_start"]["max_steps"], 12)
        self.assertTrue(dict(self.events)["subagent_done"]["ok"])
        self.assertNotIn("private evidence", str(self.store.get_chat_transcript(self.pid)))

    def test_child_timeout_and_no_bench(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def chat(**kw):
            if len(kw["tools"]) == len(SAFE_TOOLS):
                release.wait(2)
                return answer()
            if kw["messages"][-1]["role"] == "user":
                return answer(call("delegate_subtask", "a", role="abc", task="test", include_bench=False))
            return answer()

        self.adapter.chat_completion.side_effect = chat
        with patch("opticbench.harness.subagent.TIMEOUT_S", 0.1):
            self.loop.run_turn(self.req, self.emit)
        release.set()
        child = self.adapter.chat_completion.call_args_list[1].kwargs
        self.assertNotIn(self.spec.title, str(child["messages"]))
        self.assertFalse(dict(self.events)["subagent_done"]["ok"])
        self.assertLess(dict(self.events)["subagent_done"]["elapsed_ms"], 500)

    def test_guard_and_authenticated_resolution(self):
        calls = []
        self.register(lambda args, ctx: calls.append(args["i"]) or {"ok": True})
        self.adapter.chat_completion.side_effect = [answer(
            call("read", "r", i=0), *(call("write", str(i), i=i, token="private") for i in range(1, 5))), answer()]
        pending = queue.Queue()

        def emit(kind, data):
            if kind == "approval_required":
                pending.put(data)

        self.req.approval_mode = "ask_write"
        thread = threading.Thread(target=self.loop.run_turn, args=(self.req, emit), daemon=True)
        client = TestClient(server.app)
        self.addCleanup(client.close)
        with patch.object(server, "harness", self.harness):
            self.assertEqual(client.get("/api/ai/approvals/pending").status_code, 403)
            thread.start()
            self.addCleanup(self.loop.cancel_run, "m3")
            for decision, expected in [("allow_once", [0]), ("deny", [0, 1]), ("allow_run", [0, 1])]:
                record = pending.get(timeout=3)
                self.assertEqual(record["tool"], "write")
                self.assertNotIn("private", record["args_preview"])
                self.assertEqual(self.loop.get_run_status("m3")["pending_approval"], record)
                self.assertEqual(calls, expected)
                url = "/api/ai/approval/" + record["approval_id"]
                self.assertEqual(client.post(url, json={"decision": decision}).status_code, 403)
                hdr = {"X-OpticBench-Token": server.SESSION_TOKEN}
                self.assertEqual(client.get("/api/ai/approvals/pending", headers=hdr).json(), [record])
                self.assertEqual(client.post(url, headers=hdr, json={"decision": "invalid"}).status_code, 422)
                response = client.post(url, headers=hdr, json={"decision": decision, "reason": "test"})
                self.assertEqual(response.json()["approval"]["status"], decision)
                self.assertEqual(client.post(url, headers=hdr, json={"decision": decision}).status_code, 404)
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(calls, [0, 1, 3, 4])
            self.assertEqual(client.get("/api/ai/approvals/pending", headers=hdr).json(), [])
            self.assertIsNone(self.loop.get_run_status("m3")["pending_approval"])

    def test_stream_saved_policy_and_subagent_events(self):
        settings = AppSettingsStore(self.root / "app_settings.json", detector=dict)
        credentials = Mock()
        credentials.resolve_runtime_credentials.return_value = ("http://localhost:4321", "", "stub")
        client = TestClient(server.app)
        self.addCleanup(client.close)
        hdr = {"X-OpticBench-Token": server.SESSION_TOKEN}
        self.adapter.chat_completion.side_effect = [
            answer(call("delegate_subtask", "sub", task="check", role="review")),
            answer(content="checked"), answer(call("kb_save", "s", title="test", content="pending")), answer()]
        requests = queue.Queue()
        channel = SSEChannel()
        emit = channel.emit

        def capture(kind, data):
            emit(kind, data)
            if kind == "approval_required":
                requests.put(data)

        channel.emit = capture
        responses = []
        with patch.multiple(server, app_settings=settings, harness=self.harness, credential_store=credentials,
                            SSEChannel=lambda: channel):
            prefs = client.put("/api/settings/ui", headers=hdr, json={"approval_mode": "ask_write"})
            self.assertEqual(prefs.json()["approval_mode"], "ask_write")
            thread = threading.Thread(target=lambda: responses.append(client.post(
                "/api/ai/chat/stream", headers=hdr, json=self.req.model_dump(mode="json"))), daemon=True)
            thread.start()
            self.addCleanup(self.loop.cancel_run, "m3")
            approval = requests.get(timeout=3)
            self.assertEqual(approval["tool"], "kb_save")
            self.assertFalse(self.store.knowledge(self.pid).search())
            status = "/api/ai/chat/status/m3"
            self.assertNotIn("pending_approval", client.get(status).json())
            self.assertEqual(client.get(status, headers=hdr).json()["pending_approval"], approval)
            client.post("/api/ai/approval/" + approval["approval_id"], headers=hdr, json={"decision": "allow_once"})
            thread.join(3)
            self.assertFalse(thread.is_alive())
        self.assertEqual(len(self.store.knowledge(self.pid).search()), 1)
        kinds = [line[7:] for line in responses[0].text.splitlines() if line.startswith("event: ")]
        self.assertEqual([k for k in kinds if k not in ("context_usage", "tool_start", "tool_result")],
                         ["run_start", "subagent_start", "subagent_done", "approval_required",
                          "approval_resolved", "done"])

    def test_cancel_approval_and_policy(self):
        handler = Mock(return_value={"ok": True})
        self.register(handler)
        ctx = AgentRunContext(self.spec, self.services)
        self.assertTrue(self.kernel.execute_tool("write", {}, ctx)["ok"])
        self.assertEqual(handler.call_count, 1)
        self.req.approval_mode = "ask_all"
        self.adapter.chat_completion.side_effect = [answer(call("read", "a"))]
        waiting = threading.Event()
        thread = threading.Thread(target=self.loop.run_turn, args=(self.req,
            lambda kind, data: waiting.set() if kind == "approval_required" else None), daemon=True)
        thread.start()
        self.assertTrue(waiting.wait(2))
        self.loop.cancel_run("m3")
        thread.join(0.6)
        self.assertFalse(thread.is_alive())
        self.assertEqual(handler.call_count, 1)
        self.assertEqual(self.loop.get_run_status("m3")["status"], "cancelled")
        manager = self.kernel.approval_manager
        self.assertEqual(manager.pending(), [])
        self.assertEqual(manager.evaluate(self.kernel.get_tool("update_plan"), {}, "ask_all", set()), "allow")
        self.assertEqual(manager.request_approval("r", "t", "t", "low", {}, None, None, 0.01).status, "timeout")

    def test_metadata_and_mcp(self):
        for name in SAFE_TOOLS:
            self.assertTrue(self.kernel.get_tool(name).read_only)
        for name in ("kb_delete", "memory_delete", "build_or_modify_bench", "zemax_core_analysis"):
            self.assertEqual(self.kernel.get_tool(name).risk_level, "write")
        self.assertEqual(self.kernel.get_tool("web_download_and_import_lens").risk_level, "external")
        metric = self.kernel.get_tool("list_and_evaluate_metrics")
        self.assertFalse(metric.for_args({}).read_only)
        self.assertTrue(metric.for_args({"evaluate_now": False}).read_only)
        self.assertFalse(self.kernel.get_tool("fast_rail_preview").for_args({"auto_align_image_plane": True}).read_only)
        with patch("opticbench.harness.mcp_client._Connection") as conn:
            conn.return_value.closed = False
            conn.return_value.process = None
            conn.return_value.discover.return_value = [{"name": "save"},
                {"name": "get", "annotations": {"readOnlyHint": True}}]
            manager = McpClientManager(self.kernel, self.root)
            self.addCleanup(manager.close)
            manager.upsert({"id": "stub", "name": "stub", "transport": "stdio", "command": "stub", "enabled": True, "trusted_annotations": True})
            self.assertEqual(self.kernel.get_tool("mcp_stub__save").risk_level, "external")
            self.assertTrue(self.kernel.get_tool("mcp_stub__get").read_only)

    def test_headless_channels(self):
        settings = AppSettingsStore(self.root / "app_settings.json", detector=dict)
        self.assertEqual(UISettingsRequest().approval_mode, "auto")
        settings.set_ui_settings({"approval_mode": "ask_write"})
        runner = HeadlessAgentRunner(self.harness)
        channel = BufferedChannel()
        self.adapter.chat_completion.side_effect = [answer(call("kb_search", "a")), answer()]
        with patch.object(runner.credentials, "resolve_runtime_credentials",
                          return_value=("http://localhost:4321", "", "saved")) as credentials:
            result = runner.run(channel, project_id=self.pid, message="test")
            credentials.assert_called_once_with(None, None, None)
        self.assertEqual(result["model"], "saved")
        self.assertIn(self.spec.title, self.adapter.chat_completion.call_args.kwargs["messages"][0]["content"])
        self.assertEqual([e.type for e in channel.events], ["run_start", "context_usage", "tool_start",
                                                            "tool_result", "context_usage", "done"])
        self.assertTrue(channel.is_closed())
        stream = SSEChannel(keepalive_s=0.01)
        frames = stream.iter_sse()
        self.assertTrue(next(frames).startswith(":"))
        self.adapter.chat_completion.side_effect = [answer(content="光路")]
        runner.run(stream, project_id=self.pid, message="test",
                   model_override={"api_base": "http://localhost:1234", "model": "override"})
        data = list(frames)
        self.assertTrue(data[0].startswith("event: run_start\n"))
        self.assertTrue(data[-1].startswith("event: done\n"))
        self.assertIn("光路", data[-1])
        self.assertTrue(stream.is_closed())


if __name__ == "__main__":
    unittest.main()
