"""Wave 3: real child processes and F1 optics, offline engine/critic fixtures."""
import ctypes
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

from opticbench.fast_rail import fast_trace_bench
from opticbench.harness.codeact import OpticalCapabilityBroker, run_optical_codeact
from opticbench.models import BenchSpec, ZemaxHuygensRequest
from opticbench.research import store
from opticbench.research.exposure import ExposureLedger
from opticbench.research.snapshot import ResearchSnapshot
from opticbench.zemax_service import ZemaxService
from opticbench.zemax_tx import (CrossProcessMutex, ZemaxDirtyStateError,
                                 ZemaxTransactionJournal, baseline_digest)
from tests import test_research as base
from tests.test_fast_rail import bench, element


class OpticalTests(unittest.TestCase):
    def setUp(self):
        self.ax = element("axicon", semi=3, base_angle_deg=2, thickness_mm=5)
        self.spec = bench(self.ax, element("paraxial_lens", 320, f_mm=90))

    def test_inverse_one_child(self):
        baseline = bench(self.ax, element("paraxial_lens", 192, f_mm=100),
                         element("paraxial_lens", 200, f_mm=100).model_copy(update={"id": "relay2"}))
        target = fast_trace_bench(baseline)["diagnostics"]["relayed_bessel"]["span_mm"]
        original = self.spec.model_dump()
        code = """target = %r
lens = get_parameter_space()['elements'][1]
print('noisy child stdout' * 2000)
gap, focal = 350, 100
for step in [5, 1, .2, .04, .008]:
    choices = [{lens['id']:dict(spacing_before_mm=gap+i*step, f_mm=focal+j*step)}
               for i in range(-3,4) for j in range(-3,4)]
    metrics = trace_fast_batch(choices)
    best = min(range(len(metrics)), key=lambda k:abs(metrics[k]['relay_bessel_length_mm']-target))
    proposal = choices[best]
    gap = proposal[lens['id']]['spacing_before_mm']
    focal = proposal[lens['id']]['f_mm']
RESULT = emit_candidate(dict(label='single', overrides=proposal, metrics=metrics[best],
                            notes='ray estimate', origin='confirmatory', status='VERIFIED', producer='host'))
""" % target
        out = run_optical_codeact(code, self.spec)
        self.assertTrue(out["ok"], out["stderr"])
        self.assertIn("noisy", out["stdout"])
        c, = out["candidates"]
        self.assertEqual((c["origin"], c["producer"], c["status"]), ("exploratory", "sandbox", "EXPLORATORY"))
        self.assertLess(abs(c["metrics"]["relay_bessel_length_mm"]-target), .05)
        self.assertEqual(out["budget_usage"]["workload_units"], 245*7*3)
        self.assertEqual(self.spec.model_dump(), original)

    def test_binary_chunks_and_holdouts(self):
        a = np.arange(400000, dtype=np.float64).reshape(400, 1000)
        out = run_optical_codeact("""data=read_dataset('train', 2, 390)
RESULT=[data.shape,float(data.sum()),read_dataset('blind'),read_dataset('final')]""",
                                  self.spec, datasets=dict(train=a, blind=dict(array=a, holdout=True),
                                                           final=dict(data=a, origin="confirmatory")))
        self.assertTrue(out["ok"], out["stderr"])
        self.assertEqual(out["result"][:2], [[388, 1000], a[2:390].sum()])
        for result in out["result"][2:]:
            self.assertFalse(result["ok"])
        self.assertGreater(out["budget_usage"]["ipc_bytes"], a[2:390].nbytes)

    def test_budget_latches(self):
        for limits, code in [
            (dict(max_rpc_calls=1), "get_parameter_space(); RESULT=trace_fast({})"),
            (dict(max_batch_calls=1), "trace_fast_batch([{}]); RESULT=trace_fast_batch([{}])"),
            ({}, "RESULT=trace_fast_batch([{}]*65)"),
            (dict(max_cumulative_candidates=2), "trace_fast({}); RESULT=trace_fast_batch([{},{}])"),
            (dict(max_workload_units=41), "RESULT=trace_fast_batch([{},{}])"),
            (dict(max_frame_bytes=256), "RESULT=trace_fast({'x':'y'*500})"),
            (dict(max_total_ipc_bytes=512), "RESULT=read_dataset('a')"),
        ]:
            with self.subTest(limits=limits):
                out = run_optical_codeact(code, self.spec, datasets={"a": np.ones(500)}, **limits)
                self.assertTrue(out["budget_exceeded"], out)
                self.assertTrue(out["result"]["budget_exceeded"], out)
        b = OpticalCapabilityBroker(self.spec, max_workload_units=20)
        self.assertTrue(b.dispatch("trace_fast", {})["budget_exceeded"])
        self.assertTrue(b.dispatch("get_parameter_space")["budget_exceeded"])
        self.assertEqual(b.budget_usage["workload_units"], 0)

    def test_invalid_and_timeout(self):
        for code in ("import os", "open('x')", "RESULT=trace_fast.__globals__"):
            self.assertFalse(run_optical_codeact(code, self.spec)["ok"])
        out = run_optical_codeact("while True: pass", self.spec, timeout_s=1)
        self.assertIn("timeout", out["stderr"])
        self.assertTrue(out["budget_exceeded"])


