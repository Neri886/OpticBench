"""Open-source read-only self-update manager for OpticBench.

Supports three clean, GitHub-optional update channels without requiring write
access to any source repository:
1. Static Manifest Feed (HTTP/HTTPS `latest.json` + `.zip` package with SHA-256 verification)
   — works with any static hosting, CDN, OSS, Gitee/GitHub Releases, or self-hosted HTTP server.
2. Offline `.zip` Package Upgrade
   — apply any downloaded `OpticBench-update.zip` or release `.zip` directly from the UI.
3. Optional Git Fast-Forward (`git pull --ff-only`)
   — automatically available only when the local folder is a `.git` clone with a clean tree.

Safety guarantees:
- Local `data/` (catalog.sqlite, encrypted API credentials, app_settings, sessions, logs),
  `.venv/`, `venv/`, `.git/`, and `dist/` are NEVER overwritten or deleted.
- ZIP archives undergo strict Zip-Slip, symlink, root-signature (`opticbench/server.py` &
  `web/index.html`), and online packages require SHA-256 verification before any write.
- Release mirrors can only supply manifests signed by the locally pinned publisher.
- Never leaks embedded credentials from git remote URLs or feed URLs to UI or logs.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

DEFAULT_REPO_WEB_URL = "https://github.com/Neri886/OpticBench"
DEFAULT_GH_MIRRORS: tuple[tuple[str, str], ...] = (
    ("", "GitHub 直连"),
    ("https://ghfast.top/", "国内镜像 (ghfast.top)"),
    ("https://gh-proxy.com/", "国内镜像 (gh-proxy.com)"),
    ("https://ghproxy.net/", "国内镜像 (ghproxy.net)"),
)
MAX_MANIFEST_BYTES = 2 * 1024 * 1024  # 2 MB
MAX_UPDATE_ZIP_BYTES = 100 * 1024 * 1024  # 100 MB
PROTECTED_TOP_DIRS = frozenset({"data", ".git", ".venv", "venv", "dist", "__pycache__"})
REQUIRED_SIGNATURES = ("opticbench/server.py", "web/index.html")
_SIGNED_MANIFEST_FIELDS = ("version", "tag", "release_date", "package_name", "sha256", "size_bytes", "download_url")
_MIRROR_TRUST_ERROR = "已拒绝第三方镜像提供的更新清单：缺少可验证的发布者 Ed25519 签名。请使用 GitHub 直连或离线上传 ZIP 更新包。"
_P = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, -1, _P) % _P
_IDENTITY = (0, 1, 1, 0)


def _manifest_signing_bytes(manifest: dict[str, Any]) -> bytes:
    fields = {key: manifest[key] for key in _SIGNED_MANIFEST_FIELDS}
    if any(not isinstance(value, str) or not value.strip()
           for key, value in fields.items() if key != "size_bytes"):
        raise ValueError("签名清单的文本字段不能为空")
    if type(fields["size_bytes"]) is not int or fields["size_bytes"] <= 0:
        raise ValueError("签名清单的 size_bytes 必须是正整数")
    return json.dumps(fields, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _ed25519_decode(encoded: bytes) -> tuple[int, ...]:
    bits = int.from_bytes(encoded, "little")
    y, sign = bits & ((1 << 255) - 1), bits >> 255
    if len(encoded) != 32 or y >= _P:
        raise ValueError("非规范的 Ed25519 点编码")
    y2 = y * y
    x2 = (y2 - 1) * pow((_D * y2 + 1) % _P, -1, _P) % _P
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P:
        x = x * pow(2, (_P - 1) // 4, _P) % _P
    if (x * x - x2) % _P or (not x and sign):
        raise ValueError("无效的 Ed25519 点")
    if (x & 1) != sign:
        x = _P - x
    return x, y, 1, x * y % _P


def _ed25519_encode(point: tuple[int, ...]) -> bytes:
    x, y, z, _ = point
    inv = pow(z, -1, _P)
    return ((y * inv % _P) | ((x * inv % _P & 1) << 255)).to_bytes(32, "little")


def _ed25519_add(a: tuple[int, ...], b: tuple[int, ...]) -> tuple[int, ...]:
    # RFC 8032 section 5.1.4: extended Edwards coordinates.
    ax, ay, az, at = a
    bx, by, bz, bt = b
    u, v = (ay - ax) * (by - bx), (ay + ax) * (by + bx)
    w, z = 2 * _D * at * bt, 2 * az * bz
    e, f, g, h = v - u, z - w, z + w, v + u
    return e * f % _P, g * h % _P, f * g % _P, e * h % _P


def _ed25519_mul(scalar: int, point: tuple[int, ...]) -> tuple[int, ...]:
    result = _IDENTITY
    while scalar:
        if scalar & 1:
            result = _ed25519_add(result, point)
        point = _ed25519_add(point, point)
        scalar >>= 1
    return result


_BASE = _ed25519_decode(bytes.fromhex("58" + "66" * 31))


def _ed25519_challenge(data: bytes) -> int:
    return int.from_bytes(hashlib.sha512(data).digest(), "little") % _L


def verify_manifest_signature(manifest: dict[str, Any], public_key_hex: str) -> bool:
    """Verify canonical manifest JSON using strict Ed25519 point and scalar checks."""
    try:
        public = bytes.fromhex(public_key_hex)
        sig = bytes.fromhex(manifest["signature_ed25519"])
        if len(sig) != 64:
            return False
        a, r = _ed25519_decode(public), _ed25519_decode(sig[:32])
        identity = _ed25519_encode(_IDENTITY)
        s = int.from_bytes(sig[32:], "little")
        if s >= _L or public == identity or _ed25519_encode(_ed25519_mul(_L, a)) != identity:
            return False
        h = _ed25519_challenge(sig[:32] + public + _manifest_signing_bytes(manifest))
        return _ed25519_encode(_ed25519_mul(s, _BASE)) == _ed25519_encode(_ed25519_add(r, _ed25519_mul(h, a)))
    except (KeyError, TypeError, ValueError):
        return False


def _authenticate_manifest(manifest: dict[str, Any], public_key: str, *, from_mirror: bool = False) -> None:
    if (from_mirror or public_key) and not (public_key and verify_manifest_signature(manifest, public_key)):
        raise ValueError(_MIRROR_TRUST_ERROR if from_mirror else "更新清单的发布者 Ed25519 签名缺失或无效。")
    if not re.fullmatch(r"[0-9a-fA-F]{64}", str(manifest.get("sha256") or "").strip()):
        raise ValueError("更新清单缺少有效的 SHA-256 校验值。")


def _get_gh_mirror_routes() -> list[tuple[str, str]]:
    """Return ordered (prefix, label) routes: direct GitHub first, then China mirror fallbacks."""
    env_raw = os.environ.get("OPTICBENCH_GH_MIRRORS", "").strip()
    if not env_raw:
        return list(DEFAULT_GH_MIRRORS)
    routes: list[tuple[str, str]] = [("", "GitHub 直连")]
    for item in env_raw.split(","):
        p = item.strip()
        if not p:
            continue
        if not p.endswith("/"):
            p += "/"
        host = urlsplit(p).netloc or p
        routes.append((p, f"自定义镜像 ({host})"))
    return routes


def _build_github_release_routes(
    repo: str,
    asset_or_url: str,
    *,
    preferred_prefix: str | None = None,
) -> list[tuple[str, str, str]]:
    """Build ordered (download_url, channel_label, mirror_prefix) candidates for a GitHub Release asset."""
    clean_repo = (repo or "").strip().strip("/")
    raw = (asset_or_url or "").strip()
    if raw.startswith(("http://", "https://")):
        base_url = raw
    else:
        base_url = f"https://github.com/{clean_repo}/releases/latest/download/{raw.lstrip('/')}"

    routes = _get_gh_mirror_routes()
    # If caller already found a working mirror during manifest check, try that mirror first for the ZIP
    if preferred_prefix is not None:
        routes.sort(key=lambda r: (0 if r[0] == preferred_prefix else 1))

    out: list[tuple[str, str, str]] = []
    for prefix, label in routes:
        if prefix and not base_url.startswith("https://github.com/"):
            # Only wrap genuine github.com URLs with GitHub mirror prefixes
            continue
        url = f"{prefix}{base_url}" if prefix else base_url
        out.append((url, label, prefix))
    if not out:
        out.append((base_url, "直连下载", ""))
    return out


def _sanitize_remote_url(raw_url: str) -> str:
    """Strip any embedded username/password/PAT from a remote URL before returning to UI."""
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
    m = re.match(r"^git@([^:]+):(.+?)(?:\.git)?$", s)
    if m:
        return f"https://{m.group(1)}/{m.group(2)}"
    return s


def _parse_semver(ver: str) -> tuple[int, ...]:
    nums = [int(x) for x in re.findall(r"\d+", str(ver or ""))]
    return tuple(nums) if nums else (0,)


def _is_newer_version(remote_ver: str, local_ver: str) -> bool:
    r = list(_parse_semver(remote_ver))
    l = list(_parse_semver(local_ver))
    n = max(len(r), len(l))
    r.extend([0] * (n - len(r)))
    l.extend([0] * (n - len(l)))
    return tuple(r) > tuple(l)


def read_version_metadata(root_dir: Path, fallback_version: str = "0.3.0") -> dict[str, str]:
    """Read local release metadata from `opticbench/version.json` if present."""
    vfile = root_dir / "opticbench" / "version.json"
    meta = {
        "version": fallback_version,
        "channel": "stable",
        "released_at": "",
        "release_repo": "",
        "release_public_key": "",
        "notes": "",
    }
    if vfile.is_file():
        try:
            raw = json.loads(vfile.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                if raw.get("version"):
                    meta["version"] = str(raw["version"]).strip()
                if raw.get("channel"):
                    meta["channel"] = str(raw["channel"]).strip()
                if raw.get("released_at"):
                    meta["released_at"] = str(raw["released_at"]).strip()
                if raw.get("release_repo"):
                    meta["release_repo"] = str(raw["release_repo"]).strip().strip("/")
                if raw.get("release_public_key"):
                    meta["release_public_key"] = str(raw["release_public_key"]).strip()
                if raw.get("notes"):
                    meta["notes"] = str(raw["notes"]).strip()
        except Exception:
            pass
    return meta


def _http_get_bounded(
    url: str, *, max_bytes: int, timeout_s: float = 25.0, github_repo: str = "",
) -> bytes:
    """Download a static HTTP/HTTPS resource with strict size limit and scheme validation."""
    parts = urlsplit((url or "").strip())
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        raise ValueError("仅支持 http:// 或 https:// 协议的静态更新源地址")
    def _check_github_hop(request: httpx.Request) -> None:
        hop = request.url
        github_release = hop.host == "github.com" and hop.path.startswith(f"/{github_repo}/releases/")
        github_asset = hop.host in {"release-assets.githubusercontent.com", "objects.githubusercontent.com"}
        if hop.scheme != "https" or hop.port not in (None, 443) or not (github_release or github_asset):
            raise ValueError("GitHub 更新清单重定向离开了受信任的 HTTPS 发布地址。")

    buf = bytearray()
    with httpx.Client(
        follow_redirects=True, timeout=timeout_s, headers={"User-Agent": "OpticBench-Updater/1.0"},
        event_hooks={"request": [_check_github_hop]} if github_repo else None,
    ) as cli:
        with cli.stream("GET", url) as resp:
            if resp.status_code >= 400:
                raise RuntimeError(f"下载失败（HTTP {resp.status_code}）")
            cl = resp.headers.get("content-length")
            if cl and cl.isdigit() and int(cl) > max_bytes:
                raise ValueError(f"远程文件体积超出安全上限（>{max_bytes // (1024 * 1024)} MB）")
            for chunk in resp.iter_bytes(65536):
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise ValueError(f"远程文件体积超出安全上限（>{max_bytes // (1024 * 1024)} MB）")
    return bytes(buf)


def _extract_safe_zip_entries(zip_bytes: bytes) -> list[tuple[str, bytes]]:
    """Validate an update ZIP in memory, strip optional common top folder, and return safe (rel_path, data) pairs."""
    if not zip_bytes:
        raise ValueError("更新包为空")
    if len(zip_bytes) > MAX_UPDATE_ZIP_BYTES:
        raise ValueError(f"更新包体积超出限制（>{MAX_UPDATE_ZIP_BYTES // (1024 * 1024)} MB）")
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes), "r")
    except zipfile.BadZipFile as exc:
        raise ValueError(f"不是有效的 .zip 更新包：{exc}") from exc

    with zf:
        raw_items: list[tuple[str, bytes]] = []
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            if not name or name.endswith("/"):
                continue
            # Reject symlinks
            mode = (info.external_attr >> 16) & 0o170000
            if mode == stat.S_IFLNK:
                raise ValueError(f"更新包包含不安全的符号链接：{name}")
            # Reject absolute paths, drive letters, and path traversal
            if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
                raise ValueError(f"更新包包含非法绝对路径：{name}")
            parts = [p for p in name.split("/") if p and p != "."]
            if not parts or any(p == ".." for p in parts):
                raise ValueError(f"更新包包含越界路径：{name}")
            raw_items.append(("/".join(parts), zf.read(info)))

    if not raw_items:
        raise ValueError("更新包内没有可提取的文件")

    # Detect and strip a single common top-level wrapper folder (e.g. `OpticBench-main/`)
    first_segs = {p.split("/", 1)[0] for p, _ in raw_items}
    has_direct_sig = any(p == REQUIRED_SIGNATURES[0] for p, _ in raw_items)
    if not has_direct_sig and len(first_segs) == 1:
        prefix = next(iter(first_segs)) + "/"
        stripped: list[tuple[str, bytes]] = []
        for p, data in raw_items:
            if p.startswith(prefix):
                rel = p[len(prefix):]
                if rel:
                    stripped.append((rel, data))
        raw_items = stripped

    rel_set = {p for p, _ in raw_items}
    missing_sigs = [s for s in REQUIRED_SIGNATURES if s not in rel_set]
    if missing_sigs:
        raise ValueError(
            f"该压缩包不是有效的 OpticBench 更新包（缺少核心文件：{', '.join(missing_sigs)}）"
        )

    # Filter out protected directories (`data/`, `.git/`, `.venv/`, etc.)
    safe_items: list[tuple[str, bytes]] = []
    for rel, data in raw_items:
        top = rel.split("/", 1)[0].lower()
        if top in PROTECTED_TOP_DIRS:
            continue
        safe_items.append((rel, data))
    return safe_items


def _install_transaction(root: Path, entries: list[tuple[str, bytes]]) -> list[str]:
    root = root.resolve()
    staging = Path(tempfile.mkdtemp(prefix=".ob-update-", dir=root))
    pending = []
    applied = []
    failed = []
    try:
        for i, (rel, data) in enumerate(entries):
            dest = (root / rel).resolve()
            if not dest.is_relative_to(root) or dest.is_relative_to(staging):
                raise ValueError(f"拒绝越界写入：{rel}")
            backup = None
            if dest.exists():
                if dest.read_bytes() == data:
                    continue
                backup = staging / f"{i}.old"
                shutil.copy2(dest, backup)
            replacement = staging / f"{i}.new"
            replacement.write_bytes(data)
            pending.append((rel, dest, replacement, backup))

        for rel, dest, replacement, backup in pending:
            dest.parent.mkdir(parents=True, exist_ok=True)
            replacement.replace(dest)
            applied.append((dest, backup))
        return [item[0] for item in pending]
    except Exception:
        for dest, backup in reversed(applied):
            try:
                if backup is None:
                    dest.unlink(missing_ok=True)
                else:
                    os.replace(backup, dest)
            except OSError:
                failed.append(str(dest))
        if failed:
            raise RuntimeError(f"Rollback incomplete for {failed}; backups retained in {staging}")
        raise
    finally:
        if not failed:
            shutil.rmtree(staging, ignore_errors=True)


class UpdateManager:
    """Thread-safe local version inspector & multi-channel read-only updater."""

    def __init__(
        self,
        root_dir: Path,
        *,
        app_version: str = "0.3.0",
        repo_web_url: str = DEFAULT_REPO_WEB_URL,
        feed_url_getter: Callable[[], str] | None = None,
    ) -> None:
        self.root_dir = root_dir.resolve()
        self.app_version = app_version
        self.repo_web_url = repo_web_url
        self._feed_url_getter = feed_url_getter
        self._op_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._last_check: dict[str, Any] | None = None
        self._last_apply: dict[str, Any] | None = None

    def get_feed_url(self) -> str:
        if callable(self._feed_url_getter):
            try:
                return str(self._feed_url_getter() or "").strip()
            except Exception:
                return ""
        return os.environ.get("OPTICBENCH_UPDATE_FEED_URL", "").strip()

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

    def _resolve_repo_urls(self, local: dict[str, Any] | None = None) -> tuple[str, str]:
        info = local if isinstance(local, dict) else {}
        release_repo = str(info.get("release_repo") or "").strip().strip("/")
        if release_repo:
            repo_url = f"https://github.com/{release_repo}"
            return repo_url, f"{repo_url}/releases"
        remote = str(info.get("remote_url") or "").strip()
        if remote.startswith(("http://", "https://")) and "github.com/" in remote.lower():
            base = remote.rstrip("/")
            if base.endswith("/releases"):
                return base[:-len("/releases")], base
            return base, f"{base}/releases"
        base = (self.repo_web_url or DEFAULT_REPO_WEB_URL).strip().rstrip("/")
        if base:
            return base, f"{base}/releases"
        return "", ""

    def _attach_repo_hint(self, payload: dict[str, Any], local: dict[str, Any] | None = None) -> dict[str, Any]:
        info = local if isinstance(local, dict) else (
            payload.get("local") if isinstance(payload.get("local"), dict) else self.get_local_info()
        )
        repo_url, releases_url = self._resolve_repo_urls(info)
        if repo_url:
            payload.setdefault("repo_url", repo_url)
        if releases_url:
            payload.setdefault("releases_url", releases_url)
        if payload.get("ok") is False and repo_url:
            err = str(payload.get("error") or "更新失败").strip()
            if repo_url not in err:
                suffix = (
                    f" 请手动访问仓库地址：{repo_url}（发布页：{releases_url}）"
                    if releases_url
                    else f" 请手动访问仓库地址：{repo_url}"
                )
                payload["error"] = f"{err}{suffix}"
        return payload

    def get_local_info(self) -> dict[str, Any]:
        """Pure local read-only version inspection (never touches network)."""
        vmeta = read_version_metadata(self.root_dir, fallback_version=self.app_version)
        feed_url = self.get_feed_url()
        release_repo = vmeta.get("release_repo", "")
        default_mode = "feed" if feed_url else ("release" if release_repo else "archive")
        default_remote = (
            _sanitize_remote_url(feed_url)
            if feed_url
            else (f"https://github.com/{release_repo}/releases" if release_repo else self.repo_web_url)
        )
        repo_url, releases_url = self._resolve_repo_urls(
            {"release_repo": release_repo, "remote_url": default_remote}
        )
        base: dict[str, Any] = {
            "app_version": vmeta["version"],
            "channel": vmeta["channel"],
            "released_at": vmeta["released_at"],
            "release_repo": release_repo,
            "version_notes": vmeta["notes"],
            "mode": default_mode,
            "feed_url": _sanitize_remote_url(feed_url) if feed_url else "",
            "git_available": shutil.which("git") is not None,
            "has_git_dir": (self.root_dir / ".git").exists(),
            "branch": None,
            "local_sha": None,
            "local_short_sha": None,
            "local_date": vmeta["released_at"] or None,
            "local_subject": vmeta["notes"] or None,
            "dirty": False,
            "dirty_files": [],
            "remote_url": default_remote,
            "repo_url": repo_url,
            "releases_url": releases_url,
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
        has_origin = rc_r == 0 and bool(raw_remote)
        clean_remote = _sanitize_remote_url(raw_remote) if has_origin else self.repo_web_url

        # Priority: explicit custom feed -> Git clone with origin -> default GitHub Releases
        if feed_url:
            eff_mode = "feed"
            eff_remote = _sanitize_remote_url(feed_url)
        elif has_origin:
            eff_mode = "git"
            eff_remote = clean_remote
        elif release_repo:
            eff_mode = "release"
            eff_remote = f"https://github.com/{release_repo}/releases"
        else:
            eff_mode = "git"
            eff_remote = clean_remote
        eff_repo_url, eff_releases_url = self._resolve_repo_urls(
            {"release_repo": release_repo, "remote_url": clean_remote}
        )
        base.update(
            {
                "mode": eff_mode,
                "branch": branch if rc_b == 0 else "main",
                "local_sha": full_sha,
                "local_short_sha": short_sha or full_sha[:7],
                "local_date": local_date.strip() or vmeta["released_at"],
                "local_subject": local_subject.strip() or vmeta["notes"],
                "dirty": bool(dirty_files),
                "dirty_files": dirty_files,
                "remote_url": eff_remote,
                "repo_url": eff_repo_url,
                "releases_url": eff_releases_url,
                "has_origin": has_origin,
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
            "feed_url": self.get_feed_url(),
            "local": local,
            "last_check": last_check,
            "last_apply": last_apply,
        }

    # ------------------------------------------------------------------
    # Static Manifest Feed & Built-in GitHub Releases + China Mirror Fallback
    # ------------------------------------------------------------------
    def _parse_manifest_result(
        self,
        manifest: dict[str, Any],
        *,
        mode: str,
        feed_url: str,
        local: dict[str, Any],
        checked_at: float,
        channel_label: str = "",
        mirror_prefix: str = "",
        release_repo: str = "",
    ) -> dict[str, Any]:
        remote_ver = str(manifest.get("version") or "").strip()
        pkg_raw = str(manifest.get("download_url") or manifest.get("package_url") or manifest.get("package_name") or "").strip()
        if not remote_ver or not pkg_raw:
            res = self._attach_repo_hint(
                {
                    "ok": False,
                    "mode": mode,
                    "checked_at": checked_at,
                    "has_update": False,
                    "can_auto_update": False,
                    "local": local,
                    "feed_url": _sanitize_remote_url(feed_url),
                    "channel_label": channel_label,
                    "error": "更新清单缺少必填字段（version / download_url）",
                },
                local,
            )
            with self._state_lock:
                self._last_check = res
            return res

        if mode == "release" and release_repo and not pkg_raw.startswith(("http://", "https://")):
            canonical_pkg_url = f"https://github.com/{release_repo}/releases/latest/download/{pkg_raw.lstrip('/')}"
        else:
            canonical_pkg_url = urljoin(feed_url, pkg_raw)

        sha256 = str(manifest.get("sha256") or "").strip().lower()
        released_at = str(manifest.get("release_date") or manifest.get("released_at") or "").strip()
        notes = str(manifest.get("notes") or "").strip()
        changelog = manifest.get("changelog")
        pending_items: list[dict[str, str]] = []
        if isinstance(changelog, list):
            for idx, entry in enumerate(changelog[:20], start=1):
                if isinstance(entry, dict):
                    pending_items.append(
                        {
                            "sha": str(entry.get("sha") or f"v{remote_ver}"),
                            "date": str(entry.get("date") or released_at),
                            "subject": str(entry.get("subject") or entry.get("text") or ""),
                        }
                    )
                else:
                    pending_items.append({"sha": f"#{idx}", "date": released_at, "subject": str(entry)})
        elif notes:
            pending_items.append({"sha": f"v{remote_ver}", "date": released_at, "subject": notes})

        local_ver = str(local.get("app_version") or "0.0.0")
        has_update = _is_newer_version(remote_ver, local_ver)
        ch_suffix = f" · 通道：{channel_label}" if channel_label else ""
        msg = (
            f"发现新版本 v{remote_ver}（当前 v{local_ver}{ch_suffix}），可一键只读下载更新。"
            if has_update
            else f"已是最新版本（当前 v{local_ver}，远程 v{remote_ver}{ch_suffix}）。"
        )
        res = {
            "ok": True,
            "mode": mode,
            "checked_at": checked_at,
            "local": local,
            "feed_url": _sanitize_remote_url(feed_url),
            "channel_label": channel_label,
            "_mirror_prefix": mirror_prefix,
            "remote_version": remote_ver,
            "remote_short_sha": f"v{remote_ver}",
            "remote_date": released_at,
            "remote_subject": notes,
            "package_url": _sanitize_remote_url(canonical_pkg_url),
            "_raw_package_url": canonical_pkg_url,
            "sha256": sha256,
            "behind_count": 1 if has_update else 0,
            "ahead_count": 0,
            "has_update": has_update,
            "can_auto_update": has_update,
            "block_reason": "",
            "pending_commits": pending_items if has_update else [],
            "message": msg,
        }
        with self._state_lock:
            self._last_check = {k: v for k, v in res.items() if not k.startswith("_")}
        return res

    def _check_static_feed_unlocked(self, feed_url: str, local: dict[str, Any], *, timeout_s: float = 20.0) -> dict[str, Any]:
        checked_at = time.time()
        try:
            raw = _http_get_bounded(feed_url, max_bytes=MAX_MANIFEST_BYTES, timeout_s=timeout_s)
            manifest = json.loads(raw.decode("utf-8"))
            if not isinstance(manifest, dict):
                raise ValueError("更新清单 JSON 必须是对象")
            _authenticate_manifest(manifest, read_version_metadata(self.root_dir)["release_public_key"])
        except Exception as exc:
            res = self._attach_repo_hint(
                {
                    "ok": False,
                    "mode": "feed",
                    "checked_at": checked_at,
                    "has_update": False,
                    "can_auto_update": False,
                    "local": local,
                    "feed_url": _sanitize_remote_url(feed_url),
                    "error": f"读取静态更新源失败：{exc}",
                },
                local,
            )
            with self._state_lock:
                self._last_check = res
            return res

        return self._parse_manifest_result(
            manifest,
            mode="feed",
            feed_url=feed_url,
            local=local,
            checked_at=checked_at,
            channel_label="自定义静态源",
        )

    def _check_github_release_unlocked(
        self,
        release_repo: str,
        local: dict[str, Any],
        *,
        timeout_s: float = 18.0,
    ) -> dict[str, Any]:
        checked_at = time.time()
        routes = _build_github_release_routes(release_repo, "latest.json")
        per_try = max(4.0, min(8.0, timeout_s / max(1, len(routes))))
        errors: list[str] = []
        saw_404 = False
        refused_mirror = False
        public_key = read_version_metadata(self.root_dir)["release_public_key"]

        for url, label, prefix in routes:
            try:
                raw = _http_get_bounded(url, max_bytes=MAX_MANIFEST_BYTES, timeout_s=per_try, github_repo="" if prefix else release_repo)
                manifest = json.loads(raw.decode("utf-8"))
                if not isinstance(manifest, dict) or not manifest.get("version"):
                    raise ValueError("返回内容不是有效的 latest.json 清单")
                _authenticate_manifest(manifest, public_key, from_mirror=bool(prefix))
                return self._parse_manifest_result(
                    manifest,
                    mode="release",
                    feed_url=f"https://github.com/{release_repo}/releases",
                    local=local,
                    checked_at=checked_at,
                    channel_label=label,
                    mirror_prefix=prefix,
                    release_repo=release_repo,
                )
            except Exception as exc:
                msg_e = str(exc)
                refused_mirror |= msg_e == _MIRROR_TRUST_ERROR
                if "HTTP 404" in msg_e:
                    saw_404 = True
                errors.append(f"{label}: {msg_e}")

        if refused_mirror:
            err_msg = _MIRROR_TRUST_ERROR
        elif saw_404:
            err_msg = (
                f"未检测到已发布的公开 Release（{release_repo}）。"
                "若仓库当前仍为私有（Private）或尚未发布首个 Release，请在 GitHub 公开仓库并发布版本后重试；"
                "也可点下方「高级选项 → 导入更新包 (.zip)」离线升级。"
            )
        else:
            err_msg = f"无法从 GitHub 获取最新更新清单（{'；'.join(errors[:3])}）。可稍后重试或前往仓库下载离线 .zip 更新包。"
        res = self._attach_repo_hint(
            {
                "ok": False,
                "mode": "release",
                "checked_at": checked_at,
                "has_update": False,
                "can_auto_update": False,
                "local": local,
                "feed_url": f"https://github.com/{release_repo}/releases",
                "error": err_msg,
            },
            local,
        )
        with self._state_lock:
            self._last_check = res
        return res

    def _download_github_release_zip(
        self,
        release_repo: str,
        canonical_pkg_url: str,
        *,
        preferred_prefix: str = "",
        expected_sha256: str,
        timeout_s: float = 90.0,
    ) -> tuple[bytes, str]:
        routes = _build_github_release_routes(
            release_repo,
            canonical_pkg_url,
            preferred_prefix=preferred_prefix,
        )
        per_try = max(15.0, min(45.0, timeout_s))
        errors: list[str] = []
        exp = (expected_sha256 or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", exp):
            raise ValueError("Release 更新包缺少可信的 SHA-256 校验值。")
        for url, label, _ in routes:
            try:
                data = _http_get_bounded(url, max_bytes=MAX_UPDATE_ZIP_BYTES, timeout_s=per_try)
                actual = hashlib.sha256(data).hexdigest()
                if actual != exp:
                    raise ValueError(f"SHA-256 不匹配（期望 {exp[:12]}...，实际 {actual[:12]}...）")
                return data, label
            except Exception as exc:
                errors.append(f"{label}: {exc}")
        raise RuntimeError(f"所有下载通道均失败（{'；'.join(errors[:3])}）")

    def _sync_pip_deps(self, *, timeout_s: float = 90.0) -> tuple[bool, str]:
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
                return True, "requirements.txt 发生变更，已自动完成 Python 依赖同步。"
            return False, (
                "代码已更新，但自动安装依赖失败（请手动执行 python -m pip install -r requirements.txt）："
                f"{(pip_proc.stderr or pip_proc.stdout)[-240:]}"
            )
        except Exception as exc:
            return False, f"代码已更新，但自动同步依赖异常：{exc}"

    def _apply_zip_bytes_unlocked(
        self,
        zip_bytes: bytes,
        *,
        source_label: str,
        expected_sha256: str = "",
        install_deps: bool = True,
        timeout_s: float = 90.0,
    ) -> dict[str, Any]:
        actual_sha = hashlib.sha256(zip_bytes).hexdigest().lower()
        exp = (expected_sha256 or "").strip().lower()
        if exp and actual_sha != exp:
            raise ValueError(f"更新包 SHA-256 校验失败（期望 {exp[:12]}...，实际 {actual_sha[:12]}...），已拒绝安装")

        old_local = self.get_local_info()
        old_ver = str(old_local.get("app_version") or "0.0.0")
        entries = _extract_safe_zip_entries(zip_bytes)

        changed_files = _install_transaction(self.root_dir, entries)

        updated = len(changed_files) > 0
        deps_updated = False
        deps_note = ""
        if updated and install_deps and "requirements.txt" in changed_files:
            deps_updated, deps_note = self._sync_pip_deps(timeout_s=timeout_s)

        new_local = self.get_local_info()
        new_ver = str(new_local.get("app_version") or old_ver)
        restart_required = any(f.endswith((".py", ".pyw")) for f in changed_files)
        res = {
            "ok": True,
            "mode": "zip",
            "source": source_label,
            "updated": updated,
            "old_version": old_ver,
            "new_version": new_ver,
            "old_short_sha": f"v{old_ver}",
            "new_short_sha": f"v{new_ver}",
            "sha256": actual_sha,
            "changed_files": changed_files[:40],
            "changed_count": len(changed_files),
            "deps_updated": deps_updated,
            "deps_note": deps_note,
            "restart_required": restart_required,
            "local": new_local,
            "applied_at": time.time(),
            "message": (
                f"已通过{source_label}安全更新（v{old_ver} → v{new_ver}，变动 {len(changed_files)} 个文件，本地 data/ 已完整保留）。"
                + ("包含后端 Python 改动，点击「立即重启应用」生效。" if restart_required else "仅涉及前端静态资源，刷新页面即可生效。")
                if updated
                else f"更新包与本地文件完全一致（v{new_ver}），无需重复写入。"
            ),
        }
        with self._state_lock:
            self._last_apply = res
            self._last_check = {
                "ok": True,
                "mode": new_local.get("mode", "archive"),
                "checked_at": time.time(),
                "local": new_local,
                "remote_version": new_ver,
                "remote_short_sha": f"v{new_ver}",
                "behind_count": 0,
                "ahead_count": 0,
                "has_update": False,
                "can_auto_update": False,
                "block_reason": "",
                "pending_commits": [],
                "message": f"已是最新版本（v{new_ver}）。",
            }
        return res

    def apply_zip_package(
        self,
        zip_bytes: bytes,
        *,
        filename: str = "本地更新包",
        expected_sha256: str = "",
        install_deps: bool = True,
        timeout_s: float = 90.0,
    ) -> dict[str, Any]:
        """Apply an offline uploaded `.zip` update package safely (preserves `data/`)."""
        if not self._op_lock.acquire(blocking=False):
            return {"ok": False, "busy": True, "error": "已有检查或更新任务正在执行，请稍候。"}
        try:
            label = f"离线包（{Path(filename).name}）" if filename else "离线更新包"
            return self._apply_zip_bytes_unlocked(
                zip_bytes,
                source_label=label,
                expected_sha256=expected_sha256,
                install_deps=install_deps,
                timeout_s=timeout_s,
            )
        except Exception as exc:
            return self._attach_repo_hint({"ok": False, "error": str(exc)})
        finally:
            self._op_lock.release()

    # ------------------------------------------------------------------
    # Unified check & apply entrypoints (Feed -> Git -> Offline guidance)
    # ------------------------------------------------------------------
    def check_for_updates(self, *, timeout_s: float = 20.0) -> dict[str, Any]:
        """Check configured static feed (preferred, GitHub-free) or Git origin if in a git clone."""
        if not self._op_lock.acquire(blocking=False):
            return {"ok": False, "busy": True, "error": "已有检查或更新任务正在执行，请稍候。"}
        try:
            local = self.get_local_info()
            feed_url = self.get_feed_url()
            if feed_url:
                res = self._check_static_feed_unlocked(feed_url, local, timeout_s=timeout_s)
                res.pop("_raw_package_url", None)
                res.pop("_mirror_prefix", None)
                return res

            release_repo = str(local.get("release_repo") or "").strip()
            if local["mode"] == "release" and release_repo:
                res = self._check_github_release_unlocked(release_repo, local, timeout_s=timeout_s)
                res.pop("_raw_package_url", None)
                res.pop("_mirror_prefix", None)
                return res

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
                        "当前为标准免 Git 部署模式。可在上方填入任意静态更新源（latest.json）实现只读在线检测，"
                        "或直接点击「选择本地更新包 (.zip)」离线一键升级（全程无需 Git，不保留任何仓库写权限）。"
                    ),
                }
                with self._state_lock:
                    self._last_check = res
                return res

            if not local["has_origin"]:
                res = self._attach_repo_hint(
                    {
                        "ok": False,
                        "mode": "git",
                        "checked_at": checked_at,
                        "has_update": False,
                        "can_auto_update": False,
                        "local": local,
                        "error": "当前 Git 仓库尚未配置 origin 远程地址，可改用 GitHub Releases 或离线 .zip 包升级。",
                    },
                    local,
                )
                with self._state_lock:
                    self._last_check = res
                return res

            branch = local["branch"] or "main"
            if branch == "HEAD":
                res = self._attach_repo_hint(
                    {
                        "ok": False,
                        "mode": "git",
                        "checked_at": checked_at,
                        "has_update": False,
                        "can_auto_update": False,
                        "local": local,
                        "error": "当前处于游离 HEAD 状态，请先切回主分支再检测更新。",
                    },
                    local,
                )
                with self._state_lock:
                    self._last_check = res
                return res

            # FETCH_HEAD is shared with unrelated fetches in this checkout.
            check_ref = f"refs/opticbench/checks/{uuid.uuid4().hex}"
            try:
                rc_f, _, err_f = self._run_git(
                    ["fetch", "--quiet", "--no-write-fetch-head", "origin", f"refs/heads/{branch}:{check_ref}"],
                    timeout_s=timeout_s,
                )
                if rc_f == 0:
                    rc_s, remote_sha, _ = self._run_git(
                        ["rev-parse", "--verify", check_ref + "^{commit}"], timeout_s=5.0
                    )
            finally:
                rc_cleanup, _, _ = self._run_git(["update-ref", "-d", check_ref], timeout_s=5.0)
            if rc_cleanup != 0:
                rc_f = rc_cleanup
                err_f = f"无法清理临时引用 {check_ref}。{err_f}".strip()
            if rc_f != 0:
                hint = err_f or "无法连接远程 Git 仓库"
                if any(k in hint.lower() for k in ("authentication", "could not read username", "permission denied", "403", "401")):
                    hint += "（若不希望在终端登录 Git 凭据，建议改用 GitHub Releases 或离线 .zip 包更新）"
                res = self._attach_repo_hint(
                    {
                        "ok": False,
                        "mode": "git",
                        "checked_at": checked_at,
                        "has_update": False,
                        "can_auto_update": False,
                        "local": local,
                        "error": f"检查更新失败：{hint}",
                    },
                    local,
                )
                with self._state_lock:
                    self._last_check = res
                return res

            if rc_s != 0 or not remote_sha:
                res = self._attach_repo_hint({
                    "ok": False, "mode": "git", "checked_at": checked_at,
                    "has_update": False, "can_auto_update": False, "local": local,
                    "error": "检查更新失败：无法解析刚拉取的远程提交。",
                }, local)
                with self._state_lock:
                    self._last_check = res
                return res
            remote_ref = remote_sha
            _, remote_short, _ = self._run_git(["rev-parse", "--short", remote_ref], timeout_s=5.0)
            _, rlog, _ = self._run_git(["log", "-1", "--format=%ci|%s", remote_ref], timeout_s=5.0)
            remote_date, remote_subject = ("", "")
            if "|" in rlog:
                remote_date, remote_subject = rlog.split("|", 1)

            rc_behind, behind_s, _ = self._run_git(["rev-list", "--count", f"HEAD..{remote_ref}"], timeout_s=5.0)
            rc_ahead, ahead_s, _ = self._run_git(["rev-list", "--count", f"{remote_ref}..HEAD"], timeout_s=5.0)
            if rc_behind != 0 or rc_ahead != 0 or not behind_s.isdigit() or not ahead_s.isdigit():
                res = self._attach_repo_hint({
                    "ok": False, "mode": "git", "checked_at": checked_at,
                    "has_update": False, "can_auto_update": False, "local": local,
                    "error": "检查更新失败：无法比较本地与远程提交。",
                }, local)
                with self._state_lock:
                    self._last_check = res
                return res
            behind_count = int(behind_s)
            ahead_count = int(ahead_s)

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
        """Apply update from configured static feed (read-only HTTP ZIP) or Git fast-forward."""
        if not self._op_lock.acquire(blocking=False):
            return {"ok": False, "busy": True, "error": "已有检查或更新任务正在执行，请稍候。"}
        try:
            local = self.get_local_info()
            feed_url = self.get_feed_url()
            if feed_url:
                chk = self._check_static_feed_unlocked(feed_url, local, timeout_s=min(timeout_s, 25.0))
                if not chk.get("ok"):
                    return self._attach_repo_hint({"ok": False, "error": chk.get("error") or "无法读取静态更新源"}, local)
                if not chk.get("has_update"):
                    return {
                        "ok": True,
                        "mode": "feed",
                        "updated": False,
                        "local": local,
                        "message": chk.get("message") or "本地已是最新版本，无需更新。",
                    }
                pkg_url = str(chk.get("_raw_package_url") or "")
                if not pkg_url:
                    return self._attach_repo_hint({"ok": False, "error": "更新清单未提供有效的 package_url"}, local)
                try:
                    zip_bytes = _http_get_bounded(pkg_url, max_bytes=MAX_UPDATE_ZIP_BYTES, timeout_s=timeout_s)
                    return self._apply_zip_bytes_unlocked(
                        zip_bytes,
                        source_label=f"静态更新源 v{chk.get('remote_version', '')}",
                        expected_sha256=str(chk.get("sha256") or ""),
                        install_deps=install_deps,
                        timeout_s=timeout_s,
                    )
                except Exception as exc:
                    return self._attach_repo_hint({"ok": False, "error": f"下载或应用静态更新包失败：{exc}"}, local)

            release_repo = str(local.get("release_repo") or "").strip()
            if local["mode"] == "release" and release_repo:
                chk = self._check_github_release_unlocked(release_repo, local, timeout_s=min(timeout_s, 20.0))
                if not chk.get("ok"):
                    return self._attach_repo_hint({"ok": False, "error": chk.get("error") or "无法获取最新 Release 清单"}, local)
                if not chk.get("has_update"):
                    return {
                        "ok": True,
                        "mode": "release",
                        "updated": False,
                        "local": local,
                        "message": chk.get("message") or "本地已是最新版本，无需更新。",
                    }
                pkg_url = str(chk.get("_raw_package_url") or "")
                if not pkg_url:
                    return self._attach_repo_hint({"ok": False, "error": "Release 更新清单未提供有效的更新包地址"}, local)
                try:
                    zip_bytes, used_channel = self._download_github_release_zip(
                        release_repo,
                        pkg_url,
                        preferred_prefix=str(chk.get("_mirror_prefix") or ""),
                        expected_sha256=str(chk.get("sha256") or ""),
                        timeout_s=timeout_s,
                    )
                    return self._apply_zip_bytes_unlocked(
                        zip_bytes,
                        source_label=f"{used_channel} v{chk.get('remote_version', '')}",
                        expected_sha256=str(chk.get("sha256") or ""),
                        install_deps=install_deps,
                        timeout_s=timeout_s,
                    )
                except Exception as exc:
                    return self._attach_repo_hint({"ok": False, "error": f"下载或应用 Release 更新包失败：{exc}"}, local)

            if local["mode"] != "git":
                return self._attach_repo_hint(
                    {
                        "ok": False,
                        "error": "尚未配置在线更新源；你也可以前往仓库下载最新包，或使用「选择本地更新包 (.zip)」离线升级。",
                    },
                    local,
                )
            if not local["has_origin"]:
                return self._attach_repo_hint({"ok": False, "error": "尚未配置 origin 远程地址。"}, local)
            if local["dirty"]:
                return self._attach_repo_hint(
                    {
                        "ok": False,
                        "error": "本地存在未提交文件改动，为保护你的修改已拒绝覆盖更新。",
                        "dirty_files": local["dirty_files"],
                    },
                    local,
                )

            branch = local["branch"] or "main"
            if branch == "HEAD":
                return self._attach_repo_hint({"ok": False, "error": "当前处于游离 HEAD 状态，请先切回主分支。"}, local)

            old_sha = local["local_sha"] or ""
            old_short = local["local_short_sha"] or old_sha[:7]

            rc_f, _, err_f = self._run_git(["fetch", "--quiet", "origin", branch], timeout_s=25.0)
            if rc_f != 0:
                return self._attach_repo_hint({"ok": False, "error": f"拉取远程分支信息失败：{err_f or '网络或凭据异常'}"}, local)

            rc_p, out_p, err_p = self._run_git(["pull", "--ff-only", "origin", branch], timeout_s=min(timeout_s, 45.0))
            if rc_p != 0:
                return self._attach_repo_hint(
                    {
                        "ok": False,
                        "error": f"安全快进更新（git pull --ff-only）失败：{err_p or out_p or '存在分叉或冲突'}",
                    },
                    local,
                )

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
                deps_updated, deps_note = self._sync_pip_deps(timeout_s=timeout_s)

            restart_required = any(f.endswith((".py", ".pyw")) for f in changed_files)
            res = {
                "ok": True,
                "mode": "git",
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
    py_exe = Path(sys.executable)
    pyw = py_exe.with_name("pythonw.exe")
    launcher_exe = str(pyw if pyw.exists() else py_exe)
    respawn_cmd = [launcher_exe, str(root / "launch_opticbench.pyw")]
    respawn_delay = 1.6

    def _do_restart() -> None:
        time.sleep(max(0.2, delay_s))
        try:
            if callable(cleanup_fn):
                cleanup_fn()
        except Exception:
            pass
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
        "mode": "desktop",
        "message": "正在重启 OpticBench 桌面端，当前窗口关闭后约 2 秒新窗口将自动打开...",
    }
