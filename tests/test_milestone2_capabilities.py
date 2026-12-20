"""Offline Milestone 2 integration and isolation checks."""
import json
import sys
import tempfile
import time
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
from fastapi.testclient import TestClient

from opticbench import server
from opticbench.ai_tools import AgentRunContext
from opticbench.attachments import INLINE_BYTES, MAX_BYTES
from opticbench.harness.builtin_plugins import mount_builtin_plugins
from opticbench.harness.kernel import HarnessKernel
from opticbench.harness.loop import AgentLoop
from opticbench.harness.mcp_client import McpClientManager
from opticbench.harness.sandbox import run_python_sandbox
from opticbench.harness.session import SessionStore
from opticbench.models import AiChatRequest, BenchSpec
from opticbench.projects import ProjectStore

PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 60000


class ProjectTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.projects = ProjectStore(self.root / "projects")
        self.store = self.projects.attachments
        self.pid = self.projects.get_active_project_id()
        services = SimpleNamespace(project_store=self.projects, zemax_service=SimpleNamespace(enabled=False))
        self.kernel = HarnessKernel(services, session_store=SessionStore(self.root / "sessions"))
        mount_builtin_plugins(self.kernel, self.root)
        self.ctx = AgentRunContext(BenchSpec(), services, project_id=self.pid)

    def upload(self, name, data):
        return self.store.upload(self.pid, name, data)

    def test_previews_and_project_boundary(self):
        rows = "a,b\n" + "".join(f"{i},x\n" for i in range(35))
        item = self.upload("test.csv", rows.encode())
        self.assertIn("rows: 35", item["preview_text"])
        self.assertIn("header: a | b", item["preview_text"])
        self.assertIn("29 | x", item["preview_text"])
        self.assertNotIn("30 | x", item["preview_text"])
        self.assertIn("a | b", self.upload("x.tsv", b"a\tb")["preview_text"])
        self.assertEqual(self.upload("x.txt", b"caf\xe9")["preview_text"], "café")
        self.assertEqual(self.upload("x.zmx", b"SURF 1")["kind"], "zmx")
        pdf = b"%PDF-1.4\nstream\n" + zlib.compress(b"BT (Optical PDF) Tj ET") + b"\nendstream"
        self.assertIn("Optical PDF", self.upload("lens.pdf", pdf)["preview_text"])
        self.assertEqual(self.store.list(self.pid)[0], item)
        self.assertEqual(self.store.content(self.pid, item["id"])[1], rows.encode())
        other = self.projects.create_project("other")["id"]
        with self.assertRaises(KeyError):
            self.store.content(other, item["id"])
        self.store.delete(self.pid, item["id"])
        with self.assertRaises(KeyError):
            self.store.get(self.pid, item["id"])

    def test_validation_and_limits(self):
        for name in ("../x.txt", "a\\b.csv", "x.exe", "x:ads.md", "x.png", "x.jpg", "x.webp", "x.gif"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.upload(name, b"not an image")
        with self.assertRaises(ValueError):
            self.store.get(self.pid, "../index.json")
        with self.assertRaises(ValueError):
            self.store.list("..")
        with self.assertRaises(ValueError):
            self.upload("x.txt", b"x" * (MAX_BYTES + 1))
        item = self.upload("x.gif", b"GIF89a" + b"x" * INLINE_BYTES)
        with self.assertRaises(ValueError):
            self.store.to_image_data_url(self.pid, item["id"])
        with patch.object(self.store, "list", return_value=[item] * 60), self.assertRaises(ValueError):
            self.upload("x.json", b"{}")

    def test_attachment_endpoints(self):
        with patch.object(server, "project_store", self.projects):
            client = TestClient(server.app)
            path = "/api/projects/" + self.pid + "/attachments"
            self.assertEqual(client.get(path).status_code, 403)
            client.headers["X-OpticBench-Token"] = server.SESSION_TOKEN
            for name, data, mode in [("透镜.png", PNG, "inline"), ("a.md", b"<script>", "attachment")]:
                item = client.post(path, files={"file": (name, data)}).json()["attachment"]
                self.assertEqual(client.get(path).json()["attachments"], [item])
                url = path + "/" + item["id"]
                res = client.get(url + "/content")
                self.assertEqual(res.content, data)
                self.assertTrue(res.headers["content-disposition"].startswith(mode))
                self.assertEqual(res.headers["x-content-type-options"], "nosniff")
                self.assertTrue(res.headers["content-type"].startswith(item["media_type"]))
                self.assertTrue(client.delete(url).json()["ok"])
                self.assertEqual(client.get(url + "/content").status_code, 404)
            self.assertEqual(client.post(path, files={"file": ("a.png", b"bad")}).status_code, 400)

    def test_multimodal_retry_and_compact_history(self):
        img = self.upload("a.png", PNG)
        txt = self.upload("a.txt", b"focal 100")
        req = AiChatRequest(message="measure", spec=BenchSpec(), model="stub",
                            api_base="http://localhost:8000/v1", attachment_ids=[img["id"], txt["id"]])
        adapter = Mock()
        bad = httpx.Response(400, text="image_url not supported", request=httpx.Request("POST", req.api_base))
        adapter.chat_completion.side_effect = [
            httpx.HTTPStatusError("bad", request=bad.request, response=bad),
            {"choices": [{"message": {"content": "text reply"}}]}]
        out = AgentLoop(self.kernel, adapter).run_turn(req)
        self.assertIn("不支持图片", out["reply"])
        self.assertIn("text reply", out["reply"])
        first, retry = [c.kwargs["messages"][-1] for c in adapter.chat_completion.call_args_list]
        self.assertEqual(first["role"], "user")
        block, image = first["content"]
        self.assertIn("focal 100", block["text"])
        self.assertIn(txt["id"], block["text"])
        self.assertTrue(image["image_url"]["url"].startswith("data:image/png;base64,"))
        self.assertIsInstance(retry["content"], str)
        self.assertIn("a.png", retry["content"])
        self.assertNotIn("base64", retry["content"])
        transcript = self.projects.get_chat_transcript(self.pid)["chat_messages"]
        self.assertEqual(transcript[0]["attachments"][0]["id"], img["id"])
        for path in (self.projects.root / self.pid / "session.jsonl",
                     self.root / "sessions" / (out["session_id"] + ".jsonl")):
            log = path.read_text("utf8")
            self.assertNotIn("base64", log)
            self.assertNotIn("focal 100", log)
            self.assertLess(len(log), 5000)
            self.assertEqual(set(json.loads(log.splitlines()[0])["data"]["attachments"][0]),
                             {"id", "name", "kind", "media_type", "size_bytes"})

    def test_stream_retry_uses_text_once_and_preserves_attachment_references(self):
        aid = self.upload("plot.png", PNG)["id"]
        req = AiChatRequest(message="look", spec=BenchSpec(), model="stub",
                            api_base="http://localhost:8000/v1", attachment_ids=[aid])
        sent, events = [], []

        def respond(request):
            body = json.loads(request.content)
            sent.append(body)
            if len(sent) == 1:
                return httpx.Response(400, json={"error": {"message": "content must be a string"}})
            return httpx.Response(200, json={"choices": [{"message": {"content": "done"}}]})

        real = httpx.Client
        with patch("httpx.Client", side_effect=lambda **kw: real(transport=httpx.MockTransport(respond), **kw)):
            loop = AgentLoop(self.kernel)
            out = loop.run_turn(req, on_event=lambda kind, payload: events.append(kind))
            self.assertIn("不支持图片", out["reply"])
            self.assertIn("tool_progress", events)
            self.assertEqual(len(sent), 2)
            self.assertTrue(all(body["stream"] for body in sent))
            self.assertIsInstance(sent[0]["messages"][-1]["content"], list)
            self.assertIsInstance(sent[1]["messages"][-1]["content"], str)
            loop.run_turn(req.model_copy(update={"message": "more", "attachment_ids": []}))
            self.assertIn(aid, sent[-1]["messages"][1]["content"])
            self.assertNotIn("data:image", str(sent[-1]))

    def test_readonly_bench_and_csv(self):
        spec = {"lens": [{"value": 1}]}
        out = run_python_sandbox("BENCH_SPEC['lens'][0]['value']=5", spec)
        self.assertFalse(out["ok"])
        self.assertEqual(spec["lens"][0]["value"], 1)
        self.assertFalse(run_python_sandbox("import numpy as np; np.loadtxt('test.csv')")["ok"])
        aid = self.upload("fit.csv", b"x,y\n1,2\n2,4\n3,6")["id"]
        code = f"""import numpy as np, io
x,y = np.loadtxt(io.StringIO(read_attachment_text('{aid}')),delimiter=',',skiprows=1).T
RESULT = np.polyfit(x,y,1)"""
        out = self.kernel.execute_tool("run_python_calc", dict(code=code, attachment_ids=[aid]), self.ctx)
        self.assertTrue(out["ok"], out)
        self.assertAlmostEqual(out["result"][0], 2)

    def test_scoped_calculation_and_spool(self):
        aid = self.upload("data.txt", b"123")["id"]
        spool = json.loads(self.projects.spool(self.pid).preview("abc" * 2000))["spool_id"]
        args = {"attachment_id": aid, "offset": 1, "limit": 1}
        self.assertEqual(self.kernel.execute_tool("read_attachment", args, self.ctx)["content"], "2")
        code = f"""import math, numpy as np
print('test')
x = int(read_attachment_text('{aid}'))
RESULT = [np.array([x, math.sqrt(9)]), np.int64(4), len(BENCH_SPEC['elements']),
          read_spool_text('{spool}')[:3]]"""
        params = dict(code=code, attachment_ids=[aid], spool_ids=[spool])
        out = self.kernel.execute_tool("run_python_calc", params, self.ctx)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["stdout"], "test\n")
        self.assertEqual(out["result"], [[123, 3], 4, len(self.ctx.spec.elements), "abc"])
        self.ctx.project_id = self.projects.create_project("other")["id"]
        self.assertFalse(self.kernel.execute_tool("run_python_calc", params, self.ctx)["ok"])
        self.assertFalse(self.kernel.execute_tool("read_attachment", args, self.ctx)["ok"])
        self.assertFalse(self.kernel.execute_tool("run_python_calc", dict(params, attachment_ids=[]), self.ctx)["ok"])

    def test_ast_before_launch(self):
        with patch("subprocess.run") as launch:
            for code in ("import os", "from subprocess import run", "import sys", "open('x')",
                         "eval('2')", "exec('x=2')", "().__class__.__subclasses__()", "import numpy.ctypeslib",
                         "getattr(1,'x')", "import io; io.open('x')", "from math import __dict__"):
                with self.subTest(code=code):
                    out = run_python_sandbox(code)
                    self.assertFalse(out["ok"])
                    self.assertIn("Forbidden", out["stderr"])
            launch.assert_not_called()

    def test_timeout_and_output_caps(self):
        start = time.monotonic()
        out = run_python_sandbox("while True: pass", timeout_s=0)
        self.assertIn("timeout", out["stderr"])
        self.assertLess(time.monotonic() - start, 5)
        out = run_python_sandbox("print('测'*50000); RESULT = 'x'*50000")
        self.assertLessEqual(len(out["stdout"].encode()), 32768)
        self.assertFalse(out["ok"])
        self.assertIn("RESULT", out["stderr"])


