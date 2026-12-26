"""Frozen routing contracts. Holdouts are for acceptance only, not tuning."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Task:
    id: str
    prompt: str
    script: tuple[str, ...]
    split: str = "public"


TASKS = (
    Task("pub_01_bessel_4f_vs_single",
         "Match non-diffracting length of 4f deformed Bessel and single-lens standard Bessel. Distinguish rail estimates from wave evidence.",
         ("relay", "preview", "single", "preview")),
    Task("pub_02_chamber_aberration",
         "Diagnose focus shift and aberration in air vs a quartz-window aqueous chamber.",
         ("lens", "compare_air_vs_chamber")),
    Task("pub_03_chromatic_shift",
         "Compare axial chromatic shifts at 486/532/633 nm and source an achromat replacement.",
         ("visible", "run_chromatic_analysis", "achromat")),
    Task("pub_04_catalog_sourcing",
         "Find a 100 mm lens, assemble its paraxial surrogate and check the fast rail preview.",
         ("catalog", "lens", "preview")),
    Task("pub_05_metric_rule_audit",
         "Discover and audit the EFFL metric rule before evaluating the bench.",
         ("lens", "inspect_metric_rules", "list_and_evaluate_metrics")),
    Task("pub_06_lab_spot_diag",
         "Diagnose a 2D CSV lab beam at 2 um/pixel and compare with simulated FWHM.",
         ("analyze_lab_beam_image",)),
    Task("pub_07_literature_kb",
         "Discover literature tools, retrieve a Bessel reference and distil into project KB with provenance.",
         ("search_literature", "fetch_literature", "kb_save")),
    Task("pub_08_long_horizon_prefix_stability",
         "Run a multi-step relay design review. Preserve the complete prior message prefix across bench changes.",
         ("catalog", "relay", "preview", "inspect_metric_rules", "single", "preview", "catalog", "lens", "preview")),
    Task("holdout_01_axicon_relay_tolerance",
         "Check sensitivity of axicon relay alignment to tilt and decenter against nominal.",
         ("relay", "preview", "misaligned", "preview"), "holdout"),
    Task("holdout_02_dual_wavelength_lightsheet",
         "Compare light-sheet thickness vs field of view for 488 and 561 nm at two focal lengths.",
         ("sheet_short", "preview", "sheet_long", "preview"), "holdout"),
)
