"""Application feature settings, local Zemax detection, and LensBench `lb.exe` discovery.

Persists user preferences (Zemax toggle, discovered/custom LensBench `lb.exe` path,
and optional static update feed URL) in `data/app_settings.json`.
"""

from __future__ import annotations

import ctypes
import json
import os
import string
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .models import UISettingsRequest


_TRUTHY = {"1", "true", "yes", "on", "enable", "enabled"}
_FALSY = {"0", "false", "no", "off", "disable", "disabled"}

_SKIP_SCAN_DIRS = {
    "windows",
    "$recycle.bin",
    "system volume information",
    "recovery",
    "perflogs",
    "msocache",
    "winsxs",
    "node_modules",
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    "site-packages",
    "temp",
    "tmp",
    "cache",
    "caches",
    "nvidia",
    "amd",
    "intel",
    "package cache",
    "windowsapps",
    "installer",
    "steamlibrary",
}

_SKIP_APPDATA_SUBDIRS = {
    "temp",
    "microsoft",
    "google",
    "packages",
    "mozilla",
    "nvidia",
    "npm-cache",
    "pip",
    "uv",
    "yarn",
    "crashdumps",
    "d3dscache",
    "iconcache",
}


def parse_env_bool(name: str) -> bool | None:
    raw = os.environ.get(name)
    if raw is None:
        return None
    val = raw.strip().lower()
    if val in _TRUTHY:
        return True
    if val in _FALSY:
        return False
    return None


def _fixed_windows_drives() -> list[Path]:
    """Return fixed local drives (e.g. D:\\, E:\\, C:\\) without touching optical/network drives."""
    if os.name != "nt":
        return [Path.home()]
    drives: list[Path] = []
    try:
        get_drive_type = ctypes.windll.kernel32.GetDriveTypeW
        DRIVE_FIXED = 3
        for letter in string.ascii_uppercase:
            root = f"{letter}:\\"
            if get_drive_type(root) == DRIVE_FIXED and Path(root).exists():
                drives.append(Path(root))
    except Exception:
        for letter in ("D", "E", "F", "G", "C"):
            p = Path(f"{letter}:\\")
            if p.exists():
                drives.append(p)
    # Scan non-system drives first (usually faster and where lab tools live), then C:\
    drives.sort(key=lambda p: (str(p).upper().startswith("C:"), str(p).upper()))
    return drives


def inspect_lensbench_exe(exe_path: Path | str | None) -> dict[str, Any]:
    """Check whether `lb.exe` exists and whether its bridge runtime bundle looks complete."""
    if not exe_path:
        return {
            "path": "",
            "exists": False,
            "complete": False,
            "missing_notes": ["未配置 lb.exe 路径"],
            "score": 0,
        }
    p = Path(str(exe_path).strip().strip('"'))
    try:
        exists = p.is_file()
    except OSError:
        exists = False
    if not exists:
        return {
            "path": str(p),
            "exists": False,
            "complete": False,
            "missing_notes": ["文件不存在"],
            "score": 0,
        }

    parent = p.parent
    has_engine_dir = False
    has_py_dll = False
    try:
        has_engine_dir = (parent / "engine").is_dir()
        for child in parent.iterdir():
            lname = child.name.lower()
            if lname.startswith("python") and lname.endswith(".dll"):
                has_py_dll = True
                break
    except OSError:
        pass

    missing: list[str] = []
    if not has_engine_dir:
        missing.append("缺少同级 engine/ 目录")
    if not has_py_dll:
        missing.append("未检测到同级 python*.dll")

    complete = has_engine_dir or has_py_dll
    score = 1 + (2 if has_engine_dir else 0) + (2 if has_py_dll else 0)
    if p.parent.name.lower() == "bridge":
        score += 1
    return {
        "path": str(p.resolve()) if exists else str(p),
        "exists": True,
        "complete": complete,
        "missing_notes": missing,
        "score": score,
    }


