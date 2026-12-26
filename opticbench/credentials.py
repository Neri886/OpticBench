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
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


def _normalize_api_base(url: str | None) -> str:
    """Canonicalize an OpenAI-compatible base URL for strict credential binding."""
    s = (url or "").strip()
    if not s:
        return ""
    parsed = urlparse(s)
    if parsed.scheme and parsed.netloc:
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower()
        port = parsed.port
        default_port = 80 if scheme == "http" else (443 if scheme == "https" else None)
        netloc = f"{host}:{port}" if (port is not None and port != default_port) else host
        if ":" in host and not host.startswith("["):
            netloc = f"[{host}]:{port}" if (port is not None and port != default_port) else f"[{host}]"
        path = (parsed.path or "").rstrip("/")
        return f"{scheme}://{netloc}{path}"
    return s.rstrip("/").lower()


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
        from .harness.compaction import resolve_context_window_info

        key = self._decrypt_key_from_raw(raw)
        window = raw.get("model_context_window", 0)
        if type(window) is not int or not 0 <= window <= 10_000_000:
            window = 0
        info = resolve_context_window_info(raw.get("model"), discovered=window)
        return {
            "model_context_window": window,
            "resolved_context_window": info["context_window"],
            "context_source": info["source"],
            "context_source_label": info["source_label"],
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
        return self._decrypt_key_from_raw(raw)

    @staticmethod
    def _decrypt_key_from_raw(raw: dict[str, Any]) -> str:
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
        """Merge request overrides with stored OS-protected credentials cleanly.

        Security invariant: a stored API key is strictly bound to its stored `api_base`.
        If the caller specifies a different `api_base` and leaves `api_key` empty,
        we NEVER forward the old provider's secret to the new endpoint.
        """
        with self._lock:
            raw = self._read_raw()
        stored_base = str(raw.get("api_base") or "").strip()
        req_base = (api_base or "").strip()
        eff_base = req_base or stored_base
        eff_model = (model or "").strip() or str(raw.get("model") or "").strip()

        req_key = (api_key or "").strip()
        if req_key:
            eff_key = req_key
        elif not req_base:
            eff_key = self._decrypt_key_from_raw(raw)
        else:
            same_base = bool(stored_base) and (
                _normalize_api_base(req_base) == _normalize_api_base(stored_base)
            )
            eff_key = self._decrypt_key_from_raw(raw) if same_base else ""
        return eff_base, eff_key, eff_model

    def save_config(
        self,
        *,
        api_base: str,
        model: str,
        api_key: str | None = None,
        keep_existing_key: bool = False,
        reasoning_effort: str = "auto",
        model_context_window: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            raw = self._read_raw()
            new_base = (api_base or "").strip()
            old_base = str(raw.get("api_base") or "").strip()
            same_base = _normalize_api_base(new_base) == _normalize_api_base(old_base)
            if model_context_window is None and same_base and raw.get("model") == (model or "").strip():
                model_context_window = raw.get("model_context_window")
            new_data: dict[str, Any] = {
                "model_context_window": model_context_window or 0,
                "api_base": new_base,
                "storage_backend": "dpapi" if sys.platform == "win32" else "plaintext_fallback",
                "model": (model or "").strip(),
                "reasoning_effort": (reasoning_effort or "auto").strip(),
            }
            if api_key is not None and api_key.strip():
                enc = _dpapi_protect(api_key.strip().encode("utf-8"))
                new_data["api_key_dpapi_b64"] = base64.b64encode(enc).decode("ascii")
            elif keep_existing_key and raw.get("api_key_dpapi_b64"):
                # Only preserve the stored secret when the normalized service base URL is unchanged
                if same_base:
                    new_data["api_key_dpapi_b64"] = raw["api_key_dpapi_b64"]
                    if "storage_backend" in raw:
                        new_data["storage_backend"] = raw["storage_backend"]

            self.store_path.parent.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(dir=self.store_path.parent, prefix=self.store_path.name + ".")
            tmp = Path(name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    if os.name == "posix":
                        os.fchmod(stream.fileno(), 0o600)
                    json.dump(new_data, stream, ensure_ascii=False, indent=2)
                    stream.flush()
                    os.fsync(stream.fileno())
                for attempt in range(5):
                    try:
                        tmp.replace(self.store_path)
                        break
                    except PermissionError:
                        if os.name != "nt" or attempt == 4:
                            raise
                        time.sleep(0.05 * (attempt + 1))
            finally:
                tmp.unlink(missing_ok=True)
        return self.get_public_config()

    def clear(self) -> dict[str, Any]:
        with self._lock:
            if self.store_path.exists():
                try:
                    self.store_path.unlink()
                except OSError:
                    pass
        return self.get_public_config()
