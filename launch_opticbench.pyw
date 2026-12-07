"""OpticBench Native Desktop App Launcher (WebView2, zero console, single-instance).

Fixes & guarantees:
- Single click / single double-click reliably brings the window straight to foreground
  (even when launched hidden via OpticBench.vbs).
- Releases single-instance mutex IMMEDIATELY when the window closes, and cleanly handles
  rapid reopen right after closing (no silent exit on first double-click).
- Bypasses Windows system HTTP proxy (e.g. Clash/V2Ray) when polling 127.0.0.1:8765.
- Uses native Edge WebView2 (`pywebview`) with `text_select=True` -> strictly ONE clean desktop window.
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
from typing import Any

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

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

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


def _bring_window_to_front(hwnd: int) -> None:
    """Reliably raise a Windows HWND above Explorer even when spawned from WScript hidden mode."""
    if sys.platform != "win32" or not hwnd:
        return
    try:
        user32 = ctypes.windll.user32
        SW_RESTORE = 9
        SW_SHOW = 5
        HWND_TOPMOST = -1
        HWND_NOTOPMOST = -2
        SWP_NOMOVE = 0x0002
        SWP_NOSIZE = 0x0001
        SWP_SHOWWINDOW = 0x0040

        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        else:
            user32.ShowWindow(hwnd, SW_SHOW)
        # Brief TOPMOST -> NOTOPMOST pulse reliably bypasses Windows foreground-lock restriction
        user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
        user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
        user32.SetForegroundWindow(hwnd)
        user32.BringWindowToTop(hwnd)
    except Exception:
        pass


def _find_opticbench_hwnd() -> int:
    if sys.platform != "win32":
        return 0
    try:
        return int(ctypes.windll.user32.FindWindowW(None, WINDOW_TITLE) or 0)
    except Exception:
        return 0


def _acquire_single_instance_mutex():
    """Return mutex handle if primary instance.

    If another instance already holds the mutex:
    - Wait briefly for its window to appear and force-raise it to front -> return None.
    - If NO window appears (previous instance is still shutting down or hung), wait up to 4s
      for the mutex to clear so a rapid restart never requires double-clicking twice!
    """
    if sys.platform != "win32":
        return True
    kernel32 = ctypes.windll.kernel32
    ERROR_ALREADY_EXISTS = 183

    for attempt in range(20):
        handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
        if kernel32.GetLastError() != ERROR_ALREADY_EXISTS:
            return handle

        # Another process currently holds the mutex — check if it has a real visible window
        hwnd = _find_opticbench_hwnd()
        if hwnd:
            _bring_window_to_front(hwnd)
            if handle:
                kernel32.CloseHandle(handle)
            return None

        # No window yet: either another instance is mid-startup OR an old instance is mid-shutdown.
        if handle:
            kernel32.CloseHandle(handle)
        time.sleep(0.2)

    # Fallback after 4s: if a window appeared during wait, raise it; otherwise launch anyway.
    hwnd = _find_opticbench_hwnd()
    if hwnd:
        _bring_window_to_front(hwnd)
        return None
    return kernel32.CreateMutexW(None, False, MUTEX_NAME)


def _release_mutex(mutex: Any) -> None:
    if sys.platform == "win32" and isinstance(mutex, int) and mutex:
        try:
            ctypes.windll.kernel32.CloseHandle(mutex)
        except Exception:
            pass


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

            deadline = time.time() + 15.0
            while time.time() < deadline:
                if _server_alive():
                    break
                time.sleep(0.1)

        try:
            import webview  # type: ignore

            WEBVIEW_CACHE.mkdir(parents=True, exist_ok=True)
            win = webview.create_window(
                WINDOW_TITLE,
                URL,
                width=1480,
                height=940,
                min_size=(1100, 720),
                background_color="#0f172a",
                text_select=True,
                focus=True,
            )

            def _on_shown() -> None:
                # Guarantee first-click foreground activation above Explorer
                for _ in range(10):
                    hwnd = _find_opticbench_hwnd()
                    if hwnd:
                        _bring_window_to_front(hwnd)
                        break
                    time.sleep(0.08)

            try:
                win.events.shown += _on_shown
            except Exception:
                threading.Thread(target=lambda: (time.sleep(0.6), _on_shown()), daemon=True).start()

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
        # Release mutex IMMEDIATELY once window is closed so reopening never needs a 2nd click
        _release_mutex(mutex)
        mutex = None
        if owned_server is not None:
            owned_server.should_exit = True
            if server_thread is not None:
                server_thread.join(timeout=2.5)
        try:
            log_fp.close()
        except Exception:
            pass
        # Prevent any lingering daemon thread (e.g. lb.exe warmup) from keeping a zombie pythonw alive
        os._exit(0)


if __name__ == "__main__":
    main()
