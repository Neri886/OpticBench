"""Offline research workflow: real sandbox/loop, synthetic optical backend and critic."""

import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import numpy as np

from opticbench.ai_tools import AgentRunContext
from opticbench.harness.builtin_plugins import mount_builtin_plugins
from opticbench.harness.kernel import HarnessKernel
from opticbench.harness.loop import AgentLoop
from opticbench.models import AiChatRequest, BenchSpec, FieldPoint
from opticbench.projects import ProjectStore
from opticbench.research import broker, controller, store

CONTRACT = dict(
    question="Does spacing change spot width?",
    hypothesis="defocus broadens the spot",
    controls="fixed aperture and wavelength",
    scope="imaging",
    backend="zemax",
    axis=dict(target="image_plane", param="distance_mm", start=45, stop=55),
    reference="second_moment_x",
    metric="second moment x",
    unit="um^2",
    atol=0.002,
    rtol=0.03,
    max_edge=0.03,
    pixels=32,
    pupil=32,
    pitch_um=1.0,
    z_mm=[0.0],
)
CODE = """import numpy as np
a=DATA["intensity"][0]
x=DATA["x_um"]
RESULT={"metric":float(np.sum(a*x*x)/np.sum(a))}
"""


def capture(run, spec, cfg):
    x = (np.arange(cfg["pixels"]) - cfg["pixels"] / 2) * cfg["pitch_um"]
    width = 2 + 0.05 * (spec.image_plane.distance_mm - 50) ** 2
    return x, x, np.exp(-(x[:, None] ** 2 + x[None, :] ** 2) / (2 * width**2))


class ResearchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.projects = ProjectStore(self.root / "projects")
        self.pid = self.projects.get_active_project_id()
        self.spec = BenchSpec()
        self.services = NS(
            project_store=self.projects,
            sim_service=None,
            zemax_service=NS(
                enabled=True,
                status=lambda: dict(connected=True, mode="standalone", version="mock"),
            ),
        )
        self.run = AgentRunContext(
            spec=self.spec,
            project_id=self.pid,
            services=self.services,
            research_mode=True,
            cancel_event=threading.Event(),
            delegate=Mock(return_value=dict(ok=True, summary="PASS\nmock review")),
        )
        self.kernel = HarnessKernel(self.services)
        mount_builtin_plugins(self.kernel, self.root)
        patcher = patch.object(broker, "capture", side_effect=capture)
        self.capture = patcher.start()
        self.addCleanup(patcher.stop)
        self.start()

    def start(self, **kw):
        result = controller.execute(
            dict(action="start", contract={**CONTRACT, **kw}), self.run
        )
        self.eid = result["id"]
        self.folder = store.directory(self.projects, self.pid, self.eid)

    def call(self, action, **kw):
        return controller.execute(dict(experiment_id=self.eid, **kw), self.run, action)

    def point(self, value=50, code=CODE):
        response = self.call("collect", values=[value])
        self.assertTrue(response["ok"], response)
        ids = [d["dataset_id"] for d in response["datasets"]]
        return self.call("probe", dataset_ids=ids, code=code)

    def test_full_cycle_and_stale(self):
        original = self.spec.model_dump()
        self.assertFalse(self.call("collect", values=[49, 51])["ok"])
        self.assertAlmostEqual(self.point()["measurements"][0]["metric"], 4, places=5)
        self.assertTrue(self.call("validate", value=50)["ok"])
        self.point(51)
        self.assertFalse(self.call("review", value=50, claim="test").get("error"))
        self.assertEqual(store.load(self.folder)["phase"], "reviewed")
        self.assertEqual(self.spec.model_dump(), original)
        self.assertEqual(self.run.delegate.call_count, 2)
        n = self.capture.call_count
        self.point(code=CODE + "\n")
        self.assertEqual(self.capture.call_count, n)
        self.assertFalse(store.load(self.folder)["frozen"])
        self.spec.source.aperture_value += 1
        with self.assertRaises(ValueError):
            self.call("collect", values=[50])

    def test_truncation(self):
        self.start(max_edge=0.01, pitch_um=0.08)
        self.point()
        result = self.call("validate", value=50)
        self.assertFalse(result["ok"])
        self.assertIn("窗口", str(result))
        self.run.delegate.assert_not_called()

    def test_missing_field(self):
        self.spec.source.fields.append(FieldPoint(x=0, y=2))
        self.start()
        r = self.call("collect", values=[50])
        self.call("probe", dataset_ids=[r["datasets"][0]["dataset_id"]], code=CODE)
        self.assertIn("视场", self.call("validate", value=50)["error"])

    def test_cancel_resume_and_integrity(self):
        self.start(z_mm=[-1.0, 0.0, 1.0])

        def cancel(*a):
            self.run.cancel_event.set()
            return capture(*a)

        self.capture.side_effect = cancel
        self.assertFalse(self.call("collect", values=[50])["ok"])
        d = next(iter(store.load(self.folder)["datasets"].values()))
        self.assertEqual(d["status"], "partial")
        self.run.cancel_event.clear()
        self.capture.side_effect = capture
        self.point()
        self.assertEqual(self.capture.call_count, 3)
        store.shard(self.folder, d["planes"][0]["key"]).write_bytes(b"bad")
        self.assertIn("校验", self.call("collect", values=[50])["error"])

    def test_ambiguous_timeout(self):
        self.capture.side_effect = TimeoutError("unknown")
        self.assertFalse(self.call("collect", values=[50])["ok"])
        with self.assertRaises(ValueError):
            self.call("collect", values=[50])
        self.assertEqual(self.capture.call_count, 1)

    def test_scope_and_budget(self):
        self.start(plane_budget=1, z_mm=[0.0, 1.0])
        self.assertIn("预算", self.call("collect", values=[50])["error"])
        self.run.project_id = self.projects.create_project("other")["id"]
        with self.assertRaises(FileNotFoundError):
            self.call("inspect")
        self.run.research_mode = False
        self.assertFalse(
            self.kernel.execute_tool("research_protocol", {"action": "list"}, self.run)[
                "ok"
            ]
        )

    def test_history_and_export(self):
        from zipfile import ZipFile

        from fastapi.testclient import TestClient

        from opticbench import server

        self.point()
        with patch.object(server, "project_store", self.projects):
            client = TestClient(server.app)
            path = "/api/projects/" + self.pid + "/research"
            headers = {"x-opticbench-token": server.SESSION_TOKEN}
            entries = client.get(path, headers=headers).json()
            self.assertEqual(entries[0]["points"][0]["value"], 50)
            res = client.get(path + "/" + self.eid + "/export", headers=headers)
            self.assertEqual(res.status_code, 200)
            import io

            with ZipFile(io.BytesIO(res.content)) as z:
                self.assertIsNone(z.testzip())
                self.assertEqual(z.read("probe.py.txt").decode(), CODE)
                self.assertIn("未完成复核", z.read("report.txt").decode())
                self.assertTrue(any(p.endswith(".npz") for p in z.namelist()))

    def test_review_reject_and_edit(self):
        self.point()
        self.call("validate", value=50)
        self.point(51)
        self.run.delegate.return_value = dict(
            ok=True, summary="REJECT\nmissing control"
        )
        result = self.call("review", value=50, claim="not a defensible claim")
        self.assertFalse(result["ok"])
        self.assertEqual(result["phase"], "inconclusive")
        self.assertFalse(result["verdict"]["passed"])
        with self.assertRaises(ValueError):
            self.call("review", value=50, claim=None)
        changed = self.point(51, CODE + "\n")
        self.assertTrue(changed["ok"])
        self.assertIsNone(changed["verdict"])

    def test_no_online_fallback(self):
        loop = AgentLoop(self.kernel, Mock())
        req = AiChatRequest(
            project_id=self.pid, message="搭建光路", spec=self.spec, research_mode=True
        )
        result = loop.run_turn(req, stream_model=False)
        self.assertEqual(result["mode"], "research_paused")
        self.assertFalse(result["tool_trace"])

    def test_dataset_is_immutable(self):
        result = self.point(code="DATA['intensity'][0,0,0]=3")
        self.assertFalse(result["ok"])
        self.assertIn("read-only", result["error"])

    def test_harness_research_with_independent_child(self):
        adapter = Mock(spec=["chat_completion"])
        turn = []

        def chat(**kw):
            tools = {t["function"]["name"] for t in kw["tools"]}
            if "research_protocol" not in tools:
                self.assertNotIn("collect_optical_dataset", tools)
                self.assertIn("独立物理复核", kw["messages"][-1]["content"])
                turn.append("critic")
                return {
                    "choices": [
                        {"message": {"content": "PASS\n模拟复核：只支持两个测点。"}}
                    ]
                }
            n = len(turn)
            turn.append(n)
            args = {"experiment_id": self.eid}
            if n in (0, 3):
                name = "collect_optical_dataset"
                args.update(values=[50 if n == 0 else 51])
            elif n in (1, 4):
                name = "run_python_calc"
                row = json.loads(kw["messages"][-1]["content"])
                args.update(code=CODE, dataset_ids=[row["datasets"][0]["dataset_id"]])
            elif n in (2, 5):
                name = "research_protocol"
                args.update(action="validate" if n == 2 else "review", value=50)
                if n == 5:
                    args.update(claim="Only the two sampled points are compared.")
            else:
                return {"choices": [{"message": {"content": "mock answer"}}]}
            call = dict(
                id=str(n),
                type="function",
                function=dict(name=name, arguments=json.dumps(args)),
            )
            return {"choices": [{"message": {"content": "", "tool_calls": [call]}}]}

        adapter.chat_completion.side_effect = chat
        req = AiChatRequest(
            project_id=self.pid,
            message="test",
            spec=self.spec,
            model="mock",
            api_base="http://localhost:4321",
            api_key="fake",
            research_mode=True,
        )
        out = AgentLoop(self.kernel, adapter).run_turn(req, stream_model=False)
        self.assertIn("critic", turn, out["reply"])
        self.assertEqual(out["ui_sync"]["research"]["phase"], "reviewed")
        self.assertEqual(self.capture.call_count, 25)

    def test_model_routing(self):
        adapter = Mock(spec=["chat_completion"])
        seen = []

        def chat(**kw):
            names = {t["function"]["name"] for t in kw["tools"]}
            seen.append(names)
            calls = []
            if len(seen) == 1:
                calls = [
                    dict(
                        id="a",
                        type="function",
                        function=dict(
                            name="collect_optical_dataset",
                            arguments=json.dumps(
                                dict(experiment_id=self.eid, values=[50])
                            ),
                        ),
                    )
                ]
            return dict(choices=[dict(message=dict(content="ok", tool_calls=calls))])

        adapter.chat_completion.side_effect = chat
        loop = AgentLoop(self.kernel, adapter)
        req = AiChatRequest(
            project_id=self.pid,
            message="test",
            spec=self.spec,
            model="mock",
            api_base="http://localhost:4321",
            api_key="fake",
            research_mode=True,
        )
        out = loop.run_turn(req, stream_model=False)
        self.assertIn("未签收", out["reply"])
        self.assertEqual(self.capture.call_count, 1)
        self.assertNotIn("build_or_modify_bench", seen[0])
        req.research_mode = False
        loop.run_turn(req, stream_model=False)
        self.assertNotIn("collect_optical_dataset", seen[-1])

    def test_approval_modes_and_lensbench_centered_grid_and_sandbox_numpy(self):
        from opticbench.harness.approval import ApprovalManager
        from opticbench.harness.sandbox import run_python_sandbox

        probe_tool = self.kernel.get_tool("run_python_calc")
        proto_tool = self.kernel.get_tool("research_protocol")
        build_tool = self.kernel.get_tool("build_or_modify_bench")
        probe_args = {"experiment_id": "e1", "dataset_ids": ["d1"], "code": "RESULT={'metric':1.0}"}
        self.assertEqual(ApprovalManager.evaluate(probe_tool, probe_args, "ask_write", {"run_python_calc"}), "ask")
        self.assertEqual(ApprovalManager.evaluate(probe_tool, probe_args, "auto_review", set()), "allow")
        self.assertEqual(ApprovalManager.evaluate(proto_tool, {"action": "start"}, "auto_review", set()), "allow")
        self.assertEqual(ApprovalManager.evaluate(build_tool, {}, "auto_review", set()), "ask")
        self.assertEqual(ApprovalManager.evaluate(probe_tool, probe_args, "auto", set()), "allow")
        self.assertEqual(ApprovalManager.evaluate(build_tool, {}, "auto", set()), "allow")

        # LensBench centered odd grid (65x65 for pixels=64) must pass; downsampled (32x32) must fail
        x65 = (np.arange(65) - 32) * 0.5
        a65 = np.exp(-(x65[:, None] ** 2 + x65[None, :] ** 2) / 8.0)
        grid, edge = broker.check_grid((x65, x65, a65), dict(backend="lensbench", pixels=64, pitch_um=0.5))
        self.assertEqual(grid["intensity"].shape, (65, 65))
        self.assertLess(edge, 0.01)
        x32 = (np.arange(32) - 16) * 0.5
        with self.assertRaises(ValueError):
            broker.check_grid((x32, x32, np.ones((32, 32))), dict(backend="lensbench", pixels=64, pitch_um=0.5))

        # Sandbox must expose common numpy peak-finding utilities (unravel_index, take)
        out = run_python_sandbox(
            "import numpy as np\na = np.arange(12).reshape(3, 4)\n"
            "idx = np.unravel_index(int(np.argmax(a)), a.shape)\n"
            "RESULT = {'idx': list(idx), 't': int(np.take(a, 5))}"
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["result"], {"idx": [2, 3], "t": 5})

        # Preflight ValueError in capture must NOT poison inflight into unknown
        self.capture.side_effect = ValueError("preflight sync needed")
        res = self.call("collect", values=[50])
        self.assertFalse(res["ok"])
        self.assertNotIn("inflight", store.load(self.folder))
        self.capture.side_effect = capture
        res2 = self.call("collect", values=[50])
        self.assertTrue(res2["ok"], res2)

    def test_custom_python_visual_sync_and_workspace_persistence(self):
        self.run.research_mode = False
        code = (
            "import numpy as np\n"
            "x = np.linspace(-5, 5, 21)\n"
            "RESULT = {\n"
            "  'title': '4f vs 单透镜截面复核',\n"
            "  'summary': '归一化主瓣重合',\n"
            "  'metrics': {'FWHM_um': 1.267},\n"
            "  'plots': [{'title': '径向剖面', 'x_label': 'r (um)', 'y_label': 'I', 'series': [{'name': '4f', 'x': x.tolist(), 'y': np.exp(-x**2).tolist()}]}],\n"
            "  'tables': [{'title': '参数表', 'columns': ['方案', 'FWHM'], 'rows': [['4f', '1.267']]}],\n"
            "}\n"
        )
        out = self.kernel.execute_tool("run_python_calc", {"code": code}, self.run)
        self.assertTrue(out["ok"], out)
        self.assertIn("visual_synced", out)
        vis_list = self.run.ui_sync.get("custom_visuals") or []
        self.assertEqual(len(vis_list), 1)
        self.assertEqual(vis_list[0]["title"], "4f vs 单透镜截面复核")
        self.assertEqual(len(vis_list[0]["plots"][0]["series"][0]["x"]), 21)

        # Persist all new main-panel workspace fields cleanly
        saved = self.projects.save_workspace(
            self.pid,
            {
                "last_zemax_huygens": {"planes": [{"working_distance_mm": 40.88}]},
                "last_zemax_pop": {"planes": [{"working_distance_mm": 40.88}]},
                "last_scheme_comparison": {"id_a": "a", "id_b": "b", "metrics_table": []},
                "custom_visuals": vis_list,
            },
        )
        self.assertEqual(len(saved["custom_visuals"]), 1)
        self.assertEqual(saved["last_scheme_comparison"]["id_a"], "a")

    def test_sandbox_numpy_lazy_import_and_error_summary(self):
        from opticbench.harness.loop import _summarize_tool_result
        from opticbench.harness.sandbox import run_python_sandbox

        # np.nanmedian / np.nanpercentile previously crashed with PermissionError: Forbidden operation: import
        out = run_python_sandbox(
            "import numpy as np\n"
            "vals = np.array([1.2, np.nan, 1.4, 1.6])\n"
            "RESULT = {'med': float(np.nanmedian(vals)), 'p90': float(np.nanpercentile(vals, 90))}"
        )
        self.assertTrue(out["ok"], out)
        self.assertAlmostEqual(out["result"]["med"], 1.4, places=6)

        # Hostile imports must still be blocked
        bad = run_python_sandbox("import os\nRESULT = {'ok': 1}")
        self.assertFalse(bad["ok"])
        self.assertIn("Forbidden", bad["stderr"])

        # Real stderr must surface in tool summary instead of generic '未知错误'
        summary = _summarize_tool_result("run_python_calc", {"ok": False, "stderr": "TypeError: bad arg\ntraceback..."})
        self.assertIn("TypeError: bad arg", summary)
