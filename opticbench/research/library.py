"""Project-local, inert releases. A code revision is never a plug-in."""

import json
import math
import numpy as np
from . import store, broker, standards
from ..harness.sandbox import run_python_sandbox
from .claims import ClaimEvidenceGraph, ClaimEvidenceValidator
from .exposure import ExposureLedger, canonical
from .snapshot import ResearchSnapshot


def _check_manifest(s):
    if (
        s.get("schema") != 2
        or s["phase"] != "reviewed"
        or not s.get("frozen")
        or s.get("inflight")
        or not s["verdict"]["passed"]
        or s["verdict"]["probe"] != s["probe"]
        or s["probe"] != standards.probe_hash(s["code"])
        or s["revision"] != store.digest(s["contract"])
        or s["baseline"] != store.digest(s["prescription"])
    ):
        raise ValueError("须为完整通过复核且依赖未改变的实验")


def checked(s, root=None):
    try:
        _check_manifest(s)
        _verify_publication(s, root)
    except (LookupError, TypeError, AttributeError) as exc:
        raise ValueError("Incomplete verification provenance") from exc


def _verify_publication(s, root):
    snap = ResearchSnapshot.model_validate(s.get("snapshot"))
    cutoff = s["cutoff"]
    prefix = snap.exposure_cutoff_hash
    if root is not None:
        rows = [r.model_dump() for r in ExposureLedger(root.parent.parent).records()]
        end = cutoff + len(s["appends"])
        prefix = store.digest(rows[:cutoff])
        if not 0 <= cutoff <= end <= len(rows) or [store.digest(r) for r in rows[cutoff:end]] != s["appends"]:
            raise ValueError("Exposure ledger mismatch")
        records = {r["exposure_id"]: r for r in rows[:end]}
        for d in s["datasets"].values():
            rec = records[d["exposure_id"]]
            if (rec["usage"] != d["usage"] or rec["physical_condition_digest"] != d["physical_condition_digest"]
                    or rec["dataset_digest"] != store.digest([p["checksum"] for p in d["planes"]])):
                raise ValueError("Changed dataset exposure")
    current = ResearchSnapshot.build(s["id"], s["prescription"], s["contract"], s["code"], s["version"], prefix)
    if (snap.experiment_id != s["id"] or snap.verify_unchanged(current)
            or store.digest(s["dependencies"]) != snap.runtime_dependencies_hash):
        raise ValueError("Changed research snapshot")
    v = s["verdict"]
    graph = ClaimEvidenceGraph(claims=s["claims"], evidence_registry=s["evidence_registry"])
    claim = graph.claims[v["claim_id"]]
    rid = claim.verification_record_id
    record = s["verification_records"][rid]
    event = s["events"][record["event"]]
    expected = store.digest([s["revision"], s["baseline"], s["version"], s["probe"], s["results"],
                             s["datasets"], event, v["claim"], v["point"]])
    if (claim.status != "VERIFIED" or claim.invalidated_by is not None or claim.claim_id != v["claim_id"]
            or claim.experiment_id != s["id"] or claim.contract_digest != s["revision"]
            or claim.statement != v["claim"] or not rid or rid != v["verification_record_id"]
            or claim.scope_conditions != {"probe": s["probe"], "point": v["point"]}
            or record["objections"] != v["objections"] or not record["review"].startswith("PASS\n")
            or record["fingerprint"] != expected or record["review"] != v["review"]
            or record["probe"] != s["probe"] or event["failures"] or event["effects"] != v["effects"]):
        raise ValueError("Changed verification record")
    keys = list(s["results"]) + [r["dataset_id"] for g in event["checks"] for r in g.values()]
    if keys != v["evidence_ids"]:
        raise ValueError("Changed verdict evidence")
    event_ref = f"probe:{s['probe']}:events/{record['event']}"
    support = {
        "probe_validation": (event_ref + "/checks", [s["probe"], event["checks"]]),
        "convergence_check": (event_ref, [record["event"], event]),
        "comparison_snapshot": (f"probe:{s['probe']}:verification_records/{rid}", record),
    }
    background = {k for k in keys if s["datasets"][k]["usage"] != "confirmation"}
    blind = s["verification_exposure_id"]
    if not any(s["datasets"][k]["exposure_id"] == blind and s["datasets"][k]["usage"] == "confirmation"
               for k in keys):
        raise ValueError("Missing confirmation exposure")
    for d in s["datasets"].values():
        broker.dataset_capability(s["contract"], d)
    for link in claim.evidence_links:
        ref = graph.evidence_registry[link.evidence_id]
        if link.role == "support":
            artifact, payload = support.pop(ref.kind)
            if (ref.exposure_id != blind or ref.validation_policy_digest != snap.validation_policy_hash
                    or ref.digest != store.digest(payload) or ref.artifact_ref != artifact):
                raise ValueError("Changed verification evidence")
        elif link.role == "background":
            background.remove(ref.artifact_ref)
            d = s["datasets"][ref.artifact_ref]
            if ref.exposure_id != d["exposure_id"] or ref.digest != store.digest([ref.artifact_ref, d]):
                raise ValueError("Changed background evidence")
        if link.evidence_id != ref.evidence_id or ref.evidence_id != f"{s['id']}:{ref.kind}:{ref.digest}":
            raise ValueError("Changed evidence identity")
    if background or support or ClaimEvidenceValidator.evaluate_claim_status(
            claim, s["evidence_registry"], s["claims"], critic_passed=record["critic_passed"],
            current_snapshot_digest=snap.snapshot_digest, require_exposure=True) != "VERIFIED":
        raise ValueError("Claim no longer verified")


