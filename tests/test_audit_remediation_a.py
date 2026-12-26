"""Pass A: real controller/loop fixtures; no network or native optical license required."""
import io
import json
import subprocess
import sys
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import numpy as np
from fastapi.testclient import TestClient

from opticbench.engine import LensBenchMcpWorker
from opticbench.harness import sandbox
from opticbench.harness.checkpointer import StepCheckpointer, load_latest_interrupted
from opticbench.harness.mcp_client import McpClientManager
from opticbench.harness.plugins import ExternalPluginLoader
from opticbench.models import ElementSpec
from opticbench.research import broker, library, store
from opticbench.research.comparison import DualArmComparator, MetricSpec
from opticbench.research.diagnostics import diagnose_optical_stack
from opticbench.research.exposure import ExposureLedger, physical_condition_digest
from opticbench.research.validation import Contract
from opticbench.zemax_tx import ZemaxDirtyStateError
from opticbench.zemax_worker import ZemaxEngineSession
from tests import test_p0_resilience_and_claims as harness
from tests import test_p1_codeact_and_isolation as isolation
from tests import test_p1_comparison_and_diagnostics as comparisons
from tests import test_research as research


class Research(unittest.TestCase):
    setUp = research.ResearchTests.setUp
    start = research.ResearchTests.start
    point = research.ResearchTests.point
    call = research.ResearchTests.call

    def test_aud02(self):
        self.spec.elements.append(ElementSpec(id="a", name="lens", kind="paraxial_lens", params={"f_mm": 50}))
        def condition(param, value, zero):
            axis = dict(target="element", element_id="a", param=param, start=10, stop=100)
            trial = broker.variant(self.spec, dict(axis=axis), value)
            trial.elements[0].name = trial.title = str(value)
            return physical_condition_digest(trial, value, [0, zero], .532, [zero], {"nested": [zero]})
        a = condition("spacing_before_mm", 20, -0.0)
        b = condition("params.f_mm", 50, 0.0)
        self.assertEqual(a, b)
        self.assertNotEqual(a, condition("params.f_mm", 75, 0.0))
        ledger = ExposureLedger(self.folder.parent.parent)
        ledger.record_exposure("a" * 64, "old", ["probe"], 1, "selection")
        self.assertTrue(ledger.is_leaked_for_confirmation(a))

    def test_aud03(self):
        for backend in ("zemax", "lensbench"):
            with self.assertRaises(ValueError):
                Contract(**dict(research.CONTRACT, backend=backend, normalization_policy="common_input_power"))
        self.point()
        s = store.load(self.folder)
        d = next(iter(s["datasets"].values()))
        self.assertEqual(d["normalization_capability"], "unit_integral")
        arm = library.arm_measurements(s)
        c = comparisons.contract(normalization_policy="common_input_power", shared_conditions={},
                                 metrics=[dict(name=s["contract"]["metric"], role="primary", unit="um")],
                                 matching_conditions=[])
        result = DualArmComparator.evaluate(arm, arm, c)
        self.assertIn("normalization_incompatible", str(result.failures))
        d["normalization_capability"] = "absolute_calibrated"
        with self.assertRaises(ValueError):
            library.arm_measurements(s)
        pop = dict(scope="beam_psf", propagation="pop", pixels=64)
        with self.assertRaises(ValueError):
            self.start(**pop, normalization_policy="absolute_calibrated")
        self.start(**pop, normalization_policy="common_input_power")
        self.point()
        self.assertEqual(library.arm_measurements(store.load(self.folder))["normalization_capability"],
                         "common_input_power")

    def test_aud04(self):
        self.spec.elements.append(ElementSpec(id="lens", name="L", kind="paraxial_lens", params={"f_mm": 50}))
        self.start()
        self.point()
        a = store.load(self.folder)
        b = deepcopy(a)
        b["prescription"]["elements"][0]["params"]["f_mm"] = 100
        b["baseline"] = store.digest(b["prescription"])
        c = comparisons.contract(shared_conditions={}, metrics=[
            dict(name=a["contract"]["metric"], unit="um", role="primary", direction="lower_is_better")],
            matching_conditions=[]).model_dump()
        c["intervention_spec"].update(locked_invariants=[], allowed_differences=[])
        result = library.compare_arms(a, b, c)
        self.assertEqual(result.overall_outcome, "blocked")
        self.assertIn("undeclared_optical_difference: elements[0].params.f_mm", result.failures)
        c["intervention_spec"]["allowed_differences"] = ["elements[0].params.f_mm"]
        self.assertTrue(library.compare_arms(a, b, c).ok)

    def test_aud05(self):
        self.point()
        self.assertTrue(self.call("validate", value=50)["ok"])
        self.point(51)
        self.assertTrue(self.call("review", value=50, claim="finite spot")["ok"])
        s = store.load(self.folder)
        library.checked(s, self.folder)
        cid = s["verdict"]["claim_id"]
        for change in (lambda x: x.pop("snapshot"), lambda x: x.update(snapshot=None),
                       lambda x: x.pop("claims"), lambda x: x["claims"][cid].update(invalidated_by="edit"),
                       lambda x: x["verification_records"].clear(), lambda x: x.update(version="other"),
                       lambda x: x["evidence_registry"].clear(), lambda x: x.update(verification_exposure_id="bad")):
            changed = deepcopy(s)
            change(changed)
            with self.assertRaises(ValueError):
                library.checked(changed)
        ledger = ExposureLedger(self.folder.parent.parent)
        ledger.path.write_text("[]", encoding="utf8")
        with self.assertRaises(ValueError):
            library.publish(self.projects, self.pid, self.eid, s["probe"], cid)
        self.assertFalse((self.folder / "metric.json").exists())

    def test_aud12(self):
        script = """
import sys
from pathlib import Path
from types import SimpleNamespace
from opticbench.research import store
projects = SimpleNamespace(_dir=lambda pid: Path(sys.argv[1]))
try:
    with store.exclusive(projects, 'p', 'b'*32):
        print('entered')
except ValueError as exc:
    print('busy' if isinstance(exc.__cause__, OSError) else 'unexpected')
"""
        def attempt():
            return subprocess.check_output([sys.executable, "-c", script, str(self.folder.parent.parent)],
                                           text=True, timeout=25).strip()
        with store.exclusive(self.projects, self.pid, self.eid):
            self.assertEqual(attempt(), "busy")
        self.assertEqual(attempt(), "entered")
        s = store.load(self.folder)
        stale = deepcopy(s)
        store.checkpoint(self.folder, s)
        with self.assertRaisesRegex(ValueError, "manifest_seq"):
            store.checkpoint(self.folder, stale)
        self.assertEqual(store.load(self.folder)["manifest_seq"], stale["manifest_seq"] + 1)

    def test_aud13(self):
        self.point(code=research.CODE + "\nRESULT['metric']=12345")
        self.assertFalse(self.call("validate", value=50)["ok"])
        state = store.load(self.folder)
        self.assertEqual(state["domain_phase"], "phase_a")
        self.assertNotIn("snapshot", state)
        self.assertTrue(any(e.get("failed_snapshot") for e in state["events"]))
        self.assertTrue(self.point()["ok"])
        self.assertTrue(self.call("validate", value=50)["ok"])


