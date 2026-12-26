"""Host adjudication of controlled two-arm measurements."""

import re
from typing import Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import store
from .claims import ClaimRecord
from .exposure import canonical

NormalizationPolicy = Literal["peak_normalized", "unit_integral", "common_input_power", "absolute_calibrated"]
MetricRole = Literal["primary", "constraint", "secondary", "diagnostic", "exploratory"]
_TIERS = get_args(NormalizationPolicy)


def is_normalization_allowed(experiment_policy, required_policy) -> bool:
    return (
        experiment_policy in _TIERS
        and required_policy in _TIERS
        and _TIERS.index(experiment_policy) >= _TIERS.index(required_policy)
    )


def acquisition_capability(propagation, backend):
    # Neither engine currently supplies a host-verified calibration certificate.
    return "common_input_power" if (propagation, backend) == ("pop", "zemax") else "unit_integral"


def optical_diff(a, b, path=""):
    if isinstance(a, dict) and isinstance(b, dict):
        for k in a.keys() | b.keys():
            child = f"{path}.{k}" if path else k
            if k not in a or k not in b:
                yield child
            else:
                yield from optical_diff(a[k], b[k], child)
    elif isinstance(a, list) and isinstance(b, list):
        for i in range(max(len(a), len(b))):
            child = f"{path}[{i}]"
            if i >= min(len(a), len(b)):
                yield child
            else:
                yield from optical_diff(a[i], b[i], child)
    elif a != b:
        yield path


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False, str_strip_whitespace=True)


class MetricSpec(_Frozen):
    name: str = Field(min_length=1)
    unit: str
    role: MetricRole
    direction: Literal["lower_is_better", "higher_is_better", "match_target", "report_only"] = "report_only"
    target_value: float | None = None
    atol: float = Field(default=0.0, ge=0)
    rtol: float = Field(default=0.05, ge=0)
    constraint_min: float | None = None
    constraint_max: float | None = None
    required_normalization: NormalizationPolicy = "peak_normalized"
    composite_weight: float | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def require_target(self):
        if self.direction == "match_target" and self.target_value is None:
            raise ValueError("match_target requires target_value")
        return self


class MatchingCondition(_Frozen):
    metric_name: str = Field(min_length=1)
    tolerance_rel: float | None = Field(default=None, ge=0)
    tolerance_abs: float | None = Field(default=None, ge=0)
    description: str


class InterventionSpec(_Frozen):
    arm_a_label: str
    arm_b_label: str
    allowed_differences: list[str]
    locked_invariants: list[str]


class MeasurementProtocol(_Frozen):
    coordinate_frame: Literal["physical_um", "normalized_pupil", "detector_local_mm"] = "physical_um"
    reference_plane_rule: str
    main_lobe_definition: str
    sidelobe_definition: str
    axial_length_definition: str = "axial_fwhm_mm"


class ComparisonContract(_Frozen):
    shared_conditions: dict[str, Any]
    matching_conditions: list[MatchingCondition]
    intervention_spec: InterventionSpec
    measurement_protocol: MeasurementProtocol
    normalization_policy: NormalizationPolicy
    metrics: list[MetricSpec]
    pre_registered_composite_weights: dict[str, float] | None = None

    @model_validator(mode="after")
    def validate_metrics(self):
        primary = {m.name for m in self.metrics if m.role == "primary"}
        if not primary or len({m.name for m in self.metrics}) != len(self.metrics):
            raise ValueError("Unique metrics and at least one primary required")
        w = self.pre_registered_composite_weights
        if w is not None and (set(w) != primary or min(w.values()) < 0 or sum(w.values()) <= 0):
            raise ValueError(
                "Register non-negative weights for exactly the primary metrics with positive sum"
            )
        return self

    def contract_digest(self):
        return store.digest(self.model_dump(mode="json"))


class ArmMeasurements(_Frozen):
    realized_prescription: dict[str, Any] | None = None
    normalization_capability: NormalizationPolicy | None = None
    shared_conditions: dict[str, Any]
    invariants: dict[str, Any]
    metrics: dict[str, float]
    normalization_policy: NormalizationPolicy
    evidence_ids: list[str]
    snapshot_digest: str
    diagnostic_passed: bool = Field(strict=True)


class ComparisonResult(_Frozen):
    ok: bool
    overall_outcome: str
    per_metric: dict[str, dict]
    matching_passed: bool
    matched_premise_violation: bool
    failures: list[str]
    rejections: list[str]
    claims: list[ClaimRecord]


