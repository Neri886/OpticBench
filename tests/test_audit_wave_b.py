"""Wave B regression tests: synthetic PSFs, offline ray tracing and ZMX round trips."""
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

from opticbench.compiler import (compile_bench, compile_bench_to_zmx, expand_element_surfaces,
                                 make_air_baseline_spec)
from opticbench.engine import SimulationService, apply_axis_value, read_axis_value
from opticbench.harness.codeact import OpticalCapabilityBroker
from opticbench.metrics.base import MetricContext
from opticbench.metrics.packs.bessel_pack import BesselBeamPack
from opticbench.metrics.rules import BUILTIN_METRIC_RULES
from opticbench.models import BenchSpec, SweepAxis
from opticbench.research.diagnostics import _limits
from opticbench.research.validation import check
from opticbench.zmf_parser import parse_zmx_as_system
from tests.test_fast_rail import bench, element


class WaveTests(unittest.TestCase):
    def setUp(self):
        spec = bench(element("axicon", base_angle_deg=5))
        self.ctx = MetricContext(spec, compile_bench(spec), Mock(), Path("."), psf_sampling=128)
        self.pack = BesselBeamPack()

    def plane(self, x, y, grid, z=1):
        data = dict(x_um=list(x), y_um=list(y), psf=grid.tolist())
        self.ctx.worker.run_session_batch.return_value = [dict(data=data)]
        return self.pack._eval_single_psf_plane(self.ctx, z, 1, .532, 5, "plane")[0]

    def test_native_irradiance_even_grid(self):
        x, y = [-3, -1, 1, 3], [-5, -2, 1, 4]
        grid = np.zeros((4, 4))
        grid[1:3, 1:3] = [[2, 6], [6, 14]]
        a = self.plane(x, y, grid)
        b = self.plane(x, y, grid / 10, 2)
        self.assertAlmostEqual(a["axis_irrad"], 8)
        self.assertAlmostEqual(a["window_flux"], 28 * 6)
        for k in ("axis_irrad", "window_flux"):
            self.assertAlmostEqual(a[k] / b[k], 10)
        self.assertEqual(a["core_energy_scope"], "within_window")
        self.assertAlmostEqual(a["core_energy_frac"], b["core_energy_frac"])
        args = self.ctx.worker.run_session_batch.call_args.args[2][0][1]
        self.assertEqual(args["sampling"], 128)

    def test_profile(self):
        x = np.arange(-5, 6)
        line = np.array([10, 6, 1, 2, 1, 4])[abs(x)]
        line[4], line[6] = 5, 7
        p = self.plane(x, [-1, 0, 1], np.tile(line, (3, 1)))
        self.assertAlmostEqual(p["sidelobe_ratio"], .2)
        self.assertAlmostEqual(p["fwhm_um"], 2.4)
        for line in ([1, 4, 2, 4, 1], [4] * 5):
            self.assertIsNone(self.plane(range(-2, 3), [-1, 0, 1], np.tile(line, (3, 1)))["fwhm_um"])

    def scan(self, samples):
        key = "bessel_wave_eff_len_mm"
        planes = [None if pair is None else dict(
            z_mm=i + .05, axis_irrad=pair[0], fwhm_um=pair[1], sidelobe_ratio=.2,
            core_energy_frac=.4, r1pct_um=2, delta_um=.5,
        ) for i, pair in enumerate(samples)]
        geo = dict(bessel_geo_start_mm=.05, bessel_geo_end_mm=5) if len(samples) > 1 else {}
        self.ctx.wave_z_planes = len(samples)
        with patch.object(self.pack, "_eval_single_psf_plane", side_effect=[(p, None) for p in planes]):
            vals, meta, _ = self.pack._compute_wave_layer(self.ctx, geo, {})
        scope = {}
        exec(BUILTIN_METRIC_RULES[key]["python_code"], scope)
        self.assertEqual(scope["calc_wave_eff_len_mm"](planes), vals[key])
        return vals[key], meta[key]

    def test_peak_interval(self):
        # Left: 8 -> 2 crosses at 1/2; right: width 4 -> 8 crosses at 1/4 before intensity.
        length, q = self.scan([(2, .1), (8, 4), (10, 4), (2, 8), (9, 4), (9, 4), (9, 4)])
        self.assertAlmostEqual(length, 1.75)
        self.assertFalse(q["eff_len_truncated"])
        self.assertEqual(q["z_planes"][1]["axis_relative"], .8)

    def test_truncation_and_unresolved(self):
        length, q = self.scan([(8, 4), (10, 4), None, (9, 4)])
        self.assertEqual(length, 1)
        self.assertIsNone(q["z_planes"][2])
        self.assertTrue(q["eff_len_truncated"])
        self.assertTrue(q["eff_len_boundary_note"])
        for samples in ([(10, 4)], [None, (10, 4), None], [(8, 4), (10, None), (9, 4)]):
            self.assertIsNone(self.scan(samples)[0])
        self.assertAlmostEqual(self.scan([(2, 4), (10, 4), (8, 6)])[0], 1.125)

    def test_guard_on_metric(self):
        self.plane(range(-2, 3), range(-2, 3), np.tile([0, 2, 4, 2, 0], (5, 1)))
        with patch.object(self.pack, "_compute_geometric", return_value=({}, {}, {}, [])):
            result, = self.pack.compute(self.ctx, ["bessel_wave_fwhm_um"])
        q = result.qualifiers
        self.assertTrue(q["undersampled"])
        self.assertGreater(q["min_pupil_sampling"], 128)
        self.assertGreater(q["opd_cycles"], 0)
        self.assertTrue(q["sampling_warnings"])
        self.assertIn("Nyquist", result.caveat)
        self.ctx.psf_sampling = 256
        _, q = self.scan([(10, 4)])
        self.assertEqual(q["pupil_sampling"], 256)
        self.assertTrue(q["undersampled"])  # OPD exceeds even the largest supported grid.


