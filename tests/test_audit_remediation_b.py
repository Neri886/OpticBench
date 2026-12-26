"""Pass B regressions: use temporary roots for archives, projects and installation."""
import asyncio
import io
import json
import os
import re
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from opticbench import __version__, updater, zemax_worker
from opticbench.credentials import AiCredentialStore
from opticbench.harness.session import SessionStore
from opticbench.projects import ProjectStore
from scripts import build_release as release

ROOT = Path(__file__).resolve().parents[1]


def source(name):
    return (ROOT / name).read_text(encoding="utf-8")


class PassB(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_aud01_gate_and_working_tree(self):
        files = {
            "web/index.html": '<script src="/static/vendor/app.js?q=1"></script><link href="/static/styles.css">',
            "web/vendor/app.js": "", "web/styles.css": "",
            "opticbench/version.json": '{"version":"1.2.3"}',
            "opticbench/__init__.py": "", "opticbench/helper.py": "",
            "opticbench/server.py": "from . import helper\nimport opticbench.helper\n",
        }
        for name, data in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(data, encoding="utf-8")
        for asset in ("web/styles.css", "web/vendor/app.js", "opticbench/helper.py"):
            with self.assertRaisesRegex(RuntimeError, asset):
                release.verify_archive_completeness(set(files) - {asset}, self.root)
        output = self.root / "out"
        tracked = ["web/index.html", "data/projects/x", "AGY-architecture-R1.md"]
        with patch.object(release, "ROOT", self.root), patch.object(release, "DIST_DIR", output), \
                patch.object(release, "_git_tracked_files", return_value=tracked), \
                patch.object(release, "_git_paths", return_value=list(files)[1:]), \
                patch.object(release, "_recent_changelog", return_value=[]), \
                patch.object(sys, "argv", ["build_release.py", "--include-working-tree", "--verify-extract"]):
            release.main()
        for name in ("OpticBench.zip", "OpticBench-update-v1.2.3.zip"):
            with zipfile.ZipFile(output / name) as z:
                self.assertEqual(set(files), set(z.namelist()))
                release.verify_archive_completeness(z, self.root)
        (self.root / "opticbench/helper.py").unlink()
        with self.assertRaisesRegex(RuntimeError, "helper.py"):
            release.verify_archive_completeness(set(files) - {"opticbench/helper.py"}, self.root)

    def test_aud29_forbidden_paths(self):
        self.assertIn("data/uploaded_catalogs/", source(".gitignore").splitlines())
        for path in ("data/projects/a", "data/sessions/a", "data/knowledge/a", "data/uploaded_catalogs/a",
                     "data/ai_credentials.dpapi.json", "data/app_settings.json", "AGY-architecture-R2.md",
                     "OpticBench-Research-Architecture.md", "DATA\\SESSIONS\\a"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                release.verify_archive_completeness([path], self.root)

    def test_aud18_export_exclusions(self):
        store = ProjectStore(self.root / "projects")
        pid = store.create_project("export")["id"]
        project = store.root / pid
        (project / "research").mkdir(exist_ok=True)
        (project / "research/raw").write_bytes(b"raw")
        (project / "claims.json").write_text("{}")
        _, payload = store.export_project_bundle(pid)
        with zipfile.ZipFile(io.BytesIO(payload)) as z:
            meta = json.loads(z.read("manifest.json"))
            self.assertIs(meta["includes_research"], False)
            self.assertEqual(meta["excluded_paths"], ["research/", "claims.json"])
            self.assertIn("Research Log", meta["export_notice"])
            self.assertTrue({"research/raw", "claims.json"}.isdisjoint(z.namelist()))
        js = source("web/app.js")
        self.assertIn("projectNotice(projectExportNotice)", js)
        self.assertRegex(js, r'deleteButton\(".*科研实验.*\+ projectExportNotice')

    def test_aud19_rollback(self):
        entries = [("a", b"new"), ("added", b"x"), ("b", b"other")]
        for file in ("a", "b"):
            (self.root / file).write_bytes(b"old")
        replace = Path.replace

        def fail_last(path, dest):
            if dest.name == "b":
                self.assertEqual((self.root / "a").read_bytes(), b"new")
                self.assertTrue((self.root / "added").exists())
                raise PermissionError("locked")
            return replace(path, dest)

        with patch.object(Path, "replace", fail_last), self.assertRaises(PermissionError):
            updater._install_transaction(self.root, entries)
        self.assertEqual({p.name: p.read_bytes() for p in self.root.iterdir()}, {"a": b"old", "b": b"old"})
        with patch.object(updater.shutil, "copy2", side_effect=OSError), \
                patch.object(Path, "replace") as install, self.assertRaises(OSError):
            updater._install_transaction(self.root, entries)
        install.assert_not_called()
        self.assertEqual(updater._install_transaction(self.root, entries), ["a", "added", "b"])

    def test_aud21_atomic_credentials(self):
        file = self.root / "credentials.json"
        store = AiCredentialStore(file)
        with patch("opticbench.credentials._dpapi_protect", side_effect=lambda b: b), \
                patch("opticbench.credentials._dpapi_unprotect", side_effect=lambda b: b):
            store.save_config(api_base="local", model="test", api_key="dummy")
            old = file.read_bytes()
            expected = "dpapi" if sys.platform == "win32" else "plaintext_fallback"
            self.assertEqual(json.loads(old)["storage_backend"], expected)
            if os.name == "posix":
                self.assertEqual(file.stat().st_mode & 0o777, 0o600)
            with patch("os.fsync", side_effect=OSError), self.assertRaises(OSError):
                store.save_config(api_base="local", model="changed", api_key="other")
            with patch.object(Path, "replace", side_effect=PermissionError) as replace, \
                    patch("time.sleep"), self.assertRaises(PermissionError):
                store.save_config(api_base="local", model="changed", api_key="other")
            self.assertEqual(replace.call_count, 5 if os.name == "nt" else 1)
            self.assertEqual(file.read_bytes(), old)
            self.assertEqual(list(self.root.iterdir()), [file])

    def test_aud22_uploads_leave_event_loop(self):
        from opticbench import server

        async def check():
            for route, service, method in (
                (server.api_upload_catalog_zmf, server.catalog_db, "ingest_catalog_upload"),
                (server.api_zemax_load_file, server.zemax_service, "load_uploaded_file"),
            ):
                upload = server.UploadFile(io.BytesIO(b"sample"), filename="test.zmx")
                with patch.object(service, method, side_effect=lambda *args: {"thread": threading.get_ident()}):
                    result = await route(upload)
                self.assertNotEqual(result["thread"], threading.get_ident())

        asyncio.run(check())

    def test_aud23_stream_tail(self):
        store = SessionStore(self.root)
        with (self.root / "sample.jsonl").open("w") as f:
            for i in range(5000):
                print(json.dumps({"type": "turn_start", "i": i}), file=f)
            print("{truncated", file=f)
        with patch.object(Path, "read_text", side_effect=AssertionError("not streaming")):
            self.assertEqual(store.list_sessions()[0]["turns"], 5000)
            self.assertEqual([e["i"] for e in store.read_session("sample", 2)], [4998, 4999])
            self.assertEqual(store.read_session("sample", 0), [])

    def test_aud30_portable_discovery(self):
        paths = []
        for folder in ("custom", "OpticStudio 2025 R10", "OpticStudio 2025 R2"):
            dll = self.root / folder / "ZOSAPI_NetHelper.dll"
            dll.parent.mkdir()
            dll.touch()
            paths.append(dll)
        with patch.dict(os.environ, ProgramFiles=str(self.root), OPTICSTUDIO_DIR=str(paths[0].parent), ZEMAX_DIR=""):
            found = zemax_worker._find_nethelper_candidates()
            self.assertEqual([p for p in found if p in paths], paths)
        for file in ("tests/test_v2_gates.py", "tests/test_zemax_engine.py"):
            self.assertIn("OPTICBENCH_TEST_AXICON_ZMX", source(file))
            self.assertNotRegex(source(file), r"(?i)[a-z]:\\.*\.zmx")
        self.assertIn("LENSBENCH_EXE", source("opticbench/engine.py"))

    def test_aud31_version(self):
        self.assertEqual(__version__, json.loads(source("opticbench/version.json"))["version"])
        self.assertRegex(source("opticbench/engine.py"), r'"clientInfo": .*"version": __version__')
        workflow = source(".github/workflows/release.yml")
        self.assertIn("--verify-extract", workflow)
        self.assertIn("ref != tag", workflow)
        self.assertIn("raise SystemExit", workflow)

    def test_aud27_slice(self):
        block = source("web/app.js").split("const clearSlice =")[1].split("const renderRow =")[0]
        self.assertIn("Plotly.purge(gridDiv)", block)
        self.assertIn("Plotly.purge(cutDiv)", block)
        self.assertLess(block.index('clearSlice("正在加载'), block.index("await fetch"))
        self.assertIn("if (!resp.ok) throw", block)
        self.assertIn("request === sliceSeq", block)
        self.assertIn('if (current()) clearSlice("波动切片加载失败', block)

    def test_aud28_search(self):
        block = source("web/app.js").split("async function searchCatalog()")[1].split("function refreshVendorOptions")[0]
        self.assertIn("++_catalogSearchSeq", block)
        self.assertIn("if (!r.ok) throw", block)
        self.assertLess(block.index("seq !== _catalogSearchSeq"), block.index("items.forEach"))
        self.assertIn("if (seq === _catalogSearchSeq) wrap.textContent", block)

    def test_aud33_modal_accessibility(self):
        html, js = source("web/index.html"), source("web/app.js")
        for name in ("add", "harness", "fullscreenPlot", "convertPack", "metricRule", "lensbench", "update", "lensCode"):
            tag = re.search(f'<div id="{name}Modal"[^>]*>', html).group()
            for attribute in ('role="dialog"', 'aria-modal="true"', 'aria-label='):
                self.assertIn(attribute, tag)
            self.assertIn(name + "Modal:", js)
        self.assertRegex(html, r"/static/app\.js\?v=ui(?:[5-9]|[1-9]\d+)")
        for token in ("document.activeElement", "trigger?.focus()", "dialog[open]", 'event.key === "Escape"',
                      'event.key === "Tab"', "event.shiftKey", "controls(modal)[0]"):
            self.assertIn(token, js)
