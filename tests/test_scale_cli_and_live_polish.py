"""
End-to-End Verification for Phase 1 + Phase 2 + Turnkey Polish:
  1. Out-of-core multi-chunk Parquet spill (`chunk_size=128`) + non-inlined `entities.parquet` /
     `relations.parquet` / `partition_map.npy` sidecars (`inline_vocab_limit=0`) + compressed
     `local_heads.npy` CSR (no `sub_indptr.npy`) + hub `beam_width` pruning.
  2. Live NCBI hardening: `NCBI_API_KEY` param injection, rate limiting, `429` `Retry-After`
     backoff, and PubTator 3.0 `@TYPE_ID` autocomplete + native array relation parsing.
  3. Turnkey `logoskg-prov` CLI (`ingest`, `query`, `benchmark`).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import List
import httpx
import pytest

from benchmarks.track_b_open_world import write_sample_pkg25s4_table_c
from src.cli import main as cli_main
from src.engine.read_through import LogosKGProvEngine
from src.mcp_gateway.clients import BiomedicalAPIClient
from src.pkg_loader.ingest_pkg import PKG25S4PartitionBuilder, PKGTripleRecord
from src.storage.hf_sync import MockHubBackend, TieredHubStorageManager


def test_out_of_core_non_inlined_sidecars_and_hub_beam_pruning(tmp_path: Path) -> None:
    # Build 600 triples with chunk_size=128 (forces 5 Parquet disk spills) and
    # inline_vocab_limit=0 (omits entity_to_idx & sub_indptr.npy, forcing sidecar + local_heads load!)
    records: List[PKGTripleRecord] = []
    # High-degree hub `HUB_TP53` fanning out to 80 targets with graded weights
    for i in range(80):
        records.append(
            PKGTripleRecord(
                head="SEED_MUT",
                relation="activates",
                tail="HUB_TP53",
                head_type="mutation",
                tail_type="gene/protein",
                source_id="PMID:500001",
                pub_yyyymm=202501,
                sign=1,
                weight=0.98,
                tax_id=9606,
                cell_type_id=0,
                assay_tier=3,
            )
            if i == 0
            else PKGTripleRecord(
                head="HUB_TP53",
                relation="regulates",
                tail=f"DOWNSTREAM_{i:03d}",
                head_type="gene/protein",
                tail_type="gene/protein",
                source_id=f"PMID:{600000 + i}",
                pub_yyyymm=202502,
                sign=1,
                weight=round(0.99 - i * 0.005, 4),
                tax_id=9606,
                cell_type_id=0,
                assay_tier=2,
            )
        )
    # Add extra background edges across 450 distinct entities
    for j in range(450):
        records.append(
            PKGTripleRecord(
                head=f"NODE_{j:04d}",
                relation="interacts_with",
                tail=f"NODE_{(j + 1) % 450:04d}",
                head_type="gene/protein",
                tail_type="drug/chemical",
                source_id=f"PMID:{700000 + j}",
                pub_yyyymm=202503,
                sign=-1,
                weight=0.85,
                tax_id=9606,
                cell_type_id=0,
                assay_tier=2,
            )
        )

    build_dir = tmp_path / "ooc_build"
    builder = PKG25S4PartitionBuilder(
        num_partitions=8, chunk_size=128, inline_vocab_limit=0
    )
    manifest = builder.build_from_records(records, build_dir)

    assert manifest["vocab_inlined"] is False
    assert "entity_to_idx" not in manifest
    assert not (build_dir / "part_0" / "sub_indptr.npy").exists()
    assert (build_dir / "entities.parquet").exists()
    assert (build_dir / "partition_map.npy").exists()

    storage = TieredHubStorageManager(
        backend=MockHubBackend(tmp_path / "ooc_hub"),
        nvme_cache_dir=tmp_path / "ooc_nvme",
        cache_size=4,
    )
    storage.publish_partition_directory(build_dir)

    engine = LogosKGProvEngine(storage=storage, top_k_per_scope=8)
    # Unpruned 2-hop from SEED_MUT -> HUB_TP53 -> 79 DOWNSTREAM_* nodes
    full_res = engine.query_k_hop_provenance(["SEED_MUT"], hops=2, beam_width=None)
    assert len(full_res.frontier_by_entity) == 79

    # Beam-pruned 2-hop (`beam_width=10`) retains strictly the top-10 highest-confidence targets
    beam_res = engine.query_k_hop_provenance(["SEED_MUT"], hops=2, beam_width=10)
    assert len(beam_res.frontier_by_entity) == 10
    assert "DOWNSTREAM_001" in beam_res.frontier_by_entity
    assert "DOWNSTREAM_075" not in beam_res.frontier_by_entity

    engine.close()


def test_ncbi_api_key_429_retry_backoff_and_live_pubtator_array_schema() -> None:
    recorded_sleeps: List[float] = []
    attempts = {"relations": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "entity/autocomplete" in url:
            assert "api_key=TEST_NCBI_KEY_123" in url
            return httpx.Response(
                200,
                json=[
                    {
                        "_id": "@GENE_BRAF",
                        "name": "BRAF",
                        "biotype": "gene",
                    }
                ],
            )
        if "pubtator3-api/relations" in url:
            assert "api_key=TEST_NCBI_KEY_123" in url
            attempts["relations"] += 1
            if attempts["relations"] == 1:
                return httpx.Response(
                    429,
                    headers={"Retry-After": "0.25"},
                    json={"error": "rate limit"},
                )
            # Return native PubTator 3.0 top-level array payload
            return httpx.Response(
                200,
                json=[
                    {
                        "source": "@GENE_BRAF",
                        "target": "@CHEMICAL_Dabrafenib",
                        "type": "Negative_Correlation",
                        "pmids": ["39102411"],
                        "score": 0.96,
                    }
                ],
            )
        if "clinicaltrials.gov/api/v2/studies" in url:
            # Must NOT leak NCBI_API_KEY to ClinicalTrials.gov
            assert "api_key=" not in url
            return httpx.Response(200, json={"studies": []})
        return httpx.Response(404)

    client = BiomedicalAPIClient(
        transport=httpx.MockTransport(handler),
        ncbi_api_key="TEST_NCBI_KEY_123",
        rate_limit_rps=0.0,
        max_retries=2,
        sleep_fn=recorded_sleeps.append,
    )

    rows = client.pubtator3_normalize_and_extract(
        ["BRAF"], mindate="2025-09", resolve_entity_ids=True
    )
    assert len(rows) == 1
    assert rows[0]["head"] == "BRAF"
    assert rows[0]["tail"] == "Dabrafenib"
    assert rows[0]["head_type"] == "gene/protein"
    assert rows[0]["tail_type"] == "drug/chemical"
    assert rows[0]["sign"] == -1
    assert rows[0]["source_id"] == "PMID:39102411"
    assert recorded_sleeps == [0.25]

    _ = client.clinicaltrials_sync("Dabrafenib")
    client.close()


def test_turnkey_cli_ingest_and_query_end_to_end(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    raw_dir = tmp_path / "raw_table_c"
    out_dir = tmp_path / "built_shards"
    store_dir = tmp_path / "hf_local_store"
    nvme_dir = tmp_path / "nvme_cache"

    write_sample_pkg25s4_table_c(raw_dir)

    rc_ing = cli_main(
        [
            "ingest",
            "--raw-dir",
            str(raw_dir),
            "--out-dir",
            str(out_dir),
            "--partitions",
            "4",
            "--inline-vocab-limit",
            "0",
            "--store-dir",
            str(store_dir),
            "--nvme-cache-dir",
            str(nvme_dir),
        ]
    )
    assert rc_ing == 0
    ing_out = json.loads(capsys.readouterr().out)
    assert ing_out["status"] == "ok"
    assert ing_out["vocab_inlined"] is False

    rc_qry = cli_main(
        [
            "query",
            "--store-dir",
            str(store_dir),
            "--nvme-cache-dir",
            str(nvme_dir),
            "--seed",
            "rs113488022",
            "--target",
            "Dabrafenib",
            "--hops",
            "2",
            "--cutoff",
            "202508",
            "--eval-mode",
            "tier_weighted",
        ]
    )
    assert rc_qry == 0
    qry_out = json.loads(capsys.readouterr().out)
    assert qry_out["target_conflict_report"]["state"] == "COMPATIBLE"
    assert qry_out["frontier_polynomials"]["Dabrafenib"]["P_neg"]["num_terms"] == 1

    # Verify flat local partition directory (`--local-dir <out_dir>`) works directly without --store-dir
    flat_nvme_dir = tmp_path / "flat_nvme_cache"
    eng_local = LogosKGProvEngine.from_local(out_dir, nvme_cache_dir=flat_nvme_dir)
    try:
        res_local = eng_local.query_k_hop_provenance(
            ["rs113488022"], hops=2, target_entity="Dabrafenib", base_cutoff_yyyymm=202508
        )
        assert res_local.target_conflict_report is not None
        assert res_local.target_conflict_report["state"] == "COMPATIBLE"
    finally:
        eng_local.close()

    rc_local_cli = cli_main(
        [
            "query",
            "--local-dir",
            str(out_dir),
            "--nvme-cache-dir",
            str(flat_nvme_dir),
            "--seed",
            "rs113488022",
            "--target",
            "Dabrafenib",
            "--hops",
            "2",
        ]
    )
    assert rc_local_cli == 0
    local_cli_out = json.loads(capsys.readouterr().out)
    assert local_cli_out["target_conflict_report"]["state"] == "COMPATIBLE"

    # Verify raw TSV directory works directly via --local-dir without any partition build step
    rc_raw_cli = cli_main(
        [
            "query",
            "--local-dir",
            str(raw_dir),
            "--seed",
            "rs113488022",
            "--target",
            "Dabrafenib",
            "--hops",
            "2",
        ]
    )
    assert rc_raw_cli == 0
    raw_cli_out = json.loads(capsys.readouterr().out)
    assert raw_cli_out["target_conflict_report"]["state"] == "COMPATIBLE"