def discover_lensbench_executables(
    *,
    root_dir: Path | None = None,
    extra_roots: list[Path] | None = None,
    deep_scan: bool = False,
    timeout_s: float = 12.0,
    max_depth: int = 7,
    stop_on_first_complete: bool = False,
) -> dict[str, Any]:
    """Locate `lb.exe` via fast high-probability probes and optional controlled whole-machine scan."""
    t0 = time.monotonic()
    deadline = t0 + max(1.0, float(timeout_s))
    found_map: dict[str, dict[str, Any]] = {}
    scanned_dirs = 0
    timed_out = False

    def _record(cand: Path) -> bool:
        try:
            if not cand.is_file():
                return False
            resolved = str(cand.resolve())
        except OSError:
            return False
        key = resolved.lower()
        if key not in found_map:
            info = inspect_lensbench_exe(Path(resolved))
            found_map[key] = info
            return bool(info.get("complete"))
        return bool(found_map[key].get("complete"))

    # Stage 1: Fast direct probes (milliseconds)
    fast_candidates: list[Path] = []
    env_lb = os.environ.get("LENSBENCH_EXE", "").strip().strip('"')
    if env_lb:
        fast_candidates.append(Path(env_lb))

    if root_dir is not None:
        rd = Path(root_dir).resolve()
        fast_candidates.extend(
            [
                rd / "bridge" / "lb.exe",
                rd / "LensBench" / "bridge" / "lb.exe",
                rd.parent / "LensBench" / "bridge" / "lb.exe",
                rd.parent / "bridge" / "lb.exe",
            ]
        )

    drives = _fixed_windows_drives() if extra_roots is None else [Path(r) for r in extra_roots if Path(r).exists()]
    for drv in drives:
        fast_candidates.extend(
            [
                drv / "LensBench" / "bridge" / "lb.exe",
                drv / "lensbench" / "bridge" / "lb.exe",
                drv / "bridge" / "lb.exe",
                drv / "Program Files" / "LensBench" / "bridge" / "lb.exe",
                drv / "Program Files (x86)" / "LensBench" / "bridge" / "lb.exe",
            ]
        )
        # Depth-1 folder probes like D:\Tools\LensBench\bridge\lb.exe
        try:
            with os.scandir(drv) as it:
                for entry in it:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    lname = entry.name.lower()
                    if lname in _SKIP_SCAN_DIRS:
                        continue
                    base = Path(entry.path)
                    fast_candidates.append(base / "LensBench" / "bridge" / "lb.exe")
                    fast_candidates.append(base / "bridge" / "lb.exe")
                    if "lensbench" in lname:
                        fast_candidates.append(base / "lb.exe")
        except OSError:
            pass

    if extra_roots is None:
        home = Path.home()
        local_app = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
        fast_candidates.extend(
            [
                local_app / "LensBench" / "bridge" / "lb.exe",
                home / "LensBench" / "bridge" / "lb.exe",
                home / "Desktop" / "LensBench" / "bridge" / "lb.exe",
                home / "Downloads" / "LensBench" / "bridge" / "lb.exe",
                home / "Documents" / "LensBench" / "bridge" / "lb.exe",
            ]
        )

    for c in fast_candidates:
        if _record(c) and stop_on_first_complete:
            break

    # Stage 2: Controlled whole-machine scan when requested (or fast probes found nothing)
    need_deep = deep_scan and not (stop_on_first_complete and any(v["complete"] for v in found_map.values()))
    if need_deep:
        scan_roots: list[tuple[Path, int]] = []
        if extra_roots is not None:
            scan_roots.extend((Path(r), max_depth) for r in extra_roots if Path(r).exists())
        else:
            home = Path.home()
            for sub in ("Desktop", "Downloads", "Documents"):
                p = home / sub
                if p.is_dir():
                    scan_roots.append((p, 4))
            for drv in drives:
                scan_roots.append((drv, max_depth))

        visited_dirs: set[str] = set()
        for start_root, limit_depth in scan_roots:
            if time.monotonic() >= deadline:
                timed_out = True
                break
            stack: list[tuple[str, int, bool]] = [(str(start_root), 0, False)]
            while stack:
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                cur_dir, depth, in_appdata = stack.pop()
                norm_dir = cur_dir.lower()
                if norm_dir in visited_dirs:
                    continue
                visited_dirs.add(norm_dir)
                scanned_dirs += 1
                try:
                    with os.scandir(cur_dir) as it:
                        for entry in it:
                            name_low = entry.name.lower()
                            try:
                                is_dir = entry.is_dir(follow_symlinks=False)
                            except OSError:
                                continue
                            if not is_dir:
                                if name_low == "lb.exe":
                                    if _record(Path(entry.path)) and stop_on_first_complete:
                                        stack.clear()
                                        break
                                continue
                            if depth >= limit_depth:
                                continue
                            if name_low in _SKIP_SCAN_DIRS:
                                continue
                            if in_appdata and name_low in _SKIP_APPDATA_SUBDIRS:
                                continue
                            next_appdata = in_appdata or (name_low == "appdata")
                            stack.append((entry.path, depth + 1, next_appdata))
                except OSError:
                    continue
            if stop_on_first_complete and any(v["complete"] for v in found_map.values()):
                break

    candidates = sorted(
        found_map.values(),
        key=lambda item: (int(bool(item["complete"])), int(item["score"]), -len(item["path"])),
        reverse=True,
    )
    best = candidates[0]["path"] if candidates else None
    return {
        "found": bool(best),
        "best_path": best,
        "candidates": candidates,
        "scanned_dirs": scanned_dirs,
        "elapsed_s": round(time.monotonic() - t0, 2),
        "timed_out": timed_out,
        "deep_scan": bool(deep_scan),
    }


