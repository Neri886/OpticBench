"""OpticBench Native Desktop App Launcher (WebView2, zero console, single-instance).

Features:
- Bypasses Windows system HTTP proxy (e.g. Clash/V2Ray 127.0.0.1:7890) when checking localhost.
- Single-instance Windows Mutex: clicking twice focuses the existing window instead of spawning duplicates.
- Uses native Edge WebView2 (`pywebview`) -> strictly ONE clean desktop window, zero Edge welcome/MSN tabs.
- Reuses an already-running backend on 127.0.0.1:8765, or starts/stops it cleanly with the window lifecycle.
"""

from __future__ import annotations

import ctypes
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
LOG_FILE = DATA_DIR / "opticbench_desktop.log"
WEBVIEW_CACHE = DATA_DIR / "webview2_cache"
PROFILE_DIR = DATA_DIR / "desktop_profile"
HOST = "127.0.0.1"
PORT = 8765
URL = f"http://{HOST}:{PORT}"
WINDOW_TITLE = "OpticBench — 实验室可视化光路搭台与自动化仿真"
MUTEX_NAME = "Global\\OpticBenchDesktopAppSingleInstanceMutex"

# Ensure opticbench package is importable when launched from Explorer / shortcut
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

# Direct opener that ALWAYS bypasses Windows system proxy for 127.0.0.1
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _port_open() -> bool:
    try:
        with socket.create_connection((HOST, PORT), timeout=0.25):
            return True
    except OSError:
        return False


def _server_alive() -> bool:
    if not _port_open():
        return False
    try:
        with _NO_PROXY_OPENER.open(f"{URL}/api/health", timeout=0.8) as r:
            return r.status == 200
    except Exception:
        return False


def _acquire_single_instance_mutex():
    """Return mutex handle if we are the primary desktop instance, else focus existing window & return None."""
    if sys.platform != "win32":
        return True
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    ERROR_ALREADY_EXISTS = 183
    if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
        # Bring existing OpticBench desktop window to front
        try:
            user32 = ctypes.windll.user32
            hwnd = user32.FindWindowW(None, WINDOW_TITLE)
            if hwnd:
                SW_RESTORE = 9
                user32.ShowWindow(hwnd, SW_RESTORE)
                user32.SetForegroundWindow(hwnd)
        except Exception:
            pass
        if handle:
            kernel32.CloseHandle(handle)
        return None
    return handle


def _find_chromium_app_browser() -> str | None:
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        shutil.which("msedge") or "",
        shutil.which("chrome") or "",
    ]
    for p in candidates:
        if p and Path(p).exists():
            return p
    return None


def main() -> None:
    mutex = _acquire_single_instance_mutex()
    if mutex is None:
        return

    log_fp = open(LOG_FILE, "a", encoding="utf-8", buffering=1)
    if sys.stdout is None or sys.stderr is None:
        sys.stdout = log_fp
        sys.stderr = log_fp

    owned_server = None
    server_thread = None

    try:
        if not _server_alive():
            import uvicorn
            from opticbench.server import app

            config = uvicorn.Config(
                app,
                host=HOST,
                port=PORT,
                log_level="warning",
                access_log=False,
            )
            owned_server = uvicorn.Server(config)
            owned_server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
            server_thread = threading.Thread(target=owned_server.run, daemon=True)
            server_thread.start()

            deadline = time.time() + 12.0
            while time.time() < deadline:
                if _server_alive():
                    break
                time.sleep(0.1)

        # Prefer native Windows Edge WebView2 via pywebview (strictly 1 clean desktop window, zero browser tabs)
        try:
            import webview  # type: ignore

            WEBVIEW_CACHE.mkdir(parents=True, exist_ok=True)
            webview.create_window(
                WINDOW_TITLE,
                URL,
                width=1480,
                height=940,
                min_size=(1100, 720),
                background_color="#0f172a",
            )
            webview.start(
                gui="edgechromium",
                private_mode=False,
                storage_path=str(WEBVIEW_CACHE),
            )
        except Exception as exc:
            print(f"[launcher] pywebview fallback ({exc}), using browser app mode...", flush=True)
            browser = _find_chromium_app_browser()
            if browser:
                PROFILE_DIR.mkdir(parents=True, exist_ok=True)
                cmd = [
                    browser,
                    f"--app={URL}",
                    f"--user-data-dir={PROFILE_DIR}",
                    "--window-size=1480,940",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-sync",
                    "--disable-extensions",
                    "--disable-features=msEdgeFirstRunExperience,msEdgeFRE",
                ]
                proc = subprocess.Popen(cmd)
                proc.wait()
            else:
                webbrowser.open(URL)
                if server_thread is not None:
                    server_thread.join()
    finally:
        if owned_server is not None:
            owned_server.should_exit = True
            if server_thread is not None:
                server_thread.join(timeout=3.0)
        if sys.platform == "win32" and isinstance(mutex, int) and mutex:
            try:
                ctypes.windll.kernel32.CloseHandle(mutex)
            except Exception:
                pass
        try:
            log_fp.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
