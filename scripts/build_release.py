"""Build open-source release artifacts for OpticBench.

Outputs under `dist/`:
- `OpticBench.zip`: Full first-time install bundle (tracked project files + optional `data/catalog.sqlite`)
- `OpticBench-update-v<version>.zip`: Lightweight code-only update package (no `data/`, safe for in-app updates)
- `latest.json`: Standard read-only static update manifest compatible with any HTTP/HTTPS host or CDN

Usage:
    python scripts/build_release.py
    python scripts/build_release.py --base-url https://example.com/opticbench/releases/
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import zipfile
from datetime import date
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
DIST_DIR = ROOT / "dist"


def _git_tracked_files() -> list[str]:
    out = subprocess.check_output(["git", "ls-files"], cwd=str(ROOT), text=True, encoding="utf-8")
    return [line.strip() for line in out.splitlines() if line.strip()]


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
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel in rel_files:
            src = ROOT / rel
            if src.is_file():
                zf.write(src, rel)
    with zipfile.ZipFile(dest, "r") as zf:
        bad = zf.testzip()
        if bad is not None:
            raise RuntimeError(f"ZIP CRC failed at {bad}")
    raw = dest.read_bytes()
    return hashlib.sha256(raw).hexdigest(), len(raw)


def main() -> None:
    parser = argparse.ArgumentParser(description="Build OpticBench full bundle & lightweight static update feed.")
    parser.add_argument("--base-url", default="", help="Optional public URL prefix for package_url in latest.json")
    parser.add_argument("--no-catalog", action="store_true", help="Exclude data/catalog.sqlite from full OpticBench.zip")
    args = parser.parse_args()

    vfile = ROOT / "opticbench" / "version.json"
    vmeta = json.loads(vfile.read_text(encoding="utf-8")) if vfile.is_file() else {}
    version = str(vmeta.get("version") or "0.3.0").strip()
    released_at = str(vmeta.get("released_at") or date.today().isoformat()).strip()
    notes = str(vmeta.get("notes") or "").strip()

    tracked = _git_tracked_files()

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

    # 3. Standard static update manifest (`latest.json`)
    base_url = args.base_url.strip()
    if base_url and not base_url.endswith("/"):
        base_url += "/"
    manifest = {
        "version": version,
        "channel": str(vmeta.get("channel") or "stable"),
        "released_at": released_at,
        "notes": notes,
        "changelog": _recent_changelog(8),
        "package_name": update_name,
        "package_url": f"{base_url}{update_name}" if base_url else update_name,
        "sha256": upd_sha,
        "size_bytes": upd_size,
    }
    manifest_path = DIST_DIR / "latest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"[Full Bundle]   {full_zip} ({len(full_files)} files, {full_size / 1024 / 1024:.2f} MB) sha256={full_sha}")
    print(f"[Update Pack]   {update_zip} ({len(tracked)} files, {upd_size / 1024 / 1024:.2f} MB) sha256={upd_sha}")
    print(f"[Feed Manifest] {manifest_path} (version=v{version})")


if __name__ == "__main__":
    main()
