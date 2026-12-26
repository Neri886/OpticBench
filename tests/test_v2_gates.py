"""Five-gate regression suite for native plots, audited general metrics, Bessel pack, and custom pack conversion."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from opticbench.catalog import CatalogDB
from opticbench.compiler import compile_bench
from opticbench.engine import LensBenchMcpWorker
from opticbench.metrics import CustomMetricRecipe, MetricContext, MetricRegistry
from opticbench.metrics.custom_store import CustomMetricStore, validate_recipe_safety
from opticbench.models import BenchSpec, FieldPoint, ImagePlaneSpec, PlotOptions, PoseSpec, SourceSpec
from opticbench.plotting import compute_layout_data, compute_spot_data
from opticbench.zmf_parser import parse_zmx_as_system, read_zmx_text_file

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"


def test_gate5_recipe_security() -> None:
    known = {"rms_spot_um", "bessel_geo_span_mm"}
    bad_recipes = [
        CustomMetricRecipe(id="bad_inj", name="Inject", source_kind="lb_calc", expression="REAY(IMA); __import__('os')"),
        CustomMetricRecipe(id="bad_unk", name="Unknown", source_kind="lb_calc", expression="EVILFUNC(1)"),
        CustomMetricRecipe(id="bad_ref", name="BadRef", source_kind="formula", expression="nonexistent_metric + 1"),
    ]
    for br in bad_recipes:
        try:
            validate_recipe_safety(br, known)
            raise AssertionError(f"Should reject {br.id}")
        except ValueError:
            pass
    # Division by zero check
    from opticbench.metrics.custom_store import eval_safe_formula
    try:
        eval_safe_formula("rms_spot_um / (bessel_geo_span_mm - bessel_geo_span_mm)", {"rms_spot_um": 5.0, "bessel_geo_span_mm": 10.0})
        raise AssertionError("Should reject division by zero")
    except ZeroDivisionError:
        pass
    print("[PASS] Gate 5a: Custom recipe security whitelist & div-by-zero rejection")


def test_live_all_gates() -> None:
    ax_path = Path(os.environ.get("OPTICBENCH_TEST_AXICON_ZMX", ""))
    if not ax_path.is_file():
        print("[SKIP] Set OPTICBENCH_TEST_AXICON_ZMX for live axicon gates")
        return
    worker = LensBenchMcpWorker(workspace_root=DATA_DIR)
    worker.warmup()
    db = CatalogDB(DATA_DIR / "catalog.sqlite")
    tmp_dir = Path(tempfile.mkdtemp(prefix="ob_reg_"))
    reg = MetricRegistry(data_dir=tmp_dir)

    try:
        ax_txt = read_zmx_text_file(ax_path)
        ax_spec = BenchSpec(**parse_zmx_as_system(ax_txt, ax_path.name)["spec"])
        ax_comp = compile_bench(ax_spec)

        # Gate 2: Native 2D Layout (coaxial yz_planar=True vs out-of-plane tilt yz_planar=False)
        lay_coax = compute_layout_data(ax_spec, worker, DATA_DIR / "test_jobs", PlotOptions(layout_rays=9, layout_color="wave"))
        assert lay_coax["yz_planar"] is True
        assert len(lay_coax["surfaces"]) >= 10
        assert len(lay_coax["polygons"]) >= 5
        assert len(lay_coax["rays"]) == 9 * 3  # 9 rays x 3 waves
        print(f"[PASS] Gate 2a: Native 2D layout coaxial (surfs={len(lay_coax['surfaces'])}, polys={len(lay_coax['polygons'])}, rays={len(lay_coax['rays'])})")

        ax_3d = ax_spec.model_copy(deep=True)
        ax_3d.elements[1].pose = PoseSpec(dx_mm=0.2, tx_deg=0.5, ty_deg=0.5)
        lay_3d = compute_layout_data(ax_3d, worker, DATA_DIR / "test_jobs", PlotOptions(layout_rays=5))
        assert lay_3d["yz_planar"] is False and "投影" in lay_3d["projection_note"]
        print(f"[PASS] Gate 2b: Out-of-plane 3D tilt flagged -> {lay_3d['projection_note']}")

        # Gate 1 + 3b: Native Spot Scatter & Custom ROI box_um Density on Axicon (Airy MUST be None!)
        sp_scat = compute_spot_data(ax_spec, worker, DATA_DIR / "test_jobs", PlotOptions(spot_rings=6), mode="scatter")
        assert sp_scat["airy_um"] is None and sp_scat["airy_note"], "Axicon must NOT show circular-pupil Airy!"
        assert sp_scat["total_valid"] > 50
        print(f"[PASS] Gate 1a: Native Spot Scatter (valid={sp_scat['total_valid']}/{sp_scat['total_launched']}, airy_note={sp_scat['airy_note']})")

        sp_den_auto = compute_spot_data(ax_spec, worker, DATA_DIR / "test_jobs", PlotOptions(spot_density_rays=101), mode="density", box_um=None)
        assert sp_den_auto["source"] == "lensbench_native" and len(sp_den_auto["z_2d"]) > 20
        sp_den_roi = compute_spot_data(ax_spec, worker, DATA_DIR / "test_jobs", PlotOptions(spot_density_rays=101), mode="density", box_um=40.0)
        assert sp_den_roi["source"] == "custom_roi_rebin" and sp_den_roi["box_um"] == 40.0
        assert sp_den_roi["out_of_box_fraction"] is not None
        print(f"[PASS] Gate 1b: Density auto box={sp_den_auto['box_um']}um vs custom ROI box=40um (out_of_box={sp_den_roi['out_of_box_fraction']:.3f})")

        # Gate 3a: General pack applicability gates on Axicon + Real OPD on standard circular-pupil singlet
        ctx_ax = MetricContext(spec=ax_spec, compiled=ax_comp, worker=worker, job_dir=DATA_DIR / "test_jobs" / "ax_met", enable_wave_layer=True, wave_z_planes=5)
        ax_res = {r.metric_id: r for r in reg.evaluate(ctx_ax)}
        assert ax_res["effl_mm"].status == "not_applicable"
        assert ax_res["bfl_mm"].status == "not_applicable"
        assert ax_res["strehl"].status == "not_applicable"
        print("[PASS] Gate 3a: Axicon applicability gates blocked EFFL/BFL/Strehl cleanly")

        # Real OPD check on standard singlet
        la = db.search(category="plano_convex", target_efl_mm=100, target_dia_mm=12.7, vendor="THORLABS", limit=1)[0]
        el_pc = db.to_element_spec(db.get_by_id(la["id"]), element_id="el_1", spacing_before_mm=0.0)
        pc_spec = BenchSpec(title="PC", source=SourceSpec(wavelengths_um=[0.532], aperture_value=12.7), elements=[el_pc], image_plane=ImagePlaneSpec(auto_focus=True))
        ctx_pc = MetricContext(spec=pc_spec, compiled=compile_bench(pc_spec), worker=worker, job_dir=DATA_DIR / "test_jobs" / "pc_met")
        pc_res = {r.metric_id: r for r in reg.evaluate(ctx_pc, metric_ids=["wavefront_rms_waves", "wavefront_pv_waves", "effl_mm"])}
        assert pc_res["wavefront_rms_waves"].status == "ok" and pc_res["wavefront_rms_waves"].value > 0
        assert pc_res["wavefront_pv_waves"].status == "ok" and pc_res["wavefront_pv_waves"].value >= pc_res["wavefront_rms_waves"].value
        print(f"[PASS] Gate 3b: Real pupil OPD on LA1207: RMS={pc_res['wavefront_rms_waves'].value:.4f}λ, PV={pc_res['wavefront_pv_waves'].value:.4f}λ")

        # Gate 4: Bessel Beam Pack (Geometric + Multi-Z Fixed-Delta Wave Layer)
        for mid in [
            "bessel_geo_start_mm", "bessel_geo_end_mm", "bessel_geo_span_mm",
            "bessel_cone_angle_deg", "bessel_geo_chromatic_shift_um", "bessel_legacy_sym_len_mm",
            "bessel_wave_fwhm_um", "bessel_wave_sidelobe_ratio", "bessel_wave_core_energy_frac", "bessel_wave_eff_len_mm",
        ]:
            r = ax_res[mid]
            print(f"  [BESSEL] {mid:32s} = {r.value} {r.unit} ({r.status}) {r.reason}")
        assert ax_res["bessel_geo_span_mm"].status == "ok" and ax_res["bessel_geo_span_mm"].value > 0
        assert ax_res["bessel_cone_angle_deg"].status == "ok" and ax_res["bessel_cone_angle_deg"].value > 0
        assert ax_res["bessel_wave_fwhm_um"].status == "ok" and ax_res["bessel_wave_fwhm_um"].value > 0
        print("[PASS] Gate 4: Bessel Geometric + Multi-Z Wave Layer verified on supplied axicon")

        # Gate 5b: Trial-save custom recipe -> Convert to .obpack.json & .py plugin -> Re-import!
        good_rec = CustomMetricRecipe(
            id="ima_ring_spread_um",
            name="像面环带径向展宽",
            unit="µm",
            source_kind="lb_calc",
            expression="abs(REAY(IMA, Hy=0, Py=1) - REAY(IMA, Hy=0, Py=0.5)) * 1000",
        )
        trial = reg.trial_and_save_custom_recipe(good_rec, ctx_ax, save=True)
        assert trial["trial_result"]["status"] == "ok" and trial["trial_result"]["value"] is not None
        pack_obj = CustomMetricStore.build_obpack_json(
            pack_id="my_bessel_ext", pack_name="我的贝塞尔扩展包",
            description="Test pack", author="Lab", recipes=[good_rec],
        )
        py_code = CustomMetricStore.generate_python_plugin_code(pack_obj)
        assert "class MyBesselExtPack" in py_code
        reg.store.import_pack_json(pack_obj, set(reg.all_metric_specs().keys()))
        pack_ids = [p.id for p in reg.list_packs()]
        assert "my_bessel_ext" in pack_ids
        print(f"[PASS] Gate 5b: Custom recipe trial={trial['trial_result']['value']}µm -> converted & re-imported pack {pack_ids}")
    finally:
        worker.close()


if __name__ == "__main__":
    test_gate5_recipe_security()
    test_live_all_gates()
    print("\nRegression run complete.")
