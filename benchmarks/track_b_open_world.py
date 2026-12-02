"""
Track B Benchmark (`benchmarks/track_b_open_world.py`):
`PKG25S4` Open-World Temporal Split ($T_0 = 202508$) + Google Drive WAL Sync + Warm Hit Latency.

Executes a 3-hop translational oncology pathway query:
    `rs113488022` (Mutation) -> `BRAF` (Gene) -> `Dabrafenib` (Drug) -> `NCT06123456` (ClinicalTrial)

Verifies:
  1. Strict $T_0 = 202508$ freeze via `m_valid` blocks post-$T_0$ links in `G_base`.
  2. Cold Open-World Read-Through triggers deterministic FastMCP endpoints on Hop 3 miss,
     normalizing assertions via `QuarantineGate` into `G_delta` (`t >= |T_base|`) and
     flushing `delta_seg_*.parquet` WAL + `passage_store/` to Google Drive.
  3. Warm Cache Hit (both in-session and across a brand-new reloaded session from Drive WAL)
     completes in `< 5.0 ms` with **0 HTTP requests**.
"""

from __future__ import annotations

import json
from pathlib import Path
import statistics
import tempfile
from typing import Any, Dict, List
import httpx

from src.engine.read_through import LogosKGProvEngine
from src.mcp_gateway.clients import BiomedicalAPIClient
from src.pkg_loader.ingest_pkg import PKG25S4PartitionBuilder, stream_pkg25s4_table_c_dir
from src.storage.gdrive_sync import MockDriveBackend, TieredGDriveStorageManager


def write_sample_pkg25s4_table_c(raw_dir: Path) -> None:
    """Write representative `PKG25S4` Table C TSVs spanning all 9 bio-entity classes + Table C hubs."""
    raw_dir.mkdir(parents=True, exist_ok=True)

    (raw_dir / "C01_Papers.tsv").write_text(
        "PMID\tPubYYYYMM\tPublicationType\tIsRetracted\n"
        "38100001\t202406\tJournal Article\t0\n"
        "38100002\t202502\tRandomized Controlled Trial\t0\n"
        "38100003\t202411\tJournal Article\t1\n"
        "39900099\t202610\tClinical Trial, Phase III\t0\n",
        encoding="utf-8",
    )

    # Covers all 9 PKG25S4 bio-entity classes:
    # mutation, gene/protein, drug/chemical, disease, species, cell_line, cell_type, DNA, RNA
    (raw_dir / "C06_BioEntity_Relations.tsv").write_text(
        "Head\tRelation\tTail\tHeadType\tTailType\tSourceID\tPubYYYYMM\tSign\tWeight\tTaxID\tCellTypeID\tAssayTier\tIsRetracted\n"
        "rs113488022\tactivates_kinase\tBRAF\tmutation\tgene/protein\tPMID:38100001\t202406\t1\t0.96\t9606\t501\t2\t0\n"
        "BRAF\tinhibited_by_drug\tDabrafenib\tgene/protein\tdrug/chemical\tPMID:38100002\t202502\t-1\t0.97\t9606\t501\t3\t0\n"
        "BRAF\tinhibited_by_drug\tSorafenib_Retracted\tgene/protein\tdrug/chemical\tPMID:38100003\t202411\t-1\t0.90\t9606\t501\t2\t1\n"
        "A375_Melanoma_Line\tderived_from_cell_type\tMelanocyte\tcell_line\tcell_type\tPMID:38100001\t202406\t1\t0.92\t9606\t501\t2\t0\n"
        "Melanocyte\tpresent_in_species\tHomo_sapiens\tcell_type\tspecies\tPMID:38100001\t202406\t1\t0.99\t9606\t501\t2\t0\n"
        "BRAF_Promoter\ttranscribes_into\tBRAF_mRNA\tDNA\tRNA\tPMID:38100001\t202406\t1\t0.94\t9606\t501\t2\t0\n"
        "BRAF_mRNA\tdrives_disease\tMetastatic_Melanoma\tRNA\tdisease\tPMID:38100001\t202406\t1\t0.91\t9606\t501\t2\t0\n",
        encoding="utf-8",
    )

    # Note: NCT05000111 is pre-T_0 (202504), while NCT06123456 is post-T_0 (202609 -> masked in G_base at T_0=202508)
    (raw_dir / "C11_ClinicalTrials.tsv").write_text(
        "NCT_ID\tIntervention\tCondition\tPhase\tUpdatedYYYYMM\tOutcomeSign\tWeight\tTaxID\n"
        "NCT05000111\tTrametinib\tMetastatic_Melanoma\tPhase 2\t202504\t1\t0.93\t9606\n"
        "NCT06123456\tDabrafenib\tMetastatic_Melanoma\tPhase 3\t202609\t1\t0.98\t9606\n",
        encoding="utf-8",
    )

    (raw_dir / "C15_Patents.tsv").write_text(
        "PatentID\tBioEntity\tEntityType\tGrantYYYYMM\tWeight\n"
        "US11456789B2\tDabrafenib\tdrug/chemical\t202408\t0.89\n",
        encoding="utf-8",
    )

    (raw_dir / "C18_Link_Papers_NIHProjects.tsv").write_text(
        "PMID\tProjectNumber\tFocusEntity\tFocusEntityType\n"
        "38100001\tR01CA202600\tBRAF\tgene/protein\n",
        encoding="utf-8",
    )


