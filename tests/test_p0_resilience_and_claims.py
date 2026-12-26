"""Wave 2 host invariants; all transports, critics and optical inputs are local."""
import json
import tempfile
import threading
import unittest
from copy import deepcopy
from email.utils import formatdate
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
from fastapi.testclient import TestClient

from opticbench.ai_tools import AgentRunContext
from opticbench.harness.checkpointer import StepCheckpointer, build_recovery_guard, load_latest_interrupted
from opticbench.harness.compaction import estimate_tokens
from opticbench.harness.context_builder import ContextBuilder
from opticbench.harness.doom_loop import DoomLoopDetector
from opticbench.harness.model_adapter import OpenAICompatibleAdapter
from opticbench.models import AiChatRequest, BenchSpec
from opticbench.research import store
from opticbench.research.claims import (
    ClaimEvidenceGraph, ClaimEvidenceLink, ClaimRecord, EvidenceRef,
    evaluate_claim_status, invalidate_downstream, validate_no_cycles,
)
from tests.evals.runner import fixture


class RetryTests(unittest.TestCase):
    def request(self, handler, emit=None, **options):
        client = httpx.Client
        self.waits = []
        adapter = OpenAICompatibleAdapter()
        with patch("opticbench.harness.model_adapter.httpx.Client",
                   side_effect=lambda **kw: client(transport=httpx.MockTransport(handler))):
            args = dict(endpoint="http://localhost", headers={}, messages=[], model="fixture",
                        sleep_fn=self.waits.append, **options)
            if emit:
                return adapter.stream_chat_completion(on_event=emit, **args)
            return adapter.chat_completion(**args)

    def test_retry_budget_and_retry_after(self):
        handler = Mock(side_effect=[httpx.Response(429, headers={"Retry-After": "2"}),
                                    httpx.Response(503, headers={"Retry-After": formatdate(9999999999, usegmt=True)}),
                                    httpx.ConnectError("offline"), httpx.Response(200, json={"choices": []})])
        self.assertEqual(self.request(handler)["_telemetry"]["http_attempts"], 4)
        self.assertEqual(self.waits[:2], [2, 30])
        self.assertEqual(len(self.waits), 3)
        for error in (httpx.ConnectError, httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError):
            handler = Mock(side_effect=error("drop"))
            with self.assertRaises(error) as raised:
                self.request(handler, emit=Mock())
            self.assertEqual((handler.call_count, raised.exception.http_attempts), (4, 4))

    def test_cancel_backoff_and_stream_retry(self):
        event = threading.Event()
        event.set()
        handler = Mock()
        with self.assertRaises(InterruptedError) as raised:
            self.request(handler, cancel_event=event)
        self.assertEqual(raised.exception.http_attempts, 0)
        handler.assert_not_called()
        handler = Mock(side_effect=[httpx.Response(503), httpx.Response(200, text="data: [DONE]\n\n")])
        self.assertEqual(self.request(handler, Mock())["_telemetry"]["http_attempts"], 2)
        self.assertEqual(len(self.waits), 1)

    def test_non_transient(self):
        for status, text in [(400, "bad"), (401, ""), (403, ""), (404, ""), (422, ""),
                             (400, "maximum context length"), (400, "vision unsupported")]:
            for emit in (None, Mock()):
                handler = Mock(return_value=httpx.Response(status, text=text))
                with self.assertRaises(httpx.HTTPStatusError) as raised:
                    self.request(handler, emit)
                self.assertEqual((handler.call_count, raised.exception.http_attempts), (1, 1))

    def test_never_stitch_partial_streams(self):
        class Drop(httpx.SyncByteStream):
            def __iter__(self):
                yield b"data: " + json.dumps({"choices": [{"delta": delta}]}).encode() + b"\n\n"
                raise httpx.ReadError("drop")

        for delta in ({"content": "a"}, {"reasoning": "b"}, {"tool_calls": [{"id": "c", "index": 0}]}):
            emit = Mock()
            handler = Mock(side_effect=[httpx.ConnectError("offline"), httpx.Response(200, stream=Drop())])
            with self.assertRaises(httpx.ReadError) as raised:
                self.request(handler, emit)
            self.assertEqual((handler.call_count, raised.exception.http_attempts), (2, 2))
            self.assertEqual(emit.call_count, int("tool_calls" not in delta))


