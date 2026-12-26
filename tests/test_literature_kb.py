"""Tests for academic literature search, PDF/DOI fetching, spooling, KB ingestion, and API routes."""

from __future__ import annotations

import json
import tempfile
import subprocess
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
from opticbench import web_catalog
from opticbench.harness.compaction import ToolSpool
from opticbench.harness.loop import AgentLoop
from opticbench.models import AiChatRequest

from fastapi.testclient import TestClient

from opticbench import literature
from opticbench.ai_tools import AgentRunContext, AgentServices
from opticbench.harness.builtin_plugins import mount_builtin_plugins
from opticbench.harness.kernel import HarnessKernel
from opticbench.harness.skills import SkillManager
from opticbench.knowledge import KnowledgeStore
from opticbench.models import BenchSpec
from opticbench.projects import ProjectStore


def _make_minimal_pdf(text: str) -> bytes:
    """Construct a valid minimal PDF containing literal text extractable by builtin fallback & pypdf."""
    safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 720 Td ({safe}) Tj ET".encode("latin-1")
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R >>\nendobj\n",
        b"4 0 obj\n<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n" + stream + b"\nendstream\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))
    return bytes(out)


class TestLiteratureModule(unittest.TestCase):
    def test_conflicting_ids_duplicate_sources_and_malformed_records(self):
        data = {"results": [{"title": "bad", "cited_by_count": "oops"},
                            {"title": "same", "doi": "10.1234/a"},
                            {"title": "same", "doi": "10.1234/b"}]}
        with patch.object(literature, "_http_get_json", return_value=data) as get:
            result = literature.search_literature("same", sources=["openalex"] * 100)
        self.assertEqual(get.call_count, 1)
        self.assertEqual({p["doi"] for p in result["results"]}, {"10.1234/a", "10.1234/b"})
        papers = [dict(title="same", arxiv_id=aid) for aid in ("2401.12345", "2401.12346")]
        with patch.object(literature, "_search_arxiv", return_value=papers):
            self.assertEqual(len(literature.search_literature("same", sources=["arxiv"])["results"]), 2)

    def test_all_providers_failed(self):
        with patch.object(literature, "_http_get_bytes", side_effect=ValueError("unavailable")):
            res = literature.search_literature("optics")
        self.assertFalse(res["ok"])
        self.assertEqual(len(res["provider_errors"]), 3)

    def test_identifiers_and_exact_arxiv(self):
        self.assertEqual(literature._normalize_doi("doi:10.1234/ABC(1)"), "10.1234/abc(1)")
        self.assertFalse(literature._normalize_doi("prefix 10.1234/foo"))
        for query, aid in [("2401.12345", "2401.12345v2"), ("arXiv:2401.12345v2", "2401.12345v2"),
                           ("hep-th/9901001", "hep-th/9901001"), ("https://arxiv.org/pdf/2401.12345v2.pdf", "2401.12345v2")]:
            xml = f'<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>https://arxiv.org/abs/{aid}</id><title>T</title></entry></feed>'
            with patch.object(literature, "_http_get_bytes", return_value=("", "application/atom+xml", "utf8", xml.encode())) as get:
                self.assertEqual(literature.search_literature(query)["results"][0]["arxiv_id"], aid)
                self.assertIn("id_list=" + literature._normalize_arxiv_id(query), get.call_args.args[0])
                self.assertFalse(literature.search_literature("2401.12345v3")["ok"])

    def test_bounded_markup_math_and_mime(self):
        math = "0 < x < 1 and y > 2"
        self.assertEqual(literature._clean_text("<p>" + math + "</p>"), math)
        self.assertLessEqual(len(literature._reconstruct_openalex_abstract({"x"*20000: list(range(5000))})), 2200)
        for xml in (b"<!DOCTYPE a><a/>", b'<!ENTITY x "x"><a/>', b"<p>"*65 + b"</p>"*65):
            with self.assertRaises(ValueError):
                literature._xml(xml, "application/xml", "utf8")
        xml = b"<article><p>outer <p>inner</p></p></article>"
        with patch.object(literature, "_http_get_bytes", return_value=("", "application/xml", "utf8", xml)):
            self.assertEqual(literature._fetch_europepmc_fulltext("PMC1"), "outer inner")
        for ct, raw in [("application/octet-stream", b"MZ" * 500), ("text/html", b"Login to access " * 50),
                        ("text/html", b"x" * (2097152 + 1)), ("application/pdf", b"<html>")]:
            with patch.object(literature, "_http_get_bytes", return_value=("", ct, "utf8", raw)):
                self.assertFalse(literature.fetch_literature("https://example.org/doc")["ok"])

    def test_tun_redirect_and_encoding(self):
        def handler(req):
            self.assertEqual(req.url.host, "api.openalex.org")
            self.assertEqual(req.headers["accept-encoding"], "identity")
            if req.url.path == "/redirect":
                return httpx.Response(302, headers={"location": "http://127.0.0.1/"})
            if req.url.path == "/compressed":
                return httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=httpx.ByteStream(b"x"))
            return httpx.Response(200, content=b"ok")

        with patch.object(web_catalog.socket, "getaddrinfo", return_value=[(0, 0, 0, "", ("198.19.1.2", 443))]), \
                httpx.Client(transport=httpx.MockTransport(handler)) as client:
            url = "https://api.openalex.org/"
            self.assertEqual(web_catalog._safe_stream_get(url, max_bytes=10, client=client)[3], b"ok")
            for target in (url+"redirect", url+"compressed", "https://198.19.1.2/"):
                with self.assertRaises(ValueError):
                    web_catalog._safe_stream_get(target, max_bytes=10, client=client)

    def test_pdf_fallback_page_limit_and_incremental_extraction(self):
        raw = b"stream\n(first) Tj\nendstream\nstream\n(second) Tj\nendstream"
        self.assertEqual(web_catalog._extract_pdf_text_fallback(raw, max_pages=1), "first")
        reader = Mock()
        pages = reader.PdfReader.return_value.pages = [Mock(), Mock()]
        pages[0].extract_text.return_value = "123456"
        with patch.dict("sys.modules", {"pypdf": reader}):
            text, _, stats = web_catalog._pdf_worker(b"/Page", 4, 2)
        pages[1].extract_text.assert_not_called()
        self.assertEqual(text, "1234")
        self.assertEqual(stats, dict(extraction_truncated=True, pages_extracted=1, total_pages=2))

    def test_pdf_cumulative_budget_and_worker_timeout(self):
        class Decoder:
            eof = True

            def decompress(self, body, limit):
                budgets.append(limit)
                return b" " * min(limit, 5 * 1024 * 1024)

        budgets = []
        with patch.object(web_catalog.zlib, "decompressobj", Decoder):
            web_catalog._extract_pdf_text_fallback(b"stream\nx\nendstream\n" * 3)
        self.assertEqual(budgets, [8 * 1024 * 1024, 3 * 1024 * 1024])
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("worker", 8)):
            with self.assertRaisesRegex(ValueError, "超时"):
                web_catalog._extract_pdf_text(b"%PDF-1.4")

    def test_network_deadline(self):
        client = Mock()
        with self.assertRaises(httpx.TimeoutException):
            web_catalog._safe_stream_get("https://example.org", max_bytes=1, timeout_s=0, client=client)
        client.send.assert_not_called()

    def test_spool_retention_and_folding(self):
        with tempfile.TemporaryDirectory() as td:
            spool = ToolSpool(td, max_files=2)
            oldest = spool.save("a")
            spool.save("b")
            sid = spool.save("c")
            msg = {"content": json.dumps({"spool_id": sid, "content_preview": "c"*500})}
            spool.fold(msg)
            self.assertEqual(json.loads(msg["content"])["spool_id"], sid)
            self.assertEqual(len(list(Path(td).glob("*.json"))), 2)
            self.assertFalse((Path(td)/(oldest + ".json")).exists())

    def test_openalex_abstract_reconstruction_and_dedup_search(self):
        oa_payload = {
            "results": [
                {
                    "display_name": "High quality quasi-Bessel beam generated by round-tip axicon",
                    "doi": "https://doi.org/10.1364/OE.16.017014",
                    "publication_year": 2008,
                    "cited_by_count": 320,
                    "authorships": [{"author": {"display_name": "O. Brzobohaty"}}],
                    "primary_location": {"source": {"display_name": "Optics Express"}},
                    "best_oa_location": {
                        "pdf_url": "https://example.org/brzobohaty2008.pdf",
                        "landing_page_url": "https://doi.org/10.1364/OE.16.017014",
                    },
                    "open_access": {"is_oa": True},
                    "abstract_inverted_index": {
                        "Round-tip": [0],
                        "axicons": [1],
                        "introduce": [2],
                        "axial": [3],
                        "oscillations.": [4],
                    },
                    "concepts": [{"display_name": "Bessel beam"}, {"display_name": "Axicon"}],
                }
            ]
        }
        arxiv_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
          <entry>
            <id>http://arxiv.org/abs/2401.12345v1</id>
            <published>2024-01-22T00:00:00Z</published>
            <title>Sidelobe suppression in Bessel light-sheet microscopy</title>
            <summary>Annular spatial filtering suppresses sidelobes in 4f relays.</summary>
            <author><name>A. Researcher</name></author>
            <category term="physics.optics" />
          </entry>
        </feed>"""
        epmc_payload = {
            "resultList": {
                "result": [
                    {
                        "title": "High quality quasi-Bessel beam generated by round-tip axicon",
                        "doi": "10.1364/OE.16.017014",
                        "pubYear": "2008",
                        "authorString": "Brzobohaty O, Cizmar T.",
                        "journalTitle": "Optics Express",
                        "pmcid": "PMC999999",
                        "citedByCount": 310,
                        "isOpenAccess": "Y",
                        "abstractText": "Round-tip axicons introduce axial oscillations and low spatial frequency components.",
                    }
                ]
            }
        }

        def fake_get(url: str, *, max_bytes: int = 0, timeout_s: float = 15.0):
            if "api.openalex.org" in url:
                return url, "application/json", "utf-8", json.dumps(oa_payload).encode("utf-8")
            if "export.arxiv.org" in url:
                return url, "application/atom+xml", "utf-8", arxiv_xml
            if "europepmc" in url:
                return url, "application/json", "utf-8", json.dumps(epmc_payload).encode("utf-8")
            raise AssertionError(f"unexpected URL: {url}")

        with patch.object(literature, "_http_get_bytes", side_effect=fake_get):
            res = literature.search_literature("round-tip axicon Bessel", max_results=6)
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["results"]), 2)
        first = res["results"][0]
        self.assertEqual(first["doi"], "10.1364/oe.16.017014")
        # Merged from OpenAlex + Europe PMC: keeps longer abstract, pmcid, pdf_url, max citations
        self.assertEqual(first["pmcid"], "PMC999999")
        self.assertEqual(first["pdf_url"], "https://example.org/brzobohaty2008.pdf")
        self.assertEqual(first["citation_count"], 320)
        self.assertIn("low spatial frequency", first["abstract"])

    def test_fetch_literature_spools_long_text_and_reads_attachment_pdf(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            projects = ProjectStore(root)
            pid = projects.get_active_project_id()

            # 1. Local PDF attachment fetch
            pdf_bytes = _make_minimal_pdf("Axicon Bessel beam sidelobe analysis formula k_r = k sin theta")
            att = projects.attachments.upload(pid, "bessel_note.pdf", pdf_bytes)
            res_att = literature.fetch_literature(attachment_id=att["id"], project_store=projects, project_id=pid)
            self.assertTrue(res_att["ok"])
            self.assertTrue(res_att["has_full_text"])
            self.assertIn("Axicon Bessel beam", res_att["content_preview"])

            # 2. Long DOI full text via Europe PMC XML -> spooled automatically
            long_para = "Bessel beam sidelobe suppression via annular spatial filter. " * 250
            xml_body = (
                f"<article><body><sec><title>1. Introduction</title><p>{long_para}</p></sec></body></article>"
            ).encode("utf-8")
            epmc_hit = {
                "resultList": {
                    "result": [{
                        "title": "Long Open Access Optics Paper",
                        "doi": "10.1364/OE.99.000001",
                        "pubYear": "2025",
                        "authorString": "L. Optics",
                        "journalTitle": "Optics Express",
                        "pmcid": "PMC123456",
                        "isOpenAccess": "Y",
                        "abstractText": "Short abstract.",
                    }]
                }
            }

            def fake_get(url: str, *, max_bytes: int = 0, timeout_s: float = 15.0):
                if "fullTextXML" in url:
                    return url, "application/xml", "utf-8", xml_body
                if "europepmc" in url:
                    return url, "application/json", "utf-8", json.dumps(epmc_hit).encode("utf-8")
                raise RuntimeError("not found")

            with patch.object(literature, "_http_get_bytes", side_effect=fake_get):
                res_doi = literature.fetch_literature(
                    "10.1364/OE.99.000001",
                    project_store=projects,
                    project_id=pid,
                    max_chars=2000,
                )
            self.assertTrue(res_doi["ok"])
            self.assertTrue(res_doi["truncated"])
            self.assertTrue(res_doi["preview_truncated"])
            self.assertFalse(res_doi["extraction_truncated"])
            self.assertTrue(res_doi["spool_id"])
            spooled = projects.spool(pid).read(res_doi["spool_id"], offset=2000, limit=500)
            self.assertIn("annular spatial filter", spooled["content"])

    def test_fetch_literature_paywall_and_ssrf_guard(self):
        # SSRF guard blocks loopback URL
        res_ssrf = literature.fetch_literature("http://127.0.0.1:8080/secret.pdf")
        self.assertFalse(res_ssrf["ok"])
        self.assertIn("安全策略", res_ssrf["error"])

        # Paywalled DOI returns metadata + honest access_note without fabricating full text
        cr_payload = {
            "message": {
                "title": ["Paywalled Bessel Paper"],
                "author": [{"given": "Jane", "family": "Doe"}],
                "issued": {"date-parts": [[2023]]},
                "container-title": ["Applied Optics"],
                "abstract": "<p>Measured sidelobe ratio is 16.2%.</p>",
                "is-referenced-by-count": 42,
            }
        }

        def fake_get(url: str, *, max_bytes: int = 0, timeout_s: float = 15.0):
            if "api.crossref.org" in url:
                return url, "application/json", "utf-8", json.dumps(cr_payload).encode("utf-8")
            raise RuntimeError("404")

        with patch.object(literature, "_http_get_bytes", side_effect=fake_get):
            res = literature.fetch_literature("10.1364/AO.62.000123")
        self.assertTrue(res["ok"])
        self.assertFalse(res["has_full_text"])
        self.assertIn("付费墙", res["access_note"])
        self.assertEqual(res["paper"]["title"], "Paywalled Bessel Paper")
        self.assertIn("16.2%", res["paper"]["abstract"])

    def test_knowledge_store_pdf_import_and_idempotent_literature_ingest(self):
        with tempfile.TemporaryDirectory() as td:
            kb = KnowledgeStore(Path(td) / "kb.sqlite")
            pdf_bytes = _make_minimal_pdf("Measured axicon tip radius a = 0.25 mm for fused silica.")
            entry = kb.import_file("axicon_paper.pdf", pdf_bytes)
            self.assertEqual(entry["category"], "literature")
            self.assertIn("literature", entry["tags"])
            self.assertIn("pdf", entry["tags"])
            self.assertIn("0.25 mm", entry["content"])
            with patch.object(web_catalog, "_extract_pdf_text", return_value=("other", "stub")):
                other = kb.import_file("axicon_paper.pdf", _make_minimal_pdf("other"))
            self.assertNotEqual(entry["id"], other["id"])
            self.assertRegex(other["key"], r"^lit:pdf:[a-f0-9]{16}$")

            with self.assertRaises(ValueError):
                kb.import_file("fake.pdf", b"not a real pdf header")
            with self.assertRaises(ValueError):
                kb.import_file("bad.exe", b"MZ...")

            paper = {
                "title": "Round-Tip Axicon Theory",
                "authors": ["O. Brzobohaty"],
                "year": 2008,
                "venue": "Optics Express",
                "doi": "10.1364/oe.16.017014",
                "abstract": "Analytical derivation of axial oscillations.",
                "keywords": ["Axicon", "Bessel Beam"],
            }
            r1 = literature.ingest_literature_to_kb(kb, paper=paper, notes="Key formula: dz = 2*lam/theta^2", fetch_full_text=False)
            kb.update(r1["entry"]["id"], pinned=True, content="curated oscillations")
            r2 = literature.ingest_literature_to_kb(kb, paper=paper, notes="Updated note", fetch_full_text=False)
            self.assertEqual(r1["entry"]["id"], r2["entry"]["id"])
            self.assertEqual(r2["entry"]["key"], "lit:doi:10.1364/oe.16.017014")
            self.assertTrue(r2["entry"]["pinned"])
            self.assertEqual(r2["entry"]["content"], "curated oscillations")
            hits = kb.search("oscillations", category="literature")
            self.assertEqual(len(hits), 1)


class TestLiteraturePluginSkillAndRoutes(unittest.TestCase):
    def test_plugin_tools_ui_sync_and_skill_discovery(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            projects = ProjectStore(root / "data")
            services = AgentServices(
                catalog=Mock(search=Mock(return_value=[])),
                registry=None,
                sim_service=None,
                chromatic_service=None,
                zemax_service=Mock(enabled=False),
                jobs_root=root / "jobs",
                project_store=projects,
            )
            kernel = HarnessKernel(services=services)
            mount_builtin_plugins(kernel, root / "data")

            self.assertIsNotNone(kernel.get_tool("search_literature"))
            self.assertIsNotNone(kernel.get_tool("fetch_literature"))
            self.assertTrue(kernel.get_tool("search_literature").read_only)
            self.assertTrue(kernel.get_tool("fetch_literature").read_only)

            ctx = AgentRunContext(spec=BenchSpec(), services=services, project_id=projects.get_active_project_id())
            save_tool = kernel.get_tool("kb_save")
            res = save_tool.handler(
                {"title": "文献笔记：圆顶轴锥镜", "content": "dz = 2*lam/theta^2", "category": "literature", "tags": ["axicon"]},
                ctx,
            )
            self.assertTrue(res["ok"])
            self.assertIn("knowledge_updated", ctx.ui_sync)
            self.assertEqual(ctx.ui_sync["knowledge_updated"]["scope"], "project")

            adapter = Mock(spec=["chat_completion"])
            calls = [{"id": str(i), "type": "function", "function": {"name": "kb_save", "arguments":
                      json.dumps(dict(title=scope, content="ok", scope=scope))}}
                     for i, scope in enumerate(("global", "project"))]
            adapter.chat_completion.side_effect = [
                {"choices": [{"message": {"content": "", "tool_calls": calls}}]},
                {"choices": [{"message": {"content": "done"}}]}]
            req = AiChatRequest(message="save", project_id=ctx.project_id, model="stub", spec=BenchSpec(),
                                api_base="http://localhost:1234")
            out = AgentLoop(kernel, adapter).run_turn(req)
            self.assertCountEqual([e["scope"] for e in out["ui_sync"]["knowledge_updated"]["events"]],
                                  ["global", "project"])

            skills_dir = Path(__file__).resolve().parents[1] / "skills"
            mgr = SkillManager(skills_dir, root / "skills_state.json")
            sk = mgr.get_skill("literature-research")
            self.assertIsNotNone(sk)
            matched = mgr.match_skills("帮我查文献调研圆顶轴锥镜扩充知识库")
            self.assertTrue(any(m.name == "literature-research" for m in matched))

    def test_server_literature_routes(self):
        import opticbench.server as srv

        with tempfile.TemporaryDirectory() as td:
            tmp_projects = ProjectStore(Path(td))
            pid = tmp_projects.get_active_project_id()
            headers = {"X-OpticBench-Token": srv.SESSION_TOKEN}
            fake_search_res = {
                "ok": True,
                "query": "bessel axicon",
                "sources_queried": ["openalex"],
                "warnings": [],
                "total_found": 1,
                "results": [{
                    "title": "Bessel Beam Study",
                    "authors": ["A. Author"],
                    "year": 2024,
                    "venue": "Optics Express",
                    "doi": "10.1364/oe.32.000001",
                    "abstract": "Study of 4f Bessel relay.",
                    "open_access": False,
                    "pdf_url": None,
                    "landing_url": "https://doi.org/10.1364/oe.32.000001",
                    "keywords": ["Bessel"],
                    "source": "openalex",
                }],
            }

            with patch.object(srv, "project_store", tmp_projects), \
                 patch.object(srv, "search_literature", return_value=fake_search_res):
                client = TestClient(srv.app)
                for route in ("/api/literature/search", f"/api/projects/{pid}/knowledge/import-literature",
                              "/api/knowledge/global/import-literature"):
                    for bad in ({}, {"X-OpticBench-Token": "wrong"}, {**headers, "Origin": "https://example.org"}):
                        self.assertEqual(client.post(route, json={}, headers=bad).status_code, 403)
                for invalid in ({"identifier": "file:///bad"}, {"paper": {"doi": "10.1234/a"}, "identifier": "10.1234/b"}):
                    self.assertEqual(client.post("/api/knowledge/global/import-literature",
                                                 json=invalid, headers=headers).status_code, 422)
                for paper in ({}, {"title": " "}, {"title": "x", "authors": [{}]}, {"doi": "invalid"},
                              {"title": "x", "pdf_url": "file:///bad"}, {"arxiv_id": "no"}):
                    self.assertEqual(client.post("/api/knowledge/global/import-literature",
                                                 json={"paper": paper}, headers=headers).status_code, 422)
                r_search = client.post("/api/literature/search", json={"query": "bessel axicon"}, headers=headers)
                self.assertEqual(r_search.status_code, 200)
                self.assertEqual(len(r_search.json()["results"]), 1)

                r_imp_lit = client.post(
                    f"/api/projects/{pid}/knowledge/import-literature",
                    json={"paper": fake_search_res["results"][0], "fetch_full_text": False},
                    headers=headers,
                )
                self.assertEqual(r_imp_lit.status_code, 200)
                self.assertEqual(r_imp_lit.json()["entry"]["category"], "literature")

                pdf_bytes = _make_minimal_pdf("Optical light-sheet microscopy Bessel beam reference")
                r_pdf = client.post(
                    f"/api/projects/{pid}/knowledge/import",
                    files={"file": ("lightsheet_ref.pdf", pdf_bytes, "application/pdf")},
                    headers=headers,
                )
                self.assertEqual(r_pdf.status_code, 200)
                self.assertEqual(r_pdf.json()["entry"]["category"], "literature")
                self.assertIn("light-sheet microscopy", r_pdf.json()["entry"]["content"])


if __name__ == "__main__":
    unittest.main()
