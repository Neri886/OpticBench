import io
import os
import tempfile
import unittest
import zipfile
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx

from opticbench import web_catalog as web
from opticbench.catalog import CatalogDB
from opticbench.harness import builtin_plugins


URL = "https://raw.githubusercontent.com/example/lens.zmx"
FAKE = "198.18.0.222"
PUBLIC = "93.184.216.34"
THOR = "https://www.thorlabs.com/item/AX1210-A"
EDMUND = "https://www.edmundoptics.com/49-360"
SPA = (THOR, "text/html", "utf-8", b'<div id="app"></div>')
ZMX = b"""VERS 1900
MODE SEQ
UNIT MM
SURF 0
 DISZ INFINITY
SURF 1
 CURV 0.02
 DISZ 3
 GLAS N-BK7
 DIAM 6
SURF 2
 CURV 0
 DISZ 100
 DIAM 6
SURF 3
 CURV 0
"""


def dns(*addresses):
    return patch.object(web.socket, "getaddrinfo", return_value=[(0, 0, 0, "", (a, 443)) for a in addresses])


def archive(name, content):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(name, content)
    return buf.getvalue()


def blocked(status=403):
    req = httpx.Request("GET", EDMUND)
    return httpx.HTTPStatusError("blocked", request=req, response=httpx.Response(status, request=req))


