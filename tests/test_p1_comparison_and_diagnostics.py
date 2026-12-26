import unittest

import numpy as np

from opticbench.models import ElementSpec
from opticbench.research import controller, report, standards, store
from opticbench.research.claims import ClaimEvidenceValidator, ClaimRecord
from opticbench.research.comparison import (
    ComparisonContract,
    DualArmComparator,
    is_normalization_allowed,
)
from opticbench.research.diagnostics import (
    compute_multi_resolution_delta,
    diagnose_optical_stack,
)
from opticbench.research.snapshot import ResearchSnapshot
from tests import test_research as fixtures

SHARED = {"wavelength_nm": 532, "pupil_mm": 2, "axicon": "CL20650"}
SPECS = [
    {"name": "fwhm", "role": "primary", "unit": "um", "direction": "lower_is_better"},
    {"name": "sidelobe", "role": "primary", "unit": "ratio", "direction": "lower_is_better"},
    {"name": "length_mm", "role": "constraint", "unit": "mm", "constraint_min": 9},
    {"name": "width", "role": "secondary", "unit": "um"},
    {"name": "offset", "role": "diagnostic", "unit": "um"},
    {"name": "extra", "role": "exploratory", "unit": "um"},
]


def contract(**kw):
    data = {
        "shared_conditions": SHARED,
        "normalization_policy": "peak_normalized",
        "metrics": SPECS,
        "matching_conditions": [
            {"metric_name": "length_mm", "tolerance_rel": 0.05, "description": "non-diffracting length"}
        ],
        "intervention_spec": {
            "arm_a_label": "4f deformed Bessel",
            "arm_b_label": "single-lens standard Bessel",
            "allowed_differences": ["relay"],
            "locked_invariants": ["axicon"],
        },
        "measurement_protocol": {
            "reference_plane_rule": "common focus",
            "coordinate_frame": "physical_um",
            "main_lobe_definition": "first radial zero",
            "sidelobe_definition": "first ring ratio",
        },
    }
    return ComparisonContract(**{**data, **kw})


def arm(a=True, **kw):
    return {
        "shared_conditions": SHARED,
        "invariants": {"axicon": "CL20650", "relay": "4f" if a else "single_lens"},
        "normalization_policy": "peak_normalized",
        "evidence_ids": ["a" if a else "b"],
        "snapshot_digest": str(a),
        "diagnostic_passed": True,
        "metrics": dict(
            fwhm=4 if a else 3,
            sidelobe=0.1 if a else 0.2,
            length_mm=10 if a else 10.4,
            width=5,
            offset=0,
            extra=0,
            **kw,
        ),
    }


