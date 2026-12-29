"""Build open-source release artifacts for OpticBench.

Outputs under `dist/`:
- `OpticBench.zip`: Full first-time install bundle (tracked project files + optional `data/catalog.sqlite`)
- `OpticBench-update-v<version>.zip`: Lightweight code-only update package (no `data/`, safe for in-app updates)
- `latest.json`: Standard read-only static update manifest compatible with any HTTP/HTTPS host or CDN

Usage:
    python scripts/build_release.py
    python scripts/build_release.py --base-url https://example.com/opticbench/releases/

Set OPTICBENCH_RELEASE_SIGNING_KEY to a 32-byte Ed25519 seed in hex to sign latest.json.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import zipfile
from datetime import date
from importlib.util import resolve_name
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parent.parent
DIST_DIR = ROOT / "dist"


def _git_tracked_files() -> list[str]:
    return _git_paths("--cached")


def _git_paths(*args: str) -> list[str]:
    out = subprocess.check_output(["git", "ls-files", "-z", *args], cwd=ROOT)
    return list(filter(None, out.decode("utf-8").split("\0")))


def _forbidden(rel: str) -> bool:
    path = Path(rel.replace("\\", "/").lower())
    return (path.is_absolute() or bool(path.drive) or ".." in path.parts
            or (path.parts[:1] == ("data",) and path.as_posix() != "data/catalog.sqlite")
            or path.match("agy-architecture-*.md") or path.name == "opticbench-research-architecture.md")


def verify_archive_completeness(archive_or_paths, repo_root: Path) -> None:
    if isinstance(archive_or_paths, (str, Path)):
        with zipfile.ZipFile(archive_or_paths) as archive:
            return verify_archive_completeness(archive, repo_root)
    paths = archive_or_paths.namelist() if isinstance(archive_or_paths, zipfile.ZipFile) else archive_or_paths
    names = {Path(str(p).replace("\\", "/")).as_posix() for p in paths}
    forbidden = sorted(filter(_forbidden, names))
    if forbidden:
        raise ValueError(f"Forbidden release paths: {forbidden}")

    required = set()
    if (repo_root / "opticbench/version.json").is_file():
        required.add("opticbench/version.json")
    index = repo_root / "web/index.html"
    if index.parent.exists() or (repo_root / "opticbench/server.py").exists():
        required.add("web/index.html")
        html = index.read_text(encoding="utf-8")
        required.update("web/" + asset for asset in re.findall(r"""(?<![\w:/])/static/([^?#'"\s<>)]+)""", html))

    package = repo_root / "opticbench"
    sources = list(package.rglob("*.py"))
    # Also require dynamically loaded workers and plugins.
    required.update(p.relative_to(repo_root).as_posix() for p in sources)
    for source in sources:
        parent = ".".join(source.parent.relative_to(repo_root).parts)
        tree = ast.parse(source.read_text(encoding="utf-8-sig"), filename=str(source))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                modules = [resolve_name("." * node.level + (node.module or ""), parent)]
            else:
                continue
            for module in modules:
                if module.split(".")[0] != "opticbench":
                    continue
                base = module.replace(".", "/")
                required.add(base + ("/__init__.py" if (repo_root / base).is_dir() else ".py"))
    missing = sorted(required - names)
    if missing:
        raise RuntimeError(f"Missing release files (check Git or use --include-working-tree): {missing}")


def _verify_extract(archive: Path) -> None:
    with tempfile.TemporaryDirectory() as directory:
        target = Path(directory).resolve()
        with zipfile.ZipFile(archive) as zf:
            zf.extractall(target)
        subprocess.run([sys.executable, "-I", "-c",
                        "import sys; sys.path.insert(0, '.'); import opticbench.server; "
                        "from pathlib import Path; assert Path(opticbench.server.__file__).resolve().is_relative_to(Path.cwd().resolve())"],
                       cwd=str(target), check=True)


def _recent_changelog(limit: int = 8) -> list[dict[str, str]]:
    try:
        out = subprocess.check_output(
            ["git", "log", f"-n{limit}", "--format=%h|%ad|%s", "--date=short"],
            cwd=str(ROOT),
            text=True,
            encoding="utf-8",
        )
        items: list[dict[str, str]] = []
        for ln in out.splitlines():
            parts = ln.split("|", 2)
            if len(parts) == 3:
                items.append({"sha": parts[0].strip(), "date": parts[1].strip(), "subject": parts[2].strip()})
        return items
    except Exception:
        return []


def _write_zip(dest: Path, rel_files: list[str]) -> tuple[str, int]:
    root = Path(ROOT).resolve()
    verify_archive_completeness(rel_files, root)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel in rel_files:
            src = root / rel
            if src.resolve() != src:
                raise ValueError(f"Refusing linked release file: {rel}")
            zf.write(src, rel)
    with zipfile.ZipFile(dest, "r") as zf:
        verify_archive_completeness(zf, root)
        bad = zf.testzip()
        if bad is not None:
            raise RuntimeError(f"ZIP CRC failed at {bad}")
    raw = dest.read_bytes()
    return hashlib.sha256(raw).hexdigest(), len(raw)


def _sign_manifest(manifest: dict[str, Any], seed: bytes, pinned_key: str = "") -> str:
    from opticbench.updater import (
        _BASE, _L, _ed25519_challenge, _ed25519_encode, _ed25519_mul, _manifest_signing_bytes,
    )

    # RFC 8032 signing for an offline build; the pure-Python scalar math is not constant-time.
    expanded = hashlib.sha512(seed).digest()
    a = (int.from_bytes(expanded[:32], "little") & ((1 << 254) - 8)) | (1 << 254)
    public = _ed25519_encode(_ed25519_mul(a, _BASE))
    if pinned_key and public != bytes.fromhex(pinned_key):
        raise ValueError("签名密钥与 version.json 中的发布公钥不匹配。")
    message = _manifest_signing_bytes(manifest)
    r = _ed25519_challenge(expanded[32:] + message)
    encoded_r = _ed25519_encode(_ed25519_mul(r, _BASE))
    s = (r + _ed25519_challenge(encoded_r + public + message) * a) % _L
    return (encoded_r + s.to_bytes(32, "little")).hex()


def main() -> None:
    parser = argparse.ArgumentParser(description="Build OpticBench full bundle & lightweight static update feed.")
    parser.add_argument("--base-url", default="", help="Optional public URL prefix for package_url in latest.json")
    parser.add_argument("--no-catalog", action="store_true", help="Exclude data/catalog.sqlite from full OpticBench.zip")
    parser.add_argument(
        "--sign-key-hex", default=os.environ.get("OPTICBENCH_RELEASE_SIGNING_KEY", ""),
        help="32-byte Ed25519 seed in hex (prefer OPTICBENCH_RELEASE_SIGNING_KEY to avoid shell history)",
    )
    parser.add_argument("--verify-extract", action="store_true", help="Smoke-test imports from extracted ZIPs")
    parser.add_argument("--include-working-tree", action="store_true", help="Include non-ignored source and test additions")
    args = parser.parse_args()
    seed = None
    if args.sign_key_hex:
        try:
            seed = bytes.fromhex(args.sign_key_hex)
            if len(seed) != 32:
                raise ValueError
        except ValueError:
            parser.error("Ed25519 signing key must be a 32-byte seed in hex")

    vfile = ROOT / "opticbench" / "version.json"
    vmeta = json.loads(vfile.read_text(encoding="utf-8")) if vfile.is_file() else {}
    version = str(vmeta["version"]).strip()
    released_at = str(vmeta.get("released_at") or date.today().isoformat()).strip()
    notes = str(vmeta.get("notes") or "").strip()

    tracked = _git_tracked_files()
    if args.include_working_tree:
        tracked += _git_paths("--others", "--exclude-standard", "--", "opticbench", "web", "tests")
    tracked = [rel for rel in tracked if not _forbidden(rel) and rel.lower() != "data/catalog.sqlite"]

    # 1. Lightweight code-only update package (never includes `data/` or `.git/`)
    update_name = f"OpticBench-update-v{version}.zip"
    update_zip = DIST_DIR / update_name
    upd_sha, upd_size = _write_zip(update_zip, tracked)

    # 2. Full bundle (includes data/catalog.sqlite if present and not excluded)
    full_files = list(tracked)
    catalog_rel = "data/catalog.sqlite"
    if not args.no_catalog and (ROOT / catalog_rel).is_file():
        full_files.append(catalog_rel)
    full_zip = DIST_DIR / "OpticBench.zip"
    full_sha, full_size = _write_zip(full_zip, full_files)

    if args.verify_extract:
        for archive in (update_zip, full_zip):
            _verify_extract(archive)

    # 3. Standard static update manifest (`latest.json`)
    base_url = args.base_url.strip()
    if base_url and not base_url.endswith("/"):
        base_url += "/"
    download_url = f"{base_url}{update_name}"
    manifest = {
        "version": version,
        "tag": f"v{version}",
        "channel": str(vmeta.get("channel") or "stable"),
        "release_date": released_at,
        "released_at": released_at,
        "notes": notes,
        "changelog": _recent_changelog(8),
        "package_name": update_name,
        "download_url": download_url,
        "package_url": download_url,
        "sha256": upd_sha,
        "size_bytes": upd_size,
    }
    if seed is not None:
        try:
            manifest["signature_ed25519"] = _sign_manifest(manifest, seed, str(vmeta.get("release_public_key") or "").strip())
        except ValueError:
            parser.error("Unable to sign latest.json: verify the configured release public key and manifest fields")
    manifest_path = DIST_DIR / "latest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"[Full Bundle]   {full_zip} ({len(full_files)} files, {full_size / 1024 / 1024:.2f} MB) sha256={full_sha}")
    print(f"[Update Pack]   {update_zip} ({len(tracked)} files, {upd_size / 1024 / 1024:.2f} MB) sha256={upd_sha}")
    print(f"[Feed Manifest] {manifest_path} (version=v{version})")


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    main()
