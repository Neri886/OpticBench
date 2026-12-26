"""Cooperative jobs. One project writer, native locks remain authoritative."""

from contextvars import copy_context
from concurrent.futures import ThreadPoolExecutor
from threading import Lock, Event
from uuid import uuid4
from time import time
from . import store

_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="optical-study")
_lock = Lock()
_active = {}


def request_pause(root, request_id):
    with _lock:
        entry = _active.get(root)
        if not entry or entry[0] != request_id:
            raise ValueError("该批次已结束或所有权不匹配")
        entry[1].set()


def check(root, run):
    if run.cancel_event.is_set():
        raise InterruptedError("cancelled")
    with _lock:
        entry = _active.get(root)
        if entry and entry[1].is_set():
            raise InterruptedError("paused")


def perform(root, s, run, action, fn):
    job = dict(
        request_id=uuid4().hex,
        owner_id=run.run_id,
        action=action,
        status="queued",
        started=time(),
    )
    s["job"] = job
    with _lock:
        _active[root] = (job["request_id"], Event())

    def work():
        job["status"] = "running"
        store.checkpoint(root, s)
        check(root, run)
        worker = (
            getattr(run.services.sim_service, "worker", None)
            if hasattr(run.services, "sim_service")
            else None
        )
        if hasattr(worker, "track_owner"):
            with worker.track_owner(run.run_id):
                return fn()
        return fn()

    try:
        store.checkpoint(root, s)
        if run.event_cb:
            run.event_cb(
                "research_progress",
                dict(
                    id=s["id"],
                    job=job.copy(),
                    phase=s["phase"],
                    calls=s["calls"],
                    budget=s["contract"]["plane_budget"],
                ),
            )
        result = _pool.submit(copy_context().run, work).result()
        check(root, run)
        job["status"] = "done"
        return result
    except InterruptedError:
        job["status"] = "cancelled" if run.cancel_event.is_set() else "paused"
        raise
    except Exception:
        job["status"] = "unknown" if s.get("inflight") else "failed"
        raise
    finally:
        with _lock:
            _active.pop(root, None)
        job["ended"] = time()
        s["events"].append(dict(job=job.copy()))
