"""
Track A Benchmark (`benchmarks/track_a_conflict_pack.py`):
`arXiv:2611.41125` & `HEALTHCONTRADICT` Closed-Pack Evaluation.

Protocol (enforced by `.agent/skills/leakage-audit/SKILL.md`):
  1. Mask all benchmark `source_id`s (`PMID:*` / `NCT*`) inside `G_base` via O(1) `m_valid`.
  2. Ingest the 2–4 supplied context abstracts into an ephemeral `G_delta` (`persist_to_wal=False`,
     `deterministic_ephemeral_ids=True`).
  3. Assert **0.0% prediction flip rate** across `num_permutations` (default 50) random
     document-order permutations of the supplied abstract pack.
  4. Evaluate Task 1 (4-state Macro-F1 across `INSUFFICIENT_EVIDENCE`, `COMPATIBLE`,
     `APPARENT_CONFLICT`, `SUBSTANTIVE_CONFLICT`) and Task 2 structured output fields
     (`main_conclusion`, `supporting_source_ids`, `condition_branches`, `limitations`).
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import random
import tempfile
from typing import Any, Dict, List, Set

from src.conflict_eval.provenance_separator import ConflictState, compute_macro_f1
from src.engine.read_through import LogosKGProvEngine
from src.pkg_loader.ingest_pkg import PKG25S4PartitionBuilder, PKGTripleRecord
from src.storage.gdrive_sync import MockDriveBackend, TieredGDriveStorageManager


@dataclass
class ClosedConflictPack:
    """Single closed-pack multi-document conflict evaluation instance."""

    pack_id: str
    seed_entity: str
    target_entity: str
    hops: int
    expected_state: str
    benchmark_pmids: Set[str]
    supplied_assertions: List[Dict[str, Any]]


def build_canonical_conflict_packs() -> List[ClosedConflictPack]:
    """
    Construct canonical 4-state biomedical conflict packs modeled after `arXiv:2611.41125`
    and `HEALTHCONTRADICT` (2–4 abstracts per pack, spanning single-hop and multi-hop chains).
    """
    return [
        # Pack 1: INSUFFICIENT_EVIDENCE (off-pathway abstracts do not link seed -> target)
        ClosedConflictPack(
            pack_id="PACK_01_INSUFFICIENT",
            seed_entity="KRAS_G12D",
            target_entity="Osimertinib",
            hops=2,
            expected_state=ConflictState.INSUFFICIENT_EVIDENCE.value,
            benchmark_pmids={"PMID:40010001", "PMID:40010002"},
            supplied_assertions=[
                {
                    "head": "KRAS_G12D",
                    "relation": "drives_oncogenesis_in",
                    "tail": "PDAC",
                    "head_type": "mutation",
                    "tail_type": "disease",
                    "sign": 1,
                    "weight": 0.91,
                    "source_id": "PMID:40010001",
                    "pub_yyyymm": 202602,
                    "tax_id": 9606,
                    "cell_type_id": 101,
                    "assay_tier": 2,
                },
                {
                    "head": "EGFR",
                    "relation": "targeted_by",
                    "tail": "Osimertinib",
                    "head_type": "gene/protein",
                    "tail_type": "drug/chemical",
                    "sign": -1,
                    "weight": 0.94,
                    "source_id": "PMID:40010002",
                    "pub_yyyymm": 202603,
                    "tax_id": 9606,
                    "cell_type_id": 101,
                    "assay_tier": 3,
                },
            ],
        ),
        # Pack 2: COMPATIBLE (3 corroborating witnesses along a 2-hop inhibitory cascade)
        ClosedConflictPack(
            pack_id="PACK_02_COMPATIBLE",
            seed_entity="BRCA1_mut",
            target_entity="Olaparib_Sensitivity",
            hops=2,
            expected_state=ConflictState.COMPATIBLE.value,
            benchmark_pmids={"PMID:40020001", "PMID:40020002", "PMID:40020003"},
            supplied_assertions=[
                {
                    "head": "BRCA1_mut",
                    "relation": "impairs_pathway",
                    "tail": "HR_Repair",
                    "head_type": "mutation",
                    "tail_type": "DNA",
                    "sign": -1,
                    "weight": 0.95,
                    "source_id": "PMID:40020001",
                    "pub_yyyymm": 202601,
                    "tax_id": 9606,
                    "cell_type_id": 205,
                    "assay_tier": 2,
                },
                {
                    "head": "HR_Repair",
                    "relation": "confers_resistance_against",
                    "tail": "Olaparib_Sensitivity",
                    "head_type": "DNA",
                    "tail_type": "disease",
                    "sign": -1,
                    "weight": 0.93,
                    "source_id": "PMID:40020002",
                    "pub_yyyymm": 202602,
                    "tax_id": 9606,
                    "cell_type_id": 205,
                    "assay_tier": 3,
                },
                {
                    "head": "HR_Repair",
                    "relation": "confers_resistance_against",
                    "tail": "Olaparib_Sensitivity",
                    "head_type": "DNA",
                    "tail_type": "disease",
                    "sign": -1,
                    "weight": 0.90,
                    "source_id": "PMID:40020003",
                    "pub_yyyymm": 202604,
                    "tax_id": 9606,
                    "cell_type_id": 205,
                    "assay_tier": 2,
                },
            ],
        ),
        # Pack 3: APPARENT_CONFLICT (Human tax_id=9606 vs Mouse tax_id=10090 divergence)
        ClosedConflictPack(
            pack_id="PACK_03_APPARENT_SPECIES_SPLIT",
            seed_entity="IL6_Blockade",
            target_entity="Mucosal_Healing",
            hops=1,
            expected_state=ConflictState.APPARENT_CONFLICT.value,
            benchmark_pmids={"PMID:40030001", "PMID:40030002", "PMID:40030003"},
            supplied_assertions=[
                {
                    "head": "IL6_Blockade",
                    "relation": "modulates_phenotype",
                    "tail": "Mucosal_Healing",
                    "head_type": "drug/chemical",
                    "tail_type": "disease",
                    "sign": 1,
                    "weight": 0.89,
                    "source_id": "PMID:40030001",
                    "pub_yyyymm": 202601,
                    "tax_id": 10090,  # Mouse colitis model: positive
                    "cell_type_id": 310,
                    "assay_tier": 2,
                },
                {
                    "head": "IL6_Blockade",
                    "relation": "modulates_phenotype",
                    "tail": "Mucosal_Healing",
                    "head_type": "drug/chemical",
                    "tail_type": "disease",
                    "sign": -1,
                    "weight": 0.94,
                    "source_id": "PMID:40030002",
                    "pub_yyyymm": 202603,
                    "tax_id": 9606,   # Human Phase II enterocyte cohort: impairs healing
                    "cell_type_id": 410,
                    "assay_tier": 3,
                },
                {
                    "head": "IL6_Blockade",
                    "relation": "modulates_phenotype",
                    "tail": "Mucosal_Healing",
                    "head_type": "drug/chemical",
                    "tail_type": "disease",
                    "sign": -1,
                    "weight": 0.88,
                    "source_id": "PMID:40030003",
                    "pub_yyyymm": 202605,
                    "tax_id": 9606,
                    "cell_type_id": 410,
                    "assay_tier": 2,
                },
            ],
        ),
        # Pack 4: SUBSTANTIVE_CONFLICT (Shared Human Cardiomyocyte scope: Phase III RCTs vs Preprint)
        ClosedConflictPack(
            pack_id="PACK_04_SUBSTANTIVE_SHARED_SCOPE",
            seed_entity="SGLT2_Inhibitor",
            target_entity="HFpEF_Survival",
            hops=1,
            expected_state=ConflictState.SUBSTANTIVE_CONFLICT.value,
            benchmark_pmids={
                "PMID:40040001",
                "PMID:40040002",
                "PMID:40040003",
                "PMID:40040004",
            },
            supplied_assertions=[
                {
                    "head": "SGLT2_Inhibitor",
                    "relation": "affects_clinical_endpoint",
                    "tail": "HFpEF_Survival",
                    "head_type": "drug/chemical",
                    "tail_type": "disease",
                    "sign": 1,
                    "weight": 0.97,
                    "source_id": "PMID:40040001",
                    "pub_yyyymm": 202601,
                    "tax_id": 9606,
                    "cell_type_id": 700,
                    "assay_tier": 3,  # Phase III RCT #1
                },
                {
                    "head": "SGLT2_Inhibitor",
                    "relation": "affects_clinical_endpoint",
                    "tail": "HFpEF_Survival",
                    "head_type": "drug/chemical",
                    "tail_type": "disease",
                    "sign": 1,
                    "weight": 0.96,
                    "source_id": "PMID:40040002",
                    "pub_yyyymm": 202602,
                    "tax_id": 9606,
                    "cell_type_id": 700,
                    "assay_tier": 3,  # Phase III RCT #2
                },
                {
                    "head": "SGLT2_Inhibitor",
                    "relation": "affects_clinical_endpoint",
                    "tail": "HFpEF_Survival",
                    "head_type": "drug/chemical",
                    "tail_type": "disease",
                    "sign": -1,
                    "weight": 0.72,
                    "source_id": "PMID:40040003",
                    "pub_yyyymm": 202603,
                    "tax_id": 9606,
                    "cell_type_id": 700,
                    "assay_tier": 1,  # Small observational preprint
                },
                {
                    "head": "SGLT2_Inhibitor",
                    "relation": "affects_clinical_endpoint",
                    "tail": "HFpEF_Survival",
                    "head_type": "drug/chemical",
                    "tail_type": "disease",
                    "sign": 1,
                    "weight": 0.92,
                    "source_id": "PMID:40040004",
                    "pub_yyyymm": 202604,
                    "tax_id": 9606,
                    "cell_type_id": 700,
                    "assay_tier": 2,
                },
            ],
        ),
    ]


def build_contaminated_base_records() -> List[PKGTripleRecord]:
    """
    Seed `G_base` with background `PKG25S4` triples PLUS intentional contaminated copies of
    benchmark PMIDs with *inverted* signs! If `m_valid` failed to mask `benchmark_pmids`,
    COMPATIBLE and INSUFFICIENT_EVIDENCE packs would misclassify immediately.
    """
    return [
        # Intentional contamination traps that MUST be masked in O(1) by m_valid:
        PKGTripleRecord(
            head="KRAS_G12D",
            relation="drives_oncogenesis_in",
            tail="EGFR",
            head_type="mutation",
            tail_type="gene/protein",
            source_id="PMID:40010001",
            pub_yyyymm=202506,
            sign=1,
            weight=0.99,
            tax_id=9606,
            cell_type_id=101,
            assay_tier=3,
        ),
        PKGTripleRecord(
            head="EGFR",
            relation="targeted_by",
            tail="Osimertinib",
            head_type="gene/protein",
            tail_type="drug/chemical",
            source_id="PMID:40010002",
            pub_yyyymm=202506,
            sign=1,
            weight=0.99,
            tax_id=9606,
            cell_type_id=101,
            assay_tier=3,
        ),
        PKGTripleRecord(
            head="BRCA1_mut",
            relation="impairs_pathway",
            tail="HR_Repair",
            head_type="mutation",
            tail_type="DNA",
            source_id="PMID:40020001",
            pub_yyyymm=202505,
            sign=1,  # Opposite polarity trap!
            weight=0.99,
            tax_id=9606,
            cell_type_id=205,
            assay_tier=3,
        ),
        # Legitimate unmasked background biology on unrelated entities
        PKGTripleRecord(
            head="TP53",
            relation="regulates_transcription",
            tail="CDKN1A",
            head_type="gene/protein",
            tail_type="RNA",
            source_id="PMID:31000111",
            pub_yyyymm=202401,
            sign=1,
            weight=0.95,
            tax_id=9606,
            cell_type_id=100,
            assay_tier=2,
        ),
    ]


def run_track_a_benchmark(num_permutations: int = 50, seed: int = 20261202) -> Dict[str, Any]:
    """Execute Track A closed-pack evaluation + 50-permutation document-order audit."""
    rng = random.Random(seed)
    packs = build_canonical_conflict_packs()

    with tempfile.TemporaryDirectory(
        prefix="logoskg_track_a_", ignore_cleanup_errors=True
    ) as tmp_root:
        root = Path(tmp_root)
        build_dir = root / "build_parts"
        drive_dir = root / "mock_drive"
        nvme_dir = root / "nvme_cache"

        builder = PKG25S4PartitionBuilder(num_partitions=2)
        builder.build_from_records(build_contaminated_base_records(), build_dir)

        storage = TieredGDriveStorageManager(
            backend=MockDriveBackend(drive_dir),
            nvme_cache_dir=nvme_dir,
            cache_size=4,
        )
        storage.publish_partition_directory(build_dir)
        engine = LogosKGProvEngine(storage=storage, top_k_per_scope=16)

        y_true: List[str] = []
        y_pred: List[str] = []
        total_perm_trials = 0
        total_flips = 0
        pack_summaries: List[Dict[str, Any]] = []

        for pack in packs:
            baseline_json: str = ""
            baseline_report: Dict[str, Any] = {}
            pack_flips = 0

            for perm_idx in range(num_permutations):
                shuffled = list(pack.supplied_assertions)
                rng.shuffle(shuffled)

                engine.clear_ephemeral_delta()
                engine.ingest_delta_assertions(
                    shuffled,
                    persist_to_wal=False,
                    deterministic_ephemeral_ids=True,
                )
                res = engine.query_k_hop_provenance(
                    seed_entities=[pack.seed_entity],
                    hops=pack.hops,
                    target_entity=pack.target_entity,
                    masked_source_ids=pack.benchmark_pmids,
                    allow_mcp_read_through=False,
                )
                assert res.target_conflict_report is not None
                canonical_serialized = json.dumps(res.target_conflict_report, sort_keys=True)

                if perm_idx == 0:
                    baseline_json = canonical_serialized
                    baseline_report = res.target_conflict_report
                else:
                    total_perm_trials += 1
                    if canonical_serialized != baseline_json:
                        pack_flips += 1
                        total_flips += 1

            engine.clear_ephemeral_delta()
            y_true.append(pack.expected_state)
            y_pred.append(baseline_report["state"])

            # Task 2 schema completeness check
            required_keys = {
                "state",
                "main_conclusion",
                "supporting_source_ids",
                "condition_branches",
                "limitations",
            }
            schema_complete = required_keys.issubset(baseline_report.keys())
            pack_summaries.append(
                {
                    "pack_id": pack.pack_id,
                    "expected_state": pack.expected_state,
                    "predicted_state": baseline_report["state"],
                    "permutations_tested": num_permutations,
                    "flips": pack_flips,
                    "task2_schema_complete": schema_complete,
                    "report": baseline_report,
                }
            )

        engine.close()

    macro_f1 = compute_macro_f1(y_true, y_pred)
    flip_rate = (total_flips / total_perm_trials) if total_perm_trials > 0 else 0.0
    return {
        "num_packs": len(packs),
        "permutations_per_pack": num_permutations,
        "total_permutation_comparisons": total_perm_trials,
        "total_flips": total_flips,
        "prediction_flip_rate": flip_rate,
        "task1_macro_f1": macro_f1,
        "all_task2_schemas_complete": all(p["task2_schema_complete"] for p in pack_summaries),
        "packs": pack_summaries,
    }


if __name__ == "__main__":
    summary = run_track_a_benchmark()
    print(json.dumps(summary, indent=2))