class PolicyTests(unittest.TestCase):
    def test_limits(self):
        for regime, default, ceiling in (("gaussian_spot", .035, .05), ("general", .09, .16),
                                         ("bessel_ring", .16, .35)):
            self.assertEqual(_limits(regime, None, {})["boundary_energy_fraction"].block, default)
            self.assertLessEqual(_limits(regime, ceiling, {})["boundary_energy_fraction"].block, ceiling)
        self.assertEqual(_limits("bessel_ring", .35, {})["boundary_energy_fraction"].block, .35)
        with self.assertRaisesRegex(ValueError, "host ceiling"):
            _limits("bessel_ring", .350001, {})
        for k in ("boundary_energy_fraction", "saturation_fraction", "high_freq_spectrum_ratio"):
            for v in (None, 1):
                with self.assertRaises(ValueError):
                    _limits("bessel_ring", .3, {k: {"block": v}})

    def test_relaxed_requires_refinements(self):
        c = dict(diagnostic_regime="bessel_ring", max_edge=.25, propagation="huygens", rtol=.5, atol=0)
        rows = {k: dict(edge=.2, metric=110) for k in ("pixel", "window", "pupil")}
        self.assertFalse(check(c, 100, rows))
        for tag in rows:
            partial = rows.copy()
            partial.pop(tag)
            self.assertTrue(check(c, 100, partial))
            self.assertTrue(check(c, 100, {**rows, tag: dict(edge=.2, metric=111)}))
        rows.pop("pupil")
        self.assertFalse(check(dict(c, propagation="pop"), 100, rows))


def dish(lens, **wall):
    return bench(lens, chamber=dict(mode="dish_liquid", air_gap_before_mm=80,
                                    depth_in_medium_mm=20, wall=wall))


