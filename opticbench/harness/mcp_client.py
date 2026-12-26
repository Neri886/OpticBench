"""Small synchronous MCP client. Only user-configured servers may launch processes."""
from __future__ import annotations

import ipaddress
import json
import os
import re
import subprocess
import threading
from concurrent.futures import Future, TimeoutError as FutureTimeout
from pathlib import Path
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from typing import Literal

from ..compare import atomic_json
from ..web_catalog import _build_pinned_request, _resolve_and_validate_public_url
from .kernel import PluginMeta

_LIMIT = 4 * 1024 * 1024
_MASK = "********"
_LOCAL = {"localhost", "127.0.0.1", "::1"}


class _Server(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,48}$")
    name: str = Field(default="", max_length=120)
    transport: Literal["stdio", "http"]
    enabled: bool = True
    trusted_annotations: bool = False
    command: str = ""
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    url: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    timeout_s: float = Field(default=15, ge=2, le=60)

    @classmethod
    def parse(cls, raw):
        try:
            cfg = cls.model_validate(raw)
        except ValidationError as exc:
            error = exc.errors()[0]
            raise ValueError(f"MCP {error['loc']}: {error['msg']}") from None
        cfg.name = cfg.name.strip() or cfg.id
        if cfg.transport == "stdio":
            if not cfg.command.strip():
                raise ValueError("MCP stdio command required")
        else:
            parsed = urlparse(cfg.url)
            host = parsed.hostname
            if (not host or parsed.scheme not in ("http", "https") or parsed.username is not None
                    or "\\" in cfg.url or parsed.fragment or parsed.port == 0
                    or re.search(r"[\s\x00-\x1f]", cfg.url)):
                raise ValueError("Invalid MCP URL")
            if host not in _LOCAL:
                try:
                    ipaddress.ip_address(host)
                except ValueError:
                    if "." not in host or host.endswith((".local", ".internal", ".localhost")):
                        raise ValueError("Public or loopback MCP URL required")
                else:
                    _resolve_and_validate_public_url(cfg.url)
        return cfg


def _error(exc):
    # Do not surface echoed request headers, env, remote error bodies or URLs.
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return "MCP timeout"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"MCP HTTP {exc.response.status_code}"
    if isinstance(exc, FileNotFoundError):
        return "MCP command not found"
    return f"MCP connection/protocol error: {type(exc).__name__}"


def _drain(stream):
    try:
        while stream.read(8192):
            pass
    except (OSError, ValueError):
        pass  # Pipe closed on disconnect.


def _http_messages(response):
    sse = "text/event-stream" in response.headers.get("content-type", "").lower()
    buf, lines, size = b"", [], 0
    for chunk in response.iter_bytes():
        size += len(chunk)
        if size > _LIMIT:
            raise ValueError("Oversized MCP response")
        buf += chunk
        if sse:
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                line = line.rstrip(b"\r")
                if line.startswith(b"data:"):
                    lines.append(line[5:].lstrip())
                elif not line and lines:
                    yield json.loads(b"\n".join(lines))
                    lines.clear()
    if not sse:
        yield json.loads(buf)
    elif lines:
        yield json.loads(b"\n".join(lines))