def _floor(text, unit=""):
    # Known physical quantities cannot be downgraded by a default/incorrect declaration.
    text = re.sub(r"[_-]", " ", text.lower())
    if (
        re.search(
            r"absolute (?:power|irradiance)|calibrated (?:power|irradiance)|total power(?! ratio)|绝对功率|绝对辐照|总功率",
            text,
        )
        or re.fullmatch(r"[munµ]?W(?:/.*)?", unit)
        or "w/cm" in text
    ):
        return 3
    if re.search(r"transmission|efficien|irradiance|power ratio|relative power|透过率|效率|辐照度", text):
        return 2
    if re.search(r"energy fraction|encircled energy|spatial fraction|regional energy|能量占比", text):
        return 1
    return 0


def _mentions(match, claim):
    def clean(s):
        return re.sub(r"[\W_]", "", s.casefold())

    text = clean(claim)
    name = clean(match.metric_name)
    return (
        name.removesuffix("mm").removesuffix("um") in text
        or (match.description and clean(match.description) in text)
        or (
            any(k in name for k in ("length", "axial", "长度", "ndlength"))
            and any(k in text for k in ("nondiffractinglength", "axiallength", "无衍射长度"))
        )
    )


def review_failures(contract, claim):
    """Single-arm review cannot substitute for a registered two-arm comparison."""
    policy = contract.get("normalization_policy", "peak_normalized")
    required = _TIERS[_floor(claim + " " + contract["metric"], contract["unit"])]
    failures = []
    if not is_normalization_allowed(policy, required):
        failures.append(f"normalization_incompatible: {policy} cannot support {required}")
    for m in contract.get("metrics_spec", []):
        if not is_normalization_allowed(policy, m["required_normalization"]):
            failures.append("normalization_incompatible: " + m["name"])
    if contract.get("comparison_contract"):
        c = ComparisonContract.model_validate(contract["comparison_contract"])
        if any(_mentions(m, claim) for m in c.matching_conditions):
            failures.append("matched_premise_violation")
        if _OVERALL.search(claim):
            failures.append("Use compare_arms for a comparative conclusion")
    return failures


_OVERALL = re.compile(r"overall (?:better|superior)|better overall|成像更好|全面更优|整体更好", re.IGNORECASE)


