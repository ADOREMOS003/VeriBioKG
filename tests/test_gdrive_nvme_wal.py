"""
Verification Proof 3: Tiered Google Drive + Local NVMe SHA-256 LRU Cache, Tamper
Protection, Unsafe-Mmap Prevention, Atomic `G_delta` Parquet WAL Flush & Multi-Session Reload.
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any, Dict, List

import pytest

from src.engine.read_through import LogosKGProvEngine
from src.pkg_loader.ingest_pkg import PKG25S4PartitionBuilder, PKGTripleRecord
from src.storage.gdrive_sync import (
    ChecksumMismatchError,
    GDriveAPIBackend,
    MockDriveBackend,
    MountedDriveBackend,
    TieredGDriveStorageManager,
    UnsafeMmapPathError,
)


def _sample_records() -> List[PKGTripleRecord]:
    return [
        PKGTripleRecord("GENE_A", "activates", "GENE_B", "gene/protein", "gene/protein", "PMID:1", 202501, 1, 0.9, 9606, 0, 2),
        PKGTripleRecord("GENE_B", "inhibits", "DRUG_C", "gene/protein", "drug/chemical", "PMID:2", 202502, -1, 0.9, 9606, 0, 2),
        PKGTripleRecord("DRUG_C", "treats", "DIS_D", "drug/chemical", "disease", "PMID:3", 202503, 1, 0.9, 9606, 0, 3),
        PKGTripleRecord("MUT_E", "alters", "GENE_A", "mutation", "gene/protein", "PMID:4", 202504, 1, 0.9, 9606, 0, 2),
    ]


def test_never_mmap_directly_over_drive_sync_folder(tmp_path: Path) -> None:
    mounted_drive = MountedDriveBackend(tmp_path / "MyDrive" / "LogosKG_Prov")
    with pytest.raises(UnsafeMmapPathError):
        TieredGDriveStorageManager(
            backend=mounted_drive,
            nvme_cache_dir=tmp_path / "MyDrive" / "LogosKG_Prov" / "nested_cache",
        )


def test_sha256_verification_lru_eviction_and_wal_multi_session_reload(tmp_path: Path) -> None:
    build_dir = tmp_path / "build"
    drive_dir = tmp_path / "mock_drive"
    nvme_s1 = tmp_path / "nvme_1"
    nvme_s2 = tmp_path / "nvme_2"

    PKG25S4PartitionBuilder(num_partitions=4).build_from_records(_sample_records(), build_dir)
    drive = MockDriveBackend(drive_dir)

    mgr1 = TieredGDriveStorageManager(backend=drive, nvme_cache_dir=nvme_s1, cache_size=2)
    mgr1.publish_partition_directory(build_dir)

    # Touch all 4 partitions -> cache_size=2 must evict 2 oldest partitions
    for p in range(4):
        _ = mgr1.get_partition(p)
    assert len(mgr1.cached_partition_ids) == 2
    assert mgr1.eviction_count == 2

    # Corrupt a remote file on Drive and clear NVMe cache -> must raise ChecksumMismatchError!
    remote_corrupt_target = drive_dir / "g_base_partitions" / "part_0" / "m_valid.npy"
    original_bytes = remote_corrupt_target.read_bytes()
    remote_corrupt_target.write_bytes(b"corrupted-payload")

    mgr_tamper = TieredGDriveStorageManager(
        backend=drive, nvme_cache_dir=tmp_path / "nvme_tamper", cache_size=2
    )
    with pytest.raises(ChecksumMismatchError):
        mgr_tamper.get_partition(0)
    mgr_tamper.close()

    # Restore valid bytes on Drive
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
    mgr2 = TieredGDriveStorageManager(backend=drive, nvme_cache_dir=nvme_s2, cache_size=2)
    eng2 = LogosKGProvEngine(storage=mgr2, top_k_per_scope=8)
    assert eng2.delta_triplet_count == 1

    # 4-hop query spanning G_base (hops 1-3) + reloaded G_delta (hop 4)
    res = eng2.query_k_hop_provenance(
        seed_entities=["GENE_A"], hops=4, target_entity="NCT09998888"
    )
    assert "NCT09998888" in res.frontier_by_entity
    # (+1) * (-1) * (+1) * (+1) = negative pathway polarity -> COMPATIBLE
    assert res.target_conflict_report["state"] == "COMPATIBLE"
    assert mgr2.get_passage("NCT09998888")["text"] == "Phase III confirmatory trial."
    mgr2.close()


def test_gdrive_api_v3_atomic_temp_upload_and_rename_hook(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify the live Google Drive API v3 adapter's atomic temp-upload + rename workflow."""

    class FakeFilesResource:
        def __init__(self, store: Dict[str, Dict[str, Any]]) -> None:
            self.store = store
            self._counter = 0

        def list(self, q: str, fields: str = "", pageSize: int = 100) -> Any:
            class _Req:
                def __init__(self, items: List[Dict[str, Any]]) -> None:
                    self._items = items

                def execute(self) -> Dict[str, Any]:
                    return {"files": self._items}

            matches = []
            for fid, meta in self.store.items():
                if f"name = '{meta['name']}'" in q or "name =" not in q:
                    if " in parents" in q:
                        parent = q.split("' in parents")[0].split("'")[-1]
                        if parent not in meta.get("parents", []):
                            continue
                    if "mimeType = 'application/vnd.google-apps.folder'" in q:
                        if meta["mimeType"] != "application/vnd.google-apps.folder":
                            continue
                    if "mimeType != 'application/vnd.google-apps.folder'" in q:
                        if meta["mimeType"] == "application/vnd.google-apps.folder":
                            continue
                    matches.append({"id": fid, "name": meta["name"]})
            return _Req(matches)

        def create(self, body: Dict[str, Any], media_body: Any = None, fields: str = "id") -> Any:
            self._counter += 1
            fid = f"id_{self._counter}"
            data = Path(media_body.filename).read_bytes() if media_body is not None else b""
            self.store[fid] = {
                "id": fid,
                "name": body["name"],
                "parents": body.get("parents", []),
                "mimeType": body.get("mimeType", "application/octet-stream"),
                "bytes": data,
            }

            class _Req:
                def execute(self) -> Dict[str, str]:
                    return {"id": fid}

            return _Req()

        def update(self, fileId: str, body: Dict[str, Any]) -> Any:
            self.store[fileId]["name"] = body["name"]

            class _Req:
                def execute(self) -> Dict[str, str]:
                    return {"id": fileId}

            return _Req()

        def delete(self, fileId: str) -> Any:
            self.store.pop(fileId, None)

            class _Req:
                def execute(self) -> Dict[str, Any]:
                    return {}

            return _Req()

        def get_media(self, fileId: str) -> bytes:
            return self.store[fileId]["bytes"]

    class FakeDriveService:
        def __init__(self) -> None:
            self.store: Dict[str, Dict[str, Any]] = {}
            self._files = FakeFilesResource(self.store)

        def files(self) -> FakeFilesResource:
            return self._files

    # Stub googleapiclient.http classes so test runs offline without google-api-python-client installed
    import types
    import sys

    fake_http_mod = types.ModuleType("googleapiclient.http")

    class FakeMediaFileUpload:
        def __init__(self, filename: str, resumable: bool = False) -> None:
            self.filename = filename

    class FakeMediaIoBaseDownload:
        def __init__(self, fh: io.BufferedWriter, payload: bytes) -> None:
            self.fh = fh
            self.payload = payload

        def next_chunk(self):
            self.fh.write(self.payload)
            return None, True

    fake_http_mod.MediaFileUpload = FakeMediaFileUpload
    fake_http_mod.MediaIoBaseDownload = FakeMediaIoBaseDownload
    fake_pkg = types.ModuleType("googleapiclient")
    fake_pkg.http = fake_http_mod
    monkeypatch.setitem(sys.modules, "googleapiclient", fake_pkg)
    monkeypatch.setitem(sys.modules, "googleapiclient.http", fake_http_mod)

    svc = FakeDriveService()
    api_backend = GDriveAPIBackend(service=svc)

    sample = tmp_path / "sample.txt"
    sample.write_text("atomic-wal-check", encoding="utf-8")
    api_backend.upload_atomic(sample, "g_delta_wal/delta_seg_test.parquet")

    assert api_backend.exists("g_delta_wal/delta_seg_test.parquet")
    assert api_backend.list_files("g_delta_wal") == ["delta_seg_test.parquet"]

    out_file = tmp_path / "downloaded.parquet"
    api_backend.download_file("g_delta_wal/delta_seg_test.parquet", out_file)
    assert out_file.read_text(encoding="utf-8") == "atomic-wal-check"
