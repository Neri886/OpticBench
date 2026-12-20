import ast
import hashlib
import io
import json
import math
import stat
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from fastapi.testclient import TestClient

from opticbench import server
from opticbench.ai_tools import AgentRunContext
from opticbench.harness.builtin_plugins import mount_builtin_plugins
from opticbench.harness.kernel import HarnessKernel
from opticbench.harness.session import SessionStore
from opticbench.harness.skills import SkillManager
from opticbench.lab_diagnostics import analyze_beam_image, compare_lab_vs_sim
from opticbench.models import BenchSpec
from opticbench.projects import ProjectStore
from opticbench.reporting import render_project_report_html, render_project_report_markdown

ROOT = Path(__file__).resolve().parents[1]
XSS = '<script>alert("x")</script>'


def matrix(a, delimiter=","):
    buf = io.BytesIO()
    np.savetxt(buf, a, delimiter=delimiter, fmt="%.10g")
    return buf.getvalue()


def modified(raw, name, data, *, sign=True, link=False):
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw)) as source, zipfile.ZipFile(out, "w") as dest:
        manifest = json.loads(source.read("manifest.json"))
        for key in source.namelist():
            if key not in (name, "manifest.json"):
                dest.writestr(key, source.read(key))
        info = zipfile.ZipInfo(name)
        if link:
            info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
        dest.writestr(info, data)
        if sign:
            manifest["files"][name] = hashlib.sha256(data).hexdigest()
        dest.writestr("manifest.json", json.dumps(manifest))
    return out.getvalue()


class ProjectTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = s = ProjectStore(self.root / "projects")
        self.pid = p = s.get_active_project_id()
        self.url = "/api/projects/" + p
        s.rename_project(p, "实验" + XSS, "成像测试")
        bench = BenchSpec(title="Bench" + XSS, elements=[
            dict(id="el1", name="Axicon", kind="axicon", spacing_before_mm=15.25, bypassed=True)])
        rail = {"diagnostics": {"best_focus_wd_mm": 41.125, "last_element_name": "Axicon",
                "initial_bessel": {"z_start_mm": 1}, "ring_zone": {"starts_at_z_mm": 3},
                "relayed_bessel": {"mid_wd_mm": 47}}}
        s.save_workspace(p, dict(bench_spec=bench.model_dump(mode="json"), last_fast_rail=rail,
                         last_analysis={"paraxial": {"data": {"EFFL": 88}}, "log": "PRIVATE"},
                         last_zemax_core={"summary": {"strehl": 0.87}, "comparison": {"rows": [
                             {"label": "焦距对照", "zemax": 88.02, "lensbench": 88, "diff": 0.02}]}}))
        s.compare_store.save_snapshot("Scheme A", bench, fast_rail=rail, analysis={"rms_spot_um": 2.1},
            huygens={"axial_summary": {"best_main_lobe_fwhm_um": 3.5}},
            custom_metrics={"lab": {"label": "实测宽度", "value": 2.345, "unit": "µm"}})
        s.compare_store.save_snapshot("Scheme B", bench)
        s.knowledge(p).upsert(title="KB" + XSS, content="先定轴" + XSS, tags=["beam"])
        s.append_session_event(p, "turn_start", {"user_message": "检查"})
        s.append_session_event(p, "turn_end", {"reply": "调整镜距", "reasoning": "PRIVATE"})
        s.append_session_event(p, "compaction", {"summary": "历史结论"})
        self.item = s.attachments.upload(p, "测量.csv", b"1,2\n3,4")
        s.spool(p).preview("PRIVATE" * 1000)
        self.original = s.get_full_project_state(p)
        hook = patch.object(server, "project_store", s)
        hook.start()
        self.addCleanup(hook.stop)
        self.client = TestClient(server.app)
        self.addCleanup(self.client.close)

    def authenticate(self):
        self.client.headers["X-OpticBench-Token"] = server.SESSION_TOKEN

    def test_reports(self):
        self.assertEqual(self.client.get(self.url + "/report").status_code, 403)
        self.authenticate()
        self.assertEqual(self.client.get(self.url + "/report?format=bad").status_code, 400)
        state = self.original
        state["chat_messages"][-1]["content"] += "长" * 1000000
        for fmt, renderer, mime in [("md", render_project_report_markdown, "text/markdown"),
                                    ("html", render_project_report_html, "text/html")]:
            response = self.client.get(self.url + "/report?format=" + fmt)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["content-type"], mime + "; charset=utf-8")
            self.assertIn("filename*=UTF-8''", response.headers["content-disposition"])
            self.assertEqual(response.headers["x-content-type-options"], "nosniff")
            for report in (renderer(state), response.text):
                for term in ("实验", "成像测试", self.pid, "Bench", "Axicon", "15.25", "EPD", "0.532",
                             "焦距对照", "88.02", "41.125", "initial_bessel", "ring_zone", "mid_wd_mm", "EFFL", "0.87",
                             "Scheme A", "Scheme B", "rms_spot_um", "best_main_lobe_fwhm_um",
                             "实测宽度", "2.345", "先定轴", "beam", "调整镜距", "历史结论"):
                    self.assertIn(term, report)
                self.assertLess(len(report), 15000)
                self.assertNotIn("PRIVATE", report)
                self.assertNotIn("<script>", report)
                self.assertGreaterEqual(report.count("&lt;script&gt;"), 4)
                self.assertNotIn("https://", report)

    def assert_restored(self, pid):
        self.assertRegex(pid, r"^proj-[a-f0-9]+$")
        self.assertNotEqual(pid, self.pid)
        restored = self.store.get_full_project_state(pid)
        for field in ("workspace", "snapshots", "chat_messages", "compaction", "memories"):
            self.assertEqual(restored[field], self.original[field])
        self.assertEqual(self.store.attachments.content(pid, self.item["id"]), (self.item, b"1,2\n3,4"))
        self.assertEqual(self.store.knowledge(pid).search("beam")[0]["title"], "KB" + XSS)
        self.assertFalse((self.store.root / pid / "spool").exists())
        self.assertEqual(self.store.get_full_project_state(self.pid), self.original)

    def test_store_roundtrip_open_wal(self):
        with self.store.knowledge(self.pid).connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("UPDATE kb_entries SET content='WAL change'")
            db.commit()
            self.original = self.store.get_full_project_state(self.pid)
            name, raw = self.store.export_project_bundle(self.pid)
        self.assertTrue(name.endswith(".obproj.zip"))
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            manifest = json.loads(z.read("manifest.json"))
            self.assertEqual(manifest["format"], "opticbench-project")
            self.assertEqual(set(z.namelist()), set(manifest["files"]) | {"manifest.json"})
            for path, digest in manifest["files"].items():
                self.assertFalse(path.startswith("spool/"))
                self.assertEqual(hashlib.sha256(z.read(path)).hexdigest(), digest)
        first = self.store.import_project_bundle(raw)
        self.assertTrue(first["name"].endswith(" (导入)"))
        self.assert_restored(first["id"])
        second = self.store.import_project_bundle(raw, new_name="独立项目")
        self.assertEqual(second["name"], "独立项目")
        self.assertNotEqual(first["id"], second["id"])
        self.assert_restored(second["id"])
        self.assertEqual(ProjectStore(self.store.root).get_project(second["id"]), second)

    def test_api_roundtrip_and_rejections(self):
        def upload(data):
            return self.client.post("/api/projects/import", files={"file": ("x.obproj.zip", data, "application/zip")})

        self.assertEqual(self.client.get(self.url + "/export").status_code, 403)
        self.assertEqual(upload(b"x").status_code, 403)
        self.authenticate()
        download = self.client.get(self.url + "/export")
        self.assertEqual(download.status_code, 200)
        self.assertIn(".obproj.zip", download.headers["content-disposition"])
        self.assertEqual(download.headers["x-content-type-options"], "nosniff")
        raw = download.content
        for bad in (b"not an archive", modified(raw, "../evil", b"x"), modified(raw, "C:/bad", b"x"),
                    modified(raw, "session.jsonl", b"", sign=False),
                    modified(raw, "workspace.json", b"{}", link=True),
                    modified(raw, "workspace.json", b"[]"), modified(raw, "meta.json", b"{}"),
                    modified(raw, "compare_snapshots.json", b"[{}]"),
                    modified(raw, "knowledge.sqlite", b"broken sqlite")):
            self.assertEqual(upload(bad).status_code, 400)
            self.assertEqual(self.store.get_active_project_id(), self.pid)
            self.assertEqual({p.name for p in self.store.root.iterdir()}, {"registry.json", self.pid})
        response = upload(raw)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertEqual(len(data["projects"]), 2)
        self.assertEqual(data["active_project_id"], data["project"]["id"])
        self.assertEqual(data["active_project"]["meta"], data["project"])
        self.assert_restored(data["active_project_id"])

    def test_import_limits_and_registration_rollback(self):
        raw = self.store.export_project_bundle(self.pid)[1]
        for limit in ("MAX_BUNDLE_BYTES", "_MAX_EXPANDED"):
            with patch("opticbench.projects." + limit, 100), self.assertRaises(ValueError):
                self.store.import_project_bundle(raw)
        many = io.BytesIO()
        with zipfile.ZipFile(many, "w") as z:
            for i in range(301):
                z.writestr(f"attachments/{i:032x}", b"")
        with self.assertRaises(ValueError):
            self.store.import_project_bundle(many.getvalue())
        with patch.object(self.store, "_save_registry", side_effect=OSError), self.assertRaises(OSError):
            self.store.import_project_bundle(raw)
        self.assertEqual(len(self.store.list_projects()), 1)
        self.assertEqual({p.name for p in self.store.root.iterdir()}, {"registry.json", self.pid})

    def test_harness_skill_and_bytes(self):
        services = SimpleNamespace(project_store=self.store, zemax_service=SimpleNamespace(enabled=False))
        kernel = HarnessKernel(services, session_store=SessionStore(self.root / "sessions"))
        mount_builtin_plugins(kernel, self.root)
        ctx = AgentRunContext(BenchSpec(), services, project_id=self.pid,
                              last_huygens={"axial_summary": {"best_main_lobe_fwhm_um": 5}})
        skill = SkillManager(ROOT / "skills", self.root / "skills.json").get_skill("lab-beam-diagnostics")
        self.assertIn("实拍", skill.triggers)
        tool = "analyze_lab_beam_image"
        self.assertIn(tool, skill.tools)
        self.assertTrue(kernel.get_tool(tool).read_only)
        self.assertEqual(kernel.get_tool(tool).risk_level, "low")
        raw = matrix(np.eye(9))
        aid = self.store.attachments.upload(self.pid, "beam.csv", raw)["id"]
        result = kernel.execute_tool(tool, {"attachment_id": aid, "pixel_size_um": 2}, ctx)
        self.assertTrue(result["ok"], result)
        self.assertIn("huygens", result["comparison"]["comparisons"])
        self.assertGreater(result["analysis"]["ellipticity"], 0.9)
        img = self.store.attachments.upload(self.pid, "image.png", b"\x89PNG\r\n\x1a\nabc")["id"]
        args = {"attachment_ids": [img], "code": f"RESULT = list(read_attachment_bytes('{img}')[-3:])"}
        self.assertEqual(kernel.execute_tool("run_python_calc", args, ctx)["result"], [97, 98, 99])
        args["attachment_ids"] = []
        self.assertFalse(kernel.execute_tool("run_python_calc", args, ctx)["ok"])
        ctx.project_id = self.store.create_project("other")["id"]
        self.assertFalse(kernel.execute_tool(tool, {"attachment_id": aid}, ctx)["ok"])