class WebDownloadTests(unittest.TestCase):
    def test_free_search_cooldown_and_expiry(self):
        web._clear_search_cooldowns()
        self.addCleanup(web._clear_search_cooldowns)
        with ExitStack() as stack:
            clock = stack.enter_context(patch.object(web, "time"))
            clock.monotonic.return_value = 10
            providers = {
                name: stack.enter_context(patch.object(web, "_search_via_" + name, return_value=[]))
                for name in ("tavily", "serper", "brave", "searxng", "bing", "ddg", "github")
            }
            providers["bing"].side_effect = httpx.ReadTimeout("blocked")
            web.web_search_optics("CL20650")
            web.web_search_optics("CL20650")
            for name, fn in providers.items():
                self.assertEqual(fn.call_count, 1 if name in ("bing", "ddg") else 2, name)
            clock.monotonic.return_value = 131
            web.web_search_optics("CL20650")
            self.assertEqual(providers["bing"].call_count, 2)
            self.assertEqual(providers["ddg"].call_count, 2)

    def test_routing(self):
        for addresses, host in [([FAKE], "raw.githubusercontent.com"),
                                (["::ffff:" + FAKE], "raw.githubusercontent.com"),
                                ([PUBLIC], PUBLIC), ([FAKE, PUBLIC], PUBLIC)]:
            seen = []

            def handle(request):
                seen.append(request)
                return httpx.Response(200, content=ZMX)

            with dns(*addresses), httpx.Client(transport=httpx.MockTransport(handle)) as client:
                self.assertEqual(web._safe_stream_get(URL, max_bytes=4096, client=client)[3], ZMX)
            req = seen[0]
            self.assertEqual(req.url.host, host)
            self.assertEqual(req.headers["Host"], "raw.githubusercontent.com")
            if host == PUBLIC:
                self.assertEqual(req.extensions["sni_hostname"], "raw.githubusercontent.com")
            else:
                self.assertEqual(str(req.url), URL)

    def test_forbidden(self):
        for host in [FAKE, "[::ffff:198.18.0.222]", "localhost.", "x.local.", "x.internal", "x.localhost"]:
            with dns(FAKE), self.assertRaises(ValueError):
                web._resolve_and_validate_public_url(f"http://{host}/lens.zmx")
        for ip in ["127.0.0.1", "10.0.0.1", "::ffff:192.168.1.1", "100.64.0.1",
                   "169.254.1.1", "fc00::1", "ff02::1", "240.0.0.1"]:
            with dns(FAKE, ip), self.assertRaises(ValueError):
                web._resolve_and_validate_public_url(URL)

    def test_hint_only(self):
        with ExitStack() as stack:
            for provider in ("tavily", "serper", "brave", "searxng", "bing", "ddg", "github"):
                stack.enter_context(patch.object(web, "_search_via_" + provider, return_value=[]))
            result = web.web_search_optics("AC254-150-AB")
        self.assertTrue(result["ok"] and result["search_note"])
        self.assertEqual(result["provider"], "vendor_hint")
        self.assertFalse(any("edmund" in item["url"] for item in result["results"]))

    def test_parts(self):
        for part in ["AC254-150-AB", "LA1509-A", "AX1210-A"]:
            self.assertIsNone(web._EDMUND_PART_RE.search(part))
        self.assertEqual(web._EDMUND_PART_RE.findall("#49-360 Edmund 67-250"), ["49-360", "67-250"])

    def test_vendor_errors(self):
        for status in (403, 429, 503, 404, 500):
            with patch.object(web, "_safe_stream_get", side_effect=blocked(status)):
                page = web.web_fetch_page(EDMUND)
                result = web.download_and_import_lens(None, EDMUND)
            self.assertEqual(page["status_code"], status)
            self.assertFalse(result["ok"])
            self.assertEqual(result["manual_assist"]["vendor"], "Edmund Optics")
            if status in (403, 429, 503):
                self.assertTrue(page["ok"] and page["is_bot_blocked"])
                self.assertEqual(page["manual_assist"]["product_url"], EDMUND)
            else:
                self.assertFalse(page["ok"])
        with patch.object(web, "_safe_stream_get", side_effect=httpx.ConnectError("offline")):
            self.assertFalse(web.web_fetch_page(THOR)["ok"])
            self.assertTrue(web.download_and_import_lens(None, THOR)["manual_assist"])

    def test_challenge_does_not_follow_links(self):
        body = b'<html>Verify you are human<a href="/lens.zmx">download</a></html>'
        with patch.object(web, "_safe_stream_get", return_value=(THOR, "text/html", "utf-8", body)) as get:
            result = web.download_and_import_lens(None, THOR)
        self.assertTrue(result["is_bot_blocked"])
        self.assertEqual(get.call_count, 1)

    def test_spa(self):
        with patch.object(web, "_safe_stream_get", return_value=SPA):
            page = web.web_fetch_page(THOR)
            result = web.download_and_import_lens(None, THOR)
        self.assertTrue(page["is_js_shell"])
        self.assertFalse(result["ok"])
        for data in (page, result):
            self.assertIn("Code=Zemax", data["manual_assist"]["catalog_url"])

    def test_upload(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as connections:
            root = Path(tmp)

            class TestCatalog(CatalogDB):
                def _connect(self):
                    conn = super()._connect()
                    connections.callback(conn.close)
                    return conn

            db = TestCatalog(root / "test.sqlite")
            inner = archive("../lens.zmx", ZMX)
            nested = archive("THORLABS/inner.zip", inner)
            for name, raw in [("LA1509-A.zmx", ZMX), ("AX1210-A-Zemax(ZMX).zip", inner), ("bulk.zip", nested)]:
                data = db.ingest_catalog_upload(name, raw, root / "stage")
                self.assertEqual(data["total"], 1)
                self.assertEqual(data["files"][0]["vendor"], "THORLABS")
                self.assertTrue(db.get_by_vendor_part("THORLABS", Path(data["files"][0]["file"]).stem))
            self.assertFalse((root / "lens.zmx").exists())
            for bad in [archive("deep.zip", nested), archive("bomb.zmx", b"0" * (4 * 1024 * 1024 + 1))]:
                with self.assertRaises(ValueError):
                    db.ingest_catalog_upload("bad.zip", bad, root)

    def test_archive_limits_before_import(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive_file:
            archive_file.writestr("first.zmx", ZMX)
            for i in range(2000):
                archive_file.writestr(f"{i}.zmx", ZMX)
        with tempfile.TemporaryDirectory() as tmp:
            db = Mock()
            with self.assertRaisesRegex(ValueError, "2000"):
                CatalogDB.ingest_catalog_upload(db, "bulk.zip", buf.getvalue(), Path(tmp))
            db.ingest_zmx_bytes.assert_not_called()

    def test_plugin(self):
        kernel, ctx = Mock(), Mock()
        handlers = {}
        ctx.register_tool.side_effect = lambda **kw: handlers.update({kw["name"]: kw["handler"]})
        kernel.register_plugin.side_effect = lambda meta, mount, **kw: mount(ctx) if meta.id == "web-catalog-plugin" else None
        with tempfile.TemporaryDirectory() as tmp:
            builtin_plugins.mount_builtin_plugins(kernel, Path(tmp))
            run = SimpleNamespace(ui_sync={})
            with patch.object(web, "_safe_stream_get", return_value=SPA):
                for _ in range(2):
                    handlers["web_fetch_page"]({"url": THOR}, run)
            with patch.object(web, "_safe_stream_get", side_effect=blocked()):
                for i in range(4):
                    handlers["download_and_import_lens"]({"url": EDMUND + str(i)}, run)
            self.assertEqual([e["product_url"] for e in run.ui_sync["manual_download_assist"]],
                             [THOR, EDMUND + "0", EDMUND + "1"])
            with patch.object(builtin_plugins, "download_and_import_lens", return_value={"ok": True}):
                handlers["download_and_import_lens"]({"url": URL}, run)
            self.assertTrue(run.ui_sync["catalog_updated"])

    @patch.dict(web._TREE_CACHE, clear=True)
    def test_github(self):
        tree = {"tree": [{"path": "models/354710-C lens.ZMX"}, {"path": "other.zmx"}]}
        with patch.dict(os.environ, GITHUB_TOKEN=""), patch.object(httpx.Client, "get", return_value=httpx.Response(200, json=tree)) as get:
            for _ in range(2):
                hits = web._search_via_github("354710-C zmx", 3)
                self.assertEqual(len(hits), 2)
                self.assertTrue(hits[0]["url"].endswith("/models/354710-C%20lens.ZMX"))
            self.assertEqual(get.call_count, 2)
        code = {"items": [{"html_url": "https://github.com/o/r/blob/main/a.zmf"}]}
        with patch.dict(os.environ, GITHUB_TOKEN="test"), patch.object(httpx.Client, "get", return_value=httpx.Response(200, json=code)):
            hit = web._search_via_github("a", 1)[0]
            self.assertTrue(hit["is_direct_model"])
            self.assertEqual(hit["url"], "https://raw.githubusercontent.com/o/r/main/a.zmf")


if __name__ == "__main__":
    unittest.main()
