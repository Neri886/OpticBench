"""Golden optical regression & live LensBench MCP integration tests."""

from __future__ import annotations

import json
import time
from pathlib import Path

from opticbench.catalog import CatalogDB
from opticbench.compiler import compile_bench, flip_surfaces_segment_wise
from opticbench.engine import LensBenchMcpWorker, SimulationService, _extract_scalar_from_analysis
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
    SweepAxis,
    SweepRequest,
)

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"


def test_conflict_validators() -> None:
    """Optical conflict cases must fail-fast instead of silently guessing."""
    try:
        SourceSpec(object_distance_mm="inf", field_type="object_height")
        raise AssertionError("Should reject inf + object_height")
    except ValueError:
        pass
    try:
        SourceSpec(object_distance_mm=100.0, telecentric=True, aperture_type="EPD")
        raise AssertionError("Should reject telecentric + EPD")
    except ValueError:
        pass
    try:
        BenchSpec(source=SourceSpec(aperture_type="float"), elements=[])
        raise AssertionError("Should reject float without stop")
    except ValueError:
        pass
    print("[PASS] Optical conflict validators")


def test_doublet_segment_flip() -> None:
    """Codex Golden Rule: hetero-glass doublet flip must reverse segments (media & thicknesses), not surface glass column."""
    surfs = [
        SurfaceSegment(radius_mm=60.0, thickness_after_mm=5.0, glass_after="N-BK7"),
        SurfaceSegment(radius_mm=-45.0, thickness_after_mm=2.5, glass_after="N-SF5"),
        SurfaceSegment(radius_mm=-150.0, thickness_after_mm=None, glass_after=None),
    ]
    fl = flip_surfaces_segment_wise(surfs, "dbl")
    assert fl[0].radius_mm == 150.0 and fl[0].glass_after == "N-SF5" and fl[0].thickness_after_mm == 2.5
    assert fl[1].radius_mm == 45.0 and fl[1].glass_after == "N-BK7" and fl[1].thickness_after_mm == 5.0
    assert fl[2].radius_mm == -60.0 and fl[2].glass_after is None and fl[2].thickness_after_mm is None
    print("[PASS] Hetero-glass cemented doublet segment-wise flip")


