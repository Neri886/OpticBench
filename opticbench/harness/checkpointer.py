"""Durable write barriers. Never infer that a missing result means no side effect."""
import json
import re
from pathlib import Path
from uuid import uuid4

from ..research.store import digest, write


def _files(project_dir):
    folder = Path(project_dir).resolve() / "checkpoints"
    if folder.resolve() != folder:
        raise ValueError("Invalid checkpoint directory")
    return sorted(folder.glob("*.json"), key=lambda p: p.stat().st_mtime_ns, reverse=True)


def load_latest_interrupted(project_dir):
    latest = None
    unresolved = {}
    seen = set()
    for path in _files(project_dir):
        if path.resolve() != path:
            raise ValueError("Invalid checkpoint path")
        data = json.loads(path.read_text("utf8"))
        ids = data.get("uncertain_operation_ids", [])
        if latest is None and (data["status"] == "running" or ids):
            latest = data
        for key in ids:
            fingerprint = data.get("write_fingerprints", {}).get(key)
            if fingerprint and fingerprint in seen:
                continue
            seen.add(fingerprint)
            while key in unresolved:
                key = path.stem + ":" + key
            unresolved[key] = fingerprint
    if latest is not None:
        latest["uncertain_operation_ids"] = list(unresolved)
        latest["write_fingerprints"] = {k: v for k, v in unresolved.items() if v}
        latest.setdefault("deterministic_state", {})["uncertain_operation_ids"] = list(unresolved)
    return latest


def build_recovery_guard(checkpoint):
    saved = checkpoint or {}
    ids = set(saved.get("uncertain_operation_ids", []))
    fingerprints = dict(saved.get("write_fingerprints", {}))

    def blocked(call_id, name=None, args=None):
        return (call_id in ids or (bool(ids) and
                (not ids.issubset(fingerprints) or digest([name, args]) in fingerprints.values())))
    return blocked


class StepCheckpointer:
    def __init__(self, project_dir, run_id, keep=32):
        self.path = None
        previous = None
        if project_dir:
            previous = load_latest_interrupted(project_dir)
            folder = Path(project_dir).resolve() / "checkpoints"
            folder.mkdir(exist_ok=True)
            safe = run_id if re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", run_id) else digest(run_id)
            if re.fullmatch(r"(?i)con|prn|aux|nul|com\d|lpt\d", safe):
                safe = digest(run_id)
            self.path = folder / (safe + ".json")
            if self.path.exists() and json.loads(self.path.read_text("utf8")).get("uncertain_operation_ids"):
                self.path = folder / (safe + "-" + uuid4().hex + ".json")
            for path in [p for p in _files(project_dir) if p != self.path][keep - 1:]:
                old = json.loads(path.read_text("utf8"))
                if old["status"] != "running" and not old.get("uncertain_operation_ids"):
                    path.unlink(missing_ok=True)
        self.uncertain = list((previous or {}).get("uncertain_operation_ids", []))
        self.fingerprints = dict((previous or {}).get("write_fingerprints", {}))
        self.blocked = build_recovery_guard(previous)
        self._inherited = set(self.uncertain)
        self.completed = []
        self.run_id = run_id
        self.step = 0
        self.flight = []
        self.state = dict

    def save(self, status="running"):
        if not self.path:
            return
        state = self.state()
        state.setdefault("uncertain_operation_ids", self.uncertain)
        state.setdefault("completed_operation_ids", self.completed)
        # Recovery is a view, not a new owner: don't duplicate unresolved writes
        # into every subsequent checkpoint or resurrect already reconciled entries.
        owned = [key for key in self.uncertain if key not in self._inherited]
        data = dict(run_id=self.run_id, status=status, step=self.step, phase=state.get("current_phase"),
                    flight_len=len(self.flight), deterministic_state=state,
                    uncertain_operation_ids=owned, completed_operation_ids=self.completed,
                    write_fingerprints={k: self.fingerprints[k] for k in owned})
        write(self.path, json.dumps(data, ensure_ascii=False, default=str).encode())

    def is_uncertain(self, call_id, name, args):
        return (self.blocked(call_id, name, args) or call_id in self.uncertain
                or digest([name, args]) in self.fingerprints.values())

    def before_write(self, call_id, name, args):
        if self.is_uncertain(call_id, name, args):
            raise ValueError("Uncertain write: reconcile the previous operation before replay")
        self.fingerprints[call_id] = digest([name, args])
        self.uncertain.append(call_id)
        self.save()

    def complete(self, call_id):
        if call_id in self.uncertain and self.blocked(call_id):
            raise ValueError("Cannot complete a write from a previous run")
        if call_id in self.fingerprints:
            self.uncertain.remove(call_id)
            del self.fingerprints[call_id]
        self.completed.append(call_id)
        self.save()
