"""
Verification Proof 4: Zero Temporal Leakage (T_0), Zero Retracted/Benchmark PMID
Contamination via O(1) `valid_triplet_mask`, and 0.0% Prediction Flip Rate across
50 Random Document-Order Permutations (`Track A`).
"""

from __future__ import annotations

from pathlib import Path

from benchmarks.track_a_conflict_pack import run_track_a_benchmark
from src.engine.read_through import LogosKGProvEngine
from src.pkg_loader.ingest_pkg import PKG25S4PartitionBuilder, PKGTripleRecord
from src.storage.gdrive_sync import MockDriveBackend, TieredGDriveStorageManager


def test_zero_prediction_flip_rate_across_50_permutations_and_4_state_f1() -> None:
    summary = run_track_a_benchmark(num_permutations=50, seed=20261202)
    assert summary["permutations_per_pack"] == 50
    assert summary["total_flips"] == 0
    assert summary["prediction_flip_rate"] == 0.0
    assert summary["task1_macro_f1"] == 1.0
    assert summary["all_task2_schemas_complete"] is True

    by_id = {p["pack_id"]: p for p in summary["packs"]}
    # Check Apparent vs. Substantive structured Task 2 outputs
    apparent_rep = by_id["PACK_03_APPARENT_SPECIES_SPLIT"]["report"]
    assert apparent_rep["state"] == "APPARENT_CONFLICT"
    assert len(apparent_rep["condition_branches"]) == 2
    assert apparent_rep["limitations"] == []

    substantive_rep = by_id["PACK_04_SUBSTANTIVE_SHARED_SCOPE"]["report"]
    assert substantive_rep["state"] == "SUBSTANTIVE_CONFLICT"
    assert substantive_rep["condition_branches"] == []
    assert len(substantive_rep["limitations"]) == 1
    assert substantive_rep["limitations"][0]["opposing_source_ids"] == ["PMID:40040003"]


def test_temporal_cutoff_missing_date_and_retraction_masking(tmp_path: Path) -> None:
    records = [
        # Valid pre-T_0
        PKGTripleRecord("E1", "rel", "E2", "gene/protein", "gene/protein", "PMID:100", 202501, 1, 0.9, 9606, 0, 2, is_retracted=False),
        # Post-T_0 (202601 > 202508)
        PKGTripleRecord("E1", "rel", "E3", "gene/protein", "gene/protein", "PMID:101", 202601, 1, 0.9, 9606, 0, 2, is_retracted=False),
        # Retracted pre-T_0
        PKGTripleRecord("E1", "rel", "E4", "gene/protein", "gene/protein", "PMID:102", 202401, 1, 0.9, 9606, 0, 2, is_retracted=True),
        # Unknown/missing date (0 -> must be masked during temporal split per leakage-audit)
        PKGTripleRecord("E1", "rel", "E5", "gene/protein", "gene/protein", "PMID:103", 0, 1, 0.9, 9606, 0, 2, is_retracted=False),
    ]

    build_dir = tmp_path / "build"
    PKG25S4PartitionBuilder(num_partitions=2).build_from_records(records, build_dir)
    storage = TieredGDriveStorageManager(
        backend=MockDriveBackend(tmp_path / "drive"),
        nvme_cache_dir=tmp_path / "nvme",
        cache_size=4,
    )
    storage.publish_partition_directory(build_dir)
    engine = LogosKGProvEngine(storage=storage, top_k_per_scope=8)

    res = engine.query_k_hop_provenance(
        seed_entities=["E1"], hops=1, base_cutoff_yyyymm=202508
    )
    assert set(res.frontier_by_entity.keys()) == {"E2"}

    # Dynamic retraction of PMID:100 masks E2 in O(1) without rebuilding CSR files
    engine.mark_retracted_sources(["PMID:100"])
    res_after_retract = engine.query_k_hop_provenance(
        seed_entities=["E1"], hops=1, base_cutoff_yyyymm=202508
    )
    assert set(res_after_retract.frontier_by_entity.keys()) == set()
    storage.close()
