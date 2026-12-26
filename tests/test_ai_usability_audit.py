"""Offline AI-01 through AI-05 regressions. No native optical backend required."""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from opticbench import ai_tools as ai
from opticbench.engine import SWEEP_VALID_PARAMS, apply_axis_value
from opticbench.harness.builtin_plugins import mount_builtin_plugins
from opticbench.harness.checkpointer import StepCheckpointer
from opticbench.harness.kernel import HarnessKernel, PHASES
from opticbench.harness.loop import AgentLoop
from opticbench.harness.sandbox import run_python_sandbox
from opticbench.metrics.base import CustomMetricRecipe, MetricContext
from opticbench.metrics.custom_store import DeclarativePackPlugin, validate_recipe_safety
from opticbench.metrics.registry import MetricRegistry
from opticbench.models import AiChatRequest, BenchSpec, ElementSpec, SweepAxis
from opticbench.projects import ProjectStore
from opticbench.research import broker, controller, standards, store
from opticbench.research.validation import Contract
from tests import test_p0_resilience_and_claims as harness
from tests import test_research as research
from tests.test_research import CODE, CONTRACT, capture


def recipe(mid, expr, kind="formula", **kw):
    return dict(id=mid, name=mid, source_kind=kind, expression=expr, **kw)


class OpticalTools(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.registry = MetricRegistry(self.root)
        self.sim = Mock()
        self.ctx = ai.AgentRunContext(BenchSpec(), NS(registry=self.registry, sim_service=self.sim, jobs_root=self.root))
        self.path = self.registry.store.packs_dir / "trial.obpack.json"

    def pack(self, *recipes, pid="trial", show=True):
        return ai.execute_optical_tool("create_and_load_metric_pack",
            dict(pack_id=pid, pack_name=pid, recipes=list(recipes), evaluate_immediately=show), self.ctx)

    def metric_context(self):
        return MetricContext(self.ctx.spec, ai.compile_bench(self.ctx.spec), self.sim.worker, self.root)

    def test_transaction(self):
        calc = recipe("m1", "EFFL()", "lb_calc")
        self.sim.worker.run_session_batch.return_value = [dict(isError=True, text="bad operand")]
        failed = self.pack(calc, show=False)
        self.assertFalse(failed["ok"])
        self.assertFalse(failed["loaded_into_registry"])
        self.assertEqual(failed["outcome"], "not_applied")
        self.assertEqual(failed["evaluation_results"][0]["reason"], "bad operand")
        na = recipe("skip", "42", requires_axicon=True)
        self.assertEqual(self.pack(na)["outcome"], "not_applied")
        self.assertFalse(list(self.path.parent.glob("*.obpack.json")))
        mixed = self.pack(recipe("m1", "1"), na, show=False)
        self.assertTrue(mixed["warnings"])
        self.assertNotIn("metric_results", self.ctx.ui_sync)
        old = self.path.read_bytes()
        for bad, reason in [(calc, "bad operand"), (recipe("m1", "1/0"), "公式分母为零")]:
            failed = self.pack(bad)
            self.assertEqual(failed["outcome"], "not_applied")
            self.assertEqual(failed["evaluation_results"][0]["reason"], reason)
            self.assertEqual(old, self.path.read_bytes())
        with patch("opticbench.metrics.custom_store.os.replace", side_effect=OSError("disk full")):
            self.assertFalse(self.pack(recipe("m1", "2"))["ok"])
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.assertEqual(old, self.path.read_bytes())
        self.assertEqual(self.pack(recipe("m1", "2"))["outcome"], "committed")

    def test_forward_and_diamond(self):
        self.sim.worker.run_session_batch.return_value = [dict(data=dict(value=[2]))]
        result = self.pack(recipe("m1", "m2+1e-3"), recipe("m2", "b+c"), recipe("b", "a*2"),
                           recipe("c", "a+1"), recipe("a", "EFFL()", "lb_calc"))
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.ctx.ui_sync["metric_results"][0]["value"], 7.001)
        self.sim.worker.run_session_batch.assert_called_once()
        ctx = self.metric_context()
        with patch.object(ctx, "get_tool", wraps=ctx.get_tool) as tool:
            self.assertEqual(self.registry.evaluate(ctx, ["m1"])[0].value, 7.001)
            tool.assert_called_once()
        self.assertFalse(ctx._eval_stack)

    def test_cycles_and_ownership(self):
        for rows in [[recipe("a", "a")], [recipe("a", "b"), recipe("b", "a")]]:
            self.assertIn("循环依赖", self.pack(*rows)["error"])
            plugin = DeclarativePackPlugin(pack_id="test", pack_name="test", pack_version="1",
                pack_author="", pack_description="", pack_kind="imported_pack",
                recipes=[CustomMetricRecipe(**r) for r in rows])
            ctx = self.metric_context()
            self.assertIn("循环依赖", plugin.compute(ctx)[0].reason)
            self.assertFalse(ctx._eval_stack)
        self.assertTrue(self.pack(recipe("taken", "1"))["ok"])
        for rows in [[recipe("a", "1")] * 2, [recipe("effl_mm", "1")], [recipe("taken", "1")],
                     [recipe("m" + str(i), "1") for i in range(9)]]:
            self.assertEqual(self.pack(*rows, pid="other")["outcome"], "not_applied")
        self.assertTrue(self.pack(recipe("other", "taken"), pid="other")["ok"])
        self.assertIn("循环依赖", self.pack(recipe("taken", "other"))["error"])
        # Legacy on-disk cycle must also be safe across freshly rebuilt plugins.
        obj = json.loads(self.path.read_bytes())
        obj["recipes"][0]["expression"] = "other"
        self.path.write_text(json.dumps(obj), encoding="utf8")
        row = self.registry.evaluate(self.metric_context(), ["taken"])[0]
        self.assertIn("taken -> other -> taken", row.reason)

    def test_personal_conversion_not_foreign_overwrite(self):
        store = self.registry.store
        r = CustomMetricRecipe(**recipe("personal", "42"))
        store.save_custom_recipe(r)
        known = set(self.registry.all_metric_specs())
        raw = store.build_obpack_json("trial", "trial", "", "User", [r])
        with self.assertRaises(ValueError):
            store.import_pack_json(dict(raw, recipes=[recipe("personal", "43")]), known)
        store.import_pack_json(raw, known)
        with self.assertRaises(ValueError):
            store.import_pack_json(dict(raw, pack_id="other"), known)

    def test_operands(self):
        for expr in ("REAY(IMA, Px=0, Py=1, wave=2)", "REAY(surf=4)", "T3", "R1", "K2", "EFFL()", "RSCE()*1000"):
            validate_recipe_safety(CustomMetricRecipe(**recipe("a", expr, "lb_calc")), set())
        for v in (True, float("nan"), float("inf")):
            for raw in (v, [v]):
                self.sim.worker.run_session_batch.return_value = [dict(data=dict(value=raw))]
                self.assertFalse(self.pack(recipe("a", "EFFL()", "lb_calc"))["ok"])
        self.assertFalse(self.path.exists())

    def test_sweep(self):
        schema = next(t["function"] for t in ai.get_openai_tool_schemas()
                      if t["function"]["name"] == "run_parameter_sweep")
        for params in SWEEP_VALID_PARAMS.values():
            for p in params:
                self.assertIn(p, schema["parameters"]["properties"]["param"]["description"])
        self.ctx.spec.elements = [ElementSpec(id="mirror", name="mirror", kind="mirror")]
        for target, param, eid in [("chamber", "distance_mm", None), ("bad", "x", None),
                                   ("element", "pose.dx_mm", "absent"), ("element", "params.f_mm", None)]:
            args = dict(target=target, param=param, element_id=eid, start=1, stop=2)
            result = ai.execute_optical_tool("run_parameter_sweep", args, self.ctx)
            self.assertFalse(result["ok"])
            self.assertEqual(result["outcome"], "not_applied")
            self.assertEqual(result["valid_params"], list(SWEEP_VALID_PARAMS.get(target, ())))
            if target in SWEEP_VALID_PARAMS:
                with self.assertRaisesRegex(ValueError, SWEEP_VALID_PARAMS[target][0]):
                    apply_axis_value(self.ctx.spec, SweepAxis(**args, steps=3), 1)
        self.sim.submit_sweep.assert_not_called()


