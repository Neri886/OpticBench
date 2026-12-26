"""Offline Wave A regressions: native schemas without either optical engine."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import numpy as np

from opticbench.compare import SchemeCompareStore
from opticbench.compiler import compile_bench_to_zmx
from opticbench.engine import SimulationService, _extract_scalar_from_analysis as scalar
from opticbench.metrics.extraction import _extract_ee_radius_um as ee, extract_lensbench_imaging_scalars
from opticbench.metrics.packs.general_pack import GeneralImagingPack
from opticbench.metrics.rules import BUILTIN_METRIC_RULES
from opticbench.models import BenchSpec, ElementSpec, PlotOptions, SourceSpec, SurfaceSegment
from opticbench.research import broker
from opticbench.zemax_service import ZemaxService, ZemaxDirtyStateError
from opticbench.zemax_worker import ZemaxEngineSession, _canonical_surface_kind


class WaveA(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.spec = BenchSpec(source=SourceSpec(wavelengths_um=[0.486, 0.588, 0.656], primary_index=1,
                                                fields=[{}, {"y": 1}]))
        self.sim = Mock()
        self.service = ZemaxService(self.sim, self.root)

    def test_surface_digest(self):
        session = ZemaxEngineSession()
        cols = NS(**{f"Par{i}": i for i in range(1, 9)})
        session.zosapi = NS(Editors=NS(LDE=NS(SurfaceColumn=cols)))
        order = NS(DataType="Integer", IntegerValue=0, DoubleValue=99)
        cb = {**{i: NS(DoubleValue=0) for i in range(1, 6)}, 6: order}
        para = {1: NS(Value="50"), 2: NS(IntegerValue=1), 3: NS(IsActive=False, DoubleValue=2)}
        common = dict(Comment="", Radius=0, Thickness=1, Conic=0, Material="", SemiDiameter=1, IsStop=False)
        surfaces = [NS(Type="SurfaceType.CoordinateBreak", TypeName="坐标间断", GetSurfaceCell=cb.get, **common),
                    NS(Type="Paraxial", TypeName="近轴面", GetSurfaceCell=para.get, **common)]
        session.sys_obj = NS(LDE=NS(NumberOfSurfaces=2, GetSurfaceAt=surfaces.__getitem__),
                             SystemData=NS(Wavelengths=NS(NumberOfWavelengths=0), Fields=NS(NumberOfFields=0),
                                           Aperture=NS(ApertureType="EPD", ApertureValue=1)))

        def digest():
            return self.service._state_digest(dict(connected=True, mode="standalone",
                                                   system=session._system_summary()), self.spec)

        initial = digest()
        self.assertEqual(session._system_summary()["surfaces"][1]["parameters"], {"Par1": 50, "Par2": 1})
        self.assertEqual(_canonical_surface_kind(NS(TypeName="偶次非球面")), "evenasphere")
        self.assertEqual(_canonical_surface_kind(NS(Type="EvenAspheric")), "evenasphere")
        self.assertEqual(_canonical_surface_kind(NS(TypeName="倾斜面")), "tilted")
        # Real ZOS-API sets Conic=inf on CoordinateBreak/Paraxial/Tilted (no conic column),
        # while Standard/EvenAspheric still require finite conic.
        surfaces[0].Conic = float("inf")
        surfaces[1].Conic = float("inf")
        self.assertTrue(session._system_summary()["readback_complete"])
        self.assertTrue(bool(digest()))
        surfaces[0].Conic = 0
        surfaces[1].Conic = 0
        surfaces[0].TypeName = "Coordinate Break"
        self.assertEqual(initial, digest())
        order.IntegerValue = 1
        self.assertNotEqual(initial, digest())
        surfaces[1].Type = "Unknown"
        with self.assertRaises(ZemaxDirtyStateError):
            digest()
        surfaces[1].Type = "Paraxial"
        for invalid in (None, NS(DoubleValue=True), NS(DoubleValue=float("inf"))):
            cb[6] = invalid
            with self.assertRaises(ZemaxDirtyStateError):
                digest()

    def test_export(self):
        surfaces = [SurfaceSegment(surf_type="toroidal", toroidal_rx_mm=75, thickness_after_mm=1),
                    SurfaceSegment(surf_type="tilted", tilt_tanx=0.25, tilt_tany=-0.5)]
        self.spec.elements = [ElementSpec(id="t", name="test", kind="custom_zmx", surfaces=surfaces)]
        text = compile_bench_to_zmx(self.spec)
        for token in ("TYPE TOROIDAL", "PARM 1 75", "TYPE TILTSURF", "PARM 1 0.25", "PARM 2 -0.5"):
            self.assertIn(token, text)
        # Auto-focus emits Zemax MarginalRayHeight solve (MAZH 0 0) matching LensBench solve(focus).
        self.spec.image_plane.auto_focus = True
        self.assertIn("  MAZH 0 0", compile_bench_to_zmx(self.spec).splitlines())
        self.spec.image_plane.auto_focus = False
        self.assertNotIn("  MAZH 0 0", compile_bench_to_zmx(self.spec).splitlines())
        surfaces[0].surf_type = "future"
        with self.assertRaises(ValueError):
            compile_bench_to_zmx(self.spec)

    def test_wavefront_pupil(self):
        session = ZemaxEngineSession()
        session.app = session.zosapi = Mock()
        session.sys_obj = sys = Mock()
        sys.LDE.NumberOfSurfaces = 1
        sys.SystemData.Fields.NumberOfFields = sys.SystemData.Wavelengths.NumberOfWavelengths = 2
        sys.SystemData.Wavelengths.GetWavelength.return_value = NS(IsPrimary=True, Wavelength=0.5)
        session._system_summary = Mock(return_value={})
        session._mfe_scalar = Mock(return_value=None)
        wf = sys.Analyses.New_WavefrontMap.return_value
        wf.GetResults.return_value.NumberOfDataGrids = 1
        settings = NS(Field=Mock(), Wavelength=Mock())
        wf.GetSettings.return_value = settings
        arr = np.zeros((5, 5))

        def analyze():
            wf.GetResults.return_value.GetDataGrid.return_value = NS(
                Nx=5, Ny=5, Dx=.5, Dy=.5, MinX=-1, MinY=-1, Values=arr.flat)
            return session.core_analysis(dict(field_index=2, wave_index=2, include_spot=False,
                                              include_huygens=False, include_mtf=False, include_chromatic=False))

        result = analyze()
        settings.Field.SetFieldNumber.assert_called_once_with(2)
        settings.Wavelength.SetWavelengthNumber.assert_called_once_with(2)
        self.assertEqual(result["summary"]["strehl_method"], "marechal_approx")
        self.assertEqual(result["wavefront"]["z_waves"][2][2], 0)
        for key in ("opd_rms_waves", "opd_pv_waves"):
            self.assertEqual(result["summary"][key], 0)
        arr[2, 2] = 1
        self.assertAlmostEqual(analyze()["summary"]["opd_rms_waves"], np.std([1] + [0]*12), places=5)
        arr[0, 0] = np.nan
        self.assertAlmostEqual(analyze()["summary"]["opd_rms_waves"], np.nanstd(arr), places=5)

    def test_ray_units(self):
        run = NS(services=NS(jobs_root=self.root, sim_service=self.sim))
        for index, wave in enumerate(self.spec.source.wavelengths_um, 1):
            row = dict(surface=1, x=0, y=0, z=0, L=0, M=0, N=1)
            trace = dict(data=dict(wave_um=wave, rows=[row]))
            batch = self.sim.worker.run_session_batch
            batch.return_value = [dict(data=dict(x_um=[], y_um=[], psf=[]))] + [trace]*7
            broker.capture(run, self.spec, dict(pixels=32, pitch_um=1, pupil=32, backend="lensbench",
                                                wave=index, field=1, ray_rings=1))
            calls = batch.call_args.args[2]
            self.assertEqual(calls[0][1]["wave"], index)
            self.assertEqual([args["wave"] for name, args in calls if name == "ray"], [wave]*7)
            with self.assertRaisesRegex(ValueError, "wave_um"):
                broker.lens_rays([(0, 0)], [trace], expected_wave_um=index)
        # Real lb.exe uses string labels 'OBJ', '1', ..., 'IMA' (BUG-12).
        labeled = dict(data=dict(wave_um=0.588, rows=[
            dict(surface="OBJ", x=0, y=5, z=-10, L=0, M=0, N=1),
            dict(surface="1", x=0, y=5, z=0, L=0, M=-0.1, N=0.995),
            dict(surface="IMA", x=0, y=0, z=50, L=0, M=-0.1, N=0.995),
        ]))
        parsed = broker.lens_rays([(0.0, 1.0)], [labeled], expected_wave_um=0.588)
        self.assertEqual([r[2] for r in parsed], [0, 1, 2])

    def test_ray_identity(self):
        contract = dict(backend="lensbench", ray_rings=1, propagation="huygens")
        state = dict(contract=contract, version="test", baseline="original", datasets={})
        sampling = dict(wave=2, field=1, ray_rings=1, z_mm=[1])
        with patch.object(broker, "variant", return_value=self.spec), patch.object(
                broker.jobs, "check", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                broker.acquire(self.root / "run", state, NS(spec=self.spec), 5, sampling)
        key, dataset = next(iter(state["datasets"].items()))
        cfg = dataset["config"].copy()
        self.assertEqual(cfg.pop("ray_schema_v"), 2)
        self.assertNotEqual(key, broker.digest(["original", cfg, 5, [1], "base"]))

    def test_ee(self):
        data = dict(radius_um=[0, 10, 20], fields=[dict(field=2, r80=4, r90_um=10, ee=[0, .98, 1])])
        self.assertEqual(ee(data, 1, .8), 4)
        self.assertEqual(scalar("encircled_99_um", {"encircled_energy": dict(data=data)}, 1), 15)
        self.assertIsNone(ee(data, 0, .8))
        self.assertIsNone(ee(data, 2, .99))
        data["fields"][0]["ee"][-1] = .985
        self.assertIsNone(ee(data, 1, .99))
        self.assertEqual(ee(dict(radius_um=[0, 10], curves=[[0, 1]]), 0, .8), 8)
        for invalid in (True, float("nan")):
            self.assertIsNone(ee(dict(radius_um=[0, 10], ee=[[invalid, 1]]), 0, .8))
        ctx = NS(spec=self.spec, field_index=1, get_tool=Mock(return_value=dict(data=data)))
        data["fields"][0]["ee"][-1] = 1
        results = GeneralImagingPack().compute(ctx, ["encircled_80_um", "encircled_99_um"])
        self.assertEqual([m.value for m in results], [4, 15])
        for m in results:
            self.assertIn("fields[i].ee", BUILTIN_METRIC_RULES[m.metric_id]["data_source"])
        self.assertEqual([v["value"] for v in results[1].qualifiers["per_wavelength"]], [15]*3)

    def test_ac254_and_strehl(self):
        z = dict(fit_rms=7.94e-11, coef=[0, 1, 2])
        tools = dict(zernike=dict(data=z))
        self.assertIsNone(scalar("wavefront_rms_waves", tools))
        z.update(rms_centroid=.03177, pv_centroid=.10652)
        self.assertEqual(scalar("wavefront_rms_waves", tools), .03177)
        self.assertEqual(scalar("wavefront_pv_waves", tools), .10652)
        tools.update(wavefront=dict(data=dict(rms=0, pv=0)), psf=dict(data=dict(peak=7)))
        self.assertEqual(scalar("wavefront_rms_waves", tools), 0)
        self.assertEqual(scalar("wavefront_pv_waves", tools), 0)
        self.assertIsNone(scalar("strehl", tools))
        self.assertEqual(scalar("psf_peak", tools), 7)

    def test_grid_qualifier_and_peak(self):
        data = dict(opd=[[-1, 0, 1]] * 3, remove="piston/tilt", peak=10)
        ctx = NS(spec=self.spec, field_index=0, psf_sampling=64, get_tool=Mock(return_value=dict(data=data)))
        rms, strehl = GeneralImagingPack().compute(ctx, ["wavefront_rms_waves", "strehl"])
        self.assertEqual(rms.qualifiers["remove"], "piston")
        self.assertAlmostEqual(rms.value, np.sqrt(2/3), places=6)
        self.assertIsNone(strehl.value)

    def test_focal_shift(self):
        data = dict(shift_um=[0, -4, 1, 3], system_waves_um=[.656, .486, .588], system_shift_um=[2, -1, 0])
        ctx = NS(spec=self.spec, field_index=0, get_tool=Mock(return_value=dict(data=data)))
        m, = GeneralImagingPack().compute(ctx, ["focal_shift_um"])
        self.assertEqual(m.value, 7)
        self.assertEqual([v["value"] for v in m.qualifiers["per_wavelength"]], [-1, 0, 2])

    def test_comparisons(self):
        analysis = dict(paraxial=dict(data=dict(EFFL=50, BFL=0, FNO=3)),
                        spot=dict(data=dict(poly_rms=[5, 9], poly_geo=[6, 10])),
                        psf=dict(data=dict(strehl=0)), metric_results=[
                            dict(metric_id="wavefront_rms_waves", value=0, status="ok"),
                            dict(metric_id="wavefront_pv_waves", value=.1),
                            dict(metric_id="focal_shift_um", value=0),
                            dict(metric_id="strehl", value=.8),
                            dict(metric_id="ignored", status="failed", value=42)])
        summary = SchemeCompareStore().save_snapshot("a", self.spec, analysis=analysis)["summary"]
        self.assertNotIn("ignored", summary["pack_metrics"])
        self.assertEqual([summary["analysis"][k] for k in
                          ("effl_mm", "bfl_mm", "rms_spot_um", "opd_rms_waves", "strehl")], [50, 0, 5, 0, 0])
        self.assertNotIn("working_fno", summary["analysis"])
        self.sim.analyze_single.return_value = analysis
        table = self.service._build_lensbench_comparison(self.spec, {}, field_index=2, wave_index=2, psf_sampling=128)
        opts = self.sim.analyze_single.call_args.kwargs["options"]
        self.assertEqual((opts.field_index, opts.psf_sampling), (1, 128))
        rows = {r["key"]: r["lensbench"] for r in table["rows"]}
        self.assertEqual([rows[k] for k in ("rms_spot_um", "geo_spot_um", "opd_rms_waves", "opd_pv_waves",
                                            "strehl", "chromatic_shift_pv_um")], [9, 10, 0, .1, 0, 0])
        analysis["metric_results"][0]["qualifiers"] = {"per_wavelength": [{"value": .2}, {"value": 0}]}
        table = self.service._build_lensbench_comparison(self.spec, {}, field_index=2, wave_index=1)
        self.assertEqual(next(r["lensbench"] for r in table["rows"] if r["key"] == "opd_rms_waves"), .2)
        legacy = dict(metric_results=dict(packs=[dict(metrics=[dict(id="opd_rms_waves", value=0)])]))
        self.assertEqual(extract_lensbench_imaging_scalars(legacy)["opd_rms_waves"], 0)

    def test_analyze_single_options(self):
        registry = Mock()
        registry.evaluate.return_value = []
        worker = Mock()
        worker.run_session_batch.side_effect = lambda text, path, calls: [{} for _ in calls]
        sim = SimulationService(worker, self.root, registry)
        sim.analyze_single(self.spec, False, PlotOptions(field_index=1, psf_sampling=128))
        self.assertEqual(dict(worker.run_session_batch.call_args.args[2])["psf"], dict(field=2, sampling=128))
        self.assertEqual(registry.evaluate.call_args.args[0].psf_sampling, 128)
