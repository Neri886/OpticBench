"""Isolated Zemax OpticStudio ZOS-API worker subprocess (JSON-Lines over stdio).

Running pythonnet/.NET CLR and OpticStudio Standalone inside a dedicated worker
subprocess keeps FastAPI/uvicorn threads completely isolated from COM/STA
affinity, enables on-demand lazy startup, and guarantees immediate OpticStudio
license/memory release when disconnected.
"""

from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import traceback
from pathlib import Path
from typing import Any

import numpy as np


DEFAULT_GLASS_CATALOGS = [
    "SCHOTT",
    "CDGM",
    "OHARA",
    "HOYA",
    "CORNING",
    "MISC",
    "INFRARED",
]


def _find_nethelper_candidates() -> list[Path]:
    cands: list[Path] = []
    env_dir = os.environ.get("ZEMAX_DIR", "").strip()
    if env_dir:
        cands.append(Path(env_dir) / "ZOSAPI_NetHelper.dll")
    home_docs = Path.home() / "Documents" / "Zemax" / "ZOS-API" / "Libraries" / "ZOSAPI_NetHelper.dll"
    cands.append(home_docs)
    # Registry ZemaxRoot fallback
    try:
        import winreg

        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, r"Software\Zemax") as k:
                    zroot, _ = winreg.QueryValueEx(k, "ZemaxRoot")
                    if zroot:
                        cands.append(Path(zroot) / "ZOS-API" / "Libraries" / "ZOSAPI_NetHelper.dll")
            except OSError:
                pass
    except Exception:
        pass
    # Common install roots
    for root in (
        Path(r"C:\Program Files\Ansys Zemax OpticStudio 2024 R1.00"),
        Path(r"C:\Program Files\Zemax OpticStudio"),
        Path(r"D:\zemax"),
    ):
        cands.append(root / "ZOSAPI_NetHelper.dll")
    out: list[Path] = []
    seen: set[str] = set()
    for p in cands:
        key = str(p).lower()
        if key not in seen and p.exists():
            seen.add(key)
            out.append(p)
    return out


def _safe_float(val: Any) -> float | None:
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except Exception:
        return None


def _read_grid_numpy(grid: Any) -> tuple[np.ndarray, float, float, float, float]:
    """Read ZOS-API IAR_DataGrid into a (Ny, Nx) float64 numpy array."""
    nx = int(grid.Nx)
    ny = int(grid.Ny)
    dx = float(grid.Dx)
    dy = float(grid.Dy)
    min_x = float(grid.MinX)
    min_y = float(grid.MinY)
    arr = np.fromiter(grid.Values, dtype=np.float64, count=nx * ny).reshape((ny, nx))
    return arr, dx, dy, min_x, min_y


def _downsample_2d(arr: np.ndarray, max_dim: int = 128) -> tuple[np.ndarray, int]:
    """Stride-downsample a 2D array if larger than max_dim so JSON payload stays snappy."""
    ny, nx = arr.shape
    step = max(1, int(math.ceil(max(nx, ny) / float(max_dim))))
    if step <= 1:
        return arr, 1
    return arr[::step, ::step], step


def _hexapolar_pupil_points(rings: int = 6) -> list[tuple[float, float]]:
    """Standard Zemax Hexapolar pupil coordinates: center + 6*k points on ring k."""
    pts: list[tuple[float, float]] = [(0.0, 0.0)]
    r_count = max(1, min(int(rings), 16))
    for k in range(1, r_count + 1):
        rad = k / float(r_count)
        n_ang = 6 * k
        for j in range(n_ang):
            ang = 2.0 * math.pi * j / float(n_ang)
            pts.append((rad * math.cos(ang), rad * math.sin(ang)))
    return pts


