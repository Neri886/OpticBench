"""Offline exact-ray and live-diagnostic checks; no engine or application data."""

from __future__ import annotations

import json
import math
import unittest
from statistics import median

from opticbench.compiler import compile_bench, compile_bench_to_zmx
from opticbench.fast_rail import fast_trace_bench, glass_refractive_index
from opticbench.models import BenchSpec, ElementSpec, FastRailRequest, FieldPoint, ImagePlaneSpec, SourceSpec


def element(kind: str, gap: float = 0, semi: float = 25, **params: float) -> ElementSpec:
    return ElementSpec(id=kind, name=kind, kind=kind, spacing_before_mm=gap, clear_semi_dia_mm=semi, params=params)


def bench(*elements: ElementSpec, **image: object) -> BenchSpec:
    return BenchSpec(source=SourceSpec(aperture_value=6), elements=list(elements),
                     image_plane=ImagePlaneSpec.model_validate({"distance_mm": 100, "auto_focus": False, **image}))


class FastRailTest(unittest.TestCase):
    def test_convex_lens_matches_exact_marginal_and_paraxial_thick_lens(self) -> None:
        lens = ElementSpec(kind="stock_zmf", id="stock", name="Stock", spacing_before_mm=0, surfaces=[
            {"radius_mm": 50, "thickness_after_mm": 4, "glass_after": "N-BK7"}, {},
        ])
        result = fast_trace_bench(bench(lens))
        n = glass_refractive_index("N-BK7", .532)[0]
        d = result["diagnostics"]
        self.assertAlmostEqual(d["paraxial_wd_mm"], 50/(n-1)-4/n, places=5)

        incidence = math.asin(3/50)
        in_glass = incidence - math.asin(math.sin(incidence)/n)
        sag = 50*(1-math.cos(incidence))
        height = 3 - (4-sag)*math.tan(in_glass)
        out_glass = math.asin(n*math.sin(in_glass))
        self.assertAlmostEqual(d["marginal_wd_mm"], height/math.tan(out_glass), places=9)

    def test_axicon_and_4f_preserve_bessel_span_with_live_latency(self) -> None:
        ax = element("axicon", semi=3, base_angle_deg=2, thickness_mm=5)
        l1 = element("paraxial_lens", 192, f_mm=100)
        l2 = element("paraxial_lens", 200, f_mm=100).model_copy(update={"id": "relay2"})
        spec = bench(ax, l1, l2)
        results = [fast_trace_bench(spec)["diagnostics"] for _ in range(100)]
        initial, relay = results[0]["initial_bessel"], results[0]["relayed_bessel"]
        self.assertGreater(initial["length_mm"], 100)
        self.assertTrue(relay["converging"])
        self.assertAlmostEqual(relay["span_mm"], initial["length_mm"], places=7)
        self.assertAlmostEqual(relay["z_end_mm"]-initial["z_end_mm"], 400, places=7)
        self.assertLess(median(d["elapsed_ms"] for d in results), 20)

    def test_ring_and_refocused_span(self) -> None:
        spec = bench(element("axicon", semi=3, base_angle_deg=2, thickness_mm=5),
                     element("formula_approx", 260, f_mm=50, diameter_mm=20))
        result = fast_trace_bench(spec, 9)
        d = result["diagnostics"]
        ring, relay = d["ring_zone"], d["relayed_bessel"]
        self.assertTrue(ring["is_ring_at_next_element"])
        self.assertGreater(ring["ring_outer_r_mm"], ring["ring_inner_r_mm"])
        self.assertGreater(ring["ring_inner_r_mm"], 0)
        self.assertTrue(relay["converging"])
        self.assertGreater(relay["span_mm"], 0)
        json.dumps(result, allow_nan=False)

    def test_mirror_stop_and_chamber(self) -> None:
        result = fast_trace_bench(bench(element("mirror", radius_mm=-100)))
        self.assertAlmostEqual(result["diagnostics"]["paraxial_wd_mm"], 50, places=5)
        self.assertLess(result["image_plane"]["z_mm"], 0)
        result = fast_trace_bench(bench(element("stop", semi=1)), 5)
        self.assertEqual(result["diagnostics"]["vignetted_count"], 4)
        spec = bench(element("paraxial_lens", f_mm=60), chamber={
            "mode": "dish_liquid", "air_gap_before_mm": 20, "wall": {"thickness_mm": 2}, "depth_in_medium_mm": 36,
        })
        result = fast_trace_bench(spec)
        nw = glass_refractive_index("WATER", .532)[0]
        ng = glass_refractive_index("SILICA", .532)[0]
        self.assertAlmostEqual(result["diagnostics"]["paraxial_wd_mm"], 22 + nw*(60-20-2/ng), places=6)
        self.assertEqual(result["image_plane"]["z_mm"], 58)
        spec.elements[0].params["f_mm"] = 12
        self.assertAlmostEqual(fast_trace_bench(spec)["diagnostics"]["best_focus_wd_mm"], 12)

    def test_axicon_flip_tip_and_tir(self) -> None:
        ax = element("axicon", semi=3, base_angle_deg=2, thickness_mm=5)
        before = fast_trace_bench(bench(ax))
        ax.flipped = True
        result = fast_trace_bench(bench(ax))
        self.assertGreater(result["diagnostics"]["initial_bessel"]["length_mm"], 0)
        self.assertNotEqual(result["rays"][-1]["z"], before["rays"][-1]["z"])
        self.assertFalse(result["rays"][3]["vignetted"])
        ax.flipped = False
        ax.params["base_angle_deg"] = 50
        result = fast_trace_bench(bench(ax))
        self.assertEqual(result["rays"][-1]["reason"], "tir")
        self.assertFalse(result["rays"][3]["vignetted"])

    def test_flipped_axicon_uses_virtual_near_axis_crossing(self) -> None:
        ax = element("axicon", semi=3, base_angle_deg=2, thickness_mm=5)
        ax.flipped = True
        for count in (5, 7, 9):
            with self.subTest(num_rays=count):
                d = fast_trace_bench(bench(ax), num_rays=count)["diagnostics"]
                initial, relayed = d["initial_bessel"], d["relayed_bessel"]
                self.assertAlmostEqual(initial["length_mm"], 186.56, delta=.25)
                self.assertAlmostEqual(relayed["span_mm"], 186.56, delta=.25)
                self.assertLess(relayed["start_wd_mm"], 0)
                self.assertGreater(relayed["start_wd_mm"], -5)
                self.assertAlmostEqual(initial["z_start_mm"], relayed["z_start_mm"])
                if count != 5:
                    self.assertAlmostEqual(relayed["start_wd_mm"], d["paraxial_wd_mm"])
        l1 = element("paraxial_lens", 192, f_mm=100)
        l2 = element("paraxial_lens", 200, f_mm=100).model_copy(update={"id": "relay2"})
        d = fast_trace_bench(bench(ax, l1, l2))["diagnostics"]
        self.assertAlmostEqual(d["relayed_bessel"]["span_mm"], 186.56, delta=.25)
        self.assertAlmostEqual(d["relayed_bessel"]["z_start_mm"]-d["initial_bessel"]["z_start_mm"], 400)

    def test_positive_mirror_radius_keeps_lab_sag_on_return_path(self) -> None:
        flat = element("mirror")
        curved = element("mirror", 60, radius_mm=100).model_copy(update={"id": "curved"})
        result = fast_trace_bench(bench(flat, curved))
        mirror = result["elements"][1]
        self.assertEqual(mirror["z_start_mm"], -60)
        self.assertGreater(mirror["surfaces"][0]["z"][0], -60)
        d = result["diagnostics"]
        self.assertAlmostEqual(d["paraxial_wd_mm"], 50, places=6)
        self.assertAlmostEqual(d["paraxial_focus_z_mm"], -10, places=6)
        self.assertTrue(49 < d["best_focus_wd_mm"] < 50)

    def test_direct_immersion_preserves_mirror_and_signed_depth(self) -> None:
        for count in (1, 2):
            mirrors = [element("mirror")]
            if count == 2:
                mirrors.append(element("mirror", 60).model_copy(update={"id": "second_mirror"}))
            for autofocus in (False, True):
                with self.subTest(mirrors=count, autofocus=autofocus):
                    spec = bench(*mirrors, auto_focus=autofocus, chamber={
                        "mode": "immersion", "medium": "WATER", "depth_in_medium_mm": 8,
                    })
                    depth = -8 if count == 1 else 8
                    compiled = compile_bench(spec)
                    lens = compiled.lens_text.splitlines()
                    mirror_i = next(i for i, line in enumerate(lens) if line.startswith(f"surf {count} "))
                    self.assertIn("T=0", lens[mirror_i].split())
                    self.assertIn("glass=MIRROR", lens[mirror_i].split())
                    self.assertIn(f"T={depth}", lens[mirror_i+1].split())
                    self.assertIn("glass=WATER", lens[mirror_i+1].split())
                    self.assertEqual(compiled.chamber_surfaces, [count+1])
                    zmx = compile_bench_to_zmx(spec)
                    mirror, water, *_ = zmx.split(f"\nSURF {count}\n")[1].split("\nSURF ")
                    self.assertIn("DISZ 0", [line.strip() for line in mirror.splitlines()])
                    self.assertIn("GLAS MIRROR", mirror)
                    self.assertIn("TYPE STANDARD", water)
                    self.assertIn("CURV 0", water)
                    self.assertIn(f"DISZ {depth}", [line.strip() for line in water.splitlines()])
                    self.assertIn("GLAS WATER", water)

    def test_finite_conjugate_translates_with_first_carriage(self) -> None:
        for gap in (0, 40):
            with self.subTest(gap=gap):
                spec = bench(element("paraxial_lens", gap, f_mm=50))
                spec.source.object_distance_mm = 150.0
                rail = fast_trace_bench(spec)
                self.assertEqual(rail["rays"][0]["z"][0], gap-150)
                self.assertAlmostEqual(rail["diagnostics"]["best_focus_z_mm"], gap+75)
                self.assertAlmostEqual(rail["diagnostics"]["paraxial_wd_mm"], 75)
                self.assertIn("surf OBJ  T=150\n", compile_bench(spec).lens_text)
                obj = compile_bench_to_zmx(spec).split("\nSURF 0\n")[1].split("\nSURF ")[0]
                self.assertIn("DISZ 150", [line.strip() for line in obj.splitlines()])

    def test_selected_field_crosses_chief_at_off_axis_focus(self) -> None:
        spec = bench(element("paraxial_lens", 20, f_mm=100))
        spec.source.fields = [FieldPoint(), FieldPoint(y=5)]
        self.assertEqual(FastRailRequest(spec=spec).field_index, 0)
        self.assertEqual(FastRailRequest(spec=spec, field_index=1).field_index, 1)
        with self.assertRaises(ValueError):
            FastRailRequest(spec=spec, field_index=-1)
        self.assertEqual(fast_trace_bench(spec)["field_index"], 0)
        for selected in (1, 99):
            with self.subTest(field_index=selected):
                result = fast_trace_bench(spec, field_index=selected)
                self.assertEqual(result["field_index"], 1)
                self.assertEqual(result["spec_sha256"], compile_bench(spec).spec_sha256)
                chief = next(ray for ray in result["rays"] if ray["py"] == 0)
                self.assertAlmostEqual(chief["y"][1], 0)
                self.assertAlmostEqual(chief["y"][-1], (chief["z"][-1]-20)*math.tan(math.radians(5)))
                for key in ("marginal", "mid", "paraxial", "best_focus"):
                    self.assertAlmostEqual(result["diagnostics"][key+"_wd_mm"], 100)
        spec.source = SourceSpec(
            object_distance_mm=150, field_type="object_height", fields=[FieldPoint(), FieldPoint(y=5)],
        )
        result = fast_trace_bench(spec, field_index=1)
        self.assertEqual(result["rays"][3]["y"][0], 5)
        self.assertAlmostEqual(result["diagnostics"]["paraxial_wd_mm"], 300)

    def test_finite_source_asphere_and_dispersion(self) -> None:
        spec = bench(element("paraxial_lens", f_mm=50))
        spec.source.object_distance_mm = 150
        result = fast_trace_bench(spec)
        self.assertAlmostEqual(result["diagnostics"]["best_focus_wd_mm"], 75)
        self.assertEqual(result["rays"][0]["z"][0], -150)
        lens = ElementSpec(kind="custom_zmx", id="asphere", name="Asphere", spacing_before_mm=0, surfaces=[
            {"surf_type": "evenasph", "asphere_coeffs": {"c2": .01, "a4": .0001},
             "glass_after": "model:1.6,50", "thickness_after_mm": 4},
            {"glass_after": "AIR"},
        ])
        result = fast_trace_bench(bench(lens))
        self.assertAlmostEqual(result["rays"][-1]["z"][1], .0981)
        self.assertEqual(result["diagnostics"]["approx_glasses"], ["model:1.6,50"])
        self.assertEqual(glass_refractive_index("model(1.6, 50)", .5875618), (1.6, True))
        self.assertEqual(glass_refractive_index("unknown", .532), (1.5168, True))
        collimated = bench(element("plate"))
        collimated.source.fields[0].y = 1
        self.assertIsNone(fast_trace_bench(collimated)["diagnostics"]["best_focus_wd_mm"])

    def test_numeric_asphere_key_and_last_element_focus_readout(self) -> None:
        ax = ElementSpec(
            kind="stock_zmf", id="ax1", name="LBTEK CL20650", spacing_before_mm=0,
            surfaces=[
                {"surf_type": "standard", "thickness_after_mm": 6.111, "glass_after": "F_SILICA", "semi_dia_mm": 12.7},
                {"surf_type": "oddasph", "asphere_coeffs": {"1": -0.0874886635}, "semi_dia_mm": 12.7},
            ],
        )
        l2 = element("paraxial_lens", 200, f_mm=39.5).model_copy(update={"id": "L2", "name": "Relay f=39.5"})
        d = fast_trace_bench(bench(ax, l2))["diagnostics"]
        self.assertTrue(d["has_axicon"])
        self.assertEqual(d["last_element_name"], "Relay f=39.5")
        self.assertAlmostEqual(d["last_element_z_end_mm"], 206.111, places=5)
        self.assertIsNotNone(d["best_focus_z_mm"])
        self.assertAlmostEqual(d["best_focus_z_mm"] - d["last_element_z_end_mm"], d["best_focus_wd_mm"], places=6)
        self.assertGreater(d["relayed_bessel"]["span_mm"], 1.0)

    def test_element_bypass_and_axicon_huygens_guard(self) -> None:
        from opticbench.compiler import compile_bench, compile_bench_to_zmx, materialize_active_bench
        from opticbench.fast_rail import analyze_axicon_huygens_guard

        ax = ElementSpec(
            kind="stock_zmf", id="ax1", name="LBTEK CL20650", spacing_before_mm=0,
            surfaces=[
                {"surf_type": "standard", "thickness_after_mm": 6.111, "glass_after": "F_SILICA", "semi_dia_mm": 12.7},
                {"surf_type": "oddasph", "asphere_coeffs": {"a1": -0.0874886635}, "semi_dia_mm": 12.7},
            ],
        )
        l1 = element("paraxial_lens", 50, f_mm=100).model_copy(update={"id": "L1", "name": "L1"})
        l2 = element("paraxial_lens", 150, f_mm=40).model_copy(update={"id": "L2", "name": "L2"})
        spec_all = bench(ax, l1, l2)
        spec_all.source.aperture_value = 2.0

        # Guard should detect CL20650 axicon N_lambda ~ 75.7 -> min_pupil_sampling=256 and warn on small window
        guard = analyze_axicon_huygens_guard(spec_all, pupil_sampling=64, image_sampling=128, image_delta_um=0.3)
        self.assertTrue(guard["has_axicon"])
        self.assertGreater(guard["opd_cycles"], 70.0)
        self.assertEqual(guard["min_pupil_sampling"], 256)
        self.assertTrue(guard["exceeds_256"])
        self.assertTrue(any("Nyquist" in w for w in guard["warnings"]))
        self.assertTrue(any("50 µm" in w for w in guard["warnings"]))

        # Bypassing L1 skips its optical power while preserving total axial distance (50 + 150 = 200 mm)
        spec_byp = bench(ax, l1.model_copy(update={"bypassed": True}), l2)
        active_spec, notes = materialize_active_bench(spec_byp)
        self.assertEqual([e.id for e in active_spec.elements], ["ax1", "L2"])
        self.assertAlmostEqual(active_spec.elements[1].spacing_before_mm, 200.0, places=6)
        self.assertTrue(notes)
        comp = compile_bench(spec_byp)
        self.assertTrue(any("已旁路跳过" in w for w in comp.warnings))
        zmx = compile_bench_to_zmx(spec_byp)
        self.assertEqual(zmx.count("TYPE PARAXIAL"), 1)
        rail = fast_trace_bench(spec_byp)
        self.assertTrue(rail["elements"][1]["bypassed"])
        self.assertEqual(rail["diagnostics"]["last_element_name"], "L2")
        self.assertAlmostEqual(rail["diagnostics"]["last_element_z_end_mm"], 206.111, places=5)

        # Bypassing the axicon disables axicon detection in both fast_rail and guard
        spec_no_ax = bench(ax.model_copy(update={"bypassed": True}), l1)
        self.assertFalse(fast_trace_bench(spec_no_ax)["diagnostics"]["has_axicon"])
        self.assertFalse(analyze_axicon_huygens_guard(spec_no_ax, 64, 128, 0.3)["has_axicon"])


if __name__ == "__main__":
    unittest.main()