class ChamberTests(unittest.TestCase):
    def roundtrip(self, spec, dummies=False):
        z = compile_bench_to_zmx(spec)
        if dummies:
            self.assertIn("DISZ 80", z)
            z = z.replace("DISZ 80", "DISZ 30\nSURF 21\n  TYPE STANDARD\n  DISZ 20"
                                     "\nSURF 22\n  TYPE STANDARD\n  DISZ 30")
        out = BenchSpec.model_validate(parse_zmx_as_system(z)["spec"])
        self.assertEqual(out.image_plane.chamber, spec.image_plane.chamber)
        self.assertEqual(len(out.elements), 1)
        return out.elements[0]

    def test_la1207_and_biconvex(self):
        for flipped, back in ((False, None), (True, None), (False, -51.5)):
            lens = element("stock_zmf")
            lens.name = "LA1207" if back is None else "Biconvex"
            lens.flipped = flipped
            lens = type(lens).model_validate(dict(lens.model_dump(), surfaces=[
                dict(radius_mm=51.5, thickness_after_mm=2.19, glass_after="N-BK7"), dict(radius_mm=back)]))
            front, rear = self.roundtrip(dish(lens)).surfaces
            self.assertEqual((front.glass_after, front.thickness_after_mm), ("N-BK7", 2.19))
            self.assertEqual(front.radius_mm is None, flipped)
            self.assertEqual(rear.radius_mm is None, not flipped and back is None)

    def test_other_exits_and_mirror(self):
        for kind, count in (("plate", 2), ("axicon", 2), ("paraxial_lens", 1), ("stop", 1), ("mirror", 1)):
            with self.subTest(kind=kind):
                lens = element(kind)
                lens.flipped = kind == "axicon"
                out = self.roundtrip(dish(lens))
                self.assertEqual(len(out.surfaces), count)
                if kind == "stop":
                    self.assertTrue(out.is_stop)
        self.assertEqual(len(self.roundtrip(dish(element("plate")), True).surfaces), 2)

    def test_tilted_wall(self):
        for kind in ("plate", "mirror"):
            self.roundtrip(dish(element(kind), tilt_x_deg=5, tilt_y_deg=-2, radius_mm=50,
                                thickness_mm=1.5, material="N-BK7"))

    def test_baseline_and_comparison(self):
        spec = dish(element("paraxial_lens"))
        self.assertEqual(make_air_baseline_spec(spec).image_plane.distance_mm, 101)
        service = Mock()

        def compare():
            service.analyze_single.side_effect = [
                {"paraxial": {"data": {"BFL": 22, "TOTR": 101}}},
                {"paraxial": {"data": {"BFL": 100, "TOTR": 100.25}}}]
            return SimulationService.compare_air_vs_chamber(service, spec)

        result = compare()
        self.assertTrue(result["reference_surface_changed"])
        self.assertEqual(result["axial_focus_shift_mm"], 3)
        self.assertEqual(result["detector_displacement_mm"], .75)
        self.assertEqual(result["delta_chamber_minus_air"]["bfl_mm"], -78)
        self.assertTrue(result["comparison_notes"])
        ch = spec.image_plane.chamber
        ch.wall.tilt_x_deg = 5
        self.assertEqual(make_air_baseline_spec(spec).image_plane.distance_mm, 100)
        spec.image_plane.auto_focus = True
        self.assertFalse(compile_bench(spec).effective_auto_focus)
        self.assertTrue(compile_bench(make_air_baseline_spec(spec)).effective_auto_focus)
        result = compare()
        self.assertIsNone(result["axial_focus_shift_mm"])
        self.assertEqual(result["effective_auto_focus"], {"air": True, "chamber": False})
        spec.image_plane.auto_focus = False
        ch.mode = "immersion"
        self.assertEqual(make_air_baseline_spec(spec).image_plane.distance_mm, 20)
        self.assertEqual(compare()["axial_focus_shift_mm"], -78)


class AliasTests(unittest.TestCase):
    def test_codeact(self):
        for kind, key, alias in (("paraxial_lens", "f_mm", "efl_mm"), ("paraxial_objective", "efl_mm", "f_mm")):
            broker = OpticalCapabilityBroker(bench(element(kind, **{key: 40, alias: 30})))
            override = {kind: {"params": {alias: 50}}}
            self.assertEqual(broker.trace_fast(override)["paraxial_wd_mm"], 50)
            self.assertEqual(broker.trace_fast_batch([override])[0]["paraxial_wd_mm"], 50)
            self.assertEqual(broker._trial({kind: dict(f_mm=50, efl_mm=50)}).elements[0].params, {key: 50})
            for changes in (dict(f_mm=40, efl_mm=50), dict(f_mm=0), dict(f_mm=40, params=dict(efl_mm=50))):
                with self.assertRaises(ValueError):
                    broker.trace_fast({kind: changes})

    def test_compiler_and_sweeps(self):
        for kind in ("paraxial_lens", "formula_approx", "paraxial_objective"):
            key = "efl_mm" if kind == "paraxial_objective" else "f_mm"
            alias = "f_mm" if key == "efl_mm" else "efl_mm"
            spec = bench(element(kind, **{alias: 50}))
            self.assertEqual(expand_element_surfaces(spec.elements[0]), expand_element_surfaces(element(kind, **{key: 50})))
            for param in ("params.f_mm", "params.efl_mm"):
                axis = SweepAxis(target="element", element_id=kind, param=param, start=50, stop=60)
                self.assertEqual(read_axis_value(spec, axis), 50)
                trial = apply_axis_value(spec, axis, 60)
                self.assertEqual(read_axis_value(trial, axis), 60)
                self.assertEqual(trial.elements[0].params, {key: 60})
            with self.assertRaises(ValueError):
                expand_element_surfaces(element(kind, **{key: 0, alias: 50}))
