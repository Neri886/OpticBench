"""Offline project, replay, desktop and authenticated API regression tests."""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from opticbench.ai_tools import AgentRunContext
from opticbench.compare import SchemeCompareStore
from opticbench.harness.builtin_plugins import mount_builtin_plugins
from opticbench.harness.kernel import HarnessKernel
from opticbench.harness.loop import AgentLoop
from opticbench.models import AiChatRequest, BenchSpec
from opticbench.projects import ProjectStore
from opticbench.settings import AppSettingsStore

ROOT = Path(__file__).resolve().parents[1]


class ProjectTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "projects"
        self.compare = SchemeCompareStore()
        self.store = ProjectStore(self.root, self.compare)
        self.a = self.store.get_active_project_id()

    def turn(self, message, answer="RMS 2 µm"):
        self.store.append_session_event(self.a, "turn_start", {"user_message": message})
        self.store.append_session_event(self.a, "tool_result", {"tool": "measure", "summary": "EFFL=10mm"})
        self.store.append_session_event(self.a, "turn_end", {"reply": answer, "reasoning": "test"})

    def test_registry_lifecycle_and_safe_ids(self):
        self.assertEqual(self.a, "proj-default")
        self.assertEqual(self.store.get_project(self.a)["name"], "默认项目")
        for invalid in ("", ".", "..", "a/b", "x\\y", "x" * 65, "a:b", "项目"):
            with self.assertRaises(ValueError):
                self.store.delete_project(invalid)
        b = self.store.create_project("B", "desc")["id"]
        self.store.switch_project(b)
        self.assertEqual(ProjectStore(self.root).get_active_project_id(), b)
        self.assertEqual(self.store.rename_project(b, "new")["description"], "desc")
        (self.root / "registry.json").unlink()
        rebuilt = ProjectStore(self.root)
        self.assertEqual([p["id"] for p in rebuilt.list_projects()], [b, self.a])
        rebuilt.switch_project(b)
        self.assertEqual(rebuilt.delete_project(b), self.a)
        self.assertFalse((self.root / b).exists())
        rebuilt.rename_project(self.a, "old")
        rebuilt.delete_project(self.a)
        self.assertEqual(rebuilt.list_projects()[0]["name"], "默认项目")

    def test_workspace_bounds_copy_and_clear(self):
        spec = {"title": "test", "elements": [{"id": "x"}]}
        self.store.save_workspace(self.a, {"bench_spec": spec, "ui_state": {"active_tab": "rail"},
            "last_analysis": {"plots": [{"name": "spot", "pixels": [[123] * 400] * 400}], "rms": 2.5}})
        self.store.save_workspace(self.a, {"ui_state": {"ai_drawer_open": True}})
        self.turn("focus")
        self.store.upsert_memory(self.a, title="goal", content="532nm")
        self.compare.save_snapshot("orig", BenchSpec())
        b = self.store.create_project("copy", copy_from_id=self.a)["id"]
        state = self.store.switch_project(b)
        ws = state["workspace"]
        self.assertEqual(ws["bench_spec"], spec)
        self.assertEqual(ws["ui_state"], {"active_tab": "rail", "ai_drawer_open": True})
        self.assertEqual(ws["last_analysis"]["plots"][0]["name"], "spot")
        self.assertEqual(ws["last_analysis"]["rms"], 2.5)
        self.assertLess((self.root / b / "workspace.json").stat().st_size, 5000)
        self.assertEqual(state["chat_messages"][1]["reasoning"], "test")
        self.store.clear_session(b)
        self.assertFalse(self.store.get_chat_transcript(b)["chat_messages"])
        self.assertEqual(self.compare.list_snapshots()[0]["name"], "orig")
        self.assertEqual(self.store.list_memories(b)[0]["content"], "532nm")
        self.compare.clear()
        self.store.update_memory(b, state["memories"][0]["id"], content="changed")
        self.store.save_workspace(b, {"bench_spec": None})
        orig = self.store.switch_project(self.a)
        self.assertEqual(orig["workspace"]["bench_spec"], spec)
        self.assertEqual(orig["memories"][0]["content"], "532nm")
        counts = next(p for p in self.store.list_projects() if p["is_active"])
        self.assertEqual([counts[k + "_count"] for k in ("element", "message", "memory", "snapshot")], [1, 2, 1, 1])

    def test_compare_all_mutations_survive_rebinding(self):
        snap = self.compare.save_snapshot("a", BenchSpec())
        self.compare.set_custom_metrics(snap["id"], {"score": 2.5})
        b = self.store.create_project("b")["id"]
        self.assertFalse(self.store.switch_project(b)["snapshots"])
        self.compare.save_snapshot("b", BenchSpec())
        self.assertEqual(self.store.get_full_project_state(self.a)["snapshots"][0]["name"], "a")
        self.assertTrue(self.compare.delete_snapshot("b"))
        reopened = ProjectStore(self.root)
        self.assertFalse(reopened.compare_store.list_snapshots())
        reopened.switch_project(self.a)
        self.assertIn("score", reopened.compare_store.get_snapshot("a")["summary"]["custom_metrics"])
        reopened.compare_store.clear()
        self.assertFalse(ProjectStore(self.root).compare_store.list_snapshots())

    def test_memory_search_fts_triggers_and_isolation(self):
        b = self.store.create_project("B")["id"]
        m = self.store.upsert_memory(self.a, title="Beam  Goal", content="old", key="g")
        for kwargs in ({"title": "beam goal"}, {"title": "Optics", "key": "g"}):
            row = self.store.upsert_memory(self.a, content="axicon 约束口径要求 (uv", **kwargs)
            self.assertEqual(row["id"], m["id"])
        self.store.update_memory(self.a, m["id"], pinned=True)
        self.store.upsert_memory(self.a, title="new", content="axicon")
        for query in ("axicon", "口径", "(uv"):
            self.assertEqual(self.store.search_memories(self.a, query)[0]["id"], m["id"])
        self.assertFalse(self.store.search_memories(self.a, "old"))
        self.assertFalse(self.store.search_memories(b, "axicon"))
        self.assertNotIn("Optics", self.store.build_memory_prompt_block(b, "口径"))
        block = self.store.build_memory_prompt_block(self.a, "axicon", 80)
        self.assertLessEqual(len(block), 80)
        self.assertIn("Optics", block)
        self.assertFalse(self.store.delete_memory(b, m["id"]))
        self.assertTrue(self.store.delete_memory(self.a, m["id"]))
        db = sqlite3.connect(self.root / self.a / "knowledge.sqlite")
        self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT title FROM kb_fts").fetchall(), [("new",)])

    def test_memory_capacity_and_prompt_relevance(self):
        self.store.upsert_memory(self.a, title="retain", content="pinned", pinned=True)
        for i in range(200):
            self.store.upsert_memory(self.a, title=f"entry {i}", content="普通记录")
        rows = self.store.list_memories(self.a, limit=201)
        self.assertEqual(len(rows), 200)
        self.assertEqual(rows[0]["title"], "retain")
        self.assertNotIn("entry 0", [m["title"] for m in rows])
        self.store.upsert_memory(self.a, title="optical goal", content="使用双胶合透镜")
        for i in range(5):
            self.store.upsert_memory(self.a, title=f"latest {i}", content="recent")
        block = self.store.build_memory_prompt_block(self.a, "之前提到的胶合镜头呢？")
        self.assertLess(block.index("retain"), block.index("optical goal"))
        self.assertLess(block.index("optical goal"), block.index("latest"))

    def test_atomic_writes_keep_previous_state_on_failure(self):
        self.compare.save_snapshot("original", BenchSpec())
        with patch("opticbench.compare.os.replace", side_effect=OSError("write failed")):
            with self.assertRaises(OSError):
                self.compare.clear()
            with self.assertRaises(OSError):
                self.store.save_workspace(self.a, {"ui_state": {"x": True}})
        self.assertFalse(list(self.root.rglob("*.tmp")))
        self.assertEqual(self.compare.list_snapshots()[0]["name"], "original")
        self.assertFalse(self.store.get_full_project_state(self.a)["workspace"]["ui_state"])

    def kernel(self):
        services = SimpleNamespace(project_store=self.store, compare_store=self.compare,
                                   zemax_service=SimpleNamespace(enabled=False), sim_service=None, catalog=SimpleNamespace(search=lambda **kw: []))
        kernel = HarnessKernel(services)
        mount_builtin_plugins(kernel, self.root.parent)
        return kernel

    def test_memory_plugin_scoped_to_run(self):
        kernel = self.kernel()
        ctx = AgentRunContext(BenchSpec(), kernel.services, project_id=self.a)
        b = self.store.create_project("B")["id"]
        self.store.switch_project(b)
        for field in ("key", "memory_id"):
            args = {"title": "laser", "key": "k", "content": "405nm", "category": "constraint"}
            m = kernel.execute_tool("memory_save", args, ctx)["memory"]
            self.assertFalse(self.store.list_memories(b))
            self.assertEqual(kernel.execute_tool("memory_search", {"query": "405nm"}, ctx)["memories"][0]["id"], m["id"])
            self.assertTrue(kernel.execute_tool("memory_delete", {field: "k" if field == "key" else m["id"]}, ctx)["ok"])
            self.assertFalse(self.store.list_memories(self.a))

    @staticmethod
    def response(text, calls=None):
        return {"choices": [{"message": {"content": text, "tool_calls": calls}}]}

    def request(self, msg="next", **kwargs):
        return AiChatRequest(message=msg, spec=BenchSpec(), api_base="http://localhost:8000/v1",
                             model="stub", **kwargs)

    def test_replay_tools_and_manual_compaction(self):
        adapter = Mock()
        loop = AgentLoop(self.kernel(), adapter)
        self.assertEqual(loop.max_steps, 30)
        args = {"title": "reference", "content": "custom goal"}
        call = {"id": "t", "function": {"name": "memory_save", "arguments": json.dumps(args)}}
        adapter.chat_completion.side_effect = [self.response("", [call]), self.response("original reply"),
                                                self.response("second reply"), self.response("third")]
        loop.run_turn(self.request("original question"))
        loop.run_turn(self.request(history=[{"role": "user", "content": "STALE"}]))
        messages = adapter.chat_completion.call_args.kwargs["messages"]
        self.assertNotIn("custom goal", messages[0]["content"])
        self.assertEqual(messages[1]["content"], "original question")
        self.assertIn("memory_save", messages[2]["content"])
        self.assertNotIn("STALE", str(messages))
        summary = self.store.compact_session(self.a, summary_text="earlier summary", keep_recent_turns=1)
        self.assertEqual(summary["compacted_up_to_seq"], 4)
        loop.run_turn(self.request())
        messages = adapter.chat_completion.call_args.kwargs["messages"]
        self.assertIn("earlier summary", messages[0]["content"])
        self.assertIn("second reply", str(messages))
        self.assertNotIn("original reply", str(messages))
        self.assertEqual(len(self.store.get_chat_transcript(self.a)["chat_messages"]), 6)

    def test_auto_compact_token_threshold_and_offline_summary(self):
        for i in range(19):
            self.turn(f"goal-{i}")
        adapter = Mock(spec=["chat_completion"])
        loop = AgentLoop(self.kernel(), adapter)
        adapter.chat_completion.return_value = self.response("preserved 532nm")
        self.assertIsNone(loop.run_turn(self.request())["compacted"])
        self.turn("x" * 22500)
        self.assertIsNone(loop.run_turn(self.request())["compacted"])
        result = loop.run_turn(self.request(context_window_tokens=8000))
        self.assertGreater(result["compacted"]["compacted_turns"], 13)
        self.assertIn("goal-0", result["compacted"]["summary"])
        self.assertIn("EFFL=10mm", result["compacted"]["summary"])
        self.assertIn("preserved 532nm", result["compacted"]["summary"])
        self.assertNotIn("x" * 22500, str(adapter.chat_completion.call_args))
        self.assertEqual(adapter.chat_completion.call_count, 3)

    def test_offline_workspace_and_events(self):
        loop = AgentLoop(self.kernel())
        req = AiChatRequest(message="搭建轴锥镜", spec=BenchSpec())
        loop.run_turn(req)
        state = self.store.get_full_project_state(self.a)
        self.assertTrue(state["workspace"]["bench_spec"]["elements"])
        events = [json.loads(line)["type"] for line in (self.root / self.a / "session.jsonl").read_text("utf8").splitlines()]
        self.assertEqual(events, ["turn_start", "tool_call", "tool_result", "tool_call", "tool_result",
                                  "workspace_checkpoint", "turn_end"])

    def test_turn_stays_bound_after_switch_and_persists_analysis(self):
        kernel = self.kernel()
        adapter = Mock()
        loop = AgentLoop(kernel, adapter)
        b = self.store.create_project("other")["id"]
        self.store.upsert_memory(b, title="another project", content="SECRET")
        call = {"id": "t", "function": {"name": "run_lensbench_analyze", "arguments": "{}"}}
        adapter.chat_completion.side_effect = [self.response("", [call]), self.response("done")]

        def analyze(name, args, ctx):
            self.assertEqual(ctx.project_id, self.a)
            self.store.switch_project(b)
            with self.assertRaises(ValueError):
                self.store.delete_project(self.a)
            ctx.last_analysis = {"rms": 4}
            ctx.last_zemax_core = {"effl_mm": 10}
            return {"ok": True, "summary": {"rms_spot_um": 4}}

        with patch.object(kernel, "execute_tool", side_effect=analyze):
            loop.run_turn(self.request(project_id=self.a, history=[{"role": "user", "content": "bootstrap"}]))
        messages = adapter.chat_completion.call_args.kwargs["messages"]
        self.assertIn("bootstrap", str(messages))
        self.assertNotIn("SECRET", str(messages))
        ws = self.store.get_full_project_state(self.a)["workspace"]
        self.assertEqual(ws["last_analysis"]["rms"], 4)
        self.assertEqual(ws["last_zemax_core"]["effl_mm"], 10)
        self.assertFalse(self.store.get_full_project_state(b)["chat_messages"])
        self.assertIsNone(self.store.get_full_project_state(b)["workspace"]["last_analysis"])
        ctx = AgentRunContext(BenchSpec(), kernel.services, project_id=self.a)
        result = kernel.execute_tool("manage_scheme_comparison", {"action": "save", "name": "scoped"}, ctx)
        self.assertTrue(result["ok"], result)
        self.assertFalse(self.compare.list_snapshots())
        self.assertEqual(self.store.get_full_project_state(self.a)["snapshots_count"], 1)

    def test_offline_compaction_and_preview_only(self):
        self.store.save_workspace(self.a, {"bench_spec": {"title": "keep"}})
        for i in range(19):
            self.turn(f"target {i}")
        req = AiChatRequest(message="搭建轴锥镜", spec=BenchSpec(), allow_auto_apply=False, context_window_tokens=1500)
        out = AgentLoop(self.kernel()).run_turn(req)
        self.assertIn("target 0", out["compacted"]["summary"])
        self.assertEqual(self.store.get_full_project_state(self.a)["workspace"]["bench_spec"], {"title": "keep"})

    def test_desktop_only(self):
        for name in ("run.bat", "run_opticbench.py"):
            self.assertFalse((ROOT / name).exists())
        launcher = (ROOT / "launch_opticbench.pyw").read_text("utf8")
        for forbidden in ("webbrowser.open", "desktop_profile", "--app="):
            self.assertNotIn(forbidden, launcher)
        self.assertIn('gui="edgechromium"', launcher)
        (ROOT / "OpticBench.vbs").read_text("ascii")


    def test_authenticated_endpoints(self):
        from opticbench import server

        settings = self.root.parent / "app_settings.json"
        settings.write_text('{"zemax_enabled":false}', encoding="utf8")
        with patch.multiple(server, project_store=self.store, compare_store=self.compare,
                            app_settings=AppSettingsStore(settings, detector=dict)):
            client = TestClient(server.app)
            self.addCleanup(client.close)
            health = client.get("/api/health").json()
            self.assertEqual((health["runtime_mode"], health["active_project_id"]), ("desktop", self.a))
            for url in ("/api/projects", "/api/settings/ui", "/api/projects/proj-default/memories"):
                self.assertEqual(client.get(url).status_code, 403)
            client.headers["X-OpticBench-Token"] = server.SESSION_TOKEN
            self.assertEqual(client.get("/api/projects").json()["active_project_id"], self.a)
            self.assertEqual(client.get("/api/projects/unknown").status_code, 404)
            self.assertEqual(client.get("/api/projects/bad.id").status_code, 400)
            self.assertEqual(client.post("/api/projects", json={"name": "  "}).status_code, 400)
            pid = client.post("/api/projects", json={"name": "test", "copy_from_id": self.a}).json()["project"]["id"]
            url = "/api/projects/" + pid
            self.assertEqual(client.post(url + "/activate").json()["meta"]["id"], pid)
            self.assertEqual(client.patch(url, json={"description": "d"}).json()["project"]["description"], "d")
            self.assertEqual(client.put(url + "/workspace", json={"ui_state": {"x": 1}}).status_code, 200)
            state = client.get(url).json()
            self.assertEqual(state["workspace"]["ui_state"], {"x": 1})
            self.assertIn("compare_catalog", state)
            self.assertIn("snapshots", state)
            mem = url + "/memories"
            mid = client.post(mem, json={"title": "test", "content": "测口径"}).json()["memory"]["id"]
            self.assertTrue(client.patch(mem + "/" + mid, json={"pinned": True}).json()["memory"]["pinned"])
            self.assertEqual(client.get(mem, params={"q": "口径", "category": "finding"}).json()["memories"][0]["id"], mid)
            self.assertFalse(client.get(mem, params={"q": "口径", "category": "goal"}).json()["memories"])
            self.assertEqual(client.delete(mem + "/" + mid).status_code, 200)
            self.assertEqual(client.post(url + "/session/compact").status_code, 200)
            self.assertEqual(client.post(url + "/session/clear").status_code, 200)
            self.assertEqual(client.delete(url).json()["active_project"]["meta"]["id"], self.a)
            prefs = {
                "context_window_tokens": 0, "compact_trigger_ratio": 0.78,
                "project_sidebar_width": 260, "ai_drawer_width": 420,
                "ai_auto_apply": False,
                "ai_reasoning_effort": "high",
                "main_tab": "rail",
                "ai_drawer_open": True,
                "project_sidebar_open": False,
            }
            self.assertEqual(client.put("/api/settings/ui", json=prefs).json(), prefs)
            self.assertEqual(client.get("/api/settings/ui").json(), prefs)
            self.assertEqual(AppSettingsStore(settings, detector=dict).get_ui_settings(), prefs)
            self.assertFalse(json.loads(settings.read_text("utf8"))["zemax_enabled"])


if __name__ == "__main__":
    unittest.main()
