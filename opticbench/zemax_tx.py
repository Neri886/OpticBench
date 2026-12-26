"""Resource ownership and crash-persistent Zemax write transactions."""
import ctypes
import hashlib
import json
import os
import tempfile
import time
import uuid
from pathlib import Path

from .research.store import digest, write


class ZemaxDirtyStateError(RuntimeError):
    pass


def baseline_digest(spec_or_summary):
    if hasattr(spec_or_summary, "model_dump"):
        spec_or_summary = spec_or_summary.model_dump(mode="json")
    return digest(spec_or_summary)


def resource_hash(mode, resource_key):
    return hashlib.sha256((mode + resource_key).encode()).hexdigest()[:24]


class CrossProcessMutex:
    def __init__(self, mode, resource_key):
        self.resource_id = resource_hash(mode, resource_key)
        self.name = "Local\\OpticBench_Zemax_" + self.resource_id
        self.abandoned = False

    def __enter__(self):
        if os.name == "nt":
            api = ctypes.windll.kernel32
            api.CreateMutexW.restype = ctypes.c_void_p
            handle = api.CreateMutexW(None, False, self.name)
            if not handle:
                raise ctypes.WinError()
            self.handle = ctypes.c_void_p(handle)
            result = api.WaitForSingleObject(self.handle, ctypes.c_uint32(0xffffffff))
            if result not in (0, 0x80):
                error = ctypes.WinError()
                api.CloseHandle(self.handle)
                raise error
            self.abandoned = result == 0x80
        else:
            import fcntl
            self.file = (Path(tempfile.gettempdir()) / ("opticbench_" + self.resource_id + ".lock")).open("a+b")
            try:
                fcntl.flock(self.file, fcntl.LOCK_EX)
            except BaseException:
                self.file.close()
                raise
        return self

    def __exit__(self, *_):
        if os.name == "nt":
            api = ctypes.windll.kernel32
            try:
                if not api.ReleaseMutex(self.handle):
                    raise ctypes.WinError()
            finally:
                api.CloseHandle(self.handle)
        else:
            self.file.close()


class ZemaxTransactionJournal:
    """Transitions must run under the corresponding resource mutex."""
    def __init__(self, jobs_root, mode, resource_key):
        self.mode = mode
        self.resource_id = resource_hash(mode, resource_key)
        self.path = Path(jobs_root) / f"zemax_tx_{self.resource_id}.json"

    def read(self):
        if not self.path.exists():
            return dict(status="IDLE", tx_id=None, resource_id=self.resource_id, mode=self.mode,
                        baseline_digest=None, post_digest=None, abandoned_mutex=False,
                        started_at=None, updated_at=None, error=None)
        state = json.loads(self.path.read_bytes())
        if state["resource_id"] != self.resource_id or state["mode"] != self.mode:
            raise ZemaxDirtyStateError("Wrong Zemax resource")
        return state

    @property
    def status(self):
        return self.read()["status"]

    def _set(self, status, **fields):
        state = dict(self.read(), status=status, updated_at=time.time(), **fields)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write(self.path, json.dumps(state, allow_nan=False).encode())
        return state

    def dirty(self, error, **fields):
        self._set("DIRTY", error=str(error), **fields)

    def check(self, abandoned_mutex=False):
        if abandoned_mutex:
            self.dirty("Abandoned Zemax mutex", abandoned_mutex=True)
        elif self.status not in ("IDLE", "COMPLETED", "DIRTY"):
            self.dirty("Interrupted Zemax transaction")
        if self.status == "DIRTY":
            raise ZemaxDirtyStateError("DIRTY Zemax resource; recover_dirty required")

    def start(self, baseline_digest, abandoned_mutex=False, *, prescription_digest=None):
        self.check(abandoned_mutex)
        return self._set("STARTED", tx_id=uuid.uuid4().hex, baseline_digest=baseline_digest,
                         prescription_digest=prescription_digest, post_digest=None, abandoned_mutex=False, started_at=time.time(), error=None)

    def bind_readback(self, expected, prescription_digest=None):
        if self.status != "STARTED":
            raise ZemaxDirtyStateError("Not STARTED")
        self._set("STARTED", baseline_digest=expected, prescription_digest=prescription_digest)

    def restoring(self):
        if self.status != "STARTED":
            raise ZemaxDirtyStateError("Not STARTED")
        self._set("RESTORING")

    def complete(self, post_digest):
        state = self.read()
        if state["status"] != "RESTORING" or not post_digest or post_digest != state["baseline_digest"]:
            self.dirty("Zemax baseline mismatch", post_digest=post_digest)
            raise ZemaxDirtyStateError("Zemax baseline mismatch")
        return self._set("COMPLETED", post_digest=post_digest)

    def recover_dirty(self, verified_digest, *, reloaded_spec_digest=None):
        state = self.read()
        expected = state["baseline_digest"]
        # Interrupted initial loads may have committed only a prescription, not a readback yet.
        reloaded = reloaded_spec_digest and expected in (None, reloaded_spec_digest)
        if state["status"] != "DIRTY" or not verified_digest or not (expected == verified_digest or reloaded):
            raise ZemaxDirtyStateError("Recovery baseline mismatch")
        return self._set("COMPLETED", baseline_digest=verified_digest, post_digest=verified_digest, error=None)
