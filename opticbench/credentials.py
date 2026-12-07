"""OS-protected AI credential store (Windows DPAPI CryptProtectData, zero external deps).

Secrets are encrypted per-Windows-user via `crypt32.CryptProtectData` and persisted in
`data/ai_credentials.dpapi.json`. Plaintext API keys are never returned to the browser.
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _dpapi_protect(plaintext: bytes) -> bytes:
    if sys.platform != "win32":
        return plaintext
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(plaintext, len(plaintext))
    blob_in = _DATA_BLOB(len(plaintext), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _DATA_BLOB()
    # CRYPTPROTECT_UI_FORBIDDEN = 0x1
    if not crypt32.CryptProtectData(
        ctypes.byref(blob_in),
        "OpticBench AI Credential",
        None,
        None,
        None,
        0x1,
        ctypes.byref(blob_out),
    ):
        raise OSError("Windows DPAPI CryptProtectData failed")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def _dpapi_unprotect(ciphertext: bytes) -> bytes:
    if sys.platform != "win32":
        return ciphertext
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(ciphertext, len(ciphertext))
    blob_in = _DATA_BLOB(len(ciphertext), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _DATA_BLOB()
    if not crypt32.CryptUnprotectData(
        ctypes.byref(blob_in),
        None,
        None,
        None,
        None,
        0x1,
        ctypes.byref(blob_out),
    ):
        raise OSError("Windows DPAPI CryptUnprotectData failed")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def _mask_key(key: str) -> str:
    k = key.strip()
    if not k:
        return ""
    if len(k) <= 8:
        return "****"
    return f"{k[:4]}...{k[-4:]}"


class AiCredentialStore:
    """Thread-safe DPAPI-backed store for AI endpoint & API key."""

    def __init__(self, store_path: Path):
        self.store_path = store_path.resolve()
        self._lock = threading.Lock()

    def _read_raw(self) -> dict[str, Any]:
        if not self.store_path.exists():
            return {}
        try:
            return json.loads(self.store_path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def get_public_config(self) -> dict[str, Any]:
        """Return non-sensitive config for UI rendering (never exposes plaintext key)."""
        with self._lock:
            raw = self._read_raw()
        key = self.get_plaintext_key()
        return {
            "api_base": str(raw.get("api_base") or ""),
            "model": str(raw.get("model") or ""),
            "reasoning_effort": str(raw.get("reasoning_effort") or "auto"),
            "has_api_key": bool(key),
            "key_masked": _mask_key(key),
            "storage": "Windows DPAPI (本机用户加密)" if sys.platform == "win32" else "local_file",
        }

    def get_plaintext_key(self) -> str:
        with self._lock:
            raw = self._read_raw()
        b64 = raw.get("api_key_dpapi_b64")
        if not b64:
            return ""
        try:
            enc = base64.b64decode(str(b64))
            return _dpapi_unprotect(enc).decode("utf-8")
        except Exception:
            return ""

    def resolve_runtime_credentials(
        self,
        api_base: str | None,
        api_key: str | None,
        model: str | None,
    ) -> tuple[str, str, str]:
        """Merge request overrides with stored OS-protected credentials cleanly."""
        with self._lock:
            raw = self._read_raw()
        eff_base = (api_base or "").strip() or str(raw.get("api_base") or "").strip()
        eff_model = (model or "").strip() or str(raw.get("model") or "").strip()
        eff_key = (api_key or "").strip() or self.get_plaintext_key()
        return eff_base, eff_key, eff_model

    def save_config(
        self,
        *,
        api_base: str,
        model: str,
        api_key: str | None = None,
        keep_existing_key: bool = False,
        reasoning_effort: str = "auto",
    ) -> dict[str, Any]:
        with self._lock:
            raw = self._read_raw()
            new_data: dict[str, Any] = {
                "api_base": (api_base or "").strip(),
                "model": (model or "").strip(),
                "reasoning_effort": (reasoning_effort or "auto").strip(),
            }
            if api_key is not None and api_key.strip():
                enc = _dpapi_protect(api_key.strip().encode("utf-8"))
                new_data["api_key_dpapi_b64"] = base64.b64encode(enc).decode("ascii")
            elif keep_existing_key and raw.get("api_key_dpapi_b64"):
                new_data["api_key_dpapi_b64"] = raw["api_key_dpapi_b64"]

            self.store_path.parent.mkdir(parents=True, exist_ok=True)
            self.store_path.write_text(json.dumps(new_data, ensure_ascii=False, indent=2), encoding="utf-8")
            if sys.platform != "win32":
                try:
                    os.chmod(self.store_path, 0o600)
                except OSError:
                    pass
        return self.get_public_config()

    def clear(self) -> dict[str, Any]:
        with self._lock:
            if self.store_path.exists():
                try:
                    self.store_path.unlink()
                except OSError:
                    pass
        return self.get_public_config()