class ComparisonTests(unittest.TestCase):
    def test_tradeoff(self):
        for proposal in ("overall better", "成像更好", "全面更优"):
            r = DualArmComparator.evaluate(arm(), arm(False), contract(), proposal)
            self.assertEqual(r.overall_outcome, "tradeoff")
            self.assertFalse(r.ok)
            self.assertTrue(r.rejections)
            self.assertEqual([next(iter(c.metric_roles)) for c in r.claims], ["fwhm", "sidelobe", "width"])
            for row in r.claims:
                self.assertIsInstance(row, ClaimRecord)
                self.assertEqual(len(row.evidence_links), 2)
                self.assertEqual(row.contract_digest, contract().contract_digest())
        c = contract(pre_registered_composite_weights={"fwhm": 1, "sidelobe": 2})
        self.assertEqual(DualArmComparator.evaluate(arm(), arm(False), c).overall_outcome, "arm_a_wins")
        for weights in ({"fwhm": 1}, {"fwhm": 0, "sidelobe": 0}):
            with self.assertRaises(ValueError):
                contract(pre_registered_composite_weights=weights)

    def test_premise(self):
        r = DualArmComparator.evaluate(
            arm(), arm(False), contract(), "both arms achieved the same non-diffracting length"
        )
        self.assertTrue(r.matched_premise_violation)
        self.assertFalse(r.ok)
        c = contract(metrics=[dict(SPECS[2], role="primary")])
        self.assertTrue(DualArmComparator.evaluate(arm(), arm(False), c).matched_premise_violation)

    def test_gates(self):
        for key, field, value, code in [
            ("shared_conditions", "wavelength_nm", 633, "shared_conditions"),
            ("invariants", "axicon", "other", "locked_invariant"),
            ("metrics", "length_mm", 11, "matching_failed"),
            ("metrics", "length_mm", 8, "constraint_failed"),
        ]:
            b = arm(False)
            b[key] = {**b[key], field: value}
            r = DualArmComparator.evaluate(arm(), b, contract())
            self.assertIn(code, str(r.failures))
            self.assertEqual(r.overall_outcome, "blocked")
            self.assertFalse(r.claims)
        self.assertFalse(
            DualArmComparator.evaluate(dict(arm(), diagnostic_passed=False), arm(False), contract()).ok
        )

    def test_tiers(self):
        tiers = ["peak_normalized", "unit_integral", "common_input_power", "absolute_calibrated"]
        for i, p in enumerate(tiers):
            for j, q in enumerate(tiers):
                self.assertEqual(is_normalization_allowed(p, q), i >= j)
            for n, level in [
                ("energy_fraction", 1),
                ("transmission_efficiency", 2),
                ("total_power", 3),
                ("absolute_irradiance", 3),
            ]:
                m = {"name": n, "unit": "W/cm²" if n == "absolute_irradiance" else "ratio", "role": "primary"}
                c = contract(metrics=[m], normalization_policy=p)
                a, b = (dict(arm(flag, **{n: 0.9}), normalization_policy=p) for flag in (True, False))
                self.assertEqual(DualArmComparator.evaluate(a, b, c).ok, i >= level)
                b["normalization_policy"] = "peak_normalized"
                self.assertFalse(DualArmComparator.evaluate(a, b, c).ok)

    def test_metrics_and_snapshot(self):
        for bad in ({}, {"fwhm": True}, {"fwhm": float("inf")}):
            with self.assertRaises(ValueError):
                standards.multi_metrics({"metrics": bad}, {"metrics_spec": SPECS[:1]})

        def snap(c):
            return ResearchSnapshot.build(
                "arm", {}, {"comparison_contract": c.model_dump()}, "code", "v", "0" * 64
            )

        s = snap(contract())
        self.assertEqual(s.comparison_contract_hash, contract().contract_digest())
        self.assertIn(
            "comparison_contract_hash",
            s.verify_unchanged(snap(contract(normalization_policy="unit_integral"))),
        )


class DiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.x = np.linspace(-16, 16, 129)
        self.X, self.Y = np.meshgrid(self.x, self.x)
        self.r = np.hypot(self.X, self.Y)
        self.g = np.exp(-(self.r**2) / 8)

    def diag(self, a, **kw):
        return diagnose_optical_stack(a, self.x, self.x, **kw)

    def test_healthy(self):
        d = self.diag(np.stack([self.g, 0.9 * self.g]), z_mm=[0, 1], regime="gaussian_spot")
        self.assertTrue(d.passed, d.blocking_codes)
        for p in (50, 80, 90):
            self.assertAlmostEqual(d.metrics[f"r{p}_um"], np.sqrt(-8 * np.log(1 - p / 100)), delta=0.13)
        for k in ("centroid_offset_um", "peak_centroid_distance_um", "azimuthal_variance"):
            self.assertLess(d.metrics[k], 0.001)
        self.assertAlmostEqual(d.metrics["axial_continuity_max_jump"], 0.1)
        # Angular integral representation of J0.
        b = (
            np.mean(
                [np.cos(2 * self.r * np.cos(t)) for t in np.linspace(0, np.pi, 96, endpoint=False)], axis=0
            )
            ** 2
        )
        d = self.diag(b, regime="bessel_ring", max_edge=0.15)
        self.assertTrue(d.passed, d.blocking_codes)
        self.assertIn(
            "boundary_energy_fraction", self.diag(b, regime="bessel_ring", max_edge=0.001).blocking_codes
        )

    def test_numerical(self):
        for a in (self.g * np.nan, -self.g, self.g * 0, np.ones_like(self.g)):
            self.assertFalse(self.diag(a).passed)
        self.assertFalse(diagnose_optical_stack(self.g, self.x[::-1], self.x).passed)
        self.assertFalse(diagnose_optical_stack(self.g, self.x * 2, self.x).passed)

    def test_truncation_aliasing(self):
        d = self.diag(np.exp(-(self.r**2) / 500))
        self.assertIn("boundary_energy_fraction", d.blocking_codes)
        self.assertIn("boundary_gradient_ratio", d.blocking_codes)
        d = self.diag(np.indices(self.g.shape).sum(axis=0) % 2)
        self.assertIn("high_freq_spectrum_ratio", d.blocking_codes)

    def test_aberrations(self):
        d = self.diag(np.roll(self.g, 25, axis=0))
        self.assertIn("centroid_offset_ratio", d.warning_codes)
        d = self.diag(self.g + 0.85 * np.roll(self.g, 32, axis=1))
        self.assertIn("peak_centroid_ratio", d.warning_codes)
        d = self.diag(np.exp(-(self.X**2) / 3 - self.Y**2 / 24))
        self.assertIn("azimuthal_variance", d.warning_codes)
        self.assertIn("r50_um", self.diag(self.g, policy_overrides={"r50_um": {"block": 1}}).blocking_codes)

    def test_refinement(self):
        coarse = self.g[::2, ::2]
        self.assertLess(compute_multi_resolution_delta(coarse, self.g)["l1"], 0.001)
        drift = compute_multi_resolution_delta(coarse, self.g**0.2)
        self.assertGreater(drift["r50_relative_drift"], 0.4)
        self.assertIn(
            "multi_resolution_delta", self.diag(self.g, reference_highres=self.g**0.2).blocking_codes
        )