class Harness(unittest.TestCase):
    setUp = harness.HarnessTests.setUp
    drive = harness.HarnessTests.drive

    def test_aud06(self):
        writes = []
        def partial(args, ctx):
            writes.append(args)
            raise RuntimeError("after write")
        tool = self.k.get_tool("kb_save")
        with patch.object(tool, "handler", partial):
            self.drive([harness.completion(i, ("kb_save", {})) for i in (1, 2)] + [harness.completion(3)])
            self.drive([harness.completion(4, ("kb_save", {})), harness.completion(5)])
        self.assertEqual(writes, [{}])
        traces = [p for name, p in self.events if name == "tool_result"]
        self.assertEqual(traces[0]["outcome"], "unknown")
        self.assertIn("1-0", load_latest_interrupted(self.folder)["uncertain_operation_ids"])
        self.assertEqual(self.k.execute_tool("missing", {}, NS())["outcome"], "not_applied")
        with patch.object(tool, "handler", return_value={"ok": True}):
            self.assertEqual(self.k.execute_tool("kb_save", {}, NS())["outcome"], "committed")

    def test_aud07(self):
        writers = [StepCheckpointer(self.folder, str(i)) for i in range(3)]
        for w, value in zip(writers, (1, 2, 1)):
            w.before_write("same-id", "save", {"value": value})
            w.save("error")
        recovery = StepCheckpointer(self.folder, "next", keep=1)
        self.assertEqual(len(recovery.uncertain), 2)
        self.assertTrue(all(w.path.exists() for w in writers))
        for value in (1, 2):
            self.assertTrue(recovery.blocked("retry", "save", {"value": value}))

    def test_aud08(self):
        for bad in ("length", "id", "name", "duplicate"):
            cut = harness.completion(1, ("kb_save", {}))
            choice = cut["choices"][0]
            calls = choice["message"]["tool_calls"]
            if bad == "length":
                choice["finish_reason"] = "length"
            elif bad == "duplicate":
                calls.append(deepcopy(calls[0]))
            elif bad == "name":
                calls[0]["function"]["name"] = " "
            else:
                calls[0]["id"] = ""
            with patch.object(self.k, "execute_tool") as execute:
                self.drive([cut, harness.completion(2, ("kb_save", {})), harness.completion(3)])
                execute.assert_not_called()

    def test_aud09(self):
        with patch("opticbench.harness.mcp_client._Connection") as connection:
            conn = connection.return_value
            conn.closed, conn.process = False, None
            conn.discover.return_value = [{"name": "get", "annotations": {"readOnlyHint": True}}]
            manager = McpClientManager(self.k, self.folder)
            self.addCleanup(manager.close)
            manager.upsert(dict(id="remote", command="stub", transport="stdio"))
            tool = self.k.get_tool("mcp_remote__get")
            self.assertEqual((tool.read_only, tool.risk_level), (False, "external"))
            manager.patch("remote", {"trusted_annotations": True})
            self.assertTrue(self.k.get_tool("mcp_remote__get").read_only)

    def test_aud10(self):
        marker = self.folder / "executed"
        loader = ExternalPluginLoader(self.folder / "plugins", self.folder / "state.json")
        (loader.plugins_dir / "different.py").write_text(
            f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
            "PLUGIN_META={'id':'disabled-demo'}\ndef register(ctx): pass\n", encoding="utf8")
        self.k.set_disabled_plugins({"disabled-demo"})
        loader.discover_and_load(self.k)
        self.assertFalse(marker.exists())
        self.k.toggle_plugin("disabled-demo", True)
        self.assertTrue(marker.exists())

    def test_aud11(self):
        out = sandbox.run_python_sandbox("RESULT=1")
        self.assertTrue(out["ok"], out)
        self.assertIsInstance(out["os_limits_active"], bool)
        if not out["os_limits_active"]:
            self.assertIn("containment_warning", out)
        for required in (True, False):
            payload = json.dumps(dict(code="RESULT=1", imports=[], bench={}, require_os_limits=required))
            stream = io.StringIO()
            with patch.object(sandbox, "_limit_probe", return_value=None) as limit, \
                    patch("sys.stdin", io.StringIO(payload)), patch("sys.stdout", stream), \
                    patch("sys.stderr", io.StringIO()), patch("sys.addaudithook"):
                sandbox._child()
            limit.assert_called_once()
            result = json.loads(stream.getvalue())
            self.assertEqual(result["ok"], not required)
            self.assertIn("containment_warning", result)