def replay(root, s):
    checked(s, root)
    c = s["contract"]
    standards.references(s["code"], c)
    points = []
    for k, row in s["results"].items():
        data = s["datasets"][k]
        result = run_python_sandbox(
            s["code"], dataset=broker.arrays(root, data), timeout_s=15
        )
        if not result["ok"]:
            raise ValueError("指标重放失败")
        m = standards.scalar(result["result"], c, data["z_mm"])
        if standards.multi_metrics(result["result"], c) != row.get("metrics", {}):
            raise ValueError("Metric vector replay mismatch")
        if not math.isclose(m, row["metric"], rel_tol=1e-10, abs_tol=1e-12):
            raise ValueError("指标重放不一致")
        points.append(
            dict(
                value=row["value"],
                field=row["field"],
                wave=row["wave"],
                metric=m,
                dataset_id=k,
            )
        )
    return points


def publish(projects, pid, eid, probe, claim_id):
    with store.exclusive(projects, pid, eid) as root:
        s = store.load(root)
        checked(s, root)
        if s["probe"] != probe or s["verdict"]["claim_id"] != claim_id:
            raise ValueError("版本已变化，请重新审阅")
        if s.get("published"):
            return s["published"]
        for k in s["verdict"]["evidence_ids"]:
            broker.arrays(root, s["datasets"][k])
        points = replay(root, s)
        c = s["contract"]
        skill = (
            f"项目指标 {eid} · {c['metric']} [{c['unit']}]\n适用域：{c['backend']} / {c['propagation']} / {c['scope']}；"
            f"固定像面；{c['controls']}\n输入：{c['axis']}；数据缺失、边界不完整或超出验证域须拒算。"
            f"\n用 research_protocol inspect 读取 {eid}，新建 parent_id 指向该实验的修订。"
            "仅复用脚本；重采基线，重新 validate 和 review，不继承签收。"
            f"\n探针 {probe}，验证 {claim_id}。"
        )
        payload = dict(
            name=c["metric"],
            unit=c["unit"],
            contract=c,
            examples=points,
            probe=probe,
            validation=s["verdict"],
            skill=skill,
            dependencies=s["dependencies"],
        )
        store.write(root / "SKILL.md", skill.encode())
        store.write(
            root / "metric.json",
            json.dumps(payload, ensure_ascii=False, indent=2).encode(),
        )
        entry = projects.knowledge(pid).upsert(
            key="research:" + eid,
            title="项目测法 " + c["metric"][:100] + " " + eid[:8],
            content=skill,
            source="user",
            tags=["research", "probe"],
        )
        s["published"] = dict(
            probe=probe, claim_id=claim_id, knowledge_id=entry["id"], points=len(points)
        )
        store.checkpoint(root, s)
        return s["published"]


