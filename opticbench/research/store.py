"""Project-owned immutable array shards and atomic experiment checkpoints."""

import hashlib
import io
import json
import math
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar

import numpy as np

_LOCK = threading.Lock()
_ACTIVE = set()
_HELD = ContextVar("research_writer", default=None)
QUOTA = 512 << 20


@contextmanager
def _writer(folder):
    if _HELD.get() == folder:
        yield
        return
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / ".writer.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError("同一项目已有实验在执行") from exc
        token = _HELD.set(folder)
        try:
            yield
        finally:
            _HELD.reset(token)


def digest(value):
    if not isinstance(value, bytes):
        value = json.dumps(
            value, sort_keys=True, allow_nan=False, ensure_ascii=False
        ).encode()
    return hashlib.sha256(value).hexdigest()


def write(path, data):
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    temp.write_bytes(data)
    try:
        for attempt in range(8):
            try:
                temp.replace(path)
                return
            except PermissionError:
                if attempt == 7:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


def checkpoint(root, state):
    with _writer(root.parent):
        path = root / "manifest.json"
        seq = state.get("manifest_seq", 0)
        current = json.loads(path.read_bytes()).get("manifest_seq", 0) if path.exists() else 0
        if seq != current:
            raise ValueError("Stale manifest_seq")
        updated = dict(state, manifest_seq=seq + 1)
        write(path, json.dumps(updated, ensure_ascii=False, allow_nan=False, indent=2).encode())
        state["manifest_seq"] = seq + 1


def directory(projects, pid, eid):
    if not re.fullmatch("[0-9a-f]{32}", eid):
        raise ValueError("无效实验编号")
    path = projects._dir(pid) / "research" / eid
    if path.resolve() != path:
        raise ValueError("无效实验目录")
    return path


@contextmanager
def exclusive(projects, pid, eid):
    root = directory(projects, pid, eid)
    with _LOCK:
        if root.parent in _ACTIVE:
            raise ValueError("同一项目已有实验在执行")
        _ACTIVE.add(root.parent)
    try:
        with _writer(root.parent):
            yield root
    finally:
        with _LOCK:
            _ACTIVE.remove(root.parent)


def load(root):
    path = root / "manifest.json"
    if path.resolve() != path:
        raise ValueError("无效实验台账")
    state = json.loads(path.read_text(encoding="utf8"))
    if state.get("id") != root.name or state.get("schema", 1) not in (1, 2):
        raise ValueError("实验版本或身份不匹配")
    return state


def shard(root, key):
    if not re.fullmatch("[0-9a-f]{64}", key):
        raise ValueError("无效数据编号")
    path = root / (key + ".npz")
    if path.resolve() != path:
        raise ValueError("无效分片")
    return path


def save_plane(root, key, arrays):
    buf = io.BytesIO()
    np.savez(buf, **arrays)
    data = buf.getvalue()
    write(shard(root, key), data)
    return digest(data)


def read_plane(root, key, checksum):
    path = shard(root, key)
    if path.stat().st_size > 2 << 20:
        raise ValueError("分片超限")
    data = path.read_bytes()
    if digest(data) != checksum:
        raise ValueError("分片校验失败，请重采")
    with np.load(io.BytesIO(data), allow_pickle=False) as z:
        if sum(i.file_size for i in z.zip.infolist()) > 2 << 20 or sorted(
            z.files
        ) not in (["intensity", "x_um", "y_um"], ["intensity", "rays", "x_um", "y_um"]):
            raise ValueError("异常数据分片")
        for info in z.zip.infolist():
            with z.zip.open(info) as fp:
                if np.lib.format.read_magic(fp) != (1, 0):
                    raise ValueError("异常数组版本")
                shape, _, dtype = np.lib.format.read_array_header_1_0(fp)
                if (
                    dtype != np.float64
                    or len(shape) not in (1, 2)
                    or any(n < 1 or n > 8192 for n in shape)
                    or math.prod(shape) * 8 + fp.tell() != info.file_size
                ):
                    raise ValueError("异常数组形状")
        return {name: z[name] for name in z.files}
