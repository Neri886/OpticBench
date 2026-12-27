"""Persistent warm LensBench MCP stdio worker & automated sweep engine."""

from __future__ import annotations

from contextlib import contextmanager
import copy
import hashlib
import json
import os
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import numpy as np

from . import __version__
from .compiler import (CompiledBench, canonical_focal_param, compile_bench, focal_length_mm,
                       make_air_baseline_spec, materialize_active_bench, wall_is_tilted)
from .errors import record_error
from .metrics import MetricContext, MetricRegistry, get_default_registry
from .metrics.extraction import _extract_ee_radius_um, _valid_num
from .models import BenchSpec, PlotOptions, SweepAxis, SweepRequest
from .plotting import compute_layout_data, compute_spot_data

DEFAULT_LB_EXE = Path(os.environ.get("LENSBENCH_EXE") or shutil.which("lb.exe") or "lb.exe")

# Capability matrix: which metrics are valid under afocal mode
AFOCAL_BLOCKED_METRICS = {
    "huygens_psf_peak",
    "huygens_main_lobe_um",
    "encircled_80_um",
    "encircled_99_um",
    "relative_illumination",
    "focal_shift_um",
}


class LensBenchMcpWorker:
    """Single-writer persistent `lb.exe mcp` client with watchdog auto-restart."""

    def __init__(
        self,
        workspace_root: Path,
        lb_exe: Path = DEFAULT_LB_EXE,
        *,
        breaker_cooldown_s: float = 60.0,
        init_timeout_s: float | None = None,
    ):
        self.workspace_root = workspace_root.resolve()
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        self.lb_exe = lb_exe
        self._lock = threading.Lock()
        self._generation = 0
        self._proc: subprocess.Popen[str] | None = None
        self._req_id = 0
        self.server_info: dict[str, Any] = {}
        self.started_at: float | None = None
        self._warming: bool = False
        self._warmup_started_at: float | None = None
        self._breaker_cooldown_s = max(5.0, float(breaker_cooldown_s))
        env_init_t = os.environ.get("LENSBENCH_INIT_TIMEOUT_S", "").strip()
        default_init_t = float(env_init_t) if env_init_t else 70.0
        self._init_timeout_s = max(2.0, float(init_timeout_s if init_timeout_s is not None else default_init_t))
        self._breaker_until: float = 0.0
        self._breaker_reason: str = ""
        self._owner_local = threading.local()
        self._active_owner: str | None = None
        self._active_owner_lock = threading.Lock()

    @contextmanager
    def track_owner(self, owner_id: str | None):
        """Tag LensBench calls issued by this thread so cancellation only aborts matching work."""
        prev = getattr(self._owner_local, "owner_id", None)
        self._owner_local.owner_id = owner_id
        try:
            yield
        finally:
            self._owner_local.owner_id = prev

    def warmup_status(self) -> dict[str, Any]:
        warming = self._warming
        elapsed = (
            round(max(0.0, time.monotonic() - self._warmup_started_at), 1)
            if (warming and self._warmup_started_at is not None)
            else 0.0
        )
        return {"warming": warming, "elapsed_s": elapsed}

    def is_breaker_open(self) -> tuple[bool, str]:
        rem = self._breaker_until - time.monotonic()
        if rem > 0:
            return True, f"LensBench 引擎已熔断（剩余 {int(rem) + 1}s 冷却）：{self._breaker_reason}"
        return False, ""

    def reset_breaker(self) -> None:
        self._breaker_until = 0.0
        self._breaker_reason = ""

    def _trip_breaker_locked(self, reason: str) -> None:
        self._breaker_reason = (reason or "LensBench 引擎不可用")[:240]
        self._breaker_until = time.monotonic() + self._breaker_cooldown_s

    def set_executable(self, lb_exe: Path | str | None) -> None:
        """Hot-switch the LensBench executable path and reset worker state/breaker."""
        new_path = Path(str(lb_exe).strip().strip('"')) if lb_exe else Path("")
        with self._lock:
            if str(new_path) != str(self.lb_exe):
                self._stop_locked()
                self.lb_exe = new_path
                self.server_info = {}
                self.started_at = None
            self.reset_breaker()

    def _start_locked(self) -> None:
        tripped, msg = self.is_breaker_open()
        if tripped:
            raise RuntimeError(msg)
        self._stop_locked()
        if not str(self.lb_exe) or not self.lb_exe.is_file():
            reason = (
                f"未找到 LensBench 可执行文件: {self.lb_exe}"
                if str(self.lb_exe)
                else "未配置或未在本机扫描到 LensBench (lb.exe)，请点击顶部状态栏「扫描本机」"
            )
            self._trip_breaker_locked(reason)
            raise RuntimeError(reason)
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        self._warming = True
        self._warmup_started_at = time.monotonic()
        try:
            proc = subprocess.Popen(
                [str(self.lb_exe), "mcp", "--root", str(self.workspace_root)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=creationflags,
            )
            self._generation += 1
            self._proc = proc

            def _drain_stderr() -> None:
                try:
                    assert proc.stderr is not None
                    for _ in proc.stderr:
                        pass
                except Exception:
                    pass

            threading.Thread(target=_drain_stderr, daemon=True).start()
            self._req_id = 0
            try:
                resp = self._rpc_locked(
                    "initialize",
                    {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "opticbench", "version": __version__},
                    },
                    timeout=self._init_timeout_s,
                )
            except Exception as exc:
                self._trip_breaker_locked(str(exc))
                raise
            self.server_info = resp.get("result", {}).get("serverInfo", {})
            self._notify_locked("notifications/initialized")
            self.started_at = time.time()
            self.reset_breaker()
        finally:
            self._warming = False
            self._warmup_started_at = None

    def _stop_locked(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=3)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None

    def _ensure_alive_locked(self) -> None:
        if self._proc is None or self._proc.poll() is not None:
            self._start_locked()

    def _notify_locked(self, method: str, params: dict[str, Any] | None = None) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self._proc.stdin.flush()

    def _rpc_locked(self, method: str, params: dict[str, Any] | None = None, timeout: float = 120.0) -> dict[str, Any]:
        assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
        self._req_id += 1
        req_id = self._req_id
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        self._proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self._proc.stdin.flush()

        result_holder: list[dict[str, Any]] = []
        err_holder: list[Exception] = []

        proc = self._proc
        stdout, gen = proc.stdout, self._generation

        def _reader() -> None:
            try:
                while self._generation == gen and self._proc is proc:
                    line = stdout.readline()
                    if not line:
                        err_holder.append(RuntimeError("LensBench MCP 进程意外退出"))
                        return
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        payload = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if payload.get("id") == req_id:
                        result_holder.append(payload)
                        return
            except Exception as exc:
                err_holder.append(exc)

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        t.join(timeout=timeout)
        if t.is_alive():
            self._stop_locked()
            raise TimeoutError(f"LensBench MCP 调用 {method} 超时 ({timeout}s)，引擎已自动重启")
        if err_holder:
            self._stop_locked()
            raise err_holder[0]
        if not result_holder:
            self._stop_locked()
            raise RuntimeError("LensBench MCP 未返回有效响应")
        return result_holder[0]

    def warmup(self, force: bool = True) -> dict[str, Any]:
        with self._lock:
            if force:
                self.reset_breaker()
            self._ensure_alive_locked()
            return {"ok": True, "serverInfo": self.server_info, "started_at": self.started_at}

    def abort_inflight(self, owner_id: str | None = None) -> bool:
        """Terminate a wedged lb.exe call ONLY if it belongs to `owner_id` (and not during cold warmup)."""
        if self._warming:
            return False
        with self._active_owner_lock:
            cur_owner = self._active_owner
            if owner_id is not None and cur_owner != owner_id:
                return False
            if owner_id is None and cur_owner is not None:
                return False
            proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=1.5)
                except Exception:
                    proc.kill()
                return True
            except Exception:
                return False
        return False

    def close(self) -> None:
        with self._lock:
            self._stop_locked()

    def call_tool_raw(self, name: str, arguments: dict[str, Any] | None = None, timeout: float = 25.0) -> dict[str, Any]:
        caller_owner = getattr(self._owner_local, "owner_id", None)
        with self._lock:
            self._ensure_alive_locked()
            with self._active_owner_lock:
                self._active_owner = caller_owner
            try:
                resp = self._rpc_locked(
                    "tools/call",
                    {"name": name, "arguments": arguments or {}},
                    timeout=timeout,
                )
            finally:
                with self._active_owner_lock:
                    self._active_owner = None
            if "error" in resp:
                raise RuntimeError(f"MCP error ({name}): {resp['error']}")
            return resp.get("result", {})

    @staticmethod
    def parse_mcp_result(result: dict[str, Any]) -> dict[str, Any]:
        """Extract structuredContent / JSON text / images from an MCP tool result."""
        out: dict[str, Any] = {
            "isError": bool(result.get("isError", False)),
            "text": "",
            "data": None,
            "evidence": None,
            "images": [],
        }
        sc = result.get("structuredContent")
        if isinstance(sc, dict):
            out["data"] = sc.get("data", sc)
            out["evidence"] = sc.get("evidence") or (sc.get("data", {}).get("evidence") if isinstance(sc.get("data"), dict) else None)
            if isinstance(sc.get("text"), str):
                out["text"] = sc["text"]

        texts: list[str] = []
        for item in result.get("content", []):
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if itype == "text":
                txt = item.get("text", "")
                texts.append(txt)
                if out["data"] is None:
                    try:
                        parsed = json.loads(txt)
                        if isinstance(parsed, dict):
                            out["data"] = parsed.get("data", parsed)
                            if parsed.get("evidence"):
                                out["evidence"] = parsed["evidence"]
                    except json.JSONDecodeError:
                        pass
            elif itype == "image":
                out["images"].append(
                    {"mimeType": item.get("mimeType", "image/png"), "data": item.get("data", "")}
                )
        if not out["text"] and texts:
            out["text"] = "\n".join(texts)
        return out

    def run_session_batch(self, lens_text: str, job_dir: Path, calls: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
        """Atomically write isolated job model.lens, open it in MCP, and run a batch of tools under single-writer lock."""
        job_dir.mkdir(parents=True, exist_ok=True)
        lens_path = job_dir / "model.lens"
        lens_path.write_text(lens_text, encoding="utf-8")
        rel_lens = lens_path.resolve().relative_to(self.workspace_root).as_posix()

        with self._lock:
            self._ensure_alive_locked()
            open_res = self._rpc_locked("tools/call", {"name": "open", "arguments": {"path": rel_lens}})
            parsed_open = self.parse_mcp_result(open_res.get("result", {}))
            if parsed_open["isError"]:
                raise RuntimeError(f"LensBench 打开光路失败: {parsed_open['text']}")

            outputs: list[dict[str, Any]] = []
            for tool_name, tool_args in calls:
                # Normalize any output file path relative to workspace_root
                args_copy = dict(tool_args)
                if "out" in args_copy and args_copy["out"]:
                    p = Path(args_copy["out"])
                    if p.is_absolute():
                        args_copy["out"] = p.resolve().relative_to(self.workspace_root).as_posix()
                res = self._rpc_locked("tools/call", {"name": tool_name, "arguments": args_copy})
                outputs.append(self.parse_mcp_result(res.get("result", {})))
            return outputs


def _extract_scalar_from_analysis(
    metric: str,
    results_map: dict[str, dict[str, Any]],
    field_index: int = 0,
    mtf_freq: float = 30.0,
) -> float | None:
    """Extract clean scalar value from LensBench structured analysis outputs."""
    def _first_num(obj: Any, keys: list[str]) -> float | None:
        if isinstance(obj, dict):
            for k in keys:
                if k in obj and _valid_num(obj[k]):
                    return float(obj[k])
        return None

    if metric == "effl_mm":
        d = (results_map.get("paraxial") or {}).get("data") or {}
        return _first_num(d, ["EFFL", "effl"])

    if metric == "bfl_mm":
        d = (results_map.get("paraxial") or {}).get("data") or {}
        return _first_num(d, ["BFL", "bfl"])

    if metric == "totr_mm":
        d = (results_map.get("paraxial") or {}).get("data") or {}
        return _first_num(d, ["TOTR", "totr"])

    if metric == "fno":
        d = (results_map.get("paraxial") or {}).get("data") or {}
        return _first_num(d, ["FNO", "fno"])

    if metric in ("rms_spot_um", "geo_spot_um"):
        d = (results_map.get("spot") or {}).get("data") or {}
        poly_key = "poly_rms" if metric == "rms_spot_um" else "poly_geo"
        arr = d.get(poly_key)
        if isinstance(arr, list) and arr:
            idx = min(field_index, len(arr) - 1)
            if isinstance(arr[idx], (int, float)):
                return float(arr[idx])
        mat_key = "rms" if metric == "rms_spot_um" else "geo"
        mat = d.get(mat_key)
        if isinstance(mat, list) and mat:
            row = mat[min(field_index, len(mat) - 1)]
            if isinstance(row, list) and row and isinstance(row[0], (int, float)):
                return float(row[0])
        return _first_num(d, ["rms_um", "max_rms_um"] if metric == "rms_spot_um" else ["geo_um", "max_geo_um"])

    if metric in ("strehl", "psf_peak", "psf_airy_um"):
        d = (results_map.get("psf") or {}).get("data") or {}
        if metric == "psf_airy_um":
            return _first_num(d, ["airy_um", "airy_radius_um"])
        return _first_num(d, ["strehl"] if metric == "strehl" else ["peak", "peak_intensity", "strehl"])

    if metric in ("huygens_psf_peak", "huygens_main_lobe_um"):
        d = (results_map.get("huygens_psf") or {}).get("data") or {}
        if metric == "huygens_psf_peak":
            return _first_num(d, ["strehl", "peak", "peak_intensity"])
        xs = d.get("x_um")
        grid = d.get("psf")
        if isinstance(xs, list) and isinstance(grid, list) and grid and isinstance(grid[0], list):
            arr2d = np.asarray(grid, dtype=float)
            xarr = np.asarray(xs, dtype=float)
            r_idx, c_idx = np.unravel_index(int(np.argmax(arr2d)), arr2d.shape)
            row = arr2d[r_idx, :]
            pk = float(row[c_idx])
            if pk > 0 and len(xarr) == len(row):
                right = row[c_idx:]
                below = np.where(right < 0.01 * pk)[0]
                if len(below) > 0:
                    return float(abs(xarr[c_idx + int(below[0])] - xarr[c_idx]))
        return _first_num(d, ["airy_um", "airy_radius_um", "fwhm_um"])

    if metric in ("mtf_t", "mtf_s"):
        d = (results_map.get("mtf") or {}).get("data") or {}
        is_t = metric == "mtf_t"
        # Check summary table first (LensBench `mtf` with `freqs=[f]` returns `table`)
        tbl = d.get("table")
        if isinstance(tbl, list) and tbl:
            # Match field_index (0-based) or take first matching row
            row = tbl[min(field_index, len(tbl) - 1)]
            if isinstance(row, dict):
                v = _first_num(row, ["tan", "T", "t", "mtf_t"] if is_t else ["sag", "S", "s", "mtf_s"])
                if v is not None:
                    return v
        # Fallback: interpolate from `freq` + `fields[i]` curves
        freqs = d.get("freq") or d.get("freqs")
        fields = d.get("fields")
        if isinstance(freqs, list) and isinstance(fields, list) and fields:
            fobj = fields[min(field_index, len(fields) - 1)]
            if isinstance(fobj, dict):
                vals = fobj.get("tan" if is_t else "sag") or fobj.get("t" if is_t else "s") or fobj.get("T" if is_t else "S")
                if isinstance(vals, list) and len(vals) == len(freqs) and freqs:
                    return float(np.interp(mtf_freq, np.asarray(freqs, dtype=float), np.asarray(vals, dtype=float)))
        return None

    if metric in ("field_curvature_t_mm", "field_curvature_s_mm", "astigmatism_mm", "distortion_pct"):
        d = (results_map.get("field_curvature") or {}).get("data") or {}
        tan_mat = d.get("tan")
        sag_mat = d.get("sag")
        dist_arr = d.get("distortion")
        if metric == "distortion_pct":
            if isinstance(dist_arr, list) and dist_arr:
                # Could be list of floats or list of lists
                flat = dist_arr[0] if isinstance(dist_arr[0], list) else dist_arr
                nums = [float(x) for x in flat if isinstance(x, (int, float))]
                if nums:
                    return max(nums, key=abs)
            return _first_num(d, ["max_distortion_pct", "max_abs_distortion_pct"])

        def _pick_curve_end(mat: Any) -> float | None:
            if not isinstance(mat, list) or not mat:
                return None
            curve = mat[0] if isinstance(mat[0], list) else mat
            nums = [float(x) for x in curve if isinstance(x, (int, float))]
            return nums[-1] if nums else None

        tv = _pick_curve_end(tan_mat)
        sv = _pick_curve_end(sag_mat)
        if metric == "field_curvature_t_mm":
            return tv
        if metric == "field_curvature_s_mm":
            return sv
        if metric == "astigmatism_mm" and tv is not None and sv is not None:
            return abs(tv - sv)
        return None

    if metric == "focal_shift_um":
        d = (results_map.get("focal_shift") or {}).get("data") or {}
        v = _first_num(d, ["range_um", "max_shift_um", "peak_to_valley_um", "span_um"])
        if v is not None:
            return v
        shifts = d.get("shift_um")
        if isinstance(shifts, list) and shifts:
            nums = [float(x) for x in shifts if isinstance(x, (int, float))]
            if nums:
                return float(max(nums) - min(nums))
        return None

    if metric in ("wavefront_rms_waves", "wavefront_pv_waves"):
        key = "rms" if metric == "wavefront_rms_waves" else "pv"
        wf = (results_map.get("wavefront") or {}).get("data") or {}
        direct = _first_num(wf, [key, f"{key}_waves"])
        if direct is not None:
            return direct
        d = (results_map.get("zernike") or {}).get("data") or {}
        return _first_num(d, [f"{key}_waves", f"{key}_wave", f"opd_{key}_waves",
                              f"{key}_centroid", key, f"{key}_chief"])

    if metric in ("encircled_80_um", "encircled_99_um"):
        d = (results_map.get("encircled_energy") or {}).get("data") or {}
        return _extract_ee_radius_um(d, field_index, 0.80 if metric == "encircled_80_um" else 0.99)

    if metric == "relative_illumination":
        d = (results_map.get("relative_illumination") or {}).get("data") or {}
        v = _first_num(d, ["min_ri", "min_relative_illumination", "edge_ri"])
        if v is not None:
            return v
        ri_arr = d.get("ri")
        if isinstance(ri_arr, list) and ri_arr:
            nums = [float(x) for x in ri_arr if isinstance(x, (int, float))]
            if nums:
                return float(min(nums))
        return None

    return None


def read_axis_value(spec: BenchSpec, axis: SweepAxis) -> float | None:
    """Read current nominal scalar value for `axis` from `spec` (for Δ offset display)."""
    try:
        if axis.target == "source":
            if axis.param == "wavelength_um":
                return float(spec.source.wavelengths_um[spec.source.primary_index])
            if axis.param == "aperture_value":
                return float(spec.source.aperture_value)
            if axis.param == "object_distance_mm" and isinstance(spec.source.object_distance_mm, (int, float)):
                return float(spec.source.object_distance_mm)
        elif axis.target == "image_plane" and axis.param == "distance_mm":
            return float(spec.image_plane.distance_mm)
        elif axis.target == "chamber":
            ch = spec.image_plane.chamber
            m = {
                "air_gap_before_mm": ch.air_gap_before_mm,
                "wall.thickness_mm": ch.wall.thickness_mm,
                "wall.tilt_x_deg": ch.wall.tilt_x_deg,
                "wall.tilt_y_deg": ch.wall.tilt_y_deg,
                "custom_medium_nd": ch.custom_medium_nd,
                "depth_in_medium_mm": ch.depth_in_medium_mm,
            }
            if axis.param in m:
                return float(m[axis.param])
        elif axis.target == "element":
            el = next((e for e in spec.elements if e.id == axis.element_id), None)
            if el is None:
                return None
            if axis.param == "spacing_before_mm":
                return float(el.spacing_before_mm)
            pose_map = {
                "pose.dx_mm": el.pose.dx_mm,
                "pose.dy_mm": el.pose.dy_mm,
                "pose.tx_deg": el.pose.tx_deg,
                "pose.ty_deg": el.pose.ty_deg,
                "pose.tz_deg": el.pose.tz_deg,
            }
            if axis.param in pose_map:
                return float(pose_map[axis.param])
            if axis.param.startswith("params."):
                pk = axis.param.split(".", 1)[1]
                if pk in ("f_mm", "efl_mm") and canonical_focal_param(el.kind):
                    return focal_length_mm(el)
                if pk in el.params and isinstance(el.params[pk], (int, float)):
                    return float(el.params[pk])
    except Exception:
        return None
    return None


SWEEP_VALID_PARAMS: dict[str, tuple[str, ...]] = {
    "source": ("wavelength_um", "aperture_value", "object_distance_mm"),
    "image_plane": ("distance_mm",),
    "chamber": ("air_gap_before_mm", "depth_in_medium_mm", "wall.thickness_mm", "wall.tilt_x_deg",
                "wall.tilt_y_deg", "custom_medium_nd"),
    "element": ("spacing_before_mm", "pose.dx_mm", "pose.dy_mm", "pose.tx_deg", "pose.ty_deg", "pose.tz_deg",
                "params.f_mm", "params.efl_mm", "params.base_angle_deg"),
}


def validate_sweep_param(spec: BenchSpec, target: str, param: str, element_id: str | None) -> None:
    valid = SWEEP_VALID_PARAMS.get(target, ())
    hint = f"可选参数: {', '.join(valid)}" if valid else f"可选目标: {', '.join(SWEEP_VALID_PARAMS)}"
    if param not in valid:
        raise ValueError(f"不支持的扫描参数: {target}.{param}；{hint}")
    if target == "element":
        el = next((e for e in spec.elements if e.id == element_id), None)
        if el is None:
            raise ValueError(f"未找到元件 {element_id}；{hint}")
        if param in ("params.f_mm", "params.efl_mm") and not canonical_focal_param(el.kind):
            raise ValueError(f"{el.kind} 不支持焦距扫描；{hint}")


def apply_axis_value(spec: BenchSpec, axis: SweepAxis, value: float) -> BenchSpec:
    """Return a mutated copy of BenchSpec with a single sweep axis set to `value`."""
    validate_sweep_param(spec, axis.target, axis.param, axis.element_id)
    try:
        return _apply_axis_value(spec, axis, value)
    except ValueError as exc:
        raise ValueError(f"{exc}；可选参数: {', '.join(SWEEP_VALID_PARAMS[axis.target])}") from exc


def _apply_axis_value(spec: BenchSpec, axis: SweepAxis, value: float) -> BenchSpec:
    s = copy.deepcopy(spec)
    if axis.target == "source":
        if axis.param == "wavelength_um":
            s.source.wavelengths_um[s.source.primary_index] = float(value)
        elif axis.param == "aperture_value":
            s.source.aperture_value = float(value)
        elif axis.param == "object_distance_mm":
            s.source.object_distance_mm = float(value)
    elif axis.target == "image_plane":
        if axis.param == "distance_mm":
            s.image_plane.auto_focus = False
            s.image_plane.distance_mm = float(value)
    elif axis.target == "chamber":
        ch = s.image_plane.chamber
        if axis.param == "air_gap_before_mm":
            ch.air_gap_before_mm = float(value)
        elif axis.param == "wall.thickness_mm":
            ch.wall.thickness_mm = float(value)
        elif axis.param == "wall.tilt_x_deg":
            ch.wall.tilt_x_deg = float(value)
        elif axis.param == "wall.tilt_y_deg":
            ch.wall.tilt_y_deg = float(value)
        elif axis.param == "custom_medium_nd":
            ch.medium = "custom"
            ch.custom_medium_nd = float(value)
        elif axis.param == "depth_in_medium_mm":
            s.image_plane.auto_focus = False
            ch.depth_in_medium_mm = float(value)
    elif axis.target == "element":
        el = next(e for e in s.elements if e.id == axis.element_id)
        if axis.param == "spacing_before_mm":
            el.spacing_before_mm = float(value)
        elif axis.param == "pose.dx_mm":
            el.pose.dx_mm = float(value)
        elif axis.param == "pose.dy_mm":
            el.pose.dy_mm = float(value)
        elif axis.param == "pose.tx_deg":
            el.pose.tx_deg = float(value)
        elif axis.param == "pose.ty_deg":
            el.pose.ty_deg = float(value)
        elif axis.param == "pose.tz_deg":
            el.pose.tz_deg = float(value)
        elif axis.param in ("params.f_mm", "params.efl_mm") and (key := canonical_focal_param(el.kind)):
            el.params.pop("efl_mm" if key == "f_mm" else "f_mm", None)
            el.params[key] = float(value)
            focal_length_mm(el)  # Validate before accepting the sweep point.
        elif axis.param == "params.base_angle_deg":
            el.params["base_angle_deg"] = float(value)
    return s


class SimulationService:
    """High-level optical analysis, Air-vs-Chamber comparison, and 1D/2D sweep orchestrator."""

    def __init__(self, worker: LensBenchMcpWorker, jobs_root: Path, registry: MetricRegistry | None = None):
        self.worker = worker
        self.jobs_root = jobs_root.resolve()
        self.jobs_root.mkdir(parents=True, exist_ok=True)
        self.registry = registry or get_default_registry(self.jobs_root.parent)
        self.zemax_service: Any | None = None
        self._jobs: dict[str, dict[str, Any]] = {}
        self._dedup: dict[str, str] = {}

    def set_zemax_service(self, zemax_service: Any) -> None:
        self.zemax_service = zemax_service

    @staticmethod
    def _build_layout_view(opts: PlotOptions) -> str:
        parts = [f"rays={opts.layout_rays}", f"color={opts.layout_color}", "numbers=on"]
        if opts.layout_fold:
            parts.append("fold=on")
        return " ".join(parts)

    @staticmethod
    def _build_spot_view(opts: PlotOptions) -> str:
        if opts.spot_mode == "spot_density":
            return f"rays={opts.spot_density_rays} ref={opts.spot_ref} scale={opts.spot_density_scale}"
        return f"rings={opts.spot_rings} ref={opts.spot_ref}"

    def render_single_plot(self, spec: BenchSpec, kind: str, options: PlotOptions | None = None) -> dict[str, Any]:
        """Fast single-plot refresh when user adjusts ray count, rings, color mode, or spot_density."""
        import base64
        opts = options or PlotOptions()
        compiled: CompiledBench = compile_bench(spec)
        job_id = f"plt-{uuid.uuid4().hex[:8]}"
        job_dir = self.jobs_root / job_id

        if kind == "layout":
            out_file = job_dir / "layout.svg"
            view_str = self._build_layout_view(opts)
            calls = [("plot", {"kind": "layout", "out": str(out_file), "view": view_str})]
            res = self.worker.run_session_batch(compiled.lens_text, job_dir, calls)[0]
            if res.get("isError"):
                raise RuntimeError(res.get("text") or "2D 光路图绘制失败")
            svg_txt = out_file.read_text(encoding="utf-8", errors="replace") if out_file.exists() else None
            return {"kind": "layout", "svg": svg_txt, "png_b64": None, "evidence": res.get("evidence")}

        if kind == "spot":
            out_file = job_dir / "spot.svg"
            view_str = f"rings={opts.spot_rings} ref={opts.spot_ref}"
            calls = [
                ("spot", {"rings": opts.spot_rings, "ref": opts.spot_ref}),
                ("plot", {"kind": "spot", "out": str(out_file), "view": view_str}),
            ]
            raw_list = self.worker.run_session_batch(compiled.lens_text, job_dir, calls)
            spot_res, plot_res = raw_list[0], raw_list[1]
            if plot_res.get("isError"):
                raise RuntimeError(plot_res.get("text") or "点列图绘制失败")
            svg_txt = out_file.read_text(encoding="utf-8", errors="replace") if out_file.exists() else None
            return {"kind": "spot", "svg": svg_txt, "png_b64": None, "spot": spot_res, "evidence": plot_res.get("evidence")}

        if kind == "spot_density":
            out_file = job_dir / "spot_density.png"
            view_str = f"rays={opts.spot_density_rays} ref={opts.spot_ref} scale={opts.spot_density_scale}"
            calls = [("plot", {"kind": "spot_density", "out": str(out_file), "dpi": 220, "view": view_str})]
            res = self.worker.run_session_batch(compiled.lens_text, job_dir, calls)[0]
            if res.get("isError"):
                raise RuntimeError(res.get("text") or "光斑密度图绘制失败")
            png_b64 = base64.b64encode(out_file.read_bytes()).decode("ascii") if out_file.exists() else None
            return {"kind": "spot_density", "svg": None, "png_b64": png_b64, "evidence": res.get("evidence")}

        raise ValueError(f"不支持的图型: {kind}")

    def analyze_single(self, spec: BenchSpec, include_plots: bool = True, options: PlotOptions | None = None) -> dict[str, Any]:
        import base64
        opts = options or PlotOptions()
        compiled: CompiledBench = compile_bench(spec)
        job_id = f"an-{uuid.uuid4().hex[:10]}"
        job_dir = self.jobs_root / job_id

        calls: list[tuple[str, dict[str, Any]]] = [
            ("check", {}),
            ("paraxial", {}),
            ("spot", {"rings": opts.spot_rings, "ref": opts.spot_ref}),
            ("field_curvature", {}),
            ("mtf", {"freqs": [10, 30, 50]}),
            ("psf", {"field": opts.field_index + 1, "sampling": opts.psf_sampling}),
        ]
        if len(spec.source.wavelengths_um) > 1 and not spec.source.afocal_image:
            calls.append(("focal_shift", {}))

        layout_svg_path = job_dir / "layout.svg"
        spot_svg_path = job_dir / "spot.svg"
        spot_png_path = job_dir / "spot_density.png"
        if include_plots:
            calls.append(("plot_layout", {"kind": "layout", "out": str(layout_svg_path), "view": self._build_layout_view(opts)}))
            if opts.spot_mode == "spot_density":
                calls.append(("plot_spot", {"kind": "spot_density", "out": str(spot_png_path), "dpi": 220, "view": self._build_spot_view(opts)}))
            else:
                calls.append(("plot_spot", {"kind": "spot", "out": str(spot_svg_path), "view": self._build_spot_view(opts)}))

        exec_calls = [(("plot" if n.startswith("plot_") else n), a) for n, a in calls]
        raw_results = self.worker.run_session_batch(compiled.lens_text, job_dir, exec_calls)
        mapped: dict[str, dict[str, Any]] = {}
        evidences: list[str] = []
        for (name, _), res in zip(calls, raw_results):
            mapped[name] = res
            if res.get("evidence"):
                evidences.append(str(res["evidence"]))

        layout_svg = layout_svg_path.read_text(encoding="utf-8", errors="replace") if (include_plots and layout_svg_path.exists()) else None
        spot_svg = spot_svg_path.read_text(encoding="utf-8", errors="replace") if (include_plots and spot_svg_path.exists()) else None
        spot_png_b64 = base64.b64encode(spot_png_path.read_bytes()).decode("ascii") if (include_plots and spot_png_path.exists()) else None

        layout_data = None
        spot_data = None
        if include_plots:
            try:
                layout_data = compute_layout_data(spec, self.worker, self.jobs_root, opts)
            except Exception as exc:
                compiled.warnings.append(f"原生 2D 光路数据提取失败: {exc}")
            try:
                if opts.spot_mode == "psf":
                    sm = "psf"
                elif opts.spot_mode in ("density", "spot_density"):
                    sm = "density"
                else:
                    sm = "scatter"
                spot_data = compute_spot_data(
                    spec, self.worker, self.jobs_root, opts,
                    mode=sm, field_index=opts.field_index, box_um=opts.spot_box_um,
                )
            except Exception as exc:
                compiled.warnings.append(f"原生点列/光斑数据提取失败: {exc}")

        # Evaluate all registered metric packs (general + bessel + custom/imported)
        mctx = MetricContext(
            spec=spec,
            compiled=compiled,
            worker=self.worker,
            job_dir=job_dir,
            field_index=opts.field_index,
            psf_sampling=opts.psf_sampling,
            enable_wave_layer=opts.enable_wave_layer,
        )
        # Seed tool cache with already-computed tools so we don't duplicate calls
        for k_name, tool_res in mapped.items():
            if not k_name.startswith("plot_") and tool_res is not None:
                mctx.tool_cache[f"{k_name}:[]"] = tool_res
        metric_results = [r.model_dump() for r in self.registry.evaluate(mctx)]

        return {
            "job_id": job_id,
            "field_index": opts.field_index,
            "spec_sha256": compiled.spec_sha256,
            "lens_text": compiled.lens_text,
            "element_surface_map": compiled.element_surface_map,
            "chamber_surfaces": compiled.chamber_surfaces,
            "has_coordbreak": compiled.has_coordbreak,
            "effective_auto_focus": compiled.effective_auto_focus,
            "warnings": compiled.warnings,
            "evidence_ids": sorted(set(evidences)),
            "check": mapped.get("check"),
            "paraxial": mapped.get("paraxial"),
            "spot": mapped.get("spot"),
            "field_curvature": mapped.get("field_curvature"),
            "mtf": mapped.get("mtf"),
            "psf": mapped.get("psf"),
            "focal_shift": mapped.get("focal_shift"),
            "layout_data": layout_data,
            "spot_data": spot_data,
            "metric_results": metric_results,
            "layout_svg": layout_svg,
            "spot_svg": spot_svg,
            "spot_png_b64": spot_png_b64,
            "spot_mode": opts.spot_mode,
        }

    def compare_air_vs_chamber(self, spec: BenchSpec) -> dict[str, Any]:
        """Run both current sample-chamber spec and pure-air baseline for direct comparison."""
        chamber_res = self.analyze_single(spec, include_plots=True)
        air_spec = make_air_baseline_spec(spec)
        air_res = self.analyze_single(air_spec, include_plots=True)

        def _pick(res: dict[str, Any]) -> dict[str, float | None]:
            return {
                "effl_mm": _extract_scalar_from_analysis("effl_mm", res),
                "bfl_mm": _extract_scalar_from_analysis("bfl_mm", res),
                "totr_mm": _extract_scalar_from_analysis("totr_mm", res),
                "rms_spot_um": _extract_scalar_from_analysis("rms_spot_um", res),
                "strehl": _extract_scalar_from_analysis("strehl", res),
                "focal_shift_um": _extract_scalar_from_analysis("focal_shift_um", res),
            }

        m_air = _pick(air_res)
        m_ch = _pick(chamber_res)
        delta = {}
        for k in m_air:
            if m_air[k] is not None and m_ch[k] is not None:
                delta[k] = round(m_ch[k] - m_air[k], 6)
            else:
                delta[k] = None

        active, _ = materialize_active_bench(spec)
        ch = active.image_plane.chamber
        dish = ch.mode == "dish_liquid"
        posed = any(el.pose.is_nonzero() for el in active.elements)
        air_cb = air_res.get("has_coordbreak", posed)
        chamber_cb = chamber_res.get("has_coordbreak", posed or wall_is_tilted(ch))
        auto = spec.image_plane.auto_focus and not spec.source.afocal_image
        shift = None
        if not (air_cb or chamber_cb) and delta["bfl_mm"] is not None:
            offset = ch.air_gap_before_mm + ch.wall.thickness_mm if dish else 0.0
            shift = round(offset + m_ch["bfl_mm"] - m_air["bfl_mm"], 6)
        notes = []
        if dish:
            notes.append("bfl_mm 在空气中从末镜背面量起，在样品中从皿壁背面量起；原始 BFL 差不是共同参考面的焦移。")
        if spec.image_plane.auto_focus:
            notes.append("两侧沿用各自追焦设置；坐标断点或无焦像方禁用追焦，不保证探测器位置相同。")
        if air_cb or chamber_cb:
            notes.append("非共轴系统不报告轴向焦移；倾斜皿壁的空气基线保留原像距。")
        return {
            "reference_surface_changed": dish,
            "effective_auto_focus": {
                "air": air_res.get("effective_auto_focus", auto and not air_cb),
                "chamber": chamber_res.get("effective_auto_focus", auto and not chamber_cb),
            },
            "axial_focus_shift_mm": shift,
            "detector_displacement_mm": delta["totr_mm"],
            "comparison_notes": notes,
            "air": {"summary": m_air, "full": air_res},
            "chamber": {"summary": m_ch, "full": chamber_res},
            "delta_chamber_minus_air": delta,
        }

    def export_zmx(self, spec: BenchSpec) -> str:
        from .compiler import compile_bench_to_zmx

        return compile_bench_to_zmx(spec)

    def _validate_sweep_metrics(self, req: SweepRequest) -> None:
        all_specs = self.registry.all_metric_specs()
        for m in req.metrics:
            if m not in all_specs:
                raise ValueError(f"未知扫描指标: {m}")
            if req.spec.source.afocal_image and m in AFOCAL_BLOCKED_METRICS:
                raise ValueError(f"无焦像方模式下不支持指标 {m}")

    def _eval_point_metrics(
        self, pt_spec: BenchSpec, pt_dir: Path, req: SweepRequest
    ) -> tuple[dict[str, float | None], list[str], list[str]]:
        compiled = compile_bench(pt_spec)
        ctx = MetricContext(
            spec=pt_spec,
            compiled=compiled,
            worker=self.worker,
            job_dir=pt_dir,
            field_index=req.field_index,
            mtf_freq_lpmm=req.mtf_freq_lpmm,
            psf_sampling=req.psf_sampling,
            enable_wave_layer=True,  # If user explicitly picked a wave-layer metric in sweep, compute it
        )
        res_list = self.registry.evaluate(ctx, metric_ids=req.metrics)
        out_map: dict[str, float | None] = {m: None for m in req.metrics}
        ev_ids: list[str] = []
        errs: list[str] = []
        for mr in res_list:
            ev_ids.extend(mr.evidence_ids)
            if mr.status == "ok" and mr.value is not None:
                out_map[mr.metric_id] = mr.value
            else:
                reason = (getattr(mr, "reason", None) or getattr(mr, "error", None) or "").strip()
                if reason:
                    errs.append(f"{mr.metric_id}: {reason}")
                elif mr.status != "ok":
                    errs.append(f"{mr.metric_id}: 状态={mr.status}")
        return out_map, ev_ids, errs

    @staticmethod
    def _is_license_or_unavailable_error(errs: list[str]) -> bool:
        joined = " | ".join(errs).lower()
        return any(
            tok in joined
            for tok in (
                "e-license",
                "license",
                "optic.chat",
                "连不上",
                "超时",
                "timeout",
                "熔断",
                "授权",
                "登录",
                "未找到 lensbench",
                "意外退出",
                "brokenpipe",
                "eof",
            )
        )

    def _is_zemax_enabled(self) -> bool:
        return self.zemax_service is not None and bool(getattr(self.zemax_service, "enabled", True))

    def _eval_point_metrics_zemax(
        self, pt_spec: BenchSpec, req: SweepRequest
    ) -> tuple[dict[str, float | None], list[str], list[str]]:
        if not self._is_zemax_enabled():
            raise RuntimeError("Zemax 集成开关已关闭，无法使用 Zemax 引擎执行扫描。")
        from .models import ZemaxCoreRequest

        metrics_set = set(req.metrics)
        need_spot = bool(metrics_set & {"rms_spot_um", "geo_spot_um", "effl_mm", "bfl_mm", "totr_mm"})
        need_wf = bool(metrics_set & {"wavefront_rms_waves", "wavefront_pv_waves"})
        need_huygens = bool(metrics_set & {"strehl", "huygens_psf_peak", "huygens_main_lobe_um", "bessel_wave_fwhm_um"})
        need_mtf = bool(metrics_set & {"mtf_t", "mtf_s"})
        need_chrom = bool(metrics_set & {"focal_shift_um"})
        if not (need_spot or need_wf or need_huygens or need_mtf or need_chrom):
            need_spot = True

        z_req = ZemaxCoreRequest(
            spec=pt_spec,
            sync_from_spec=True,
            field_index=req.field_index + 1,  # Zemax 1-based field index
            wave_index=1,
            include_spot=need_spot,
            include_wavefront=need_wf,
            include_huygens=need_huygens,
            include_mtf=need_mtf,
            include_chromatic=need_chrom,
            psf_sampling=max(64, min(256, int(req.psf_sampling or 64))),
            compare_lensbench=False,
        )
        z_res = self.zemax_service.run_core_analysis(z_req)
        z_sum = z_res.get("summary") or {}
        z_mtf = z_res.get("mtf") or {}
        out_map: dict[str, float | None] = {m: None for m in req.metrics}
        errs: list[str] = []

        def _interp_mtf(curve_key: str) -> float | None:
            freqs = z_mtf.get("freq") or []
            vals = z_mtf.get(curve_key) or []
            if not freqs or not vals or len(freqs) != len(vals):
                return None
            try:
                fx = np.asarray(freqs, dtype=float)
                fy = np.asarray(vals, dtype=float)
                if fx.size < 2:
                    return float(fy[0])
                order = np.argsort(fx)
                fx, fy = fx[order], fy[order]
                target = float(req.mtf_freq_lpmm)
                if target < fx[0] or target > fx[-1]:
                    return float(np.interp(target, fx, fy))
                return float(np.interp(target, fx, fy))
            except Exception:
                return None

        mapping: dict[str, Any] = {
            "effl_mm": z_sum.get("effl_mm"),
            "bfl_mm": z_sum.get("bfl_mm"),
            "totr_mm": z_sum.get("totr_mm"),
            "rms_spot_um": z_sum.get("rms_spot_um"),
            "geo_spot_um": z_sum.get("geo_spot_um"),
            "strehl": z_sum.get("strehl"),
            "huygens_psf_peak": z_sum.get("strehl"),
            "huygens_main_lobe_um": z_sum.get("huygens_fwhm_um"),
            "bessel_wave_fwhm_um": z_sum.get("huygens_fwhm_um"),
            "wavefront_rms_waves": z_sum.get("opd_rms_waves"),
            "wavefront_pv_waves": z_sum.get("opd_pv_waves"),
            "focal_shift_um": z_sum.get("chromatic_shift_pv_um"),
            "mtf_t": _interp_mtf("tangential") if need_mtf else None,
            "mtf_s": _interp_mtf("sagittal") if need_mtf else None,
        }
        unsupported: list[str] = []
        for m in req.metrics:
            if m in mapping:
                v = mapping[m]
                if isinstance(v, (int, float)) and np.isfinite(v):
                    out_map[m] = float(v)
                else:
                    errs.append(f"{m}: Zemax 未返回有效数值")
            else:
                unsupported.append(m)
        if unsupported:
            errs.append(f"Zemax 快速扫描暂不支持指标: {', '.join(unsupported)}")
        return out_map, ["zemax:core_analysis"], errs

    def _ensure_zemax_ready_for_sweep(self) -> None:
        if self.zemax_service is None:
            raise RuntimeError("Zemax 服务未初始化。")
        if not self._is_zemax_enabled():
            raise RuntimeError("Zemax 集成开关已关闭，请在顶栏打开「Zemax」开关，或改用 LensBench 引擎执行扫描。")
        st = self.zemax_service.status()
        if not st.get("connected"):
            self.zemax_service.connect(mode="standalone")

    def _run_sweep_sync(self, job_id: str, req: SweepRequest) -> None:
        job = self._jobs[job_id]
        job["status"] = "running"
        try:
            self._validate_sweep_metrics(req)
            vals1 = np.linspace(req.axis1.start, req.axis1.stop, req.axis1.steps).tolist()
            vals2 = (
                np.linspace(req.axis2.start, req.axis2.stop, req.axis2.steps).tolist()
                if req.axis2 is not None
                else None
            )

            active_engine = req.engine if req.engine in ("lensbench", "zemax") else "lensbench"
            if active_engine == "zemax":
                self._ensure_zemax_ready_for_sweep()
            job["engine_used"] = active_engine

            # Fix nominal focus once if auto_focus=True AND sweeping a pose/coordbreak parameter,
            # so all sweep points share the same physical detector plane!
            base_spec = copy.deepcopy(req.spec)
            sweep_introduces_cb = (
                req.axis1.param.startswith("pose.")
                or req.axis1.param.startswith("wall.tilt")
                or (req.axis2 is not None and (req.axis2.param.startswith("pose.") or req.axis2.param.startswith("wall.tilt")))
            )
            locked_focus: dict[str, Any] | None = None
            if base_spec.image_plane.auto_focus and sweep_introduces_cb:
                nom_bfl: float | None = None
                if active_engine == "zemax":
                    try:
                        z_vals, _, _ = self._eval_point_metrics_zemax(
                            base_spec,
                            req.model_copy(update={"metrics": ["bfl_mm"]}),
                        )
                        nom_bfl = z_vals.get("bfl_mm")
                    except Exception:
                        nom_bfl = None
                else:
                    try:
                        nom = self.analyze_single(base_spec, include_plots=False)
                        nom_errs = nom.get("errors") or []
                        nom_bfl = _extract_scalar_from_analysis("bfl_mm", nom)
                        if (
                            nom_bfl is None
                            and req.engine == "auto"
                            and self._is_license_or_unavailable_error([str(e) for e in nom_errs])
                            and self._is_zemax_enabled()
                        ):
                            self._ensure_zemax_ready_for_sweep()
                            active_engine = "zemax"
                            job["engine_used"] = "zemax"
                            job["notice"] = "检测到 LensBench 引擎超时或离线，已自动切换为 Zemax OpticStudio 引擎执行扫描。"
                            z_vals, _, _ = self._eval_point_metrics_zemax(
                                base_spec,
                                req.model_copy(update={"metrics": ["bfl_mm"]}),
                            )
                            nom_bfl = z_vals.get("bfl_mm")
                    except Exception as nom_exc:
                        nom_bfl = None
                        if (
                            req.engine == "auto"
                            and self._is_license_or_unavailable_error([str(nom_exc)])
                            and self._is_zemax_enabled()
                        ):
                            try:
                                self._ensure_zemax_ready_for_sweep()
                                active_engine = "zemax"
                                job["engine_used"] = "zemax"
                                job["notice"] = "检测到 LensBench 引擎超时或离线，已自动切换为 Zemax OpticStudio 引擎执行扫描。"
                                z_vals, _, _ = self._eval_point_metrics_zemax(
                                    base_spec,
                                    req.model_copy(update={"metrics": ["bfl_mm"]}),
                                )
                                nom_bfl = z_vals.get("bfl_mm")
                            except Exception:
                                nom_bfl = None
                if nom_bfl is not None:
                    base_spec.image_plane.auto_focus = False
                    if base_spec.image_plane.chamber.mode == "air":
                        base_spec.image_plane.distance_mm = nom_bfl
                        locked_focus = {"param": "image_plane.distance_mm", "value_mm": round(float(nom_bfl), 5)}
                    else:
                        base_spec.image_plane.chamber.depth_in_medium_mm = nom_bfl
                        locked_focus = {"param": "chamber.depth_in_medium_mm", "value_mm": round(float(nom_bfl), 5)}

            evidences: list[str] = []
            point_errors: list[str] = []
            ok_points = 0
            failed_points = 0

            def _eval_one(pt_spec: BenchSpec, pt_dir: Path, is_first_point: bool) -> dict[str, float | None]:
                nonlocal active_engine, ok_points, failed_points
                if active_engine == "zemax":
                    vals_map, evs, errs = self._eval_point_metrics_zemax(pt_spec, req)
                else:
                    vals_map, evs, errs = self._eval_point_metrics(pt_spec, pt_dir, req)
                    # Auto-fallback on first point when LensBench license/engine is unavailable
                    if (
                        is_first_point
                        and req.engine == "auto"
                        and all(v is None for v in vals_map.values())
                        and self._is_license_or_unavailable_error(errs)
                        and self._is_zemax_enabled()
                    ):
                        try:
                            self._ensure_zemax_ready_for_sweep()
                            active_engine = "zemax"
                            job["engine_used"] = "zemax"
                            job["notice"] = "检测到 LensBench 授权/引擎不可用，已自动切换为 Zemax OpticStudio 引擎执行扫描。"
                            vals_map, evs, errs = self._eval_point_metrics_zemax(pt_spec, req)
                        except Exception as z_exc:
                            errs.append(f"自动回退 Zemax 失败: {z_exc}")

                evidences.extend(evs)
                if any(v is not None for v in vals_map.values()):
                    ok_points += 1
                else:
                    failed_points += 1
                for e in errs:
                    if e and e not in point_errors and len(point_errors) < 8:
                        point_errors.append(e)
                return vals_map

            if vals2 is None:
                total = len(vals1)
                job["total_points"] = total
                series: dict[str, list[float | None]] = {m: [] for m in req.metrics}
                for idx, v1 in enumerate(vals1):
                    if job.get("cancel_requested"):
                        job["status"] = "cancelled"
                        return
                    pt_spec = apply_axis_value(base_spec, req.axis1, v1)
                    pt_dir = self.jobs_root / job_id / f"pt_{idx}"
                    try:
                        vals_map = _eval_one(pt_spec, pt_dir, idx == 0)
                        for m in req.metrics:
                            series[m].append(vals_map.get(m))
                    except Exception as pt_exc:
                        failed_points += 1
                        msg = str(pt_exc)
                        if msg not in point_errors and len(point_errors) < 8:
                            point_errors.append(msg)
                        for m in req.metrics:
                            series[m].append(None)
                    job["completed_points"] = idx + 1
                    job["ok_points"] = ok_points
                    job["failed_points"] = failed_points

                if ok_points == 0:
                    root_err = point_errors[0] if point_errors else "所有扫描点均未产出有效数据"
                    if self._is_license_or_unavailable_error(point_errors):
                        err_info = record_error(
                            "OB-SWEEP-201",
                            f"LensBench 引擎当前授权过期或离线不可用（{root_err}）",
                            hint="请将扫描栏引擎切换为「Zemax OpticStudio」，或在终端执行 lb login 刷新 LensBench 授权。",
                            context={"job_id": job_id, "engine": active_engine, "metrics": req.metrics},
                        )
                    elif active_engine == "zemax":
                        err_info = record_error(
                            "OB-SWEEP-202",
                            f"Zemax 引擎扫描未产出有效数值（{root_err}）",
                            hint="请检查所选指标是否适用于当前光路（例如轴锥镜不适用单焦点 BFL），并确认 OpticStudio 正常连接。",
                            context={"job_id": job_id, "engine": active_engine, "metrics": req.metrics},
                        )
                    else:
                        err_info = record_error(
                            "OB-SWEEP-301",
                            f"全部扫描点均未产出有效指标（{root_err}）",
                            hint="请确认所选指标适用于当前光路类型，或尝试切换 Zemax OpticStudio 引擎。",
                            context={"job_id": job_id, "engine": active_engine, "metrics": req.metrics},
                        )
                    job["point_errors"] = point_errors
                    job["error_code"] = err_info["code"]
                    job["trace_id"] = err_info["trace_id"]
                    job["status"] = "failed"
                    job["error"] = err_info["display"]
                    job["finished_at"] = time.time()
                    return

                # Atomic publish
                job["point_errors"] = point_errors
                job["result"] = {
                    "mode": "1d",
                    "engine_used": active_engine,
                    "axis1": req.axis1.model_dump(),
                    "nominal_x": read_axis_value(base_spec, req.axis1),
                    "locked_focus": locked_focus,
                    "x": vals1,
                    "metrics": series,
                    "ok_points": ok_points,
                    "failed_points": failed_points,
                    "point_errors": point_errors,
                    "evidence_ids": sorted(set(evidences)),
                }
            else:
                total = len(vals1) * len(vals2)
                job["total_points"] = total
                grids: dict[str, list[list[float | None]]] = {
                    m: [[None for _ in vals1] for _ in vals2] for m in req.metrics
                }
                done = 0
                for j, v2 in enumerate(vals2):
                    for i, v1 in enumerate(vals1):
                        if job.get("cancel_requested"):
                            job["status"] = "cancelled"
                            return
                        pt_spec = apply_axis_value(apply_axis_value(base_spec, req.axis1, v1), req.axis2, v2)
                        pt_dir = self.jobs_root / job_id / f"pt_{j}_{i}"
                        try:
                            vals_map = _eval_one(pt_spec, pt_dir, done == 0)
                            for m in req.metrics:
                                grids[m][j][i] = vals_map.get(m)
                        except Exception as pt_exc:
                            failed_points += 1
                            msg = str(pt_exc)
                            if msg not in point_errors and len(point_errors) < 8:
                                point_errors.append(msg)
                            for m in req.metrics:
                                grids[m][j][i] = None
                        done += 1
                        job["completed_points"] = done
                        job["ok_points"] = ok_points
                        job["failed_points"] = failed_points

                if ok_points == 0:
                    root_err = point_errors[0] if point_errors else "所有二维扫描点均未产出有效数据"
                    if self._is_license_or_unavailable_error(point_errors):
                        err_info = record_error(
                            "OB-SWEEP-201",
                            f"LensBench 引擎当前授权过期或离线不可用（{root_err}）",
                            hint="请将扫描栏引擎切换为「Zemax OpticStudio」，或在终端执行 lb login 刷新 LensBench 授权。",
                            context={"job_id": job_id, "engine": active_engine, "metrics": req.metrics},
                        )
                    elif active_engine == "zemax":
                        err_info = record_error(
                            "OB-SWEEP-202",
                            f"Zemax 引擎二维扫描未产出有效数值（{root_err}）",
                            hint="请检查所选指标是否适用于当前光路，并确认 OpticStudio 正常连接。",
                            context={"job_id": job_id, "engine": active_engine, "metrics": req.metrics},
                        )
                    else:
                        err_info = record_error(
                            "OB-SWEEP-301",
                            f"全部二维扫描点均未产出有效指标（{root_err}）",
                            hint="请确认所选指标适用于当前光路类型，或尝试切换 Zemax OpticStudio 引擎。",
                            context={"job_id": job_id, "engine": active_engine, "metrics": req.metrics},
                        )
                    job["point_errors"] = point_errors
                    job["error_code"] = err_info["code"]
                    job["trace_id"] = err_info["trace_id"]
                    job["status"] = "failed"
                    job["error"] = err_info["display"]
                    job["finished_at"] = time.time()
                    return

                job["point_errors"] = point_errors
                job["result"] = {
                    "mode": "2d",
                    "engine_used": active_engine,
                    "axis1": req.axis1.model_dump(),
                    "axis2": req.axis2.model_dump(),
                    "nominal_x": read_axis_value(base_spec, req.axis1),
                    "nominal_y": read_axis_value(base_spec, req.axis2),
                    "locked_focus": locked_focus,
                    "x": vals1,
                    "y": vals2,
                    "metrics": grids,
                    "ok_points": ok_points,
                    "failed_points": failed_points,
                    "point_errors": point_errors,
                    "evidence_ids": sorted(set(evidences)),
                }

            job["status"] = "done"
            job["finished_at"] = time.time()
        except ValueError as exc:
            err_info = record_error(
                "OB-SWEEP-101",
                str(exc),
                hint="请检查扫描轴参数、起止值与所选观测指标是否兼容当前光路。",
                exc=exc,
                context={"job_id": job_id, "metrics": req.metrics},
            )
            job["error_code"] = err_info["code"]
            job["trace_id"] = err_info["trace_id"]
            job["status"] = "failed"
            job["error"] = err_info["display"]
            job["finished_at"] = time.time()
        except Exception as exc:
            err_info = record_error(
                "OB-SWEEP-500",
                f"{type(exc).__name__}: {exc}",
                hint="完整堆栈已写入 data/opticbench_errors.jsonl，可凭错误码与追踪号快速定位。",
                exc=exc,
                context={"job_id": job_id, "engine": req.engine, "metrics": req.metrics},
            )
            job["error_code"] = err_info["code"]
            job["trace_id"] = err_info["trace_id"]
            job["status"] = "failed"
            job["error"] = err_info["display"]
            job["finished_at"] = time.time()

    def submit_sweep(self, req: SweepRequest) -> dict[str, Any]:
        # Validate upfront before enqueueing
        self._validate_sweep_metrics(req)
        engine_ver = self.worker.server_info.get("version", "unknown")
        dedup_payload = json.dumps(
            {"req": req.model_dump(mode="json"), "engine": engine_ver, "sweep_engine": req.engine},
            sort_keys=True,
            ensure_ascii=False,
        )
        dedup_key = hashlib.sha256(dedup_payload.encode("utf-8")).hexdigest()[:20]
        existing_id = self._dedup.get(dedup_key)
        if existing_id and existing_id in self._jobs:
            ex = self._jobs[existing_id]
            if ex["status"] in ("queued", "running") or (ex["status"] == "done" and (ex.get("ok_points") or 0) > 0):
                return ex

        job_id = f"sw-{uuid.uuid4().hex[:10]}"
        job = {
            "job_id": job_id,
            "dedup_key": dedup_key,
            "status": "queued",
            "engine_used": req.engine,
            "notice": None,
            "completed_points": 0,
            "ok_points": 0,
            "failed_points": 0,
            "point_errors": [],
            "total_points": req.axis1.steps * (req.axis2.steps if req.axis2 else 1),
            "created_at": time.time(),
            "finished_at": None,
            "cancel_requested": False,
            "error": None,
            "result": None,
        }
        self._jobs[job_id] = job
        self._dedup[dedup_key] = job_id
        t = threading.Thread(target=self._run_sweep_sync, args=(job_id, req), daemon=True)
        t.start()
        return job

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        return self._jobs.get(job_id)

    def cancel_job(self, job_id: str) -> dict[str, Any] | None:
        job = self._jobs.get(job_id)
        if job is not None and job["status"] in ("queued", "running"):
            job["cancel_requested"] = True
        return job