class ManifestTests(unittest.TestCase):
    setUp = fixtures.ResearchTests.setUp
    start = fixtures.ResearchTests.start
    call = fixtures.ResearchTests.call
    point = fixtures.ResearchTests.point

    def test_compare_protocol(self):
        self.spec.source.aperture_value = 2
        self.spec.elements.append(ElementSpec(id="ax", kind="axicon", name="CL20650"))
        ids = []
        for flag in (True, False):
            self.start(metrics_spec=SPECS, comparison_contract=contract().model_dump())
            result = self.point(code=fixtures.CODE + "\nRESULT['metrics']=" + repr(arm(flag)["metrics"]))
            self.assertTrue(result["ok"], result)
            ids.append(self.eid)
        r = controller.execute(
            {"action": "compare_arms", "experiment_id": ids[0], "compare_experiment_id": ids[1]}, self.run
        )
        self.assertEqual(r["overall_outcome"], "tradeoff")
        s = store.load(store.directory(self.projects, self.pid, ids[0]))
        self.assertIn("comparison_summary", report.brief(s))
        self.assertEqual(len(s["claims"]), 3)
        for row in s["claims"].values():
            for link in row["evidence_links"]:
                ref = s["evidence_registry"][link["evidence_id"]]
                self.assertEqual((ref["kind"], ref["producer"]), ("comparison_snapshot", "host"))

    def test_confirmatory_payload(self):
        self.point()
        self.assertTrue(self.call("validate", value=50)["ok"])
        self.point(51)
        self.assertTrue(self.call("review", value=50, claim="finite spot")["ok"])
        task = self.run.delegate.call_args.kwargs["task"]
        self.assertIn("image_diagnostics", task)
        self.assertIn("multi_resolution_delta", task)
        self.assertLess(len(task), 36000)
        state = store.load(self.folder)
        kinds = {e["origin"] for e in state["evidence_registry"].values() if e["kind"] == "image_diagnostic"}
        self.assertEqual(kinds, {"exploratory", "confirmatory"})

    def test_block_precedes_critic(self):
        self.point()
        self.assertTrue(self.call("validate", value=50)["ok"])
        self.point(51)
        self.run.delegate.return_value = {"ok": True, "summary": "PASS\nlooks good"}

        def aliased(*args):
            x, y, a = fixtures.capture(*args)
            return x, y, a * (np.indices(a.shape).sum(axis=0) % 2)

        self.capture.side_effect = aliased
        result = self.call("review", value=50, claim="candidate is narrower")
        self.assertIn("high_freq_spectrum_ratio", str(result["failures"]))
        self.run.delegate.assert_not_called()
        s = store.load(self.folder)
        self.assertIn("diagnostics_summary", report.brief(s))
        row = next(iter(s["claims"].values()))
        counter = next(l for l in row["evidence_links"] if l["role"] == "counter")
        ref = s["evidence_registry"][counter["evidence_id"]]
        self.assertEqual((ref["kind"], ref["origin"]), ("image_diagnostic", "confirmatory"))
        row["verification_record_id"] = "attempt"
        support = next(
            k
            for k, v in s["evidence_registry"].items()
            if v["kind"] == "probe_validation" and v["origin"] == "confirmatory"
        )
        row["evidence_links"].append({"evidence_id": support, "role": "support"})
        self.assertEqual(
            ClaimEvidenceValidator.evaluate_claim_status(row, s["evidence_registry"], {}, critic_passed=True),
            "CONTRADICTED",
        )
