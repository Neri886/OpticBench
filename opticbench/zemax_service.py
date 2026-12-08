"""Backend manager for the isolated Zemax ZOS-API worker, POP jobs, and LensBench comparison."""

from __future__ import annotations

import atexit
import collections
import hashlib
import json
import math
import os
import queue
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from .engine import SimulationService, _extract_scalar_from_analysis
from .errors import record_error
from .models import BenchSpec, ZemaxCoreRequest, ZemaxPopRequest


def _compute_spec_sha256(spec: BenchSpec) -> str:
    raw = json.dumps(spec.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


class ZemaxService:
    """Thread-safe controller for the on-demand Zemax OpticStudio ZOS-API worker.

    Guarantees:
    - Atomic lock across write -> load_zmx -> core_analysis / run_pop with unique per-sync .zmx files
      and spec_sha256 identity tagging (prevents concurrent cross-contamination).
    - Background stderr drain + queue-based bounded timeouts on handshake, RPC, and disconnect.
    """

    def __init__(
        self,
        sim_service: SimulationService,
        jobs_root: Path,
        *,
        enabled: bool = True,
        installed: bool = False,
        detected_path: str | None = None,
    ) -> None:
        self.sim_service = sim_service
        self.jobs_root = Path(jobs_root) / "zemax"
        self.jobs_root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._out_q: queue.Queue[str | None] | None = None
        self._stderr_ring: collections.deque[str] = collections.deque(maxlen=60)
        self._enabled: bool = bool(enabled)
        self._installed: bool = bool(installed)
        self._detected_path: str | None = detected_path
        self._connected: bool = False
        self._last_info: dict[str, Any] = {
            "connected": False,
            "mode": "disconnected" if self._enabled else "disabled",
        }
        self._last_synced_zmx: Path | None = None
        self._last_synced_spec: BenchSpec | None = None
        self._active_spec_sha: str | None = None

        self._pop_jobs: dict[str, dict[str, Any]] = {}
        self._pop_lock = threading.Lock()
        atexit.register(self.disconnect)

    @property
    def enabled(self) -> bool:
        return self._enabled

    def set_enabled(
        self,
        enabled: bool,
        *,
        installed: bool | None = None,
        detected_path: str | None = None,
    ) -> dict[str, Any]:
        if installed is not None:
            self._installed = bool(installed)
        if detected_path is not None or installed is False:
            self._detected_path = detected_path
        target = bool(enabled)
        if not target:
            self._enabled = False
            self.disconnect()
            self._last_info = {"connected": False, "mode": "disabled"}
        else:
            self._enabled = True
            if not self._connected:
                self._last_info = {"connected": False, "mode": "disconnected"}
        return self.status()

    def _require_enabled(self, action: str = "Zemax 操作") -> None:
        if not self._enabled:
            err = record_error(
                "OB-ZMX-403",
                f"Zemax 集成开关当前已关闭，无法执行{action}。",
                hint="若本机已安装 OpticStudio，请在顶部导航栏打开「Zemax」开关后重试；否则可直接使用 LensBench 引擎。",
            )
            raise RuntimeError(err["display"])

    def _decorate_status(self, info: dict[str, Any]) -> dict[str, Any]:
        out = dict(info)
        out["enabled"] = self._enabled
        out["installed"] = self._installed
        out["detected_path"] = self._detected_path
        if not self._enabled:
            out["connected"] = False
            out["mode"] = "disabled"
        return out

    def _is_proc_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _kill_proc_now(self, proc: subprocess.Popen[str] | None = None) -> None:
        target = proc if proc is not None else self._proc
        if target is not None:
            try:
                if target.poll() is None:
                    target.terminate()
                    try:
                        target.wait(timeout=2.0)
                    except Exception:
                        target.kill()
                        target.wait(timeout=2.0)
            except Exception:
                pass
        if proc is None or proc is self._proc:
            self._proc = None
            self._out_q = None
            self._connected = False
            self._active_spec_sha = None
            self._last_info = {"connected": False, "mode": "disconnected"}

    def _stderr_tail(self) -> str:
        return "\n".join(self._stderr_ring).strip()

    def _spawn_worker_locked(self, handshake_timeout_s: float = 25.0) -> None:
        if self._is_proc_alive():
            return
        worker_script = Path(__file__).resolve().parent / "zemax_worker.py"
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.Popen(
            [sys.executable, "-u", str(worker_script)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=creationflags,
            env=env,
        )
        out_q: queue.Queue[str | None] = queue.Queue()
        self._stderr_ring.clear()

        def _pump_stdout() -> None:
            try:
                assert proc.stdout is not None
                for ln in proc.stdout:
                    out_q.put(ln)
            except Exception:
                pass
            finally:
                out_q.put(None)

        def _drain_stderr() -> None:
            try:
                assert proc.stderr is not None
                for ln in proc.stderr:
                    s = ln.rstrip()
                    if s:
                        self._stderr_ring.append(s)
            except Exception:
                pass

        threading.Thread(target=_pump_stdout, daemon=True, name="zmx-stdout").start()
        threading.Thread(target=_drain_stderr, daemon=True, name="zmx-stderr").start()

        self._proc = proc
        self._out_q = out_q

        # Bounded wait for ready banner
        try:
            line = out_q.get(timeout=handshake_timeout_s)
        except queue.Empty:
            err_tail = self._stderr_tail()
            self._kill_proc_now(proc)
            err = record_error("OB-ZMX-201", f"Zemax 工作进程握手超时 ({handshake_timeout_s:.0f}s): {err_tail or '无响应'}")
            raise RuntimeError(err["display"])

        if not line:
            err_tail = self._stderr_tail()
            self._kill_proc_now(proc)
            err = record_error("OB-ZMX-201", f"Zemax 工作进程启动失败: {err_tail or '无输出'}")
            raise RuntimeError(err["display"])

        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            self._kill_proc_now(proc)
            err = record_error("OB-ZMX-201", f"Zemax 工作进程握手输出无效: {line[:120]}", exc=exc)
            raise RuntimeError(err["display"])
        if msg.get("event") != "ready":
            self._kill_proc_now(proc)
            err = record_error("OB-ZMX-201", f"Zemax 工作进程握手异常: {msg}")
            raise RuntimeError(err["display"])

    def _rpc_locked(
        self,
        cmd: str,
        params: dict[str, Any] | None = None,
        on_progress: Callable[[int, int, str], None] | None = None,
        timeout_s: float = 90.0,
    ) -> dict[str, Any]:
        if not self._is_proc_alive() or self._out_q is None:
            self._spawn_worker_locked()
        assert self._proc is not None and self._proc.stdin is not None and self._out_q is not None
        req_id = uuid.uuid4().hex[:10]
        payload = json.dumps({"id": req_id, "cmd": cmd, "params": params or {}}, ensure_ascii=False)
        try:
            self._proc.stdin.write(payload + "\n")
            self._proc.stdin.flush()
        except Exception as exc:
            self._kill_proc_now()
            err = record_error("OB-ZMX-500", f"向 Zemax 工作进程写入指令失败 ({cmd}): {exc}", exc=exc)
            raise RuntimeError(err["display"])

        deadline = time.monotonic() + max(1.0, float(timeout_s))
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                err_tail = self._stderr_tail()
                self._kill_proc_now()
                err = record_error(
                    "OB-ZMX-500",
                    f"Zemax 指令 {cmd} 执行超时 ({timeout_s:.0f}s)，已自动回收工作进程。{err_tail}",
                )
                raise RuntimeError(err["display"])
            try:
                line = self._out_q.get(timeout=min(rem, 1.0))
            except queue.Empty:
                if not self._is_proc_alive():
                    err_tail = self._stderr_tail()
                    self._kill_proc_now()
                    err = record_error("OB-ZMX-500", f"Zemax 工作进程意外退出: {err_tail or 'EOF'}")
                    raise RuntimeError(err["display"])
                continue

            if line is None:
                err_tail = self._stderr_tail()
                self._kill_proc_now()
                err = record_error("OB-ZMX-500", f"Zemax 工作进程意外退出: {err_tail or 'EOF'}")
                raise RuntimeError(err["display"])
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if msg.get("event") == "progress" and msg.get("id") == req_id:
                # Reset inactivity deadline whenever worker reports genuine forward progress
                deadline = time.monotonic() + max(15.0, float(timeout_s))
                if on_progress is not None:
                    on_progress(int(msg.get("done", 0)), int(msg.get("total", 1)), str(msg.get("message", "")))
                continue
            if msg.get("id") == req_id:
                if not msg.get("ok"):
                    raise RuntimeError(str(msg.get("error") or "Zemax 执行失败"))
                return msg.get("result") or {}

    def status(self) -> dict[str, Any]:
        if not self._enabled:
            self._connected = False
            self._last_info = {"connected": False, "mode": "disabled"}
            return self._decorate_status(self._last_info)
        if not self._is_proc_alive():
            self._connected = False
            self._last_info = {"connected": False, "mode": "disconnected"}
            return self._decorate_status(self._last_info)
        # Non-blocking cached info if worker is busy running a POP job
        if self._lock.acquire(blocking=False):
            try:
                info = self._rpc_locked("ping", timeout_s=8.0)
                self._connected = bool(info.get("connected"))
                self._last_info = info
                return self._decorate_status(info)
            except Exception:
                return self._decorate_status(self._last_info)
            finally:
                self._lock.release()
        busy = self._decorate_status(self._last_info)
        busy["busy"] = True
        return busy

    def connect(self, mode: str = "standalone") -> dict[str, Any]:
        self._require_enabled("连接 OpticStudio")
        with self._lock:
            self._spawn_worker_locked(handshake_timeout_s=25.0)
            info = self._rpc_locked("connect", {"mode": mode}, timeout_s=60.0)
            self._connected = bool(info.get("connected"))
            self._last_info = info
            return self._decorate_status(info)

    def disconnect(self) -> dict[str, Any]:
        # Bounded lock acquire so disconnect() NEVER hangs forever if a worker RPC is wedged!
        acquired = self._lock.acquire(timeout=3.0)
        try:
            if acquired and self._is_proc_alive():
                try:
                    self._rpc_locked("shutdown", timeout_s=4.0)
                except Exception:
                    pass
                self._kill_proc_now()
            else:
                # Worker is wedged inside another thread's RPC -> terminate process directly to unblock it
                self._kill_proc_now()
            return self._decorate_status(self._last_info)
        finally:
            if acquired:
                self._lock.release()

    def _prune_old_synced_files(self, keep: int = 10) -> None:
        try:
            files = sorted(
                self.jobs_root.glob("synced_*.zmx"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for old in files[keep:]:
                try:
                    old.unlink()
                except OSError:
                    pass
        except Exception:
            pass

    def _sync_bench_locked(self, spec: BenchSpec) -> tuple[dict[str, Any], str]:
        """Atomically write unique .zmx file and load into OpticStudio while caller holds `self._lock`."""
        if not self._connected:
            raise RuntimeError("请先点击「连接 Zemax 引擎」再同步当前光路。")
        spec_sha = _compute_spec_sha256(spec)
        zmx_text = self.sim_service.export_zmx(spec)
        out_path = self.jobs_root / f"synced_{spec_sha}_{uuid.uuid4().hex[:6]}.zmx"
        out_path.write_text(zmx_text, encoding="utf-8")
        info = self._rpc_locked(
            "load_zmx",
            {"path": str(out_path), "label": f"{spec.title} (来自工作台)"},
            timeout_s=30.0,
        )
        self._last_info = info
        self._last_synced_zmx = out_path
        self._last_synced_spec = spec
        self._active_spec_sha = spec_sha
        self._prune_old_synced_files()
        return dict(info), spec_sha

    def sync_bench(self, spec: BenchSpec) -> dict[str, Any]:
        """Export current BenchSpec to a unique .zmx and load into the connected Zemax instance."""
        self._require_enabled("同步光路到 Zemax")
        with self._lock:
            info, spec_sha = self._sync_bench_locked(spec)
            info["spec_sha256"] = spec_sha
            return self._decorate_status(info)

    def load_uploaded_file(self, filename: str, raw_bytes: bytes) -> dict[str, Any]:
        self._require_enabled("加载镜头文件到 Zemax")
        safe_name = Path(filename or "uploaded.zmx").name
        suffix = Path(safe_name).suffix.lower()
        if suffix not in (".zmx", ".zos"):
            raise ValueError("仅支持上传 .zmx 或 .zos 镜头文件")
        out_path = self.jobs_root / f"upload_{uuid.uuid4().hex[:8]}_{safe_name}"
        with self._lock:
            if not self._connected:
                raise RuntimeError("请先点击「连接 Zemax 引擎」再加载镜头文件。")
            out_path.write_bytes(raw_bytes)
            info = self._rpc_locked("load_zmx", {"path": str(out_path), "label": safe_name}, timeout_s=30.0)
            self._last_info = info
            self._last_synced_zmx = out_path
            self._last_synced_spec = None
            self._active_spec_sha = hashlib.sha256(raw_bytes).hexdigest()[:16]
            return self._decorate_status(info)

    def open_in_gui(self) -> dict[str, Any]:
        self._require_enabled("在 OpticStudio 中打开光路")
        target = self._last_synced_zmx
        if target is None or not target.exists():
            raise RuntimeError("尚未同步或加载任何 .zmx 文件，请先点击「同步当前光路」或上传 .zmx。")
        if os.name == "nt":
            os.startfile(str(target))  # type: ignore[attr-defined]
        return {"ok": True, "path": str(target)}

    def run_core_analysis(self, req: ZemaxCoreRequest) -> dict[str, Any]:
        self._require_enabled("Zemax 核心像质分析")
        t0 = time.perf_counter()
        # Hold ONE atomic lock across sync + core_analysis so concurrent callers can NEVER cross-contaminate!
        with self._lock:
            if not self._connected:
                raise RuntimeError("请先点击「连接 Zemax 引擎」。")
            expected_sha: str | None = self._active_spec_sha
            if req.sync_from_spec and req.spec is not None:
                _, expected_sha = self._sync_bench_locked(req.spec)
            elif req.spec is not None and self._active_spec_sha is not None:
                req_sha = _compute_spec_sha256(req.spec)
                if req_sha != self._active_spec_sha:
                    # Keep model identity consistent: auto-resync when spec differs from currently loaded one
                    _, expected_sha = self._sync_bench_locked(req.spec)

            z_res = self._rpc_locked(
                "core_analysis",
                {
                    "field_index": req.field_index,
                    "wave_index": req.wave_index,
                    "include_spot": req.include_spot,
                    "include_wavefront": req.include_wavefront,
                    "include_huygens": req.include_huygens,
                    "include_mtf": req.include_mtf,
                    "include_chromatic": req.include_chromatic,
                    "mtf_type": req.mtf_type,
                    "psf_sampling": req.psf_sampling,
                },
                timeout_s=90.0,
            )
            z_res["spec_sha256"] = expected_sha

        comparison = None
        if req.compare_lensbench and req.spec is not None:
            req_sha = _compute_spec_sha256(req.spec)
            if expected_sha is None or expected_sha == req_sha:
                comparison = self._build_lensbench_comparison(req.spec, z_res.get("summary") or {})
            else:
                comparison = {"ok": False, "error": "当前 Zemax 加载模型与工作台处方不一致，已跳过对照。", "rows": []}

        z_res["comparison"] = comparison
        z_res["elapsed_s"] = round(time.perf_counter() - t0, 3)
        return z_res

    def _build_lensbench_comparison(self, spec: BenchSpec, z_sum: dict[str, Any]) -> dict[str, Any]:
        """Run LensBench on the same BenchSpec and produce a structured metric-by-metric comparison."""
        try:
            lb_res = self.sim_service.analyze_single(spec, include_plots=False)
        except Exception as exc:
            return {"ok": False, "error": f"LensBench 对照运行失败: {exc}", "rows": []}

        # Detect LensBench license/engine errors cleanly so Zemax results still shine
        lb_errs = lb_res.get("errors") or []
        summary_data = lb_res.get("summary") or {}
        if lb_errs and not summary_data:
            return {"ok": False, "error": f"LensBench 当前不可用（{lb_errs[0]}）", "rows": []}

        # Pull metric pack values if present (metric_results can be list of pack dicts or dict)
        pack_vals: dict[str, float | None] = {}
        mr = lb_res.get("metric_results")
        packs_iter = mr.get("packs", []) if isinstance(mr, dict) else (mr if isinstance(mr, list) else [])
        for pack in packs_iter:
            if not isinstance(pack, dict):
                continue
            items = pack.get("metrics") or ([pack] if "id" in pack else [])
            for item in items:
                if not isinstance(item, dict):
                    continue
                mid = item.get("id")
                val = item.get("value")
                if mid and isinstance(val, (int, float)) and math.isfinite(val):
                    pack_vals[mid] = float(val)

        lb_summary = {
            "effl_mm": _extract_scalar_from_analysis("effl_mm", lb_res),
            "bfl_mm": _extract_scalar_from_analysis("bfl_mm", lb_res),
            "totr_mm": _extract_scalar_from_analysis("totr_mm", lb_res),
            "rms_spot_um": _extract_scalar_from_analysis("rms_spot_um", lb_res),
            "geo_spot_um": _extract_scalar_from_analysis("geo_spot_um", lb_res),
            "opd_rms_waves": pack_vals.get("opd_rms_waves") or _extract_scalar_from_analysis("opd_rms_waves", lb_res),
            "opd_pv_waves": pack_vals.get("opd_pv_waves") or _extract_scalar_from_analysis("opd_pv_waves", lb_res),
            "strehl": pack_vals.get("strehl") or _extract_scalar_from_analysis("strehl", lb_res),
            "mtf_50_t": _extract_scalar_from_analysis("mtf_t", lb_res, mtf_freq=50.0),
            "mtf_50_s": _extract_scalar_from_analysis("mtf_s", lb_res, mtf_freq=50.0),
            "chromatic_shift_pv_um": pack_vals.get("chromatic_focal_shift_um")
            or _extract_scalar_from_analysis("focal_shift_um", lb_res),
        }

        specs = [
            ("effl_mm", "有效焦距 EFFL", "mm"),
            ("bfl_mm", "后截距 / 末面距 BFL", "mm"),
            ("totr_mm", "系统总长 TOTR", "mm"),
            ("rms_spot_um", "RMS 光斑半径", "µm"),
            ("geo_spot_um", "GEO 几何斑半径", "µm"),
            ("opd_rms_waves", "波前 OPD RMS", "λ"),
            ("opd_pv_waves", "波前 OPD PV", "λ"),
            ("strehl", "Strehl 比", ""),
            ("mtf_50_t", "MTF @ 50 lp/mm (子午)", ""),
            ("mtf_50_s", "MTF @ 50 lp/mm (弧矢)", ""),
            ("chromatic_shift_pv_um", "轴向色焦移 PV", "µm"),
        ]

        rows = []
        for key, label, unit in specs:
            zv = z_sum.get(key)
            lv = lb_summary.get(key)
            diff = None
            rel_pct = None
            if isinstance(zv, (int, float)) and isinstance(lv, (int, float)) and math.isfinite(zv) and math.isfinite(lv):
                diff = round(zv - lv, 5)
                denom = max(abs(zv), abs(lv))
                if denom > 1e-9:
                    rel_pct = round(abs(zv - lv) / denom * 100.0, 2)
            rows.append(
                {
                    "key": key,
                    "label": label,
                    "unit": unit,
                    "zemax": round(zv, 5) if isinstance(zv, (int, float)) and math.isfinite(zv) else None,
                    "lensbench": round(lv, 5) if isinstance(lv, (int, float)) and math.isfinite(lv) else None,
                    "diff": diff,
                    "rel_pct": rel_pct,
                }
            )
        any_lb = any(r["lensbench"] is not None for r in rows)
        if not any_lb:
            err_hint = "; ".join(str(e) for e in lb_errs[:2]) if lb_errs else "LensBench 未返回有效数值（可能凭证已过期，请运行 lb license --refresh 或重新登录）"
            return {"ok": False, "error": err_hint, "rows": rows}
        return {"ok": True, "rows": rows}

    # --- Asynchronous POP Job Runner ---
    def start_pop_job(self, req: ZemaxPopRequest) -> dict[str, Any]:
        self._require_enabled("Zemax POP 物理光学传播")
        if not self._connected:
            raise RuntimeError("请先点击「连接 Zemax 引擎」。")
        job_id = f"zpop-{uuid.uuid4().hex[:10]}"
        cancel_file = self.jobs_root / f"{job_id}.cancel"
        if cancel_file.exists():
            cancel_file.unlink()
        total = req.num_planes if req.z_scan else 1
        job = {
            "job_id": job_id,
            "status": "running",
            "done": 0,
            "total": total,
            "progress_pct": 0.0,
            "message": "正在启动 Zemax POP 物理光学传播...",
            "started_at": time.time(),
            "elapsed_s": 0.0,
            "result": None,
            "error": None,
            "cancel_file": str(cancel_file),
        }
        with self._pop_lock:
            self._pop_jobs[job_id] = job

        def _worker() -> None:
            t0 = time.perf_counter()
            try:
                def _on_prog(done: int, tot: int, msg: str) -> None:
                    pct = round(done / max(tot, 1) * 100.0, 1)
                    self._update_pop_job(
                        job_id,
                        done=done,
                        total=tot,
                        progress_pct=pct,
                        message=msg,
                        elapsed_s=round(time.perf_counter() - t0, 2),
                    )

                # Hold ONE atomic lock across sync + run_pop so concurrent requests cannot swap models!
                with self._lock:
                    if not self._connected:
                        raise RuntimeError("请先点击「连接 Zemax 引擎」。")
                    expected_sha = self._active_spec_sha
                    if req.sync_from_spec and req.spec is not None:
                        self._update_pop_job(job_id, message="正在同步工作台光路到 Zemax...")
                        _, expected_sha = self._sync_bench_locked(req.spec)
                    res = self._rpc_locked(
                        "run_pop",
                        {
                            "start_surface": req.start_surface,
                            "end_surface": req.end_surface,
                            "wave_index": req.wave_index,
                            "field_index": req.field_index,
                            "sampling": req.sampling,
                            "beam_type": req.beam_type,
                            "waist_mm": req.waist_mm,
                            "init_width_mm": req.init_width_mm,
                            "data_type": req.data_type,
                            "output_box_um": req.output_box_um,
                            "auto_resample_intermediate": req.auto_resample_intermediate,
                            "use_angular_spectrum": req.use_angular_spectrum,
                            "z_scan": req.z_scan,
                            "dz_start_mm": req.dz_start_mm,
                            "dz_end_mm": req.dz_end_mm,
                            "num_planes": req.num_planes,
                            "cancel_file": str(cancel_file),
                        },
                        on_progress=_on_prog,
                        timeout_s=180.0,
                    )
                    res["spec_sha256"] = expected_sha
                cancelled = cancel_file.exists()
                self._update_pop_job(
                    job_id,
                    status="cancelled" if cancelled else "done",
                    progress_pct=100.0 if not cancelled else job.get("progress_pct", 0.0),
                    elapsed_s=round(time.perf_counter() - t0, 2),
                    message="POP 传播已完成" if not cancelled else "已取消（已保留已完成平面）",
                    result=res,
                )
            except Exception as exc:
                self._update_pop_job(
                    job_id,
                    status="error",
                    elapsed_s=round(time.perf_counter() - t0, 2),
                    error=str(exc),
                    message=f"POP 运行失败: {exc}",
                )
            finally:
                try:
                    if cancel_file.exists():
                        cancel_file.unlink()
                except Exception:
                    pass

        threading.Thread(target=_worker, daemon=True).start()
        return self.get_pop_job(job_id)

    def _update_pop_job(self, job_id: str, **kwargs: Any) -> None:
        with self._pop_lock:
            j = self._pop_jobs.get(job_id)
            if j is not None:
                j.update(kwargs)

    def get_pop_job(self, job_id: str) -> dict[str, Any]:
        with self._pop_lock:
            j = self._pop_jobs.get(job_id)
            if j is None:
                raise KeyError(f"未找到 POP 任务: {job_id}")
            out = {k: v for k, v in j.items() if k != "cancel_file"}
            if out["status"] == "running":
                out["elapsed_s"] = round(time.time() - out["started_at"], 2)
            return out

    def cancel_pop_job(self, job_id: str) -> dict[str, Any]:
        with self._pop_lock:
            j = self._pop_jobs.get(job_id)
            if j is None:
                raise KeyError(f"未找到 POP 任务: {job_id}")
            cf = Path(j["cancel_file"])
            cf.write_text("cancel", encoding="utf-8")
            j["message"] = "正在取消 POP 扫描..."
            return {k: v for k, v in j.items() if k != "cancel_file"}
