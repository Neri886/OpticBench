"""Open-source readiness regressions: startup catalog ingest, active SQLite cursor, notices, and extracted offline boot."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from opticbench.catalog import CatalogDB
from opticbench.knowledge import KnowledgeStore
from opticbench.models import SurfaceSegment
from opticbench.zmf_parser import ParsedLensRecord
from scripts import build_release as release

ROOT = Path(__file__).resolve().parents[1]


def _sample_record(part_no: str = "LA1131", vendor: str = "THORLABS") -> ParsedLensRecord:
    return ParsedLensRecord(
        vendor=vendor,
        part_no=part_no,
        name=f"{vendor} {part_no} f=50mm",
        category="plano_convex",
        shape="plano_convex",
        num_elements=1,
        efl_mm=50.0,
        bfl_mm=46.5,
        diameter_mm=25.4,
        center_thickness_mm=5.3,
        primary_glass="N-BK7",
        glasses=["N-BK7"],
        catalogs=["SCHOTT"],
        ref_wavelength_um=0.5876,
        wavelengths_um=[0.4861, 0.5876, 0.6563],
        surfaces=[
            SurfaceSegment(surf_type="standard", radius_mm=25.8, thickness_after_mm=5.3, glass_after="N-BK7", semi_dia_mm=12.7),
            SurfaceSegment(surf_type="standard", radius_mm=None, thickness_after_mm=0.0, glass_after="", semi_dia_mm=12.7),
        ],
        supported=True,
        unsupported_reason="",
        fidelity="exact_vendor",
        source_file="THORLABS.ZMF",
        source_sha256="deadbeef01234567",
    )


class OpenSourceReadinessTests(unittest.TestCase):
    def test_active_cursor_match_in_knowledge_store(self) -> None:
        """Absorbs PR #3 regression: repeated _match while another SELECT cursor is open."""
        with tempfile.TemporaryDirectory() as tmp:
            kb = KnowledgeStore(Path(tmp) / "knowledge.sqlite")
            kb.archive(["First fact", "Second fact"])
            with kb.connect() as db:
                data = {"key": None, "category": "knowledge", "title": "FIRST  FACT"}
                self.assertIsNotNone(kb._match(db, data))
                rows = db.execute("SELECT title FROM kb_entries")
                self.assertIsNotNone(rows.fetchone())
                try:
                    self.assertIsNotNone(kb._match(db, data))
                finally:
                    rows.close()
            kb.archive(["First fact", "Second fact"])
            self.assertEqual(len(kb.search()), 2)

    def test_stockcat_auto_ingest_first_repeat_empty_corrupt_updated_and_transient_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. Missing / empty Stockcat dir skips cleanly without touching ingest_zmf
            db_empty = CatalogDB(root / "empty.sqlite")
            self.assertEqual(db_empty.non_builtin_count(), 0)
            self.assertGreaterEqual(db_empty.stats()["supported"], 7)
            empty_dir = root / "stockcat_empty"
            empty_dir.mkdir()
            with patch.object(db_empty, "ingest_zmf") as mock_ingest:
                res_missing = db_empty.auto_ingest_stockcat_once(stockcat_dir=root / "does_not_exist")
                res_empty = db_empty.auto_ingest_stockcat_once(stockcat_dir=empty_dir)
            self.assertTrue(res_missing["skipped"] and res_missing["reason"] == "no_stockcat_files")
            self.assertTrue(res_empty["skipped"] and res_empty["reason"] == "no_stockcat_files")
            mock_ingest.assert_not_called()

            # 2. First import succeeds when only built-in axicons exist; repeat startup skips
            stock_ok = root / "stockcat_ok"
            stock_ok.mkdir()
            zmf_ok = stock_ok / "THORLABS.ZMF"
            zmf_ok.write_bytes(b"ZMF-STUB-OK")
            db_ok = CatalogDB(root / "ok.sqlite")
            with patch("opticbench.catalog.parse_zmf_file", return_value=[_sample_record()]) as mock_parse:
                first = db_ok.auto_ingest_stockcat_once(stockcat_dir=stock_ok, only_files=["THORLABS.ZMF"])
                second = db_ok.auto_ingest_stockcat_once(stockcat_dir=stock_ok, only_files=["THORLABS.ZMF"])
            self.assertFalse(first["skipped"])
            self.assertFalse(first["transient_error"])
            self.assertEqual(db_ok.non_builtin_count(), 1)
            self.assertTrue(second["skipped"] and second["reason"] == "already_populated")
            self.assertEqual(mock_parse.call_count, 1)

            # 3. Corrupt ZMF is attempted once, skipped on repeat, and re-imported once updated
            stock_corrupt = root / "stockcat_corrupt"
            stock_corrupt.mkdir()
            zmf_bad = stock_corrupt / "THORLABS.ZMF"
            zmf_bad.write_bytes(b"corrupt-bytes")
            db_corrupt = CatalogDB(root / "corrupt.sqlite")
            with patch("opticbench.catalog.parse_zmf_file", side_effect=ValueError("bad ZMF header")) as mock_bad:
                r1 = db_corrupt.auto_ingest_stockcat_once(stockcat_dir=stock_corrupt, only_files=["THORLABS.ZMF"])
                r2 = db_corrupt.auto_ingest_stockcat_once(stockcat_dir=stock_corrupt, only_files=["THORLABS.ZMF"])
            self.assertFalse(r1["skipped"])
            self.assertFalse(r1["transient_error"])
            self.assertTrue(r2["skipped"] and r2["reason"] == "unchanged_signature")
            self.assertEqual(mock_bad.call_count, 1)

            # Updating the corrupt file changes signature and triggers re-import
            zmf_bad.write_bytes(b"updated-valid-zmf-payload-longer")
            with patch("opticbench.catalog.parse_zmf_file", return_value=[_sample_record("LA1207")]) as mock_fixed:
                r3 = db_corrupt.auto_ingest_stockcat_once(stockcat_dir=stock_corrupt, only_files=["THORLABS.ZMF"])
            self.assertFalse(r3["skipped"])
            self.assertEqual(db_corrupt.non_builtin_count(), 1)
            self.assertEqual(mock_fixed.call_count, 1)

            # 4. Transient OSError must NOT persist signature so next startup retries
            stock_io = root / "stockcat_io"
            stock_io.mkdir()
            (stock_io / "THORLABS.ZMF").write_bytes(b"locked-file")
            db_io = CatalogDB(root / "io.sqlite")
            with patch("opticbench.catalog.parse_zmf_file", side_effect=PermissionError("locked")):
                t1 = db_io.auto_ingest_stockcat_once(stockcat_dir=stock_io, only_files=["THORLABS.ZMF"])
            self.assertFalse(t1["skipped"])
            self.assertTrue(t1["transient_error"])
            self.assertIsNone(db_io.get_meta("stockcat_auto_ingest_sig"))
            with patch("opticbench.catalog.parse_zmf_file", return_value=[_sample_record("AC254-050-A")]):
                t2 = db_io.auto_ingest_stockcat_once(stockcat_dir=stock_io, only_files=["THORLABS.ZMF"])
            self.assertFalse(t2["skipped"])
            self.assertFalse(t2["transient_error"])
            self.assertEqual(db_io.non_builtin_count(), 1)

    def test_third_party_notices_requirements_ui_and_markdown_links(self) -> None:
        notices = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
        self.assertIn("plotly.js (v2.35.2)", notices)
        self.assertIn("Tailwind CSS (Play CDN v3.4.17)", notices)
        self.assertIn("Runtime Dependencies (Installed Separately)", notices)
        self.assertIn("Trademark & Non-Affiliation Disclaimer", notices)
        self.assertGreaterEqual(notices.count("Permission is hereby granted, free of charge"), 2)
        self.assertTrue((ROOT / "LICENSE").is_file())

        # Validate CITATION.cff (CFF 1.2.0 required keys, entity author with name, version sync)
        import json
        cff = (ROOT / "CITATION.cff").read_text(encoding="utf-8")
        ver_meta = json.loads((ROOT / "opticbench/version.json").read_text(encoding="utf-8"))
        self.assertIn("cff-version: 1.2.0", cff)
        self.assertRegex(cff, r'(?m)^message:\s*"?.+"?$')
        self.assertRegex(cff, r'(?m)^title:\s*"?OpticBench"?$')
        self.assertRegex(cff, r'(?m)^\s*-\s*name:\s*"?OpticBench Contributors"?$')
        self.assertIn(f'version: "{ver_meta["version"]}"', cff)
        self.assertIn('license: MIT', cff)
        self.assertIn('repository-code: "https://github.com/Neri886/OpticBench"', cff)
        self.assertNotIn("@qq.com", cff)

        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("CITATION.cff", readme)
        self.assertIn("MIT License", readme)
        self.assertNotIn("```mermaid", readme)

        reqs = (ROOT / "requirements.txt").read_text(encoding="utf-8")
        self.assertRegex(reqs, r'pythonnet>=3\.0\.0;\s*sys_platform\s*==\s*"win32"')
        self.assertRegex(reqs, r'pywin32>=306;\s*sys_platform\s*==\s*"win32"')

        app_js = (ROOT / "web/app.js").read_text(encoding="utf-8")
        self.assertIn("预览模式（未配置 lb.exe）", app_js)

        mds = [
            p
            for p in list(ROOT.glob("*.md")) + list((ROOT / "docs").glob("*.md")) + list((ROOT / "plugins").glob("*.md"))
            if not p.name.startswith("AGY-") and p.name != "OpticBench-Research-Architecture.md"
        ]
        broken: list[tuple[str, str]] = []
        for md in sorted(mds):
            text = md.read_text(encoding="utf-8")
            for match in re.finditer(r"\[[^\]]+\]\(([^)#\s]+)\)", text):
                href = match.group(1)
                if href.startswith(("http://", "https://", "mailto:")):
                    continue
                if not (md.parent / href).resolve().exists():
                    broken.append((str(md.relative_to(ROOT)), href))
        self.assertEqual(broken, [], f"Broken markdown links: {broken}")

    def test_extracted_release_archive_offline_zero_engine_startup_and_security(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            dist_dir = work / "dist"
            tracked = [
                rel
                for rel in release._git_tracked_files()
                + release._git_paths("--others", "--exclude-standard", "--", "opticbench", "web", "tests", "THIRD_PARTY_NOTICES.md", "CITATION.cff")
                if not release._forbidden(rel) and rel.lower() != "data/catalog.sqlite"
            ]
            # Deduplicate while preserving order
            tracked = list(dict.fromkeys(tracked))
            archive = dist_dir / "OpticBench-smoke.zip"
            release._write_zip(archive, tracked)

            with zipfile.ZipFile(archive, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("LICENSE", names)
                self.assertIn("THIRD_PARTY_NOTICES.md", names)
                self.assertIn("CITATION.cff", names)
                self.assertFalse(any(n.lower().endswith((".zmf", ".zmx", ".sqlite", ".exe")) for n in names))
                self.assertFalse(any("agy-architecture" in n.lower() for n in names))
                extract_dir = work / "extracted"
                zf.extractall(extract_dir)

            empty_stock = work / "empty_stockcat"
            empty_stock.mkdir()
            smoke_code = """
import os, re, sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, ".")
import opticbench.settings as ob_settings

with patch.object(
    ob_settings,
    "discover_lensbench_executables",
    return_value={"best_path": None, "candidates": [], "scanned_dirs": 0, "timed_out": False},
):
    from fastapi.testclient import TestClient
    import opticbench.server as srv

assert Path(srv.__file__).resolve().is_relative_to(Path.cwd().resolve())
client = TestClient(srv.app)

home = client.get("/")
assert home.status_code == 200, home.status_code
m = re.search(r'<meta\\s+name="ob-session-token"\\s+content="([^"]+)"', home.text)
assert m, "missing session token meta tag"
token = m.group(1)

health = client.get("/api/health")
assert health.status_code == 200
hd = health.json()
assert hd["ok"] is True and hd["app"] == "OpticBench"
assert hd["lensbench_exists"] is False and hd["engine_ready"] is False
assert hd["catalog"]["supported"] >= 7

presets = client.get("/api/presets")
assert presets.status_code == 200 and len(presets.json()["presets"]) >= 1
starter_spec = presets.json()["presets"][0]["spec"]

# Security boundaries: sensitive GET and write require token, loopback Host, and same-origin
assert client.get("/api/projects").status_code == 403
assert client.get("/api/projects", headers={"X-OpticBench-Token": token}).status_code == 200
assert client.post("/api/fast-rail/trace", json={"spec": starter_spec}).status_code == 403
assert client.post(
    "/api/fast-rail/trace",
    json={"spec": starter_spec},
    headers={"X-OpticBench-Token": token, "Origin": "https://evil.example"},
).status_code == 403
assert client.post(
    "/api/fast-rail/trace",
    json={"spec": starter_spec},
    headers={"X-OpticBench-Token": token, "Host": "evil.example"},
).status_code == 403

# Zero-engine Fast Rail preview works out of the box with valid loopback headers + token
rail = client.post(
    "/api/fast-rail/trace",
    json={"spec": starter_spec},
    headers={"X-OpticBench-Token": token},
)
assert rail.status_code == 200, rail.text
rd = rail.json()
assert rd.get("rays") and rd.get("elements") and rd.get("spec_sha256"), rd
print("EXTRACTED_OFFLINE_SMOKE_OK")
"""
            env = dict(os.environ)
            env["PYTHONUTF8"] = "1"
            env["OPTICBENCH_ENABLE_ZEMAX"] = "0"
            env["LENSBENCH_EXE"] = ""
            env["ZEMAX_STOCKCAT_DIR"] = str(empty_stock)
            proc = subprocess.run(
                [sys.executable, "-I", "-X", "utf8", "-c", smoke_code],
                cwd=str(extract_dir),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Extracted offline startup failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
            )
            self.assertIn("EXTRACTED_OFFLINE_SMOKE_OK", proc.stdout)

    def test_updater_defaults_to_github_and_shows_repo_url_on_failure(self) -> None:
        import json
        from opticbench import updater

        expected_repo = "https://github.com/Neri886/OpticBench"
        expected_rel = f"{expected_repo}/releases"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "opticbench").mkdir()
            (root / "opticbench" / "version.json").write_text(
                json.dumps({"version": "0.6.0", "release_repo": "Neri886/OpticBench"}),
                encoding="utf-8",
            )
            mgr = updater.UpdateManager(root, app_version="0.6.0", feed_url_getter=lambda: "")
            local = mgr.get_local_info()
            self.assertEqual(local["mode"], "release")
            self.assertEqual(local["repo_url"], expected_repo)
            self.assertEqual(local["releases_url"], expected_rel)

            # 1. Release check network failure surfaces repo_url & releases_url
            with patch.dict(os.environ, {"OPTICBENCH_GH_MIRRORS": ""}), \
                 patch.object(updater, "_http_get_bounded", side_effect=RuntimeError("network unreachable")):
                chk_fail = mgr.check_for_updates()
            self.assertFalse(chk_fail["ok"])
            self.assertEqual(chk_fail["repo_url"], expected_repo)
            self.assertEqual(chk_fail["releases_url"], expected_rel)
            self.assertIn(expected_repo, chk_fail["error"])

            # 2. Release check HTTP 404 surfaces repo_url & releases_url
            with patch.dict(os.environ, {"OPTICBENCH_GH_MIRRORS": ""}), \
                 patch.object(updater, "_http_get_bounded", side_effect=RuntimeError("下载失败（HTTP 404）")):
                chk_404 = mgr.check_for_updates()
            self.assertFalse(chk_404["ok"])
            self.assertEqual(chk_404["repo_url"], expected_repo)
            self.assertIn(expected_repo, chk_404["error"])

            # 3. Release apply failure surfaces repo_url
            with patch.dict(os.environ, {"OPTICBENCH_GH_MIRRORS": ""}), \
                 patch.object(updater, "_http_get_bounded", side_effect=RuntimeError("timed out")):
                app_fail = mgr.apply_update(install_deps=False)
            self.assertFalse(app_fail["ok"])
            self.assertEqual(app_fail["repo_url"], expected_repo)
            self.assertIn(expected_repo, app_fail["error"])

            # 4. Custom feed failure still includes GitHub repo_url fallback
            mgr_feed = updater.UpdateManager(
                root, app_version="0.6.0", feed_url_getter=lambda: "https://example.invalid/latest.json"
            )
            with patch.object(updater, "_http_get_bounded", side_effect=RuntimeError("dns error")):
                feed_fail = mgr_feed.check_for_updates()
            self.assertFalse(feed_fail["ok"])
            self.assertEqual(feed_fail["repo_url"], expected_repo)
            self.assertIn(expected_repo, feed_fail["error"])

            # 5. Invalid offline ZIP upload includes repo_url
            zip_fail = mgr.apply_zip_package(b"not-a-zip", filename="broken.zip")
            self.assertFalse(zip_fail["ok"])
            self.assertEqual(zip_fail["repo_url"], expected_repo)
            self.assertIn(expected_repo, zip_fail["error"])

            # 6. Local git repo without origin falls back to GitHub Releases when release_repo is present
            git_env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Tester",
                "GIT_AUTHOR_EMAIL": "t@example.com",
                "GIT_COMMITTER_NAME": "Tester",
                "GIT_COMMITTER_EMAIL": "t@example.com",
            }
            subprocess.run(["git", "init", "-b", "main"], cwd=str(root), env=git_env, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=str(root), env=git_env, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(root), env=git_env, check=True, capture_output=True)
            local_no_origin = mgr.get_local_info()
            self.assertEqual(local_no_origin["mode"], "release")
            self.assertEqual(local_no_origin["repo_url"], expected_repo)

        app_js = (ROOT / "web/app.js").read_text(encoding="utf-8")
        index_html = (ROOT / "web/index.html").read_text(encoding="utf-8")
        self.assertIn("DEFAULT_GITHUB_REPO_URL", app_js)
        self.assertIn("GitHub 仓库地址：", app_js)
        self.assertIn("默认从 GitHub", index_html)

    def test_updater_mid_write_failure_rolls_back_atomically(self) -> None:
        """Verify mid-transaction os.replace failure restores already-written files and preserves data/."""
        import io
        from opticbench import updater

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "opticbench").mkdir()
            (root / "web").mkdir()
            (root / "data").mkdir()
            (root / "opticbench/server.py").write_text("# old server\n", encoding="utf-8")
            (root / "opticbench/version.json").write_text('{"version": "0.5.0"}\n', encoding="utf-8")
            (root / "web/index.html").write_text("<html>old</html>\n", encoding="utf-8")
            (root / "data/catalog.sqlite").write_bytes(b"KEEP_ME_INTACT")

            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("opticbench/server.py", "# new server\n")
                zf.writestr("opticbench/version.json", '{"version": "0.6.0"}\n')
                zf.writestr("web/index.html", "<html>new</html>\n")
                zf.writestr("opticbench/new_only.py", "# new file\n")
            zip_bytes = buf.getvalue()

            real_replace = os.replace
            calls = {"count": 0}

            def _flaky_replace(src, dst):
                # Allow staging writes/first target swap, then fail on the second real target swap
                if ".ob-update-" not in str(dst):
                    calls["count"] += 1
                    if calls["count"] == 2:
                        raise PermissionError("simulated mid-update file lock")
                return real_replace(src, dst)

            mgr = updater.UpdateManager(root, app_version="0.5.0", feed_url_getter=lambda: "")
            with patch("opticbench.updater.os.replace", side_effect=_flaky_replace):
                res = mgr.apply_zip_package(zip_bytes, filename="OpticBench-update-v0.6.0.zip", install_deps=False)

            self.assertFalse(res["ok"])
            self.assertIn("simulated mid-update file lock", res["error"])
            self.assertIn("https://github.com/Neri886/OpticBench", res["error"])
            # Every pre-existing file must be restored verbatim, newly added file removed, data/ untouched
            self.assertEqual((root / "opticbench/server.py").read_text(encoding="utf-8"), "# old server\n")
            self.assertEqual((root / "opticbench/version.json").read_text(encoding="utf-8"), '{"version": "0.5.0"}\n')
            self.assertEqual((root / "web/index.html").read_text(encoding="utf-8"), "<html>old</html>\n")
            self.assertFalse((root / "opticbench/new_only.py").exists())
            self.assertEqual((root / "data/catalog.sqlite").read_bytes(), b"KEEP_ME_INTACT")
            # No leftover staging directory
            self.assertEqual([p.name for p in root.glob(".ob-update-*")], [])


if __name__ == "__main__":
    unittest.main()
