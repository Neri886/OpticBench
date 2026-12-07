"""Append-only JSONL session log store (DeepSeek-Harness traceability pattern)."""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any


_SAFE_SID_RE = re.compile(r"[^a-zA-Z0-9_-]+")


class SessionStore:
    """Append-only JSONL execution trace store for reproducible Agent sessions."""

    def __init__(self, sessions_dir: Path):
        self.sessions_dir = sessions_dir.resolve()
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    @staticmethod
    def normalize_session_id(session_id: str | None) -> str:
        if not session_id:
            return f"ses-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        cleaned = _SAFE_SID_RE.sub("_", session_id.strip())[:64]
        return cleaned or f"ses-{uuid.uuid4().hex[:8]}"

    def _path(self, session_id: str) -> Path:
        return self.sessions_dir / f"{self.normalize_session_id(session_id)}.jsonl"

    def append(self, session_id: str, event_type: str, data: dict[str, Any]) -> None:
        sid = self.normalize_session_id(session_id)
        record = {
            "ts": round(time.time(), 3),
            "iso": time.strftime("%Y-%m-%d %H:%M:%S"),
            "session_id": sid,
            "type": event_type,
            "data": data,
        }
        line = json.dumps(record, ensure_ascii=False, default=str)
        with self._lock:
            with self._path(sid).open("a", encoding="utf-8") as f:
                f.write(line + "\n")

    def list_sessions(self, limit: int = 30) -> list[dict[str, Any]]:
        files = sorted(
            self.sessions_dir.glob("*.jsonl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[: max(1, min(limit, 100))]
        out: list[dict[str, Any]] = []
        for p in files:
            sid = p.stem
            turns = 0
            tool_calls = 0
            first_user_msg = ""
            last_iso = ""
            try:
                for raw in p.read_text(encoding="utf-8", errors="replace").splitlines():
                    if not raw.strip():
                        continue
                    rec = json.loads(raw)
                    last_iso = rec.get("iso", last_iso)
                    et = rec.get("type")
                    if et == "turn_start":
                        turns += 1
                        if not first_user_msg:
                            first_user_msg = str((rec.get("data") or {}).get("user_message", ""))[:80]
                    elif et == "tool_call":
                        tool_calls += 1
            except Exception:
                pass
            out.append(
                {
                    "session_id": sid,
                    "turns": turns,
                    "tool_calls": tool_calls,
                    "preview": first_user_msg or "(空会话)",
                    "updated_at": last_iso,
                    "size_bytes": p.stat().st_size,
                }
            )
        return out

    def read_session(self, session_id: str, max_events: int = 200) -> list[dict[str, Any]]:
        p = self._path(session_id)
        if not p.exists():
            return []
        events: list[dict[str, Any]] = []
        for raw in p.read_text(encoding="utf-8", errors="replace").splitlines()[-max_events:]:
            if not raw.strip():
                continue
            try:
                events.append(json.loads(raw))
            except Exception:
                continue
        return events

    def delete_session(self, session_id: str) -> bool:
        p = self._path(session_id)
        if p.exists():
            p.unlink()
            return True
        return False
