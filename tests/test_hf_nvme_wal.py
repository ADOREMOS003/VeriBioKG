"""
Verification Proof 3: Tiered Hugging Face Hub + Local NVMe SHA-256 LRU Cache, Tamper
Protection, Unsafe-Mmap Prevention, Atomic `G_delta` Parquet WAL Flush & Multi-Session Reload.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List
import httpx
import pytest

from src.engine.read_through import LogosKGProvEngine
from src.pkg_loader.ingest_pkg import PKG25S4PartitionBuilder, PKGTripleRecord
from src.storage.hf_sync import (
    ChecksumMismatchError,
    HuggingFaceHubBackend,
    LocalStoreBackend,
    MockHubBackend,
    TieredHubStorageManager,
    UnsafeMmapPathError,
)


def _sample_records() -> List[PKGTripleRecord]:
    return [
        PKGTripleRecord("GENE_A", "activates", "GENE_B", "gene/protein", "gene/protein", "PMID:1", 202501, 1, 0.9, 9606, 0, 2),
        PKGTripleRecord("GENE_B", "inhibits", "DRUG_C", "gene/protein", "drug/chemical", "PMID:2", 202502, -1, 0.9, 9606, 0, 2),
        PKGTripleRecord("DRUG_C", "treats", "DIS_D", "drug/chemical", "disease", "PMID:3", 202503, 1, 0.9, 9606, 0, 3),
        PKGTripleRecord("MUT_E", "alters", "GENE_A", "mutation", "gene/protein", "PMID:4", 202504, 1, 0.9, 9606, 0, 2),
    ]


def test_never_mmap_directly_over_local_store_folder(tmp_path: Path) -> None:
    local_store = LocalStoreBackend(tmp_path / "VeriBioKG_Hub_Mirror")
    with pytest.raises(UnsafeMmapPathError):
        TieredHubStorageManager(
            backend=local_store,
            nvme_cache_dir=tmp_path / "VeriBioKG_Hub_Mirror" / "nested_cache",
        )


def test_sha256_verification_lru_eviction_and_wal_multi_session_reload(tmp_path: Path) -> None:
    build_dir = tmp_path / "build"
    hub_dir = tmp_path / "mock_hub"
    nvme_s1 = tmp_path / "nvme_1"
    nvme_s2 = tmp_path / "nvme_2"

    PKG25S4PartitionBuilder(num_partitions=4).build_from_records(_sample_records(), build_dir)
    hub = MockHubBackend(hub_dir)

    mgr1 = TieredHubStorageManager(backend=hub, nvme_cache_dir=nvme_s1, cache_size=2)
    mgr1.publish_partition_directory(build_dir)

    # Touch all 4 partitions -> cache_size=2 must evict 2 oldest partitions
    for p in range(4):
        _ = mgr1.get_partition(p)
    assert len(mgr1.cached_partition_ids) == 2
    assert mgr1.eviction_count == 2

    # Corrupt a remote file in Hub store and clear NVMe cache -> must raise ChecksumMismatchError!
    remote_corrupt_target = hub_dir / "g_base_partitions" / "part_0" / "m_valid.npy"
    original_bytes = remote_corrupt_target.read_bytes()
    remote_corrupt_target.write_bytes(b"corrupted-payload")

    mgr_tamper = TieredHubStorageManager(
        backend=hub, nvme_cache_dir=tmp_path / "nvme_tamper", cache_size=2
    )
    with pytest.raises(ChecksumMismatchError):
        mgr_tamper.get_partition(0)
    mgr_tamper.close()

    # Restore valid bytes
    remote_corrupt_target.write_bytes(original_bytes)

    # Append G_delta WAL segments in Session 1 and reload in Session 2
    eng1 = LogosKGProvEngine(storage=mgr1, top_k_per_scope=8)
    admitted = eng1.ingest_delta_assertions(
        [
            {
                "head": "DIS_D",
                "relation": "evaluated_in_trial",
                "tail": "NCT09998888",
                "head_type": "disease",
                "tail_type": "clinical_trial",
                "sign": 1,
                "weight": 0.96,
                "source_id": "NCT09998888",
                "pub_yyyymm": 202610,
                "tax_id": 9606,
                "cell_type_id": 0,
                "assay_tier": 3,
                "summary": "Phase III confirmatory trial.",
            }
        ],
        persist_to_wal=True,
    )
    assert len(admitted) == 1
    assert admitted[0]["triple_id"] >= eng1.total_base_triplets
    flushed = mgr1.flush_pending_wal()
    assert len(flushed) == 1
    mgr1.close()

    # Reload into a completely separate NVMe directory (Session 2)
    mgr2 = TieredHubStorageManager(backend=hub, nvme_cache_dir=nvme_s2, cache_size=2)
    eng2 = LogosKGProvEngine(storage=mgr2, top_k_per_scope=8)
    assert eng2.delta_triplet_count == 1

    # 4-hop query spanning G_base (hops 1-3) + reloaded G_delta (hop 4)
    res = eng2.query_k_hop_provenance(
        seed_entities=["GENE_A"], hops=4, target_entity="NCT09998888"
    )
    assert "NCT09998888" in res.frontier_by_entity
    assert res.target_conflict_report["state"] == "COMPATIBLE"
    assert mgr2.get_passage("NCT09998888")["text"] == "Phase III confirmatory trial."
    mgr2.close()


def test_huggingface_hub_backend_http_upload_list_and_download(tmp_path: Path) -> None:
    """Verify HuggingFaceHubBackend HTTP transport (Bearer token, /commit, /tree, /resolve)."""
    import base64

    remote_files: Dict[str, bytes] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == "Bearer hf_test_token"
        url = str(request.url)

        if "/api/datasets/ADOREMOS003/VeriBioKG-PKG25S4/commit/main" in url:
            lines = request.content.decode("utf-8").splitlines()
            for line in lines:
                rec = json.loads(line)
                if rec.get("key") == "file":
                    val = rec["value"]
                    remote_files[val["path"]] = base64.b64decode(val["content"])
            return httpx.Response(200, json={"commitOid": "abc123"})

        if "/api/datasets/ADOREMOS003/VeriBioKG-PKG25S4/tree/main/" in url:
            rel_dir = url.split("/tree/main/", 1)[1].strip("/")
            prefix = f"{rel_dir}/"
            items = [
                {"type": "file", "path": path}
                for path in sorted(remote_files.keys())
                if path.startswith(prefix) and "/" not in path[len(prefix) :]
            ]
            return httpx.Response(200, json=items)

        if "/datasets/ADOREMOS003/VeriBioKG-PKG25S4/resolve/main/" in url:
            rel_path = url.split("/resolve/main/", 1)[1]
            if rel_path not in remote_files:
                return httpx.Response(404)
            if request.method == "HEAD":
                return httpx.Response(200)
            return httpx.Response(200, content=remote_files[rel_path])

        return httpx.Response(404)

    backend = HuggingFaceHubBackend(
        repo_id="ADOREMOS003/VeriBioKG-PKG25S4",
        token="hf_test_token",
        transport=httpx.MockTransport(handler),
    )

    sample = tmp_path / "sample.txt"
    sample.write_text("atomic-hf-wal-check", encoding="utf-8")
    backend.upload_atomic(sample, "g_delta_wal/delta_seg_test.parquet")

    assert backend.exists("g_delta_wal/delta_seg_test.parquet")
    assert backend.list_files("g_delta_wal") == ["delta_seg_test.parquet"]

    out_file = tmp_path / "downloaded.parquet"
    backend.download_file("g_delta_wal/delta_seg_test.parquet", out_file)
    assert out_file.read_text(encoding="utf-8") == "atomic-hf-wal-check"
    backend.close()
