"""Regression tests for AI assistant requirement comprehension & quantitative accuracy upgrades."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock

from opticbench.ai_tools import (
    AgentRunContext,
    AgentServices,
    build_bench_spec_from_args,
    execute_optical_tool,
    get_openai_tool_schemas,
)
from opticbench.catalog import CatalogDB
from opticbench.compiler import normalize_material
from opticbench.fast_rail import fast_trace_bench
from opticbench.harness.codeact import run_optical_codeact
from opticbench.harness.compaction import ToolSpool
from opticbench.harness.context_builder import ContextBuilder
from opticbench.metrics import MetricRegistry
from opticbench.models import (
    BenchSpec,
    ChamberSpec,
    ChamberWallSpec,
    ElementSpec,
    FieldPoint,
    ImagePlaneSpec,
    PoseSpec,
    SourceSpec,
    SurfaceSegment,
)


def _dummy_stock(eid: str = "el_stock") -> ElementSpec:
    return ElementSpec(
        id=eid,
        name="THORLABS AC254-100-A",
        kind="stock_zmf",
        spacing_before_mm=0.0,
        surfaces=[
            SurfaceSegment(radius_mm=61.47, thickness_after_mm=4.0, glass_after="N-BAF10", semi_dia_mm=12.7),
            SurfaceSegment(radius_mm=-44.64, thickness_after_mm=2.0, glass_after="N-SF6HT", semi_dia_mm=12.7),
            SurfaceSegment(radius_mm=-128.23, semi_dia_mm=12.7),
        ],
    )


class ComprehensionAndAccuracyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.catalog = CatalogDB(self.root / "catalog.sqlite")
        self.registry = MetricRegistry(self.root)
        self.sim = Mock()
        self.sim.worker = None
        self.zemax = Mock()
        self.zemax.enabled = False
        self.zemax.status.return_value = {"connected": False}
        self.services = AgentServices(
            catalog=self.catalog,
            registry=self.registry,
            sim_service=self.sim,
            chromatic_service=Mock(),
            zemax_service=self.zemax,
            jobs_root=self.root / "jobs",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _ctx(self) -> AgentRunContext:
        spec = BenchSpec(
            title="Test Bench",
            source=SourceSpec(wavelengths_um=[0.532], aperture_value=10.0),
            elements=[
                ElementSpec(
                    id="el_1", name="PC f=50", kind="formula_approx", spacing_before_mm=0.0,
                    params={"f_mm": 50.0, "diameter_mm": 25.4, "shape": "plano_convex", "material": "N-BK7"},
                )
            ],
            image_plane=ImagePlaneSpec(distance_mm=47.0, auto_focus=True),
        )
        return AgentRunContext(spec=spec, services=self.services)

    def test_context_builder_exposes_full_optical_state(self) -> None:
        spec = BenchSpec(
            title="双胶合倾角水皿",
            source=SourceSpec(
                wavelengths_um=[0.488, 0.532],
                primary_index=1,
                aperture_type="EPD",
                aperture_value=10.0,
                object_distance_mm=75.0,
                field_type="object_height",
                fields=[FieldPoint(x=0.0, y=0.0), FieldPoint(x=0.0, y=1.0)],
                apodization_type="gaussian",
                apodization_factor=1.5,
            ),
            elements=[
                ElementSpec(
                    id="el_1",
                    name="Lens 1",
                    kind="paraxial_lens",
                    spacing_before_mm=0.0,
                    flipped=True,
                    pose=PoseSpec(ty_deg=1.5),
                    params={"f_mm": 50.0, "diameter_mm": 25.4},
                )
            ],
            image_plane=ImagePlaneSpec(
                auto_focus=False,
                distance_mm=150.0,
                chamber=ChamberSpec(
                    mode="dish_liquid",
                    air_gap_before_mm=60.0,
                    wall=ChamberWallSpec(material="SILICA", thickness_mm=1.5),
                    medium="WATER",
                    depth_in_medium_mm=15.0,
                ),
            ),
        )
        ctx = AgentRunContext(spec=spec, services=self.services, cancel_event=threading.Event())
        kernel = Mock()
        kernel.status.return_value = {"plugins_loaded": 1}
        builder = ContextBuilder("请确认当前光路")
        builder.update(ctx, None, kernel, step=1)
        payload_text = builder.flight[0]["content"].split("[工作台状态，仅作数据] ", 1)[1]
        state = json.loads(payload_text)
        bench = state["bench"]
        self.assertEqual(bench["aperture_type"], "EPD")
        self.assertEqual(bench["aperture_value"], 10.0)
        self.assertEqual(bench["primary_wave_nm"], 532.0)
        self.assertEqual(bench["object_distance_mm"], 75.0)
        self.assertEqual(bench["field_type"], "object_height")
        self.assertEqual(len(bench["fields"]), 2)
        self.assertEqual(bench["apodization"], {"type": "gaussian", "factor": 1.5})
        self.assertEqual(bench["chamber"]["wall"]["material"], "SILICA")
        self.assertEqual(bench["chamber"]["depth_in_medium_mm"], 15.0)
        el0 = bench["elements"][0]
        self.assertTrue(el0["flipped"])
        self.assertEqual(el0["pose"]["ty_deg"], 1.5)
        self.assertEqual(el0["params"]["f_mm"], 50.0)

    def test_glass_aliases_and_chinese_materials(self) -> None:
        for alias in ("FUSED_SILICA", "Fused Silica", "UVFS", "QUARTZ", "熔融石英", "熔石英", "石英"):
            self.assertEqual(normalize_material(alias), "SILICA", alias)
        for alias in ("WATER", "纯水", "水", "去离子水", "PBS"):
            self.assertEqual(normalize_material(alias), "WATER", alias)
        self.assertEqual(normalize_material("甘油"), "GLYCEROL")
        self.assertEqual(normalize_material("镜油"), "IMMOIL_ISO8036")
        self.assertEqual(normalize_material("NBK7"), "N-BK7")
        self.assertEqual(normalize_material("BK7"), "BK7")  # Do not rewrite real catalog BK7
        self.assertIsNone(normalize_material("空气"))

    def test_catalog_search_part_token_does_not_fallback_to_unrelated_parts(self) -> None:
        # Built-in axicons exist in catalog; nonexistent part code must NOT fall back to them.
        self.assertEqual(self.catalog.search(query="Thorlabs XYZ-9999", category="axicon"), [])
        self.assertEqual(self.catalog.search(query="OPTICBENCH_LAB CL20650", category="axicon"), [])
        # Exact built-in part matches cleanly and ranks first.
        hits = self.catalog.search(query="OB-AX-UVFS-1D", category="axicon")
        self.assertTrue(hits and hits[0]["part_no"] == "OB-AX-UVFS-1D")
        # Descriptive multi-word query without part code still works.
        desc_hits = self.catalog.search(query="2 degree axicon", category="axicon")
        self.assertTrue(desc_hits)

    def test_build_bench_schema_exposes_complete_optical_controls(self) -> None:
        schema = next(s["function"]["parameters"] for s in get_openai_tool_schemas() if s["function"]["name"] == "build_or_modify_bench")
        src_props = schema["properties"]["source"]["properties"]
        for key in ("object_distance_mm", "field_type", "fields", "afocal_image", "telecentric", "ray_aim"):
            self.assertIn(key, src_props)
        ch_props = schema["properties"]["image_plane"]["properties"]["chamber"]["properties"]
        for key in ("mode", "air_gap_before_mm", "wall", "medium", "depth_in_medium_mm"):
            self.assertIn(key, ch_props)
        pose_props = schema["properties"]["element_updates"]["items"]["properties"]["pose"]["properties"]
        for key in ("dx_mm", "dy_mm", "tx_deg", "ty_deg", "tz_deg"):
            self.assertIn(key, pose_props)
        self.assertIn("remove_element_ids", schema["properties"])

    def test_build_bench_anti_substitution_and_dirty_state_isolation(self) -> None:
        dirty = BenchSpec(
            title="旧水皿",
            source=SourceSpec(
                wavelengths_um=[0.488],
                aperture_value=12.0,
                apodization_type="gaussian",
                apodization_factor=2.0,
                fields=[FieldPoint(x=0.0, y=0.0), FieldPoint(x=0.0, y=5.0)],
            ),
            elements=[_dummy_stock()],
            image_plane=ImagePlaneSpec(
                auto_focus=False,
                distance_mm=120.0,
                chamber=ChamberSpec(
                    mode="dish_liquid",
                    air_gap_before_mm=80.0,
                    wall=ChamberWallSpec(material="SILICA", thickness_mm=1.0),
                    medium="WATER",
                    depth_in_medium_mm=20.0,
                ),
            ),
        )
        ctx = AgentRunContext(spec=dirty, services=self.services)

        # 1. Missing explicit stock part must fail cleanly with outcome="not_applied" (never substitute!)
        bad = execute_optical_tool(
            "build_or_modify_bench",
            {
                "mode": "replace",
                "source": {"wavelengths_um": [0.532], "aperture_value": 10.0},
                "elements": [{"kind": "stock", "query": "XYZ-9999", "category": "achromat", "target_efl_mm": 100}],
            },
            ctx,
        )
        self.assertFalse(bad["ok"])
        self.assertEqual(bad.get("outcome"), "not_applied")
        self.assertEqual(ctx.spec.title, "旧水皿")

        # 2. object_distance_mm=0 fails cleanly with guidance instead of crashing uncaught
        zero_obj = execute_optical_tool(
            "build_or_modify_bench",
            {
                "mode": "replace",
                "source": {"wavelengths_um": [0.6328], "aperture_value": 4.0, "object_distance_mm": 0},
                "elements": [{"kind": "paraxial_lens", "f_mm": 100.0}],
            },
            ctx,
        )
        self.assertFalse(zero_obj["ok"])
        self.assertEqual(zero_obj.get("outcome"), "not_applied")
        self.assertIn("inf", zero_obj["error"])

        # 3. Full replace with nested params + wavelengths_nm + object_distance_mm='infinity' wipes dirty chamber & apodization
        ok = execute_optical_tool(
            "build_or_modify_bench",
            {
                "mode": "replace",
                "title": "纯净缩束",
                "source": {
                    "wavelengths_nm": [632.8],
                    "aperture_value": 4.0,
                    "object_distance_mm": "infinity",
                    "afocal_image": True,
                },
                "elements": [
                    {"kind": "paraxial_lens", "params": {"f_mm": 100.0}, "spacing_before_mm": 0.0},
                    {"kind": "paraxial_lens", "params": {"f_mm": 50.0}, "spacing_before_mm": 150.0},
                ],
            },
            ctx,
        )
        self.assertTrue(ok["ok"], ok)
        self.assertEqual(ctx.spec.source.wavelengths_um, [0.6328])
        self.assertEqual(ctx.spec.source.object_distance_mm, "inf")
        self.assertEqual(ctx.spec.source.apodization_type, "uniform")
        self.assertEqual(ctx.spec.source.apodization_factor, 0.0)
        self.assertTrue(ctx.spec.source.afocal_image)
        self.assertEqual(ctx.spec.image_plane.chamber.mode, "air")
        self.assertEqual(ctx.spec.elements[1].params["f_mm"], 50.0)

    def test_build_bench_pose_aliases_chamber_materials_and_strict_modify(self) -> None:
        spec = BenchSpec(
            title="微调测试",
            source=SourceSpec(wavelengths_um=[0.532], object_distance_mm=75.0, fields=[FieldPoint(y=0.0), FieldPoint(y=1.0)]),
            elements=[
                _dummy_stock("el_1"),
                ElementSpec(id="el_2", name="L2", kind="paraxial_lens", spacing_before_mm=40.0, params={"f_mm": 100.0}),
            ],
        )
        ctx = AgentRunContext(spec=spec, services=self.services)

        # Unknown pose key rejected
        bad_pose = execute_optical_tool(
            "build_or_modify_bench",
            {"mode": "modify", "element_updates": [{"index": 1, "pose": {"tilty": 1.5}}]},
            ctx,
        )
        self.assertFalse(bad_pose["ok"])
        self.assertEqual(bad_pose.get("outcome"), "not_applied")

        # Invalid element_id rejected
        bad_id = execute_optical_tool(
            "build_or_modify_bench",
            {"mode": "modify", "element_updates": [{"element_id": "el_missing", "flipped": True}]},
            ctx,
        )
        self.assertFalse(bad_id["ok"])

        # Editing params on fixed-surface stock element rejected
        bad_params = execute_optical_tool(
            "build_or_modify_bench",
            {"mode": "modify", "element_updates": [{"element_id": "el_1", "params": {"f_mm": 80.0}}]},
            ctx,
        )
        self.assertFalse(bad_params["ok"])

        # Pose alias + Chinese wall material + dict medium + first-element spacing warning all handled cleanly
        res = execute_optical_tool(
            "build_or_modify_bench",
            {
                "mode": "modify",
                "element_updates": [
                    {"index": 0, "spacing_before_mm": 74.3},
                    {"index": 1, "pose": {"tilt_y_deg": 1.5, "decenter_x_mm": 0.25}},
                ],
                "image_plane": {
                    "auto_focus": True,
                    "chamber": {
                        "mode": "dish_liquid",
                        "air_gap_before_mm": 60.0,
                        "wall": {"material": "熔融石英", "thickness_mm": 1.5},
                        "medium": {"name": "纯水", "nd": 1.333},
                        "depth_in_medium_mm": 15.0,
                    },
                },
            },
            ctx,
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(ctx.spec.elements[1].pose.ty_deg, 1.5)
        self.assertEqual(ctx.spec.elements[1].pose.dx_mm, 0.25)
        self.assertEqual(ctx.spec.image_plane.chamber.wall.material, "SILICA")
        self.assertEqual(ctx.spec.image_plane.chamber.medium, "WATER")
        warnings_text = " ".join(res["warnings"])
        self.assertIn("object_distance_mm", warnings_text)
        self.assertIn("object_height", warnings_text)
        self.assertIn("auto_focus", warnings_text)

        # remove_element_ids works cleanly
        rm = execute_optical_tool(
            "build_or_modify_bench",
            {"mode": "modify", "remove_element_ids": ["el_2"]},
            ctx,
        )
        self.assertTrue(rm["ok"])
        self.assertEqual([e.id for e in ctx.spec.elements], ["el_1"])

    def test_run_lensbench_analyze_and_compare_return_rich_optical_diagnostics(self) -> None:
        spec = BenchSpec(
            title="有限共轭",
            source=SourceSpec(
                wavelengths_um=[0.532],
                object_distance_mm=75.0,
                field_type="object_height",
                fields=[FieldPoint(y=0.0), FieldPoint(y=1.0)],
            ),
            elements=[_dummy_stock("el_1")],
            image_plane=ImagePlaneSpec(auto_focus=True),
        )
        ctx = AgentRunContext(spec=spec, services=self.services)
        self.sim.analyze_single.return_value = {
            "effective_auto_focus": True,
            "has_coordbreak": False,
            "paraxial": {
                "data": {
                    "EFFL": 50.12,
                    "BFL": 43.39,
                    "TOTR": 146.03,
                    "FNO": 5.01,
                    "EPD": 10.0,
                    "EXPD": 10.02,
                    "PMAG": -2.0056,
                }
            },
            "spot": {
                "data": {
                    "units": "um",
                    "fields": [{"x": 0.0, "y": 0.0}, {"x": 0.0, "y": 1.0}],
                    "poly_rms": [52.24, 56.09],
                    "poly_geo": [88.59, 124.89],
                }
            },
            "psf": {"data": {"strehl": 0.42}},
            "metric_results": [],
            "warnings": [],
        }
        out = execute_optical_tool("run_lensbench_analyze", {"include_plots": False}, ctx)
        self.assertTrue(out["ok"])
        self.assertAlmostEqual(out["pmag"], -2.0056, places=4)
        self.assertAlmostEqual(out["expd_mm"], 10.02, places=3)
        # Stock element axial thickness = 4.0 + 2.0 = 6.0 -> solved_image_distance = 146.03 - 6.0 = 140.03
        self.assertAlmostEqual(out["solved_image_distance_mm"], 140.03, places=3)
        self.assertEqual(len(out["per_field_spot"]), 2)
        self.assertAlmostEqual(out["per_field_spot"][1]["rms"], 56.09, places=2)
        self.assertEqual(out["spot_units"], "µm")

        self.sim.compare_air_vs_chamber.return_value = {
            "reference_surface_changed": True,
            "effective_auto_focus": {"air": False, "chamber": False},
            "axial_focus_shift_mm": None,
            "detector_displacement_mm": 26.5,
            "comparison_notes": ["非共轴系统不报告轴向焦移"],
            "air": {"summary": {"rms_spot_um": 92.0}},
            "chamber": {"summary": {"rms_spot_um": 1250.0}},
            "delta_chamber_minus_air": {"rms_spot_um": 1158.0},
        }
        cmp_out = execute_optical_tool("compare_air_vs_chamber", {}, ctx)
        self.assertTrue(cmp_out["ok"])
        self.assertTrue(cmp_out["reference_surface_changed"])
        self.assertEqual(cmp_out["effective_auto_focus"], {"air": False, "chamber": False})
        self.assertEqual(cmp_out["detector_displacement_mm"], 26.5)
        self.assertTrue(cmp_out["comparison_notes"])

    def test_run_parameter_sweep_blocks_first_element_spacing_and_returns_extrema(self) -> None:
        spec = BenchSpec(
            elements=[
                ElementSpec(id="el_1", name="L1", kind="paraxial_lens", spacing_before_mm=0.0, params={"f_mm": 100.0}),
                ElementSpec(id="el_2", name="L2", kind="paraxial_lens", spacing_before_mm=150.0, params={"f_mm": 50.0}),
            ],
        )
        ctx = AgentRunContext(spec=spec, services=self.services)

        # Sweeping first element's spacing_before_mm is rejected before job submission
        blocked = execute_optical_tool(
            "run_parameter_sweep",
            {"target": "element", "element_id": "el_1", "param": "spacing_before_mm", "start": 60, "stop": 90, "steps": 5},
            ctx,
        )
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["outcome"], "not_applied")
        self.assertIn("object_distance_mm", blocked["error"])
        self.sim.submit_sweep.assert_not_called()

        # Unknown sweep metric rejected preflight with valid_metrics list
        bad_m = execute_optical_tool(
            "run_parameter_sweep",
            {"target": "image_plane", "param": "distance_mm", "start": 100, "stop": 150, "steps": 5, "metrics": ["pmag"]},
            ctx,
        )
        self.assertFalse(bad_m["ok"])
        self.assertEqual(bad_m["outcome"], "not_applied")
        self.assertIn("rms_spot_um", bad_m["valid_metrics"])
        self.sim.submit_sweep.assert_not_called()

        # Sweeping image_plane.distance_mm returns axis_values + min_at/max_at + values
        self.sim.submit_sweep.return_value = {"job_id": "sw_1"}
        self.sim.get_job.return_value = {
            "status": "done",
            "engine_used": "lensbench",
            "result": {
                "engine_used": "lensbench",
                "ok_points": 5,
                "nominal_x": 140.0,
                "x": [136.0, 138.0, 140.0, 142.0, 144.0],
                "metrics": {"rms_spot_um": [120.0, 70.0, 42.5, 68.0, 115.0]},
            },
        }
        sw = execute_optical_tool(
            "run_parameter_sweep",
            {"target": "image_plane", "param": "distance_mm", "start": 136, "stop": 144, "steps": 5, "metrics": ["rms_spot_um"]},
            ctx,
        )
        self.assertTrue(sw["ok"])
        self.assertEqual(sw["axis_values"], [136.0, 138.0, 140.0, 142.0, 144.0])
        self.assertEqual(sw["metric_stats"]["rms_spot_um"]["min"], 42.5)
        self.assertEqual(sw["metric_stats"]["rms_spot_um"]["min_at"], 140.0)
        self.assertEqual(sw["metric_stats"]["rms_spot_um"]["max_at"], 136.0)
        self.assertEqual(len(sw["metric_stats"]["rms_spot_um"]["values"]), 5)

    def test_fast_rail_and_optical_broker_afocal_and_finite_conjugate(self) -> None:
        # 1. Keplerian 2x beam reducer: f1=100, d=150, f2=50, EPD=4
        afocal_spec = BenchSpec(
            source=SourceSpec(
                wavelengths_um=[0.6328],
                aperture_value=4.0,
                afocal_image=True,
                fields=[FieldPoint(y=0.0), FieldPoint(y=1.0)],
            ),
            elements=[
                ElementSpec(id="l1", name="L1", kind="paraxial_lens", spacing_before_mm=0.0, params={"f_mm": 100.0, "diameter_mm": 25.4}),
                ElementSpec(id="l2", name="L2", kind="paraxial_lens", spacing_before_mm=150.0, params={"f_mm": 50.0, "diameter_mm": 25.4}),
            ],
            image_plane=ImagePlaneSpec(auto_focus=False, distance_mm=100.0),
        )
        d0 = fast_trace_bench(afocal_spec, num_rays=7, field_index=0)["diagnostics"]
        self.assertAlmostEqual(d0["exit_beam_dia_mm"], 2.0, places=4)
        self.assertAlmostEqual(d0["image_beam_dia_mm"], 2.0, places=4)
        self.assertLess(d0["exit_divergence_mrad"], 1e-4)
        self.assertTrue(d0["is_collimated"])

        d1 = fast_trace_bench(afocal_spec, num_rays=7, field_index=1)["diagnostics"]
        self.assertAlmostEqual(d1["angular_magnification"], -2.0, delta=0.02)

        # 2. Finite conjugate 2x magnifier: f=50, s_o=75, s_i=150, object_height=1mm
        mag_spec = BenchSpec(
            source=SourceSpec(
                wavelengths_um=[0.532],
                aperture_value=10.0,
                object_distance_mm=75.0,
                field_type="object_height",
                fields=[FieldPoint(y=0.0), FieldPoint(y=1.0)],
            ),
            elements=[
                ElementSpec(id="l1", name="L1", kind="paraxial_lens", spacing_before_mm=0.0, params={"f_mm": 50.0, "diameter_mm": 25.4}),
            ],
            image_plane=ImagePlaneSpec(auto_focus=False, distance_mm=150.0),
        )
        dm = fast_trace_bench(mag_spec, num_rays=7, field_index=1)["diagnostics"]
        self.assertAlmostEqual(dm["chief_ray_image_y_mm"], -2.0, places=4)
        self.assertAlmostEqual(dm["real_magnification"], -2.0, places=4)

        # 3. OpticalBroker supports no-arg trace_fast(), object_distance_mm, field_index & override_example
        out = run_optical_codeact(
            """
