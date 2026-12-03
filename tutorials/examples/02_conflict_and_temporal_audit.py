"""
Tutorial 02: Date Cutoffs & Conflicting Studies
(`tutorials/examples/02_conflict_and_temporal_audit.py`)

Shows how VeriBioKG filters by date and handles disagreements between studies:
  1. Set a date cutoff (August 2025) to hide newer trials like NCT06123456 (September 2026).
  2. Separate results from different contexts (Mouse vs. Human) as `APPARENT_CONFLICT`.
  3. Handle direct disagreements in human heart cells as `SUBSTANTIVE_CONFLICT`,
     prioritizing Phase III trials over preprints while listing opposing papers under `limitations`.
"""

from __future__ import annotations

import json
from pathlib import Path

from veribiokg import VeriBioKGEngine, ConflictState


def main() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    sample_dir = repo_root / "data" / "sample_pkg25s4"

    engine = VeriBioKGEngine.from_tsv_dir(sample_dir, num_partitions=4)
    try:
        # 1. Temporal freeze at T_0 = 202508
        frozen = engine.query_k_hop_provenance(
            seed_entities=["rs113488022"],
            hops=3,
            target_entity="NCT06123456",
            base_cutoff_yyyymm=202508,
            allowed_relations_per_hop=[
                {"activates_kinase"},
                {"inhibited_by_drug"},
                {"evaluated_in_trial"},
            ],
        )
        assert frozen.target_conflict_report is not None
        assert frozen.target_conflict_report["state"] == ConflictState.INSUFFICIENT_EVIDENCE.value
        print("=== 1. Temporal Freeze (T_0 = 202508) ===")
        print(json.dumps(frozen.target_conflict_report, indent=2))

        # 2. Apparent Conflict: Mouse colitis (10090, +1) vs Human enterocytes (9606, -1)
        apparent = engine.query_k_hop_provenance(
            seed_entities=["IL6_Blockade"],
            hops=1,
            target_entity="Mucosal_Healing",
        )
        assert apparent.target_conflict_report is not None
        assert apparent.target_conflict_report["state"] == ConflictState.APPARENT_CONFLICT.value
        print("\n=== 2. Apparent Conflict (Species/Cell-Type Divergence) ===")
        print(json.dumps(apparent.target_conflict_report, indent=2))

        # 3. Substantive Conflict: Same Human cardiomyocyte scope (9606, 700)
        substantive = engine.query_k_hop_provenance(
            seed_entities=["SGLT2_Inhibitor"],
            hops=1,
            target_entity="HFpEF_Survival",
        )
        assert substantive.target_conflict_report is not None
        assert substantive.target_conflict_report["state"] == ConflictState.SUBSTANTIVE_CONFLICT.value
        print("\n=== 3. Substantive Conflict (Semiring Homomorphism + Limitations) ===")
        print(json.dumps(substantive.target_conflict_report, indent=2))
    finally:
        engine.close()


if __name__ == "__main__":
    main()
