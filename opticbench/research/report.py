"""Read-only research history and self-contained evidence exports."""

import json
import tempfile
import zipfile

from . import store


def recent(projects, pid):
    parent = projects._dir(pid) / "research"
    if parent.resolve() != parent:
        raise ValueError("无效实验目录")
    items = sorted(
        parent.glob("*/manifest.json"), key=lambda p: p.stat().st_mtime, reverse=True
    )
    for p in items[:20]:
        yield store.load(store.directory(projects, pid, p.parent.name))


def brief(s):
    c = s["contract"]
    lines = [
        f"实验 {s['id']} · {s['phase']}",
        c["question"],
        "假设：" + c["hypothesis"],
        "控制：" + c["controls"],
        "指标：" + c["metric"] + " (" + c["unit"] + ")",
        f"后端 {c['backend']} {s['version']} · 调用 {s['calls']}/{c['plane_budget']} 面",
        "基线 " + s["baseline"],
        "测法 " + str(s.get("probe", "未运行")),
        "Z 偏移以 mm 为单位；横向坐标以 µm 为单位；不作绝对功率标定。调焦规则："
        + c.get("focus", "fixed")
        + "；固定探测器联动："
        + str(c.get("fixed_detector", False)),
        "历史快照，不代表当前画布或实测结果。",
        "采集："
        + str(c.get("propagation", "huygens"))
        + " · "
        + str(c["axis"])
        + " · z/mm="
        + str(c["z_mm"]),
        "约定指纹："
        + s.get("revision", "legacy")
        + " · 引擎秒数 "
        + str(round(s.get("elapsed", 0), 2)),
        "上一修订："
        + (c.get("parent_id") or "无")
        + " · 发布："
        + str(s.get("published") or "无"),
        "判据：绝对容差 "
        + str(c["atol"])
        + "；相对容差 "
        + str(c["rtol"])
        + "；边缘能量上限 "
        + str(c["max_edge"]),
        "复算：按清单核对分片 SHA256 → 禁用 pickle 加载 → 按 z 堆叠 intensity，保留 x_um、y_um、z_mm 和可选 rays → 审阅后用同依赖沙箱运行 probe.py.txt。",
    ]
    lines.append(f"evidence_count: {len(s.get('evidence_registry', {}))} · claims:")
    for claim in s.get("claims", {}).values():
        lines.append(f"[{claim['status']}] {claim['statement']} · {claim.get('invalidated_by') or ''}")
    for event in s["events"]:
        if event.get("failures"):
            lines.append("历史未过：" + str(event["failures"][:6]))
        if event.get("standards"):
            lines.append("合成对照：" + str(event["standards"]))
    if s.get("error"):
        lines.append("异常：" + s["error"])
    verdict = s.get("verdict")
    if verdict:
        lines.extend(
            [
                "主张编号：" + str(verdict.get("claim_id")),
                "反例：" + str(verdict.get("objections")),
                "对照与数值漂移：" + str(verdict.get("effects")),
            ]
        )
        lines.extend(
            ["待审主张：" + verdict["claim"], "复核意见：" + verdict["review"]]
        )
    if not verdict or not verdict["passed"] or s["phase"] != "reviewed":
        lines.append("证据不足或尚未完成复核，禁止作为已验收结论。")
    for row in s["results"].values():
        lines.append(
            f"{row['value']} · F{row['field']} W{row['wave']} · {row['metric']:.8g} {c['unit']} · {row['dataset_id']}"
        )
    for key in ("comparison_summary", "diagnostics_summary"):
        if key in s:
            lines.append(key + ": " + json.dumps(s[key], ensure_ascii=False))
    return "\n".join(lines)


def archive(root):
    s = store.load(root)
    out = tempfile.SpooledTemporaryFile(max_size=4 << 20)
    try:
        with zipfile.ZipFile(out, "w") as z:
            z.writestr("report.txt", brief(s))
            z.writestr("manifest.json", json.dumps(s, ensure_ascii=False, indent=2))
            if s.get("published"):
                for name in ("SKILL.md", "metric.json"):
                    p = root / name
                    if p.resolve() != p or p.stat().st_size > 1 << 20:
                        raise ValueError("无效发布文件")
                    z.write(p, name)
            if s.get("code"):
                z.writestr("probe.py.txt", s["code"])
            for data in s["datasets"].values():
                for ref in data["planes"]:
                    path = store.shard(root, ref["key"])
                    if path.stat().st_size > 2 << 20:
                        raise ValueError("分片超限")
                    raw = path.read_bytes()
                    if store.digest(raw) != ref["checksum"]:
                        raise ValueError("数据损坏")
                    z.writestr(path.name, raw)
        out.seek(0)
        return out
    except Exception:
        out.close()
        raise