MOCK_STDIO = """
import json, sys
ready = False
for line in sys.stdin:
    msg = json.loads(line)
    assert msg['jsonrpc'] == '2.0'
    method = msg['method']
    if method == 'initialize':
        assert msg['params']['protocolVersion'] == '2024-11-05'
        result = {'protocolVersion':'2024-11-05','capabilities':{'tools':{}}}
    elif method == 'notifications/initialized':
        assert 'id' not in msg
        ready = True
        continue
    elif method == 'tools/list':
        assert ready
        result = {'tools':[{'name':'demo.echo', 'inputSchema':{'type':'object','required':['text']}}]}
    else:
        assert method == 'tools/call' and msg['params']['name'] == 'demo.echo'
        result = {'content':[{'type':'text','text':msg['params']['arguments']['text']}]}
    print(json.dumps(dict(jsonrpc='2.0',id=msg['id'],result=result)),flush=True)
"""


class McpTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.kernel = HarnessKernel(None)
        self.manager = McpClientManager(self.kernel, self.root)
        self.addCleanup(self.manager.close)

    def test_real_stdio_lifecycle(self):
        script = self.root / "mock.py"
        script.write_text(MOCK_STDIO, encoding="utf8")
        cfg = dict(id="local", name="Echo", transport="stdio", command=sys.executable, args=[str(script)])
        state = self.manager.upsert(cfg)
        self.assertTrue(state["connected"], state)
        proc = self.manager.connections["local"].process
        self.assertEqual(self.kernel.list_plugins()[0]["kind"], "mcp")
        key = "mcp_local__demo_echo"
        self.kernel.remove_external_plugins()
        self.assertEqual(self.kernel.get_tool(key).parameters["required"], ["text"])
        self.assertEqual(self.kernel.execute_tool(key, {"text": "ok"}, None)["content"][0]["text"], "ok")
        self.manager.patch("local", {"enabled": False})
        self.assertIsNotNone(proc.poll())
        self.assertIsNone(self.kernel.get_tool(key))
        self.manager.patch("local", {"enabled": True})
        proc = self.manager.connections["local"].process
        self.manager.delete("local")
        self.assertIsNotNone(proc.poll())
        self.assertIsNone(self.kernel.get_tool(key))
        self.assertFalse(self.kernel.list_plugins())
        self.assertFalse(McpClientManager(self.kernel, self.root).list_servers())

    def test_http_json_sse_session_and_rest(self):
        seen = []

        def serve(req):
            msg = json.loads(req.content)
            seen.append(msg["method"])
            self.assertEqual(req.headers["Authorization"], "Bearer private")
            if msg["method"] == "initialize":
                return httpx.Response(200, json=dict(jsonrpc="2.0", id=msg["id"], result={}),
                                      headers={"Mcp-Session-Id": "abc"})
            self.assertEqual(req.headers["mcp-session-id"], "abc")
            if msg["method"] == "notifications/initialized":
                return httpx.Response(202)
            if msg["method"] == "tools/list":
                result = {"tools": [{"name": "check", "inputSchema": {"type": "object"}}]}
            else:
                result = {"content": [{"type": "text", "text": "yes"}]}
            data = json.dumps(dict(jsonrpc="2.0", id=msg["id"], result=result))
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  text=": ping\n\nevent: message\ndata: " + data + "\n\n")

        client = TestClient(server.app)
        url = "/api/harness/mcp"
        cfg = dict(id="remote", transport="http", url="http://127.0.0.1:12345/mcp",
                   headers={"Authorization": "Bearer private"}, env={"TOKEN": "secret"})
        real_client = httpx.Client
        with patch.object(server, "mcp_manager", self.manager), patch("httpx.Client",
                side_effect=lambda **kw: real_client(transport=httpx.MockTransport(serve), **kw)):
            self.assertEqual(client.get(url).status_code, 403)
            self.assertEqual(client.post(url, json=cfg).status_code, 403)
            client.headers["X-OpticBench-Token"] = server.SESSION_TOKEN
            response = client.post(url, json=cfg)
            self.assertNotIn("private", response.text)
            self.assertTrue(response.json()["server"]["connected"], response.text)
            res = client.get(url)
            self.assertEqual(res.json()["servers"][0]["tool_count"], 1)
            self.assertNotIn("private", res.text)
            self.assertNotIn("secret", res.text)
            out = self.kernel.execute_tool("mcp_remote__check", {}, None)
            self.assertEqual(out["content"][0]["text"], "yes")
            self.assertEqual(seen, ["initialize", "notifications/initialized", "tools/list", "tools/call"])
            path = url + "/remote"
            self.assertTrue(client.post(path + "/reconnect").json()["server"]["connected"])
            self.assertFalse(client.patch(path, json={"enabled": False}).json()["server"]["connected"])
            self.assertTrue(client.delete(path).json()["ok"])
            self.assertFalse(self.kernel.list_plugins())

    def test_silent_stdio_deadline_and_cleanup(self):
        import subprocess
        processes = []
        launch = subprocess.Popen

        def track(*args, **kwargs):
            proc = launch(*args, **kwargs)
            processes.append(proc)
            return proc

        with patch("subprocess.Popen", side_effect=track):
            state = self.manager.upsert(dict(id="silent", transport="stdio", command=sys.executable,
                                             args=["-c", "import time; time.sleep(20)"], timeout_s=2))
        self.assertIn("timeout", state["last_error"])
        self.assertIsNotNone(processes[0].poll())
        self.assertFalse(self.kernel.list_plugins())

    def test_broken_and_invalid_servers(self):
        cfg = dict(id="x", transport="http", url="http://localhost:8181")
        for bad in ({"id": ".."}, {"timeout_s": 1}, {"timeout_s": 61}, {"url": "file:///a"},
                    {"url": "ftp://public.test"}, {"url": "http://192.168.1.2/"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.manager.upsert({**cfg, **bad})
        state = self.manager.upsert(dict(id="bad", transport="stdio", command=str(self.root / "missing")))
        self.assertFalse(state["connected"])
        self.assertTrue(state["last_error"])
        restored = McpClientManager(self.kernel, self.root)
        restored.start()
        self.assertTrue(restored.list_servers()[0]["last_error"])
        restored.close()


if __name__ == "__main__":
    unittest.main()
