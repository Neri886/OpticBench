"""Offline routing eval, not a physical validation or a model-quality score."""
import argparse
import json
import shutil
import tempfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from opticbench.ai_tools import AgentRunContext
from opticbench.harness import OpticBenchHarness, OpenAICompatibleAdapter
from opticbench.harness.compaction import estimate_tokens
from opticbench.metrics import MetricRegistry
from opticbench.models import AiChatRequest, BenchSpec
from opticbench.projects import ProjectStore
from .tasks import TASKS


def fixture(root):
    projects = ProjectStore(root / "projects")
    services = SimpleNamespace(
        project_store=projects, jobs_root=root, registry=MetricRegistry(root),
        zemax_service=SimpleNamespace(enabled=True, status=lambda: {"connected": False}),
        catalog=SimpleNamespace(search=lambda **kw: [dict(vendor="fixture", part_no="L100",
            category_label=kw.get("category"), name="reference", efl_mm=100, diameter_mm=25, primary_glass="BK7")]),
        sim_service=SimpleNamespace(worker=None, compare_air_vs_chamber=lambda spec: {
            "air": {"summary": {"rms_um": 2}}, "chamber": {"summary": {"rms_um": 4}},
            "delta_chamber_minus_air": {"focus_mm": 0.3}}))
    plugins = root / "plugins"
    plugins.mkdir()
    shutil.copy(Path(__file__).resolve().parents[2] / "plugins/optical_calculator_example.py", plugins)
    with patch("opticbench.literature.search_literature", return_value={"ok": True, "items": [{"id": "fixture:B"}]}), \
         patch("opticbench.literature.fetch_literature", return_value={
             "ok": True, "id": "fixture:B", "content": "Finite aperture limits Bessel range."}):
        return OpticBenchHarness(services, root, root / "state")


def actions(aid):
    def lens(f, spacing=0):
        return dict(kind="paraxial_lens", f_mm=f, spacing_before_mm=spacing)

    def build(*elements, waves=(0.532,)):
        return "build_or_modify_bench", dict(elements=elements, source=dict(wavelengths_um=waves))

    axicon = dict(kind="axicon", base_angle_deg=2)
    return {
        "catalog": ("search_catalog", {"target_efl_mm": 100}),
        "achromat": ("search_catalog", {"category": "achromat"}),
        "lens": build(lens(100)),
        "visible": build(lens(100), waves=(0.486, 0.532, 0.633)),
        "relay": build(axicon, lens(100, 100), lens(50, 150)),
        "misaligned": build(dict(axicon, pose=dict(tx_deg=0.1, dx_mm=0.2)), lens(100, 100), lens(50, 150)),
        "single": build(axicon, lens(50, 150)),
        "sheet_short": build(lens(50), waves=(0.488, 0.561)),
        "sheet_long": build(lens(100), waves=(0.488, 0.561)),
        "preview": ("fast_rail_preview", {}),
        "compare_air_vs_chamber": ("compare_air_vs_chamber", {}),
        "run_chromatic_analysis": ("run_chromatic_analysis", dict(wmin_nm=486, wmax_nm=633, ref_nm=532)),
        "inspect_metric_rules": ("inspect_metric_rules", {"metric_ids": ["effl_mm"]}),
        "list_and_evaluate_metrics": ("list_and_evaluate_metrics", {"evaluate_now": True, "pack_ids": ["general"]}),
        "analyze_lab_beam_image": ("analyze_lab_beam_image", dict(attachment_id=aid, pixel_size_um=2)),
        "search_literature": ("search_literature", {"query": "Bessel"}),
        "fetch_literature": ("fetch_literature", {"identifier": "fixture:B"}),
        "kb_save": ("kb_save", dict(title="Bessel", content="Finite aperture limits Bessel range. Source: fixture:B")),
    }


DEFERRED = {"inspect_metric_rules", "analyze_lab_beam_image", "search_literature", "fetch_literature"}


class ScriptedAdapter(OpenAICompatibleAdapter):
    def __init__(self, plan):
        self.plan = iter(plan)
        self.prefixes = []
        self.discovery = []
        self.pending = None
        self.available = []

    def chat_completion(self, *, messages, tools, **kwargs):
        # Snapshot bytes at send time; retaining dict references would hide mutations.
        self.prefixes.append(tuple(json.dumps(m, ensure_ascii=False).encode() for m in messages))
        if self.pending:
            name, args = self.pending
            found = json.loads(messages[-1]["content"]).get("tools", [])
            self.discovery.append(any(t["name"] == name and t["deferred"] and t["read_only"]
                                      and t["parameters"] for t in found))
            name, args = "invoke_deferred_tool", dict(tool_name=name, arguments=args)
            self.pending = None
        else:
            name, args = next(self.plan, (None, None))
            if name in DEFERRED:
                self.pending = name, args
                name, args = "search_tools", dict(query=name, deferred_only=True)
        msg = {"content": "offline fixture"}
        if name:
            self.available.append(name in {t["function"]["name"] for t in tools})
            msg["tool_calls"] = [dict(id=str(len(self.prefixes)), type="function",
                                      function=dict(name=name, arguments=json.dumps(args)))]
        return dict(choices=[{"message": msg}], usage=dict(prompt_tokens=100, completion_tokens=10,
                    prompt_tokens_details=dict(cached_tokens=40 if len(self.prefixes) > 1 else 0)),
                    _telemetry=dict(ttft_ms=7, latency_ms=13, http_attempts=1))


