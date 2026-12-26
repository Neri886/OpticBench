"""Backend manager for the isolated Zemax ZOS-API worker and analysis jobs."""

from __future__ import annotations

import atexit
import collections
from contextlib import contextmanager
import hashlib
import json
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
from .zemax_tx import CrossProcessMutex, ZemaxDirtyStateError, ZemaxTransactionJournal, baseline_digest
from .zemax_worker import _CONIC_EXEMPT_KINDS
from .metrics.extraction import _valid_num, extract_lensbench_imaging_scalars, successful_metrics
from .models import BenchSpec, PlotOptions, ZemaxCoreRequest, ZemaxHuygensRequest, ZemaxPopRequest

MAX_ACTIVE_SCAN_JOBS = 2
MAX_TERMINAL_SCAN_JOBS = 6
_ACTIVE_SCAN_STATUSES = {"queued", "running"}
_STALE_SCAN_MODEL = "OB-ZMX-409: Zemax 当前加载的模型已变更，请重新同步工作台光路后再扫描。"


class _StaleScanModelError(RuntimeError):
    pass


def _compute_spec_sha256(spec: BenchSpec) -> str:
    raw = json.dumps(spec.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


class ZemaxService:
    """Thread-safe controller for the on-demand Zemax OpticStudio ZOS-API worker.

    Guarantees:
    - Atomic lock across write -> load_zmx -> analysis with unique per-sync .zmx files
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
        allow_extension_mutation: bool = False,
        resource_key: str | None = None,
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
        self.allow_extension_mutation = allow_extension_mutation
        self._resource_key = resource_key or (os.path.normcase(os.path.realpath(detected_path)) if detected_path else "OpticStudio:0")
        self._tx_mode = "standalone"
        self._trusted_digest = None
        self._recovery_spec = None
        self._connected: bool = False
        self._last_info: dict[str, Any] = {
            "connected": False,
            "mode": "disconnected" if self._enabled else "disabled",
        }
        self._last_synced_zmx: Path | None = None
        self._last_synced_spec: BenchSpec | None = None
        self._active_spec_sha: str | None = None
        self._loaded_spec_sha256: str | None = None
        self._model_revision = uuid.uuid4().hex

        self._pop_jobs: dict[str, dict[str, Any]] = {}
        self._huygens_jobs: dict[str, dict[str, Any]] = {}
        self._scan_jobs_lock = threading.Lock()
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
        allow_extension_mutation: bool = False,
        resource_key: str | None = None,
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
        out["tx_status"] = self.tx_status
        if out["tx_status"]["status"] == "DIRTY":
            out.update(connected=False, system=None)
        out["installed"] = self._installed
        out["detected_path"] = self._detected_path
        if not self._enabled:
            out["connected"] = False
            out["mode"] = "disabled"
        return out

    def _is_proc_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _invalidate_model_identity(self) -> None:
        self._active_spec_sha = self._loaded_spec_sha256 = None
        self._model_revision = uuid.uuid4().hex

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
            self._invalidate_model_identity()
            self._last_info = {"connected": False, "mode": "disconnected"}

    def _stderr_tail(self) -> str:
        return "\n".join(self._stderr_ring).strip()

    def _spawn_worker_locked(self, handshake_timeout_s: float = 25.0) -> None:
        if self._is_proc_alive():
            return
        self._invalidate_model_identity()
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
        max_total_s: float | None = None,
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
        hard_deadline = time.monotonic() + float(max_total_s) if max_total_s else None
        while True:
            now = time.monotonic()
            rem = deadline - now
            if hard_deadline is not None:
                rem = min(rem, hard_deadline - now)
                if now >= hard_deadline:
                    self._kill_proc_now()
                    raise RuntimeError(
                        f"Zemax 指令 {cmd} 总耗时超过上限 ({max_total_s:.0f}s)，已自动回收工作进程，请适当降低采样率或平面数。"
                    )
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
                    error = str(msg.get("error") or "Zemax 执行失败")
                    if cmd in ("run_pop", "run_huygens_psf") and msg.get("traceback"):
                        error += "\n" + str(msg["traceback"])
                    raise RuntimeError(error)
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
            self._tx_mode = info.get("mode", mode)
            self._trusted_digest = None
            self._last_synced_spec = None
            self._invalidate_model_identity()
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

    def _journal(self):
        mode = self._last_info.get("mode")
        if mode in ("extension", "standalone"):
            self._tx_mode = mode
        return ZemaxTransactionJournal(self.jobs_root, self._tx_mode, self._resource_key)

    @property
    def tx_status(self):
        return self._journal().read()

    @contextmanager
    def _owner(self):
        journal = self._journal()
        if journal.mode == "extension" and not self.allow_extension_mutation:
            raise PermissionError("Zemax extension is read-only")
        with CrossProcessMutex(journal.mode, self._resource_key) as mutex:
            try:
                journal.check(mutex.abandoned)
                yield journal
            except BaseException as exc:
                if journal.status in ("STARTED", "RESTORING"):
                    journal.dirty(exc)
                if journal.status == "DIRTY":
                    self._kill_proc_now()
                    raise ZemaxDirtyStateError(str(exc)) from exc
                raise

    def _state_digest(self, info, spec):
        if not info.get("connected") or info.get("mode") != self._tx_mode or not info.get("system"):
            raise ZemaxDirtyStateError("Missing Zemax readback")
        system = info["system"]
        native = (self._is_proc_alive() or "num_surfaces" in system
                  or any("type" in s for s in system.get("surfaces") or []))
        if (not system.get("surfaces") or system.get("readback_complete") is False
                or native and (
                    system.get("readback_complete") is not True
                    or len(system["surfaces"]) != system.get("num_surfaces")
                    or any(
                        (s.get("conic") is None and s.get("type") not in _CONIC_EXEMPT_KINDS)
                        or "parameters" not in s
                        for s in system["surfaces"]
                    ))):
            raise ZemaxDirtyStateError("Incomplete native optical readback")
        return baseline_digest(dict(mode=info["mode"], system=system))

    def _readback(self, spec):
        try:
            return self._state_digest(self._rpc_locked("ping", timeout_s=8.0), spec)
        except Exception as exc:
            self._journal().dirty(exc)
            raise ZemaxDirtyStateError("Zemax readback unavailable") from exc

    def _commit_load(self, journal, info, spec):
        # Explicit sync intentionally establishes a new baseline, not a temporary trial.
        if self._proc is not None or self._is_proc_alive() or "system" in info or "mode" in info:
            expected = self._state_digest(info, spec)
            journal.bind_readback(expected, baseline_digest(spec) if spec else None)
            post = self._readback(spec)
        else:
            # In-process spec-only backends have no ZOS-API system to query.
            post = baseline_digest(self._last_synced_spec if spec else self._last_synced_zmx.read_bytes())
        journal.restoring()
        journal.complete(post)
        self._trusted_digest = post
        self._recovery_spec = spec

    def recover_dirty(self, baseline=None):
        with self._lock:
            journal = self._journal()
            if journal.mode != "standalone":
                raise ZemaxDirtyStateError("Reconnect standalone for recovery")
            self._require_enabled("Zemax recovery")
            spec = baseline or self._recovery_spec
            if spec is None:
                raise ZemaxDirtyStateError("A known clean baseline is required")
            with CrossProcessMutex(journal.mode, self._resource_key) as mutex:
                if mutex.abandoned or journal.status in ("STARTED", "RESTORING"):
                    journal.dirty("Interrupted Zemax owner", abandoned_mutex=mutex.abandoned)
                if journal.status != "DIRTY":
                    return journal.read()
                expected_spec = journal.read().get("prescription_digest")
                if expected_spec and baseline_digest(spec) != expected_spec:
                    raise ZemaxDirtyStateError("Recovery prescription mismatch")
                try:
                    if not self._connected:
                        self._last_info = self._rpc_locked("connect", {"mode": "standalone"}, timeout_s=60)
                        self._connected = bool(self._last_info.get("connected"))
                    if self._last_info.get("mode") != "standalone":
                        raise ZemaxDirtyStateError("Not standalone")
                    info, _ = self._load_spec_locked(spec)
                    post = self._readback(spec)
                    if post != self._state_digest(info, spec):
                        raise ZemaxDirtyStateError("Unstable recovery readback")
                    journal.recover_dirty(post, reloaded_spec_digest=baseline_digest(spec))
                    self._trusted_digest = post
                    self._recovery_spec = spec.model_copy(deep=True)
                    return journal.read()
                except Exception as exc:
                    journal.dirty(exc)
                    self._kill_proc_now()
                    raise ZemaxDirtyStateError(str(exc)) from exc

    def _sync_bench_locked(self, spec: BenchSpec) -> tuple[dict[str, Any], str]:
        with self._owner() as journal:
            if not self._connected:
                raise RuntimeError("请先连接 Zemax")
            spec = spec.model_copy(deep=True)
            return self._sync_owned(journal, spec)

    def _sync_owned(self, journal, spec):
        if self._trusted_digest and "system" in self._last_info:
            if self._readback(self._last_synced_spec) != self._trusted_digest:
                journal.dirty("Zemax sync pre-state mismatch")
                raise ZemaxDirtyStateError("Zemax sync pre-state mismatch")
        journal.start(baseline_digest(spec))
        self._recovery_spec = spec
        info, sha = self._load_spec_locked(spec)
        self._commit_load(journal, info, spec)
        return info, sha

    def _load_spec_locked(self, spec: BenchSpec) -> tuple[dict[str, Any], str]:
        """Atomically write unique .zmx file and load into OpticStudio while caller holds `self._lock`."""
        if not self._connected:
            raise RuntimeError("请先点击「连接 Zemax 引擎」再同步当前光路。")
        spec_sha = _compute_spec_sha256(spec)
        zmx_text = self.sim_service.export_zmx(spec)
        out_path = self.jobs_root / f"synced_{spec_sha}_{uuid.uuid4().hex[:6]}.zmx"
        out_path.write_text(zmx_text, encoding="utf-8")
        self._invalidate_model_identity()
        info = self._rpc_locked(
            "load_zmx",
            {"path": str(out_path), "label": f"{spec.title} (来自工作台)"},
            timeout_s=30.0,
        )
        self._last_info = info
        self._last_synced_zmx = out_path
        self._last_synced_spec = spec
        self._active_spec_sha = self._loaded_spec_sha256 = spec_sha
        self._prune_old_synced_files()
        return dict(info), spec_sha

    def sync_bench(self, spec: BenchSpec) -> dict[str, Any]:
        """Export current BenchSpec to a unique .zmx and load into the connected Zemax instance."""
        self._require_enabled("同步光路到 Zemax")
        with self._lock:
            info, spec_sha = self._sync_bench_locked(spec)
            info["spec_sha256"] = spec_sha
            info["model_revision"] = self._model_revision
            return self._decorate_status(info)

    def load_uploaded_file(self, filename: str, raw_bytes: bytes) -> dict[str, Any]:
        self._require_enabled("加载镜头文件到 Zemax")
        safe_name = Path(filename or "uploaded.zmx").name
        suffix = Path(safe_name).suffix.lower()
        if suffix not in (".zmx", ".zos"):
            raise ValueError("仅支持上传 .zmx 或 .zos 镜头文件")
        out_path = self.jobs_root / f"upload_{uuid.uuid4().hex[:8]}_{safe_name}"
        with self._lock, self._owner() as journal:
            if not self._connected:
                raise RuntimeError("请先点击「连接 Zemax 引擎」再加载镜头文件。")
            journal.start(baseline_digest(raw_bytes))
            out_path.write_bytes(raw_bytes)
            self._invalidate_model_identity()
            info = self._rpc_locked("load_zmx", {"path": str(out_path), "label": safe_name}, timeout_s=30.0)
            self._last_info = info
            self._last_synced_zmx = out_path
            self._last_synced_spec = None
            self._commit_load(journal, info, None)
            self._active_spec_sha = hashlib.sha256(raw_bytes).hexdigest()[:16]
            return self._decorate_status({**info, "spec_sha256": None, "model_revision": self._model_revision})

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
            if self.tx_status["status"] == "DIRTY":
                raise ZemaxDirtyStateError("DIRTY Zemax resource")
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
                comparison = self._build_lensbench_comparison(
                    req.spec, z_res.get("summary") or {}, field_index=req.field_index,
                    wave_index=req.wave_index, psf_sampling=req.psf_sampling,
                )
            else:
                comparison = {"ok": False, "error": "当前 Zemax 加载模型与工作台处方不一致，已跳过对照。", "rows": []}

        z_res["comparison"] = comparison
        z_res["elapsed_s"] = round(time.perf_counter() - t0, 3)
        return z_res

    def _build_lensbench_comparison(
        self, spec: BenchSpec, z_sum: dict[str, Any], *, field_index: int = 1,
        wave_index: int = 1, psf_sampling: int = 64,
    ) -> dict[str, Any]:
        """Run LensBench on the same BenchSpec and produce a structured metric-by-metric comparison."""
        try:
            opts = PlotOptions(field_index=max(0, field_index - 1), psf_sampling=psf_sampling)
            lb_res = self.sim_service.analyze_single(spec, include_plots=False, options=opts)
        except Exception as exc:
            return {"ok": False, "error": f"LensBench 对照运行失败: {exc}", "rows": []}

        # Detect LensBench license/engine errors cleanly so Zemax results still shine
        lb_errs = lb_res.get("errors") or []
        summary_data = lb_res.get("summary") or {}
        if lb_errs and not summary_data:
            return {"ok": False, "error": f"LensBench 当前不可用（{lb_errs[0]}）", "rows": []}

        lb_summary = extract_lensbench_imaging_scalars(lb_res, opts.field_index)
        # The scalar wavefront defaults to primary; the pack retains each monochromatic value.
        if wave_index != spec.source.primary_index + 1:
            wave_keys = {"wavefront_rms_waves": "opd_rms_waves", "wavefront_pv_waves": "opd_pv_waves",
                         "opd_rms_waves": "opd_rms_waves", "opd_pv_waves": "opd_pv_waves", "strehl": "strehl"}
            for item in successful_metrics(lb_res):
                key = wave_keys.get(item.get("metric_id") or item.get("id"))
                samples = (item.get("qualifiers") or {}).get("per_wavelength")
                if key and samples:
                    value = samples[wave_index - 1].get("value") if 1 <= wave_index <= len(samples) else None
                    lb_summary[key] = value if _valid_num(value) else None
        for direction in ("t", "s"):
            lb_summary[f"mtf_50_{direction}"] = _extract_scalar_from_analysis(
                f"mtf_{direction}", lb_res, field_index=opts.field_index, mtf_freq=50.0,
            )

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
            if _valid_num(zv) and _valid_num(lv):
                diff = round(zv - lv, 5)
                denom = max(abs(zv), abs(lv))
                if denom > 1e-9:
                    rel_pct = round(abs(zv - lv) / denom * 100.0, 2)
            rows.append(
                {
                    "key": key,
                    "label": label,
                    "unit": unit,
                    "zemax": round(zv, 5) if _valid_num(zv) else None,
                    "lensbench": round(lv, 5) if _valid_num(lv) else None,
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
        return self._start_scan_job(req, self._pop_jobs, "run_pop", "zpop", "POP")

    def get_pop_job(self, job_id: str) -> dict[str, Any]:
        return self._get_scan_job(self._pop_jobs, job_id, "POP")

    def cancel_pop_job(self, job_id: str) -> dict[str, Any]:
        return self._cancel_scan_job(self._pop_jobs, job_id, "POP")

    def start_huygens_job(self, req: ZemaxHuygensRequest) -> dict[str, Any]:
        return self._start_scan_job(req, self._huygens_jobs, "run_huygens_psf", "zhpsf", "惠更斯 PSF")

    def get_huygens_job(self, job_id: str) -> dict[str, Any]:
        return self._get_scan_job(self._huygens_jobs, job_id, "惠更斯 PSF")

    def cancel_huygens_job(self, job_id: str) -> dict[str, Any]:
        return self._cancel_scan_job(self._huygens_jobs, job_id, "惠更斯 PSF")

    def research_plane(self, baseline: BenchSpec, req: ZemaxHuygensRequest | ZemaxPopRequest, *, pupils=()) -> dict[str, Any]:
        """Private full-resolution capture. Never load into an interactive GUI."""
        self._require_enabled("研究采集")
        with self._lock, self._owner() as journal:
            if not self._connected:
                raise ValueError("请先在独立 Zemax 实例连接并同步当前基线处方")
            info = self._rpc_locked("ping", timeout_s=8.0)
            if info.get("mode") != "standalone" or not info.get("connected"):
                raise ValueError("研究采集只允许已同步的 standalone 实例")
            baseline = baseline.model_copy(deep=True)
            if self._loaded_spec_sha256 != _compute_spec_sha256(baseline) or not self._trusted_digest:
                self._sync_owned(journal, baseline)
            journal.start(self._trusted_digest, prescription_digest=baseline_digest(baseline))
            if self._readback(baseline) != self._trusted_digest:
                raise ZemaxDirtyStateError("Zemax pre-state mismatch")
            restore_error = None
            try:
                self._load_spec_locked(req.spec)
                params = req.model_dump(exclude={"spec", "sync_from_spec", "expected_spec_sha256"})
                cmd = "run_pop" if isinstance(req, ZemaxPopRequest) else "run_huygens_psf"
                result = self._rpc_locked(cmd, dict(params, research_raw=True, z_scan=False),
                                          timeout_s=180.0, max_total_s=240.0)
                if pupils:
                    result["rays"] = self._rpc_locked("research_rays", dict(
                        pupils=pupils, wave=req.wave_index, field=req.field_index), timeout_s=90)
                return result
            except Exception as exc:
                if "Zemax restore failed" in str(exc):
                    restore_error = exc
                raise
            finally:
                journal.restoring()
                restored, _ = self._load_spec_locked(baseline)
                post = self._state_digest(restored, baseline)
                if post == self._trusted_digest:
                    post = self._readback(baseline)
                if restore_error:
                    raise ZemaxDirtyStateError(str(restore_error))
                journal.complete(post)

    def run_huygens_psf_sync(self, req: ZemaxHuygensRequest, timeout_s: float = 180.0) -> dict[str, Any]:
        """Run Huygens PSF synchronously; timeout_s bounds worker inactivity."""
        self._require_enabled("Zemax 惠更斯 PSF")
        with self._lock:
            return self._run_scan_locked("run_huygens_psf", req, timeout_s=timeout_s, max_total_s=240.0)

    def _run_scan_locked(
        self, cmd: str, req: ZemaxPopRequest | ZemaxHuygensRequest, *,
        timeout_s: float, max_total_s: float | None = None, cancel_file: Path | None = None,
        on_progress: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        if self.tx_status["status"] == "DIRTY":
            raise ZemaxDirtyStateError("DIRTY Zemax resource")
        if not self._connected:
            raise RuntimeError("请先点击「连接 Zemax 引擎」。")
        params = req.model_dump(mode="json", exclude={"spec", "sync_from_spec", "expected_spec_sha256"})
        if cancel_file is not None:
            params["cancel_file"] = str(cancel_file)
        with self._owner() as journal:
            if req.sync_from_spec and req.spec is not None:
                self._sync_owned(journal, req.spec.model_copy(deep=True))
            elif not req.sync_from_spec and req.expected_spec_sha256 is not None:
                if self._loaded_spec_sha256 != req.expected_spec_sha256:
                    raise _StaleScanModelError(_STALE_SCAN_MODEL)
            spec_sha, revision = self._loaded_spec_sha256, self._model_revision
            spec = self._last_synced_spec
            live = (self._proc is not None or self._is_proc_alive() or "system" in self._last_info
                    or self._last_info.get("mode") in ("standalone", "extension"))
            pre = self._readback(spec) if live else baseline_digest(spec)
            journal.start(self._trusted_digest or pre, prescription_digest=baseline_digest(spec) if spec else None)
            if live and self._trusted_digest and pre != self._trusted_digest:
                raise ZemaxDirtyStateError("Zemax scan pre-state mismatch")
            try:
                result = self._rpc_locked(cmd, params, on_progress=on_progress, timeout_s=timeout_s, max_total_s=max_total_s)
            except Exception as exc:
                if "Zemax restore failed" in str(exc):
                    journal.dirty(exc)
                raise
            finally:
                # Worker restores the working distance and POP settings in its finally.
                if journal.status == "STARTED":
                    journal.restoring()
                    journal.complete(self._readback(spec) if live else baseline_digest(spec))
        result["spec_sha256"] = spec_sha
        result["model_revision"] = revision
        # The browser sends thin snapshots without the original per-plane box_um.
        best = (result.get("axial_summary") or {}).get("best_plane_index", result.get("best_plane_index"))
        planes = result.get("planes") or []
        if type(best) is int and 0 <= best < len(planes) and planes[best].get("box_um") is not None:
            result.setdefault("config", {})["window_um"] = planes[best]["box_um"]
        if cmd == "run_huygens_psf" and isinstance(req, ZemaxHuygensRequest):
            from .fast_rail import analyze_axicon_huygens_guard
            guard = analyze_axicon_huygens_guard(
                req.spec,
                int(req.pupil_sampling),
                int(req.image_sampling),
                float(req.image_delta_um),
                wave_index=int(req.wave_index),
            )
            result["sampling_guard"] = guard
            if guard.get("warnings"):
                existing = list(result.get("warnings") or [])
                for w in guard["warnings"]:
                    if w not in existing:
                        existing.append(w)
                result["warnings"] = existing
        return result

    def _prune_scan_jobs_locked(self) -> None:
        for jobs in (self._pop_jobs, self._huygens_jobs):
            terminal = [jid for jid, job in jobs.items() if job["status"] not in _ACTIVE_SCAN_STATUSES]
            for jid in terminal[:-MAX_TERMINAL_SCAN_JOBS]:
                del jobs[jid]

    def _start_scan_job(
        self, req: ZemaxPopRequest | ZemaxHuygensRequest,
        jobs: dict[str, dict[str, Any]], cmd: str, prefix: str, label: str,
    ) -> dict[str, Any]:
        self._require_enabled("Zemax POP 物理光学传播" if cmd == "run_pop" else f"Zemax {label}")
        if not self._connected:
            raise RuntimeError("请先点击「连接 Zemax 引擎」。")
        job_id = f"{prefix}-{uuid.uuid4().hex[:10]}"
        cancel_file = self.jobs_root / f"{job_id}.cancel"
        total = req.num_planes if req.z_scan else 1
        job = {
            "job_id": job_id,
            "status": "running",  # The existing polling API uses running for queued work too.
            "done": 0,
            "total": total,
            "progress_pct": 0.0,
            "message": f"Zemax {label} 任务已排队...",
            "started_at": time.time(),
            "elapsed_s": 0.0,
            "result": None,
            "error": None,
            "cancel_file": str(cancel_file),
        }
        with self._scan_jobs_lock:
            self._prune_scan_jobs_locked()
            active = sum(
                j["status"] in _ACTIVE_SCAN_STATUSES
                for group in (self._pop_jobs, self._huygens_jobs) for j in group.values()
            )
            if active >= MAX_ACTIVE_SCAN_JOBS:
                raise RuntimeError("OB-ZMX-429: 当前已有多个 Zemax 扫描任务正在运行或排队，请等待完成或先取消后再试。")
            jobs[job_id] = job
            initial = {k: v for k, v in job.items() if k != "cancel_file"}

        def _update(**changes: Any) -> None:
            with self._scan_jobs_lock:
                job.update(changes)

        def _worker() -> None:
            t0 = time.perf_counter()
            result = None
            error = error_id = None
            try:
                def _on_prog(done: int, tot: int, msg: str) -> None:
                    pct = round(done / max(tot, 1) * 100.0, 1)
                    _update(
                        done=done,
                        total=tot,
                        progress_pct=pct,
                        message=msg,
                        elapsed_s=round(time.perf_counter() - t0, 2),
                    )

                # A concurrent request cannot swap the model between sync and analysis.
                with self._lock:
                    if not cancel_file.exists():
                        _update(message=f"正在运行 Zemax {label}...")
                        result = self._run_scan_locked(
                            cmd, req, on_progress=_on_prog, timeout_s=180.0, max_total_s=240.0, cancel_file=cancel_file,
                        )
            except Exception as exc:
                err = record_error("OB-ZMX-500", str(exc), exc=exc, context={"job_id": job_id})
                error_id = err["trace_id"]
                message = _STALE_SCAN_MODEL if isinstance(exc, _StaleScanModelError) else f"{label} 扫描失败，请查看诊断日志。"
                error = f"{message}（诊断 ID: #{error_id}）"
            finally:
                with self._scan_jobs_lock:
                    cancelled = cancel_file.exists()
                    try:
                        cancel_file.unlink(missing_ok=True)
                    except OSError:
                        pass
                    job.update(
                        status="error" if error else "cancelled" if cancelled else "done",
                        progress_pct=job["progress_pct"] if error or cancelled else 100.0,
                        elapsed_s=round(time.perf_counter() - t0, 2),
                        message=error or ("已取消" if cancelled else f"{label} 分析已完成"),
                        result=result,
                        error=error,
                        error_id=error_id,
                    )
                    jobs[job_id] = jobs.pop(job_id)  # Order terminal retention by completion.
                    self._prune_scan_jobs_locked()

        try:
            threading.Thread(target=_worker, daemon=True).start()
        except RuntimeError:
            with self._scan_jobs_lock:
                del jobs[job_id]
            raise
        return initial

    def _get_scan_job(self, jobs: dict[str, dict[str, Any]], job_id: str, label: str) -> dict[str, Any]:
        with self._scan_jobs_lock:
            j = jobs.get(job_id)
            if j is None:
                raise KeyError(f"未找到 {label} 任务: {job_id}")
            out = {k: v for k, v in j.items() if k != "cancel_file"}
            if out["status"] in _ACTIVE_SCAN_STATUSES:
                out["elapsed_s"] = round(time.time() - out["started_at"], 2)
            return out

    def _cancel_scan_job(self, jobs: dict[str, dict[str, Any]], job_id: str, label: str) -> dict[str, Any]:
        with self._scan_jobs_lock:
            j = jobs.get(job_id)
            if j is None:
                raise KeyError(f"未找到 {label} 任务: {job_id}")
            if j["status"] in _ACTIVE_SCAN_STATUSES:
                Path(j["cancel_file"]).write_text("cancel", encoding="utf-8")
                j["message"] = f"正在取消 {label} 扫描..."
            return {k: v for k, v in j.items() if k != "cancel_file"}