def create_mock_ncbi_clinical_transport() -> httpx.MockTransport:
    """Deterministic `httpx.MockTransport` simulating PubTator3, LitVar2, PubMed & CT.gov v2."""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "pubtator3-api/relations" in url:
            return httpx.Response(
                200,
                json={
                    "relations": [
                        {
                            "head": "Dabrafenib",
                            "relation": "inhibits_tumor_growth_in",
                            "tail": "Metastatic_Melanoma",
                            "head_type": "drug/chemical",
                            "tail_type": "disease",
                            "sign": 1,
                            "score": 0.95,
                            "pmid": "39881122",
                            "pub_yyyymm": 202608,
                            "tax_id": 9606,
                            "cell_type_id": 501,
                            "assay_tier": 3,
                            "abstract": "Phase III biomarker follow-up confirming Dabrafenib activity in BRAF V600E melanoma.",
                        }
                    ]
                },
            )
        if "esummary.fcgi" in url:
            return httpx.Response(
                200,
                json={
                    "result": {
                        "39881122": {
                            "pubtype": ["Journal Article", "Clinical Trial, Phase III"],
                            "sortpubdate": "2026/08/15 00:00",
                            "title": "Dabrafenib Phase III Follow-Up",
                        }
                    }
                },
            )
        if "clinicaltrials.gov/api/v2/studies" in url:
            return httpx.Response(
                200,
                json={
                    "studies": [
                        {
                            "protocolSection": {
                                "identificationModule": {"nctId": "NCT06123456"},
                                "statusModule": {
                                    "overallStatus": "COMPLETED",
                                    "lastUpdatePostDateStruct": {"date": "2026-09-10"},
                                },
                                "designModule": {"phases": ["PHASE3"]},
                                "armsInterventionsModule": {
                                    "interventions": [{"name": "Dabrafenib"}]
                                },
                                "conditionsModule": {
                                    "conditions": ["Metastatic_Melanoma"]
                                },
                                "descriptionModule": {
                                    "briefSummary": "Randomized Phase 3 study of Dabrafenib in BRAF-mutant melanoma."
                                },
                            },
                            "derivedOutcomeSign": 1,
                        }
                    ]
                },
            )
        if "litvar2-api/variant/autocomplete" in url:
            return httpx.Response(
                200,
                json=[
                    {
                        "rsid": "rs113488022",
                        "gene": ["BRAF"],
                        "hgvs": "BRAF p.V600E",
                    }
                ],
            )
        return httpx.Response(404, json={"error": f"Unhandled mock URL {url}"})

    return httpx.MockTransport(handler)


