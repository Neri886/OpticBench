"""Built-in AI optical assistant with strict structured-proposal guardrails."""

from __future__ import annotations

import json
import os
import re
from typing import Any

import httpx

from .catalog import CatalogDB
from .metrics import CustomMetricRecipe, MetricRegistry
from .metrics.custom_store import validate_recipe_safety
from .models import AiChatRequest, BenchSpec, SweepRequest

SYSTEM_PROMPT = """你是 OpticBench 实验室光学搭台与仿真助手。
规则（必须严格遵守）：
1. 你不能凭空捏造真实厂商镜片的曲率半径或光学数值；引用历史指标时必须基于用户上下文给出的实测数据和 evidence_ids。
2. 当用户想搭建/修改光路、定制扫描分析、或**讨论并新增专用评价指标**时，请先用简洁中文解释光学物理思路，然后在回复末尾附一个 ```json ... ``` 代码块，格式三选一：
   - 类型 A（推荐扫描任务）：
     {"proposal_type": "sweep_plan", "summary": "...", "sweep": {"axis1": {"target": "element|source|chamber|image_plane", "element_id": "el_1", "param": "pose.ty_deg", "start": -1.0, "stop": 1.0, "steps": 11}, "axis2": null, "metrics": ["rms_spot_um", "bessel_geo_span_mm"]}}
   - 类型 B（从库中检索推荐元件）：
     {"proposal_type": "catalog_suggest", "summary": "...", "queries": [{"category": "plano_convex", "target_efl_mm": 100, "target_dia_mm": 12.7, "role": "准直镜"}]}
   - 类型 C（共创受限声明式自定义指标配方，用户试算验真后可一键加入面板并打包为专项包）：
     {"proposal_type": "custom_metric", "summary": "...", "recipe": {"id": "my_metric_id", "name": "中文指标名", "unit": "mm", "description": "物理含义说明", "source_kind": "lb_calc|formula", "expression": "abs(REAY(IMA, Hy=0, Py=1) - REAY(IMA, Hy=0, Py=0.5))", "requires_axicon": false, "forbids_afocal": true, "caveat": "边界提醒"}}
3. 可用扫描 param 白名单：
   - element: spacing_before_mm, pose.dx_mm, pose.dy_mm, pose.tx_deg, pose.ty_deg, pose.tz_deg, params.f_mm, params.base_angle_deg
   - source: wavelength_um, aperture_value, object_distance_mm
   - chamber: air_gap_before_mm, wall.thickness_mm, wall.tilt_x_deg, wall.tilt_y_deg, custom_medium_nd, depth_in_medium_mm
   - image_plane: distance_mm
4. 若编写 `source_kind="formula"` 的自定义指标，只能引用当前已注册的 metric_id 做安全四则/数学函数运算（如 `bessel_geo_span_mm / (bessel_cone_angle_deg + 0.001)`）；若用 `lb_calc`，仅允许白名单 LensBench 操作数（REAX/REAY/REAZ/OPDC/EFFL/BFL/RSCE/SPHA/COMA/ASTI/FCUR/DIST/LACL/AXCL 等）。
"""