def _analyze_beam_profile_um(
    arr: np.ndarray,
    dx_um: float,
    dy_um: float,
    min_x_um: float,
    min_y_um: float,
) -> dict[str, Any]:
    """Compute exact peak, subpixel FWHM (X/Y), sidelobe ratio, ring count, and 1D cross-sections."""
    ny, nx = arr.shape
    finite_arr = np.where(np.isfinite(arr), arr, 0.0)
    peak = float(finite_arr.max()) if finite_arr.size > 0 else 0.0
    if peak <= 0.0:
        cx_idx = nx // 2
        cy_idx = ny // 2
        xs = [round(min_x_um + i * dx_um, 4) for i in range(nx)]
        ys = [round(min_y_um + j * dy_um, 4) for j in range(ny)]
        return {
            "peak": 0.0,
            "fwhm_x_um": None,
            "fwhm_y_um": None,
            "sidelobe_ratio": None,
            "ring_count": 0,
            "ring_radii_um": [],
            "beam_width_x_um": None,
            "beam_width_y_um": None,
            "total_power_est": 0.0,
            "cx_um": round(min_x_um + cx_idx * dx_um, 4),
            "cy_um": round(min_y_um + cy_idx * dy_um, 4),
            "x_axis_um": xs,
            "y_axis_um": ys,
            "profile_x": [0.0] * nx,
            "profile_y": [0.0] * ny,
        }

    # Find peak near center (or global max)
    iy, ix = np.unravel_index(int(np.argmax(finite_arr)), finite_arr.shape)
    row = finite_arr[iy, :]
    col = finite_arr[:, ix]

    def _axis_fwhm(line: np.ndarray, idx0: int, step_um: float) -> float | None:
        p = float(line[idx0])
        if p <= 0.0:
            return None
        half = 0.5 * p
        left = None
        for k in range(idx0, 0, -1):
            if line[k - 1] < half:
                denom = max(float(line[k] - line[k - 1]), 1e-30)
                frac = float(line[k] - half) / denom
                left = k - frac
                break
        right = None
        for k in range(idx0, len(line) - 1):
            if line[k + 1] < half:
                denom = max(float(line[k] - line[k + 1]), 1e-30)
                frac = float(line[k] - half) / denom
                right = k + frac
                break
        if left is None or right is None:
            return None
        return round((right - left) * step_um, 4)

    fwhm_x = _axis_fwhm(row, ix, dx_um)
    fwhm_y = _axis_fwhm(col, iy, dy_um)

    # Radial sidelobe detection along positive & negative X half-axis from peak
    pos = row[ix:]
    # First local minimum after central peak marks end of main lobe
    first_min_idx = None
    for k in range(1, len(pos) - 1):
        if pos[k] <= pos[k - 1] and pos[k] <= pos[k + 1] and pos[k] < 0.5 * peak:
            first_min_idx = k
            break
    rings: list[tuple[float, float]] = []
    if first_min_idx is not None:
        for k in range(first_min_idx + 1, len(pos) - 1):
            if pos[k] > pos[k - 1] and pos[k] >= pos[k + 1] and pos[k] > 0.01 * peak:
                rings.append((round(k * dx_um, 3), round(float(pos[k] / peak), 4)))

    sidelobe_ratio = rings[0][1] if rings else None

    # D4sigma (second-moment beam width) in um
    xs_arr = min_x_um + np.arange(nx, dtype=np.float64) * dx_um
    ys_arr = min_y_um + np.arange(ny, dtype=np.float64) * dy_um
    total_sum = float(finite_arr.sum())
    if total_sum > 0:
        px = finite_arr.sum(axis=0) / total_sum
        py = finite_arr.sum(axis=1) / total_sum
        mx = float((px * xs_arr).sum())
        my = float((py * ys_arr).sum())
        sx = math.sqrt(max(0.0, float((px * (xs_arr - mx) ** 2).sum())))
        sy = math.sqrt(max(0.0, float((py * (ys_arr - my) ** 2).sum())))
        bw_x = round(4.0 * sx, 3)
        bw_y = round(4.0 * sy, 3)
    else:
        bw_x = bw_y = None

    # Area integral (dx_um * 1e-3)^2 gives W when irradiance is W/mm^2
    total_power = float(total_sum * (dx_um * 1e-3) * (dy_um * 1e-3))

    return {
        "peak": round(peak, 6),
        "fwhm_x_um": fwhm_x,
        "fwhm_y_um": fwhm_y,
        "sidelobe_ratio": sidelobe_ratio,
        "ring_count": len(rings),
        "ring_radii_um": [r[0] for r in rings[:8]],
        "beam_width_x_um": bw_x,
        "beam_width_y_um": bw_y,
        "total_power_est": round(total_power, 6),
        "cx_um": round(min_x_um + ix * dx_um, 4),
        "cy_um": round(min_y_um + iy * dy_um, 4),
        "x_axis_um": [round(float(v), 4) for v in xs_arr],
        "y_axis_um": [round(float(v), 4) for v in ys_arr],
        "profile_x": [round(float(v), 6) for v in row],
        "profile_y": [round(float(v), 6) for v in col],
    }