class BeamTests(unittest.TestCase):
    def setUp(self):
        self.y, self.x = np.mgrid[-96:97, -96:97]
        self.r = np.hypot(self.x, self.y)

    def test_gaussian_png_and_other_formats(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow unavailable")
        spot = Image.fromarray(np.uint8(15 + 230 * np.exp(-self.r**2 / 128)))
        for fmt in ("PNG", "BMP", "TIFF", "JPEG", "WEBP"):
            buf = io.BytesIO()
            spot.save(buf, format=fmt)
            result = analyze_beam_image(buf.getvalue(), pixel_size_um=1.5)
            expected = 2 * math.sqrt(2 * math.log(2)) * 8
            self.assertAlmostEqual(result["main_lobe_fwhm_px"], expected, delta=0.05 * expected)
            self.assertAlmostEqual(result["main_lobe_fwhm_um"], expected * 1.5, delta=1.4)
            self.assertLess(result["ellipticity"], 0.08)
            self.assertLess(result["first_sidelobe_ratio"], 0.04)
            self.assertLess(result["asymmetry_index"], 0.05)
            self.assertLessEqual(len(result["radial_profile"]), 80)
            json.dumps(result, allow_nan=False)

    def test_bessel(self):
        k = 0.2
        # J0 from its angular integral, independently of the diagnostic algorithm.
        j0 = sum(np.cos(k * self.r * np.cos(angle)) for angle in np.arange(64) * np.pi / 64) / 64
        result = analyze_beam_image(matrix(j0**2), filename="beam.csv", pixel_size_um=2)
        self.assertAlmostEqual(result["main_lobe_fwhm_px"], 2 * 1.12636 / k, delta=0.5)
        self.assertAlmostEqual(result["first_dark_ring_px"], 2.40483 / k, delta=0.5)
        self.assertAlmostEqual(result["first_dark_ring_um"], 2 * 2.40483 / k, delta=1)
        self.assertAlmostEqual(result["first_sidelobe_ratio"], 0.162, delta=0.012)
        self.assertGreater(result["sidelobe_energy_fraction"], 0.5)
        self.assertAlmostEqual(result["sidelobe_energy_fraction"] + result["main_lobe_energy_fraction"], 1)

    def test_matrix_and_shape(self):
        a = np.exp(-((self.x - 3)/16)**2 - ((self.y + 2)/8)**2)
        result = analyze_beam_image(matrix(a, "\t"), filename="beam.tsv")
        self.assertGreater(result["ellipticity"], 0.25)
        self.assertEqual(result["peak_px"], [99, 94])
        self.assertAlmostEqual(result["peak_to_centroid_offset_px"], 0)
        self.assertIsNone(result["main_lobe_fwhm_um"])
        ring = np.exp(-((self.r - 24)/4)**2)
        result = analyze_beam_image(matrix(ring), filename="ring.csv")
        self.assertTrue(result["is_hollow_ring"])
        self.assertIsNone(result["main_lobe_fwhm_px"])
        for bad in (b"1,2,3", matrix(np.zeros((5, 5))), matrix(np.full((5, 5), np.nan))):
            with self.assertRaises(ValueError):
                analyze_beam_image(bad, filename="bad.csv")

    def test_faults_and_simulation_formats(self):
        lab = dict(main_lobe_fwhm_um=8, first_sidelobe_ratio=.31, is_hollow_ring=True,
                   ellipticity=.3, asymmetry_index=.2)
        sim = dict(planes=[{"profile": dict(main_lobe_fwhm_radial_um=5, first_sidelobe_ratio=.16,
                   is_hollow_ring=False, ellipticity=.01, asymmetry_index=.02)}], best_plane_index=0)
        result = compare_lab_vs_sim(lab, sim, {"summary": {"min_fwhm_um": 6}})
        self.assertEqual(set(result["comparisons"]["huygens"]), set(lab))
        self.assertEqual(result["comparisons"]["pop"]["main_lobe_fwhm_um"]["delta"], 2)
        self.assertEqual({h["id"] for h in result["hypotheses"]}, {
            "defocus", "coma_tilt_decenter", "astigmatism", "axicon_rounded_tip",
            "aperture_clipping_ringing", "bessel_4f_detuning"})
        self.assertTrue(all(h["reason"] and h["suggestion"] for h in result["hypotheses"]))


class VersionTests(unittest.TestCase):
    def test_release_metadata(self):
        info = json.loads((ROOT / "opticbench/version.json").read_text("utf8"))
        self.assertEqual((info["version"], info["released_at"]), ("0.4.0", "2026-12-20"))
        self.assertEqual(server.app.version, info["version"])
        self.assertEqual(server.update_manager.app_version, info["version"])
        tree = ast.parse(Path(server.__file__).read_text("utf8"))
        self.assertTrue(any(isinstance(n, ast.Call) and getattr(n.func, "id", "") == "read_version_metadata"
                            for n in ast.walk(tree)))