def _extract_json_block(text: str) -> dict[str, Any] | None:
    m = re.search(r"```json\s*(\{.*?\})\s*```", text, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except json.JSONDecodeError:
        return None


def _validate_proposal(
    raw: dict[str, Any] | None,
    spec: BenchSpec,
    catalog: CatalogDB,
    registry: MetricRegistry | None = None,
) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    known_metrics = set(registry.all_metric_specs().keys()) if registry else set()
    ptype = raw.get("proposal_type")

    if ptype == "custom_metric" and isinstance(raw.get("recipe"), dict):
        try:
            rec = CustomMetricRecipe(**raw["recipe"])
            validate_recipe_safety(rec, known_metrics)
            return {
                "proposal_type": "custom_metric",
                "summary": raw.get("summary", f"新增自定义指标：{rec.name}"),
                "recipe": rec.model_dump(),
            }
        except Exception as exc:
            return {"proposal_type": "invalid", "error": f"AI 指标配方未通过安全校验: {exc}"}

    if ptype == "sweep_plan" and isinstance(raw.get("sweep"), dict):
        sw = dict(raw["sweep"])
        metrics = [m for m in sw.get("metrics", []) if (not known_metrics or m in known_metrics)]
        if not metrics:
            metrics = ["rms_spot_um"]
        sw["metrics"] = metrics
        try:
            validated = SweepRequest(spec=spec, **sw)
            return {
                "proposal_type": "sweep_plan",
                "summary": raw.get("summary", "AI 推荐扫描方案"),
                "sweep": validated.model_dump(exclude={"spec"}),
            }
        except Exception as exc:
            return {"proposal_type": "invalid", "error": f"AI 扫描方案未通过安全校验: {exc}"}

    if ptype == "catalog_suggest" and isinstance(raw.get("queries"), list):
        resolved = []
        for q in raw["queries"][:6]:
            hits = catalog.search(
                category=q.get("category"),
                target_efl_mm=q.get("target_efl_mm"),
                target_dia_mm=q.get("target_dia_mm"),
                limit=3,
            )
            resolved.append({"role": q.get("role", "光学元件"), "query": q, "candidates": hits})
        return {
            "proposal_type": "catalog_suggest",
            "summary": raw.get("summary", "AI 元件库匹配推荐"),
            "groups": resolved,
        }
    return None


def run_ai_chat(req: AiChatRequest, catalog: CatalogDB, registry: MetricRegistry | None = None) -> dict[str, Any]:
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

    if not api_key:
        msg = req.message.lower()
        proposal = None
        if any(k in msg for k in ("指标", "评价", "贝塞尔", "bessel", "光环", "metric")):
            proposal = _validate_proposal(
                {
                    "proposal_type": "custom_metric",
                    "summary": "新增自定义指标：像面 1.0 与 0.5 光瞳光线高度差（用于衡量轴锥环带径向展宽）",
                    "recipe": {
                        "id": "ima_ring_spread_um",
                        "name": "像面环带径向展宽 (Py=1 vs 0.5)",
                        "unit": "µm",
                        "description": "像面上边缘光线 (Py=1) 与半光瞳光线 (Py=0.5) 高度差的绝对值，用于快速监测轴锥光环展宽",
                        "source_kind": "lb_calc",
                        "expression": "abs(REAY(IMA, Hy=0, Py=1) - REAY(IMA, Hy=0, Py=0.5)) * 1000",
                        "requires_axicon": False,
                        "forbids_afocal": True,
                        "caveat": "纯几何子午追迹，未含衍射干涉主瓣",
                    },
                },
                req.spec,
                catalog,
                registry,
            )
            reply = (
                "当前尚未配置大模型 API Key（点击右上角「配置 API」填入 DeepSeek / OpenAI / Ollama 即可自由讨论指标）。\n\n"
                "我先按内置光学模板为你生成了一个可试算的自定义指标配方：**像面环带径向展宽 (`ima_ring_spread_um`)**。\n"
                "点击下方按钮试算验真并加入「我的自定义指标」后，就可以点 **「📦 转为专项指标包」** 导出成 `.obpack.json` 或开源 `.py` 插件！"
            )
        elif any(k in msg for k in ("倾斜", "偏心", "tilt", "decenter")) and req.spec.elements:
            target_el = req.spec.elements[-1]
            proposal = _validate_proposal(
                {
                    "proposal_type": "sweep_plan",
                    "summary": f"对 {target_el.name[:28]} 做 Y 轴倾斜 (-1° ~ +1°) 扫描，观察点列图与场曲变化",
                    "sweep": {
                        "axis1": {
                            "target": "element",
                            "element_id": target_el.id,
                            "param": "pose.ty_deg",
                            "start": -1.0,
                            "stop": 1.0,
                            "steps": 11,
                        },
                        "metrics": ["rms_spot_um", "field_curvature_t_mm"],
                    },
                },
                req.spec,
                catalog,
                registry,
            )
            reply = (
                "当前尚未配置大模型 API Key。\n\n"
                f"已为你准备好扫描提案：**扫描 `{target_el.id}` 倾斜 ±1° 对 RMS 光斑和场曲的影响**，点击下方即可运行。"
            )
        elif any(k in msg for k in ("皿", "水", "溶液", "折射率", "chamber", "water")):
            proposal = _validate_proposal(
                {
                    "proposal_type": "sweep_plan",
                    "summary": "扫描溶液折射率 (1.333 水 ~ 1.52 透明化试剂) 对点列斑与交汇区的影响",
                    "sweep": {
                        "axis1": {
                            "target": "chamber",
                            "param": "custom_medium_nd",
                            "start": 1.333,
                            "stop": 1.52,
                            "steps": 10,
                        },
                        "metrics": ["rms_spot_um", "bfl_mm"],
                    },
                },
                req.spec,
                catalog,
                registry,
            )
            reply = (
                "当前尚未配置大模型 API Key。\n\n"
                "已为你生成样品环境扫描提案：**扫描溶液折射率 `n = 1.333 → 1.52`**。"
            )
        else:
            reply = (
                "当前尚未配置大模型 API Key。点击本栏右上角「配置 API」填入任意 OpenAI 兼容接口（DeepSeek / OpenAI / Ollama）即可自由讨论搭光路、定制评价指标并一键打包成专项指标包。\n\n"
                "未配置时，可直接发送含「评价指标 / 贝塞尔」「偏心/倾斜」「溶液/折射率」的指令试用内置快捷提案。"
            )
        return {"reply": reply, "proposal": proposal, "mode": "offline_rule"}

    # Build compact optical context + registered metrics list for LLM
    registered_metrics = [
        {"id": s.id, "pack": s.pack, "name": s.name, "unit": s.unit}
        for s in (registry.all_metric_specs().values() if registry else [])
    ]
    compact_spec = {
        "source": req.spec.source.model_dump(),
        "elements": [
            {
                "id": e.id, "name": e.name, "kind": e.kind, "fidelity": e.fidelity,
                "spacing_before_mm": e.spacing_before_mm, "flipped": e.flipped,
                "pose": e.pose.model_dump(),
            }
            for e in req.spec.elements
        ],
        "image_plane": req.spec.image_plane.model_dump(),
    }
    user_payload = (
        f"当前光路配置:\n```json\n{json.dumps(compact_spec, ensure_ascii=False)}\n```\n"
        f"当前已注册指标列表:\n```json\n{json.dumps(registered_metrics, ensure_ascii=False)}\n```\n"
        + (
            f"最近一次真实仿真摘要:\n```json\n{json.dumps(req.last_analysis, ensure_ascii=False)[:2500]}\n```\n"
            if req.last_analysis
            else ""
        )
        + f"\n用户请求：{req.message}"
    )

    resp = httpx.post(
        f"{api_base}/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={
            "model": model,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_payload},
            ],
        },
        timeout=60.0,
    )
    resp.raise_for_status()
    data = resp.json()
    reply_text = data["choices"][0]["message"]["content"]
    raw_prop = _extract_json_block(reply_text)
    validated_prop = _validate_proposal(raw_prop, req.spec, catalog, registry)
    return {
        "reply": reply_text,
        "proposal": validated_prop,
        "mode": "llm",
        "model": model,
    }
