"""Multi-turn Tool-Calling Optical AI Agent for OpticBench.

Connects any OpenAI-compatible LLM (DeepSeek / OpenAI / OpenRouter / Gemini /
local Ollama) to all 12 platform capabilities via standard function calling,
with graceful fallback for endpoints that do not support `tools` or
`reasoning_effort`.
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any
from urllib.parse import urlparse

import httpx

from .ai_tools import (
    AgentRunContext,
    AgentServices,
    build_bench_spec_from_args,
    execute_optical_tool,
    get_openai_tool_schemas,
)
from .metrics import CustomMetricRecipe
from .metrics.custom_store import validate_recipe_safety
from .models import AiChatRequest, BenchSpec, SweepRequest

AGENT_SYSTEM_PROMPT = """你是 OpticBench 光学实验室全栈智能体工程师。你拥有直接操作工作台全部功能的工具：
【严禁偷换用户指定型号后跑耗时仿真】当用户明确指定具体元件型号（如 CL20650、AX1210-A），而本地库检索与联网搜索/下载均未获得该型号时，严禁擅自用其他型号占位搭台并启动 Zemax 惠更斯 PSF / POP 等耗时仿真；必须立即停止本轮流程，清楚说明缺失该型号，引导用户导入 .zmx/.zip 或提供准确参数（或等用户明确确认后再使用指定替代型号）。
【惠更斯 PSF 采样控制】多平面 Z-Scan 优先使用 pupil_sampling=32, image_sampling=128, num_planes=9~11 快速完成，单轮避免重复跑多次高采样 Z-Scan。
【型号缺失硬性规则】本地库无该型号且联网读取或下载失败、遇到 JS 动态空壳或反爬验证时，只陈述工具实际返回的事实。严禁凭记忆猜测或复述未经核实的焦距、锥镜底角、曲率半径、中心厚度、基底材料等参数，即使作为示例或以“常见为……”表述也不允许。不得据此入库。引导用户通过返回的官网下载链接和一键导入按钮上传 .zmx/.zmf/.zip，或请用户粘贴规格书准确数值。
- 查库搭台与微调：`search_catalog`、`build_or_modify_bench`
- LensBench 仿真分析：`run_lensbench_analyze`、`compare_air_vs_chamber`、`run_chromatic_analysis`、`run_parameter_sweep`
- 评价指标与专项包共创加载：`list_and_evaluate_metrics`、`create_and_load_metric_pack`
- Zemax OpticStudio 深度仿真：`zemax_connect_and_sync`、`zemax_core_analysis`、`zemax_run_huygens_psf`、`zemax_run_pop`、`export_current_zmx`
- 滑轨预览与多方案对照：`fast_rail_preview`、`manage_scheme_comparison`

【工作方式（必须遵守）】
1. **能调工具就真调，不要纸上谈兵**：用户让你搭光路、改间距、算像差、跑色差、扫参数、建专项包并分析、或用 Zemax 跑核心复核 / POP 传播时，**直接连续调用对应工具执行并读取真实数值**，再基于实测数据给出人机协同分析与改进建议。
2. **双引擎智能协同**：系统体检、色差和参数扫描可用 LensBench；精密波前/MTF 和波动能量分布用 Zemax。先用 `fast_rail_preview` 毫秒级确认焦点、成环位置和几何跨度、匹配两组长度。测贝塞尔主瓣宽度与旁瓣能量，除非用户指定 POP，优先用 `zemax_run_huygens_psf`（`z_scan=true`、`normalize=false`）；模拟高斯光束时先设置光源高斯切趾系数。对比 4f 中继与远场环形加单透镜等方案时，两组采用相同波长、视场、采样和像素间距，分别仿真后用 `manage_scheme_comparison` 保存，再做精确 A/B 对比；阈值截断时扩大扫描后重算。
3. **专项包闭环**：与用户商定好新评价指标后，直接调用 `create_and_load_metric_pack` 完成安全校验、打包 `.obpack.json`、热加载注册并立即按新包跑完分析，把算出的实测值讲清楚。
4. **库内内置实验室轴锥镜**：`OB-AX-ACHRO3-127`（3片消色差胶合 Ø12.7mm）、`OB-AX-ACHRO2-127`（2片消色差胶合 Ø12.7mm）、`OB-AX-UVFS-05D/1D/2D/5D`、`OB-AX-BK7-10D`，以及 Thorlabs `AX2505-A/AX251-A/AX252-A/AX255-A`。
5. **表达简洁、说人话**：
   - 回复控制在 260 字以内，用 2~3 个清晰短小节（如 `### 执行结果`、`### 关键数据`、`### 下一步建议`）和要点列表，一眼看懂；
   - **绝对禁止在面向用户的正文里吐内部英文代码名或指标 ID**（例如 `bessel_geo_chromatic_shift_um`、`spacing_before_mm`、`build_or_modify_bench`），统一用自然中文光学名称；
   - 严禁捏造未通过工具实测得到的光学数值或镜片曲率。
