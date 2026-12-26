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
import re
import sys
import time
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
    for key in ("ZEMAX_DIR", "OPTICSTUDIO_DIR"):
        env_dir = os.environ.get(key, "").strip()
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
    programs = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    roots = set(programs.glob("*OpticStudio*")) | set(programs.glob("*Zemax*"))
    for root in sorted(roots, key=lambda p: (tuple(map(int, re.findall(r"\d+", p.name))), p.name), reverse=True):
        cands.append(root / "ZOSAPI_NetHelper.dll")
    cands.append(Path(os.environ.get("SystemDrive", "C:") + "/Zemax/ZOSAPI_NetHelper.dll"))
    out: list[Path] = []
    seen: set[str] = set()
    for p in cands:
        key = str(p).lower()
        if key not in seen and p.is_file():
            seen.add(key)
            out.append(p)
    return out


def _safe_float(val: Any) -> float | None:
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except Exception:
        return None


_SURFACE_PARAMS = {
    "standard": 0, "evenasphere": 8, "evenaspheric": 8, "oddasphere": 8,
    "extendedoddasphere": 8, "coordinatebreak": 6, "paraxial": 2,
    "tilted": 2, "toroidal": 2, "axicon": 4,
}
_CONIC_EXEMPT_KINDS = frozenset({"coordinatebreak", "paraxial", "tilted"})


def _canonical_surface_kind(sf: Any) -> str:
    raw = getattr(sf, "Type", None)
    name = str(raw).strip() if raw is not None else ""
    if not name:
        name = str(getattr(sf, "TypeName", "")).strip()
        name = {
            "标准面": "standard", "偶次非球面": "evenasphere", "奇次非球面": "oddasphere",
            "坐标间断": "coordinatebreak", "近轴": "paraxial", "近轴面": "paraxial",
            "倾斜": "tilted", "倾斜面": "tilted", "环面": "toroidal",
        }.get(name, name)
    canon = name.rsplit(".", 1)[-1].lower().replace(" ", "").replace("_", "")
    return {"evenaspheric": "evenasphere"}.get(canon, canon)


def _read_surface_parameter(sf: Any, zosapi: Any, n: int) -> float | None:
    key = f"Par{n}"
    if zosapi is not None and hasattr(sf, "GetSurfaceCell"):
        try:
            column = getattr(zosapi.Editors.LDE.SurfaceColumn, key)
            cell = sf.GetSurfaceCell(column)
            if not getattr(cell, "IsActive", True):
                return None
            integer = "int" in str(getattr(cell, "DataType", "")).lower()
        except Exception:
            return None
        names = ("IntegerValue", "DoubleValue") if integer else ("DoubleValue", "IntegerValue")
        for attr in (*names, "Value"):
            try:
                raw = getattr(cell, attr)
            except Exception:
                continue
            if raw is not None:
                return None if isinstance(raw, bool) else _safe_float(str(raw) if attr == "Value" else raw)
        return None
    for source in ("SurfaceData", None):
        try:
            obj = getattr(sf, source) if source else sf
            raw = getattr(obj, key, None)
        except Exception:
            continue
        if raw is not None:
            return None if isinstance(raw, bool) else _safe_float(raw)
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
    *,
    intensity: bool = True,
) -> dict[str, Any]:
    """Measure peak cuts and full-resolution radial and encircled energy profiles."""
    ny, nx = arr.shape
    finite_arr = np.where(np.isfinite(arr), arr, 0.0)
    peak = float(finite_arr.max()) if finite_arr.size > 0 else 0.0
    xs_arr = min_x_um + np.arange(nx, dtype=np.float64) * dx_um
    ys_arr = min_y_um + np.arange(ny, dtype=np.float64) * dy_um
    iy, ix = np.unravel_index(int(np.argmax(finite_arr)), arr.shape) if peak > 0 else (ny // 2, nx // 2)
    total_sum = float(finite_arr.sum())
    radial = _radial_beam_profile(finite_arr, xs_arr, ys_arr, ix, iy, peak, total_sum, dx_um, dy_um) if intensity else {}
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
            **radial,
        }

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

    sidelobe_ratio = radial.get("first_sidelobe_ratio")
    if sidelobe_ratio is None and rings and not radial.get("is_hollow_ring"):
        sidelobe_ratio = rings[0][1]

    # D4sigma (second-moment beam width) in um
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
        **radial,
    }