class Metrics(unittest.TestCase):
    def test_aud14(self):
        m = dict(name="fwhm", role="primary", unit="um", direction="match_target")
        for extra in ({}, {"target_value": float("inf")}):
            with self.assertRaises(ValueError):
                MetricSpec(**m, **extra)
        a, b = comparisons.arm(), comparisons.arm(False)
        for target, winner in ((4.2, "arm_a_wins"), (3.5, "tie"), (3, "arm_b_wins")):
            c = comparisons.contract(metrics=[dict(m, target_value=target)])
            self.assertEqual(DualArmComparator.evaluate(a, b, c).overall_outcome, winner)
        c = comparisons.contract(metrics=[dict(m, direction="report_only")])
        self.assertEqual(DualArmComparator.evaluate(a, b, c).overall_outcome, "inconclusive")

    def test_aud15(self):
        x = np.arange(32)
        a = np.ones((32, 32))
        for key in ("saturation_fraction", "boundary_energy_fraction", "high_freq_spectrum_ratio"):
            for limit in (None, 1):
                with self.assertRaises(ValueError):
                    diagnose_optical_stack(a, x, x, policy_overrides={key: {"block": limit}})
        self.assertFalse(diagnose_optical_stack(a, x, x).passed)
        self.assertFalse(diagnose_optical_stack(a * np.nan, x, x).passed)

    def test_aud25(self):
        x = np.arange(-16., 17.)
        a = np.exp(-(x[:, None] ** 2 + x ** 2) / 8)
        ref = dict(intensity=a, x_um=x, y_um=x, z_mm=[0])
        self.assertTrue(diagnose_optical_stack(a, x, x, [0], reference_highres=ref).passed)
        for change in (dict(z_mm=[40]), dict(x_um=x + 100), dict(y_um=np.zeros_like(x)),
                       dict(x_um=x**3), dict(y_um=x * np.nan), dict(z_mm=[0, 0])):
            report = diagnose_optical_stack(a, x, x, [0], reference_highres={**ref, **change})
            self.assertIn("invalid_refinement", report.blocking_codes)
            self.assertNotIn("multi_resolution_delta", report.metrics)

    def test_aud26(self):
        for shape in ((), (3,), (1, 1, 3, 3)):
            report = diagnose_optical_stack(np.ones(shape), range(3), range(3))
            self.assertFalse(report.passed)
            self.assertEqual(report.blocking_codes, ["invalid_shape"])