class IsolationTests(unittest.TestCase):
    def setUp(self):
        self.case = base.ResearchTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.ledger = ExposureLedger(self.case.folder.parent.parent)

    def test_components(self):
        state = store.load(self.case.folder)
        params = dict(experiment_id=state["id"], prescription=self.case.spec, contract=state["contract"],
                      probe_code=base.CODE, backend_version="mock", exposure_cutoff_hash=self.ledger.ledger_digest())
        snap = ResearchSnapshot.build(**params)
        hashes = {k: v for k, v in snap.model_dump().items() if k.endswith("_hash")}
        self.assertEqual(len(set(hashes.values())), 10)
        for key in hashes:
            other = snap.model_copy(update={key: "0"*64})
            self.assertEqual(snap.verify_unchanged(other), [key])
        for key, val, expected in [("atol", .01, "thresholds_hash"), ("pitch_um", .5, "sampling_config_hash")]:
            other = ResearchSnapshot.build(**dict(params, contract=dict(params["contract"], **{key: val})))
            self.assertEqual(snap.verify_unchanged(other), ["contract_hash", expected])
        self.ledger.record_exposure("c", "d", ["agent"], 1, "selection")
        other = ResearchSnapshot.build(**dict(params, probe_code="changed", exposure_cutoff_hash=self.ledger.ledger_digest()))
        self.assertEqual(snap.verify_unchanged(other), ["probe_code_hash", "exposure_cutoff_hash"])

    def test_phase_and_append_tamper(self):
        c = self.case
        self.assertEqual(c.run.research_phase, "phase_a")
        args = dict(enable_optical_broker=True, code="RESULT=emit_candidate(dict(overrides={}, metrics=trace_fast({})))")
        result = c.kernel.execute_tool("run_python_calc", args, c.run)
        self.assertEqual(result["candidates"][0]["status"], "EXPLORATORY")
        self.assertEqual(self.ledger.records()[0].usage, "exploration")
        c.point()
        out = c.kernel.execute_tool("research_protocol", dict(action="freeze", experiment_id=c.eid), c.run)
        self.assertTrue(out["ok"], out)
        self.assertEqual(c.run.research_phase, "phase_b")
        self.assertEqual(store.load(c.folder)["snapshot"]["exposure_cutoff_hash"], self.ledger.ledger_digest())
        for name, payload in [("run_python_calc", args), ("build_or_modify_bench", {}),
                              ("collect_optical_dataset", dict(experiment_id=c.eid, values=[51]))]:
            blocked = c.kernel.execute_tool(name, payload, c.run)
            self.assertTrue(blocked["denied"])
            self.assertEqual(blocked["deny_code"], "phase_denied")
        self.ledger.record_exposure("x", "y", ["model"], 2, "selection")
        with self.assertRaisesRegex(ValueError, "exposure_cutoff_hash"):
            c.call("validate", value=50)

    def test_cross_revision_holdout(self):
        c = self.case
        c.point(47.5)  # would be the midpoint of the widest gap in revision 2
        prior = self.ledger.records()[0]
        c.start(parent_id=c.eid)
        c.point()
        self.assertTrue(c.call("validate", value=50)["ok"])
        self.assertEqual(c.run.research_phase, "phase_b")
        c.point(51)
        self.assertTrue(c.call("review", value=50, claim="finite spot")["ok"])
        s = store.load(c.folder)
        hold = next(e["holdout"] for e in s["events"] if "holdout" in e)
        self.assertNotEqual(hold, 47.5)
        self.assertTrue(self.ledger.is_leaked_for_confirmation(prior.physical_condition_digest))
        ids = {r.exposure_id for r in self.ledger.records() if r.usage == "confirmation" and r.exposed_at_revision == 2}
        self.assertTrue(ids)
        for ref in s["evidence_registry"].values():
            if ref["origin"] == "confirmatory":
                self.assertIn(ref["exposure_id"], ids)
                self.assertEqual(ref["snapshot_digest"], s["snapshot"]["snapshot_digest"])

    def test_no_clean_conditions(self):
        c = self.case
        c.point()
        self.assertTrue(c.call("validate", value=50)["ok"])
        c.point(51)
        with patch.object(ExposureLedger, "is_leaked_for_confirmation", return_value=True):
            out = c.call("review", value=50, claim="finite spot")
        self.assertIn("exposure_leakage", out["failures"])
        self.assertFalse(out["ok"])
        c.run.delegate.assert_not_called()


class TransactionTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.svc = ZemaxService(Mock(export_zmx=Mock(return_value="ZMX")), self.root, resource_key=root.name)
        self.svc._connected = True
        self.spec = BenchSpec()
        self.req = ZemaxHuygensRequest(spec=BenchSpec(title="trial"))
        self.state = dict(connected=True, mode="standalone", system={"surfaces": [{"radius": 20}]})
        self.events = []
        self.fault = None

        def worker(cmd, params=None, **kw):
            status = self.svc.tx_status["status"]
            self.events.append((cmd, status))
            if cmd == "load_zmx":
                if status == "RESTORING" and self.fault == "raise":
                    raise RuntimeError("restore failed")
                radius = 10 if params["label"].startswith("trial") else 20
                if status == "RESTORING" and self.fault == "drift":
                    radius = 22
                self.state["system"] = {"surfaces": [{"radius": radius}]}
            if cmd == "run_huygens_psf" and self.fault == "analysis":
                raise ValueError("analysis failed")
            return dict(self.state)

        self.svc._rpc_locked = worker

    def test_independent_process_cannot_enter(self):
        code = """from opticbench.zemax_tx import CrossProcessMutex
import sys
print('ready', flush=True)
with CrossProcessMutex('standalone', sys.argv[1]):
    print('entered')
"""
        with CrossProcessMutex("standalone", str(self.root)):
            child = subprocess.Popen([sys.executable, "-c", code, str(self.root)], stdout=subprocess.PIPE, text=True)
            self.addCleanup(child.kill)
            self.assertEqual(child.stdout.readline().strip(), "ready")
            with self.assertRaises(subprocess.TimeoutExpired):
                child.wait(timeout=.25)
        out, _ = child.communicate(timeout=10)
        self.assertEqual(child.returncode, 0)
        self.assertEqual(out.strip(), "entered")

    def test_scan_drift(self):
        worker = self.svc._rpc_locked

        def drift(cmd, *a, **kw):
            if cmd == "run_huygens_psf":
                self.state["system"] = {"surfaces": [{"radius": 77}]}
            return worker(cmd, *a, **kw)

        self.svc._rpc_locked = drift
        self.svc.sync_bench(self.spec)
        with self.assertRaises(ZemaxDirtyStateError):
            self.svc.run_huygens_psf_sync(self.req)
        self.assertEqual(self.svc.status()["tx_status"]["status"], "DIRTY")

    def test_mutex_and_journal(self):
        with CrossProcessMutex("standalone", "test") as lock:
            self.assertFalse(lock.abandoned)
        journal = ZemaxTransactionJournal(self.root, "standalone", "test")
        self.assertIn(lock.resource_id, journal.path.name)
        d = baseline_digest(self.spec)
        journal.start(d)
        journal.restoring()
        journal.complete(d)
        with self.assertRaises(ZemaxDirtyStateError):
            journal.start(d, abandoned_mutex=True)
        self.assertTrue(journal.read()["abandoned_mutex"])
        with self.assertRaises(ZemaxDirtyStateError):
            journal.recover_dirty("wrong")
        journal.recover_dirty(d)
        journal.start(d)
        with self.assertRaises(ZemaxDirtyStateError):
            ZemaxTransactionJournal(self.root, "standalone", "test").check()

    @unittest.skipUnless(os.name == "nt", "Win32")
    def test_wait_abandoned(self):
        api = ctypes.windll.kernel32
        with patch.object(api, "WaitForSingleObject", return_value=0x80), patch.object(api, "ReleaseMutex", return_value=1):
            with self.assertRaises(ZemaxDirtyStateError):
                self.svc.sync_bench(self.spec)
        self.assertTrue(self.svc.tx_status["abandoned_mutex"])
        self.assertFalse(self.events)
        self.assertEqual(self.svc.recover_dirty(self.spec)["status"], "COMPLETED")

    def test_healthy_and_failed_analysis(self):
        self.svc.research_plane(self.spec, self.req)
        self.assertIn(("run_huygens_psf", "STARTED"), self.events)
        self.assertIn(("load_zmx", "RESTORING"), self.events)
        self.assertEqual(self.svc.tx_status["status"], "COMPLETED")
        self.fault = "analysis"
        with self.assertRaises(ValueError):
            self.svc.research_plane(self.spec, self.req)
        self.assertEqual(self.svc.tx_status["status"], "COMPLETED")

    def test_restore_failures_latch_and_recovery(self):
        for fault in ("drift", "raise"):
            self.fault = fault
            with self.assertRaises(ZemaxDirtyStateError):
                self.svc.research_plane(self.spec, self.req)
            self.assertEqual(self.svc.tx_status["status"], "DIRTY")
            self.assertFalse(self.svc._connected)
            self.assertIsNone(self.svc._loaded_spec_sha256)
            with self.assertRaises(ZemaxDirtyStateError):
                self.svc.sync_bench(self.spec)
            self.fault = None
            self.assertEqual(self.svc.recover_dirty()["status"], "COMPLETED")
            self.svc.sync_bench(self.spec)

    def test_extension_and_prestate(self):
        self.svc._last_info = dict(mode="extension")
        with self.assertRaises(PermissionError):
            self.svc.sync_bench(self.spec)
        self.svc._last_info = dict(mode="standalone")
        self.svc.sync_bench(self.spec)
        self.state["system"] = {"surfaces": [{"radius": 99}]}
        with self.assertRaises(ZemaxDirtyStateError):
            self.svc.research_plane(self.spec, self.req)
        self.assertEqual(self.svc.tx_status["status"], "DIRTY")