class ZemaxEngineSession:
    """Single-threaded ZOS-API session bound to OpticStudio Standalone or Extension."""

    def __init__(self) -> None:
        self.zosapi: Any = None
        self.app: Any = None
        self.sys_obj: Any = None
        self.mode: str = "disconnected"
        self.zemax_dir: str = ""
        self.version: str = ""
        self.loaded_file: str = ""
        self.loaded_label: str = ""

    def _load_assemblies(self) -> Any:
        if self.zosapi is not None:
            return self.zosapi
        import clr  # type: ignore

        cands = _find_nethelper_candidates()
        if not cands:
            raise RuntimeError(
                "未找到 ZOSAPI_NetHelper.dll，请确认本机已安装 Zemax OpticStudio 或设置环境变量 ZEMAX_DIR。"
            )
        clr.AddReference(str(cands[0]))
        import ZOSAPI_NetHelper  # type: ignore

        if not ZOSAPI_NetHelper.ZOSAPI_Initializer.Initialize():
            raise RuntimeError("ZOSAPI_Initializer.Initialize() 失败，无法定位 OpticStudio 安装目录。")
        zdir = Path(str(ZOSAPI_NetHelper.ZOSAPI_Initializer.GetZemaxDirectory()))
        if not (zdir / "ZOSAPI.dll").exists():
            raise RuntimeError(f"OpticStudio 目录缺少 ZOSAPI.dll: {zdir}")
        clr.AddReference(str(zdir / "ZOSAPI_Interfaces.dll"))
        clr.AddReference(str(zdir / "ZOSAPI.dll"))
        import ZOSAPI  # type: ignore

        self.zemax_dir = str(zdir)
        self.zosapi = ZOSAPI
        return ZOSAPI

    def connect(self, mode: str = "standalone") -> dict[str, Any]:
        if self.app is not None and self.sys_obj is not None:
            return self.info()
        zos = self._load_assemblies()
        conn = zos.ZOSAPI_Connection()
        req_mode = (mode or "standalone").lower().strip()
        if req_mode == "extension":
            app = conn.ConnectAsExtension(0)
            if app is None:
                raise RuntimeError(
                    "挂载已打开的 OpticStudio 窗口失败。请先在 OpticStudio 中点击「编程 -> 交互式扩展 (Interactive Extension)」，或改用 Standalone 后台模式。"
                )
            self.mode = "extension"
        else:
            app = conn.CreateNewApplication()
            if app is None:
                raise RuntimeError("启动 OpticStudio Standalone 实例失败（CreateNewApplication 返回空）。")
            self.mode = "standalone"

        if not app.IsValidLicenseForAPI:
            err_code = str(getattr(app, "InitializationErrorCode", "Unknown"))
            try:
                app.CloseApplication()
            except Exception:
                pass
            raise RuntimeError(f"OpticStudio ZOS-API 许可无效或不可用（ErrorCode={err_code}）。")

        self.app = app
        self.sys_obj = app.PrimarySystem
        self.version = str(getattr(app, "OpticStudioVersion", ""))
        return self.info()

    def disconnect(self) -> dict[str, Any]:
        if self.app is not None:
            try:
                self.app.CloseApplication()
            except Exception:
                pass
        self.app = None
        self.sys_obj = None
        self.mode = "disconnected"
        self.loaded_file = ""
        self.loaded_label = ""
        return {"connected": False, "mode": "disconnected"}

    def _require_system(self) -> tuple[Any, Any]:
        if self.app is None or self.sys_obj is None or self.zosapi is None:
            raise RuntimeError("Zemax 引擎尚未连接，请先点击「连接 Zemax 引擎」。")
        return self.zosapi, self.sys_obj

    def _ensure_standard_catalogs(self) -> None:
        _, sys_obj = self._require_system()
        mc = sys_obj.SystemData.MaterialCatalogs
        try:
            existing = {str(c).upper() for c in mc.GetCatalogsInUse()}
        except Exception:
            existing = set()
        for cat in DEFAULT_GLASS_CATALOGS:
            if cat.upper() not in existing:
                try:
                    mc.AddCatalog(cat)
                except Exception:
                    pass

    def _system_summary(self) -> dict[str, Any]:
        if self.sys_obj is None:
            return {}
        sys_obj = self.sys_obj
        lde = sys_obj.LDE
        ns = int(lde.NumberOfSurfaces)
        waves = []
        w_data = sys_obj.SystemData.Wavelengths
        for i in range(1, int(w_data.NumberOfWavelengths) + 1):
            wi = w_data.GetWavelength(i)
            waves.append(
                {
                    "index": i,
                    "wavelength_um": round(float(wi.Wavelength), 6),
                    "weight": round(float(wi.Weight), 4),
                    "is_primary": bool(wi.IsPrimary),
                }
            )
        fields = []
        f_data = sys_obj.SystemData.Fields
        for i in range(1, int(f_data.NumberOfFields) + 1):
            fi = f_data.GetField(i)
            fields.append(
                {
                    "index": i,
                    "x": round(float(fi.X), 5),
                    "y": round(float(fi.Y), 5),
                    "weight": round(float(fi.Weight), 4),
                }
            )
        surfaces = []
        for i in range(ns):
            sf = lde.GetSurfaceAt(i)
            surfaces.append(
                {
                    "index": i,
                    "type": str(sf.TypeName),
                    "comment": str(sf.Comment or ""),
                    "radius": _safe_float(sf.Radius),
                    "thickness": _safe_float(sf.Thickness),
                    "material": str(sf.Material or ""),
                    "semi_diameter": _safe_float(sf.SemiDiameter),
                    "is_stop": bool(sf.IsStop),
                }
            )
        ap = sys_obj.SystemData.Aperture
        return {
            "num_surfaces": ns,
            "aperture_type": str(ap.ApertureType),
            "aperture_value": _safe_float(ap.ApertureValue),
            "wavelengths": waves,
            "fields": fields,
            "surfaces": surfaces,
            "last_air_thickness_mm": _safe_float(lde.GetSurfaceAt(ns - 2).Thickness) if ns >= 2 else None,
        }

    def info(self) -> dict[str, Any]:
        connected = self.app is not None and self.sys_obj is not None
        return {
            "connected": connected,
            "mode": self.mode,
            "version": self.version,
            "zemax_dir": self.zemax_dir,
            "loaded_file": self.loaded_file,
            "loaded_label": self.loaded_label,
            "system": self._system_summary() if connected else None,
        }

    def load_zmx(self, path: str, label: str = "") -> dict[str, Any]:
        _, sys_obj = self._require_system()
        fpath = Path(path)
        if not fpath.exists():
            raise RuntimeError(f"镜头文件不存在: {fpath}")
        ok = bool(sys_obj.LoadFile(str(fpath), False))
        if not ok:
            raise RuntimeError(f"OpticStudio 加载文件失败: {fpath}")
        self._ensure_standard_catalogs()
        self.loaded_file = str(fpath)
        self.loaded_label = label or fpath.name
        return self.info()

    def _mfe_scalar(self, operand_name: str, p1: int = 0, p2: int = 0) -> float | None:
        zos, sys_obj = self._require_system()
        oc = zos.Editors.MFE.MeritOperandType
        if not hasattr(oc, operand_name):
            return None
        try:
            val = sys_obj.MFE.GetOperandValue(getattr(oc, operand_name), p1, p2, 0, 0, 0, 0, 0, 0)
            return _safe_float(val)
        except Exception:
            return None

    def _sample_enum_analysis(self, size: int) -> Any:
        zos, _ = self._require_system()
        ss = zos.Analysis.SampleSizes
        mapping = {
            32: ss.S_32x32,
            64: ss.S_64x64,
            128: ss.S_128x128,
            256: ss.S_256x256,
            512: ss.S_512x512,
            1024: ss.S_1024x1024,
        }
        return mapping.get(int(size), ss.S_128x128)

    def _sample_enum_lde(self, size: int) -> Any:
        zos, _ = self._require_system()
        ss = zos.Editors.LDE.XYSampling
        mapping = {
            32: ss.S32,
            64: ss.S64,
            128: ss.S128,
            256: ss.S256,
            512: ss.S512,
            1024: ss.S1024,
        }
        return mapping.get(int(size), ss.S256)

    def _trace_spot_points(self, field_index: int = 1, rings: int = 6) -> dict[str, Any]:
        """Trace real Zemax Hexapolar rays via BatchRayTrace for crisp interactive Spot plotting."""
        zos, sys_obj = self._require_system()
        ns = int(sys_obj.LDE.NumberOfSurfaces)
        n_waves = int(sys_obj.SystemData.Wavelengths.NumberOfWavelengths)
        n_fields = int(sys_obj.SystemData.Fields.NumberOfFields)
        f_idx = max(1, min(int(field_index), n_fields))
        f_obj = sys_obj.SystemData.Fields.GetField(f_idx)
        # Normalized field coordinates relative to max field
        max_f = 0.0
        for i in range(1, n_fields + 1):
            fi = sys_obj.SystemData.Fields.GetField(i)
            max_f = max(max_f, math.hypot(float(fi.X), float(fi.Y)))
        hx = float(f_obj.X) / max_f if max_f > 1e-12 else 0.0
        hy = float(f_obj.Y) / max_f if max_f > 1e-12 else 0.0

        pupil_pts = _hexapolar_pupil_points(rings=rings)
        opd_none = getattr(zos.Tools.RayTrace.OPDMode, "None")
        series: list[dict[str, Any]] = []

        for w_idx in range(1, n_waves + 1):
            w_um = float(sys_obj.SystemData.Wavelengths.GetWavelength(w_idx).Wavelength)
            rt = sys_obj.Tools.OpenBatchRayTrace()
            try:
                norm = rt.CreateNormUnpol(
                    len(pupil_pts) + 2,
                    zos.Tools.RayTrace.RaysType.Real,
                    ns - 1,
                )
                for px, py in pupil_pts:
                    norm.AddRay(w_idx, hx, hy, px, py, opd_none)
                rt.RunAndWaitForCompletion()
                norm.StartReadingResults()
                xs_um: list[float] = []
                ys_um: list[float] = []
                while True:
                    res = norm.ReadNextResult()
                    ok = bool(res[0])
                    if not ok:
                        break
                    err = int(res[2])
                    vig = int(res[3])
                    if err == 0 and vig == 0:
                        xs_um.append(float(res[4]) * 1000.0)
                        ys_um.append(float(res[5]) * 1000.0)
            finally:
                rt.Close()

            # Center around centroid (or chief ray if available)
            if xs_um:
                cx = sum(xs_um) / len(xs_um)
                cy = sum(ys_um) / len(ys_um)
                dx_list = [round(x - cx, 4) for x in xs_um]
                dy_list = [round(y - cy, 4) for y in ys_um]
                r2 = [(x - cx) ** 2 + (y - cy) ** 2 for x, y in zip(xs_um, ys_um)]
                rms_um = round(math.sqrt(sum(r2) / len(r2)), 4)
                geo_um = round(math.sqrt(max(r2)), 4)
            else:
                cx = cy = 0.0
                dx_list, dy_list = [], []
                rms_um = geo_um = None

            series.append(
                {
                    "wave_index": w_idx,
                    "wave_um": round(w_um, 6),
                    "wave_nm": round(w_um * 1000.0, 2),
                    "n_valid": len(dx_list),
                    "n_total": len(pupil_pts),
                    "centroid_x_um": round(cx, 4),
                    "centroid_y_um": round(cy, 4),
                    "rms_um": rms_um,
                    "geo_um": geo_um,
                    "x_um": dx_list,
                    "y_um": dy_list,
                }
            )
        return {
            "field_index": f_idx,
            "field_x": round(float(f_obj.X), 5),
            "field_y": round(float(f_obj.Y), 5),
            "rings": rings,
            "series": series,
        }

    def core_analysis(self, params: dict[str, Any]) -> dict[str, Any]:
        zos, sys_obj = self._require_system()
        aid = zos.Analysis.AnalysisIDM
        ns = int(sys_obj.LDE.NumberOfSurfaces)
        n_waves = int(sys_obj.SystemData.Wavelengths.NumberOfWavelengths)
        n_fields = int(sys_obj.SystemData.Fields.NumberOfFields)

        field_idx = max(1, min(int(params.get("field_index", 1)), n_fields))
        wave_idx = max(1, min(int(params.get("wave_index", 1)), n_waves))
        include_spot = bool(params.get("include_spot", True))
        include_wavefront = bool(params.get("include_wavefront", True))
        include_huygens = bool(params.get("include_huygens", True))
        include_mtf = bool(params.get("include_mtf", True))
        include_chromatic = bool(params.get("include_chromatic", True))
        mtf_type = str(params.get("mtf_type", "fft")).lower()
        psf_sampling = int(params.get("psf_sampling", 64))

        # Primary wavelength index
        prim_wave = 1
        for i in range(1, n_waves + 1):
            if sys_obj.SystemData.Wavelengths.GetWavelength(i).IsPrimary:
                prim_wave = i
                break
        prim_um = float(sys_obj.SystemData.Wavelengths.GetWavelength(prim_wave).Wavelength)

        # 1. Paraxial / MFE metrics
        effl_mm = self._mfe_scalar("EFFL", 0, prim_wave)
        wfno = self._mfe_scalar("WFNO", 0, prim_wave)
        totr_mm = self._mfe_scalar("TOTR", 0, 0)
        last_t = _safe_float(sys_obj.LDE.GetSurfaceAt(ns - 2).Thickness) if ns >= 2 else None
        airy_um = round(1.22 * prim_um * wfno, 4) if (wfno is not None and 0 < wfno < 1e4) else None

        summary: dict[str, Any] = {
            "effl_mm": round(effl_mm, 5) if effl_mm is not None and abs(effl_mm) < 1e7 else None,
            "wfno": round(wfno, 4) if wfno is not None and 0 < wfno < 1e5 else None,
            "totr_mm": round(totr_mm, 4) if totr_mm is not None and abs(totr_mm) < 1e7 else None,
            "bfl_mm": round(last_t, 5) if last_t is not None and abs(last_t) < 1e7 else None,
            "airy_um": airy_um,
            "rms_spot_um": None,
            "geo_spot_um": None,
            "opd_rms_waves": None,
            "opd_pv_waves": None,
            "strehl": None,
            "huygens_fwhm_um": None,
            "mtf_50_t": None,
            "mtf_50_s": None,
            "mtf_100_t": None,
            "mtf_100_s": None,
            "chromatic_shift_pv_um": None,
            "chromatic_dl_range_um": None,
        }
        warnings: list[str] = []
        result: dict[str, Any] = {
            "summary": summary,
            "warnings": warnings,
            "system": self._system_summary(),
        }

        # 2. StandardSpot + BatchRayTrace scatter
        if include_spot:
            spot_table: list[dict[str, Any]] = []
            sp = sys_obj.Analyses.New_StandardSpot()
            try:
                sp.ApplyAndWaitForCompletion()
                sr = sp.GetResults()
                if sr.SpotData is not None:
                    sd = sr.SpotData
                    for w_i in range(1, n_waves + 1):
                        w_um = float(sys_obj.SystemData.Wavelengths.GetWavelength(w_i).Wavelength)
                        rms_v = _safe_float(sd.GetRMSSpotSizeFor(field_idx, w_i))
                        geo_v = _safe_float(sd.GetGeoSpotSizeFor(field_idx, w_i))
                        spot_table.append(
                            {
                                "wave_index": w_i,
                                "wave_nm": round(w_um * 1000.0, 2),
                                "rms_um": round(rms_v, 4) if rms_v is not None else None,
                                "geo_um": round(geo_v, 4) if geo_v is not None else None,
                            }
                        )
                    # Polychromatic / primary summary
                    rms_p = _safe_float(sd.GetRMSSpotSizeFor(field_idx, wave_idx))
                    geo_p = _safe_float(sd.GetGeoSpotSizeFor(field_idx, wave_idx))
                    if rms_p is not None:
                        summary["rms_spot_um"] = round(rms_p, 4)
                    if geo_p is not None:
                        summary["geo_spot_um"] = round(geo_p, 4)
                else:
                    warnings.append("Zemax StandardSpot 未返回 SpotData（可能存在光线追迹拦截或无焦配置）。")
            except Exception as exc:
                warnings.append(f"StandardSpot 执行异常: {exc}")
            finally:
                sp.Close()

            trace_spot = self._trace_spot_points(field_index=field_idx, rings=6)
            trace_spot["airy_um"] = airy_um
            trace_spot["zemax_spot_table"] = spot_table
            # Fallback summary from ray trace if SpotData missed
            if summary["rms_spot_um"] is None and trace_spot["series"]:
                s0 = trace_spot["series"][min(wave_idx - 1, len(trace_spot["series"]) - 1)]
                summary["rms_spot_um"] = s0.get("rms_um")
                summary["geo_spot_um"] = s0.get("geo_um")
            result["spot"] = trace_spot

        # 3. WavefrontMap
        if include_wavefront:
            wf = sys_obj.Analyses.New_WavefrontMap()
            try:
                wf.ApplyAndWaitForCompletion()
                wr = wf.GetResults()
                if wr.NumberOfDataGrids > 0:
                    arr, dx, dy, min_x, min_y = _read_grid_numpy(wr.GetDataGrid(0))
                    # Zemax WavefrontMap marks outside-pupil cells with exact 0.0 or NaN
                    # Keep cells inside unit pupil circle r <= 1.001
                    ny, nx = arr.shape
                    xs = min_x + np.arange(nx, dtype=np.float64) * dx
                    ys = min_y + np.arange(ny, dtype=np.float64) * dy
                    xx, yy = np.meshgrid(xs, ys)
                    mask = (xx * xx + yy * yy <= 1.002) & np.isfinite(arr)
                    valid = arr[mask]
                    # Filter exact zero border pixels if pupil is smaller
                    nz = valid[np.abs(valid) > 1e-12]
                    if nz.size >= 16:
                        opd_rms = float(np.std(nz))
                        opd_pv = float(nz.max() - nz.min())
                        summary["opd_rms_waves"] = round(opd_rms, 5)
                        summary["opd_pv_waves"] = round(opd_pv, 5)
                        # Marechal Strehl estimate (valid when OPD RMS < ~0.25 waves)
                        if opd_rms < 0.35:
                            summary["strehl"] = round(max(0.0, math.exp(-((2.0 * math.pi * opd_rms) ** 2))), 4)
                    ds_arr, step = _downsample_2d(arr, max_dim=96)
                    ds_xs = xs[::step]
                    ds_ys = ys[::step]
                    z_plot = []
                    for r_i in range(ds_arr.shape[0]):
                        row_out = []
                        for c_i in range(ds_arr.shape[1]):
                            rv = float(ds_arr[r_i, c_i])
                            in_pupil = (ds_xs[c_i] ** 2 + ds_ys[r_i] ** 2) <= 1.005
                            row_out.append(round(rv, 5) if (in_pupil and math.isfinite(rv) and abs(rv) > 1e-12) else None)
                        z_plot.append(row_out)
                    result["wavefront"] = {
                        "nx": int(ds_arr.shape[1]),
                        "ny": int(ds_arr.shape[0]),
                        "x": [round(float(v), 4) for v in ds_xs],
                        "y": [round(float(v), 4) for v in ds_ys],
                        "z_waves": z_plot,
                        "opd_rms_waves": summary["opd_rms_waves"],
                        "opd_pv_waves": summary["opd_pv_waves"],
                    }
                else:
                    warnings.append("Zemax WavefrontMap 未返回数据网格。")
            except Exception as exc:
                warnings.append(f"WavefrontMap 执行异常: {exc}")
            finally:
                wf.Close()

        # 4. Huygens PSF
        if include_huygens:
            hp = sys_obj.Analyses.New_HuygensPsf()
            try:
                hps = zos.Analysis.Settings.Psf.IAS_HuygensPsf(hp.GetSettings())
                hps.PupilSampleSize = self._sample_enum_analysis(psf_sampling)
                hps.ImageSampleSize = self._sample_enum_analysis(psf_sampling)
                # Normalize=False makes the Huygens PSF peak equal to the true Strehl ratio
                hps.Normalize = False
                hps.Field.SetFieldNumber(field_idx)
                hps.Wavelength.SetWavelengthNumber(wave_idx)
                hp.ApplyAndWaitForCompletion()
                hr = hp.GetResults()
                if hr.NumberOfDataGrids > 0:
                    arr, dx_um, dy_um, min_x_um, min_y_um = _read_grid_numpy(hr.GetDataGrid(0))
                    # Note: Zemax HuygensPsf grid units are already in micrometers!
                    prof = _analyze_beam_profile_um(arr, dx_um, dy_um, min_x_um, min_y_um)
                    # Peak of unnormalized Huygens PSF in Zemax IS the exact Strehl ratio (0..1)
                    if 0.0 < prof["peak"] <= 1.005:
                        summary["strehl"] = round(min(1.0, prof["peak"]), 4)
                    summary["huygens_fwhm_um"] = prof["fwhm_x_um"]
                    ds_arr, step = _downsample_2d(arr, max_dim=96)
                    xs = [round(min_x_um + i * dx_um, 4) for i in range(0, arr.shape[1], step)]
                    ys = [round(min_y_um + j * dy_um, 4) for j in range(0, arr.shape[0], step)]
                    result["huygens_psf"] = {
                        "nx": int(ds_arr.shape[1]),
                        "ny": int(ds_arr.shape[0]),
                        "dx_um": round(dx_um, 4),
                        "box_um": round(arr.shape[1] * dx_um, 3),
                        "x_um": xs,
                        "y_um": ys,
                        "z": [[round(float(v), 6) for v in row] for row in ds_arr],
                        "profile": prof,
                    }
                else:
                    warnings.append("Zemax Huygens PSF 未返回数据网格。")
            except Exception as exc:
                warnings.append(f"Huygens PSF 执行异常: {exc}")
            finally:
                hp.Close()

        # 5. MTF (FFT or Huygens)
        if include_mtf:
            an_mtf = (
                sys_obj.Analyses.New_Analysis(aid.HuygensMtf)
                if mtf_type == "huygens"
                else sys_obj.Analyses.New_FftMtf()
            )
            try:
                an_mtf.ApplyAndWaitForCompletion()
                mr = an_mtf.GetResults()
                mtf_series_out: list[dict[str, Any]] = []
                for s_i in range(int(mr.NumberOfDataSeries)):
                    ds = mr.GetDataSeries(s_i)
                    xs = [round(float(v), 3) for v in ds.XData.Data]
                    n_cols = int(ds.YData.Cols)
                    labels = [str(lb) for lb in ds.SeriesLabels]
                    cols: list[list[float]] = []
                    for c_i in range(n_cols):
                        cols.append([round(float(ds.YData.GetValueAt(r_i, c_i)), 5) for r_i in range(len(xs))])
                    mtf_series_out.append(
                        {
                            "description": str(ds.Description or f"Field {s_i + 1}"),
                            "labels": labels,
                            "freq_lpmm": xs,
                            "curves": cols,
                        }
                    )
                if mtf_series_out:
                    # Extract MTF@50 & MTF@100 from selected field (or first series)
                    pick = mtf_series_out[min(field_idx - 1, len(mtf_series_out) - 1)]
                    freqs = np.asarray(pick["freq_lpmm"], dtype=np.float64)
                    if freqs.size >= 2 and len(pick["curves"]) >= 2:
                        c_t = np.asarray(pick["curves"][0], dtype=np.float64)
                        c_s = np.asarray(pick["curves"][1], dtype=np.float64)
                        if freqs[-1] >= 50.0:
                            summary["mtf_50_t"] = round(float(np.interp(50.0, freqs, c_t)), 4)
                            summary["mtf_50_s"] = round(float(np.interp(50.0, freqs, c_s)), 4)
                        if freqs[-1] >= 100.0:
                            summary["mtf_100_t"] = round(float(np.interp(100.0, freqs, c_t)), 4)
                            summary["mtf_100_s"] = round(float(np.interp(100.0, freqs, c_s)), 4)
                result["mtf"] = {
                    "type": mtf_type,
                    "series": mtf_series_out,
                }
            except Exception as exc:
                warnings.append(f"MTF 执行异常: {exc}")
            finally:
                an_mtf.Close()

        # 6. Chromatic Focal Shift (only meaningful when >= 2 wavelengths)
        if include_chromatic:
            if n_waves >= 2:
                cfs = sys_obj.Analyses.New_Analysis(aid.FocalShiftDiagram)
                try:
                    cfs.ApplyAndWaitForCompletion()
                    cr = cfs.GetResults()
                    if cr.NumberOfDataSeries > 0:
                        ds = cr.GetDataSeries(0)
                        w_um = [round(float(v), 6) for v in ds.XData.Data]
                        # Zemax FocalShiftDiagram YData is in system lens units (mm) -> convert to um
                        shift_um = [round(float(ds.YData.GetValueAt(i, 0)) * 1000.0, 3) for i in range(len(w_um))]
                        pv_um = round(max(shift_um) - min(shift_um), 3) if shift_um else None
                        # Diffraction-limited range is often in Description (e.g. '231.940 μm')
                        dl_um = None
                        desc = str(ds.Description or "")
                        import re

                        m = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*(?:μm|um|µm)", desc, re.IGNORECASE)
                        if m:
                            dl_um = round(float(m.group(1)), 3)
                        summary["chromatic_shift_pv_um"] = pv_um
                        summary["chromatic_dl_range_um"] = dl_um
                        result["chromatic"] = {
                            "description": desc,
                            "wave_um": w_um,
                            "wave_nm": [round(v * 1000.0, 2) for v in w_um],
                            "shift_um": shift_um,
                            "pv_um": pv_um,
                            "dl_range_um": dl_um,
                        }
                    else:
                        warnings.append("Zemax 色焦移图未返回数据序列。")
                except Exception as exc:
                    warnings.append(f"色焦移分析异常: {exc}")
                finally:
                    cfs.Close()
            else:
                result["chromatic"] = None
                warnings.append("当前系统仅有 1 个波长，已跳过色焦移图（需 ≥ 2 个波长）。")

        return result

    def run_pop(self, params: dict[str, Any], emit_progress: Any = None) -> dict[str, Any]:
        """Run Zemax Physical Optics Propagation (single plane or multi-Z axial scan)."""
        zos, sys_obj = self._require_system()
        aid = zos.Analysis.AnalysisIDM
        lde = sys_obj.LDE
        ns = int(lde.NumberOfSurfaces)
        n_waves = int(sys_obj.SystemData.Wavelengths.NumberOfWavelengths)
        n_fields = int(sys_obj.SystemData.Fields.NumberOfFields)

        start_surf = max(1, min(int(params.get("start_surface") or 1), ns - 1))
        raw_end = params.get("end_surface")
        end_surf = ns - 1 if raw_end is None else max(start_surf, min(int(raw_end), ns - 1))
        wave_idx = max(1, min(int(params.get("wave_index", 1)), n_waves))
        field_idx = max(1, min(int(params.get("field_index", 1)), n_fields))
        sampling = int(params.get("sampling", 256))
        beam_type_str = str(params.get("beam_type", "gaussian")).lower()
        waist_mm = float(params.get("waist_mm", 1.0))
        init_width_mm = float(params.get("init_width_mm", max(4.0, waist_mm * 4.0)))
        data_type_str = str(params.get("data_type", "irradiance")).lower()
        output_box_um = params.get("output_box_um", None)
        if output_box_um is not None:
            output_box_um = float(output_box_um)
            if output_box_um <= 0:
                output_box_um = None
        auto_resample_intermediate = bool(params.get("auto_resample_intermediate", True))
        use_angular_spectrum = bool(params.get("use_angular_spectrum", False))

        # Axial Z-scan configuration (modifies thickness of surface end_surf - 1)
        z_scan = bool(params.get("z_scan", False))
        dz_start_mm = float(params.get("dz_start_mm", -0.5))
        dz_end_mm = float(params.get("dz_end_mm", 0.5))
        num_planes = max(1, min(int(params.get("num_planes", 9)), 41)) if z_scan else 1
        cancel_file_str = str(params.get("cancel_file") or "").strip()
        cancel_path = Path(cancel_file_str) if cancel_file_str else None
        if z_scan and num_planes > 1:
            z_offsets = [round(float(v), 6) for v in np.linspace(dz_start_mm, dz_end_mm, num_planes)]
        else:
            z_offsets = [0.0]

        # Save original PhysicalOpticsData and thickness so we ALWAYS restore cleanly
        adj_surf_idx = max(0, end_surf - 1)
        adj_surf = lde.GetSurfaceAt(adj_surf_idx)
        orig_thickness = float(adj_surf.Thickness)
        saved_pods: list[tuple[int, bool, bool, bool, Any, Any, float, float]] = []
        for i in range(1, ns):
            pod = lde.GetSurfaceAt(i).PhysicalOpticsData
            saved_pods.append(
                (
                    i,
                    bool(pod.ResampleAfterRefraction),
                    bool(pod.AutoResample),
                    bool(pod.UseAngularSpectrumPropagator),
                    pod.XSampling,
                    pod.YSampling,
                    float(pod.XWidth),
                    float(pod.YWidth),
                )
            )

        planes: list[dict[str, Any]] = []
        warnings: list[str] = []

        try:
            # Configure intermediate surface resampling if enabled
            if auto_resample_intermediate:
                for i in range(start_surf, end_surf):
                    pod = lde.GetSurfaceAt(i).PhysicalOpticsData
                    pod.ResampleAfterRefraction = True
                    pod.AutoResample = True
                    if use_angular_spectrum and i >= max(start_surf, end_surf - 2):
                        pod.UseAngularSpectrumPropagator = True

            # Configure output surface window if user specified output_box_um
            pod_end = lde.GetSurfaceAt(end_surf).PhysicalOpticsData
            if output_box_um is not None:
                pod_end.ResampleAfterRefraction = True
                pod_end.AutoResample = False
                pod_end.XSampling = self._sample_enum_lde(sampling)
                pod_end.YSampling = self._sample_enum_lde(sampling)
                pod_end.XWidth = output_box_um / 1000.0
                pod_end.YWidth = output_box_um / 1000.0
            elif auto_resample_intermediate:
                pod_end.ResampleAfterRefraction = True
                pod_end.AutoResample = True
            if use_angular_spectrum:
                pod_end.UseAngularSpectrumPropagator = True

            pop = sys_obj.Analyses.New_Analysis(aid.PhysicalOpticsPropagation)
            try:
                ps = zos.Analysis.PhysicalOptics.IAS_PhysicalOpticsPropagation(pop.GetSettings())
                ps.StartSurface.SetSurfaceNumber(start_surf)
                ps.EndSurface.SetSurfaceNumber(end_surf)
                ps.Wavelength.SetWavelengthNumber(wave_idx)
                ps.Field.SetFieldNumber(field_idx)
                ps.XSampling = self._sample_enum_analysis(sampling)
                ps.YSampling = self._sample_enum_analysis(sampling)
                ps.XWidth = init_width_mm
                ps.YWidth = init_width_mm

                bt = zos.Analysis.PhysicalOptics.POPBeamTypes
                if beam_type_str == "tophat":
                    ps.BeamType = bt.TopHat
                else:
                    ps.BeamType = bt.GaussianWaist
                ps.SetParameterValue(0, waist_mm)
                ps.SetParameterValue(1, waist_mm)
                ps.UseTotalPower = True
                ps.TotalPower = 1.0
                ps.AutoCalculateBeamSampling = False

                dt = zos.Analysis.PhysicalOptics.POPDataTypes
                if data_type_str == "phase":
                    ps.DataType = dt.Phase
                else:
                    ps.DataType = dt.Irradiance

                total_steps = len(z_offsets)
                for idx, dz in enumerate(z_offsets):
                    if cancel_path is not None and cancel_path.exists():
                        warnings.append(f"用户已取消（已完成 {idx}/{total_steps} 个平面）")
                        break
                    if z_scan:
                        adj_surf.Thickness = orig_thickness + dz
                    pop.ApplyAndWaitForCompletion()
                    pr = pop.GetResults()
                    msgs = [str(pr.GetMessageAt(m).Text) for m in range(int(pr.NumberOfMessages))]
                    if pr.NumberOfDataGrids > 0:
                        arr, dx_mm, dy_mm, min_x_mm, min_y_mm = _read_grid_numpy(pr.GetDataGrid(0))
                        dx_um = dx_mm * 1000.0
                        dy_um = dy_mm * 1000.0
                        min_x_um = min_x_mm * 1000.0
                        min_y_um = min_y_mm * 1000.0
                        prof = _analyze_beam_profile_um(arr, dx_um, dy_um, min_x_um, min_y_um)
                        # Downsample 2D grid for fast web rendering while preserving exact full-res metrics
                        ds_arr, step = _downsample_2d(arr, max_dim=112)
                        xs_ds = [round(min_x_um + i * dx_um, 4) for i in range(0, arr.shape[1], step)]
                        ys_ds = [round(min_y_um + j * dy_um, 4) for j in range(0, arr.shape[0], step)]
                        planes.append(
                            {
                                "index": idx,
                                "z_offset_mm": dz,
                                "thickness_mm": round(orig_thickness + dz, 6),
                                "ok": True,
                                "nx_raw": int(arr.shape[1]),
                                "ny_raw": int(arr.shape[0]),
                                "dx_um": round(dx_um, 4),
                                "box_um": round(arr.shape[1] * dx_um, 3),
                                "peak": prof["peak"],
                                "fwhm_x_um": prof["fwhm_x_um"],
                                "fwhm_y_um": prof["fwhm_y_um"],
                                "sidelobe_ratio": prof["sidelobe_ratio"],
                                "ring_count": prof["ring_count"],
                                "ring_radii_um": prof["ring_radii_um"],
                                "beam_width_x_um": prof["beam_width_x_um"],
                                "total_power_est": prof["total_power_est"],
                                "x_axis_um": prof["x_axis_um"],
                                "profile_x": prof["profile_x"],
                                "profile_y": prof["profile_y"],
                                "grid_x_um": xs_ds,
                                "grid_y_um": ys_ds,
                                "grid_z": [[round(float(v), 6) for v in row] for row in ds_arr],
                                "messages": msgs,
                            }
                        )
                    else:
                        msg_txt = "; ".join(msgs) if msgs else "未返回 POP 数据网格"
                        warnings.append(f"z={dz:+.4f} mm: {msg_txt}")
                        planes.append(
                            {
                                "index": idx,
                                "z_offset_mm": dz,
                                "thickness_mm": round(orig_thickness + dz, 6),
                                "ok": False,
                                "messages": msgs,
                            }
                        )
                    if emit_progress is not None:
                        emit_progress(idx + 1, total_steps, f"已完成 POP 平面 {idx + 1}/{total_steps} (dz={dz:+.3f} mm)")
            finally:
                pop.Close()
        finally:
            # Always restore thickness & PhysicalOpticsData
            try:
                adj_surf.Thickness = orig_thickness
            except Exception:
                pass
            for i, rar, ar, asp, xsamp, ysamp, xw, yw in saved_pods:
                try:
                    pod = lde.GetSurfaceAt(i).PhysicalOpticsData
                    pod.ResampleAfterRefraction = rar
                    pod.AutoResample = ar
                    pod.UseAngularSpectrumPropagator = asp
                    pod.XSampling = xsamp
                    pod.YSampling = ysamp
                    pod.XWidth = xw
                    pod.YWidth = yw
                except Exception:
                    pass

        # Build unified axial I(x, z) cross-section matrix on a common radial axis
        valid_planes = [p for p in planes if p.get("ok")]
        axial_section: dict[str, Any] | None = None
        if len(valid_planes) >= 2:
            # Use median box width across valid planes so all z slices interpolate onto identical x grid
            box_med = float(np.median([p["box_um"] for p in valid_planes]))
            n_rad = min(160, max(64, max(len(p["x_axis_um"]) for p in valid_planes)))
            common_x = np.linspace(-0.5 * box_med, 0.5 * box_med, n_rad)
            z_vals = [p["z_offset_mm"] for p in valid_planes]
            # Matrix shape: (len(common_x), len(z_vals)) -> x on Y-axis, z on X-axis
            mat = np.zeros((n_rad, len(valid_planes)), dtype=np.float64)
            for j, p in enumerate(valid_planes):
                px = np.asarray(p["x_axis_um"], dtype=np.float64)
                py = np.asarray(p["profile_x"], dtype=np.float64)
                if px.size >= 2:
                    mat[:, j] = np.interp(common_x, px, py, left=0.0, right=0.0)
            axial_section = {
                "z_mm": z_vals,
                "x_um": [round(float(v), 3) for v in common_x],
                "intensity": [[round(float(v), 6) for v in row] for row in mat],
            }

        # Axial summary stats
        fwhms = [p["fwhm_x_um"] for p in valid_planes if p.get("fwhm_x_um") is not None]
        peaks = [p["peak"] for p in valid_planes if p.get("peak") is not None]
        sidelobes = [p["sidelobe_ratio"] for p in valid_planes if p.get("sidelobe_ratio") is not None]
        max_rings = max((p.get("ring_count", 0) for p in valid_planes), default=0)

        w_um = float(sys_obj.SystemData.Wavelengths.GetWavelength(wave_idx).Wavelength)
        return {
            "config": {
                "start_surface": start_surf,
                "end_surface": end_surf,
                "wave_index": wave_idx,
                "wave_nm": round(w_um * 1000.0, 2),
                "field_index": field_idx,
                "sampling": sampling,
                "beam_type": beam_type_str,
                "waist_mm": waist_mm,
                "init_width_mm": init_width_mm,
                "data_type": data_type_str,
                "output_box_um": output_box_um,
                "z_scan": z_scan,
                "dz_start_mm": dz_start_mm,
                "dz_end_mm": dz_end_mm,
                "num_planes": len(z_offsets),
            },
            "summary": {
                "planes_ok": len(valid_planes),
                "planes_total": len(planes),
                "min_fwhm_um": round(min(fwhms), 4) if fwhms else None,
                "mean_fwhm_um": round(sum(fwhms) / len(fwhms), 4) if fwhms else None,
                "max_peak": round(max(peaks), 6) if peaks else None,
                "mean_sidelobe_ratio": round(sum(sidelobes) / len(sidelobes), 4) if sidelobes else None,
                "max_ring_count": max_rings,
            },
            "planes": planes,
            "axial_section": axial_section,
            "warnings": warnings,
        }


