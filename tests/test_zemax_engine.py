"""Live end-to-end integration test for OpticBench Zemax ZOS-API engine panel."""

from __future__ import annotations

import os
import time
from pathlib import Path

from opticbench.catalog import CatalogDB
from opticbench.engine import LensBenchMcpWorker, SimulationService
from opticbench.metrics import get_default_registry
from opticbench.models import BenchSpec, FieldPoint, ImagePlaneSpec, SourceSpec, ZemaxCoreRequest, ZemaxPopRequest
from opticbench.zemax_service import ZemaxService

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"


def main() -> None:
    db = CatalogDB(DATA_DIR / "catalog.sqlite")
    worker = LensBenchMcpWorker(workspace_root=DATA_DIR)
    worker.warmup()
    reg = get_default_registry(DATA_DIR)
    sim = SimulationService(worker=worker, jobs_root=DATA_DIR / "test_jobs", registry=reg)
    zsvc = ZemaxService(sim_service=sim, jobs_root=DATA_DIR / "test_jobs")

    try:
        # 1. Connect Zemax Standalone
        info = zsvc.connect("standalone")
        assert info["connected"] is True, f"Connect failed: {info}"
        print(f"[PASS] Connected Zemax Standalone ver={info['version']} dir={info['zemax_dir']}")

        # 2. Sync a real Thorlabs LA1207 singlet from BenchSpec -> Zemax & compare with LensBench
        hits = db.search(query="LA1207", limit=1)
        assert hits, "LA1207 not found in catalog"
        row = db.get_by_id(hits[0]["id"])
        assert row is not None
        el = db.to_element_spec(row, element_id="el_la1207", spacing_before_mm=0.0)
        spec = BenchSpec(
            title="LA1207 Zemax vs LensBench 核对",
            source=SourceSpec(
                wavelengths_um=[0.4861327, 0.5875618, 0.6562725],
                primary_index=1,
                aperture_type="EPD",
                aperture_value=10.0,
                object_distance_mm="inf",
                field_type="angle",
                fields=[FieldPoint(x=0.0, y=0.0, weight=1.0), FieldPoint(x=0.0, y=2.0, weight=1.0)],
            ),
            elements=[el],
            image_plane=ImagePlaneSpec(distance_mm=97.0, auto_focus=False),
        )
        sync_info = zsvc.sync_bench(spec)
        assert sync_info["system"]["num_surfaces"] >= 4
        print(f"[PASS] Synced BenchSpec -> Zemax ({sync_info['system']['num_surfaces']} surfaces)")

        # 3. Core native analysis + LensBench side-by-side comparison
        core = zsvc.run_core_analysis(
            ZemaxCoreRequest(
                spec=spec,
                sync_from_spec=False,
                compare_lensbench=True,
                field_index=1,
                wave_index=2,
                psf_sampling=64,
            )
        )
        s = core["summary"]
        assert s["effl_mm"] is not None and s["rms_spot_um"] is not None
        assert core["spot"] and len(core["spot"]["series"]) == 3
        assert core["wavefront"] is not None
        assert core["huygens_psf"] is not None
        assert core["mtf"] and len(core["mtf"]["series"]) >= 1
        assert core["chromatic"] and core["chromatic"]["pv_um"] is not None
        assert core["comparison"] is not None
        print(
            f"[PASS] Core Analysis ({core['elapsed_s']}s): EFFL={s['effl_mm']}mm RMS={s['rms_spot_um']}um "
            f"OPD_RMS={s['opd_rms_waves']}w Strehl={s['strehl']} ChromPV={s['chromatic_shift_pv_um']}um"
        )
        print("  --- Zemax vs LensBench Comparison ---")
        if core["comparison"].get("ok"):
            for row in core["comparison"]["rows"]:
                if row["zemax"] is not None or row["lensbench"] is not None:
                    print(
                        f"  {row['label']:<22} Z={str(row['zemax']):>10} | LB={str(row['lensbench']):>10} "
                        f"| diff={str(row['diff']):>9} | rel={row['rel_pct']}%"
                    )
        else:
            print("  [INFO] LensBench comparison skipped:", core["comparison"].get("error"))

        # 4. Multi-plane POP axial Z-scan on LA1207 (5 planes)
        pop_job = zsvc.start_pop_job(
            ZemaxPopRequest(
                wave_index=2,
                field_index=1,
                sampling=128,
                beam_type="gaussian",
                waist_mm=4.0,
                init_width_mm=20.0,
                z_scan=True,
                dz_start_mm=-1.0,
                dz_end_mm=1.0,
                num_planes=5,
            )
        )
        while True:
            st = zsvc.get_pop_job(pop_job["job_id"])
            if st["status"] in ("done", "error", "cancelled"):
                break
            time.sleep(0.3)
        assert st["status"] == "done", f"POP job failed: {st}"
        pres = st["result"]
        assert pres["summary"]["planes_ok"] == 5
        assert pres["axial_section"] is not None
        print(
            f"[PASS] POP 5-plane Z-scan on LA1207 ({st['elapsed_s']}s): "
            f"min_fwhm={pres['summary']['min_fwhm_um']}um max_peak={pres['summary']['max_peak']}"
        )

        # Optional axicon POP Z-scan
        ax_path = Path(os.environ.get("OPTICBENCH_TEST_AXICON_ZMX", ""))
        if ax_path.is_file():
            up_info = zsvc.load_uploaded_file(ax_path.name, ax_path.read_bytes())
            print(f"[PASS] Loaded {ax_path.name} ({up_info['system']['num_surfaces']} surfaces)")
            ax_core = zsvc.run_core_analysis(
                ZemaxCoreRequest(
                    compare_lensbench=False,
                    include_spot=True,
                    include_wavefront=False,
                    include_huygens=True,
                    include_mtf=False,
                    include_chromatic=False,
                    psf_sampling=64,
                )
            )
            print(
                f"[PASS] Axicon Core: RMS={ax_core['summary']['rms_spot_um']}um "
                f"HuygensFWHM={ax_core['summary']['huygens_fwhm_um']}um"
            )
            ax_pop = zsvc.start_pop_job(
                ZemaxPopRequest(
                    sampling=128,
                    beam_type="gaussian",
                    waist_mm=1.0,
                    init_width_mm=6.0,
                    auto_resample_intermediate=True,
                    z_scan=True,
                    dz_start_mm=-0.3,
                    dz_end_mm=0.3,
                    num_planes=3,
                )
            )
            while True:
                st2 = zsvc.get_pop_job(ax_pop["job_id"])
                if st2["status"] in ("done", "error", "cancelled"):
                    break
                time.sleep(0.3)
            assert st2["status"] == "done" and st2["result"]["summary"]["planes_ok"] == 3
            print(
                f"[PASS] Axicon 3-plane POP ({st2['elapsed_s']}s): "
                f"min_fwhm={st2['result']['summary']['min_fwhm_um']}um "
                f"rings={st2['result']['summary']['max_ring_count']}"
            )
        else:
            print("[SKIP] Set OPTICBENCH_TEST_AXICON_ZMX for the axicon POP scan")
    finally:
        zsvc.disconnect()
        worker.close()
        print("[PASS] Disconnected Zemax & closed LensBench cleanly.")


if __name__ == "__main__":
    main()
