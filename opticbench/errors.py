"""Structured OpticBench error codes and JSONL diagnostic logger.

Every user-facing error carries a stable `[OB-<MODULE>-<NUM> | #<trace_id>]` code
so issues can be diagnosed immediately from UI banners or `data/opticbench_errors.jsonl`.
"""

from __future__ import annotations

import json
import threading
import time
import traceback
import uuid
from pathlib import Path
from typing import Any


ERROR_CATALOG: dict[str, str] = {
    "OB-SWEEP-101": "扫描参数或所选指标校验不通过",
    "OB-SWEEP-201": "LensBench 引擎授权过期或离线不可用",
    "OB-SWEEP-202": "Zemax 引擎连接或扫描计算失败",
    "OB-SWEEP-301": "全部扫描点均未产出有效指标（可能与当前光路类型不匹配）",
    "OB-SWEEP-500": "自动化扫描内部未预期异常",
    "OB-LB-201": "LensBench 引擎未就绪、授权过期或离线",
    "OB-LB-500": "LensBench 仿真执行异常",
    "OB-ZMX-201": "Zemax OpticStudio 连接或初始化失败",
    "OB-ZMX-403": "Zemax 集成开关已关闭",
    "OB-ZMX-500": "Zemax 核心分析或 POP 计算异常",
    "OB-AI-500": "AI 助手执行异常",
    "OB-WEB-400": "联网光学搜索或模型导入失败",
    "OB-API-400": "请求参数或操作异常",
    "OB-API-500": "后端接口未预期异常",
}

_LOG_LOCK = threading.Lock()
_DEFAULT_LOG_PATH = Path(__file__).resolve().parent.parent / "data" / "opticbench_errors.jsonl"


def record_error(
    code: str,
    message: str,
    *,
    hint: str | None = None,
    exc: BaseException | None = None,
    context: dict[str, Any] | None = None,
    log_path: Path | None = None,
) -> dict[str, Any]:
    """Record a structured diagnostic entry and return user-friendly error payload."""
    trace_id = uuid.uuid4().hex[:6].upper()
    tb_str = ""
    if exc is not None:
        tb_str = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))[-3000:]

    display = f"[{code} | #{trace_id}] {message}"
    if hint:
        display += f" 建议：{hint}"

    entry = {
        "ts": round(time.time(), 3),
        "iso": time.strftime("%Y-%m-%d %H:%M:%S"),
        "code": code,
        "trace_id": trace_id,
        "title": ERROR_CATALOG.get(code, "系统异常"),
        "message": message,
        "hint": hint or "",
        "context": context or {},
        "traceback": tb_str,
    }

    target = log_path or _DEFAULT_LOG_PATH
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with _LOG_LOCK:
            with target.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
    except Exception:
        pass

    return {
        "code": code,
        "trace_id": trace_id,
        "message": message,
        "hint": hint or "",
        "display": display,
    }


def read_recent_errors(limit: int = 30, log_path: Path | None = None) -> list[dict[str, Any]]:
    target = log_path or _DEFAULT_LOG_PATH
    if not target.exists():
        return []
    rows: list[dict[str, Any]] = []
    try:
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        for raw in lines[-max(1, min(limit, 100)):]:
            if raw.strip():
                rows.append(json.loads(raw))
    except Exception:
        pass
    return list(reversed(rows))
