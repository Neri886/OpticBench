"""Transport-independent agent events and project-aware chat entry point."""
from __future__ import annotations

import json
import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from ..credentials import AiCredentialStore, _normalize_api_base
from ..models import AiChatRequest, BenchSpec, UISettingsRequest
from ..settings import AppSettingsStore


@dataclass
class ChannelEvent:
    type: str
    data: dict[str, Any]
    timestamp: float = field(default_factory=time.time)


class AgentChannel:
    stream_model = False

    def __init__(self):
        self._closed = threading.Event()

    def emit(self, event_type, data):
        raise NotImplementedError

    def close(self):
        self._closed.set()

    def is_closed(self):
        return self._closed.is_set()


class BufferedChannel(AgentChannel):
    def __init__(self):
        super().__init__()
        self.events: list[ChannelEvent] = []
        self.telemetry: list[ChannelEvent] = []
        self._lock = threading.Lock()

    def emit(self, event_type, data):
        with self._lock:
            if not self.is_closed():
                target = self.telemetry if event_type in ("telemetry_step", "run_telemetry") else self.events
                target.append(ChannelEvent(event_type, data))


class SSEChannel(AgentChannel):
    stream_model = True

    def __init__(self, maxsize=256, keepalive_s=12.0):
        super().__init__()
        self._queue = queue.Queue(maxsize=maxsize)
        self.keepalive_s = keepalive_s

    def emit(self, event_type, data):
        # Keep the legacy SSE vocabulary stable; done carries the run totals.
        if event_type in ("telemetry_step", "run_telemetry"):
            return
        if not event_type.isidentifier():
            raise ValueError("Invalid SSE event name")
        payload = json.dumps(data, ensure_ascii=False, default=str)
        frame = f"event: {event_type}\ndata: {payload}\n\n"
        while not self.is_closed():
            try:
                self._queue.put(frame, timeout=0.15)
                return
            except queue.Full:
                continue

    def close(self):
        super().close()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass

    def iter_sse(self):
        while not self.is_closed() or not self._queue.empty():
            try:
                frame = self._queue.get(timeout=self.keepalive_s)
            except queue.Empty:
                yield ": keepalive\n\n"
                continue
            if frame is None:
                return
            yield frame


class HeadlessAgentRunner:
    def __init__(self, harness, *, credentials=None, settings=None):
        self.loop = harness.loop
        self.credentials = credentials
        self.settings = settings
        if hasattr(harness, "data_dir"):
            self.credentials = credentials or AiCredentialStore(harness.data_dir / "ai_credentials.dpapi.json")
            self.settings = settings or AppSettingsStore(harness.data_dir / "app_settings.json",
                                                         root_dir=getattr(harness, "root_dir", None))

    def run(self, channel, *, project_id, message, spec=None, attachment_ids=None,
            approval_mode=None, model_override=None, **options):
        try:
            projects = getattr(self.loop.kernel.services, "project_store", None)
            if projects and project_id is None:
                project_id = projects.get_active_project_id()
            if spec is None and projects:
                spec = projects.get_full_project_state(project_id)["workspace"].get("bench_spec")
            ui = self.settings.get_ui_settings() if self.settings else UISettingsRequest().model_dump()
            if isinstance(model_override, dict):
                options.update(model_override)
            elif model_override:
                options["model"] = model_override
            if self.credentials:
                base, key, model = self.credentials.resolve_runtime_credentials(
                    options.get("api_base"), options.get("api_key"), options.get("model"))
                options.update(api_base=base or None, api_key=key or None, model=model or None)
                if (options.get("model_context_window") or 0) <= 0:
                    stored = self.credentials.get_public_config()
                    if (model and model == stored.get("model")
                            and _normalize_api_base(base) == _normalize_api_base(stored.get("api_base"))):
                        options["model_context_window"] = stored.get("model_context_window", 0)
            options.update(context_window_tokens=options.get("context_window_tokens") or ui["context_window_tokens"],
                           compact_trigger_ratio=ui["compact_trigger_ratio"])
            req = AiChatRequest(project_id=project_id, message=message, spec=spec or BenchSpec(),
                                attachment_ids=attachment_ids or [],
                                approval_mode=approval_mode or ui.get("approval_mode", "auto"), **options)
            if req.research_mode and req.approval_mode == "auto":
                req.approval_mode = "ask_write"
            result = self.loop.run_turn(req, on_event=channel.emit, stream_model=channel.stream_model,
                                        session_label=req.spec.title if isinstance(channel, BufferedChannel) else "")
            channel.emit("done", result)
            return result
        except Exception as exc:
            channel.emit("error", {"detail": f"AI 请求失败: {type(exc).__name__}"})
            raise
        finally:
            channel.close()
