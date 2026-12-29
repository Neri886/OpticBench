"""Offline milestone tests; no provider credentials or optical engines needed."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
from fastapi.testclient import TestClient

from opticbench.ai_tools import AgentRunContext
from opticbench.harness.builtin_plugins import mount_builtin_plugins
from opticbench.harness.compaction import ToolSpool, estimate_tokens, infer_context_window, is_context_overflow
from opticbench.harness.kernel import HarnessKernel
from opticbench.harness.loop import AgentLoop
from opticbench.harness.model_adapter import OpenAICompatibleAdapter
from opticbench.knowledge import KnowledgeStore
from opticbench.models import AiChatRequest, BenchSpec, UISettingsRequest
from opticbench.projects import ProjectStore
from opticbench.settings import AppSettingsStore


def completion(content="ok", calls=None, tokens=None):
    return {"choices": [{"message": {"content": content, "tool_calls": calls}}],
            "usage": {"prompt_tokens": tokens}}


def call(name, **args):
    return {"id": "call_1", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


class MilestoneTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = ProjectStore(self.root / "projects")
        self.pid = self.store.get_active_project_id()
        self.local = self.store.knowledge(self.pid)
        self.services = SimpleNamespace(project_store=self.store, zemax_service=SimpleNamespace(enabled=False),
                                        sim_service=None, catalog=SimpleNamespace(search=lambda **kw: []))
        self.kernel = HarnessKernel(self.services)
        mount_builtin_plugins(self.kernel, self.root)
        self.ctx = AgentRunContext(BenchSpec(), self.services, project_id=self.pid)
        self.req = AiChatRequest(message="next", project_id=self.pid, model="stub", spec=BenchSpec(),
                                 api_base="http://localhost:1234")
        self.adapter = Mock(spec=["chat_completion"])
        self.loop = AgentLoop(self.kernel, self.adapter)
        self.events = []

    def emit(self, kind, data):
        self.events.append((kind, data))

    def turn(self, msg, reply):
        self.store.append_session_event(self.pid, "turn_start", {"user_message": msg})
        self.store.append_session_event(self.pid, "turn_end", {"reply": reply})

    def test_seed_filter_fts_like_and_isolation(self):
        kb = self.store.global_knowledge
        self.assertEqual(kb.path, (self.root / "knowledge/global.sqlite").resolve())
        self.assertEqual(len(kb.search()), 8)
        self.assertEqual(len(kb.search(tags=["zemax"])), 2)
        self.assertIn("WFNO", kb.search("惠更斯", tags=["psf"], category="optics")[0]["content"])
        self.assertEqual(len(kb.search("axicon")), 1)
        self.assertEqual(len(kb.search("尖端钝")), 1)
        self.assertFalse(self.local.search())
        row = kb.search("Strehl")[0]
        kb.delete(row["id"])
        self.assertEqual(len(KnowledgeStore(kb.path, global_scope=True).search()), 7)
        saved = self.local.import_file("实验.md", "# 已确认口径 10mm".encode())
        self.local.update(saved["id"], tags=["Lab", "lab"], content="记录焦移")
        self.assertEqual(self.local.tags(), ["lab"])
        self.assertFalse(self.local.search("口径"))
        self.assertEqual(len(self.local.search("焦移", tags=["lab"])), 1)
        b = self.store.create_project("B")["id"]
        self.assertFalse(self.store.knowledge(b).search())
        self.local.vector_scorer = lambda q, s: float("焦移" in s)
        self.assertEqual(self.local.search("shift")[0]["id"], saved["id"])

    def test_migration_retains_original_and_does_not_resurrect_deletions(self):
        legacy = self.root / "memory.sqlite"
        db = sqlite3.connect(legacy)
        db.execute("CREATE TABLE memories(id,key,title,content,category,source,pinned,created_at,updated_at)")
        db.execute("INSERT INTO memories VALUES('id','k','测量','123nm','finding','user',1,123,124)")
        db.commit()
        db.close()
        before = legacy.read_bytes()
        path = self.root / "knowledge.sqlite"
        kb = KnowledgeStore(path)
        self.assertEqual(kb.search("123nm")[0]["created_at"], 123)
        kb.delete("id")
        self.assertFalse(KnowledgeStore(path).search())
        self.assertEqual(legacy.read_bytes(), before)

    def test_on_demand_only(self):
        for scope in ("global", "project"):
            args = dict(title="needle", scope=scope, content="private-" + scope, tags=["tag"])
            saved = self.kernel.execute_tool("kb_save", args, self.ctx)
            self.assertTrue(saved["ok"], saved)
        self.adapter.chat_completion.return_value = completion()
        self.loop.run_turn(self.req)
        prompt = self.adapter.chat_completion.call_args.kwargs["messages"][0]["content"]
        self.assertNotIn("private-", prompt)
        entries = self.kernel.execute_tool("kb_search", {"query": "needle", "tags": ["tag"]}, self.ctx)["entries"]
        self.assertEqual({e["scope"] for e in entries}, {"global", "project"})
        self.assertTrue(self.kernel.execute_tool("kb_delete", {"entry_id": entries[0]["id"]}, self.ctx)["ok"])
        self.assertFalse(self.local.search())

    def test_accounting_and_limits(self):
        for name in ("gpt-5", "gpt-6"):
            self.assertEqual(infer_context_window(name), 400000)
        for name in ("gpt-4.1", "gemini-2.5-pro"):
            self.assertEqual(infer_context_window(name), 1000000)
        for name in ("o1", "o3-mini", "o4", "claude"):
            self.assertEqual(infer_context_window(name), 200000)
        for name in ("gpt-4o", "qwen", "deepseek", "unknown"):
            self.assertEqual(infer_context_window(name), 128000)
        self.assertEqual(infer_context_window("Gemini"), 256000)
        self.assertEqual(infer_context_window("Gemini", 8192), 8192)
        self.assertAlmostEqual(estimate_tokens("光" * 135), 100, delta=1)
        self.assertAlmostEqual(estimate_tokens("a" * 360), 100, delta=1)
        self.assertGreater(estimate_tokens([{"role": "user", "content": "hello"}]), 5)
        for status, reason in [(400, "maximum context length"), (413, "prompt is too long"), (422, "too many tokens")]:
            response = httpx.Response(status, text=reason, request=httpx.Request("POST", "http://localhost"))
            self.assertTrue(is_context_overflow(httpx.HTTPStatusError("", request=response.request, response=response)))

    def test_spool_paging_and_micro_compaction(self):
        spool = ToolSpool(self.local.path.parent / "spool")
        raw = json.dumps({"value": "x" * 6000})
        self.assertEqual(spool.preview("0" * 4000), "0" * 4000)
        info = json.loads(spool.preview(raw))
        sid = info["spool_id"]
        self.assertTrue(info["_spooled"])
        self.assertEqual(info["total_chars"], len(raw))
        result = self.kernel.execute_tool("read_spool", dict(spool_id=sid, offset=5), self.ctx)
        self.assertEqual(result["content"], raw[5:4005])
        for bad in ("../secret", "0" * 32):
            self.assertFalse(self.kernel.execute_tool("read_spool", {"spool_id": bad}, self.ctx)["ok"])
        self.adapter.chat_completion.side_effect = [completion("", [call("large")]) for _ in range(5)] + [completion()]
        with patch.object(self.kernel, "execute_tool", return_value={"ok": True, "data": "x" * 1000}):
            self.loop.run_turn(self.req)
        tools = [json.loads(m["content"]) for m in self.adapter.chat_completion.call_args.kwargs["messages"]
                 if m["role"] == "tool"]
        self.assertEqual(len(tools[0]["preview"]), 350)
        self.assertTrue(all("data" in item for item in tools[1:]))

    def test_rolling_domain_archive_and_reported_usage(self):
        self.turn("口径 8mm", "实测波长 532nm")
        self.adapter.chat_completion.return_value = completion(tokens=110000)
        result = self.loop.run_turn(self.req, on_event=self.emit)
        self.assertIn("532nm", result["compacted"]["summary"])
        self.assertTrue(any(k == "context_usage" and p["source"] == "api" for k, p in self.events))
        for i in range(4):
            self.turn("目标" * 5000, "实测波长 532nm。" + "下一步" * 3000)
            data = self.store.compact_session(self.pid, keep_recent_turns=0)
            self.assertLessEqual(len(data["summary"]), 8000)
            self.assertEqual(data["summary"].count("### 专业光学"), 1)
            self.assertIn("口径 8mm", data["summary"])
        self.store.clear_session(self.pid)
        entries = self.local.search("532nm", tags=["compacted", "domain", "project-knowledge"])
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["source"], "compaction")

    def test_emergency_retry_preserves_tool_pair_and_does_not_repeat_action(self):
        for i in range(5):
            self.turn(f"history-{i}", "design " * 80)
        self.adapter.chat_completion.side_effect = [
            completion("", [call("large")]), RuntimeError("CONTEXT_WINDOW_EXCEEDED"), completion("recovered")]
        with patch.object(self.kernel, "execute_tool", return_value={"ok": True, "data": "x" * 6500}) as execute:
            result = self.loop.run_turn(self.req, on_event=self.emit)
        self.assertEqual(result["reply"], "recovered")
        execute.assert_called_once()
        self.assertEqual(self.adapter.chat_completion.call_count, 3)
        self.assertIn(("compacted", {**result["compacted"], "emergency": True}), self.events)
        messages = self.adapter.chat_completion.call_args.kwargs["messages"]
        self.assertEqual(sum(m["role"] == "user" for m in messages), 3)
        self.assertEqual(messages[-1]["tool_call_id"], messages[-2]["tool_calls"][0]["id"])
        self.assertEqual(len(json.loads(messages[-1]["content"])["preview"]), 350)

    def test_retry_is_bounded(self):
        self.adapter.chat_completion.side_effect = RuntimeError("context_length_exceeded")
        result = self.loop.run_turn(self.req)
        self.assertTrue(result["error"])
        self.assertEqual(self.adapter.chat_completion.call_count, 2)

    def test_provider_stream_and_rejection(self):
        chunks = [{"choices": [{"delta": d}]} for d in [
            {"reasoning": "think"}, {"reasoning_content": "!"},
            {"content": "ok"}, {"tool_calls": [{"index": 0, "id": "tool",
               "function": {"name": "update_", "arguments": '{"steps":'}}]},
            {"tool_calls": [{"index": 0, "function": {"name": "plan", "arguments": "[]}"}}]}]]
        chunks.append({"usage": {"prompt_tokens": 98}, "choices": []})
        sse = "".join("data: " + json.dumps(c) + "\n\n" for c in chunks) + "data: [DONE]\n\n"
        bodies = []

        def handler(req):
            bodies.append(json.loads(req.content))
            if len(bodies) == 1:
                return httpx.Response(200, text=sse)
            if len(bodies) == 2:
                return httpx.Response(400, text="stream unsupported")
            return httpx.Response(200, json=completion("fallback"))

        client = httpx.Client
        with patch("opticbench.harness.model_adapter.httpx.Client",
                   side_effect=lambda **kw: client(transport=httpx.MockTransport(handler))):
            adapter = OpenAICompatibleAdapter()
            args = dict(endpoint="http://localhost", headers={}, model="test", messages=[], on_event=self.emit)
            data = adapter.stream_chat_completion(**args)
            msg = data["choices"][0]["message"]
            self.assertEqual(msg["reasoning_content"], "think!")
            self.assertEqual(msg["tool_calls"][0]["function"], {"name": "update_plan", "arguments": '{"steps":[]}'})
            self.assertEqual(data["usage"]["prompt_tokens"], 98)
            self.assertIn(("content_delta", {"delta": "ok"}), self.events)
            self.assertEqual(adapter.stream_chat_completion(**args)["choices"][0]["message"]["content"], "fallback")
            self.assertNotIn("stream", bodies[-1])

    def client(self):
        from opticbench import server
        settings = AppSettingsStore(self.root / "app_settings.json", detector=dict)
        creds = Mock()
        creds.resolve_runtime_credentials.return_value = ("http://localhost:1234", "", "stub")
        harness = SimpleNamespace(loop=self.loop, run_chat=self.loop.run_turn)
        mocks = patch.multiple(server, project_store=self.store, harness=harness,
                               app_settings=settings, credential_store=creds)
        mocks.start()
        self.addCleanup(mocks.stop)
        client = TestClient(server.app)
        self.addCleanup(client.close)
        self.assertEqual(client.get("/api/knowledge/global").status_code, 403)
        self.assertEqual(client.post("/api/ai/chat/stream", json={}).status_code, 403)
        client.headers["X-OpticBench-Token"] = server.SESSION_TOKEN
        return client

    def test_settings_and_crud(self):
        client = self.client()
        for url in ("/api/knowledge/global", f"/api/projects/{self.pid}/knowledge"):
            self.assertEqual(client.get(url, headers={"Origin": "https://evil.invalid"}).status_code, 403)
            self.assertEqual(client.get(url, headers={"Host": "evil.invalid"}).status_code, 403)
            resp = client.post(url + "/import", files={"file": ("paper.md", b"# optics")})
            self.assertEqual(resp.status_code, 200, resp.text)
            path = url + "/" + resp.json()["entry"]["id"]
            self.assertTrue(client.patch(path, json={"tags": ["new"]}).json()["ok"])
            self.assertIn("new", client.get(url + "/tags").json()["tags"])
            self.assertEqual(len(client.get(url + "?tag=new").json()["entries"]), 1)
            self.assertTrue(client.delete(path).json()["ok"])
            self.assertEqual(client.get(path).status_code, 404)
            self.assertEqual(client.post(url + "/import", files={"file": ("bad.py", b"x")}).status_code, 400)
        prefs = dict(project_sidebar_width=400, ai_drawer_width=600, context_window_tokens=32768,
                     compact_trigger_ratio=0.83)
        self.assertEqual(client.put("/api/settings/ui", json=prefs).status_code, 200)
        saved = AppSettingsStore(self.root / "app_settings.json", detector=dict).get_ui_settings()
        self.assertEqual(saved, client.get("/api/settings/ui").json())
        self.assertEqual({k: saved[k] for k in prefs}, prefs)
        self.assertEqual(UISettingsRequest(compact_trigger_ratio=2).compact_trigger_ratio, 0.92)
        self.assertEqual(UISettingsRequest(compact_trigger_ratio=0).compact_trigger_ratio, 0.5)
        self.assertEqual(client.put("/api/settings/ui", json={"ai_drawer_width": 800}).status_code, 422)

    def test_sse_plan_and_legacy_chat(self):
        client = self.client()
        steps = [{"title": "检查", "status": "in_progress"}]
        self.assertFalse(self.kernel.execute_tool("update_plan", {"steps": [{"status": "unknown"}]}, self.ctx)["ok"])
        self.assertTrue(self.kernel.execute_tool("update_plan", {"steps": steps}, self.ctx)["ok"])
        self.assertEqual(self.ctx.plan, steps)

        def stream(on_event, messages, **kwargs):
            if messages[-1]["role"] == "user":
                on_event("thinking_delta", {"delta": "检查"})
                return completion("", [call("update_plan", steps=steps)])
            on_event("content_delta", {"delta": "ok"})
            return completion(tokens=234)

        self.adapter.stream_chat_completion = stream
        payload = self.req.model_dump(mode="json")
        response = client.post("/api/ai/chat/stream", json=payload)
        self.assertTrue(response.headers["content-type"].startswith("text/event-stream"))
        events = [(event[7:], json.loads(data[6:])) for event, data in
                  (block.splitlines() for block in response.text.strip().split("\n\n"))]
        kinds = [e[0] for e in events]
        self.assertEqual(kinds[0], "run_start")
        self.assertEqual(kinds[-1], "done")
        for kind in ("thinking_delta", "content_delta", "context_usage", "tool_start", "tool_result", "plan_update"):
            self.assertIn(kind, kinds)
        self.assertEqual(dict(events)["plan_update"]["steps"], steps)
        self.adapter.chat_completion.return_value = completion("legacy")
        self.assertEqual(client.post("/api/ai/chat", json=payload).json()["reply"], "legacy")

    def test_http_overflow_retries_stream_once_without_plain_chat(self):
        for i in range(4):
            self.turn(f"step {i}", "实测 532nm")
        client = self.client()
        self.loop.adapter = OpenAICompatibleAdapter()
        requests = []

        def handler(req):
            requests.append(json.loads(req.content))
            if len(requests) == 1:
                return httpx.Response(400, json={"error": {"code": "context_length_exceeded"}})
            return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"恢复"}}]}\n\ndata: [DONE]\n\n')

        real = httpx.Client
        with patch("opticbench.harness.model_adapter.httpx.Client",
                   side_effect=lambda **kw: real(transport=httpx.MockTransport(handler))):
            response = client.post("/api/ai/chat/stream", json=self.req.model_dump(mode="json"))
        self.assertEqual([body["stream"] for body in requests], [True, True])
        self.assertEqual(len(requests[1]["messages"]), 6)
        self.assertIn("event: compacted\n", response.text)
        self.assertIn("event: done\n", response.text)
        self.assertIn("恢复", response.text)

    def test_live_tool_progress_and_sync(self):
        self.adapter.chat_completion.side_effect = [
            completion("", [call("fast_rail_preview")]), completion("done")]

        def preview(name, args, ctx):
            ctx.progress_cb("计算", 60)
            ctx.ui_sync["fast_rail"] = {"status": "ok"}
            return {"ok": True}

        with patch.object(self.kernel, "execute_tool", side_effect=preview):
            self.loop.run_turn(self.req, on_event=self.emit)
        self.assertEqual(dict(self.events)["tool_progress"]["pct"], 60)
        self.assertEqual(dict(self.events)["live_sync"]["live_fast_rail"]["status"], "ok")

    def test_extractor_skips_uncertain_data_and_preserves_user_knowledge(self):
        self.local.upsert(title="实测 532nm", content="人工校准记录", pinned=True)
        self.turn("是否采用 405nm？", "实测 532nm。建议试用 660nm。修复偏心导致的彗差。")
        self.store.compact_session(self.pid, keep_recent_turns=0)
        self.assertFalse(self.local.search("405nm"))
        self.assertFalse(self.local.search("660nm"))
        self.assertEqual(self.local.search("532nm")[0]["content"], "人工校准记录")
        self.assertEqual(self.local.search("彗差")[0]["source"], "compaction")

    def test_archive_registers_norm_function_once_before_queries(self):
        events = []
        real_connect = sqlite3.connect

        class StrictConnection(sqlite3.Connection):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self._executed = False

            def create_function(self, name, num_params, func, **kwargs):
                if self._executed:
                    raise sqlite3.OperationalError("Error creating function")
                events.append(name)
                return super().create_function(name, num_params, func, **kwargs)

            def execute(self, *args, **kwargs):
                self._executed = True
                return super().execute(*args, **kwargs)

        with patch("opticbench.knowledge.sqlite3.connect",
                   side_effect=lambda *a, **kw: real_connect(*a, factory=StrictConnection, **kw)):
            self.local.archive(["实测波长 532nm", "口径 8mm", "实测波长 532nm", "焦距 50mm"])
        self.assertEqual(events, ["norm"])
        self.assertEqual(len(self.local.search("532nm")), 1)
        self.assertEqual(len(self.local.search("50mm")), 1)

    def test_windows_short_path_accepted_and_junction_rejected(self):
        import ctypes
        import os
        import subprocess

        with self.assertRaises(ValueError):
            ToolSpool(self.root / "a" / ".." / "spool")
        with self.assertRaises(ValueError):
            KnowledgeStore(self.root / "a" / ".." / "kb.sqlite")

        if os.name != "nt":
            return

        long_dir = self.root / "LongRunnerAdminDir"
        long_dir.mkdir()
        buf = ctypes.create_unicode_buffer(1024)
        n = ctypes.windll.kernel32.GetShortPathNameW(str(long_dir), buf, 1024)
        short_dir = Path(buf.value) if n else long_dir

        kb = KnowledgeStore(short_dir / "kb.sqlite")
        self.assertEqual(kb.path, (long_dir / "kb.sqlite").resolve())
        kb.upsert(title="8.3 short path", content="ok")
        self.assertEqual(len(kb.search("short path")), 1)

        spool = ToolSpool(short_dir / "spool")
        sid = spool.save("short-path-payload")
        self.assertEqual(spool.read(sid)["content"], "short-path-payload")

        short_temp = short_dir / "tmp"
        short_temp.mkdir()
        with patch.dict(os.environ, {"TEMP": str(short_temp), "TMP": str(short_temp)}):
            _, raw = self.store.export_project_bundle(self.pid)
        self.assertTrue(raw.startswith(b"PK"))

        target = long_dir / "target"
        target.mkdir()
        junc = long_dir / "junc"
        subprocess.run(["cmd", "/c", "mklink", "/J", str(junc), str(target)], check=True, capture_output=True)
        self.addCleanup(lambda: subprocess.run(["cmd", "/c", "rmdir", str(junc)], capture_output=True))
        with self.assertRaises(ValueError):
            KnowledgeStore(junc / "kb.sqlite")
        with self.assertRaises(ValueError):
            ToolSpool(junc / "spool")