SIDE = """import numpy as np
a = DATA["intensity"][0]
iy, ix = np.unravel_index(np.argmax(a), a.shape)
p = a[iy, ix:]
peaks = np.where((p[1:-1] > p[:-2]) & (p[1:-1] > p[2:]))[0] + 1
RESULT = {"metric": float(p[peaks[0]] / p[0])} if len(peaks) else {"valid": False}
"""


class Standards(unittest.TestCase):
    def test_sidelobes(self):
        c = Contract.model_validate(dict(CONTRACT, reference="sidelobe_ratio", atol=1, rtol=0.9)).model_dump()
        rows = standards.references(SIDE, c)
        self.assertEqual([r["target"] for r in rows], [0.1622151308266857, 0.017497667, None, None])
        for r in rows[:2]:
            self.assertAlmostEqual(r["actual"], r["target"], delta=0.001)
        with self.assertRaisesRegex(ValueError, "不可测"):
            standards.references(SIDE.replace('{"valid": False}', '{"metric": 0.5}'), c)
        with self.assertRaisesRegex(ValueError, "合成场2"):
            standards.references('RESULT={"metric":0.1622}', c)

    def test_historical_protocol(self):
        c = Contract.model_validate(CONTRACT).model_dump()
        self.assertEqual(standards.runtime()["protocol"], 2)
        self.assertEqual(standards.probe_hash(CODE), store.digest([CODE, dict(standards.runtime(), protocol=2)]))
        rows = standards.references(CODE, c)
        self.assertEqual([r["target"] for r in rows], [4, 18, 341.375])

    def test_sandbox(self):
        spec = {"elements": [{"id": "lens"}]}
        res = run_python_sandbox("import json\nRESULT=json.loads(json.dumps(BENCH_SPEC))", spec)
        self.assertEqual(res["result"], spec, res)
        for code in ("BENCH_SPEC['elements'][0]['id']='x'", "RESULT=type(1)"):
            self.assertFalse(run_python_sandbox(code, spec)["ok"])