def _radial_beam_profile(
    arr: np.ndarray, xs: np.ndarray, ys: np.ndarray, ix: int, iy: int,
    peak: float, total: float, dx: float, dy: float,
) -> dict[str, Any]:
    center = None
    if arr.size and xs[0] <= 0 <= xs[-1] and ys[0] <= 0 <= ys[-1]:
        y_hi = min(max(1, int(np.searchsorted(ys, 0.0))), ys.size - 1)
        rows = slice(max(0, y_hi - 1), y_hi + 1)
        center = float(np.interp(0.0, ys[rows], [np.interp(0.0, xs, row) for row in arr[rows]]))
    peak_r = math.hypot(xs[ix], ys[iy]) if peak > 0 else 0.0
    dr = max(dx, dy)
    is_hollow_ring = False
    radii, intensity, ee_r, ee_frac = [], [], [], []
    fwhm = dark = main_fraction = None
    lobes: list[tuple[float, float]] = []
    if arr.size and dr > 0:
        if peak > 0 and center is not None and center < 0.25 * peak and peak_r > 1.5 * dr:
            r_axis = np.hypot(xs[None, :], ys[:, None])
            delta = np.abs(r_axis - peak_r)
            yy, xx = np.nonzero((delta <= max(1.5 * dr, 0.2 * peak_r)) & (arr >= 0.20 * peak))
            sectors = np.floor(np.arctan2(ys[yy], xs[xx]) * (4 / math.pi)).astype(int) % 8
            ring_bin = delta <= 0.5 * dr
            full_annulus = peak_r + 0.5 * dr <= min(-xs[0], xs[-1], -ys[0], ys[-1])
            is_hollow_ring = np.unique(sectors).size >= 5 or (
                full_annulus and ring_bin.any() and float(arr[ring_bin].mean()) >= 0.25 * peak
            )
        x0, y0 = (0.0, 0.0) if is_hollow_ring else (xs[ix], ys[iy])
        r_map = r_axis if is_hollow_ring else np.hypot(xs[None, :] - x0, ys[:, None] - y0)
        r_max = min(abs(xs[0] - x0), abs(xs[-1] - x0), abs(ys[0] - y0), abs(ys[-1] - y0))
        mask = r_map <= r_max
        # Center the first bin at r=0, so a peak on a grid point is not averaged with its neighbors.
        bins = np.floor(r_map[mask] / dr + 0.5).astype(int)
        counts = np.bincount(bins)
        present = (counts > 0) & (np.arange(counts.size) * dr <= r_max)
        radii = (np.flatnonzero(present) * dr).tolist()
        intensity = (np.bincount(bins, weights=arr[mask])[present] / counts[present]).tolist()
        if not is_hollow_ring and radii and radii[0] == 0 and intensity[0] > 0 and intensity[0] >= 0.5 * max(intensity):
            i0 = intensity[0]
            for k in range(1, len(radii)):
                if intensity[k] <= 0.5 * i0:
                    r_half = np.interp(0.5 * i0, intensity[k - 1:k + 1][::-1], radii[k - 1:k + 1][::-1])
                    fwhm = float(2 * r_half)
                    break
            for k in range(1, len(radii) - 1):
                if intensity[k - 1] >= intensity[k] < intensity[k + 1] and intensity[k] < 0.7 * i0:
                    dark = radii[k]
                    lobes = [
                        (radii[j], intensity[j] / i0)
                        for j in range(k + 1, len(radii) - 1)
                        if intensity[j - 1] < intensity[j] >= intensity[j + 1] and intensity[j] > 0.005 * i0
                    ]
                    break
            if dark is not None and total > 0:
                main_fraction = float(arr[r_map <= dark].sum()) / total
        if total > 0:
            ee_r = np.linspace(0, r_map.max(), 41).tolist()
            ee_frac = [float(arr[r_map <= r].sum()) / total for r in ee_r]

    radial_peak = max(intensity, default=0.0)
    return {
        "center_irradiance": center,
        "peak_irradiance": max(0.0, peak),
        "peak_radius_um": peak_r,
        "is_hollow_ring": bool(is_hollow_ring),
        "radial_r_um": radii,
        "radial_profile": intensity,
        "radial_profile_norm": [v / radial_peak if radial_peak > 0 else 0.0 for v in intensity],
        "main_lobe_fwhm_radial_um": fwhm,
        "first_dark_ring_um": dark,
        "radial_sidelobes": [{"radius_um": r, "ratio": ratio} for r, ratio in lobes],
        "first_sidelobe_radius_um": lobes[0][0] if lobes else None,
        "first_sidelobe_ratio": lobes[0][1] if lobes else None,
        "sidelobe_ratios": sorted((ratio for _, ratio in lobes), reverse=True)[:6],
        "main_lobe_energy_fraction": main_fraction,
        "sidelobe_energy_fraction": round(1.0 - main_fraction, 6) if main_fraction is not None else None,
        "encircled_energy_r_um": ee_r,
        "encircled_energy_frac": ee_frac,
    }


