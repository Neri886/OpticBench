"""Immutable host commitment to the inputs of confirmatory validation."""
from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict, model_validator

from . import standards, store

SAMPLING = "pixels pupil pitch_um z_mm propagation beam waist_mm input_width_mm ray_rings".split()
THRESHOLDS = "atol rtol max_edge min_ray_fraction goal focus reference reference_values boundary_required".split()
POLICY = dict(version=1, independent_holdout=True, convergence=True, critic_required=True)


class ResearchSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    prescription_hash: str
    contract_hash: str
    probe_code_hash: str
    runtime_dependencies_hash: str
    backend_version_hash: str
    sampling_config_hash: str
    thresholds_hash: str
    comparison_contract_hash: str
    validation_policy_hash: str
    exposure_cutoff_hash: str
    snapshot_digest: str
    frozen_at: datetime
    experiment_id: str

    @model_validator(mode="after")
    def check_digest(self):
        hashes = {k: v for k, v in self.model_dump().items() if k.endswith("_hash")}
        if store.digest(hashes) != self.snapshot_digest or any(
                len(v) != 64 or any(c not in "0123456789abcdef" for c in v) for v in hashes.values()):
            raise ValueError("Invalid research snapshot")
        return self

    @classmethod
    def build(cls, experiment_id, prescription, contract, probe_code, backend_version,
              exposure_cutoff_hash, *, comparison_contract=None, validation_policy=POLICY):
        def plain(obj):
            return obj.model_dump(mode="json") if isinstance(obj, BaseModel) else obj

        c = plain(contract)
        if comparison_contract is None:
            comparison_contract = c.get("comparison_contract")
        hashes = dict(prescription_hash=store.digest(plain(prescription)), contract_hash=store.digest(c),
                      probe_code_hash=store.digest(probe_code.encode()),
                      runtime_dependencies_hash=store.digest(standards.runtime()),
                      backend_version_hash=store.digest(backend_version),
                      sampling_config_hash=store.digest({k: c.get(k) for k in SAMPLING}),
                      thresholds_hash=store.digest({k: c.get(k) for k in THRESHOLDS}),
                      comparison_contract_hash=store.digest(plain(comparison_contract)),
                      validation_policy_hash=store.digest(validation_policy),
                      exposure_cutoff_hash=exposure_cutoff_hash)
        return cls(**hashes, experiment_id=experiment_id, frozen_at=datetime.now(timezone.utc),
                   snapshot_digest=store.digest(hashes))

    def verify_unchanged(self, current_snapshot):
        return [k for k in type(self).model_fields if k.endswith("_hash")
                and getattr(self, k) != getattr(current_snapshot, k)]