def _validate_http_url(url: str) -> str:
    s = (url or "").strip()
    if not s:
        return ""
    parts = urlsplit(s)
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        raise ValueError("更新源地址必须是有效的 http:// 或 https:// URL")
    return s


def detect_local_zemax() -> dict[str, Any]:
    """Safely check whether Zemax OpticStudio ZOS-API is installed on this machine.

    Only checks filesystem paths and Windows registry metadata — never imports
    `pythonnet` or loads any .NET/OpticStudio DLLs.
    """
    candidates: list[Path] = []
    env_dir = os.environ.get("ZEMAX_DIR", "").strip()
    if env_dir:
        candidates.append(Path(env_dir) / "ZOSAPI_NetHelper.dll")

    candidates.append(
        Path.home() / "Documents" / "Zemax" / "ZOS-API" / "Libraries" / "ZOSAPI_NetHelper.dll"
    )

    if os.name == "nt":
        try:
            import winreg

            for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                try:
                    with winreg.OpenKey(hive, r"Software\Zemax") as key:
                        zroot, _ = winreg.QueryValueEx(key, "ZemaxRoot")
                        if zroot:
                            candidates.append(Path(zroot) / "ZOS-API" / "Libraries" / "ZOSAPI_NetHelper.dll")
                except OSError:
                    pass
        except Exception:
            pass

        for base in (Path(r"C:\Program Files"), Path(r"D:\zemax"), Path(r"C:\Zemax")):
            if base.exists():
                candidates.append(base / "ZOSAPI_NetHelper.dll")
                if base.name.lower() == "program files":
                    try:
                        for child in base.iterdir():
                            lname = child.name.lower()
                            if child.is_dir() and ("zemax" in lname or "opticstudio" in lname):
                                candidates.append(child / "ZOSAPI_NetHelper.dll")
                    except OSError:
                        pass

    seen: set[str] = set()
    for p in candidates:
        key = str(p).lower()
        if key in seen:
            continue
        seen.add(key)
        try:
            if p.exists():
                return {
                    "installed": True,
                    "detected_path": str(p.parent),
                    "reason": f"已检测到 ZOS-API 库：{p.parent}",
                }
        except OSError:
            continue

    return {
        "installed": False,
        "detected_path": None,
        "reason": "未在本机检测到 Zemax OpticStudio（ZOSAPI_NetHelper.dll）",
    }


