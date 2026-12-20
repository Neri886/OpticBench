"""Pluggable LLM Model Adapter layer for OpticBench Harness."""

from __future__ import annotations

import json
import time
from typing import Any, Callable
from urllib.parse import urlparse

import httpx

from .compaction import is_context_overflow


def normalize_chat_endpoint(api_base: str) -> str:
    base = (api_base or "").strip().rstrip("/")
    if not base:
        return ""
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1") or base.endswith("/v1beta") or base.endswith("/openai"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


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


def _parse_sse(response, emit):
    message = {"role": "assistant", "content": ""}
    calls = {}
    usage = {}
    finished = False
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
            finished |= bool(choice.get("finish_reason"))
            delta = choice.get("delta") or {}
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
    return {"choices": [{"message": message}], "usage": usage}


def vision_unsupported(exc):
    return (isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 400
            and any(word in exc.response.text.lower() for word in
                    ("image_url", "vision", "multimodal", "content must be a string")))


class OpenAICompatibleAdapter:
    """OpenAI-compatible chat/completions adapter with reasoning effort & HTTP 400 fallback."""

    @staticmethod
    def _unsupported_images(exc, messages):
        return vision_unsupported(exc) and any(isinstance(m.get("content"), list) for m in messages)

    def stream_chat_completion(self, *, on_event, **kwargs):
        try:
            return self.chat_completion(**kwargs, on_delta=on_event)
        except httpx.HTTPStatusError as exc:
            if (self._unsupported_images(exc, kwargs["messages"]) or is_context_overflow(exc)
                    or exc.response.status_code not in (400, 404, 405, 415, 422, 501)):
                raise
            return self.chat_completion(**kwargs)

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

        def _send(body: dict[str, Any]) -> dict[str, Any]:
            with httpx.Client(timeout=timeout) as client:
                if on_client_ready is not None:
                    on_client_ready(client)
                try:
                    if on_delta:
                        with client.stream("POST", endpoint, headers=headers, json={
                            **body, "stream": True, "stream_options": {"include_usage": True},
                        }) as response:
                            if response.is_error:
                                response.read()
                            response.raise_for_status()
                            if "application/json" in response.headers.get("content-type", ""):
                                response.read()
                                return response.json()
                            return _parse_sse(response, on_delta)
                    r = client.post(endpoint, headers=headers, json=body)
                    r.raise_for_status()
                    return r.json()
                finally:
                    if on_client_ready is not None:
                        on_client_ready(None)

        try:
            return _send(payload)
        except httpx.HTTPStatusError as exc:
            if (on_delta or self._unsupported_images(exc, messages)
                    or is_context_overflow(exc) or exc.response.status_code != 400):
                raise
            err_txt = (exc.response.text or "").lower()
            retried = dict(payload)
            changed = False
            if "temperature" in err_txt and "temperature" in retried:
                retried.pop("temperature", None)
                changed = True
            if (
                "reasoning_effort" in err_txt
                or "reasoning" in err_txt
                or "extra_forbidden" in err_txt
                or "unrecognized" in err_txt
                or "unknown" in err_txt
            ) and "reasoning_effort" in retried:
                retried.pop("reasoning_effort", None)
                changed = True
            if "max_tokens" in err_txt and "max_completion_tokens" in err_txt and "max_tokens" in retried:
                retried["max_completion_tokens"] = retried.pop("max_tokens")
                changed = True
            if ("tools" in err_txt or "tool_choice" in err_txt or "function" in err_txt) and "tools" in retried:
                retried.pop("tools", None)
                retried.pop("tool_choice", None)
                changed = True
            if not changed and ("reasoning_effort" in retried or "temperature" in retried):
                retried.pop("reasoning_effort", None)
                retried.pop("temperature", None)
                changed = True
            if changed:
                return _send(retried)
            raise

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
