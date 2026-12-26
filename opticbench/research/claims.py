"""Host-only provenance gates. Graphs are serialized inside their owning ledger."""
from typing import Any, Literal

from pydantic import BaseModel, Field


class EvidenceRef(BaseModel):
    evidence_id: str
    kind: Literal["dataset", "probe_validation", "convergence_check", "comparison_snapshot",
                  "image_diagnostic", "analytic_ref", "literature"]
    origin: Literal["exploratory", "confirmatory"]
    producer: Literal["host", "engine", "sandbox", "external"]
    digest: str
    snapshot_digest: str | None = None
    artifact_ref: str
    exposure_id: str | None = None
    validation_policy_digest: str | None = None
    summary: str


class ClaimEvidenceLink(BaseModel):
    evidence_id: str
    role: Literal["support", "background", "counter", "diagnostic"]


class ClaimRecord(BaseModel):
    claim_id: str
    revision: int = 1
    statement: str
    scope_conditions: dict[str, Any] = Field(default_factory=dict)
    metric_roles: dict[str, Literal["primary", "constraint", "secondary", "diagnostic", "exploratory"]] = Field(default_factory=dict)
    status: Literal["PROPOSED", "EXPLORATORY", "SUPPORTED", "VERIFIED", "CONTRADICTED",
                    "INCONCLUSIVE", "SUPERSEDED"] = "PROPOSED"
    evidence_links: list[ClaimEvidenceLink] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list)
    contract_digest: str | None = None
    verification_record_id: str | None = None
    invalidated_by: str | None = None
    experiment_id: str | None = None


def validate_no_cycles(claims):
    from graphlib import TopologicalSorter
    rows = claims.values() if isinstance(claims, dict) else claims
    graph = TopologicalSorter()
    for row in rows:
        c = ClaimRecord.model_validate(row)
        graph.add(c.claim_id, *c.depends_on)
    graph.prepare()


def evaluate_claim_status(claim, evidence_map, claims_map, *, mode="research", critic_passed=False,
                          current_snapshot_digest=None, require_exposure=False):
    claim = ClaimRecord.model_validate(claim)
    validate_no_cycles({**claims_map, claim.claim_id: claim})
    supported = confirmed = counter = False
    for link in claim.evidence_links:
        raw = evidence_map.get(link.evidence_id)
        ref = EvidenceRef.model_validate(raw) if raw is not None else None
        valid = bool(ref and ref.evidence_id == link.evidence_id and ref.digest and ref.artifact_ref)
        trusted = valid and ref.origin == "confirmatory" and ref.producer in ("host", "engine")
        # An image check is a prerequisite, never independent positive proof.
        if link.role == "support" and valid and ref.kind == "image_diagnostic":
            continue
        if require_exposure and link.role == "support" and (
                not trusted or not ref.exposure_id or ref.snapshot_digest != current_snapshot_digest):
            return "INCONCLUSIVE"
        if link.role == "counter":
            if trusted:
                return "CONTRADICTED"
            counter = True
        if link.role == "support" and valid:
            supported = True
            confirmed |= trusted and (current_snapshot_digest is None or ref.snapshot_digest == current_snapshot_digest)
    if counter or claim.invalidated_by:
        return "INCONCLUSIVE"
    if not supported:
        return "EXPLORATORY" if claim.evidence_links else "PROPOSED"
    if (mode == "research" and confirmed and critic_passed is True and claim.verification_record_id
            and all(k in claims_map and ClaimRecord.model_validate(claims_map[k]).status == "VERIFIED"
                    and ClaimRecord.model_validate(claims_map[k]).invalidated_by is None
                    for k in claim.depends_on)):
        return "VERIFIED"
    return "SUPPORTED" if mode == "general" or confirmed else "EXPLORATORY"


def invalidate_downstream(claims_map, trigger_id, *, affected_evidence_ids=None, affected_claim_ids=None):
    affected = set(affected_claim_ids or ())
    evidence = set(affected_evidence_ids or ())
    children = {}
    for key, row in claims_map.items():
        c = ClaimRecord.model_validate(row)
        if any(link.evidence_id in evidence for link in c.evidence_links):
            affected.add(key)
        for parent in c.depends_on:
            children.setdefault(parent, []).append(key)
    queue = list(affected)
    while queue:
        for child in children.get(queue.pop(), ()):
            if child not in affected:
                affected.add(child)
                queue.append(child)
    ids = [key for key in claims_map if key in affected]
    for key in ids:
        row = claims_map[key]
        changes = dict(status="INCONCLUSIVE", verification_record_id=None, invalidated_by=trigger_id)
        if isinstance(row, dict):
            row.update(changes)
        else:
            for field, value in changes.items():
                setattr(row, field, value)
    return ids


class ClaimEvidenceValidator:
    validate_no_cycles = staticmethod(validate_no_cycles)
    evaluate_claim_status = staticmethod(evaluate_claim_status)
    invalidate_downstream = staticmethod(invalidate_downstream)


class ClaimEvidenceGraph(BaseModel):
    claims: dict[str, ClaimRecord] = Field(default_factory=dict)
    evidence_registry: dict[str, EvidenceRef] = Field(default_factory=dict)

    def model_post_init(self, context):
        validate_no_cycles(self.claims)
        if (any(k != c.claim_id for k, c in self.claims.items())
                or any(k != e.evidence_id for k, e in self.evidence_registry.items())):
            raise ValueError("Provenance key mismatch")

    def invalidate_downstream(self, trigger_id, **affected):
        return invalidate_downstream(self.claims, trigger_id, **affected)
