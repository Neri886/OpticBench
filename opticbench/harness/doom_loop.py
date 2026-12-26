"""Repeated invocation detection within an unchanged experimental state."""
import hashlib
import json
from collections import deque


def state_revision(ctx, live_sync_rev):
    info = ctx.ui_sync.get("research") or {}
    return (hashlib.sha256(ctx.spec.model_dump_json().encode()).hexdigest(), live_sync_rev,
            *(info.get(k) for k in ("id", "phase", "calls", "revision")))


def error_class(result):
    if result.get("ok"):
        return "ok"
    if result.get("deny_code") in ("invalid_arguments", "unknown_tool"):
        return "schema_error"
    if result.get("denied"):
        return "denied"
    if result.get("error_class") in ("denied", "schema_error", "timeout", "validation_error", "engine_error"):
        return result["error_class"]
    text = str(result.get("error", "")).lower()
    for key, words in (("timeout", ("timeout", "timed out", "超时")),
                       ("schema_error", ("schema", "json")),
                       ("validation_error", ("validation", "校验")),
                       ("engine_error", ("engine", "引擎"))):
        if any(word in text for word in words):
            return key
    return "error"


class DoomLoopDetector:
    def __init__(self):
        self.history = deque(maxlen=24)

    @staticmethod
    def key(name, args, revision):
        return name, json.dumps(args, sort_keys=True, separators=(",", ":")), revision

    def blocked(self, key):
        repeats = []
        for invocation, kind, value in reversed(self.history):
            if invocation[0] != key[0]:
                continue
            if invocation != key:
                break
            repeats.append((kind, value))
            if len(repeats) == 3:
                break
        return len(repeats) == 3 and (all(kind != "ok" for kind, _ in repeats) or len(set(repeats)) == 1)

    def record(self, key, result, after):
        kind = error_class(result)
        if after != key[2]:
            self.history.clear()
        else:
            value = hashlib.sha256(json.dumps(result, sort_keys=True, default=str).encode()).digest() if kind == "ok" else None
            self.history.append((key, kind, value))
