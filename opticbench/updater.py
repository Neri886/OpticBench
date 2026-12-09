"""Local self-update manager for OpticBench (Git fast-forward check/apply & safe restart).

Design principles:
- Strictly read-only status endpoint; network fetch & working-tree updates require POST + session token.
- Uses `git pull --ff-only` ONLY when the working tree is clean (never overwrites uncommitted user edits).
- Local `data/` (catalog.sqlite, encrypted API credentials, app_settings, logs, sessions) is gitignored and untouched.
- Never leaks embedded credentials in remote URLs to UI or logs.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

DEFAULT_REPO_WEB_URL = "https://github.com/Neri886/OpticBench"


def _sanitize_remote_url(raw_url: str) -> str:
    """Strip any embedded username/password/PAT from a git remote URL before returning to UI."""
    s = (raw_url or "").strip()
    if not s:
        return ""
    if s.startswith(("http://", "https://")):
        parts = urlsplit(s)
        host = parts.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = f"{host}:{parts.port}" if parts.port else host
        clean = urlunsplit((parts.scheme, netloc, parts.path, "", ""))
        return clean[:-4] if clean.endswith(".git") else clean
    # Convert git@github.com:owner/repo.git -> https://github.com/owner/repo for display
    m = re.match(r"^git@([^:]+):(.+?)(?:\.git)?$", s)
    if m:
        return f"https://{m.group(1)}/{m.group(2)}"
    return s


class UpdateManager:
    """Thread-safe local version inspector & Git fast-forward updater."""

    def __init__(
        self,
        root_dir: Path,
        *,
        app_version: str = "0.2.0",
        repo_web_url: str = DEFAULT_REPO_WEB_URL,
    ) -> None:
        self.root_dir = root_dir.resolve()
        self.app_version = app_version
        self.repo_web_url = repo_web_url
        self._op_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._last_check: dict[str, Any] | None = None
        self._last_apply: dict[str, Any] | None = None

    def _run_git(self, args: list[str], *, timeout_s: float = 15.0) -> tuple[int, str, str]:
        env = dict(os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GCM_INTERACTIVE"] = "never"
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            proc = subprocess.run(
                ["git", *args],
                cwd=str(self.root_dir),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                creationflags=creationflags,
            )
            return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
        except FileNotFoundError:
            return 127, "", "本机未检测到 git 命令"
        except subprocess.TimeoutExpired:
            return 124, "", f"git {' '.join(args[:2])} 执行超时（>{int(timeout_s)}s），请检查网络或代理设置"

    def _is_git_repo(self) -> bool:
        return (self.root_dir / ".git").exists() and shutil.which("git") is not None

    def get_local_info(self) -> dict[str, Any]:
        """Pure local read-only version inspection (never touches network)."""
        base: dict[str, Any] = {
            "app_version": self.app_version,
            "mode": "archive",
            "git_available": shutil.which("git") is not None,
            "has_git_dir": (self.root_dir / ".git").exists(),
            "branch": None,
            "local_sha": None,
            "local_short_sha": None,
            "local_date": None,
            "local_subject": None,
            "dirty": False,
            "dirty_files": [],
            "remote_url": self.repo_web_url,
            "has_origin": False,
        }
        if not self._is_git_repo():
            return base

        rc_b, branch, _ = self._run_git(["rev-parse", "--abbrev-ref", "HEAD"], timeout_s=5.0)
        rc_s, full_sha, _ = self._run_git(["rev-parse", "HEAD"], timeout_s=5.0)
        if rc_s != 0 or not full_sha:
            return base

        _, short_sha, _ = self._run_git(["rev-parse", "--short", "HEAD"], timeout_s=5.0)
        _, log_line, _ = self._run_git(["log", "-1", "--format=%ci|%s"], timeout_s=5.0)
        local_date, local_subject = "", ""
        if "|" in log_line:
            local_date, local_subject = log_line.split("|", 1)

        _, porcelain, _ = self._run_git(["status", "--porcelain"], timeout_s=5.0)
        dirty_files = [ln.strip() for ln in porcelain.splitlines() if ln.strip()][:20]

        rc_r, raw_remote, _ = self._run_git(["remote", "get-url", "origin"], timeout_s=5.0)
        clean_remote = _sanitize_remote_url(raw_remote) if rc_r == 0 and raw_remote else self.repo_web_url

        base.update(
            {
                "mode": "git",
                "branch": branch if rc_b == 0 else "main",
                "local_sha": full_sha,
                "local_short_sha": short_sha or full_sha[:7],
                "local_date": local_date.strip(),
                "local_subject": local_subject.strip(),
                "dirty": bool(dirty_files),
                "dirty_files": dirty_files,
                "remote_url": clean_remote or self.repo_web_url,
                "has_origin": rc_r == 0 and bool(raw_remote),
            }
        )
        return base

    def get_status(self) -> dict[str, Any]:
        """Return strictly read-only current version info + cached last check/apply summary."""
        local = self.get_local_info()
        with self._state_lock:
            last_check = dict(self._last_check) if self._last_check else None
            last_apply = dict(self._last_apply) if self._last_apply else None
        return {
            "ok": True,
            "busy": self._op_lock.locked(),
            "local": local,
            "last_check": last_check,
            "last_apply": last_apply,
        }

    def check_for_updates(self, *, timeout_s: float = 20.0) -> dict[str, Any]:
        """Fetch remote origin and compare commits without modifying the working tree."""
        if not self._op_lock.acquire(blocking=False):
            return {"ok": False, "busy": True, "error": "已有检查或更新任务正在执行，请稍候。"}
        try:
            local = self.get_local_info()
            checked_at = time.time()
            if local["mode"] != "git":
                res = {
                    "ok": True,
                    "mode": "archive",
                    "checked_at": checked_at,
                    "has_update": False,
                    "can_auto_update": False,
                    "local": local,
                    "message": (
                        "当前目录是通过压缩包解压部署的（不含 .git 仓库），无法直接 git pull 在线更新。"
                        f"如需支持界面一键检测与更新，建议用 `git clone {self.repo_web_url}.git` 部署并保留 data/catalog.sqlite。"
                    ),
                }
                with self._state_lock:
                    self._last_check = res
                return res

            if not local["has_origin"]:
                res = {
                    "ok": False,
                    "mode": "git",
                    "checked_at": checked_at,
                    "has_update": False,
                    "can_auto_update": False,
                    "local": local,
                    "error": f"当前 Git 仓库尚未配置 origin 远程地址，请先关联：{self.repo_web_url}.git",
                }
                with self._state_lock:
                    self._last_check = res
                return res

            branch = local["branch"] or "main"
            if branch == "HEAD":
                res = {
                    "ok": False,
                    "mode": "git",
                    "checked_at": checked_at,
                    "has_update": False,
                    "can_auto_update": False,
                    "local": local,
                    "error": "当前处于游离 HEAD 状态，请先切回 main 分支再检测更新。",
                }
                with self._state_lock:
                    self._last_check = res
                return res

            rc_f, _, err_f = self._run_git(["fetch", "--quiet", "origin", branch], timeout_s=timeout_s)
            if rc_f != 0:
                hint = err_f or "无法连接远程 GitHub 仓库"
                if any(k in hint.lower() for k in ("authentication", "could not read username", "permission denied", "403", "401")):
                    hint += "（私有仓库需先在本机登录 GitHub 凭据，如运行一次 git pull 完成 Git Credential Manager 授权）"
                res = {
                    "ok": False,
                    "mode": "git",
                    "checked_at": checked_at,
                    "has_update": False,
                    "can_auto_update": False,
                    "local": local,
                    "error": f"检查更新失败：{hint}",
                }
                with self._state_lock:
                    self._last_check = res
                return res

            remote_ref = f"origin/{branch}"
            _, remote_sha, _ = self._run_git(["rev-parse", remote_ref], timeout_s=5.0)
            _, remote_short, _ = self._run_git(["rev-parse", "--short", remote_ref], timeout_s=5.0)
            _, rlog, _ = self._run_git(["log", "-1", "--format=%ci|%s", remote_ref], timeout_s=5.0)
            remote_date, remote_subject = ("", "")
            if "|" in rlog:
                remote_date, remote_subject = rlog.split("|", 1)

            _, behind_s, _ = self._run_git(["rev-list", "--count", f"HEAD..{remote_ref}"], timeout_s=5.0)
            _, ahead_s, _ = self._run_git(["rev-list", "--count", f"{remote_ref}..HEAD"], timeout_s=5.0)
            behind_count = int(behind_s) if behind_s.isdigit() else 0
            ahead_count = int(ahead_s) if ahead_s.isdigit() else 0

            pending_commits: list[dict[str, str]] = []
            if behind_count > 0:
                _, commits_raw, _ = self._run_git(
                    ["log", "--max-count=15", "--format=%h|%ad|%s", "--date=short", f"HEAD..{remote_ref}"],
                    timeout_s=5.0,
                )
                for line in commits_raw.splitlines():
                    parts = line.split("|", 2)
                    if len(parts) == 3:
                        pending_commits.append(
                            {"sha": parts[0].strip(), "date": parts[1].strip(), "subject": parts[2].strip()}
                        )

            has_update = behind_count > 0
            block_reason = ""
            if has_update and local["dirty"]:
                block_reason = "本地工作区存在未提交改动，为避免覆盖你的修改，已阻止自动更新。"
            elif has_update and ahead_count > 0:
                block_reason = f"本地分支比远程领先 {ahead_count} 个提交，存在分叉，无法安全快进合并（--ff-only），请在终端手动处理。"
            can_auto_update = bool(has_update and not local["dirty"] and ahead_count == 0)

            if not has_update:
                msg = (
                    f"已是最新版本（{local['local_short_sha']}，领先远程 {ahead_count} 个提交）。"
                    if ahead_count > 0
                    else f"已是最新版本（{local['local_short_sha']}）。"
                )
            elif can_auto_update:
                msg = f"发现 {behind_count} 个新提交（{local['local_short_sha']} → {remote_short}），可一键快进更新。"
            else:
                msg = f"发现 {behind_count} 个新提交，但暂不可自动更新：{block_reason}"

            res = {
                "ok": True,
                "mode": "git",
                "checked_at": checked_at,
                "local": local,
                "remote_sha": remote_sha,
                "remote_short_sha": remote_short or remote_sha[:7],
                "remote_date": remote_date.strip(),
                "remote_subject": remote_subject.strip(),
                "behind_count": behind_count,
                "ahead_count": ahead_count,
                "has_update": has_update,
                "can_auto_update": can_auto_update,
                "block_reason": block_reason,
                "pending_commits": pending_commits,
                "message": msg,
            }
            with self._state_lock:
                self._last_check = res
            return res
        finally:
            self._op_lock.release()

    def apply_update(self, *, install_deps: bool = True, timeout_s: float = 90.0) -> dict[str, Any]:
        """Safely fast-forward pull from origin/<branch> and update dependencies if requirements.txt changed."""
        if not self._op_lock.acquire(blocking=False):
            return {"ok": False, "busy": True, "error": "已有检查或更新任务正在执行，请稍候。"}
        try:
            local = self.get_local_info()
            if local["mode"] != "git":
                return {"ok": False, "error": "当前不是 Git 克隆部署目录，无法执行一键拉取更新。"}
            if not local["has_origin"]:
                return {"ok": False, "error": "尚未配置 origin 远程地址。"}
            if local["dirty"]:
                return {
                    "ok": False,
                    "error": "本地存在未提交文件改动，为保护你的修改已拒绝覆盖更新。",
                    "dirty_files": local["dirty_files"],
                }

            branch = local["branch"] or "main"
            if branch == "HEAD":
                return {"ok": False, "error": "当前处于游离 HEAD 状态，请先切回 main 分支。"}

            old_sha = local["local_sha"] or ""
            old_short = local["local_short_sha"] or old_sha[:7]

            rc_f, _, err_f = self._run_git(["fetch", "--quiet", "origin", branch], timeout_s=25.0)
            if rc_f != 0:
                return {"ok": False, "error": f"拉取远程分支信息失败：{err_f or '网络或凭据异常'}"}

            rc_p, out_p, err_p = self._run_git(["pull", "--ff-only", "origin", branch], timeout_s=min(timeout_s, 45.0))
            if rc_p != 0:
                return {
                    "ok": False,
                    "error": f"安全快进更新（git pull --ff-only）失败：{err_p or out_p or '存在分叉或冲突'}",
                }

            new_local = self.get_local_info()
            new_sha = new_local["local_sha"] or old_sha
            new_short = new_local["local_short_sha"] or new_sha[:7]
            updated = bool(old_sha and new_sha and old_sha != new_sha)

            changed_files: list[str] = []
            if updated:
                _, diff_out, _ = self._run_git(["diff", "--name-only", old_sha, new_sha], timeout_s=5.0)
                changed_files = [ln.strip() for ln in diff_out.splitlines() if ln.strip()]

            deps_updated = False
            deps_note = ""
            if updated and install_deps and "requirements.txt" in changed_files:
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
                try:
                    pip_proc = subprocess.run(
                        [sys.executable, "-m", "pip", "install", "-r", str(self.root_dir / "requirements.txt")],
                        cwd=str(self.root_dir),
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=timeout_s,
                        creationflags=creationflags,
                    )
                    if pip_proc.returncode == 0:
                        deps_updated = True
                        deps_note = "requirements.txt 发生变更，已自动完成 Python 依赖同步。"
                    else:
                        deps_note = f"代码已更新，但自动安装依赖失败（请手动执行 pip install -r requirements.txt）：{(pip_proc.stderr or pip_proc.stdout)[-240:]}"
                except Exception as exc:
                    deps_note = f"代码已更新，但自动同步依赖异常：{exc}"

            restart_required = any(
                f.endswith((".py", ".pyw")) for f in changed_files
            )
            res = {
                "ok": True,
                "updated": updated,
                "old_sha": old_sha,
                "old_short_sha": old_short,
                "new_sha": new_sha,
                "new_short_sha": new_short,
                "changed_files": changed_files[:40],
                "changed_count": len(changed_files),
                "deps_updated": deps_updated,
                "deps_note": deps_note,
                "restart_required": restart_required,
                "local": new_local,
                "applied_at": time.time(),
                "message": (
                    f"已成功更新：{old_short} → {new_short}（共变动 {len(changed_files)} 个文件）。"
                    + ("包含后端 Python 改动，点击「重启应用」即可生效。" if restart_required else "仅涉及前端静态资源，刷新页面即可生效。")
                    if updated
                    else f"本地已是最新版本（{new_short}），无需更新。"
                ),
            }
            with self._state_lock:
                self._last_apply = res
                # Refresh cached check so UI badge clears immediately
                self._last_check = {
                    "ok": True,
                    "mode": "git",
                    "checked_at": time.time(),
                    "local": new_local,
                    "remote_sha": new_sha,
                    "remote_short_sha": new_short,
                    "remote_date": new_local.get("local_date", ""),
                    "remote_subject": new_local.get("local_subject", ""),
                    "behind_count": 0,
                    "ahead_count": 0,
                    "has_update": False,
                    "can_auto_update": False,
                    "block_reason": "",
                    "pending_commits": [],
                    "message": f"已是最新版本（{new_short}）。",
                }
            return res
        finally:
            self._op_lock.release()


def schedule_app_restart(root_dir: Path, *, cleanup_fn: Any = None, delay_s: float = 0.6) -> dict[str, Any]:
    """Schedule a clean detached respawn + exit of the current OpticBench process."""
    root = root_dir.resolve()
    argv0 = Path(sys.argv[0]).name.lower() if sys.argv else ""
    is_desktop = "launch_opticbench" in argv0

    if is_desktop:
        # Prefer pythonw.exe next to current interpreter so no black console window pops up
        py_exe = Path(sys.executable)
        pyw = py_exe.with_name("pythonw.exe")
        launcher_exe = str(pyw if pyw.exists() else py_exe)
        respawn_cmd = [launcher_exe, str(root / "launch_opticbench.pyw")]
        respawn_delay = 1.6
    else:
        respawn_cmd = [sys.executable, str(root / "run_opticbench.py")]
        respawn_delay = 1.2

    def _do_restart() -> None:
        time.sleep(max(0.2, delay_s))
        try:
            if callable(cleanup_fn):
                cleanup_fn()
        except Exception:
            pass
        # Spawn a tiny detached helper that waits for this process to exit & release port/mutex, then starts fresh
        helper_code = (
            "import subprocess, sys, time; "
            f"time.sleep({respawn_delay!r}); "
            f"subprocess.Popen({respawn_cmd!r}, cwd={str(root)!r})"
        )
        creationflags = 0
        if os.name == "nt":
            creationflags = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
        try:
            subprocess.Popen(
                [sys.executable, "-c", helper_code],
                cwd=str(root),
                close_fds=True,
                creationflags=creationflags,
            )
        except Exception:
            pass
        os._exit(0)

    threading.Thread(target=_do_restart, daemon=True, name="opticbench-restart").start()
    return {
        "ok": True,
        "mode": "desktop" if is_desktop else "web",
        "message": (
            "正在重启 OpticBench 桌面端，当前窗口关闭后约 2 秒新窗口将自动打开..."
            if is_desktop
            else "正在重启 OpticBench 本地服务，页面将在数秒后自动重连刷新..."
        ),
    }
