"""Application feature settings and local Zemax OpticStudio auto-detection.

Persists user preferences (such as enabling/disabling Zemax integration) in
`data/app_settings.json` while supporting automatic local OpticStudio detection
on first launch and optional `OPTICBENCH_ENABLE_ZEMAX=0|1` environment override.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any


_TRUTHY = {"1", "true", "yes", "on", "enable", "enabled"}
_FALSY = {"0", "false", "no", "off", "disable", "disabled"}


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

    def __init__(self, path: Path, detector=detect_local_zemax) -> None:
        self.path = Path(path)
        self._detector = detector
        self._lock = threading.Lock()
        self._data: dict[str, Any] = self._load_unlocked()
        self._detection: dict[str, Any] = self._safe_detect()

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