def _summarize_axial_bessel_scan(planes: list[dict[str, Any]], orig_wd_mm: float) -> dict[str, Any]:
    dz = [p["dz_mm"] if "dz_mm" in p else p["z_offset_mm"] for p in planes]
    distances = [orig_wd_mm + offset for offset in dz]
    profiles = [p.get("profile") or {} for p in planes]
    centers = [p.get("center_irradiance") for p in profiles]
    peaks = [p.get("peak_irradiance", p.get("peak")) for p in profiles]
    max_center = max((v for v in centers if v is not None), default=0.0)
    best_signal = centers if max_center > 0 else peaks
    best = max((i for i, v in enumerate(best_signal) if v is not None), key=best_signal.__getitem__, default=None)
    best_profile = profiles[best] if best is not None else {}
    # Sort by physical Z (scans may be descending); do not bridge failed samples at a crossing.
    order = sorted(range(len(planes)), key=distances.__getitem__)
    samples = [(distances[i], centers[i]) for i in order]

    def span(fraction: float) -> tuple[float | None, float | None, bool, bool, bool]:
        if best is None or max_center <= 0 or len(set(distances)) < 2:
            return None, None, False, False, False
        threshold = fraction * max_center

        def qualifies(i: int) -> bool:
            v = samples[i][1]
            return v is not None and v >= threshold

        left = right = order.index(best)
        while left > 0 and qualifies(left - 1):
            left -= 1
        while right + 1 < len(samples) and qualifies(right + 1):
            right += 1

        def boundary(i: int, direction: int) -> tuple[float, bool]:
            z, value = samples[i]
            j = i + direction
            if not 0 <= j < len(samples):
                return z, True
            other_z, other_value = samples[j]
            if other_value is None:
                return z, True  # Missing bracket: the span is only a lower bound.
            return z + (other_z - z) * (value - threshold) / (value - other_value), False

        low, clipped_low = boundary(left, -1)
        high, clipped_high = boundary(right, 1)
        gap = any(qualifies(i) for i in range(len(samples)) if i < left or i > right)
        return low, high, clipped_low, clipped_high, gap

    low, high, clipped_low, clipped_high, gap_half = span(0.5)
    low_1e2, high_1e2, clipped_1e2_low, clipped_1e2_high, gap_1e2 = span(math.exp(-2))
    metrics = {
        "first_dark_ring_um": "first_dark_ring_um",
        "first_sidelobe_ratio": "first_sidelobe_ratio",
        "main_lobe_energy_fraction": "main_lobe_energy_fraction",
        "sidelobe_energy_fraction": "sidelobe_energy_fraction",
    }
    return {
        "axial_dz_mm": dz,
        "axial_working_distance_mm": distances,
        "axial_center_irradiance": centers,
        "axial_peak_irradiance": peaks,
        "axial_fwhm_um": [p.get("main_lobe_fwhm_radial_um") for p in profiles],
        **{f"axial_{k}": [p.get(v) for p in profiles] for k, v in metrics.items()},
        "best_plane_index": best,
        "best_dz_mm": dz[best] if best is not None else None,
        "best_working_distance_mm": distances[best] if best is not None else None,
        "best_center_irradiance": best_profile.get("center_irradiance"),
        "best_main_lobe_fwhm_um": best_profile.get("main_lobe_fwhm_radial_um"),
        **{f"best_{k}": best_profile.get(v) for k, v in metrics.items()},
        "bessel_fwhm_length_mm": high - low if low is not None and high is not None else None,
        "bessel_1e2_length_mm": high_1e2 - low_1e2 if low_1e2 is not None and high_1e2 is not None else None,
        "bessel_fwhm_start_mm": low,
        "bessel_fwhm_end_mm": high,
        "clipped_low": clipped_low,
        "clipped_high": clipped_high,
        "clipped_1e2_low": clipped_1e2_low,
        "clipped_1e2_high": clipped_1e2_high,
        "has_axial_gap": gap_half or gap_1e2,
    }


