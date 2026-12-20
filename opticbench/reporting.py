"""Offline project reports. Only text cells, never embedded model output or markup."""
import html
import re
from datetime import datetime, timezone

from .models import BenchSpec


def _text(value):
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.7g}"
    if isinstance(value, dict):
        return " · ".join(f"{k}: {_text(v)}" for k, v in value.items() if v is not None)
    if isinstance(value, list):
        return "; ".join(map(_text, value))
    if isinstance(value, bool):
        return "是" if value else "否"
    return str(value)


def _scalars(data, prefix=""):
    for key, value in (data or {}).items():
        if isinstance(value, dict):
            yield from _scalars(value, prefix + key + ".")
        elif isinstance(value, (int, float)):
            yield prefix + key, value


def _metrics(data):
    return " · ".join(f"{key}: {_text(value)}" for key, value in _scalars(data)) or "—"


def _snapshot(row):
    summary = row["summary"]
    custom = []
    for group in ("pack_metrics", "custom_metrics"):
        for key, m in summary.get(group, {}).items():
            custom.append(f"{m.get('label') or key}: {_text(m.get('value'))} {m.get('unit', '')}")
    geometry = summary.get("fast_rail") or {}
    return (row["name"], _metrics(geometry.get("diagnostics", geometry)), summary.get("wave_source"),
            _metrics(summary.get("axial_summary")), _metrics(summary.get("analysis")), " · ".join(custom))


def _sections(state, fast_rail):
    meta, ws = state["meta"], state["workspace"]
    spec = ws.get("bench_spec") or {}
    if spec:
        try:
            spec = BenchSpec.model_validate(spec).model_dump(mode="json")
        except ValueError:
            pass  # Partial prescriptions can still be documented.
    elements = spec.get("elements") or []
    snapshots, kb = state.get("snapshots", []), state.get("memories", [])
    replies = [m["content"] for m in state.get("chat_messages", []) if m.get("role") == "assistant"]
    yield "项目概览", ("项目名称", "说明", "项目 ID", "生成时间 (UTC)", "元件", "快照", "知识", "对话轮数"), [
        (meta["name"], meta.get("description"), meta["id"], datetime.now(timezone.utc).isoformat(timespec="seconds"),
         len(elements), len(snapshots), len(kb), state.get("turn_count", len(replies)))]

    source = spec.get("source") or {}
    yield "光路处方 · Optical Bench", ("光路", "波长 (µm)", "孔径 EPD (mm) / NA / FNO", "视场", "切趾"), [
        (spec.get("title"), source.get("wavelengths_um"),
         f"{source.get('aperture_type', '')} {_text(source.get('aperture_value'))}",
         f"{source.get('field_type', '')} {_text(source.get('fields'))}",
         f"{source.get('apodization_type', '')} {_text(source.get('apodization_factor'))}")]
    yield "元件", ("序号", "名称", "类型", "保真度", "前间距 (mm)", "翻转", "旁路", "位姿"), [
        (i, el.get("name"), el.get("kind"), el.get("fidelity"), el.get("spacing_before_mm"),
         el.get("flipped", False), el.get("bypassed", False), el.get("pose"))
        for i, el in enumerate(elements, 1)]
    plane = spec.get("image_plane") or {}
    yield "成像环境与像面", ("介质 / 样品池", "像距 (mm)", "自动对焦", "传感器"), [
        (plane.get("chamber"), plane.get("distance_mm"), plane.get("auto_focus"), plane.get("sensor"))]

    rail = fast_rail if fast_rail is not None else ws.get("last_fast_rail") or {}
    diag = rail.get("diagnostics", rail)
    yield "几何快轨 · Fast-Rail", ("指标", "值"), [
        (k, v) for k, v in diag.items() if k in ("last_element_name", "status_text")
        or isinstance(v, (int, float)) or v is None] + [
        (key, diag[key]) for key in ("initial_bessel", "ring_zone", "relayed_bessel") if diag.get(key)]

    for title, key in (("LensBench 体检", "last_analysis"), ("Zemax Core 复核", "last_zemax_core")):
        data = ws.get(key)
        if data:
            if key == "last_zemax_core" and (ws.get("ui_state") or {}).get("core_stale"):
                title += "（光路已变更）"
            rows = list(_scalars(data))
            for m in data.get("metric_results") or []:
                if isinstance(m, dict):
                    rows.append((m.get("name") or m.get("id"), f"{_text(m.get('value'))} {m.get('unit', '')}"))
            yield title, ("指标", "值"), rows
            comparison = data.get("comparison") or {}
            if isinstance(comparison, dict) and comparison.get("rows"):
                yield "双引擎对照", ("指标", "单位", "Zemax", "LensBench", "差值", "相对差 (%)"), [
                    (m.get("label") or m.get("key"), m.get("unit"), m.get("zemax"), m.get("lensbench"),
                     m.get("diff"), m.get("rel_pct")) for m in comparison["rows"] if isinstance(m, dict)]

    yield "方案 A/B 对比快照", ("方案", "几何", "引擎", "波动 / Bessel", "成像", "专项与自定义"), [
        _snapshot(row) for row in snapshots]
    yield "项目局部知识库", ("标题", "分类", "标签", "内容"), [
        (m["title"], m.get("category"), " · ".join(m.get("tags", [])), m["content"]) for m in kb]
    summary = (state.get("compaction") or {}).get("summary", "")
    notes = [("滚动摘要", summary)] if summary else []
    notes.extend(("AI", reply) for reply in replies[-6:])
    yield "近期 AI 结论", ("来源", "摘要 / 回复"), [
        (role, text[:2000] + ("…" if len(text) > 2000 else "")) for role, text in notes]


def render_project_report_markdown(full_state, *, fast_rail=None) -> str:
    def line(values):
        cells = [re.sub(r"([\\|`*\[\]])", r"\\\1", html.escape(" ".join(_text(v).splitlines()))) for v in values]
        return "| " + " | ".join(cells) + " |"

    out = ["# OpticBench 项目报告"]
    for title, columns, rows in _sections(full_state, fast_rail):
        out.extend(("", "## " + html.escape(title), "", line(columns), line(["---"] * len(columns))))
        out.extend(line(row) for row in rows)
    return "\n".join(out) + "\n"


def render_project_report_html(full_state, *, fast_rail=None) -> str:
    def cells(tag, values):
        return "<tr>" + "".join(f"<{tag}>{html.escape(_text(v))}</{tag}>" for v in values) + "</tr>"

    out = ["""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>OpticBench 项目报告</title><style>
body{font:14px/1.55 system-ui,sans-serif;color:#183049;max-width:1100px;margin:3em auto;padding:0 2em}
h1{border-bottom:3px solid #087f87}h2{color:#086472;margin:1.6em 0 .5em;break-after:avoid}
table{width:100%;border-collapse:collapse}th,td{border:1px solid #c9d7e1;padding:.55em;
text-align:left;vertical-align:top;white-space:pre-wrap;overflow-wrap:anywhere}
th{background:#eaf4f7}tr{break-inside:avoid}tbody tr:nth-child(even){background:#f7fafc}
@media print{body{margin:0;padding:0;font-size:9pt}thead{display:table-header-group}}
</style></head><body><h1>OpticBench 项目报告</h1>"""]
    for title, columns, rows in _sections(full_state, fast_rail):
        out.append(f"<h2>{html.escape(title)}</h2><table><thead>{cells('th', columns)}</thead><tbody>")
        out.extend(cells("td", row) for row in rows)
        out.append("</tbody></table>")
    return "\n".join(out) + "</body></html>"