class Engines(unittest.TestCase):
    setUp = isolation.TransactionTests.setUp

    def test_aud16(self):
        session = ZemaxEngineSession()
        sf = NS(TypeName="Even Asphere", Comment="", Radius=50, Thickness=1, Conic=-1,
                Material="", SemiDiameter=1, IsStop=False, SurfaceData=NS(**{f"Par{i}": i for i in range(1, 9)}))
        session.sys_obj = NS(LDE=NS(NumberOfSurfaces=1, GetSurfaceAt=lambda i: sf),
                             SystemData=NS(Wavelengths=NS(NumberOfWavelengths=0), Fields=NS(NumberOfFields=0),
                                           Aperture=NS(ApertureType="EPD", ApertureValue=1)))
        def read():
            return self.svc._state_digest(dict(self.state, system=session._system_summary()), self.spec)
        initial = read()
        sf.Conic = 0
        self.assertNotEqual(initial, read())
        sf.Conic = -1
        sf.SurfaceData.Par8 = 99
        self.assertNotEqual(initial, read())
        del sf.SurfaceData.Par1
        with self.assertRaises(ZemaxDirtyStateError):
            read()
        self.svc.sync_bench(self.spec)
        self.state["system"] = session._system_summary()
        with self.assertRaises(ZemaxDirtyStateError):
            self.svc.run_huygens_psf_sync(self.req)
        self.assertEqual(self.svc.tx_status["status"], "DIRTY")

    def test_aud17(self):
        from opticbench import server

        self.svc.sync_bench(self.spec)
        self.svc._journal().dirty("test")
        url = "/api/zemax/recover-dirty"
        payload = dict(baseline=self.spec.model_dump(mode="json"), confirm=True)
        client = TestClient(server.app)
        with patch.object(server, "zemax_service", self.svc):
            self.assertEqual(client.post(url, json=payload).status_code, 403)
            client.headers["x-opticbench-token"] = server.SESSION_TOKEN
            self.assertEqual(client.post(url, json=dict(payload, confirm=False)).status_code, 400)
            wrong = deepcopy(payload)
            wrong["baseline"]["image_plane"]["distance_mm"] += 1
            self.assertEqual(client.post(url, json=wrong).status_code, 409)
            self.assertEqual(self.svc.tx_status["status"], "DIRTY")
            response = client.post(url, json=payload)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["tx_status"]["status"], "COMPLETED")
        web = Path(__file__).resolve().parents[1] / "web"
        self.assertIn(url, (web / "app.js").read_text("utf8"))
        self.assertIn("btnZemaxRecover", (web / "index.html").read_text("utf8"))

    def test_aud24(self):
        worker = LensBenchMcpWorker(self.root)
        worker._proc = Mock()
        tasks = []
        def delayed(target, daemon):
            tasks.append(target)
            return Mock(is_alive=lambda: True)
        with patch("opticbench.engine.threading.Thread", delayed):
            with self.assertRaises(TimeoutError):
                worker._rpc_locked("first", timeout=.01)
        worker._generation += 1
        worker._proc = Mock()
        worker._proc.stdout.readline.return_value = '{"id":1}'
        tasks[0]()
        worker._proc.stdout.readline.assert_not_called()
