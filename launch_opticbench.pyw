"""OpticBench Native Desktop App Launcher (WebView2, zero console, single-instance).

Fixes & guarantees:
- Verifies `/api/health` JSON identity (`app == "OpticBench"`) before reusing any running port.
- Automatically chooses a free loopback port (8766-8799) if 8765 is occupied by another service.
- Aborts with a clear Windows error dialog if backend fails to start (never opens a blank/wrong WebView).
- Single double-click reliably raises window straight to foreground; releases mutex immediately on close.
- Bypasses Windows system HTTP proxy (e.g. Clash/V2Ray) when polling 127.0.0.1.
"""

from __future__ import annotations

import ctypes
import json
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
DEFAULT_PORT = int(os.environ.get("OPTICBENCH_PORT", "8765"))
WINDOW_TITLE = "OpticBench — 实验室可视化光路搭台与自动化仿真"
MUTEX_NAME = "Global\\OpticBenchDesktopAppSingleInstanceMutex"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection((HOST, port), timeout=0.25):
            return True
    except OSError:
        return False


def _probe_opticbench_health(port: int) -> dict[str, Any] | None:
    """Return health JSON ONLY if 127.0.0.1:port responds as genuine OpticBench."""
    if not _port_open(port):
        return None
    try:
        with _NO_PROXY_OPENER.open(f"http://{HOST}:{port}/api/health", timeout=0.9) as r:
            if r.status != 200:
                return None
            data = json.loads(r.read(16384).decode("utf-8", errors="replace"))
            if isinstance(data, dict) and data.get("ok") is True and data.get("app") == "OpticBench":
                return data
            return None
    except Exception:
        return None


def _pick_free_port(preferred: int) -> int:
    for p in [preferred] + list(range(8766, 8800)):
        if not _port_open(p):
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.bind((HOST, p))
                return p
            except OSError:
                continue
    raise RuntimeError("未找到可用的本地回环端口（8765-8799 均被占用）。")


def _show_error_dialog(title: str, message: str) -> None:
    if sys.platform == "win32":
        try:
            MB_OK = 0x0
            MB_ICONERROR = 0x10
            ctypes.windll.user32.MessageBoxW(0, message, title, MB_OK | MB_ICONERROR)
            return
        except Exception:
            pass
    print(f"[{title}] {message}", file=sys.stderr, flush=True)


def _bring_window_to_front(hwnd: int) -> None:
    """Reliably raise a Windows HWND above Explorer even when spawned from WScript."""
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
    if sys.platform != "win32":
        return True
    kernel32 = ctypes.windll.kernel32
    ERROR_ALREADY_EXISTS = 183

    for _ in range(20):
        handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
        if kernel32.GetLastError() != ERROR_ALREADY_EXISTS:
            return handle

        hwnd = _find_opticbench_hwnd()
        if hwnd:
            _bring_window_to_front(hwnd)
            if handle:
                kernel32.CloseHandle(handle)
            return None

        if handle:
            kernel32.CloseHandle(handle)
        time.sleep(0.2)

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
        # 1. Reuse DEFAULT_PORT ONLY if a genuine OpticBench instance is already serving it
        active_port = DEFAULT_PORT
        existing_health = _probe_opticbench_health(DEFAULT_PORT)
        if existing_health is None:
            # Port is either free OR occupied by a different non-OpticBench service -> pick safe free port
            active_port = _pick_free_port(DEFAULT_PORT)
            import uvicorn
            from opticbench.server import APP_INSTANCE_ID, app

            config = uvicorn.Config(
                app,
                host=HOST,
                port=active_port,
                log_level="warning",
                access_log=False,
            )
            owned_server = uvicorn.Server(config)
            owned_server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
            server_thread = threading.Thread(target=owned_server.run, daemon=True)
            server_thread.start()

            ready = False
            deadline = time.time() + 15.0
            while time.time() < deadline:
                h = _probe_opticbench_health(active_port)
                if h is not None and h.get("instance_id") == APP_INSTANCE_ID:
                    ready = True
                    break
                if not server_thread.is_alive():
                    break
                time.sleep(0.1)

            if not ready:
                _show_error_dialog(
                    "OpticBench 启动失败",
                    f"本地后端服务未能在端口 {active_port} 就绪，已取消打开窗口。\n请查看日志：{LOG_FILE}",
                )
                return

        target_url = f"http://{HOST}:{active_port}"
        try:
            import webview  # type: ignore

            WEBVIEW_CACHE.mkdir(parents=True, exist_ok=True)
            win = webview.create_window(
                WINDOW_TITLE,
                target_url,
                width=1480,
                height=940,
                min_size=(1100, 720),
                background_color="#0f172a",
                text_select=True,
                focus=True,
            )

            def _on_shown() -> None:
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
                    f"--app={target_url}",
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
                webbrowser.open(target_url)
                if server_thread is not None:
                    server_thread.join()
    except Exception as exc:
        _show_error_dialog("OpticBench 启动异常", f"桌面启动器遇到未预期错误：{exc}\n日志：{LOG_FILE}")
    finally:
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
        os._exit(0)


if __name__ == "__main__":
    main()