def completion(step, *args):
    calls = [dict(id=f"{step}-{i}", type="function", function=dict(name=name, arguments=json.dumps(params)))
             for i, (name, params) in enumerate(args)]
    return dict(choices=[dict(message=dict(content="" if calls else "finished", tool_calls=calls))])


class HarnessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.h = fixture(Path(tmp.name))
        self.k = self.h.kernel
        self.projects = self.k.services.project_store
        self.pid = self.projects.get_active_project_id()
        self.folder = self.projects._dir(self.pid)
        self.req = AiChatRequest(message="optics", model="test", api_base="http://localhost",
                                 project_id=self.pid, spec=BenchSpec(), run_id="test")
        self.events = []

    def drive(self, fn):
        self.h.loop.adapter = Mock(chat_completion=Mock(side_effect=fn))
        return self.h.loop.run_turn(self.req, lambda k, p: self.events.append((k, p)), stream_model=False)

    def test_todo_prefix(self):
        ctx = AgentRunContext(BenchSpec(), self.k.services, cancel_event=threading.Event())
        b = ContextBuilder("start")
        ctx.plan = [dict(title="measure", status="pending")]
        b.update(ctx, None, self.k, step=1)
        prefix = deepcopy(b.flight)
        for step in range(2, 7):
            b.update(ctx, None, self.k, step=step)
        self.assertEqual(len(b.flight), len(prefix) + 1)
        ctx.plan[0]["status"] = "done"
        b.update(ctx, None, self.k, step=7)
        b.update(ctx, None, self.k, step=12)
        self.assertEqual(prefix, b.flight[:len(prefix)])
        self.assertEqual(len(b.flight), len(prefix) + 2)
        self.assertIn("[done] measure", b.flight[-1]["content"])

    def test_45_steps_compact_without_orphans(self):
        self.req.context_window_tokens = 21000
        self.h.loop.summarizer = Mock(side_effect=TimeoutError)
        prompts = []

        def model(messages, tools, **kwargs):
            prompts.append((messages, estimate_tokens(messages) + estimate_tokens(tools)))
            step = len(prompts)
            if step == 45:
                return completion(step)
            return completion(step, ("search_catalog", {"target_efl_mm": step}),
                              ("search_tools", {"query": str(step)}))

        def execute(name, args, ctx, **kwargs):
            return dict(ok=True, dataset_id="ds1", detail="x" * 3300)

        with patch.object(self.k, "execute_tool", side_effect=execute):
            out = self.drive(model)
        self.assertEqual(out["reply"], "finished")
        self.assertEqual(len(prompts), 45)
        self.assertLess(max(n for _, n in prompts), self.req.context_window_tokens)
        self.assertTrue(self.h.loop.summarizer.called)
        stats = [p for k, p in self.events if k == "in_turn_compacted"]
        self.assertTrue(stats and all(p["tokens_saved"] > 0 for p in stats))
        blocks = []
        for messages, _ in prompts:
            pending = set()
            for m in messages:
                if m["role"] == "tool":
                    self.assertIn(m["tool_call_id"], pending)
                    pending.remove(m["tool_call_id"])
                else:
                    self.assertFalse(pending)
                    pending = {c["id"] for c in m.get("tool_calls", [])}
                if (m.get("content") or "").startswith("[DeterministicStateBlock]"):
                    self.assertIn("非权威语义笔记", m["content"])
                    blocks.append(json.loads(m["content"].splitlines()[1]))
            self.assertFalse(pending)
        self.assertIn("ds1", blocks[-1]["artifact_refs"])
        self.assertIn("1-0", blocks[-1]["completed_operation_ids"])
        self.assertEqual(len(blocks[-1]["snapshot_digest"]["bench"]), 64)

    def test_doom_loop_and_release(self):
        detector = DoomLoopDetector()
        key = detector.key("t", {"b": 1, "a": 2}, "rev")
        for _ in range(3):
            detector.record(key, {"ok": True}, "rev")
        self.assertTrue(detector.blocked(detector.key("t", {"a": 2, "b": 1}, "rev")))
        self.assertFalse(detector.blocked(detector.key("t", {"b": 1, "a": 2}, "next")))
        calls = [completion(i, ("search_catalog", {"target_efl_mm": min(i // 4, 1)})) for i in range(5)]
        with patch.object(self.k, "execute_tool", side_effect=[dict(ok=False, error="timeout")] * 3 +
                          [dict(ok=True)]) as execute:
            out = self.drive(calls + [completion(5)])
        self.assertTrue(out["tool_trace"][-1]["ok"])
        self.assertEqual(execute.call_count, 4)
        self.assertEqual(out["telemetry"]["doom_loop_triggers"], 1)
        self.assertIn("doom_loop_detected", [k for k, _ in self.events])

    def test_checkpoint_terminals(self):
        path = self.folder / "checkpoints/test.json"
        self.drive([httpx.ConnectError("drop")])
        self.assertEqual(json.loads(path.read_text("utf8"))["status"], "error")

        def cancel(**kwargs):
            self.h.loop.cancel_run("test")
            return completion(1)

        self.drive(cancel)
        self.assertEqual(json.loads(path.read_text("utf8"))["status"], "cancelled")
        for i in range(5):
            StepCheckpointer(self.folder, f"run-{i}", keep=3).save("completed")
        self.assertEqual(len(list(path.parent.glob("*.json"))), 3)

    def test_write_barrier_and_recovery(self):
        def execute(name, args, ctx):
            self.assertEqual(load_latest_interrupted(self.folder)["uncertain_operation_ids"], ["1-0"])
            return dict(ok=True)

        with patch.object(self.k, "execute_tool", side_effect=execute):
            self.drive([completion(1, ("kb_save", {})), completion(2)])
        saved = json.loads((self.folder / "checkpoints/test.json").read_text("utf8"))
        self.assertEqual(saved["status"], "completed")
        self.assertEqual(saved["completed_operation_ids"], ["1-0"])
        self.assertFalse(saved["uncertain_operation_ids"])
        crash = StepCheckpointer(self.folder, "crash")
        crash.before_write("unknown", "kb_save", {"a": 1})
        guard = build_recovery_guard(load_latest_interrupted(self.folder))
        self.assertTrue(guard("unknown"))
        self.assertTrue(guard("new-id", "kb_save", {"a": 1}))
        self.assertFalse(guard("new-id", "kb_save", {"a": 2}))
        with patch.object(self.k, "execute_tool") as execute:
            out = self.drive([completion(3, ("kb_save", {"a": 1})), completion(4)])
        execute.assert_not_called()
        self.assertFalse(out["tool_trace"][0]["ok"])
        self.assertIn("unknown", load_latest_interrupted(self.folder)["deterministic_state"]["uncertain_operation_ids"])


class ClaimsTests(unittest.TestCase):
    def setUp(self):
        self.e = EvidenceRef(evidence_id="e", kind="probe_validation", origin="confirmatory",
                             producer="host", digest="digest", snapshot_digest="snap",
                             artifact_ref="ledger", summary="validated")
        self.a = ClaimRecord(claim_id="A", statement="width", verification_record_id="record",
                             evidence_links=[ClaimEvidenceLink(evidence_id="e", role="support")])

    def test_status_gates(self):
        claim, ref = self.a, self.e
        upstream = {}

        def status(**kw):
            return evaluate_claim_status(claim, {"e": ref}, upstream, **dict(
                {"critic_passed": True, "current_snapshot_digest": "snap"}, **kw))

        self.assertEqual(status(), "VERIFIED")
        self.assertEqual(status(mode="general"), "SUPPORTED")
        self.assertNotEqual(status(critic_passed=False), "VERIFIED")
        self.assertNotEqual(status(current_snapshot_digest="other"), "VERIFIED")
        claim.verification_record_id = None
        self.assertNotEqual(status(), "VERIFIED")
        claim.verification_record_id = "record"
        claim.depends_on.append("parent")
        self.assertNotEqual(status(), "VERIFIED")
        upstream["parent"] = ClaimRecord(claim_id="parent", statement="p", status="VERIFIED")
        self.assertEqual(status(), "VERIFIED")
        ref.producer = "sandbox"
        self.assertNotEqual(status(), "VERIFIED")
        ref.producer = "engine"
        self.assertEqual(status(), "VERIFIED")
        ref.origin = "exploratory"
        self.assertEqual(status(), "EXPLORATORY")
        self.assertEqual(status(mode="general"), "SUPPORTED")
        claim.evidence_links[0].role = "background"
        self.assertEqual(status(), "EXPLORATORY")
        claim.evidence_links.append(ClaimEvidenceLink(evidence_id="e", role="counter"))
        self.assertEqual(status(), "INCONCLUSIVE")
        ref.origin = "confirmatory"
        claim.evidence_links[0].role = "support"
        self.assertEqual(status(), "CONTRADICTED")

    def test_cycle_and_precision(self):
        rows = {k: ClaimRecord(claim_id=k, statement=k, status="VERIFIED", verification_record_id=k,
                               depends_on=list(parent)) for k, parent in zip("ABCD", ("", "A", "B", ""))}
        for parent in ("A", "C"):
            rows["A"].depends_on = [parent]
            with self.assertRaises(ValueError):
                validate_no_cycles(rows)
        rows["A"].depends_on.clear()
        rows["A"].evidence_links = self.a.evidence_links
        validate_no_cycles(rows)
        self.assertEqual(set(invalidate_downstream(rows, "probe_change:new", affected_evidence_ids=["e"])),
                         set("ABC"))
        for key in "ABC":
            self.assertEqual(rows[key].status, "INCONCLUSIVE")
            self.assertEqual(rows[key].invalidated_by, "probe_change:new")
            self.assertIsNone(rows[key].verification_record_id)
        self.assertEqual(rows["D"].status, "VERIFIED")

    def test_manifest_projection_and_endpoint(self):
        from opticbench import server
        with tempfile.TemporaryDirectory() as tmp:
            projects = fixture(Path(tmp)).kernel.services.project_store
            pid = projects.get_active_project_id()
            eid = "b" * 32
            root = store.directory(projects, pid, eid)
            root.mkdir(parents=True)
            self.a.status = "VERIFIED"
            graph = ClaimEvidenceGraph(claims={"A": self.a}, evidence_registry={"e": self.e})
            store.checkpoint(root, dict(id=eid, schema=2, **graph.model_dump()))
            general = self.a.model_copy(update=dict(claim_id="normal"))
            projects.save_claims(pid, ClaimEvidenceGraph(claims={"normal": general}, evidence_registry={"e": self.e}))
            paths = [root / "manifest.json", root.parent.parent / "claims.json", root.parent.parent / "workspace.json"]
            before = [p.read_bytes() for p in paths]
            index = projects.build_claims_index(pid)
            self.assertEqual({c["claim_id"]: c["status"] for c in index["claims"]},
                             {"normal": "SUPPORTED", "A": "VERIFIED"})
            self.assertEqual(index["evidence_registry"]["e"]["summary"], "validated")
            client = TestClient(server.app)
            self.addCleanup(client.close)
            with patch.object(server, "project_store", projects):
                url = f"/api/projects/{pid}/claims"
                response = client.get(url, headers={"X-OpticBench-Token": server.SESSION_TOKEN})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), index)
            self.assertEqual([p.read_bytes() for p in paths], before)

    def test_real_controller_review_and_probe_change(self):
        from tests.test_research import ResearchTests, CODE
        case = ResearchTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.point()
        case.call("validate", value=50)
        case.point(51)
        verdict = case.call("review", value=50, claim="finite width at 50")["verdict"]
        state = store.load(case.folder)
        claim = state["claims"][verdict["claim_id"]]
        self.assertEqual(claim["status"], "VERIFIED")
        self.assertEqual(case.run.ui_sync["claims_verified"], 1)
        self.assertIn(claim["verification_record_id"], state["verification_records"])
        refs = [state["evidence_registry"][link["evidence_id"]] for link in claim["evidence_links"]]
        self.assertEqual({r["kind"] for r in refs if r["origin"] == "confirmatory"},
                         {"probe_validation", "convergence_check", "comparison_snapshot"})
        self.assertTrue(any(r["kind"] == "dataset" and r["origin"] == "exploratory" for r in refs))
        case.point(code=CODE + "\n")
        changed = store.load(case.folder)["claims"][claim["claim_id"]]
        self.assertEqual(changed["status"], "INCONCLUSIVE")
        self.assertTrue(changed["invalidated_by"].startswith("probe_change:"))