def _lens_unit_to_mm(sys_obj: Any) -> float:
    try:
        unit = str(sys_obj.SystemData.Units.LensUnits).strip().lower().rsplit(".", 1)[-1]
    except AttributeError:
        return 1.0
    return {
        "mm": 1.0, "millimeters": 1.0, "0": 1.0,
        "cm": 10.0, "centimeters": 10.0, "1": 10.0,
        "in": 25.4, "inches": 25.4, "2": 25.4,
        "m": 1000.0, "meters": 1000.0, "3": 1000.0,
    }.get(unit, 1.0)


def _propagation_sign_before_surface(lde: Any, target_surf_idx: int) -> float:
    mirrors = sum(
        str(getattr(lde.GetSurfaceAt(i), "Material", "")).strip().upper() == "MIRROR"
        for i in range(1, target_surf_idx + 1)
    )
    return -1.0 if mirrors % 2 else 1.0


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
                    "wavelength_um": float(wi.Wavelength),
                    "weight": float(wi.Weight),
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
                    "x": float(fi.X),
                    "y": float(fi.Y),
                    "weight": float(fi.Weight),
                }
            )
        surfaces = []
        complete = ns > 0
        for i in range(ns):
            sf = lde.GetSurfaceAt(i)
            kind = _canonical_surface_kind(sf)
            count = _SURFACE_PARAMS.get(kind, 0)
            params = {}
            for n in range(1, max(4, count) + 1):
                key = f"Par{n}"
                value = _read_surface_parameter(sf, self.zosapi, n)
                if value is not None:
                    params[key] = value
                elif n <= count:
                    complete = False
            try:
                conic = _safe_float(sf.Conic)
            except Exception:
                conic = None
            if kind not in _SURFACE_PARAMS or (conic is None and kind not in _CONIC_EXEMPT_KINDS):
                complete = False
            surfaces.append(
                {
                    "index": i,
                    "type": kind,
                    "comment": str(sf.Comment or ""),
                    "conic": conic,
                    "parameters": params,
                    "radius": _safe_float(sf.Radius),
                    "thickness": _safe_float(sf.Thickness),
                    "material": str(sf.Material or ""),
                    "semi_diameter": _safe_float(sf.SemiDiameter),
                    "is_stop": bool(sf.IsStop),
                }
            )
        ap = sys_obj.SystemData.Aperture
        return {
            "readback_complete": complete,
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
                try:
                    settings = wf.GetSettings()
                    settings = getattr(settings, "__implementation__", settings)
                    settings.Field.SetFieldNumber(field_idx)
                    settings.Wavelength.SetWavelengthNumber(wave_idx)
                except Exception as exc:
                    warnings.append(f"WavefrontMap 视场或波长设置未确认: {exc}")
                wf.ApplyAndWaitForCompletion()
                wr = wf.GetResults()
                if wr.NumberOfDataGrids > 0:
                    arr, dx, dy, min_x, min_y = _read_grid_numpy(wr.GetDataGrid(0))
                    ny, nx = arr.shape
                    xs = min_x + np.arange(nx, dtype=np.float64) * dx
                    ys = min_y + np.arange(ny, dtype=np.float64) * dy
                    mask = np.isfinite(arr)
                    # NaN already defines the pupil. Only trim zero-padded corners otherwise.
                    if arr.size and not np.isnan(arr).any() and arr.any() and not arr[[0, -1]][:, [0, -1]].any():
                        axis_x = np.linspace(-1, 1, nx)
                        axis_y = np.linspace(-1, 1, ny)
                        mask &= axis_x**2 + axis_y[:, None]**2 <= 1.0
                    valid = arr[mask]
                    if valid.size:
                        opd_rms = float(np.std(valid))
                        opd_pv = float(valid.max() - valid.min())
                        summary["opd_rms_waves"] = round(opd_rms, 5)
                        summary["opd_pv_waves"] = round(opd_pv, 5)
                        # Marechal Strehl estimate (valid when OPD RMS < ~0.25 waves)
                        if opd_rms < 0.35:
                            summary["strehl_method"] = "marechal_approx"
                            summary["strehl"] = round(max(0.0, math.exp(-((2.0 * math.pi * opd_rms) ** 2))), 4)
                    ds_arr, step = _downsample_2d(arr, max_dim=96)
                    ds_xs = xs[::step]
                    ds_ys = ys[::step]
                    z_plot = []
                    for r_i in range(ds_arr.shape[0]):
                        row_out = []
                        for c_i in range(ds_arr.shape[1]):
                            rv = float(ds_arr[r_i, c_i])
                            row_out.append(round(rv, 5) if mask[r_i * step, c_i * step] else None)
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
                        summary["strehl_method"] = "huygens_psf"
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

    def research_rays(self, params):
        zos, system = self._require_system()
        fields = system.SystemData.Fields
        f = fields.GetField(params["field"])
        radius = max(math.hypot(fields.GetField(i+1).X, fields.GetField(i+1).Y)
                     for i in range(fields.NumberOfFields)) or 1.0
        pts = params["pupils"]
        count = int(system.LDE.NumberOfSurfaces)
        if count > 128 or not 1 <= len(pts) <= 64 or _lens_unit_to_mm(system) != 1:
            raise ValueError("Unsupported ray geometry or lens units")
        rows = []
        for surf in range(1, count):
            tool = system.Tools.OpenBatchRayTrace()
            try:
                batch = tool.CreateNormUnpol(len(pts)+2, zos.Tools.RayTrace.RaysType.Real, surf)
                for px, py in pts:
                    batch.AddRay(params["wave"], f.X/radius, f.Y/radius, px, py,
                                 getattr(zos.Tools.RayTrace.OPDMode, "None"))
                tool.RunAndWaitForCompletion()
                batch.StartReadingResults()
                for i, (px, py) in enumerate(pts):
                    r = batch.ReadNextResult()
                    if not r[0] or int(r[1]) != i+1:
                        raise ValueError("Incomplete batch trace")
                    err, vig = int(r[2]), int(r[3])
                    xyzlmn = [float(v) for v in r[4:10]] if not err else [None]*6
                    rows.append([px, py, surf, *xyzlmn, err, vig, int(not err and not vig)])
            finally:
                tool.Close()
        return {"rows": rows, "surfaces": count-1}

    def run_huygens_psf_scan(self, params: dict[str, Any], emit_progress: Any = None) -> dict[str, Any]:
        """Run a linear-intensity Huygens PSF at the image plane or at axial offsets."""
        t0 = time.perf_counter()
        zos, sys_obj = self._require_system()
        lde = sys_obj.LDE
        adj_surf_idx = int(lde.NumberOfSurfaces) - 2
        adj_surf = lde.GetSurfaceAt(adj_surf_idx)
        orig_thickness = float(adj_surf.Thickness)
        unit_to_mm = _lens_unit_to_mm(sys_obj)
        prop_sign = _propagation_sign_before_surface(lde, adj_surf_idx)
        orig_wd_mm = orig_thickness * unit_to_mm * prop_sign
        wavelengths = sys_obj.SystemData.Wavelengths
        fields = sys_obj.SystemData.Fields
        wave_idx = max(1, min(int(params.get("wave_index", 1)), int(wavelengths.NumberOfWavelengths)))
        field_idx = max(1, min(int(params.get("field_index", 1)), int(fields.NumberOfFields)))
        pupil_sampling = int(params.get("pupil_sampling", 64))
        image_sampling = int(params.get("image_sampling", 128))
        image_delta = float(params.get("image_delta_um", 0.0))
        normalize = bool(params.get("normalize", False))
        use_centroid = bool(params.get("use_centroid", False))
        z_scan = bool(params.get("z_scan", True))
        dz_start = float(params.get("dz_start_mm", -5.0))
        dz_end = float(params.get("dz_end_mm", 5.0))
        num_planes = max(1, min(int(params.get("num_planes", 11)), 51)) if z_scan else 1
        offsets = np.linspace(dz_start, dz_end, num_planes).tolist() if num_planes > 1 else [0.0]
        cancel_path = Path(params["cancel_file"]) if params.get("cancel_file") else None
        planes: list[dict[str, Any]] = []
        warnings: list[str] = []
        coarse = truncated = False
        if num_planes > 1 and normalize:
            warnings.append("已逐平面归一化，轴向光强与有效长度不能用于比较实际峰值变化。")
        if num_planes > 1 and use_centroid:
            warnings.append("已使用各面质心为原点，轴向曲线不代表固定光轴上的光强。")

        hp = sys_obj.Analyses.New_HuygensPsf()
        try:
            hps = zos.Analysis.Settings.Psf.IAS_HuygensPsf(hp.GetSettings())
            hps.PupilSampleSize = self._sample_enum_analysis(pupil_sampling)
            hps.ImageSampleSize = self._sample_enum_analysis(image_sampling)
            hps.Wavelength.SetWavelengthNumber(wave_idx)
            hps.Field.SetFieldNumber(field_idx)
            if hasattr(hps, "Type"):
                hps.Type = zos.Analysis.Settings.HuygensPsfTypes.Linear
            if hasattr(hps, "ShowAsType"):
                hps.ShowAsType = zos.Analysis.HuygensShowAsTypes.Surface
            hps.Normalize = normalize
            if hasattr(hps, "UseCentroid"):
                hps.UseCentroid = use_centroid
            if image_delta > 0 and hasattr(hps, "ImageDelta"):
                hps.ImageDelta = image_delta
            for idx, dz in enumerate(offsets):
                if cancel_path is not None and cancel_path.exists():
                    warnings.append(f"用户已取消（已完成 {idx}/{num_planes} 个平面）")
                    break
                thickness = orig_thickness + dz * prop_sign / unit_to_mm
                if num_planes > 1:
                    adj_surf.Thickness = thickness
                hp.ApplyAndWaitForCompletion()
                hr = hp.GetResults()
                plane: dict[str, Any] = {
                    "index": idx, "dz_mm": dz, "working_distance_mm": orig_wd_mm + dz,
                    "signed_thickness_mm": thickness * unit_to_mm,
                    "ok": hr.NumberOfDataGrids > 0,
                }
                if plane["ok"]:
                    arr, dx, dy, min_x, min_y = _read_grid_numpy(hr.GetDataGrid(0))
                    if params.get("research_raw") and num_planes == 1:
                        if not np.isfinite(arr).all():
                            raise ValueError("Non-finite research grid")
                        if (hps.PupilSampleSize != self._sample_enum_analysis(pupil_sampling) or
                                hps.ImageSampleSize != self._sample_enum_analysis(image_sampling) or
                                bool(hps.Normalize) != normalize):
                            raise ValueError("Research PSF sampling readback mismatch")
                        return {"config": dict(field_index=field_idx, wave_index=wave_idx,
                                               normalize=normalize, pupil_sampling=pupil_sampling,
                                               image_sampling=image_sampling),
                                "planes": [{"x_um": (min_x+dx*np.arange(arr.shape[1])).tolist(),
                                            "y_um": (min_y+dy*np.arange(arr.shape[0])).tolist(),
                                            "z": arr.tolist(), "working_distance_mm":orig_wd_mm}]}
                    prof = _analyze_beam_profile_um(arr, dx, dy, min_x, min_y)
                    ds_arr, step = _downsample_2d(arr, max_dim=96)
                    ny, nx = arr.shape
                    plane.update({
                        "nx": int(ds_arr.shape[1]), "ny": int(ds_arr.shape[0]),
                        "dx_um": dx, "dy_um": dy, "box_um": nx * dx,
                        "x_um": [min_x + i * dx for i in range(0, nx, step)],
                        "y_um": [min_y + j * dy for j in range(0, ny, step)],
                        "z": np.where(np.isfinite(ds_arr), ds_arr, 0.0).tolist(),
                        "profile": prof,
                    })
                    fwhm = prof["main_lobe_fwhm_radial_um"]
                    coarse |= fwhm is not None and fwhm < 3 * max(dx, dy)
                    edge_x, edge_y = max(1, nx // 20), max(1, ny // 20)
                    finite = np.where(np.isfinite(arr), arr, 0.0)
                    total = finite.sum()
                    truncated |= bool(total > 0 and finite[edge_y:-edge_y, edge_x:-edge_x].sum() < 0.85 * total)
                else:
                    msgs = [str(hr.GetMessageAt(m).Text) for m in range(int(hr.NumberOfMessages))]
                    plane["messages"] = msgs
                    warnings.append(f"dz={dz:+.4f} mm: {'; '.join(msgs) or '未返回 Huygens PSF 数据网格'}")
                planes.append(plane)
                if emit_progress is not None:
                    emit_progress(idx + 1, num_planes, f"已完成 PSF 平面 {idx + 1}/{num_planes} (dz={dz:+.3f} mm)")
        finally:
            try:
                adj_surf.Thickness = orig_thickness
            except Exception as exc:
                raise RuntimeError("Zemax restore failed") from exc
            finally:
                hp.Close()

        axial = _summarize_axial_bessel_scan(planes, orig_wd_mm)
        if coarse:
            warnings.append("部分平面的主瓣 FWHM 小于 3 个像面像素；请减小像面间距并提高采样。")
        if truncated:
            warnings.append("部分平面的外缘能量超过 15%；像面窗口可能截断旁瓣，请扩大窗口。")
        if axial["clipped_low"] or axial["clipped_high"] or axial["clipped_1e2_low"] or axial["clipped_1e2_high"]:
            warnings.append("轴向半高或 1/e² 阈值未被完整包围；显示的有效长度仅为下界，请扩大扫描范围或补测缺失平面。")
        return {
            "engine": "zemax_huygens_psf",
            "model_label": self.loaded_label,
            "orig_thickness_mm": orig_thickness * unit_to_mm,
            "orig_working_distance_mm": abs(orig_thickness) * unit_to_mm,
            "z_scan": z_scan,
            "config": {
                "wave_index": wave_idx, "field_index": field_idx,
                "pupil_sampling": pupil_sampling, "image_sampling": image_sampling,
                "image_delta_um": image_delta, "normalize": normalize, "use_centroid": use_centroid,
                "z_scan": z_scan, "dz_start_mm": dz_start, "dz_end_mm": dz_end, "num_planes": num_planes,
            },
            "summary": {"planes_ok": sum(p["ok"] for p in planes), "planes_total": len(planes)},
            "planes": planes,
            "best_plane_index": axial["best_plane_index"],
            "axial_summary": axial,
            "warnings": warnings,
            "elapsed_s": round(time.perf_counter() - t0, 3),
        }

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
        unit_to_mm = _lens_unit_to_mm(sys_obj)
        prop_sign = _propagation_sign_before_surface(lde, adj_surf_idx)
        orig_wd_mm = orig_thickness * unit_to_mm * prop_sign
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
                    thickness = orig_thickness + dz * prop_sign / unit_to_mm
                    if z_scan:
                        adj_surf.Thickness = thickness
                    plane = {
                        "index": idx, "z_offset_mm": dz,
                        "thickness_mm": round(thickness * unit_to_mm, 6),
                        "signed_thickness_mm": thickness * unit_to_mm,
                        "working_distance_mm": orig_wd_mm + dz,
                    }
                    pop.ApplyAndWaitForCompletion()
                    pr = pop.GetResults()
                    msgs = [str(pr.GetMessageAt(m).Text) for m in range(int(pr.NumberOfMessages))]
                    if pr.NumberOfDataGrids > 0:
                        arr, dx_mm, dy_mm, min_x_mm, min_y_mm = _read_grid_numpy(pr.GetDataGrid(0))
                        dx_um = dx_mm * 1000.0
                        dy_um = dy_mm * 1000.0
                        min_x_um = min_x_mm * 1000.0
                        min_y_um = min_y_mm * 1000.0
                        if params.get("research_raw") and not z_scan:
                            if not np.isfinite(arr).all():
                                raise ValueError("Non-finite research POP grid")
                            return {"config": {"field_index": field_idx, "wave_index": wave_idx,
                                                "sampling": sampling, "data_type": data_type_str},
                                    "planes": [{"x_um": (min_x_um+dx_um*np.arange(arr.shape[1])).tolist(),
                                                "y_um": (min_y_um+dy_um*np.arange(arr.shape[0])).tolist(),
                                                "z": arr.tolist(), "messages": msgs,
                                                "working_distance_mm":orig_wd_mm}]}
                        prof = _analyze_beam_profile_um(
                            arr, dx_um, dy_um, min_x_um, min_y_um, intensity=data_type_str == "irradiance",
                        )
                        # Downsample 2D grid for fast web rendering while preserving exact full-res metrics
                        ds_arr, step = _downsample_2d(arr, max_dim=112)
                        xs_ds = [round(min_x_um + i * dx_um, 4) for i in range(0, arr.shape[1], step)]
                        ys_ds = [round(min_y_um + j * dy_um, 4) for j in range(0, arr.shape[0], step)]
                        planes.append(
                            {
                                **plane,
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
                                **({"profile": prof} if data_type_str == "irradiance" else {}),
                            }
                        )
                    else:
                        msg_txt = "; ".join(msgs) if msgs else "未返回 POP 数据网格"
                        warnings.append(f"z={dz:+.4f} mm: {msg_txt}")
                        planes.append(
                            {
                                **plane,
                                "ok": False,
                                "messages": msgs,
                            }
                        )
                    if emit_progress is not None:
                        emit_progress(idx + 1, total_steps, f"已完成 POP 平面 {idx + 1}/{total_steps} (dz={dz:+.3f} mm)")
            finally:
                pop.Close()
        finally:
            restore_error = None
            try:
                adj_surf.Thickness = orig_thickness
            except Exception as exc:
                restore_error = exc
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
                except Exception as exc:
                    restore_error = exc
            if restore_error:
                raise RuntimeError("Zemax restore failed") from restore_error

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
            "orig_thickness_mm": orig_thickness * unit_to_mm,
            "orig_working_distance_mm": abs(orig_thickness) * unit_to_mm,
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
            "axial_summary": _summarize_axial_bessel_scan(planes, orig_wd_mm),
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
            elif cmd == "research_rays":
                res = session.research_rays(params)
                _send({"id": req_id, "ok": True, "result": res})
            elif cmd == "core_analysis":
                res = session.core_analysis(params)
                _send({"id": req_id, "ok": True, "result": res})
            elif cmd in ("run_pop", "run_huygens_psf"):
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

                run_scan = session.run_pop if cmd == "run_pop" else session.run_huygens_psf_scan
                res = run_scan(params, emit_progress=_prog)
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
