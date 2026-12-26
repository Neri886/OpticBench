"""Additional release gates, isolated and offline."""

import json
import unittest
from unittest.mock import patch
from types import SimpleNamespace as NS
from fastapi.testclient import TestClient
try:
    import test_research as base
except ImportError:
    from tests import test_research as base
from opticbench.research import broker, library, store, jobs, standards
from opticbench.research.validation import Contract
from opticbench.models import FieldPoint, ElementSpec


class ExtensionTests(unittest.TestCase):
    def setUp(self):
        self.native_capture = broker.capture
        base.ResearchTests.setUp(self)

    call = base.ResearchTests.call
    point = base.ResearchTests.point
    start = base.ResearchTests.start

    def test_empty_or_incomplete_model_output(self):
        from unittest.mock import Mock
        from opticbench.harness.loop import AgentLoop
        from opticbench.harness.model_adapter import _parse_sse

        stream = NS(
            iter_lines=lambda: iter(
                [
                    'data: {"choices":[{"delta":{},"finish_reason":"length"}]}',
                    "data: [DONE]",
                ]
            )
        )
        cut = _parse_sse(stream, lambda *_: None)
        self.assertEqual(cut["choices"][0]["finish_reason"], "length")
        cut["choices"][0]["message"]["tool_calls"] = [
            dict(
                id="bad",
                function=dict(
                    name="collect_optical_dataset",
                    arguments=json.dumps(dict(experiment_id=self.eid, values=[50])),
                ),
            )
        ]
        req = base.AiChatRequest(
            project_id=self.pid,
            message="q",
            spec=self.spec,
            model="mock",
            api_base="http://localhost:4321",
            api_key="fake",
            research_mode=True,
        )
        adapter = Mock(spec=["chat_completion"])
        adapter.chat_completion.side_effect = [cut, dict(choices=[dict(message={})])]
        out = AgentLoop(self.kernel, adapter).run_turn(req, stream_model=False)
        self.assertIn("研究暂停", out["reply"])
        self.assertEqual(adapter.chat_completion.call_count, 2)
        self.assertEqual(self.capture.call_count, 0)
        adapter.chat_completion.side_effect = [
            cut,
            dict(choices=[dict(message=dict(content="recovered"))]),
        ]
        self.assertIn(
            "recovered",
            AgentLoop(self.kernel, adapter).run_turn(req, stream_model=False)["reply"],
        )

    def test_flat_and_boundary(self):
        c = Contract(**dict(base.CONTRACT, reference="fwhm_x")).model_dump()
        with self.assertRaisesRegex(ValueError, "不可测"):
            standards.references(
                'RESULT={"metric":(4.70964 if DATA["intensity"].max()==1 else 7.06446)}',
                c,
            )
        with self.assertRaises(ValueError):
            standards.scalar(dict(metric=0), dict(c, boundary_required=True))
        c["focus"] = "best_z_min"
        self.assertEqual(
            standards.scalar(dict(metric=1, through_focus=[2, 1, 3]), c, [-1, 0, 1]), 1
        )
        with self.assertRaises(ValueError):
            standards.scalar(dict(metric=1, through_focus=[1, 2, 3]), c, [-1, 0, 1])

    def test_lensbench_rays_and_grid(self):
        cfg = dict(
            backend="lensbench",
            pixels=32,
            pupil=32,
            pitch_um=1,
            field=1,
            wave=1,
            ray_rings=1,
        )
        x, y, a = base.capture(self.run, self.spec, cfg)

        def batch(lens, path, calls):
            self.assertEqual(len(calls), 8)
            return [dict(data=dict(x_um=x, y_um=y, psf=a))] + [
                dict(
                    data=dict(
                        rows=[
                            dict(
                                surface=i, x=0, y=0, z=i, L=0, M=0, N=1, vignetted=False
                            )
                            for i in [1, 2]
                        ]
                    )
                )
            ] * 7

        self.services.sim_service = NS(worker=NS(run_session_batch=batch))
        self.services.jobs_root = self.root
        with patch.object(broker, "compile_bench", return_value=NS(lens_text="mock")):
            raw = self.native_capture(self.run, self.spec, cfg)
            grid, edge = broker.check_grid(raw, cfg)
            self.assertEqual(grid["rays"].shape, (14, 12))
            self.assertLess(edge, 0.03)

    def test_routing_pop_and_missing(self):
        with self.assertRaises(ValueError):
            Contract(**dict(base.CONTRACT, propagation="pop", backend="lensbench"))
        with self.assertRaises(ValueError):
            Contract(**dict(base.CONTRACT, propagation="vortex"))
        self.start(scope="beam_psf", propagation="pop", pixels=64)
        self.point()
        s = store.load(self.folder)
        self.assertEqual(
            next(iter(s["datasets"].values()))["quantity"], "pop_irradiance"
        )

    def test_multifield_missing_wave(self):
        self.spec.source.fields.append(FieldPoint(y=1))
        self.spec.source.wavelengths_um.append(0.623)
        self.start()
        records = self.call("collect", values=[50])["datasets"]
        self.assertEqual(len(records), 4)
        self.call(
            "probe", dataset_ids=[r["dataset_id"] for r in records[:-1]], code=base.CODE
        )
        self.assertIn("视场", self.call("validate", value=50)["error"])

    def test_manual_pause_owner_resume(self):
        self.start(z_mm=[0, 1, 2])

        def stop(*args):
            job = store.load(self.folder)["job"]
            with self.assertRaises(ValueError):
                jobs.request_pause(self.folder, "foreign")
            jobs.request_pause(self.folder, job["request_id"])
            return base.capture(*args)

        self.capture.side_effect = stop
        r = self.call("collect", values=[50])
        self.assertEqual(r["pause_reason"], "paused")
        self.capture.side_effect = base.capture
        self.assertTrue(self.point()["ok"])
        self.assertEqual(self.capture.call_count, 3)

    def test_linkage_and_versions(self):
        self.spec.elements = [
            ElementSpec(id="stock", kind="stock_zmf", name="E", spacing_before_mm=10)
        ]
        c = dict(
            base.CONTRACT,
            fixed_detector=True,
            axis=dict(
                target="element",
                param="spacing_before_mm",
                element_id="stock",
                start=9,
                stop=11,
            ),
        )
        self.assertEqual(
            broker.variant(self.spec, c, 11).image_plane.distance_mm,
            self.spec.image_plane.distance_mm - 1,
        )
        self.spec.elements = []
        s = store.load(self.folder)
        s["schema"] = 1
        store.checkpoint(self.folder, s)
        self.assertFalse(self.call("inspect")["applicable_to_current_bench"])
        with self.assertRaises(ValueError):
            self.call("collect", values=[50])
        s["schema"] = 3
        store.checkpoint(self.folder, s)
        with self.assertRaises(ValueError):
            store.load(self.folder)

    def test_restart_after_committed_shard(self):
        import subprocess, sys, os

        script = """
import os,sys
from pathlib import Path
try:
    import test_research as base
except ImportError:
    from tests import test_research as base
from opticbench.research import store
from opticbench.projects import ProjectStore
t=base.ResearchTests()
t.setUp()
t.projects=ProjectStore(Path(sys.argv[1]))
t.services.project_store=t.projects
t.start(z_mm=[-1,0,1])
Path(sys.argv[2]).write_text(t.eid)
cp=store.checkpoint
def stop(root,state):
    cp(root,state)
    if state['calls']==1 and not state.get('inflight'):os._exit(77)
store.checkpoint=base.broker.checkpoint=stop
t.call("collect",values=[50])
"""
        path = self.root / "eid"
        env = {
            **os.environ,
            "PYTHONPATH": os.pathsep.join([os.getcwd(), os.path.dirname(__file__)]),
        }
        ret = subprocess.run(
            [sys.executable, "-c", script, str(self.projects.root), str(path)],
            env=env,
            timeout=25,
        )
        self.assertEqual(ret.returncode, 77)
        self.eid = path.read_text()
        self.assertTrue(self.point()["ok"])
        self.assertEqual(self.capture.call_count, 2)

    def test_child_resume_after_cutoff(self):
        self.point()
        self.call("validate", value=50)
        self.point(51)
        self.run.delegate.side_effect = [
            dict(ok=True, summary="independent challenge"),
            dict(ok=False, summary="output cutoff"),
            dict(ok=True, summary="PASS\nmock"),
        ]
        first = self.call("review", value=50, claim="original claim")
        self.assertFalse(first["ok"])
        self.assertTrue(first["review_pending"])
        n = self.capture.call_count
        with self.assertRaises(ValueError):
            self.call("resume_review", claim="replacement")
        state = store.load(self.folder)
        state["results"][next(iter(state["results"]))]["metric"] += 1
        saved = store.load(self.folder)
        store.checkpoint(self.folder, state)
        self.assertFalse(self.call("resume_review")["ok"])
        # Explicitly restore the known-good fixture over the rejected tampered revision.
        saved["manifest_seq"] = store.load(self.folder)["manifest_seq"]
        store.checkpoint(self.folder, saved)
        final = self.call("resume_review")
        self.assertEqual(final["phase"], "reviewed")
        self.assertEqual(final["verdict"]["claim"], "original claim")
        self.assertEqual(self.capture.call_count, n)
        self.assertEqual(self.run.delegate.call_count, 3)
        self.assertFalse(final["review_pending"])
        with self.assertRaises(ValueError):
            self.call("resume_review")

    def test_publication_compare_replay(self):
        from opticbench import server

        self.point()
        self.assertTrue(self.call("validate", value=50)["ok"])
        self.point(51)
        r = self.call("review", value=50, claim="two measurements only")
        self.assertTrue(r["ok"], r)
        self.assertNotIn(
            "two measurements only", self.run.delegate.call_args_list[0].kwargs["task"]
        )
        self.assertEqual(len(r["effects"]), 3)
        s = store.load(self.folder)
        with patch.object(server, "project_store", self.projects):
            client = TestClient(
                server.app, headers={"x-opticbench-token": server.SESSION_TOKEN}
            )
            prefix = "/api/projects/" + self.pid + "/research/" + self.eid
            key = next(iter(s["results"]))
            self.assertTrue(
                client.get(prefix + "/plane/" + key + "/0").json()["preview_only"]
            )
            url = prefix + "/reviewed/"
            query = dict(probe=s["probe"], claim=s["verdict"]["claim_id"])
            self.assertEqual(
                client.post(
                    url + "publish", params=dict(query, claim="stale")
                ).status_code,
                409,
            )
            self.assertEqual(
                client.post(url + "publish", params=query).json()["points"], 2
            )
            self.assertTrue((self.folder / "SKILL.md").is_file())
            self.assertEqual(len(self.projects.knowledge(self.pid).search("probe")), 1)
            self.assertEqual(
                len(client.post(url + "replay", params=query).json()["points"]), 2
            )
            self.assertEqual(
                client.post(
                    url + "candidate", params=query, json=self.spec.model_dump()
                ).json()["point"],
                50,
            )
            with self.assertRaises(ValueError):
                self.call("collect", values=[51])
            b = json.loads(json.dumps(s))
            b["contract"]["backend"] = "lensbench"
            b["revision"] = store.digest(b["contract"])
            self.assertEqual(library.compare(s, b)["pairs"][0]["delta"], 0)
            b["contract"]["pitch_um"] = 2
            b["revision"] = store.digest(b["contract"])
            with self.assertRaises(ValueError):
                library.compare(s, b)
            store.shard(
                self.folder, s["datasets"][key]["planes"][0]["key"]
            ).write_bytes(b"bad")
            with self.assertRaises(ValueError):
                library.replay(self.folder, s)