class AppSettingsStore:
    """Thread-safe JSON settings store for OpticBench runtime switches."""

    def __init__(self, path: Path, detector=detect_local_zemax, *, root_dir: Path | None = None) -> None:
        self.path = Path(path)
        self.root_dir = Path(root_dir).resolve() if root_dir is not None else self.path.resolve().parent.parent
        self._detector = detector
        self._lock = threading.Lock()
        self._data: dict[str, Any] = self._load_unlocked()
        self._detection: dict[str, Any] = self._safe_detect()
        self._lb_last_scan: dict[str, Any] | None = None
        self._lb_scanning: bool = False

    def _safe_detect(self) -> dict[str, Any]:
        try:
            res = self._detector()
            if isinstance(res, dict):
                return {
                    "installed": bool(res.get("installed")),
                    "detected_path": res.get("detected_path"),
                    "reason": str(res.get("reason") or ""),
                }
        except Exception:
            pass
        return {"installed": False, "detected_path": None, "reason": "本机 Zemax 检测失败"}

    def _load_unlocked(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except Exception:
            return {}

    def _save_unlocked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    @staticmethod
    def _ui_payload(raw):
        # Keep the legacy settings shape until a client saves an explicit mode.
        exclude = {"approval_mode"} if raw and "approval_mode" not in raw else set()
        return UISettingsRequest.model_validate(raw).model_dump(exclude=exclude)

    def get_ui_settings(self) -> dict[str, Any]:
        with self._lock:
            return self._ui_payload(self._data.get("ui", {}))

    def set_ui_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            ui = self._ui_payload({**self._data.get("ui", {}), **patch})
            self._data["ui"] = ui
            self._save_unlocked()
            return dict(ui)

    def refresh_detection(self) -> dict[str, Any]:
        with self._lock:
            self._detection = self._safe_detect()
            return self._build_zemax_state_unlocked()

    def _build_zemax_state_unlocked(self) -> dict[str, Any]:
        env_override = parse_env_bool("OPTICBENCH_ENABLE_ZEMAX")
        user_override = self._data.get("zemax_enabled")
        if not isinstance(user_override, bool):
            user_override = None
        installed = bool(self._detection.get("installed"))

        if env_override is not None:
            enabled = env_override
            source = "env"
        elif user_override is not None:
            enabled = user_override
            source = "user"
        else:
            enabled = installed
            source = "auto"

        return {
            "enabled": enabled,
            "installed": installed,
            "detected_path": self._detection.get("detected_path"),
            "detection_reason": self._detection.get("reason", ""),
            "user_override": user_override,
            "env_override": env_override,
            "source": source,
        }

    def get_zemax_settings(self) -> dict[str, Any]:
        with self._lock:
            return self._build_zemax_state_unlocked()

    def set_zemax_enabled(self, enabled: bool | None) -> dict[str, Any]:
        """Set explicit user override (`True`/`False`) or reset to auto-detect (`None`)."""
        with self._lock:
            if enabled is None:
                self._data.pop("zemax_enabled", None)
            else:
                self._data["zemax_enabled"] = bool(enabled)
            self._save_unlocked()
            return self._build_zemax_state_unlocked()

    # ------------------------------------------------------------------
    # LensBench `lb.exe` auto-discovery & persistent configuration
    # ------------------------------------------------------------------
    def _build_lensbench_state_unlocked(self) -> dict[str, Any]:
        env_raw = os.environ.get("LENSBENCH_EXE", "").strip().strip('"')
        user_raw = str(self._data.get("lensbench_exe") or "").strip().strip('"')
        auto_raw = str(self._data.get("lensbench_auto_exe") or "").strip().strip('"')

        chosen = ""
        source = "default"
        if user_raw:
            chosen = user_raw
            source = "user"
        elif env_raw:
            chosen = env_raw
            source = "env"
        elif auto_raw:
            chosen = auto_raw
            source = "auto"

        info = inspect_lensbench_exe(chosen) if chosen else inspect_lensbench_exe(None)
        return {
            "exe_path": info["path"],
            "exists": bool(info["exists"]),
            "complete": bool(info["complete"]),
            "missing_notes": list(info["missing_notes"]),
            "source": source,
            "env_override": env_raw or None,
            "user_path": user_raw or None,
            "auto_path": auto_raw or None,
            "scanning": bool(self._lb_scanning),
            "last_scan": dict(self._lb_last_scan) if self._lb_last_scan else None,
        }

    def get_lensbench_settings(self) -> dict[str, Any]:
        """Strictly read-only LensBench executable status."""
        with self._lock:
            return self._build_lensbench_state_unlocked()

    def set_lensbench_exe(self, exe_path: str | None) -> dict[str, Any]:
        """Persist a custom `lb.exe` path, or pass None/blank to clear user override."""
        cleaned = (exe_path or "").strip().strip('"')
        if cleaned:
            p = Path(cleaned)
            if p.is_dir():
                if (p / "lb.exe").is_file():
                    p = p / "lb.exe"
                elif (p / "bridge" / "lb.exe").is_file():
                    p = p / "bridge" / "lb.exe"
            cleaned = str(p)
        with self._lock:
            if not cleaned:
                self._data.pop("lensbench_exe", None)
            else:
                self._data["lensbench_exe"] = cleaned
            self._save_unlocked()
            return self._build_lensbench_state_unlocked()

    def resolve_initial_lensbench_exe(self) -> dict[str, Any]:
        """Fast startup probe (milliseconds): use saved/env path if valid, else quick local probe."""
        cur = self.get_lensbench_settings()
        if cur["exists"]:
            return cur
        res = discover_lensbench_executables(
            root_dir=self.root_dir,
            deep_scan=False,
            timeout_s=2.0,
            stop_on_first_complete=True,
        )
        with self._lock:
            self._lb_last_scan = res
            if res.get("best_path"):
                self._data["lensbench_auto_exe"] = str(res["best_path"])
                # If a previously saved user path is now missing, keep user_path untouched unless empty
                if not self._data.get("lensbench_exe"):
                    self._save_unlocked()
            return self._build_lensbench_state_unlocked()

    def scan_and_resolve_lensbench(
        self,
        *,
        deep_scan: bool = True,
        apply_best: bool = True,
        timeout_s: float = 15.0,
        stop_on_first_complete: bool = False,
        extra_roots: list[Path] | None = None,
    ) -> dict[str, Any]:
        """Search local fixed drives for `lb.exe`, optionally saving the best match."""
        with self._lock:
            self._lb_scanning = True
        try:
            res = discover_lensbench_executables(
                root_dir=self.root_dir,
                extra_roots=extra_roots,
                deep_scan=deep_scan,
                timeout_s=timeout_s,
                stop_on_first_complete=stop_on_first_complete,
            )
            with self._lock:
                self._lb_last_scan = res
                best = res.get("best_path")
                if best and apply_best:
                    self._data["lensbench_auto_exe"] = str(best)
                    # Replace stale user_path if it no longer exists, or if user explicitly triggered scan
                    existing_user = str(self._data.get("lensbench_exe") or "").strip()
                    if existing_user and not Path(existing_user).is_file():
                        self._data["lensbench_exe"] = str(best)
                    elif not existing_user:
                        pass
                    self._save_unlocked()
                return self._build_lensbench_state_unlocked()
        finally:
            with self._lock:
                self._lb_scanning = False

    # ------------------------------------------------------------------
    # Generic static update feed URL (open-source, read-only, GitHub-free)
    # ------------------------------------------------------------------
    def get_update_feed_url(self) -> str:
        env_url = os.environ.get("OPTICBENCH_UPDATE_FEED_URL", "").strip()
        if env_url:
            try:
                return _validate_http_url(env_url)
            except ValueError:
                pass
        with self._lock:
            return str(self._data.get("update_feed_url") or "").strip()

    def set_update_feed_url(self, url: str) -> str:
        clean = _validate_http_url(url)
        with self._lock:
            if not clean:
                self._data.pop("update_feed_url", None)
            else:
                self._data["update_feed_url"] = clean
            self._save_unlocked()
            return clean