def _send(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> None:
    session = ZemaxEngineSession()
    _send({"event": "ready"})

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        req_id = None
        try:
            req = json.loads(line)
            req_id = req.get("id")
            cmd = str(req.get("cmd", "")).strip()
            params = req.get("params") or {}

            if cmd == "ping":
                _send({"id": req_id, "ok": True, "result": session.info()})
            elif cmd == "connect":
                res = session.connect(mode=str(params.get("mode", "standalone")))
                _send({"id": req_id, "ok": True, "result": res})
            elif cmd == "disconnect":
                res = session.disconnect()
                _send({"id": req_id, "ok": True, "result": res})
            elif cmd == "load_zmx":
                res = session.load_zmx(path=str(params["path"]), label=str(params.get("label", "")))
                _send({"id": req_id, "ok": True, "result": res})
            elif cmd == "core_analysis":
                res = session.core_analysis(params)
                _send({"id": req_id, "ok": True, "result": res})
            elif cmd == "run_pop":
                def _prog(done: int, total: int, msg: str) -> None:
                    _send(
                        {
                            "event": "progress",
                            "id": req_id,
                            "done": done,
                            "total": total,
                            "message": msg,
                        }
                    )

                res = session.run_pop(params, emit_progress=_prog)
                _send({"id": req_id, "ok": True, "result": res})
            elif cmd == "shutdown":
                session.disconnect()
                _send({"id": req_id, "ok": True, "result": {"bye": True}})
                break
            else:
                _send({"id": req_id, "ok": False, "error": f"未知命令: {cmd}"})
        except Exception as exc:
            _send(
                {
                    "id": req_id,
                    "ok": False,
                    "error": str(exc),
                    "traceback": traceback.format_exc(limit=8),
                }
            )


if __name__ == "__main__":
    main()