def run_track_b_benchmark(warm_trials: int = 25) -> Dict[str, Any]:
    """Execute Track B open-world temporal split + Drive WAL persistence + <5ms warm hit test."""
    cutoff_t0 = 202508

    with tempfile.TemporaryDirectory(
        prefix="logoskg_track_b_", ignore_cleanup_errors=True
    ) as tmp_root:
        root = Path(tmp_root)
        raw_dir = root / "raw_pkg25s4"
        build_dir = root / "build_parts"
        drive_dir = root / "mock_gdrive"
        nvme_s1 = root / "nvme_session_1"
        nvme_s2 = root / "nvme_session_2"

        write_sample_pkg25s4_table_c(raw_dir)
        records = list(stream_pkg25s4_table_c_dir(raw_dir))

        builder = PKG25S4PartitionBuilder(num_partitions=4)
        builder.build_from_records(records, build_dir)

        drive_backend = MockDriveBackend(drive_dir)
        storage_s1 = TieredGDriveStorageManager(
            backend=drive_backend, nvme_cache_dir=nvme_s1, cache_size=4
        )
        storage_s1.publish_partition_directory(build_dir)

        api_client = BiomedicalAPIClient(transport=create_mock_ncbi_clinical_transport())
        engine_s1 = LogosKGProvEngine(
            storage=storage_s1, api_client=api_client, top_k_per_scope=8
        )

        hop_rels = [
            {"activates_kinase"},
            {"inhibited_by_drug"},
            {"evaluated_in_trial"},
        ]

        # Step 1: Frozen G_base at T_0 = 202508 without MCP read-through -> post-T_0 NCT06123456 is masked!
        frozen_res = engine_s1.query_k_hop_provenance(
            seed_entities=["rs113488022"],
            hops=3,
            target_entity="NCT06123456",
            base_cutoff_yyyymm=cutoff_t0,
            allowed_relations_per_hop=hop_rels,
            allow_mcp_read_through=False,
        )
        frozen_blocked = (
            "NCT06123456" not in frozen_res.frontier_by_entity
            and frozen_res.target_conflict_report["state"] == "INSUFFICIENT_EVIDENCE"
        )

        # Step 2: Cold Open-World Read-Through -> misses at Hop 3, invokes MCP, populates G_delta + Drive WAL
        api_client.reset_http_counter()
        cold_res = engine_s1.query_k_hop_provenance(
            seed_entities=["rs113488022"],
            hops=3,
            target_entity="NCT06123456",
            base_cutoff_yyyymm=cutoff_t0,
            allowed_relations_per_hop=hop_rels,
            allow_mcp_read_through=True,
        )
        cold_http_calls = api_client.http_request_count
        flushed_wal_files = storage_s1.flush_pending_wal()

        # Step 3: Warm Cache Hit in Session 1 -> 0 HTTP calls, <5ms latency
        api_client.reset_http_counter()
        warm_latencies_ms: List[float] = []
        warm_res = None
        for _ in range(warm_trials):
            warm_res = engine_s1.query_k_hop_provenance(
                seed_entities=["rs113488022"],
                hops=3,
                target_entity="NCT06123456",
                base_cutoff_yyyymm=cutoff_t0,
                allowed_relations_per_hop=hop_rels,
                allow_mcp_read_through=True,
            )
            warm_latencies_ms.append(warm_res.elapsed_ms)
        warm_s1_http_calls = api_client.http_request_count
        engine_s1.close()

        # Step 4: Brand-New Session 2 reloading from Google Drive `g_base_partitions/` + `g_delta_wal/`
        api_client.reset_http_counter()
        storage_s2 = TieredGDriveStorageManager(
            backend=drive_backend, nvme_cache_dir=nvme_s2, cache_size=4
        )
        engine_s2 = LogosKGProvEngine(
            storage=storage_s2, api_client=api_client, top_k_per_scope=8
        )
        # Prime NVMe LRU once, then time warm query in Session 2
        _ = engine_s2.query_k_hop_provenance(
            seed_entities=["rs113488022"],
            hops=3,
            target_entity="NCT06123456",
            base_cutoff_yyyymm=cutoff_t0,
            allowed_relations_per_hop=hop_rels,
            allow_mcp_read_through=True,
        )
        reloaded_warm_res = engine_s2.query_k_hop_provenance(
            seed_entities=["rs113488022"],
            hops=3,
            target_entity="NCT06123456",
            base_cutoff_yyyymm=cutoff_t0,
            allowed_relations_per_hop=hop_rels,
            allow_mcp_read_through=True,
        )
        session2_http_calls = api_client.http_request_count
        saved_passage = storage_s2.get_passage("PMID:39881122")
        engine_s2.close()
        api_client.close()

    assert warm_res is not None
    median_warm_ms = statistics.median(warm_latencies_ms)
    p95_warm_ms = sorted(warm_latencies_ms)[int(0.95 * (len(warm_latencies_ms) - 1))]

    return {
        "cutoff_t0": cutoff_t0,
        "frozen_post_t0_blocked": frozen_blocked,
        "cold_miss_reasons": cold_res.miss_reasons,
        "cold_http_requests": cold_http_calls,
        "flushed_wal_segments": flushed_wal_files,
        "warm_s1_http_requests": warm_s1_http_calls,
        "warm_s2_reloaded_http_requests": session2_http_calls,
        "warm_median_latency_ms": round(median_warm_ms, 4),
        "warm_p95_latency_ms": round(p95_warm_ms, 4),
        "reloaded_session2_warm_ms": round(reloaded_warm_res.elapsed_ms, 4),
        "passage_store_persisted": saved_passage is not None,
        "target_conflict_report": reloaded_warm_res.target_conflict_report,
    }


if __name__ == "__main__":
    print(json.dumps(run_track_b_benchmark(), indent=2))