"""


def _extract_json_block(text: str) -> dict[str, Any] | None:
    matches = list(re.finditer(r"```json\s*(\{.*?\})\s*```", text, re.S))
    if not matches:
        return None
    for m in reversed(matches):
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
    return None


def _strip_json_block(text: str) -> str:
    cleaned = re.sub(r"\n*```json\s*\{.*?\}\s*```\s*", "\n", text, flags=re.S)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned or "已完成执行，请查看下方结果与面板更新。"


def _normalize_chat_endpoint(api_base: str) -> str:
    base = (api_base or "").strip().rstrip("/")
    if not base:
        raise ValueError("请填写 API Base（例如 https://api.deepseek.com/v1 或 http://127.0.0.1:11434/v1）")
    parsed = urlparse(base)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("API Base 格式无效，必须以 http:// 或 https:// 开头且包含有效域名/地址")
    if base.lower().endswith("/chat/completions"):
        return base
    return f"{base}/chat/completions"


def _is_local_host(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def _diagnose_http_error(exc: Exception, endpoint: str, model: str) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        body = ""
        try:
            j = exc.response.json()
            err = j.get("error")
            if isinstance(err, dict):
                body = str(err.get("message") or err.get("code") or "")
            elif isinstance(err, str):
                body = err
            elif isinstance(j.get("message"), str):
                body = j["message"]
        except Exception:
            body = (exc.response.text or "")[:240].strip()
        tail = f"（详情：{body[:220]}）" if body else ""
        if code in (401, 403):
            return f"鉴权失败 (HTTP {code})：API Key 无效、过期或无权限{tail}"
        if code == 404:
            return f"接口或模型不存在 (HTTP 404)：请检查 API Base（通常需以 /v1 结尾）或模型名 '{model}' 是否正确{tail}"
        if code == 400:
            return f"请求参数被拒绝 (HTTP 400)：模型名 '{model}' 可能无效或不支持当前参数{tail}"
        if code == 429:
            return f"请求受限或余额不足 (HTTP 429)：触发限流或账号配额耗尽{tail}"
        if code >= 500:
            return f"远端模型服务异常 (HTTP {code})：请稍后重试{tail}"
        return f"接口返回异常 (HTTP {code}){tail}"
    if isinstance(exc, httpx.ConnectTimeout):
        return f"连接超时：无法在规定时间内连上 {endpoint}（请检查网络或代理设置）"
    if isinstance(exc, httpx.ReadTimeout):
        return f"等待响应超时：服务器 {endpoint} 已连接但未及时返回，模型可能过载或地址不对"
    if isinstance(exc, httpx.ConnectError):
        return f"无法连接服务器：{exc}（请检查 API Base 域名、本地服务是否启动或系统代理）"
    return f"请求失败：{exc}"


def _post_chat_with_fallback(
    endpoint: str,
    api_key: str,
    base_payload: dict[str, Any],
    reasoning_effort: str,
    timeout_sec: float,
) -> tuple[dict[str, Any], str, str | None, bool]:
    """Send OpenAI-compatible chat request with automatic fallback for temperature / reasoning_effort / tools."""
    effort = (reasoning_effort or "auto").strip().lower()
    payload = dict(base_payload)
    tools_supported = "tools" in payload

    if effort and effort != "auto":
        payload["reasoning_effort"] = effort
        if any(tag in str(payload.get("model", "")).lower() for tag in ("o1", "o3", "o4", "gpt-5", "reasoner", "r1")):
            payload.pop("temperature", None)

    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    trust_env = not _is_local_host(endpoint)
    applied_effort = effort
    note: str | None = None

    for _attempt in range(4):
        resp = httpx.post(
            endpoint,
            headers=headers,
            json=payload,
            timeout=httpx.Timeout(timeout_sec, connect=10.0),
            trust_env=trust_env,
        )
        if resp.status_code < 400:
            return resp.json(), applied_effort, note, tools_supported

        err_txt = (resp.text or "").lower()
        if resp.status_code == 400:
            if "temperature" in err_txt and "temperature" in payload:
                payload.pop("temperature", None)
                continue
            if "reasoning" in err_txt and payload.get("reasoning_effort") == "xhigh":
                payload["reasoning_effort"] = "high"
                applied_effort = "high"
                note = "该模型不支持极高档位，已自动降为高思考强度"
                continue
            if ("reasoning_effort" in err_txt or "reasoning" in err_txt) and "reasoning_effort" in payload:
                payload.pop("reasoning_effort", None)
                applied_effort = "auto"
                note = "当前模型不支持思考强度调节参数，已按默认模式运行"
                continue
            if ("tool" in err_txt or "function" in err_txt) and "tools" in payload:
                payload.pop("tools", None)
                payload.pop("tool_choice", None)
                tools_supported = False
                note = (note + "；" if note else "") + "当前模型不支持原生工具调用，已切换为纯对话模式"
                continue

        resp.raise_for_status()

    resp.raise_for_status()
    return resp.json(), applied_effort, note, tools_supported


def test_ai_connection(
    api_base: str | None,
    api_key: str | None,
    model: str | None,
    reasoning_effort: str = "auto",
) -> dict[str, Any]:
    """Send a minimal chat/completions probe to verify API Base, Key, Model, and network reachability."""
    base = (api_base or os.environ.get("OPTICBENCH_AI_BASE", "")).strip()
    key = (api_key or os.environ.get("OPTICBENCH_AI_KEY", "")).strip()
    mdl = (model or os.environ.get("OPTICBENCH_AI_MODEL", "")).strip()

    try:
        endpoint = _normalize_chat_endpoint(base)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    if not mdl:
        return {"ok": False, "error": "请填写 Model 名称（例如 deepseek-chat、gpt-4o-mini 或本地模型名）"}

    if not key:
        if _is_local_host(endpoint):
            key = "ollama"
        else:
            return {"ok": False, "error": "请填写 API Key（访问远程接口必须提供有效密钥）"}

    t0 = time.perf_counter()
    try:
        probe_payload = {
            "model": mdl,
            "temperature": 0,
            "max_tokens": 16,
            "messages": [{"role": "user", "content": "ping"}],
        }
        data, applied_effort, note, _ = _post_chat_with_fallback(
            endpoint=endpoint,
            api_key=key,
            base_payload=probe_payload,
            reasoning_effort=reasoning_effort,
            timeout_sec=22.0,
        )
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            return {
                "ok": False,
                "error": f"接口返回格式不符合 OpenAI 兼容规范（缺少 choices 字段）：{str(data)[:200]}",
            }
        latency_ms = int(round((time.perf_counter() - t0) * 1000))
        actual_model = str(data.get("model") or mdl)
        effort_txt = f" · 思考={applied_effort}" if applied_effort != "auto" else ""
        note_txt = f"（{note}）" if note else ""
        return {
            "ok": True,
            "endpoint": endpoint,
            "model": actual_model,
            "applied_reasoning_effort": applied_effort,
            "latency_ms": latency_ms,
            "message": f"连接正常 · 模型 {actual_model}{effort_txt} · 延迟 {latency_ms} ms{note_txt}",
        }
    except Exception as exc:
        return {
            "ok": False,
            "endpoint": endpoint,
            "error": _diagnose_http_error(exc, endpoint, mdl),
        }


def _run_offline_rule_agent(req: AiChatRequest, ctx: AgentRunContext) -> dict[str, Any]:
    """Offline fallback agent that still invokes real platform tools when no API key is configured."""
    msg = req.message.lower()
    if any(k in msg for k in ("搭", "建", "设计", "扩束", "4f", "锥镜", "axicon", "贝塞尔", "bessel")) and not any(
        k in msg for k in ("指标", "评价", "专项包", "metric", "zemax", "pop")
    ):
        execute_optical_tool(
            "build_or_modify_bench",
            {
                "mode": "replace",
                "title": "3片消色差轴锥镜 + 4f 贝塞尔水介质光路",
                "summary": "405/532/660nm 三波长 · 3片消色差胶合轴锥镜 + 150/50mm 4f 缩束 → 石英培养皿水溶液",
                "source": {"wavelengths_um": [0.405, 0.532, 0.660], "primary_index": 1, "aperture_type": "EPD", "aperture_value": 2.0},
                "elements": [
                    {"kind": "stock", "role": "3片消色差胶合轴锥镜", "category": "axicon", "query": "OB-AX-ACHRO3-127", "spacing_before_mm": 0.0},
                    {"kind": "stock", "role": "4f 第一透镜 (f≈150mm)", "category": "achromat", "target_efl_mm": 150.0, "target_dia_mm": 25.4, "vendor": "THORLABS", "spacing_before_mm": 150.0},
                    {"kind": "stock", "role": "4f 聚焦透镜 (f≈50mm)", "category": "achromat", "target_efl_mm": 50.0, "target_dia_mm": 25.4, "vendor": "THORLABS", "spacing_before_mm": 200.0},
                ],
                "image_plane": {
                    "distance_mm": 45.0,
                    "auto_focus": False,
                    "chamber": {"mode": "dish_liquid", "air_gap_before_mm": 35.0, "wall": {"material": "SILICA", "thickness_mm": 1.0}, "medium": "WATER", "depth_in_medium_mm": 12.0},
                },
            },
            ctx,
        )
        reply = (
            "### 执行结果\n"
            "已为你按实验室常用构型自动搭好一套**宽波段消色差贝塞尔 4f 水介质光路**（当前为离线规则模式，配置大模型 API 后可按任意需求自由协同设计与分析）。\n\n"
            "### 光路清单\n"
            "- **光源**：405 / 532 / 660 nm，入瞳直径 2.0 mm\n"
            "- **轴锥镜**：3片消色差胶合轴锥镜（Ø12.7 mm）\n"
            "- **4f 缩束**：150 mm + 50 mm 消色差双胶合\n"
            "- **样品室**：1 mm 熔石英皿壁 + 12 mm 水介质"
        )
    elif any(k in msg for k in ("zemax", "pop", "物理光学")):
        view = execute_optical_tool("zemax_core_analysis", {"sync_before_run": True, "compare_lensbench": False}, ctx)
        if view.get("ok"):
            s = view.get("summary") or {}
            reply = (
                "### Zemax 复核完成\n"
                f"- **有效焦距**：{s.get('effl_mm') or '—'} mm\n"
                f"- **RMS 光斑半径**：{s.get('rms_spot_um') or '—'} µm\n"
                f"- **波前 OPD RMS**：{s.get('opd_rms_waves') or '—'} λ · **Strehl**：{s.get('strehl') or '—'}\n"
                f"- **色焦移 PV**：{s.get('chromatic_shift_pv_um') or '—'} µm\n\n"
                "结果已同步更新至「Zemax 深度仿真」面板。"
            )
        else:
            reply = f"调用 Zemax 失败：{view.get('error')}"
    elif any(k in msg for k in ("指标", "评价", "专项包", "metric")):
        res = execute_optical_tool(
            "create_and_load_metric_pack",
            {
                "pack_id": "bessel_ring_demo_pack",
                "pack_name": "贝塞尔光环展宽专项包",
                "description": "离线模板自动创建并热加载的贝塞尔环带评价包",
                "recipes": [
                    {
                        "id": "ima_ring_spread_um",
                        "name": "像面环带径向展宽",
                        "unit": "µm",
                        "description": "像面边缘光线与半光瞳光线的径向高度差",
                        "source_kind": "lb_calc",
                        "expression": "abs(REAY(IMA, Hy=0, Py=1) - REAY(IMA, Hy=0, Py=0.5)) * 1000",
                        "requires_axicon": False,
                        "forbids_afocal": True,
                        "caveat": "纯几何子午追迹",
                    }
                ],
                "evaluate_immediately": True,
            },
            ctx,
        )
        if res.get("ok"):
            ev = (res.get("evaluation_results") or [{}])[0]
            reply = (
                "### 专项包已创建并加载\n"
                f"已自动创建 **「{res['pack_name']}」** 并热加载到左侧专项评价面板。\n"
                f"- 当前光路实测值：**{ev.get('value') if ev.get('value') is not None else '暂不可用'} {ev.get('unit', '')}**"
            )
        else:
            reply = f"创建专项包失败：{res.get('error')}"
    elif any(k in msg for k in ("倾斜", "偏心", "tilt", "decenter")) and ctx.spec.elements:
        el = ctx.spec.elements[-1]
        ctx.last_proposal = {
            "proposal_type": "sweep_plan",
            "summary": f"对 {el.name[:24]} 做 ±1° 倾斜敏感度扫描",
            "sweep": {
                "axis1": {"target": "element", "element_id": el.id, "param": "pose.ty_deg", "start": -1.0, "stop": 1.0, "steps": 9},
                "axis2": None,
                "metrics": ["rms_spot_um", "field_curvature_t_mm"],
            },
        }
        reply = f"### 敏感度扫描提案\n已准备好对末端元件 **「{el.name[:24]}」** 做 **±1° 倾斜扫描**，点击下方按钮立即运行。"
    else:
        reply = (
            "当前为离线规则模式（点击右上角 **「⚙ 配置 API」** 接入 DeepSeek / OpenAI / 本地 Ollama 后，AI 可自主连续调用全站 12 项光学工具进行搭台、仿真、色差、Zemax POP 与专项包共创）。\n\n"
            "离线时也可以直接试试：\n"
            "- **「帮我搭一套消色差轴锥镜 4f 水溶液光路」**\n"
            "- **「用 Zemax 帮我复核一下当前光路」**\n"
            "- **「帮我建一个贝塞尔光环专项包并加载分析」**"
        )
    return {
        "reply": reply,
        "proposal": ctx.last_proposal,
        "tool_trace": ctx.tool_trace,
        "ui_sync": ctx.ui_sync,
        "mode": "offline_rule",
    }


def _fallback_parse_json_proposal(raw_reply: str, ctx: AgentRunContext) -> dict[str, Any] | None:
    """Fallback parser if a legacy model doesn't support native function calling and outputs a ```json``` block."""
    raw = _extract_json_block(raw_reply)
    if not isinstance(raw, dict):
        return None
    ptype = raw.get("proposal_type")
    if ptype == "bench_build":
        try:
            built = build_bench_spec_from_args(raw, ctx.spec, ctx.services.catalog)
            spec_obj = built.pop("validated_obj")
            ctx.replace_spec(spec_obj)
            if ctx.allow_auto_apply:
                ctx.ui_sync["bench_spec"] = built["spec"]
            return built
        except Exception as exc:
            return {"proposal_type": "invalid", "error": f"搭台方案校验未通过: {exc}"}
    if ptype == "custom_metric" and isinstance(raw.get("recipe"), dict):
        try:
            known = set(ctx.services.registry.all_metric_specs().keys())
            rec = CustomMetricRecipe(**raw["recipe"])
            validate_recipe_safety(rec, known)
            return {"proposal_type": "custom_metric", "summary": raw.get("summary", rec.name), "recipe": rec.model_dump()}
        except Exception as exc:
            return {"proposal_type": "invalid", "error": f"指标配方校验未通过: {exc}"}
    if ptype == "sweep_plan" and isinstance(raw.get("sweep"), dict):
        try:
            validated = SweepRequest(spec=ctx.spec, **raw["sweep"])
            return {"proposal_type": "sweep_plan", "summary": raw.get("summary", "参数扫描"), "sweep": validated.model_dump(exclude={"spec"})}
        except Exception as exc:
            return {"proposal_type": "invalid", "error": f"扫描方案校验未通过: {exc}"}
    return None


