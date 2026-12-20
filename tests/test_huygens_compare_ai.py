"""Offline Module 3 regression tests; Zemax interface runs on a stub."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from pydantic import ValidationError

from opticbench import zemax_worker
from opticbench.ai_tools import AgentRunContext, AgentServices, execute_optical_tool
from opticbench.compare import SchemeCompareStore
from opticbench.compiler import compile_bench, compile_bench_to_zmx
from opticbench.fast_rail import fast_trace_bench
from opticbench.harness.builtin_plugins import mount_builtin_plugins
from opticbench.harness.kernel import HarnessKernel
from opticbench.harness.loop import AgentLoop
from opticbench.models import AiChatRequest, BenchSpec, ElementSpec, FieldPoint, ImagePlaneSpec, SourceSpec
from opticbench.zemax_service import ZemaxService, _compute_spec_sha256
from opticbench.zemax_worker import (
    ZemaxEngineSession,
    _analyze_beam_profile_um,
    _summarize_axial_bessel_scan,
)
from opticbench.zmf_parser import parse_zmx_as_system

from tests.test_fast_rail import bench, element


def synthetic_scan(kr: float, width: float, wd: float, envelope: float | None = None) -> dict:
    dx = .2
    x = dx * np.arange(-120, 121)
    r = np.hypot(x[:, None], x[None, :])
    cosines = np.cos((np.arange(96) + .5) * np.pi / 96)
    # J0 from the cosine integral, without adding a SciPy dependency.
    image = (sum(np.cos(kr * r * c) for c in cosines) / len(cosines)) ** 2
    if envelope is not None:
        image *= np.exp(-(r / envelope) ** 2)
    planes = [
        {"dz_mm": float(z), "working_distance_mm": wd + z, "z": [[11, 12]], "ok": True,
         "profile": _analyze_beam_profile_um(image * np.exp(-(z / width) ** 2), dx, dx, x[0], x[0])}
        for z in np.arange(-7.5, 8.0, .5)
    ]
    return {
        "engine": "zemax_huygens_psf", "orig_thickness_mm": wd, "elapsed_s": .1, "warnings": [],
        "planes": planes, "axial_summary": _summarize_axial_bessel_scan(planes, wd),
    }


class HuygensCompareAiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.standard = synthetic_scan(1, 2.5, 100)
        cls.deformed = synthetic_scan(.7, 3.5, 200, 5.5)
        cls.spec = bench(element("axicon", semi=3, base_angle_deg=2, thickness_mm=5),
                         element("paraxial_lens", 260, f_mm=50))

    def context(self) -> AgentRunContext:
        store = SchemeCompareStore()
        services = AgentServices(Mock(), Mock(), Mock(), Mock(), Mock(), Path("."), compare_store=store)
        return AgentRunContext(self.spec.model_copy(deep=True), services)

    def test_apodization_validation_zmx_and_lensbench_warning(self) -> None:
        self.assertEqual(SourceSpec().apodization_type, "uniform")
        for kwargs in ({"apodization_type": "bad"}, {"apodization_factor": -1}, {"apodization_factor": 21}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValidationError):
                SourceSpec(**kwargs)
        ctx = self.context()
        modified = execute_optical_tool("build_or_modify_bench", {
            "mode": "replace", "source": {"apodization_type": "gaussian", "apodization_factor": 1},
        }, ctx)
        self.assertTrue(modified["ok"], modified)
        self.assertEqual(len(ctx.spec.elements), len(self.spec.elements))
        self.assertIn("APOD 1 1", compile_bench_to_zmx(ctx.spec).splitlines())
        self.assertTrue(any("LensBench" in w and "切趾" in w for w in compile_bench(ctx.spec).warnings))
        self.assertTrue(execute_optical_tool("build_or_modify_bench", {
            "mode": "replace", "elements": [{"kind": "paraxial_lens", "f_mm": 50}],
        }, ctx)["ok"])
        self.assertEqual(ctx.spec.source.apodization_type, "gaussian")

    def test_synthetic_profiles_and_axial_lengths(self) -> None:
        a, b = (scan["axial_summary"] for scan in (self.standard, self.deformed))
        self.assertAlmostEqual(a["best_main_lobe_fwhm_um"], 2.21, delta=.06)
        self.assertAlmostEqual(a["best_first_dark_ring_um"], 2.405, delta=.21)
        self.assertAlmostEqual(a["best_first_sidelobe_ratio"], .162, delta=.015)
        self.assertLess(a["best_main_lobe_fwhm_um"], b["best_main_lobe_fwhm_um"])
        self.assertGreater(a["best_first_sidelobe_ratio"], b["best_first_sidelobe_ratio"])
        self.assertLess(a["best_main_lobe_energy_fraction"], b["best_main_lobe_energy_fraction"])
        for stats, wd, width in ((a, 100, 2.5), (b, 200, 3.5)):
            self.assertEqual(stats["best_working_distance_mm"], wd)
            self.assertFalse(stats["clipped_low"] or stats["clipped_1e2_high"])
            self.assertAlmostEqual(stats["bessel_fwhm_length_mm"], 2 * width * np.sqrt(np.log(2)), delta=.2)
            self.assertAlmostEqual(stats["bessel_1e2_length_mm"], 2 * width * np.sqrt(2), delta=.2)

    def test_apodization_zmx_round_trip_and_header_precedence(self) -> None:
        for mode, factor, code in (("gaussian", 1.5, 1), ("cosine_cubed", 0, 2)):
            with self.subTest(mode=mode):
                spec = bench(element("paraxial_lens", f_mm=100))
                spec.source = SourceSpec(apodization_type=mode, apodization_factor=factor)
                zmx = compile_bench_to_zmx(spec)
                gfac, apod = f"GFAC {factor:g} {code}", f"APOD {code} {factor:g}"
                self.assertIn(gfac, zmx.splitlines())
                self.assertIn(apod, zmx.splitlines())
                self.assertTrue(any("切趾" in warning for warning in compile_bench(spec).warnings))
                for text in (zmx, zmx.replace(gfac+"\n", ""), zmx.replace(apod, "APOD 0 0")):
                    source = parse_zmx_as_system(text)["spec"]["source"]
                    self.assertEqual(source["apodization_type"], mode)
                    self.assertEqual(source["apodization_factor"], factor)
                uniform = parse_zmx_as_system(zmx.replace(gfac, "GFAC 0 0"))["spec"]["source"]
                self.assertEqual(uniform["apodization_type"], "uniform")
                self.assertEqual(uniform["apodization_factor"], 0)

    def test_axis_centered_hollow_ring_vs_displaced_gaussian(self) -> None:
        step = .05
        x = step * np.arange(-280, 281)
        r = np.hypot(x[:, None], x[None, :])
        ring = np.exp(-((r - 4) / .30) ** 2) + .1 * np.exp(-((r - 8) / .3) ** 2)
        result = _analyze_beam_profile_um(ring, step, step, x[0], x[0])
        self.assertTrue(result["is_hollow_ring"])
        self.assertAlmostEqual(result["peak_radius_um"], 4)
        self.assertLess(result["radial_profile_norm"][0], .01)
        self.assertGreater(result["ring_count"], 0, "exercise the 1D sidelobe fallback guard")
        for key in (
            "main_lobe_fwhm_radial_um", "main_lobe_energy_fraction", "sidelobe_energy_fraction",
            "first_sidelobe_radius_um", "first_sidelobe_ratio", "first_dark_ring_um", "sidelobe_ratio",
        ):
            self.assertIsNone(result[key], key)
        self.assertEqual(result["sidelobe_ratios"], [])
        self.assertEqual(result["radial_sidelobes"], [])
        self.assertAlmostEqual(result["encircled_energy_frac"][-1], 1)

        sigma = .5
        gaussian = np.exp(-((x[None, :] - 4)**2 + x[:, None]**2) / (2*sigma**2))
        result = _analyze_beam_profile_um(gaussian, step, step, x[0], x[0])
        self.assertFalse(result["is_hollow_ring"])
        self.assertAlmostEqual(result["center_irradiance"], np.exp(-32), places=16)
        self.assertEqual(result["radial_profile_norm"][0], 1)
        self.assertAlmostEqual(result["main_lobe_fwhm_radial_um"], 2*sigma*np.sqrt(2*np.log(2)), delta=.01)
        self.assertEqual(_analyze_beam_profile_um(np.eye(2), 1, 1, -.5, -.5)["center_irradiance"], .5)
        cropped = _analyze_beam_profile_um(gaussian[:, 300:], step, step, x[300], x[0])
        self.assertIsNone(cropped["center_irradiance"])
        self.assertFalse(cropped["is_hollow_ring"])

    def test_axial_lengths_stop_at_dark_gaps_and_failed_planes(self) -> None:
        for values, edges, clipped in (
            ([0, 1, 0, 0, 1, 0], (100.5, 101.5), (False, False)),
            ([0, 1, None, 1, 0], (100.5, 101), (False, True)),
            ([0, .7, None, 1, 0], (103, 103.5), (True, False)),
        ):
            with self.subTest(centers=values):
                planes = [
                    {"dz_mm": i, "profile": {"center_irradiance": value} if value is not None else None}
                    for i, value in enumerate(values)
                ]
                result = _summarize_axial_bessel_scan(planes, 100)
                self.assertTrue(result["has_axial_gap"])
                self.assertEqual(result["best_working_distance_mm"], 100+values.index(1))
                self.assertEqual((result["bessel_fwhm_start_mm"], result["bessel_fwhm_end_mm"]), edges)
                self.assertEqual(result["bessel_fwhm_length_mm"], edges[1]-edges[0])
                self.assertEqual((result["clipped_low"], result["clipped_high"]), clipped)
                self.assertEqual((result["clipped_1e2_low"], result["clipped_1e2_high"]), clipped)
                self.assertLess(result["bessel_1e2_length_mm"], 2)
        descending = _summarize_axial_bessel_scan(list(reversed(planes)), 100)
        self.assertEqual(descending["bessel_fwhm_start_mm"], 103)
        self.assertEqual(descending["best_plane_index"], 1)
        edges = _summarize_axial_bessel_scan([
            {"dz_mm": -1, "profile": {"center_irradiance": .5}},
            {"dz_mm": 0, "profile": {"center_irradiance": 1}},
            {"dz_mm": 1, "ok": False},
        ], 100)
        self.assertFalse(edges["has_axial_gap"])
        self.assertEqual(edges["bessel_fwhm_length_mm"], 1)
        self.assertTrue(edges["clipped_low"] and edges["clipped_high"])

    def test_scan_lens_unit_enum_and_missing_units(self) -> None:
        self.assertEqual(zemax_worker._lens_unit_to_mm(SimpleNamespace()), 1)
        for code, name, factor in ((0, "Millimeters", 1), (1, "Centimeters", 10),
                                   (2, "Inches", 25.4), (3, "Meters", 1000), (99, "unknown", 1)):
            for unit in (code, name):
                with self.subTest(unit=unit):
                    system = SimpleNamespace(SystemData=SimpleNamespace(Units=SimpleNamespace(LensUnits=unit)))
                    self.assertEqual(zemax_worker._lens_unit_to_mm(system), factor)

    def test_huygens_and_pop_scans_convert_folded_cm_and_restore_thickness(self) -> None:
        for run in ("run_huygens_psf_scan", "run_pop"):
            for mirror_count in (0, 1, 2):
                with self.subTest(scan=run, mirrors=mirror_count):
                    sign = (-1)**mirror_count
                    surfaces = [
                        SimpleNamespace(
                            Material=material, Thickness=sign*2.5 if idx == 2 else 0,
                            PhysicalOpticsData=SimpleNamespace(
                                ResampleAfterRefraction=False, AutoResample=False,
                                UseAngularSpectrumPropagator=False, XSampling=0, YSampling=0, XWidth=4, YWidth=4,
                            ),
                        )
                        for idx, material in enumerate(["MIRROR"] + [" mirror "] * mirror_count
                                                        + [""] * (2-mirror_count) + [""])
                    ]
                    # For the odd case check that a mirror at the adjusted surface is included.
                    if mirror_count == 1:
                        surfaces[1].Material, surfaces[2].Material = "", "MIRROR"
                    lde = SimpleNamespace(NumberOfSurfaces=len(surfaces), GetSurfaceAt=surfaces.__getitem__)
                    zos = Mock()
                    system = SimpleNamespace(
                        LDE=lde, Analyses=Mock(),
                        SystemData=SimpleNamespace(
                            Units=SimpleNamespace(LensUnits="CM"),
                            Fields=SimpleNamespace(NumberOfFields=1),
                            Wavelengths=SimpleNamespace(NumberOfWavelengths=1, GetWavelength=Mock(
                                return_value=SimpleNamespace(Wavelength=.532),
                            )),
                        ),
                    )
                    analysis = (
                        system.Analyses.New_HuygensPsf.return_value if run == "run_huygens_psf_scan"
                        else system.Analyses.New_Analysis.return_value
                    )
                    seen = []
                    analysis.ApplyAndWaitForCompletion.side_effect = lambda: seen.append(surfaces[2].Thickness)
                    analysis.GetResults.return_value = SimpleNamespace(
                        NumberOfDataGrids=1, NumberOfMessages=0, GetDataGrid=Mock(),
                    )
                    session = ZemaxEngineSession()
                    params = {"z_scan": True, "dz_start_mm": -2, "dz_end_mm": 4, "num_planes": 3}
                    grid = (np.eye(5), .1, .1, -.2, -.2)
                    with patch.object(session, "_require_system", return_value=(zos, system)), \
                            patch.object(session, "_sample_enum_analysis", return_value=0), \
                            patch("opticbench.zemax_worker._read_grid_numpy", return_value=grid):
                        result = getattr(session, run)(params)
                        self.assertEqual(seen, [sign*2.3, sign*2.6, sign*2.9])
                        self.assertEqual(result["orig_thickness_mm"], sign*25)
                        self.assertEqual(result["orig_working_distance_mm"], 25)
                        self.assertEqual(result["axial_summary"]["axial_working_distance_mm"], [23, 26, 29])
                        for plane, wd in zip(result["planes"], (23, 26, 29)):
                            self.assertAlmostEqual(plane["signed_thickness_mm"], sign*wd)
                            self.assertAlmostEqual(plane["working_distance_mm"], wd)
                        self.assertEqual(surfaces[2].Thickness, sign*2.5)
                        analysis.Close.assert_called_once()
                        analysis.ApplyAndWaitForCompletion.side_effect = RuntimeError("failed analysis")
                        with self.assertRaisesRegex(RuntimeError, "failed analysis"):
                            getattr(session, run)(params)
                        self.assertEqual(surfaces[2].Thickness, sign*2.5)
                        self.assertEqual(analysis.Close.call_count, 2)

    def test_snapshot_lifecycle_thin_payload_and_overlays(self) -> None:
        store = SchemeCompareStore()
        rail = fast_trace_bench(self.spec)
        a = store.save_snapshot("标准", self.spec, fast_rail=rail, huygens=self.standard)
        b = store.save_snapshot("变形", self.spec.model_dump(), fast_rail=rail, pop=self.deformed, notes="test")
        self.assertEqual(store.get_snapshot("变形")["id"], b["id"])
        self.assertEqual(store.get_snapshot(a["id"])["summary"]["wave_source"], "huygens")
        self.assertEqual(store.get_snapshot(b["id"])["summary"]["wave_source"], "pop")
        self.assertEqual(len(store.list_snapshots()), 2)
        self.assertNotIn("wave", store.list_snapshots()[0])
        self.assertNotIn("spec", store.list_snapshots()[0])
        self.assertNotIn("planes", a)
        self.assertNotIn("rays", a["summary"]["fast_rail"])
        a["wave"]["radial_r_um"].clear()
        diff = store.compare_snapshots(a["id"], "变形")
        json.dumps(diff, allow_nan=False)
        metrics = diff["metrics_table"]
        self.assertEqual(len(metrics), 10)
        self.assertEqual(metrics[1]["ratio_b_over_a"], 1)
        self.assertGreater(metrics[4]["val_b"], metrics[4]["val_a"])
        self.assertAlmostEqual(metrics[6]["val_a"], 16.2, delta=1)
        self.assertLess(metrics[6]["val_b"], metrics[6]["val_a"])
        self.assertGreater(metrics[7]["val_b"], metrics[7]["val_a"])
        for row in metrics[2:]:
            self.assertFalse(row["comparable"])
            self.assertEqual(row["incomparable_reason"], "物理光学引擎不同")
            self.assertIsNone(row["delta"])
        for side in ("a", "b"):
            self.assertGreater(len(diff["overlays"]["radial"][side]["r_um"]), 20)
            self.assertAlmostEqual(diff["overlays"]["encircled"][side]["ee_frac"][-1], 1)
            axial = diff["overlays"]["axial"][side]
            self.assertEqual(axial["center_irradiance_norm"][axial["dz_centered_mm"].index(0.0)], 1)
        self.assertTrue(diff["highlights"])
        self.assertTrue(store.delete_snapshot("变形"))
        self.assertFalse(store.delete_snapshot(b["id"]))
        with self.assertRaises(KeyError):
            store.compare_snapshots(a["id"], b["id"])

    def test_concurrent_snapshots_remain_bounded_and_evict_fifo(self) -> None:
        store = SchemeCompareStore()
        first = store.save_snapshot("oldest", self.spec)
        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = list(pool.map(lambda i: store.save_snapshot(f"plan{i}", self.spec)["id"], range(16)))
        self.assertCountEqual([s["id"] for s in store.list_snapshots()], ids)
        self.assertIsNone(store.get_snapshot(first["id"]))
        self.assertEqual(len(set(ids)), 16)
        store.clear()
        self.assertEqual(store.list_snapshots(), [])

    def test_tool_stale_result_invalidation_and_comparison_ui_sync(self) -> None:
        ctx = self.context()
        spec_sha = _compute_spec_sha256(ctx.spec)
        ctx.last_fast_rail = ctx.ui_sync["fast_rail"] = fast_trace_bench(ctx.spec)
        ctx.last_huygens = ctx.ui_sync["zemax_huygens"] = {**self.standard, "spec_sha256": spec_sha}
        ctx.last_pop = ctx.ui_sync["zemax_pop_result"] = {**self.deformed, "spec_sha256": spec_sha}
        saved = execute_optical_tool("manage_scheme_comparison", {"action": "save", "name": "方案A"}, ctx)
        self.assertEqual(saved["snapshot"]["summary"]["wave_source"], "huygens")
        changed = execute_optical_tool("build_or_modify_bench", {
            "mode": "modify", "element_updates": [{"index": 0, "params": {"base_angle_deg": 3}}],
        }, ctx)
        self.assertTrue(changed["ok"], changed)
        self.assertEqual(ctx.spec.elements[0].params, {"base_angle_deg": 3, "thickness_mm": 5})
        self.assertIsNone(ctx.last_fast_rail)
        self.assertIsNone(ctx.last_huygens)
        self.assertIsNone(ctx.last_pop)
        self.assertFalse({"fast_rail", "zemax_huygens", "zemax_pop_result"} & set(ctx.ui_sync))
        saved = execute_optical_tool("manage_scheme_comparison", {"action": "save", "name": "方案B"}, ctx)
        self.assertIsNone(saved["snapshot"]["summary"]["wave_source"])
        self.assertIn("relayed_bessel", saved["snapshot"]["summary"]["fast_rail"]["diagnostics"])
        res = execute_optical_tool("manage_scheme_comparison", {"action": "compare", "id_a": "方案A", "id_b": "方案B"}, ctx)
        self.assertTrue(res["ok"], res)
        self.assertIsNone(res["metrics_table"][4]["val_b"])
        self.assertEqual(len(ctx.ui_sync["scheme_snapshots"]), 2)
        self.assertIn("overlays", ctx.ui_sync["scheme_comparison"])
        self.assertNotIn("overlays", res)

    def test_fast_rail_alignment_and_huygens_auto_range(self) -> None:
        ctx = self.context()
        ctx.spec.source = SourceSpec(wavelengths_um=[.405, .532], aperture_value=6, fields=[FieldPoint(), FieldPoint()])
        expected = fast_trace_bench(ctx.spec, num_rays=9, wave_index=1, field_index=1)["diagnostics"]["relayed_bessel"]
        result = execute_optical_tool("fast_rail_preview", {
            "wave_index": 2, "field_index": 2, "num_rays": 9, "auto_align_image_plane": True,
        }, ctx)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["aligned_image_plane"])
        self.assertEqual(result["diagnostics"]["traced_count"], 9)
        self.assertAlmostEqual(ctx.spec.image_plane.distance_mm, expected["mid_wd_mm"])
        self.assertIn("rays", ctx.ui_sync["fast_rail"])
        self.assertEqual(ctx.ui_sync["fast_rail"]["field_index"], 1)
        self.assertNotIn("rays", result)
        self.assertFalse(execute_optical_tool("fast_rail_preview", {"wave_index": 0}, ctx)["ok"])

        ctx = self.context()
        ctx.spec.source.fields = [FieldPoint(), FieldPoint()]
        zemax = ctx.services.zemax_service
        zemax.status.return_value = {"connected": True}
        zemax.start_huygens_job.return_value = {"job_id": "stub"}
        zemax.get_huygens_job.return_value = {"status": "done", "result": self.standard}
        result = execute_optical_tool("zemax_run_huygens_psf", {"auto_range_from_fast_rail": True, "field_index": 2}, ctx)
        self.assertTrue(result["ok"], result)
        req = zemax.start_huygens_job.call_args.args[0]
        zone = fast_trace_bench(self.spec, wave_index=0)["diagnostics"]["relayed_bessel"]
        self.assertEqual(req.num_planes, 11)
        self.assertEqual(req.field_index, 2)
        self.assertEqual(ctx.ui_sync["fast_rail"]["field_index"], 1)
        self.assertFalse(req.normalize)
        self.assertTrue(req.sync_from_spec)
        self.assertAlmostEqual(req.dz_end_mm, max(2, min(400, .8 * zone["span_mm"])))
        self.assertEqual(req.dz_start_mm, -req.dz_end_mm)
        self.assertAlmostEqual(req.spec.image_plane.distance_mm, zone["mid_wd_mm"])
        zemax.sync_bench.assert_not_called()
        zemax.run_huygens_psf_sync.assert_not_called()
        self.assertEqual(ctx.ui_sync["bench"], ctx.spec.model_dump(mode="json"))
        self.assertIs(ctx.last_huygens, ctx.ui_sync["zemax_huygens"])
        self.assertEqual(len(result["planes_summary"]), len(self.standard["planes"]))
        self.assertNotIn("z", result["planes_summary"][0])

    def test_ai_scan_budget_and_progress(self):
        ctx = self.context()
        ctx.progress_cb = Mock()
        svc = ctx.services.zemax_service
        svc.status.return_value = {"connected": True}
        svc.start_huygens_job.return_value = {"job_id": "scan"}
        running = {"status": "running", "done": 1, "message": "第1面", "progress_pct": 11}
        done = {"status": "done", "result": self.standard, "message": "完成", "progress_pct": 100}
        svc.get_huygens_job.side_effect = [running, running, done, done, done, done]
        with patch("opticbench.ai_tools.time.sleep"):
            for args, expected in [
                ({"z_scan": True}, (64, 128, 11)),
                ({"pupil_sampling": 128, "image_sampling": 128, "num_planes": 15}, (128, 128, 15)),
                # Axicon bench: Nyquist guard protects pupil_sampling from silently dropping to 64
                ({"pupil_sampling": 256, "image_sampling": 256, "num_planes": 21}, (256, 128, 21)),
                ({"z_scan": False}, (64, 128, 1)),
            ]:
                result = execute_optical_tool("zemax_run_huygens_psf", args, ctx)
                self.assertTrue(result["ok"], result)
                req = svc.start_huygens_job.call_args.args[0]
                self.assertEqual((req.pupil_sampling, req.image_sampling, req.num_planes), expected)
                if req.num_planes == 21:
                    self.assertIn("Nyquist", str(result["warnings"]))
                    self.assertTrue(result["sampling_guard"]["has_axicon"])
        ctx.progress_cb.assert_any_call("第1面", 11)
        self.assertEqual(ctx.progress_cb.call_count, 5)

    def test_ai_scan_timeout(self):
        ctx = self.context()
        svc = ctx.services.zemax_service
        svc.status.return_value = {"connected": True}
        svc.start_huygens_job.return_value = {"job_id": "scan"}
        svc.get_huygens_job.return_value = {"status": "running"}
        with patch("opticbench.ai_tools.time.monotonic", side_effect=[0, 1, 121]), patch("opticbench.ai_tools.time.sleep"):
            result = execute_optical_tool("zemax_run_huygens_psf", {}, ctx)
        self.assertIn("120s", result["error"])
        svc.cancel_huygens_job.assert_called_once_with("scan")

    def test_rpc_progress_cannot_extend_total_deadline(self):
        with tempfile.TemporaryDirectory() as td:
            svc = ZemaxService(Mock(), Path(td))
            svc._proc = Mock()
            svc._out_q = Mock()
            svc._out_q.get.return_value = json.dumps({"id": "test", "event": "progress"})
            with (patch.object(svc, "_is_proc_alive", return_value=True),
                  patch.object(svc, "_kill_proc_now") as kill,
                  patch("opticbench.zemax_service.uuid.uuid4", return_value=SimpleNamespace(hex="test")),
                  patch("opticbench.zemax_service.time.monotonic", side_effect=[0, 0, 1, 1, 2, 2, 3])):
                with self.assertRaisesRegex(RuntimeError, "总耗时超过上限"):
                    svc._rpc_locked("scan", timeout_s=2, max_total_s=3)
                kill.assert_called_once()
                self.assertEqual(svc._out_q.get.call_count, 2)

    def test_live_sync_and_progress_during_turn(self):
        services = self.context().services
        services.sim_service.worker = None
        adapter = Mock()
        calls = [{"id": name, "type": "function", "function": {"name": name, "arguments": "{}"}}
                 for name in ("fast_rail_preview", "zemax_run_huygens_psf")]
        adapter.chat_completion.side_effect = [
            {"choices": [{"message": {"tool_calls": calls}}]},
            {"choices": [{"message": {"content": "完成"}}]},
        ]
        kernel = HarnessKernel(services=services)
        loop = AgentLoop(kernel, model_adapter=adapter)
        seen = []

        def execute(name, args, ctx):
            if name == "fast_rail_preview":
                ctx.ui_sync.update(bench_spec={"x": 1}, fast_rail={"y": 2})
            else:
                ctx.ui_sync["fast_rail"]["y"] = 3
                ctx.progress_cb("扫描中", 45)
                seen.append(loop.get_run_status("live"))
            return {"ok": True}

        with patch.object(kernel, "execute_tool", side_effect=execute):
            result = loop.run_turn(AiChatRequest(spec=self.spec, message="设计光路", model="test",
                                   api_base="http://127.0.0.1:1234", run_id="live", allow_auto_apply=True))
        self.assertIsNone(result["error"], result)
        st, = seen
        self.assertEqual((st["status"], st["sub_progress"], st["sub_progress_pct"]), ("running", "扫描中", 45))
        self.assertEqual((st["live_sync_rev"], st["live_bench_spec"], st["live_fast_rail"]), (1, {"x": 1}, {"y": 2}))
        final = loop.get_run_status("live")
        self.assertEqual((final["live_sync_rev"], final["sub_progress"], final["sub_progress_pct"]), (2, "", None))

    def test_pop_attachment_requires_matching_spec(self) -> None:
        ctx = self.context()
        zemax = ctx.services.zemax_service
        zemax.status.return_value = {"connected": True}
        zemax.start_pop_job.return_value = {"job_id": "stub"}
        pop = {"planes": [], "spec_sha256": _compute_spec_sha256(ctx.spec)}
        zemax.get_pop_job.return_value = {"status": "done", "result": pop}
        self.assertTrue(execute_optical_tool("zemax_run_pop", {"sync_before_run": False}, ctx)["ok"])
        self.assertIs(ctx.last_pop, pop)
        saved = execute_optical_tool("manage_scheme_comparison", {"action": "save", "name": "POP"}, ctx)
        self.assertEqual(saved["snapshot"]["summary"]["wave_source"], "pop")
        pop["spec_sha256"] = "wrong-model"
        saved = execute_optical_tool("manage_scheme_comparison", {"action": "save", "name": "Wrong"}, ctx)
        self.assertIsNone(saved["snapshot"]["summary"]["wave_source"])

    def test_harness_registers_all_tools(self) -> None:
        kernel = HarnessKernel(services=self.context().services)
        mount_builtin_plugins(kernel, Path("."))
        schemas = {schema["function"]["name"]: schema["function"] for schema in kernel.get_openai_tool_schemas()}
        self.assertTrue({"fast_rail_preview", "zemax_run_huygens_psf", "manage_scheme_comparison"} <= schemas.keys())
        self.assertEqual(schemas["fast_rail_preview"]["parameters"]["properties"]["field_index"]["default"], 1)

    def test_comparison_gates_only_affected_metrics(self) -> None:
        spec = self.spec.model_copy(deep=True)
        spec.source = SourceSpec(wavelengths_um=[.486, .532], primary_index=1)
        a, b = deepcopy(self.standard), deepcopy(self.deformed)
        for scan in (a, b):
            scan["config"] = {"wave_index": 2, "normalize": False, "image_delta_um": .2}
            scan["planes"][scan["axial_summary"]["best_plane_index"]]["box_um"] = 40
        cases = (
            ("", {}, {}, (), None),
            ("selected wave", {"wave_index": 1}, {}, range(2, 10), "分析波长不同"),
            ("normalize", {"normalize": True}, {}, (2, 3, 9), "归一化口径不同"),
            ("thin window", {"window_um": 42.1}, {}, (7, 8), "像面窗口尺寸不同，能量占比不可直接对比"),
            ("within 5%", {"window_um": 42}, {}, (), None),
            ("pixel spacing", {"image_delta_um": .21}, {}, (7, 8), "像面窗口尺寸不同，能量占比不可直接对比"),
            ("FWHM left", {}, {"clipped_low": True}, (2,), "轴向扫描范围存在截断（仅下界）"),
            ("FWHM right", {}, {"clipped_high": True}, (2,), "轴向扫描范围存在截断（仅下界）"),
            ("1/e² left", {}, {"clipped_1e2_low": True}, (3,), "轴向扫描范围存在截断（仅下界）"),
            ("1/e² right", {}, {"clipped_1e2_high": True}, (3,), "轴向扫描范围存在截断（仅下界）"),
        )
        for label, config, axial, blocked, reason in cases:
            with self.subTest(case=label):
                altered = {**b, "config": {**b["config"], **config}, "axial_summary": {**b["axial_summary"], **axial}}
                if "window_um" in config:
                    altered["planes"] = [{} for _ in b["planes"]]
                store = SchemeCompareStore()
                sa = store.save_snapshot("A", spec, huygens=a)["summary"]
                sb = store.save_snapshot("B", spec, huygens=altered)["summary"]
                self.assertEqual(sa["wavelength_um"], .532)
                self.assertEqual(sa["window_um"], 40)
                self.assertEqual(sa["image_delta_um"], .2)
                self.assertIs(sa["normalize"], False)
                self.assertEqual(sb["wavelength_um"], .486 if label == "selected wave" else .532)
                for key in axial:
                    self.assertTrue(sb[key])
                out = store.compare_snapshots("A", "B")
                self.assertEqual(out["compatibility_warnings"], [reason] if reason else [])
                if reason:
                    self.assertTrue(any(reason in h for h in out["highlights"]))
                for i, row in enumerate(out["metrics_table"][2:], 2):
                    self.assertIsNotNone(row["val_a"])
                    self.assertIsNotNone(row["val_b"])
                    self.assertEqual(row["comparable"], i not in blocked)
                    self.assertEqual(row["incomparable_reason"], reason if i in blocked else None)
                    for k in ("delta", "ratio_b_over_a", "pct_diff"):
                        self.assertEqual(row[k] is None, i in blocked)
        pop = {**b, "config": {"wave_nm": 633, "wave_index": 1}}
        self.assertEqual(store.save_snapshot("POP", spec, pop=pop)["summary"]["wavelength_um"], .633)
        self.assertEqual(store.save_snapshot("Primary", spec, huygens=self.standard)["summary"]["wavelength_um"], .532)

    def test_huygens_ai_cancellation_before_connect_and_during_real_job(self) -> None:
        ctx = self.context()
        ctx.cancel_event = threading.Event()
        ctx.cancel_event.set()
        cancelled = {"ok": False, "cancelled": True, "error": "用户已中止惠更斯 PSF 扫描"}
        self.assertEqual(execute_optical_tool("zemax_run_huygens_psf", {}, ctx), cancelled)
        self.assertEqual(ctx.services.zemax_service.mock_calls, [])

        entered = threading.Event()
        stopped = threading.Event()

        def rpc(cmd, params, **kwargs):
            if cmd == "load_zmx":
                return {"connected": True}
            self.assertEqual(cmd, "run_huygens_psf")
            cancel_file = Path(params["cancel_file"])
            entered.set()
            deadline = time.monotonic() + 4
            while not cancel_file.exists() and time.monotonic() < deadline:
                time.sleep(.01)
            if cancel_file.exists():
                stopped.set()
            return {"planes": []}

        with tempfile.TemporaryDirectory() as td:
            svc = ZemaxService(Mock(export_zmx=Mock(return_value="ZMX")), Path(td))
            svc._connected = True
            ctx.services.zemax_service = svc
            ctx.cancel_event.clear()
            with patch.object(svc, "status", return_value={"connected": True}), \
                 patch.object(svc, "_rpc_locked", side_effect=rpc), \
                 patch.object(svc, "cancel_huygens_job", wraps=svc.cancel_huygens_job) as cancel_job, \
                 ThreadPoolExecutor(max_workers=1) as pool:
                task = pool.submit(execute_optical_tool, "zemax_run_huygens_psf", {}, ctx)
                self.assertTrue(entered.wait(2))
                ctx.cancel_event.set()
                self.assertEqual(task.result(timeout=2), cancelled)
                cancel_job.assert_called_once()
                self.assertTrue(stopped.wait(2))
                jid = cancel_job.call_args.args[0]
                deadline = time.monotonic() + 2
                while svc.get_huygens_job(jid)["status"] == "running" and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertEqual(svc.get_huygens_job(jid)["status"], "cancelled")
                self.assertNotIn("zemax_huygens", ctx.ui_sync)

    def test_preview_only_scan_results_are_copies(self) -> None:
        ctx = self.context()
        ctx.allow_auto_apply = False
        zmx = ctx.services.zemax_service
        zmx.status.return_value = {"connected": True}
        for tool, kind, key in (
            ("zemax_run_huygens_psf", "huygens", "zemax_huygens"),
            ("zemax_run_pop", "pop", "zemax_pop_result"),
        ):
            with self.subTest(tool=tool):
                value = {"planes": [], "spec_sha256": _compute_spec_sha256(ctx.spec)}
                start = getattr(zmx, f"start_{kind}_job")
                start.return_value = {"job_id": "stub"}
                getattr(zmx, f"get_{kind}_job").return_value = {"status": "done", "result": value}
                result = execute_optical_tool(tool, {}, ctx)
                self.assertTrue(result["ok"], result)
                self.assertIs(getattr(ctx, f"last_{kind}"), value)
                self.assertIs(ctx.ui_sync[key]["preview_only"], True)
                self.assertNotIn("preview_only", value)
                self.assertTrue(start.call_args.args[0].sync_from_spec)
                self.assertIs(start.call_args.args[0].spec, ctx.spec)
        zmx.sync_bench.assert_not_called()

    def test_legacy_json_fallback_respects_auto_apply(self) -> None:
        adapter = Mock()
        proposal = {"mode": "replace", "elements": [{"kind": "paraxial_lens", "f_mm": 75}]}
        adapter.chat_completion.return_value = {"choices": [{"message": {
            "content": "建议新方案。\n```json\n" + json.dumps(proposal) + "\n```",
        }}]}
        services = self.context().services
        services.sim_service.worker.is_breaker_open.return_value = (False, "")
        loop = AgentLoop(HarnessKernel(services=services), model_adapter=adapter)
        for apply in (False, True):
            result = loop.run_turn(AiChatRequest(
                spec=self.spec, message="设计光路", model="test", api_base="http://127.0.0.1:1234",
                allow_auto_apply=apply,
            ))
            self.assertIsNone(result["error"], result)
            self.assertEqual(result["proposal"]["spec"]["elements"][0]["params"]["f_mm"], 75)
            self.assertEqual("bench_spec" in result["ui_sync"], apply)
            self.assertEqual(result["ui_sync"].get("bench_preview_only", False), not apply)
            self.assertEqual(result["proposed_bench"] is not None, apply)

    def test_selectable_metrics_imaging_defaults_and_ai_custom_metrics(self) -> None:
        # 1. Non-axicon imaging snapshots auto-recommend imaging + geometric metrics and support pack metrics
        lens_spec = BenchSpec(
            source=SourceSpec(aperture_value=10),
            elements=[ElementSpec(id="L1", name="Paraxial 100", kind="paraxial_lens", spacing_before_mm=0, params={"f_mm": 100})],
            image_plane=ImagePlaneSpec(distance_mm=100, auto_focus=False),
        )
        store = SchemeCompareStore()
        rail = fast_trace_bench(lens_spec)
        store.save_snapshot(
            "成像A", lens_spec, fast_rail=rail,
            analysis={
                "paraxial": {"data": {"efl": 100.0, "bfl": 99.5, "working_fno": 10.0}},
                "spot": {"data": {"rms_radius_um": 4.2, "geo_radius_um": 8.0}},
                "wavefront": {"data": {"rms_waves": 0.05, "pv_waves": 0.21, "strehl": 0.91}},
                "metric_results": [{"id": "mtf_30", "name": "MTF@30lp/mm", "value": 0.62, "unit": ""}],
            },
            custom_metrics=[{"key": "throughput", "label": "有效透过率", "value": 92.5, "unit": "%", "description": "实测透过"}],
        )
        store.save_snapshot(
            "成像B", lens_spec, fast_rail=rail,
            zemax_core={"summary": {"effl_mm": 98.0, "bfl_mm": 97.2, "rms_spot_um": 2.1, "opd_rms_waves": 0.03, "strehl": 0.96}},
            analysis={"metric_results": [{"id": "mtf_30", "name": "MTF@30lp/mm", "value": 0.78, "unit": ""}]},
        )
        # Update B's custom metric after saving (AI/user set_metrics flow)
        store.set_custom_metrics(
            "成像B",
            [{"key": "throughput", "label": "有效透过率", "value": 96.0, "unit": "%"},
             {"key": "cost_usd", "label": "成本估算", "value": 120.0, "unit": "$"}],
        )
        cat = store.metric_catalog("成像A", "成像B")
        ids = {m["id"] for m in cat["metrics"]}
        self.assertIn("effl_mm", ids)
        self.assertIn("pack:mtf_30", ids)
        self.assertIn("custom:throughput", ids)
        self.assertIn("effl_mm", cat["recommended_ids"])
        self.assertNotIn("initial_bessel_length_mm", cat["recommended_ids"])

        # Default comparison on non-axicon snapshots uses imaging defaults + all custom metrics
        default_cmp = store.compare_snapshots("成像A", "成像B")
        row_ids = [r["id"] for r in default_cmp["metrics_table"]]
        self.assertIn("effl_mm", row_ids)
        self.assertIn("rms_spot_um", row_ids)
        self.assertIn("custom:throughput", row_ids)
        self.assertNotIn("initial_bessel_length_mm", row_ids)
        tp = next(r for r in default_cmp["metrics_table"] if r["id"] == "custom:throughput")
        self.assertTrue(tp["comparable"])
        self.assertAlmostEqual(tp["delta"], 3.5)

        # Explicit subset selection returns ONLY selected metrics in order
        subset = store.compare_snapshots("成像A", "成像B", metrics=["rms_spot_um", "pack:mtf_30", "custom:throughput"])
        self.assertEqual([r["id"] for r in subset["metrics_table"]], ["rms_spot_um", "pack:mtf_30", "custom:throughput"])
        self.assertAlmostEqual(subset["metrics_table"][0]["ratio_b_over_a"], 0.5)
        self.assertAlmostEqual(subset["metrics_table"][1]["delta"], 0.16)

        # Remove a custom metric and verify non-finite value is rejected
        store.set_custom_metrics("成像B", [], remove_keys=["cost_usd"])
        self.assertNotIn("cost_usd", store.get_snapshot("成像B")["summary"]["custom_metrics"])
        with self.assertRaises(ValueError):
            store.set_custom_metrics("成像B", [{"label": "坏值", "value": float("nan")}])

        # 2. AI tool flow: save with custom_metrics -> set_metrics -> catalog -> compare(metrics=[...])
        ctx = self.context()
        res_a = execute_optical_tool("manage_scheme_comparison", {
            "action": "save", "name": "AI方案A",
            "custom_metrics": [{"key": "uniformity", "label": "轴向均匀度", "value": 85.0, "unit": "%"}],
        }, ctx)
        self.assertTrue(res_a["ok"], res_a)
        res_b = execute_optical_tool("manage_scheme_comparison", {"action": "save", "name": "AI方案B"}, ctx)
        self.assertTrue(res_b["ok"], res_b)
        res_set = execute_optical_tool("manage_scheme_comparison", {
            "action": "set_metrics", "snap_id": "AI方案B",
            "custom_metrics": [{"key": "uniformity", "label": "轴向均匀度", "value": 92.0, "unit": "%"}],
        }, ctx)
        self.assertTrue(res_set["ok"], res_set)
        res_cat = execute_optical_tool("manage_scheme_comparison", {"action": "catalog", "id_a": "AI方案A", "id_b": "AI方案B"}, ctx)
        self.assertTrue(res_cat["ok"], res_cat)
        self.assertTrue(any(m["id"] == "custom:uniformity" for m in res_cat["metrics"]))
        res_cmp = execute_optical_tool("manage_scheme_comparison", {
            "action": "compare", "id_a": "AI方案A", "id_b": "AI方案B",
            "metrics": ["best_focus_wd_mm", "custom:uniformity"],
        }, ctx)
        self.assertTrue(res_cmp["ok"], res_cmp)
        self.assertEqual(res_cmp["selected_metric_ids"], ["best_focus_wd_mm", "custom:uniformity"])
        self.assertEqual(len(res_cmp["metrics_table"]), 2)
        self.assertAlmostEqual(res_cmp["metrics_table"][1]["delta"], 7.0)


if __name__ == "__main__":
    unittest.main()