class Research(unittest.TestCase):
    start = research.ResearchTests.start

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.projects = ProjectStore(self.root / "projects")
        self.pid = self.projects.get_active_project_id()
        self.spec = BenchSpec()
        svc = NS(project_store=self.projects, sim_service=None,
                 zemax_service=NS(enabled=True, status=lambda: dict(connected=True, mode="standalone", version="mock")))
        self.run = ai.AgentRunContext(self.spec, svc, project_id=self.pid, research_mode=True,
                                      cancel_event=threading.Event())
        self.kernel = HarnessKernel(svc)
        mount_builtin_plugins(self.kernel, self.root)

    def test_policy(self):
        protocol = self.kernel.get_tool("research_protocol")
        listing = protocol.for_args(dict(action="list"))
        self.assertTrue(listing.read_only)
        self.assertEqual((listing.risk_level, listing.effects, listing.allowed_phases), ("low", frozenset(), PHASES))
        for action in ("inspect", "start"):
            self.assertFalse(protocol.for_args(dict(action=action)).read_only)
        self.run.allowed_tools = frozenset(controller.ALLOWED)
        self.run.research_phase = "phase_b"
        blocked = self.kernel.execute_tool("invoke_deferred_tool", dict(tool_name="kb_search"), self.run)
        self.assertTrue(blocked["denied"])
        foreign = self.projects.create_project("foreign")["id"]
        def spool(pid):
            return json.loads(self.projects.spool(pid).preview("abc" * 2000))["spool_id"]
        for sid, ok in [(spool(self.pid), True), (spool(foreign), False), ("..", False)]:
            args = dict(spool_id=sid)
            for name, params in [("read_spool", args), ("invoke_deferred_tool",
                                 dict(tool_name="read_spool", arguments=args))]:
                res = self.kernel.execute_tool(name, params, self.run)
                self.assertEqual(res["ok"], ok, res)
        self.assertEqual(self.kernel.execute_tool("kb_search", {}, self.run)["deny_code"], "phase_denied")

    def test_guidance(self):
        for text in (ai.AGENT_SYSTEM_PROMPT, self.kernel.get_tool("run_python_calc").description):
            for word in ("enable_optical_broker", "get_parameter_space", "trace_fast", "trace_fast_batch", "emit_candidate"):
                self.assertIn(word, text)

    def test_start_and_uncertain(self):
        with patch.object(store, "exclusive") as lock:
            self.assertEqual(controller.execute(dict(action="start"), self.run)["outcome"], "not_applied")
            lock.assert_not_called()
        self.start()
        args = dict(action="validate", experiment_id=self.eid, value=50)
        with patch.object(controller.jobs, "perform", side_effect=ValueError("Calculation timeout")):
            self.assertEqual(controller.execute(args, self.run)["outcome"], "unknown")
        with patch.object(store, "checkpoint", side_effect=OSError("disk full")):
            self.assertEqual(controller.execute(dict(args, value=51), self.run)["outcome"], "unknown")

    @patch.object(broker, "capture", side_effect=capture)
    def test_retry_same_experiment(self, backend):
        self.start()
        data = controller.execute(dict(experiment_id=self.eid, values=[50]), self.run, "collect")
        ids = [data["datasets"][0]["dataset_id"]]
        def probe(code):
            return "run_python_calc", dict(experiment_id=self.eid, dataset_ids=ids, code=code)
        validate = "research_protocol", dict(action="validate", experiment_id=self.eid, value=50)
        adapter = Mock(spec=["chat_completion"])
        adapter.chat_completion.side_effect = [
            harness.completion(1, probe('RESULT={"metric": 1}')), harness.completion(2, validate),
            harness.completion(3, probe(CODE)), harness.completion(4, validate), harness.completion(5)]
        req = AiChatRequest(project_id=self.pid, message="test", spec=self.spec, model="mock",
                            api_base="http://localhost", api_key="fake", research_mode=True)
        events = []
        AgentLoop(self.kernel, adapter).run_turn(req, lambda k, p: events.append((k, p)), stream_model=False)
        traces = [p for k, p in events if k == "tool_result"]
        self.assertEqual([t["outcome"] for t in traces], ["committed"] * 4, traces)
        state = store.load(self.folder)
        self.assertTrue(any("合成场" in str(e.get("error")) for e in state["events"]))
        self.assertTrue(state["frozen"])
        self.assertFalse(StepCheckpointer(self.projects._dir(self.pid), "next").uncertain)


class Uncertain(unittest.TestCase):
    setUp = harness.HarnessTests.setUp
    drive = harness.HarnessTests.drive

    def test_unhandled_writes(self):
        for i, error in enumerate([ValueError("after write"), TimeoutError("partial")]):
            tool = self.k.get_tool("kb_save")
            with patch.object(tool, "handler", side_effect=error) as handler:
                call = ("kb_save", {"title": str(i)})
                self.drive([harness.completion(i * 3 + j, call) for j in (1, 2)] + [harness.completion(i * 3 + 3)])
                handler.assert_called_once()
        self.assertEqual(len(StepCheckpointer(self.folder, "next").uncertain), 2)