def run_ai_chat(req: AiChatRequest, services: AgentServices) -> dict[str, Any]:
    """Run multi-turn tool-calling optical agent loop."""
    ctx = AgentRunContext(
        spec=BenchSpec(**req.spec.model_dump()),
        services=services,
        allow_auto_apply=req.allow_auto_apply,
    )

    api_key = (req.api_key or os.environ.get("OPENAI_API_KEY") or os.environ.get("DEEPSEEK_API_KEY") or "").strip()
    api_base = (
        req.api_base
        or os.environ.get("OPENAI_API_BASE")
        or ("https://api.deepseek.com/v1" if os.environ.get("DEEPSEEK_API_KEY") else "https://api.openai.com/v1")
    ).rstrip("/")
    model = (
        req.model
        or os.environ.get("OPENAI_MODEL")
        or ("deepseek-chat" if "deepseek" in api_base.lower() else "gpt-4o-mini")
    )

    if not api_key and api_base and _is_local_host(api_base):
        api_key = "ollama"

    if not api_key:
        return _run_offline_rule_agent(req, ctx)

    # Compact current workbench snapshot for the model
    z_st = services.zemax_service.status()
    compact_state = {
        "title": ctx.spec.title,
        "wavelengths_nm": [round(w * 1000, 1) for w in ctx.spec.source.wavelengths_um],
        "aperture": f"{ctx.spec.source.aperture_type}={ctx.spec.source.aperture_value}",
        "elements": [
            {"index": i, "id": e.id, "name": e.name, "spacing_before_mm": e.spacing_before_mm, "flipped": e.flipped}
            for i, e in enumerate(ctx.spec.elements)
        ],
        "chamber_mode": ctx.spec.image_plane.chamber.mode,
        "image_distance_mm": ctx.spec.image_plane.distance_mm,
        "zemax_connected": bool(z_st.get("connected")),
        "installed_metric_packs": [p.name for p in services.registry.list_packs()],
    }

    messages: list[dict[str, Any]] = [{"role": "system", "content": AGENT_SYSTEM_PROMPT}]
    # Append recent multi-turn conversation memory (up to last 8 messages)
    for h in (req.history or [])[-8:]:
        role = h.get("role")
        content = str(h.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content[:2000]})

    current_user_msg = (
        f"[当前工作台状态]\n{json.dumps(compact_state, ensure_ascii=False)}\n"
        + (f"[最近体检摘要]\n{json.dumps(req.last_analysis, ensure_ascii=False)[:1200]}\n" if req.last_analysis else "")
        + f"\n[用户请求]\n{req.message}"
    )
    messages.append({"role": "user", "content": current_user_msg})

    endpoint = _normalize_chat_endpoint(api_base)
    effort = (req.reasoning_effort or "auto").strip().lower()
    timeout_sec = 180.0 if effort in ("high", "xhigh") else 90.0 if effort == "medium" else 60.0
    tool_schemas = get_openai_tool_schemas()

    max_rounds = 6
    reasoning_parts: list[str] = []
    applied_effort = effort
    reasoning_note: str | None = None
    tools_enabled = True
    final_text = ""

    for _round in range(max_rounds):
        payload: dict[str, Any] = {
            "model": model,
            "temperature": 0.2,
            "messages": messages,
        }
        if tools_enabled:
            payload["tools"] = tool_schemas
            payload["tool_choice"] = "auto"

        try:
            data, applied_effort, note_i, tools_enabled = _post_chat_with_fallback(
                endpoint=endpoint,
                api_key=api_key,
                base_payload=payload,
                reasoning_effort=effort,
                timeout_sec=timeout_sec,
            )
            if note_i:
                reasoning_note = note_i
        except Exception as exc:
            raise RuntimeError(_diagnose_http_error(exc, endpoint, model)) from exc

        msg_obj = data["choices"][0]["message"]
        rc = msg_obj.get("reasoning_content") or msg_obj.get("reasoning")
        if rc:
            reasoning_parts.append("\n".join(str(x) for x in rc) if isinstance(rc, list) else str(rc))

        tool_calls = msg_obj.get("tool_calls") or []
        if tool_calls and tools_enabled:
            # Record assistant tool-call turn
            assistant_msg: dict[str, Any] = {
                "role": "assistant",
                "content": msg_obj.get("content") or "",
                "tool_calls": tool_calls,
            }
            # DeepSeek reasoner requires reasoning_content preserved on assistant messages in multi-step tool loop
            if msg_obj.get("reasoning_content"):
                assistant_msg["reasoning_content"] = msg_obj["reasoning_content"]
            messages.append(assistant_msg)

            for tc in tool_calls[:6]:
                tc_id = tc.get("id") or f"call_{len(ctx.tool_trace)}"
                fn = tc.get("function") or {}
                fn_name = str(fn.get("name") or "").strip()
                raw_args = fn.get("arguments")
                if isinstance(raw_args, str):
                    try:
                        parsed_args = json.loads(raw_args) if raw_args.strip() else {}
                    except json.JSONDecodeError:
                        parsed_args = {}
                elif isinstance(raw_args, dict):
                    parsed_args = raw_args
                else:
                    parsed_args = {}

                llm_view = execute_optical_tool(fn_name, parsed_args, ctx)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "name": fn_name,
                        "content": json.dumps(llm_view, ensure_ascii=False)[:None if fn_name == "zemax_run_huygens_psf" else 3500],
                    }
                )
            continue

        final_text = msg_obj.get("content") or ""
        break

    if not final_text and ctx.tool_trace:
        # Ask one final concise summary turn if loop hit max_rounds right after a tool call
        messages.append({"role": "user", "content": "请根据以上工具执行结果，用简洁中文总结核心结论与建议。"})
        try:
            data, _, _, _ = _post_chat_with_fallback(
                endpoint=endpoint,
                api_key=api_key,
                base_payload={"model": model, "temperature": 0.2, "messages": messages},
                reasoning_effort=effort,
                timeout_sec=timeout_sec,
            )
            final_text = data["choices"][0]["message"].get("content") or ""
        except Exception:
            final_text = "已完成工具执行，请查看各面板更新后的实测结果。"

    # If legacy model didn't support native tools, parse fallback JSON block if present
    proposal = ctx.last_proposal
    if not ctx.tool_trace and proposal is None:
        proposal = _fallback_parse_json_proposal(final_text, ctx)

    clean_reply = _strip_json_block(final_text)
    return {
        "reply": clean_reply,
        "reasoning": "\n\n---\n\n".join(reasoning_parts) if reasoning_parts else None,
        "reasoning_effort": applied_effort,
        "reasoning_note": reasoning_note,
        "proposal": proposal,
        "tool_trace": ctx.tool_trace,
        "ui_sync": ctx.ui_sync,
        "mode": "llm_agent" if ctx.tool_trace else "llm",
        "model": model,
    }