class DualArmComparator:
    @staticmethod
    def evaluate(a, b, contract, claim=None):
        c = ComparisonContract.model_validate(contract)
        a, b = map(ArmMeasurements.model_validate, (a, b))
        failures, rejected, results = [], [], {}
        if not a.diagnostic_passed or not b.diagnostic_passed:
            failures.append("image_diagnostic_block")

        def fixed_conditions(arm):
            shared = dict(arm.shared_conditions)
            if arm.realized_prescription is not None:
                # Source is already covered by the full, path-aware prescription diff.
                shared.pop("source", None)
            return shared

        if fixed_conditions(a) != fixed_conditions(b) or any(
            k not in arm.shared_conditions or arm.shared_conditions[k] != v
            for arm in (a, b) for k, v in c.shared_conditions.items()
        ):
            failures.append("shared_conditions_mismatch")
        spec = c.intervention_spec
        allowed = set(spec.allowed_differences) - set(spec.locked_invariants)
        for path in sorted(optical_diff(canonical(a.realized_prescription), canonical(b.realized_prescription))):
            if path not in allowed and re.sub(r"\[(\d+)\]", r".\1", path) not in allowed:
                failures.append("undeclared_optical_difference: " + path)
        for arm in (a, b):
            cap = arm.normalization_capability
            if cap is not None or arm.realized_prescription is not None or "backend" in arm.shared_conditions:
                shared = arm.shared_conditions
                ceiling = acquisition_capability(shared.get("propagation"), shared.get("backend"))
                if cap is None or not is_normalization_allowed(ceiling, cap):
                    cap = ceiling
            if cap and not all(is_normalization_allowed(cap, p) for p in
                               (arm.normalization_policy, c.normalization_policy)):
                failures.append("normalization_incompatible: acquisition supports " + cap)
        locked = set(spec.locked_invariants) | (
            (a.invariants.keys() | b.invariants.keys()) - set(spec.allowed_differences)
        )
        if a.realized_prescription is not None and b.realized_prescription is not None:
            if "source" not in spec.locked_invariants:
                locked.discard("source")
        for k in sorted(locked):
            if k not in a.invariants or k not in b.invariants or a.invariants[k] != b.invariants[k]:
                failures.append("locked_invariant_mismatch: " + k)

        matched = {m.metric_name for m in c.matching_conditions}
        for m in c.matching_conditions:
            x, y = a.metrics.get(m.metric_name), b.metrics.get(m.metric_name)
            if (
                x is None
                or y is None
                or abs(x - y) > (m.tolerance_abs or 0) + (m.tolerance_rel or 0) * max(abs(x), abs(y))
            ):
                failures.append("matching_failed: " + m.metric_name)
        if claim and any(_mentions(m, claim) for m in c.matching_conditions):
            rejected.append("matched_premise_violation")
        policies = (c.normalization_policy, a.normalization_policy, b.normalization_policy)

        def gate(name, required):
            for p in dict.fromkeys(policies):
                if not is_normalization_allowed(p, required):
                    failures.append(f"normalization_incompatible: {name} requires {required}, got {p}")

        if claim:
            gate("claim", _TIERS[_floor(claim)])
        wins = {}
        for m in c.metrics:
            n = m.name
            gate(n, _TIERS[max(_TIERS.index(m.required_normalization), _floor(n, m.unit))])
            if n in matched and m.role in ("primary", "secondary"):
                failures.append("matched_premise_violation: " + n)
            if n not in a.metrics or n not in b.metrics:
                failures.append("missing_metric: " + n)
                continue
            x, y = a.metrics[n], b.metrics[n]
            if m.role == "constraint" and (
                m.constraint_min is not None
                and min(x, y) < m.constraint_min
                or m.constraint_max is not None
                and max(x, y) > m.constraint_max
            ):
                failures.append("constraint_failed: " + n)
            sign = {"lower_is_better": -1, "higher_is_better": 1}.get(m.direction, 0)
            dx, dy = x, y
            if m.direction == "match_target":
                dx, dy, sign = abs(x - m.target_value), abs(y - m.target_value), -1
            delta = sign * (dx - dy)
            vote = 0 if abs(delta) <= m.atol + m.rtol * max(abs(dx), abs(dy)) else (1 if delta > 0 else -1)
            if m.role == "primary" and sign:
                wins[n] = vote
            outcome = {1: "arm_a_wins", -1: "arm_b_wins", 0: "tie" if sign else "report_only"}[vote]
            results[n] = {"arm_a": x, "arm_b": y, "outcome": outcome, "unit": m.unit, "role": m.role}

        weights = c.pre_registered_composite_weights
        claims = []
        if failures:
            overall = "blocked"
            for row in results.values():
                row["outcome"] = overall
        else:
            # Weighted votes avoid adding dimensionally incompatible measurements.
            score = sum(v * (weights[n] if weights else 1) for n, v in wins.items())
            overall = "arm_a_wins" if score > 0 else "arm_b_wins" if score < 0 else "tie"
            if not wins:
                overall = "inconclusive"
            if weights is None and {1, -1} <= set(wins.values()):
                overall = "tradeoff"
                if claim and _OVERALL.search(claim):
                    rejected.append("tradeoff: overall better requires pre-registered weights")
            digest = c.contract_digest()
            scope = {
                "shared_conditions": a.shared_conditions,
                "normalization_policy": c.normalization_policy,
                "matching_conditions": c.model_dump()["matching_conditions"],
                "measurement_protocol": c.measurement_protocol.model_dump(),
                "snapshots": [a.snapshot_digest, b.snapshot_digest],
            }
            links = [
                {"evidence_id": k, "role": "support"} for k in dict.fromkeys(a.evidence_ids + b.evidence_ids)
            ]
            for n, r in results.items():
                if n in matched or r["role"] not in ("primary", "secondary", "constraint"):
                    continue
                claims.append(
                    ClaimRecord(
                        claim_id=store.digest([digest, scope, n, r, links]),
                        status="EXPLORATORY",
                        statement=f"{n}: {spec.arm_a_label}={r['arm_a']}, {spec.arm_b_label}={r['arm_b']} {r['unit']} ({r['outcome']})",
                        metric_roles={n: r["role"]},
                        scope_conditions=scope,
                        contract_digest=digest,
                        evidence_links=links,
                    )
                )
        return ComparisonResult(
            ok=not failures and not rejected,
            overall_outcome=overall,
            per_metric=results,
            matching_passed=not any(f.startswith("matching_failed") for f in failures),
            matched_premise_violation=any(
                f.startswith("matched_premise_violation") for f in failures + rejected
            ),
            failures=failures,
            rejections=rejected,
            claims=claims,
        )
