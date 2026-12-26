"""Pluggable LLM Model Adapter layer for OpticBench Harness."""

from __future__ import annotations

import json
import re
import time
import random
from email.utils import parsedate_to_datetime
from typing import Any, Callable
from urllib.parse import urlparse

import httpx

from .compaction import extract_model_context_window, is_context_overflow, resolve_context_window_info


def valid_call_identities(calls):
    seen = set()
    if not isinstance(calls, list):
        return False
    for call in calls:
        if not isinstance(call, dict) or call.get("type", "function") != "function":
            return False
        key, fn = call.get("id"), call.get("function")
        if (not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,256}", key)
                or key in seen or not isinstance(fn, dict) or not isinstance(fn.get("name"), str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", fn["name"])):
            return False
        seen.add(key)
    return True


def normalize_chat_endpoint(api_base: str) -> str:
    base = (api_base or "").strip().rstrip("/")
    if not base:
        return ""
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1") or base.endswith("/v1beta") or base.endswith("/openai"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def normalize_models_endpoint(api_base: str) -> str:
    base = (api_base or "").strip().rstrip("/")
    if not base or base.endswith("/models"):
        return base
    return normalize_chat_endpoint(base).removesuffix("/chat/completions") + "/models"


def _context_fields(model, discovered=None):
    info = resolve_context_window_info(model, discovered=discovered)
    return dict(context_window=info["context_window"], context_source=info["source"],
                context_source_label=info["source_label"])


def _ollama_window(client, endpoint, model, timeout):
    try:
        response = client.post(httpx.URL(endpoint).copy_with(path="/api/show"),
                               json={"model": model}, timeout=timeout)
        response.raise_for_status()
        for key, value in response.json()["model_info"].items():
            if key.endswith(".context_length"):
                window = extract_model_context_window({"context_length": value})
                if window:
                    return window
    except Exception:  # Optional Ollama metadata must never fail model discovery.
        pass
    return None


def is_local_host(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
        return host in ("localhost", "127.0.0.1", "::1", "0.0.0.0")
    except Exception:
        return False


def diagnose_http_error(exc: Exception, endpoint: str, model: str) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        body_snippet = ""
        try:
            err_json = exc.response.json()
            if isinstance(err_json, dict):
                err_obj = err_json.get("error")
                if isinstance(err_obj, dict):
                    body_snippet = str(err_obj.get("message") or err_obj.get("type") or "")
                elif err_obj:
                    body_snippet = str(err_obj)
                elif err_json.get("message"):
                    body_snippet = str(err_json.get("message"))
        except Exception:
            body_snippet = (exc.response.text or "")[:200].strip()

        detail = f"（{body_snippet}）" if body_snippet else ""
        if code == 401:
            return f"鉴权失败 (HTTP 401)：API Key 无效或已过期{detail}。"
        if code == 403:
            return f"权限不足 (HTTP 403)：当前 Key 无权访问模型「{model}」或余额不足{detail}。"
        if code == 404:
            return f"接口或模型不存在 (HTTP 404)：请核对 Base URL（当前请求: {endpoint}）及模型名称「{model}」{detail}。"
        if code == 429:
            return f"请求限流或配额耗尽 (HTTP 429){detail}。"
        if code >= 500:
            return f"服务端错误 (HTTP {code})：模型服务暂时不可用{detail}。"
        return f"HTTP {code} 错误{detail}。"
    if isinstance(exc, httpx.TimeoutException):
        return f"连接超时：等待 {endpoint} 响应超过时限，请检查网络或代理设置。"
    if isinstance(exc, httpx.ConnectError):
        return f"无法建立连接：目标地址 {endpoint} 不可达或本地服务未启动（{exc}）。"
    return f"请求异常：{exc}"


def _backoff(exc, retry):
    delay = min(30, 0.5 * 2 ** min(retry, 6) * random.uniform(0.8, 1.2))
    if isinstance(exc, httpx.HTTPStatusError):
        value = exc.response.headers.get("Retry-After")
        if value:
            try:
                seconds = float(value)
            except ValueError:
                try:
                    seconds = parsedate_to_datetime(value).timestamp() - time.time()
                except (ValueError, TypeError, OverflowError, OSError):
                    return delay
            if seconds >= 0:
                return min(seconds, 30)
    return delay


def _parse_sse(response, emit, started=None, on_first=None):
    started = time.perf_counter() if started is None else started
    ttft = None
    message = {"role": "assistant", "content": ""}
    calls = {}
    usage = {}
    finished = False
    finish_reason = None
    for line in response.iter_lines():
        if not line.startswith("data:"):
            continue
        raw = line[5:].strip()
        if raw == "[DONE]":
            finished = True
            break
        if not raw:
            continue
        chunk = json.loads(raw)
        if chunk.get("error"):
            raise ValueError(str(chunk["error"]))
        if chunk.get("usage"):
            usage = chunk["usage"]
        for choice in chunk.get("choices") or []:
            if choice.get("index", 0) != 0:
                continue
            if finish_reason != "length":
                finish_reason = choice.get("finish_reason") or finish_reason
            finished |= bool(finish_reason)
            delta = choice.get("delta") or {}
            has_piece = any(p.get("id") or any((p.get("function") or {}).values())
                            for p in delta.get("tool_calls") or [])
            if ttft is None and (has_piece or any(delta.get(k) for k in ("content", "reasoning_content", "reasoning"))):
                if on_first:
                    on_first()
                ttft = (time.perf_counter() - started) * 1000
            for field, kind, text in (
                ("content", "content_delta", delta.get("content")),
                ("reasoning_content", "thinking_delta", delta.get("reasoning_content") or delta.get("reasoning")),
            ):
                if text:
                    message[field] = message.get(field, "") + text
                    emit(kind, {"delta": text})
            for piece in delta.get("tool_calls") or []:
                call = calls.setdefault(piece.get("index", 0), {
                    "type": "function", "id": "", "function": {"name": "", "arguments": ""}})
                call["id"] += piece.get("id") or ""
                for key in ("name", "arguments"):
                    call["function"][key] += (piece.get("function") or {}).get(key) or ""
    if not finished:
        raise ValueError("模型流中断，未收到结束标志")
    if calls:
        message["tool_calls"] = [calls[i] for i in sorted(calls)]
    choice = {"message": message}
    if finish_reason is not None:
        choice["finish_reason"] = finish_reason
    latency = (time.perf_counter() - started) * 1000
    return {"choices": [choice], "usage": usage, "_telemetry": {
        "ttft_ms": latency if ttft is None else ttft, "latency_ms": latency, "http_attempts": 1}}


def vision_unsupported(exc):
    if not isinstance(exc, httpx.HTTPStatusError):
        return False
    text = exc.response.text.lower()
    if exc.response.status_code == 400:
        return any(word in text for word in ("image_url", "vision", "multimodal", "content must be a string"))
    return any(word in text for word in ("vision unsupported", "does not support images", "image_url not supported"))


class OpenAICompatibleAdapter:
    """OpenAI-compatible completions; retries stop at the first semantic stream delta."""

    def stream_chat_completion(self, *, on_event, cancel_event=None, max_retries=3, sleep_fn=None, **kwargs):
        if cancel_event is not None:
            kwargs["cancel_event"] = cancel_event
        if max_retries != 3:
            kwargs["max_retries"] = max_retries
        if sleep_fn is not None:
            kwargs["sleep_fn"] = sleep_fn
        return self.chat_completion(**kwargs, on_delta=on_event)

    def chat_completion(
        self,
        *,
        endpoint: str,
        headers: dict[str, str],
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | None = None,
        reasoning_effort: str = "auto",
        temperature: float = 0.2,
        max_tokens: int | None = None,
        timeout: float = 95.0,
        on_delta: Callable | None = None,
        cancel_event=None, max_retries: int = 3, sleep_fn=None,
        on_client_ready: Callable[[httpx.Client | None], None] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        elif tools is not None:
            # Explicit empty list means disable tool calling cleanly
            pass

        effort = (reasoning_effort or "auto").strip().lower()
        if effort and effort != "auto":
            payload["reasoning_effort"] = effort

        if tool_choice is not None and "tools" in payload:
            payload["tool_choice"] = tool_choice

        started = time.perf_counter()
        _attempts = 0
        emitted_any = False

        def mark_started():
            nonlocal emitted_any
            emitted_any = True

        def full_response(response):
            data = response.json()
            latency = (time.perf_counter() - started) * 1000
            data["_telemetry"] = dict(ttft_ms=latency, latency_ms=latency, http_attempts=_attempts)
            return data

        def _send(body: dict[str, Any]) -> dict[str, Any]:
            nonlocal _attempts
            with httpx.Client(timeout=timeout) as client:
                if on_client_ready is not None:
                    on_client_ready(client)
                try:
                    _attempts += 1
                    if on_delta:
                        with client.stream("POST", endpoint, headers=headers, json={
                            **body, "stream": True, "stream_options": {"include_usage": True},
                        }) as response:
                            if response.is_error:
                                response.read()
                            response.raise_for_status()
                            if "application/json" in response.headers.get("content-type", ""):
                                response.read()
                                return full_response(response)
                            return _parse_sse(response, on_delta, started, mark_started)
                    r = client.post(endpoint, headers=headers, json=body)
                    r.raise_for_status()
                    return full_response(r)
                finally:
                    if on_client_ready is not None:
                        on_client_ready(None)

        while True:
            try:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("模型请求已取消")
                data = _send(payload)
                data["_telemetry"]["http_attempts"] = _attempts
                return data
            except Exception as exc:
                exc.http_attempts = _attempts
                exc.emitted_any = emitted_any
                if (not _attempts or emitted_any or is_context_overflow(exc) or vision_unsupported(exc)
                        or _attempts > max_retries or (cancel_event is not None and cancel_event.is_set())):
                    raise
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                    # Legacy capability negotiation changes the request, never replay a generic 400.
                    if status == 400:
                        detail = exc.response.text.strip().lower()
                        if on_delta and detail == "stream unsupported":
                            on_delta = None
                            continue
                        if not on_delta and detail == "temperature" and "temperature" in payload:
                            payload.pop("temperature")
                            continue
                        raise
                    if status not in (429, 500, 502, 503, 504):
                        raise
                elif not isinstance(exc, (httpx.TimeoutException, httpx.ConnectError,
                                          httpx.RemoteProtocolError, httpx.ReadError)):
                    raise
                delay = _backoff(exc, _attempts - 1)
                if sleep_fn is not None:
                    sleep_fn(delay)
                elif cancel_event is not None:
                    if cancel_event.wait(delay):
                        raise
                else:
                    time.sleep(delay)

    def list_models(self, api_base: str, api_key: str = "", timeout: float = 15.0) -> dict[str, Any]:
        start = time.perf_counter()
        endpoint = normalize_models_endpoint(api_base)
        key = (api_key or "").strip()
        local = is_local_host(endpoint)
        try:
            if not endpoint.startswith(("http://", "https://")) or not urlparse(endpoint).hostname:
                raise ValueError("API Base URL 必须以 http:// 或 https:// 开头")
            if not key and not local:
                raise ValueError("云端接口必须提供 API Key")
            headers = {"Authorization": f"Bearer {key}"} if key else {}
            with httpx.Client(timeout=timeout, trust_env=not local) as client:
                response = client.get(endpoint, headers=headers)
                response.raise_for_status()
                payload = response.json()
                entries = payload.get("data", payload.get("models")) if isinstance(payload, dict) else payload
                if not isinstance(entries, list):
                    raise ValueError("接口未返回有效的模型列表")
                unique = {}
                for entry in entries:
                    if isinstance(entry, str):
                        entry = {"id": entry}
                    if not isinstance(entry, dict):
                        continue
                    model = entry.get("id")
                    if isinstance(model, str) and model.strip():
                        unique.setdefault(model.strip(), entry)
                        if len(unique) == 500:
                            break
                models = []
                deadline = time.perf_counter() + 3
                for model in sorted(unique, key=str.casefold):
                    entry = unique[model]
                    window = extract_model_context_window(entry)
                    remaining = deadline - time.perf_counter()
                    if local and window is None and len(unique) <= 12 and remaining > 0:
                        window = _ollama_window(client, endpoint, model, min(1.5, remaining))
                    models.append(dict(id=model, owned_by=str(entry.get("owned_by") or ""),
                                       api_context_window=window, **_context_fields(model, window)))
            ok, message = True, f"已拉取 {len(models)} 个模型"
        except Exception as exc:
            ok, models = False, []
            message = diagnose_http_error(exc, endpoint, "")
            if key:
                message = message.replace(key, "***")
                endpoint = endpoint.replace(key, "***")
        return dict(ok=ok, endpoint=endpoint, models=models, count=len(models),
                    latency_ms=int((time.perf_counter() - start) * 1000), message=message)

    def test_connection(
        self,
        api_base: str,
        api_key: str,
        model: str,
        reasoning_effort: str = "auto",
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        endpoint = normalize_chat_endpoint(api_base)
        if not endpoint or not endpoint.startswith(("http://", "https://")):
            return {
                "ok": False,
                "endpoint": endpoint,
                "latency_ms": 0,
                "message": "API Base URL 格式无效：请填写以 http:// 或 https:// 开头的地址（如 https://api.openai.com/v1）。",
            }
        if not (model or "").strip():
            return {
                "ok": False,
                "endpoint": endpoint,
                "latency_ms": 0,
                "message": "模型名称不能为空（如 gpt-4o-mini、deepseek-chat、qwen2.5:14b）。",
            }
        key = (api_key or "").strip()
        if not key and not is_local_host(endpoint):
            return {
                "ok": False,
                "endpoint": endpoint,
                "latency_ms": 0,
                "message": "未填写 API Key：云端接口必须提供有效 Key（本地 Ollama/vLLM 可留空）。",
            }

        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"

        try:
            data = self.chat_completion(
                endpoint=endpoint,
                headers=headers,
                model=model.strip(),
                messages=[{"role": "user", "content": "Reply with OK only."}],
                tools=None,
                reasoning_effort=reasoning_effort,
                temperature=0.0,
                max_tokens=16,
                timeout=20.0,
            )
            ms = int((time.perf_counter() - t0) * 1000)
            choices = data.get("choices") or []
            if not choices:
                return {
                    "ok": False,
                    "endpoint": endpoint,
                    "latency_ms": ms,
                    "message": "接口已响应，但返回体缺少 choices 字段，请确认该地址兼容 OpenAI Chat Completions 协议。",
                }
            used_model = data.get("model") or model.strip()
            sample = (choices[0].get("message") or {}).get("content") or ""
            return {
                "ok": True,
                "endpoint": endpoint,
                "model": used_model,
                **_context_fields(used_model),
                "latency_ms": ms,
                "message": f"连接成功！模型「{used_model}」响应正常（耗时 {ms} ms）。",
                "sample": sample[:60],
            }
        except Exception as exc:
            ms = int((time.perf_counter() - t0) * 1000)
            return {
                "ok": False,
                "endpoint": endpoint,
                "latency_ms": ms,
                "message": diagnose_http_error(exc, endpoint, model.strip()),
            }
