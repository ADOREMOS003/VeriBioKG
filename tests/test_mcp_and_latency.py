"""
Verification Proof 5: FastMCP Gateway Tools, Frontier-Miss Detector, Quarantine Gate,
and Sub-5ms Warm Read-Through Hit Latency across Locally Cached `PKG25S4` Partitions + `G_delta`
with 0 HTTP Requests (`Track B`).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import random
import statistics
from typing import List

from benchmarks.track_b_open_world import (
    create_mock_ncbi_clinical_transport,
    run_track_b_benchmark,
)
from src.engine.read_through import FrontierMissReason, LogosKGProvEngine
from src.mcp_gateway.clients import BiomedicalAPIClient
from src.mcp_gateway.server import create_biomedical_mcp_server
from src.pkg_loader.ingest_pkg import PKG25S4PartitionBuilder, PKGTripleRecord
from src.storage.gdrive_sync import MockDriveBackend, TieredGDriveStorageManager


def test_track_b_cold_read_through_and_sub_5ms_zero_http_warm_hit() -> None:
    report = run_track_b_benchmark(warm_trials=30)
    assert report["frozen_post_t0_blocked"] is True
    assert "hop_3:EMPTY_FRONTIER" in report["cold_miss_reasons"]
    assert report["cold_http_requests"] >= 1
    assert len(report["flushed_wal_segments"]) >= 1

    # Warm hit invariants: 0 HTTP requests and < 5.0 ms latency!
    assert report["warm_s1_http_requests"] == 0
    assert report["warm_s2_reloaded_http_requests"] == 0
    assert report["warm_median_latency_ms"] < 5.0
    assert report["reloaded_session2_warm_ms"] < 5.0
    assert report["passage_store_persisted"] is True
    assert report["target_conflict_report"]["state"] == "COMPATIBLE"


def test_fastmcp_server_exposes_all_four_biomedical_tools() -> None:
    client = BiomedicalAPIClient(transport=create_mock_ncbi_clinical_transport())
    mcp = create_biomedical_mcp_server(api_client=client)

    async def _inspect_and_call() -> None:
        tools = await mcp.list_tools() if hasattr(mcp, "list_tools") else await mcp.get_tools()
        tool_names = (
            {t.name for t in tools} if isinstance(tools, list) else set(tools.keys())
        )
        expected = {
            "pubtator3_normalize_and_extract",
            "litvar2_resolve_mutation",
            "pubmed_retraction_and_metadata",
            "clinicaltrials_sync",
        }
        assert expected.issubset(tool_names)

    asyncio.run(_inspect_and_call())
    # Also verify direct client determinism
    lv = client.litvar2_resolve_mutation("BRAF V600E")
    assert lv["rsid"] == "rs113488022"
    client.close()


def test_frontier_miss_entropy_and_scale_sub_5ms_warm_latency(tmp_path: Path) -> None:
    """
    Verify < 5.0 ms warm read-through hit latency on a larger 5,000-triple, 8-partition
    `PKG25S4` graph + `G_delta` overlay, plus high-entropy conflict detection.
    """
    rng = random.Random(99)
    records: List[PKGTripleRecord] = [
        PKGTripleRecord("MUT_SEED", "targets", "GENE_HUB", "mutation", "gene/protein", "PMID:1", 202501, 1, 0.95, 9606, 10, 2),
        # Equal-tier opposing preclinical assertions -> high conflict entropy (1.0 bit, tier < 3)
        PKGTripleRecord("GENE_HUB", "modulates", "DRUG_X", "gene/protein", "drug/chemical", "PMID:2", 202502, 1, 0.90, 9606, 10, 2),
        PKGTripleRecord("GENE_HUB", "modulates", "DRUG_X", "gene/protein", "drug/chemical", "PMID:3", 202502, -1, 0.90, 9606, 10, 2),
    ]
    for i in range(5000):
        records.append(
            PKGTripleRecord(
                head=f"BG_NODE_{rng.randint(0, 800)}",
                relation="co_occurs",
                tail=f"BG_NODE_{rng.randint(0, 800)}",
                head_type="gene/protein",
                tail_type="disease",
                source_id=f"PMID:{100000 + i}",
                pub_yyyymm=202406,
                sign=1,
                weight=0.85,
                tax_id=9606,
                cell_type_id=0,
                assay_tier=2,
            )
        )

    build_dir = tmp_path / "scale_build"
    PKG25S4PartitionBuilder(num_partitions=8).build_from_records(records, build_dir)
    storage = TieredGDriveStorageManager(
        backend=MockDriveBackend(tmp_path / "scale_drive"),
        nvme_cache_dir=tmp_path / "scale_nvme",
        cache_size=8,
    )
    storage.publish_partition_directory(build_dir)
    engine = LogosKGProvEngine(storage=storage, top_k_per_scope=8)

    # Check high conflict entropy detector at hop 2 before Phase III resolution
    hop2 = engine.query_k_hop_provenance(["MUT_SEED"], hops=2, target_entity="DRUG_X")
    miss_reason = engine.detect_frontier_miss(
        hop2.rust_frontier_by_idx, entropy_threshold=0.85, target_entity="DRUG_X"
    )
    assert miss_reason == FrontierMissReason.HIGH_CONFLICT_ENTROPY

    # Append G_delta Phase III trial link DRUG_X -> NCT07770000
    engine.ingest_delta_assertions(
        [
            {
                "head": "DRUG_X",
                "relation": "evaluated_in_trial",
                "tail": "NCT07770000",
                "head_type": "drug/chemical",
                "tail_type": "clinical_trial",
                "sign": 1,
                "weight": 0.98,
                "source_id": "NCT07770000",
                "pub_yyyymm": 202609,
                "tax_id": 9606,
                "cell_type_id": 10,
                "assay_tier": 3,
            }
        ],
        persist_to_wal=True,
    )
    storage.flush_pending_wal()

    # Warm-up 1 call, then measure 20 warm 3-hop queries across 5,000-triple G_base + G_delta
    _ = engine.query_k_hop_provenance(["MUT_SEED"], hops=3, target_entity="NCT07770000")
    timings = [
        engine.query_k_hop_provenance(["MUT_SEED"], hops=3, target_entity="NCT07770000").elapsed_ms
        for _ in range(20)
    ]
    assert statistics.median(timings) < 5.0
    storage.close()