ps = get_parameter_space()
r0 = trace_fast()
r1 = trace_fast({"object_distance_mm": 75.0, "image_distance_mm": 150.0, "field_index": 1})
RESULT = {"has_ex": "override_example" in ps, "obj": ps["object_distance_mm"], "r0_wd": r0["working_distance_mm"], "mag": r1["real_magnification"]}
""",
            mag_spec,
        )
        self.assertTrue(out["ok"], out.get("stderr"))
        self.assertTrue(out["result"]["has_ex"])
        self.assertEqual(out["result"]["obj"], 75.0)
        self.assertAlmostEqual(out["result"]["r0_wd"], 150.0, places=3)
        self.assertAlmostEqual(out["result"]["mag"], -2.0, places=3)

    def test_spool_read_error_message_includes_valid_bounds(self) -> None:
        spool = ToolSpool(self.root / "spool")
        sid = spool.save("hello world")
        with self.assertRaisesRegex(ValueError, r"1<=limit<=4000"):
            spool.read(sid, offset=0, limit=4500)

    def test_fast_rail_catalog_glass_dispersion_and_aliases(self) -> None:
        from opticbench.fast_rail import glass_refractive_index

        # Compiler aliases unlock Corning C79-80, ACRYLIC, AL2O3
        self.assertEqual(normalize_material("C79-80"), "SILICA")
        self.assertEqual(normalize_material("ACRYLIC"), "PMMA")
        self.assertEqual(normalize_material("AL2O3"), "SAPPHIRE")

        # Previously missing catalog glasses no longer fall back to 1.5168
        n_sf10, approx_sf10 = glass_refractive_index("SF10", 0.5875618)
        self.assertAlmostEqual(n_sf10, 1.72825, places=4)
        self.assertFalse(approx_sf10)

        n_sf6ht, _ = glass_refractive_index("N-SF6HT", 0.5875618)
        self.assertAlmostEqual(n_sf6ht, 1.80518, delta=0.001)

        n_ge, approx_ge = glass_refractive_index("GERMANIUM", 10.6)
        self.assertAlmostEqual(n_ge, 4.003, delta=0.01)
        self.assertFalse(approx_ge)

        n_sap, approx_sap = glass_refractive_index("SAPPHIRE", 0.5875618)
        self.assertAlmostEqual(n_sap, 1.7682, delta=0.001)
        self.assertFalse(approx_sap)

        # AC254-050-A (N-BAF10 / SF10) fast_rail BFL must be ~43.3 mm, not 29.1 mm!
        ac50 = BenchSpec(
            source=SourceSpec(wavelengths_um=[0.532], aperture_value=8.0),
            elements=[
                ElementSpec(
                    id="ac50", name="AC254-050-A", kind="stock_zmf", spacing_before_mm=0.0,
                    surfaces=[
                        {"surf_type": "standard", "radius_mm": 33.34, "semi_dia_mm": 12.7, "thickness_after_mm": 9.0, "glass_after": "N-BAF10"},
                        {"surf_type": "standard", "radius_mm": -22.28, "semi_dia_mm": 12.7, "thickness_after_mm": 2.5, "glass_after": "SF10"},
                        {"surf_type": "standard", "radius_mm": -291.07, "semi_dia_mm": 12.7},
                    ],
                )
            ],
        )
        diag = fast_trace_bench(ac50)["diagnostics"]
        self.assertAlmostEqual(diag["best_focus_wd_mm"], 43.35, delta=0.5)

    def test_catalog_search_excludes_bandwidth_and_glass_from_part_tokens(self) -> None:
        from opticbench.zmf_parser import ParsedLensRecord

        self.catalog.upsert_records([
            ParsedLensRecord(
                vendor="THORLABS",
                part_no="AC254-050-A",
                name="THORLABS AC254-050-A Achromat f=50mm",
                category="achromat",
                shape="doublet",
                num_elements=2,
                efl_mm=50.17,
                bfl_mm=43.22,
                diameter_mm=25.4,
                center_thickness_mm=11.5,
                primary_glass="N-BAF10",
                glasses=["N-BAF10", "SF10"],
                catalogs=["SCHOTT"],
                ref_wavelength_um=0.5876,
                wavelengths_um=[0.486, 0.5876, 0.656],
                surfaces=[
                    SurfaceSegment(radius_mm=33.34, semi_dia_mm=12.7, thickness_after_mm=9.0, glass_after="N-BAF10"),
                    SurfaceSegment(radius_mm=-22.28, semi_dia_mm=12.7, thickness_after_mm=2.5, glass_after="SF10"),
                    SurfaceSegment(radius_mm=-291.07, semi_dia_mm=12.7),
                ],
                supported=True,
                unsupported_reason="",
                fidelity="exact_vendor",
                source_file="test.zmf",
                source_sha256="deadbeef",
            )
        ])
        # Descriptive query with bandwidth '400-700nm' and 'N-BK7' should still return matching category lenses
        hits = self.catalog.search(query='achromat 400-700nm visible f=50 Ø1"', category="achromat", limit=5)
        self.assertGreaterEqual(len(hits), 1)
        # Explicit nonexistent part number must still return 0
        self.assertEqual(self.catalog.search(query="Thorlabs XYZ-9999", category="achromat", limit=5), [])

    def test_chromatic_ai_tool_view_extracts_series_and_endpoints(self) -> None:
        from unittest.mock import patch

        ctx = self._ctx()
        ctx.spec.source.wavelengths_um = [0.488, 0.633]
        fake_cres = {
            "spec_sha256": "abc",
            "field_idx": 0,
            "waves_nm": [488.0, 560.5, 633.0],
            "ref_nm": 488.0,
            "dl_dof_um": 46.6,
            "series": {
                "axial_focal_shift_um": [0.0, 350.0, 670.0],
                "bfl_mm": [45.8, 46.15, 46.47],
            },
            "metric_notes": {},
            "summary": {
                "metric_stats": {
                    "axial_focal_shift_um": {"min": 0.0, "min_nm": 488.0, "max": 670.0, "max_nm": 633.0, "pv_range": 670.0, "at_ref": 0.0, "at_ref_nm": 488.0},
                    "bfl_mm": {"min": 45.8, "min_nm": 488.0, "max": 46.47, "max_nm": 633.0, "pv_range": 0.67, "at_ref": 45.8, "at_ref_nm": 488.0},
                }
            },
            "seidel_summary": {"LCA_mm": -0.66},
        }
        with patch("opticbench.ai_tools.run_chromatic_analysis", return_value=fake_cres):
            res = execute_optical_tool("run_chromatic_analysis", {"wmin_nm": 488, "wmax_nm": 633, "step_nm": 72.5}, ctx)
        self.assertTrue(res["ok"])
        self.assertEqual(res["num_waves"], 3)
        self.assertEqual(res["metric_summaries"]["axial_focal_shift_um"]["delta_wmax_minus_wmin"], 670.0)
        self.assertEqual(res["metric_summaries"]["bfl_mm"]["at_source_waves"]["633nm"], 46.47)
        self.assertEqual(res["seidel_summary"]["LCA_mm"], -0.66)

    def test_chamber_mode_blocks_distance_mm_sweep_and_surfaces_depth_controls(self) -> None:
        ctx = self._ctx()
        ctx.spec.image_plane = ImagePlaneSpec(
            distance_mm=40.0,
            auto_focus=True,
            chamber=ChamberSpec(mode="dish_liquid", air_gap_before_mm=25.0, depth_in_medium_mm=20.0),
        )
        # 1. Modifying image_plane.distance_mm in dish_liquid mode warns clearly
        mod = execute_optical_tool(
            "build_or_modify_bench",
            {"mode": "modify", "image_plane": {"auto_focus": False, "distance_mm": 49.6}},
            ctx,
        )
        self.assertTrue(mod["ok"])
        self.assertTrue(any("depth_in_medium_mm" in w for w in mod["warnings"]))

        # 2. Sweeping image_plane.distance_mm in dish_liquid mode is rejected before submitting
        sw = execute_optical_tool(
            "run_parameter_sweep",
            {"target": "image_plane", "param": "distance_mm", "start": 48.0, "stop": 52.0, "steps": 5},
            ctx,
        )
        self.assertFalse(sw["ok"])
        self.assertEqual(sw["outcome"], "not_applied")
        self.assertIn("depth_in_medium_mm", sw["error"])

        # 3. run_lensbench_analyze exposes solved_depth_in_medium_mm and image_plane_control_param
        ctx.spec.image_plane.auto_focus = True
        ctx.services.sim_service.analyze_single.return_value = {
            "effective_auto_focus": True,
            "has_coordbreak": False,
            "paraxial": {"data": {"EFFL": 50.1, "BFL": 23.6, "TOTR": 58.6}},
            "spot": {"data": {"poly_rms": [0.86], "poly_geo": [1.5]}},
            "metric_results": [],
            "warnings": [],
        }
        an = execute_optical_tool("run_lensbench_analyze", {"include_plots": False}, ctx)
        self.assertEqual(an["image_plane_control_param"], "chamber.depth_in_medium_mm")
        self.assertAlmostEqual(an["solved_depth_in_medium_mm"], 23.6, places=4)
        self.assertAlmostEqual(an["solved_wd_from_last_lens_mm"], 49.6, places=4)

    def test_scheme_compare_recovers_cached_analysis_and_detects_wave_overlays(self) -> None:
        from opticbench.zemax_service import _compute_spec_sha256

        ctx = self._ctx()
        ctx.services.zemax_service.enabled = False
        orig_spec = ctx.spec.model_copy(deep=True)
        orig_sha = _compute_spec_sha256(orig_spec)

        ctx.services.sim_service.analyze_single.return_value = {
            "effective_auto_focus": True,
            "has_coordbreak": False,
            "paraxial": {"data": {"EFFL": 50.0, "BFL": 46.0, "TOTR": 50.0}},
            "spot": {"data": {"poly_rms": [4.2], "poly_geo": [8.1]}},
            "focal_shift": {"data": {"max_range_um": 120.0}},
            "metric_results": [],
            "warnings": [],
        }
        execute_optical_tool("run_lensbench_analyze", {"include_plots": False}, ctx)
        # Temporarily flip then restore original spec
        flipped_spec = orig_spec.model_copy(deep=True)
        flipped_spec.elements[0].flipped = True
        ctx.replace_spec(flipped_spec)
        ctx.replace_spec(orig_spec)
        self.assertIsNone(ctx.last_analysis)
        self.assertIsNotNone(ctx.recall_result("analysis_cache", orig_sha))

        # Saving restored spec recovers cached analysis & chromatic_shift_pv_um; Zemax disabled -> no Zemax hint
        s1 = execute_optical_tool("manage_scheme_comparison", {"action": "save", "name": "A"}, ctx)
        self.assertTrue(s1["attached_data"]["analysis"])
        self.assertNotIn("wave_missing_hint", s1)
        self.assertEqual(s1["snapshot"]["summary"]["analysis"]["chromatic_shift_pv_um"], 120.0)

        s2 = execute_optical_tool("manage_scheme_comparison", {"action": "save", "name": "B"}, ctx)
        cmp_res = execute_optical_tool("manage_scheme_comparison", {"action": "compare", "id_a": "A", "id_b": "B"}, ctx)
        self.assertFalse(cmp_res["plots_ready"])
        self.assertIn("chromatic_shift_pv_um", cmp_res["selected_metric_ids"])
        self.assertNotIn("zemax_run_huygens_psf", cmp_res.get("missing_plots_hint", ""))

        # With wave data present, has_wave_profiles and plots_ready must BOTH be True (regression for key mismatch)
        ctx.last_huygens = {
            "spec_sha256": orig_sha,
            "best_plane_index": 0,
            "axial_summary": {"best_plane_index": 0, "axial_working_distance_mm": [45.0, 46.0], "axial_center_irradiance": [0.5, 1.0]},
            "planes": [{"profile": {"radial_r_um": [0.0, 5.0], "radial_profile_norm": [1.0, 0.2], "encircled_energy_r_um": [0.0, 5.0], "encircled_energy_frac": [0.0, 0.8]}}],
        }
        sw = execute_optical_tool("manage_scheme_comparison", {"action": "save", "name": "W"}, ctx)
        self.assertTrue(sw["has_wave_profiles"])
        cmp_w = execute_optical_tool("manage_scheme_comparison", {"action": "compare", "id_a": "W", "id_b": "W"}, ctx)
        self.assertTrue(cmp_w["plots_ready"])

    def test_research_contract_lensbench_pupil_cap_and_spool_failure_priority(self) -> None:
        from opticbench.harness.context_builder import summarize_tool_payload_on_write
        from opticbench.harness.loop import _summarize_tool_result
        from opticbench.research.validation import Contract

        # 1. LensBench backend must reject pupil=128 at contract start (validate needs 2*pupil <= 128)
        base_contract = dict(
            question="defocus study",
            hypothesis="fwhm minimizes near paraxial focus",
            controls="fixed 532nm EPD=6mm",
            scope="beam_psf",
            backend="lensbench",
            axis={"target": "image_plane", "param": "distance_mm", "start": 46.5, "stop": 48.0, "steps": 5},
            metric="fwhm_x",
            unit="um",
            atol=0.5,
            rtol=0.05,
            max_edge=0.1,
            pixels=64,
            pupil=128,
            pitch_um=2.0,
            z_mm=[0.0],
            reference="fwhm_x",
        )
        with self.assertRaisesRegex(ValueError, r"pupil 上限为 64"):
            Contract.model_validate(base_contract)
        base_contract["pupil"] = 64
        self.assertEqual(Contract.model_validate(base_contract).pupil, 64)

        # 2. Spooled validate failure keeps failures, check_summary, diagnostics_blocking visible!
        spool = ToolSpool(self.root / "spool_r")
        big_fail = {
            "ok": False,
            "phase": "inconclusive",
            "failures": ["window: 窗口边缘能量超过约定", "boundary_base: boundary_energy_fraction"],
            "check_summary": [{"value": 48.0, "tags": {"base": {"metric": 95.0, "edge": 0.14}}}],
            "diagnostics_blocking": [{"tag": "boundary_base", "value": 48.0, "blocking_codes": ["boundary_energy_fraction"], "r90_um": 180.0}],
            "checks": [{"base": {"blob": "x" * 5000}}],
        }
        summarized = json.loads(summarize_tool_payload_on_write("research_protocol", json.dumps(big_fail, ensure_ascii=False), spool))
        self.assertTrue(summarized["_spooled"])
        self.assertEqual(summarized["failures"], big_fail["failures"])
        self.assertEqual(summarized["check_summary"], big_fail["check_summary"])
        self.assertEqual(summarized["diagnostics_blocking"], big_fail["diagnostics_blocking"])

        # 3. _summarize_tool_result reports failures and critic rejections instead of "未知错误"
        brief = _summarize_tool_result("research_protocol", {"ok": False, "failures": ["window: edge high"]})
        self.assertIn("window: edge high", brief)
        self.assertNotIn("未知错误", brief)
        critic_brief = _summarize_tool_result("research_protocol", {"ok": False, "unresolved_objections": "REJECT: insufficient contrast"})
        self.assertIn("REJECT: insufficient contrast", critic_brief)

        # 4. Spooled 12-point measurements & datasets stay compactly visible without read_spool
        batch_payload = {
            "ok": True,
            "measurements": [
                {"dataset_id": f"ds_{i}", "value": 46.0 + i * 0.05, "metric": 5.0 + i * 0.1, "edge": 0.01, "diagnostics": "x" * 400}
                for i in range(12)
            ],
        }
        batch_sum = json.loads(summarize_tool_payload_on_write("run_python_calc", json.dumps(batch_payload), spool))
        self.assertTrue(batch_sum["_spooled"])
        self.assertEqual(len(batch_sum["measurements"]), 12)
        self.assertEqual(batch_sum["measurements"][-1]["dataset_id"], "ds_11")

    def test_custom_metric_lb_calc_rejects_unsupported_bfl_with_hint(self) -> None:
        from opticbench.metrics.base import CustomMetricRecipe
        from opticbench.metrics.custom_store import validate_recipe_safety

        with self.assertRaisesRegex(ValueError, r"bfl_mm"):
            validate_recipe_safety(
                CustomMetricRecipe(id="my_bfl", name="BFL", source_kind="lb_calc", expression="BFL()"),
                set(),
            )


if __name__ == "__main__":
    unittest.main()