def denial_check(kernel, ctx):
    child = replace(ctx, subagent_depth=1, allowed_tools=frozenset({"fast_rail_preview"}))
    for name, args in (("fast_rail_preview", {"auto_align_image_plane": True}), ("build_or_modify_bench", {})):
        results = (kernel.execute_tool(name, args, ctx, parallel=True),
                   kernel.execute_tool("invoke_deferred_tool", dict(tool_name=name, arguments=args), ctx),
                   kernel.execute_tool(name, args, child))
        if not all(r.get("denied") and r.get("ok") is False and r.get("deny_code") == "deferred_policy_denied"
                   for r in results):
            return False
    return True


def evaluate(task, root):
    harness = fixture(root)
    k = harness.kernel
    projects = k.services.project_store
    pid = projects.get_active_project_id()
    csv = "\n".join(",".join(str(int(x == y)) for x in range(9)) for y in range(9))
    aid = projects.attachments.upload(pid, "beam.csv", csv.encode())["id"]
    registry = actions(aid)
    plan = [registry[key] for key in task.script]
    expected = [n for name, _ in plan for n in (
        ("search_tools", "invoke_deferred_tool") if name in DEFERRED else (name,))]
    adapter = ScriptedAdapter(plan)
    harness.loop.adapter = adapter
    spec = BenchSpec()
    consistent = denial_check(k, AgentRunContext(spec, k.services, project_id=pid))
    req = AiChatRequest(message=task.prompt, project_id=pid, spec=spec, model="fixture",
                        api_base="http://localhost:1", session_id="eval")
    def seed(event):
        event["run_ctx"].last_huygens = {"axial_summary": {"best_main_lobe_fwhm_um": 5}}

    from opticbench.harness import PluginMeta
    k.register_plugin(PluginMeta("fixture", "simulation fixture"), lambda c: c.on("before_turn", seed))
    with patch("opticbench.ai_tools.run_chromatic_analysis", return_value={
            "wavelengths_nm": [486, 532, 633], "curves": {"axial_focal_shift_um": [-1, 0, 2]}}):
        out = harness.run_chat(req)
    seq = adapter.prefixes
    stable = sum(len(b) > len(a) and b[:len(a)] == a for a, b in zip(seq, seq[1:])) / max(1, len(seq)-1)
    traces = out["tool_trace"]
    accuracy = sum(n == t["tool"] and t["ok"] and visible
                   for n, t, visible in zip(expected, traces, adapter.available)) / max(len(expected), len(traces))
    discovery = sum(adapter.discovery) / len(adapter.discovery) if adapter.discovery else None
    tel = out["telemetry"]
    baseline = [t for t in k.get_openai_tool_schemas(include_hidden=True)
                if t["function"]["name"] not in {"search_tools", "invoke_deferred_tool"}]
    active = k.get_model_tool_schemas()
    steps = len(expected) + 1
    passed = (not out["error"] and stable == accuracy == 1 and consistent
              and len(adapter.discovery) == expected.count("search_tools") and all(adapter.discovery)
              and tel["steps"] == steps and tel["cached_tokens"] == 40 * (steps-1)
              and tel["ttft_ms"] == 7 * steps and tel["schema_tokens"] == estimate_tokens(active) * steps
              and estimate_tokens(active) <= estimate_tokens(baseline) * 0.65)
    return dict(id=task.id, passed=passed, prefix_stability=stable, tool_selection_accuracy=accuracy,
                discovery_accuracy=discovery, denial_consistent=consistent, cached_tokens=tel["cached_tokens"],
                ttft_ms=tel["ttft_ms"], baseline_tokens=estimate_tokens(baseline), active_tokens=estimate_tokens(active),
                errors=[t["brief"] for t in traces if not t["ok"]] + ([out["error"]] if out["error"] else []))


def run(split="public"):
    rows = []
    for task in TASKS:
        if split in ("all", task.split):
            with tempfile.TemporaryDirectory() as tmp:
                rows.append(evaluate(task, Path(tmp)))
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--split", choices=("public", "holdout", "all"), default="public")
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    if args.live:
        parser.error("Live endpoint hook not configured; no requests sent.")
    rows = run(args.split)
    print(json.dumps(rows, indent=2, ensure_ascii=False))
    raise SystemExit(int(not all(row["passed"] for row in rows)))