def compare(a, b):
    # Informational pairs only; unlike publication this allows backend substitutions.
    _check_manifest(a)
    _check_manifest(b)

    def criteria(s):
        return {
            k: v
            for k, v in s["contract"].items()
            if k
            not in (
                "backend",
                "question",
                "parent_id",
                "plane_budget",
                "engine_seconds",
                "hypothesis",
            )
        }

    if (
        a["probe"] != b["probe"]
        or a["baseline"] != b["baseline"]
        or criteria(a) != criteria(b)
    ):
        raise ValueError("基线、测法或物理/采样条件不一致；须分开报告")

    def table(s):
        return {
            (r["value"], r["field"], r["wave"]): r["metric"]
            for r in s["results"].values()
        }

    x, y = table(a), table(b)
    common = sorted(x.keys() & y.keys())
    if not common:
        raise ValueError("没有共同实测点")
    return dict(
        backends=[s["contract"]["backend"] for s in (a, b)],
        notice="仅列共同点，不合并曲线。后端归一化和坐标系须另核对。",
        pairs=[dict(point=k, a=x[k], b=y[k], delta=y[k] - x[k]) for k in common],
    )


def arm_measurements(s):
    from .snapshot import SAMPLING
    from ..models import BenchSpec

    c = s["contract"]
    if store.digest(c) != s["revision"] or store.digest(s["prescription"]) != s["baseline"]:
        raise ValueError("Changed arm manifest")
    rows = list(s["results"].values())
    if len(rows) != 1:
        point = s.get("verdict", {}).get("point")
        rows = [r for r in rows if r["value"] == point]
    if len(rows) != 1:
        raise ValueError("Need one unambiguous measured point, field and wavelength per arm")
    row = rows[0]
    d = s["datasets"][row["dataset_id"]]
    trial = broker.variant(BenchSpec.model_validate(s["prescription"]), c, row["value"])
    source = trial.source.model_dump(mode="json")
    wave = source["wavelengths_um"][row["wave"]-1]
    registered = c.get("comparison_contract") or {}
    shared = dict(registered.get("shared_conditions", {}))
    shared.update({k: c[k] for k in SAMPLING + ["backend", "focus"]})
    shared.update(source=source, wavelength_nm=wave*1000, wavelength_um=wave,
                  aperture_mm=source["aperture_value"], field=row["field"], version=s["version"])
    if source["aperture_type"] == "EPD":
        shared.update(pupil_mm=source["aperture_value"], entrance_pupil_mm=source["aperture_value"])
    # Product labels are only checked when explicitly registered. Optical
    # parameters (including axicons) are compared once, by prescription path.
    if "axicon" in shared:
        axicons = [e.name for e in trial.elements if e.kind == "axicon" or e.name == shared["axicon"]]
        shared["axicon"] = axicons[0] if len(axicons) == 1 else axicons
    invariants = dict(shared)
    if "probe" in registered.get("intervention_spec", {}).get("locked_invariants", []):
        invariants["probe"] = s["probe"]
    values = dict(row.get("metrics", {}))
    if c["metric"] in values and values[c["metric"]] != row["metric"]:
        raise ValueError("Conflicting scalar and vector measurement")
    values[c["metric"]] = row["metric"]
    return dict(realized_prescription=canonical(trial),
                normalization_capability=broker.dataset_capability(c, d),
                shared_conditions=shared, invariants=invariants, metrics=values,
                normalization_policy=c.get("normalization_policy", "peak_normalized"),
                diagnostic_passed=bool(d.get("diagnostics", {}).get("passed") and
                                       s.get("diagnostics_summary", {}).get("passed", True)),
                snapshot_digest=s.get("snapshot", {}).get("snapshot_digest") or
                                store.digest([s["baseline"], s["revision"], s["probe"], row, d["planes"]]),
                evidence_ids=[row["dataset_id"]])


def compare_arms(a, b, contract, claim=None):
    from .comparison import DualArmComparator

    return DualArmComparator.evaluate(*(arm_measurements(s) if "results" in s else s for s in (a,b)),
                                      contract, claim)


def preview(root, s, key, index):
    d = s["datasets"][key]
    if not 0 <= index < len(d["planes"]):
        raise ValueError("切片越界")
    ref = d["planes"][index]
    raw = store.read_plane(root, ref["key"], ref["checksum"])
    n = len(raw["x_um"])
    a = raw["intensity"]
    return dict(
        preview_only=True,
        x=raw["x_um"].tolist(),
        y=raw["y_um"].tolist(),
        z=a.tolist(),
        center_cut=a[n // 2].tolist(),
        z_mm=d["z_mm"][index],
        quantity=d["quantity"],
        ref=ref,
        rays=np.nan_to_num(raw["rays"][:20], nan=0).tolist()
        if "rays" in raw and np.isfinite(raw["rays"][:20]).all()
        else [],
        plots=s.get("plots", {}).get(key, []),
    )