def test_live_lensbench_golden() -> None:
    db = CatalogDB(DATA_DIR / "catalog.sqlite")
    la1207 = db.search(category="plano_convex", target_efl_mm=100, target_dia_mm=12.7, vendor="THORLABS", limit=1)
    assert la1207, "Catalog must contain Thorlabs ~100mm Ø12.7mm plano-convex lens"
    el_pc = db.to_element_spec(db.get_by_id(la1207[0]["id"]), element_id="el_pc", spacing_before_mm=0.0)

    worker = LensBenchMcpWorker(workspace_root=DATA_DIR)
    sim = SimulationService(worker=worker, jobs_root=DATA_DIR / "test_jobs")
    try:
        t0 = time.time()
        worker.warmup()
        print(f"[INFO] Warmup done in {time.time() - t0:.2f}s: {worker.server_info}")

        # Golden 1: Plano-convex forward vs flipped EFL/BFL
        spec_fwd = BenchSpec(
            title="Golden1_PC_Fwd",
            source=SourceSpec(wavelengths_um=[0.532], aperture_value=12.7, fields=[FieldPoint(y=0), FieldPoint(y=2.0)]),
            elements=[el_pc],
            image_plane=ImagePlaneSpec(auto_focus=True),
        )
        t1 = time.time()
        res_fwd = sim.analyze_single(spec_fwd, include_plots=True)
        print(f"[INFO] Warm analyze_single took {time.time() - t1:.2f}s")
        # Print actual data keys so we verify scalar extraction matches LensBench 0.3.7 schema
        for k in ("paraxial", "spot", "field_curvature", "mtf", "psf"):
            d = (res_fwd.get(k) or {}).get("data")
            print(f"  [{k}] keys={list(d.keys()) if isinstance(d, dict) else type(d)}")
            if k in ("spot", "field_curvature", "mtf", "psf") and isinstance(d, dict):
                print("    sample:", json.dumps(d, ensure_ascii=False)[:260])

        effl_fwd = _extract_scalar_from_analysis("effl_mm", res_fwd)
        bfl_fwd = _extract_scalar_from_analysis("bfl_mm", res_fwd)
        rms_fwd = _extract_scalar_from_analysis("rms_spot_um", res_fwd)
        strehl_fwd = _extract_scalar_from_analysis("strehl", res_fwd)
        assert effl_fwd is not None and 90 < effl_fwd < 110, f"Unexpected EFFL: {effl_fwd}"
        assert res_fwd["layout_png_b64"], "Layout PNG must be generated"
        assert res_fwd["spot_png_b64"], "Spot PNG must be generated"

        spec_flip = spec_fwd.model_copy(deep=True)
        spec_flip.elements[0].flipped = True
        res_flip = sim.analyze_single(spec_flip, include_plots=False)
        effl_flip = _extract_scalar_from_analysis("effl_mm", res_flip)
        bfl_flip = _extract_scalar_from_analysis("bfl_mm", res_flip)
        rms_flip = _extract_scalar_from_analysis("rms_spot_um", res_flip)
        assert effl_flip is not None and abs(effl_fwd - effl_flip) < 0.01, f"EFL must match on flip: {effl_fwd} vs {effl_flip}"
        assert bfl_fwd is not None and bfl_flip is not None and abs(bfl_fwd - bfl_flip) > 0.5, "BFL must shift on plano-convex flip"
        print(f"[PASS] Golden 1 PC Flip: EFFL={effl_fwd:.3f}/{effl_flip:.3f}mm, BFL={bfl_fwd:.3f}/{bfl_flip:.3f}mm, RMS={rms_fwd}/{rms_flip}um, Strehl={strehl_fwd}")

        # Golden 2: Sample Chamber (Dish + Water) Air vs Chamber focal shift
        spec_dish = BenchSpec(
            title="Golden_Dish_Water",
            source=SourceSpec(wavelengths_um=[0.405, 0.532], primary_index=1, aperture_value=10.0),
            elements=[el_pc],
            image_plane=ImagePlaneSpec(
                auto_focus=True,
                chamber=ChamberSpec(
                    mode="dish_liquid",
                    air_gap_before_mm=60.0,
                    wall=ChamberWallSpec(material="SILICA", thickness_mm=1.0),
                    medium="WATER",
                    depth_in_medium_mm=45.0,
                ),
            ),
        )
        cmp = sim.compare_air_vs_chamber(spec_dish)
        print("[PASS] Golden Dish+Water Compare:", json.dumps({
            "air": cmp["air"]["summary"],
            "chamber": cmp["chamber"]["summary"],
            "delta": cmp["delta_chamber_minus_air"],
        }, ensure_ascii=False))
        assert cmp["chamber"]["summary"]["bfl_mm"] is not None
        assert cmp["chamber"]["summary"]["totr_mm"] > cmp["air"]["summary"]["totr_mm"], "Water chamber must shift focus deeper!"

        # Golden 3: Center Tilt Pose (CoordBreak) + 1D Sweep
        spec_tilt = spec_fwd.model_copy(deep=True)
        spec_tilt.image_plane.auto_focus = False
        spec_tilt.image_plane.distance_mm = bfl_fwd
        spec_tilt.elements[0].pose = PoseSpec(dx_mm=0.2, ty_deg=1.0, pivot="element_center")
        res_tilt = sim.analyze_single(spec_tilt, include_plots=False)
        rms_tilt = _extract_scalar_from_analysis("rms_spot_um", res_tilt)
        assert rms_tilt is not None and rms_tilt > (rms_fwd or 0), f"Tilt+decenter should degrade spot: {rms_tilt} vs {rms_fwd}"
        print(f"[PASS] Golden 3 Pose Tilt+Decenter: RMS {rms_fwd} -> {rms_tilt} um")

        # Golden 4: 1D Sweep via SimulationService
        sw_req = SweepRequest(
            spec=spec_fwd,
            axis1=SweepAxis(target="element", element_id="el_pc", param="pose.ty_deg", start=-1.0, stop=1.0, steps=5),
            metrics=["rms_spot_um", "strehl", "mtf_t", "field_curvature_t_mm"],
        )
        job = sim.submit_sweep(sw_req)
        while job["status"] in ("queued", "running"):
            time.sleep(0.3)
        assert job["status"] == "done", f"Sweep failed: {job}"
        print("[PASS] Golden 4 1D Sweep:", json.dumps(job["result"]["metrics"], ensure_ascii=False))

        # Golden 5: Export ZMX
        zmx_out = sim.export_zmx(spec_dish)
        assert "SURF" in zmx_out and "WATER" in zmx_out.upper(), "Exported ZMX must contain SURF and WATER"
        print(f"[PASS] Golden 5 Export ZMX ({len(zmx_out)} chars)")
    finally:
        worker.close()


if __name__ == "__main__":
    test_conflict_validators()
    test_doublet_segment_flip()
    test_live_lensbench_golden()
    print("\nALL GOLDEN TESTS PASSED!")