class _Connection:
    def __init__(self, cfg):
        self.cfg, self.seq = cfg, 0
        self.lock = threading.RLock()
        self.process = self.http = None
        self.tools = []
        self.closed = False
        if cfg.transport == "stdio":
            env = {k: v for k, v in os.environ.items() if k.upper() in
                   {"PATH", "SYSTEMROOT", "TEMP", "TMP", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"}}
            self.process = subprocess.Popen([cfg.command, *cfg.args], env={**env, **cfg.env},
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            threading.Thread(target=_drain, args=(self.process.stderr,), daemon=True).start()
        else:
            self.url, self.extensions = cfg.url, {}
            headers = httpx.Headers(cfg.headers)
            if urlparse(cfg.url).hostname not in _LOCAL:
                self.url, pinned, self.extensions = _build_pinned_request(*_resolve_and_validate_public_url(cfg.url))
                headers["Host"] = pinned["Host"]
            headers["Accept"] = "application/json, text/event-stream"
            headers["Content-Type"] = "application/json"
            self.http = httpx.Client(headers=headers, timeout=cfg.timeout_s, trust_env=False, follow_redirects=False)

    def close(self, *, abort=False):
        with self.lock:
            if self.closed:
                return
            self.closed = True
            if self.process:
                proc = self.process
                if not abort and proc.poll() is None:
                    # Give a cooperative stdio server a chance to shut down on EOF.
                    proc.stdin.close()
                    try:
                        proc.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        pass
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    stream.close()
            if self.http:
                self.http.close()

    def _stdio(self, msg):
        proc = self.process
        proc.stdin.write(json.dumps(msg).encode() + b"\n")
        proc.stdin.flush()
        if "id" not in msg:
            return
        while True:
            line = proc.stdout.readline(_LIMIT + 1)
            if not line or len(line) > _LIMIT:
                raise EOFError("MCP stdout closed or oversized")
            yield json.loads(line)

    def _http(self, msg):
        with self.http.stream("POST", self.url, json=msg, extensions=self.extensions) as response:
            response.raise_for_status()
            session = response.headers.get("Mcp-Session-Id")
            if session:
                self.http.headers["Mcp-Session-Id"] = session
            if "id" in msg:
                yield from _http_messages(response)

    def _exchange(self, msg):
        replies = self._stdio(msg) if self.process else self._http(msg)
        try:
            for reply in replies:
                if reply.get("jsonrpc") != "2.0":
                    raise ValueError("Invalid JSON-RPC")
                if reply.get("id") != msg["id"]:
                    continue
                if "error" in reply or not isinstance(reply.get("result"), dict):
                    raise ValueError("MCP RPC failed")
                return reply["result"]
            if "id" in msg:
                raise EOFError("Missing MCP response")
        finally:
            replies.close()

    def rpc(self, method, params, *, notify=False):
        with self.lock:
            if self.closed:
                raise ConnectionError("MCP disconnected")
            msg = dict(jsonrpc="2.0", method=method, params=params)
            if not notify:
                self.seq += 1
                msg["id"] = self.seq
            # Bound the entire exchange, even for silent pipes or endless SSE heartbeats.
            future = Future()

            def exchange():
                try:
                    future.set_result(self._exchange(msg))
                except Exception as exc:
                    future.set_exception(exc)

            threading.Thread(target=exchange, daemon=True).start()
            try:
                return future.result(self.cfg.timeout_s)
            except FutureTimeout:
                self.close(abort=True)
                raise TimeoutError("MCP timeout") from None

    def discover(self):
        self.rpc("initialize", dict(protocolVersion="2024-11-05", capabilities={},
                                    clientInfo=dict(name="OpticBench", version="1.0")))
        self.rpc("notifications/initialized", {}, notify=True)
        tools, params, seen = [], {}, set()
        while True:
            page = self.rpc("tools/list", params)
            if not isinstance(page.get("tools"), list):
                raise ValueError("Invalid MCP tools")
            tools.extend(page["tools"])
            cursor = page.get("nextCursor")
            if not cursor:
                return tools
            if cursor in seen or len(seen) >= 100:
                raise ValueError("Invalid MCP pagination")
            seen.add(cursor)
            params = {"cursor": cursor}


class McpClientManager:
    def __init__(self, kernel, data_dir: Path):
        self.kernel = kernel
        self.path = Path(data_dir) / "mcp_servers.json"
        self.lock = threading.RLock()
        self.servers, self.connections, self.errors = {}, {}, {}
        self.load_error = ""
        if self.path.exists():
            try:
                for raw in json.loads(self.path.read_text("utf8")):
                    cfg = _Server.parse(raw)
                    self.servers[cfg.id] = cfg
            except (OSError, ValueError, TypeError):
                self.load_error = "Invalid mcp_servers.json; repair before editing"

    def start(self):
        with self.lock:
            for sid, cfg in self.servers.items():
                if cfg.enabled and sid not in self.connections:
                    self.reconnect(sid)

    def _public(self, sid):
        cfg = self.servers[sid]
        data = cfg.model_dump()
        for key in ("env", "headers"):
            data[key] = {k: _MASK for k in data[key]}
        conn = self.connections.get(sid)
        connected = bool(conn and not conn.closed and (not conn.process or conn.process.poll() is None))
        if conn and not connected:
            self._disconnect(sid)
            self.errors[sid] = "MCP disconnected"
        return dict(data, connected=connected, last_error=self.errors.get(sid, ""),
                    tool_count=len(conn.tools) if connected else 0)

    def list_servers(self):
        with self.lock:
            return [self._public(sid) for sid in self.servers]

    def _save(self, servers):
        if self.load_error:
            raise ValueError(self.load_error)
        atomic_json(self.path, [cfg.model_dump() for cfg in servers.values()])
        self.servers = servers

    def upsert(self, raw):
        with self.lock:
            cfg = _Server.parse(raw)
            self._save({**self.servers, cfg.id: cfg})
            return self.reconnect(cfg.id)

    def patch(self, sid, raw):
        with self.lock:
            if raw.get("id", sid) != sid:
                raise ValueError("Cannot rename MCP ID")
            return self.upsert({**self.servers[sid].model_dump(), **raw})

    def _disconnect(self, sid):
        conn = self.connections.pop(sid, None)
        if conn:
            self.kernel.unregister_plugin("mcp:" + sid)
            conn.close()
        self.errors.pop(sid, None)

    def _call(self, sid, conn, remote, args):
        try:
            result = conn.rpc("tools/call", {"name": remote, "arguments": args})
            return {**result, "ok": not result.get("isError", False)}
        except Exception as exc:
            error = _error(exc)
            with self.lock:
                if self.connections.get(sid) is conn:
                    self._disconnect(sid)
                    self.errors[sid] = error
            return {"ok": False, "error": error}

    def reconnect(self, sid):
        with self.lock:
            cfg = self.servers[sid]
            self._disconnect(sid)
            if not cfg.enabled:
                return self._public(sid)
            conn = None
            try:
                conn = _Connection(cfg)
                conn.tools = conn.discover()

                def register(ctx):
                    ctx.on_dispose(conn.close)
                    for tool in conn.tools:
                        remote = tool["name"]
                        prefix = f"mcp_{sid}__"
                        name = (prefix + re.sub(r"[^a-zA-Z0-9_-]", "_", remote))[:64]
                        base = name
                        suffix = 1
                        while self.kernel.get_tool(name):
                            tail = "_" + str(suffix)
                            name = base[:64 - len(tail)] + tail
                            suffix += 1
                        schema = tool.get("inputSchema", {"type": "object"})
                        if not remote or not isinstance(schema, dict):
                            raise ValueError("Invalid MCP tool")
                        annotations = tool.get("annotations")
                        readonly = (cfg.trusted_annotations and isinstance(annotations, dict)
                                    and annotations.get("readOnlyHint") is True)
                        ctx.register_tool(name=name, label=name, category="MCP",
                            read_only=readonly, risk_level="low" if readonly else "external",
                            description=str(tool.get("description") or remote), parameters=schema,
                            handler=lambda args, run, key=remote: self._call(sid, conn, key, args))

                meta = PluginMeta(id="mcp:" + sid, kind="mcp", name=cfg.name)
                self.kernel.register_plugin(meta, register)
                if not meta.loaded:
                    self.kernel.unregister_plugin(meta.id)
                    raise ValueError("MCP mount failed")
                self.connections[sid] = conn
            except Exception as exc:
                if conn:
                    conn.close()
                self.errors[sid] = _error(exc)
            return self._public(sid)

    def delete(self, sid):
        with self.lock:
            servers = self.servers.copy()
            del servers[sid]
            self._save(servers)
            self._disconnect(sid)

    def close(self):
        with self.lock:
            for sid in list(self.connections):
                self._disconnect(sid)
