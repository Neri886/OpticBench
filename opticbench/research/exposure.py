"""Append-only physical exposures shared by every revision of a project."""
import json
import os
import threading
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel

from . import store

_lock = threading.Lock()


class ExposureRecord(BaseModel):
    exposure_id: str
    physical_condition_digest: str
    dataset_digest: str
    exposed_to: list[str]
    exposed_at_revision: int
    usage: Literal["exploration", "selection", "calibration", "confirmation"]


def canonical(value):
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    if isinstance(value, dict):
        return {k: canonical(v) for k, v in value.items() if k not in ("id", "name", "title")}
    if isinstance(value, (list, tuple)):
        return [canonical(v) for v in value]
    if isinstance(value, float) and value.is_integer():
        return int(value)  # includes both signs of zero
    return value


def physical_condition_digest(prescription, value, field_xy, wave_um, z_mm, sampling_cfg):
    # Keep value only for callers using the v1 signature.
    field = canonical(field_xy)
    if isinstance(field, dict):
        field = [field["x"], field["y"]]
    return "v2:" + store.digest(canonical([prescription, field, wave_um, z_mm, sampling_cfg]))


class ExposureLedger:
    def __init__(self, project_dir):
        self.path = Path(project_dir) / "research" / "exposure_ledger.json"

    def records(self):
        if not self.path.exists():
            return []
        return [ExposureRecord.model_validate(r) for r in json.loads(self.path.read_bytes())]

    def record_exposure(self, physical_condition_digest, dataset_digest, exposed_to,
                        exposed_at_revision, usage):
        rec = ExposureRecord(exposure_id=uuid4().hex, physical_condition_digest=physical_condition_digest,
                             dataset_digest=dataset_digest, exposed_to=exposed_to,
                             exposed_at_revision=exposed_at_revision, usage=usage)
        self.append([rec])
        return rec

    def append(self, records):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _lock, self.path.with_suffix(".lock").open("a+b") as lock:
            lock.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX)
            rows = [r.model_dump() for r in self.records() + records]
            store.write(self.path, json.dumps(rows, allow_nan=False).encode())

    def prior_non_confirmatory_exposures(self, condition_digest):
        return [r for r in self.records() if (
                r.physical_condition_digest == condition_digest or
                # A legacy hash cannot prove non-overlap across sweep parameterizations.
                condition_digest.startswith("v2:") and not r.physical_condition_digest.startswith("v2:"))
                and r.usage != "confirmation"]

    def is_leaked_for_confirmation(self, condition_digest):
        return bool(self.prior_non_confirmatory_exposures(condition_digest))

    def ledger_digest(self):
        return store.digest([r.model_dump() for r in self.records()])
