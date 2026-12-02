"""
Automated Google Drive Tiered Storage Manager (`src/storage/gdrive_sync.py`).

Implements:
1. Dual-mode Google Drive backend auto-detection:
   - Mounted Google Drive (`G:\\My Drive\\LogosKG_Prov` on Windows or
     `/content/drive/MyDrive/LogosKG_Prov` on Google Colab)
   - Google Drive API v3 (`~/.config/logoskg_prov/credentials.json` + `token.json`)
   - Deterministic `MockDriveBackend` for reproducible CI / offline testing
2. Canonical remote folder layout under `LogosKG_Prov/`:
   - `raw_pkg25s4/`         (raw PKG25S4 Table C TSVs)
   - `g_base_partitions/`   (Columnar + LogosKGLarge-compatible CSR shards + Arrow sidecars + manifest.json)
   - `g_delta_wal/`         (append-only `delta_seg_{timestamp}_{uuid}.parquet` WAL segments)
   - `passage_store/`       (auxiliary abstract/trial store keyed by `pmid` / `nct_id`)
3. Safe Local NVMe LRU Cache (`~/.cache/logoskg_prov/`):
   - NEVER `mmap`s directly over a live Google Drive sync folder.
   - Verifies SHA-256 checksums against `manifest.json` before `mmap` loading CSR arrays.
   - Supports global compact sidecars (`entities.parquet`, `relations.parquet`, `partition_map.npy`)
     and compressed local-head CSR (`local_heads.npy`, `local_sub_indptr.npy`) for 30M+ entity KGs.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import threading
from typing import Any, Dict, List, Optional, Sequence, Tuple
import uuid

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq


REMOTE_SUBDIRS: Tuple[str, ...] = (
    "raw_pkg25s4",
    "g_base_partitions",
    "g_delta_wal",
    "passage_store",
)


def compute_sha256(path: Path, chunk_size: int = 1 << 20) -> str:
    """Compute hex SHA-256 digest of a file in streaming chunks."""
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            block = f.read(chunk_size)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


class ChecksumMismatchError(RuntimeError):
    """Raised when a staged partition file fails SHA-256 verification against manifest.json."""


class UnsafeMmapPathError(RuntimeError):
    """Raised if an attempt is made to place the NVMe mmap cache inside a live Drive folder."""


class DriveBackend(ABC):
    """Abstract transport interface for `LogosKG_Prov/` remote storage."""

    @abstractmethod
    def ensure_layout(self) -> None:
        """Ensure the 4 canonical `LogosKG_Prov/` subdirectories exist."""

    @abstractmethod
    def list_files(self, rel_dir: str) -> List[str]:
        """List filenames inside `LogosKG_Prov/<rel_dir>`."""

    @abstractmethod
    def exists(self, rel_path: str) -> bool:
        """Return True if `LogosKG_Prov/<rel_path>` exists."""

    @abstractmethod
    def download_file(self, rel_path: str, local_dest: Path) -> None:
        """Download `LogosKG_Prov/<rel_path>` to `local_dest`."""

    @abstractmethod
    def upload_atomic(self, local_src: Path, rel_dest: str) -> None:
        """Atomically upload `local_src` to `LogosKG_Prov/<rel_dest>` via temp + rename."""

    @property
    @abstractmethod
    def root_identifier(self) -> str:
        """Human-readable identifier or path of the remote root."""


class _FilesystemDriveBackend(DriveBackend):
    """Shared implementation for mounted Google Drive folders and MockDriveBackend."""

    def __init__(self, root_dir: Path) -> None:
        self.root_dir = Path(root_dir).resolve()
        self.ensure_layout()

    @property
    def root_identifier(self) -> str:
        return str(self.root_dir)

    def ensure_layout(self) -> None:
        self.root_dir.mkdir(parents=True, exist_ok=True)
        for sub in REMOTE_SUBDIRS:
            (self.root_dir / sub).mkdir(parents=True, exist_ok=True)

    def list_files(self, rel_dir: str) -> List[str]:
        target = (self.root_dir / rel_dir).resolve()
        if not target.exists():
            return []
        return sorted(
            p.name
            for p in target.iterdir()
            if p.is_file() and not p.name.endswith(".tmp")
        )

    def exists(self, rel_path: str) -> bool:
        return (self.root_dir / rel_path).exists()

    def download_file(self, rel_path: str, local_dest: Path) -> None:
        src = self.root_dir / rel_path
        if not src.exists():
            raise FileNotFoundError(f"Remote Drive object not found: {rel_path}")
        local_dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_dest = local_dest.with_name(f".{local_dest.name}.{uuid.uuid4().hex}.tmp")
        shutil.copy2(src, tmp_dest)
        os.replace(tmp_dest, local_dest)

    def upload_atomic(self, local_src: Path, rel_dest: str) -> None:
        dest = self.root_dir / rel_dest
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_remote = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}.tmp")
        shutil.copy2(local_src, tmp_remote)
        os.replace(tmp_remote, dest)


class MountedDriveBackend(_FilesystemDriveBackend):
    """Mounted Google Drive for Desktop (`G:\\My Drive\\LogosKG_Prov`) or Colab (`/content/drive/...`)."""


class MockDriveBackend(_FilesystemDriveBackend):
    """Deterministic local object-store simulator for CI and multi-session reload tests."""


class GDriveAPIBackend(DriveBackend):
    """
    Google Drive API v3 Backend (`~/.config/logoskg_prov/credentials.json` + `token.json`).

    Uses atomic upload-with-temp-name + `files().update(name=final_name)` rename so readers
    never observe half-written Parquet WAL segments or manifest files.
    """

    SCOPES = ["https://www.googleapis.com/auth/drive.file"]

    def __init__(
        self,
        credentials_path: Optional[Path] = None,
        token_path: Optional[Path] = None,
        root_folder_name: str = "LogosKG_Prov",
        service: Optional[Any] = None,
    ) -> None:
        cfg_dir = Path.home() / ".config" / "logoskg_prov"
        self.credentials_path = Path(credentials_path or (cfg_dir / "credentials.json"))
        self.token_path = Path(token_path or (cfg_dir / "token.json"))
        self.root_folder_name = root_folder_name
        self._service = service or self._authenticate()
        self._folder_cache: Dict[str, str] = {}
        self.ensure_layout()

    @property
    def root_identifier(self) -> str:
        return f"gdrive-api://{self.root_folder_name}"

    def _authenticate(self) -> Any:
        try:
            from google.auth.transport.requests import Request
            from google.oauth2.credentials import Credentials
            from google_auth_oauthlib.flow import InstalledAppFlow
            from googleapiclient.discovery import build
        except ImportError as exc:
            raise RuntimeError(
                "Google Drive API dependencies not installed. Install with `pip install logoskg-prov[gdrive]`."
            ) from exc

        creds = None
        if self.token_path.exists():
            creds = Credentials.from_authorized_user_file(str(self.token_path), self.SCOPES)
        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
            else:
                if not self.credentials_path.exists():
                    raise FileNotFoundError(
                        f"Google Drive OAuth credentials missing at {self.credentials_path}"
                    )
                flow = InstalledAppFlow.from_client_secrets_file(
                    str(self.credentials_path), self.SCOPES
                )
                creds = flow.run_local_server(port=0)
            self.token_path.parent.mkdir(parents=True, exist_ok=True)
            self.token_path.write_text(creds.to_json(), encoding="utf-8")

        return build("drive", "v3", credentials=creds, cache_discovery=False)

    def _ensure_folder(self, name: str, parent_id: Optional[str] = None) -> str:
        cache_key = f"{parent_id or 'root'}/{name}"
        if cache_key in self._folder_cache:
            return self._folder_cache[cache_key]

        q_parts = [
            f"name = '{name}'",
            "mimeType = 'application/vnd.google-apps.folder'",
            "trashed = false",
        ]
        if parent_id:
            q_parts.append(f"'{parent_id}' in parents")
        resp = (
            self._service.files()
            .list(q=" and ".join(q_parts), fields="files(id, name)", pageSize=5)
            .execute()
        )
        files = resp.get("files", [])
        if files:
            folder_id = files[0]["id"]
        else:
            meta: Dict[str, Any] = {
                "name": name,
                "mimeType": "application/vnd.google-apps.folder",
            }
            if parent_id:
                meta["parents"] = [parent_id]
            created = self._service.files().create(body=meta, fields="id").execute()
            folder_id = created["id"]

        self._folder_cache[cache_key] = folder_id
        return folder_id

    def _resolve_parent_and_name(
        self, rel_path: str, create_dirs: bool = False
    ) -> Tuple[Optional[str], str]:
        parts = [p for p in Path(rel_path).parts if p not in ("", ".")]
        parent_id = self._ensure_folder(self.root_folder_name)
        for sub in parts[:-1]:
            if create_dirs:
                parent_id = self._ensure_folder(sub, parent_id)
            else:
                q = (
                    f"name = '{sub}' and mimeType = 'application/vnd.google-apps.folder' "
                    f"and '{parent_id}' in parents and trashed = false"
                )
                resp = self._service.files().list(q=q, fields="files(id)", pageSize=2).execute()
                items = resp.get("files", [])
                if not items:
                    return None, parts[-1]
                parent_id = items[0]["id"]
        return parent_id, parts[-1]

    def ensure_layout(self) -> None:
        root_id = self._ensure_folder(self.root_folder_name)
        for sub in REMOTE_SUBDIRS:
            self._ensure_folder(sub, root_id)

    def list_files(self, rel_dir: str) -> List[str]:
        parts = [p for p in Path(rel_dir).parts if p not in ("", ".")]
        parent_id = self._ensure_folder(self.root_folder_name)
        for sub in parts:
            parent_id = self._ensure_folder(sub, parent_id)
        q = (
            f"'{parent_id}' in parents and trashed = false "
            "and mimeType != 'application/vnd.google-apps.folder'"
        )
        resp = self._service.files().list(q=q, fields="files(name)", pageSize=1000).execute()
        return sorted(
            f["name"]
            for f in resp.get("files", [])
            if not f["name"].endswith(".tmp")
        )

    def _find_file_id(self, parent_id: str, filename: str) -> Optional[str]:
        q = f"name = '{filename}' and '{parent_id}' in parents and trashed = false"
        resp = self._service.files().list(q=q, fields="files(id)", pageSize=2).execute()
        files = resp.get("files", [])
        return files[0]["id"] if files else None

    def exists(self, rel_path: str) -> bool:
        parent_id, name = self._resolve_parent_and_name(rel_path, create_dirs=False)
        if parent_id is None:
            return False
        return self._find_file_id(parent_id, name) is not None

    def download_file(self, rel_path: str, local_dest: Path) -> None:
        from googleapiclient.http import MediaIoBaseDownload

        parent_id, name = self._resolve_parent_and_name(rel_path, create_dirs=False)
        if parent_id is None:
            raise FileNotFoundError(f"Remote folder missing for {rel_path}")
        file_id = self._find_file_id(parent_id, name)
        if file_id is None:
            raise FileNotFoundError(f"Remote file missing: {rel_path}")

        local_dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_dest = local_dest.with_name(f".{local_dest.name}.{uuid.uuid4().hex}.tmp")
        request = self._service.files().get_media(fileId=file_id)
        with open(tmp_dest, "wb") as fh:
            downloader = MediaIoBaseDownload(fh, request)
            done = False
            while not done:
                _, done = downloader.next_chunk()
        os.replace(tmp_dest, local_dest)

    def upload_atomic(self, local_src: Path, rel_dest: str) -> None:
        from googleapiclient.http import MediaFileUpload

        parent_id, final_name = self._resolve_parent_and_name(rel_dest, create_dirs=True)
        assert parent_id is not None
        temp_name = f".{final_name}.{uuid.uuid4().hex}.tmp"
        media = MediaFileUpload(str(local_src), resumable=False)

        created = (
            self._service.files()
            .create(body={"name": temp_name, "parents": [parent_id]}, media_body=media, fields="id")
            .execute()
        )
        new_id = created["id"]

        existing_id = self._find_file_id(parent_id, final_name)
        self._service.files().update(fileId=new_id, body={"name": final_name}).execute()
        if existing_id and existing_id != new_id:
            self._service.files().delete(fileId=existing_id).execute()


@dataclass
class StagedPartition:
    """Memory-mapped CSR + Arrow metadata representation of one `PKG25S4` partition in NVMe cache."""

    partition_id: int
    local_dir: Path
    local_heads: np.ndarray         # mmap_mode='r', uint32, len = |E_active_p|
    local_sub_indptr: np.ndarray    # mmap_mode='r', int64, len = |E_active_p| + 1
    sub_indices: np.ndarray         # mmap_mode='r', uint32/int64, len = |T_p|
    obj_indptr: np.ndarray          # mmap_mode='r', int64, len = |T_p| + 1
    obj_indices: np.ndarray         # mmap_mode='r', uint32/int64, len = |T_p|
    rel_indptr: np.ndarray          # mmap_mode='r', int64, len = |T_p| + 1
    rel_indices: np.ndarray         # mmap_mode='r', uint32/int64, len = |T_p|
    m_valid_base: np.ndarray        # mmap_mode='r', uint8, len = |T_p|
    triplets_meta: pa.Table         # Arrow sidecar table for ProvVar + ScopeSignature
    sub_indptr: Optional[np.ndarray] = None  # Optional dense compatibility array on small graphs

    def close(self) -> None:
        """Explicitly release Windows OS file-mapping handles on all memmapped CSR arrays."""
        for attr in (
            "local_heads",
            "local_sub_indptr",
            "sub_indptr",
            "sub_indices",
            "obj_indptr",
            "obj_indices",
            "rel_indptr",
            "rel_indices",
            "m_valid_base",
        ):
            arr = getattr(self, attr, None)
            mm = getattr(arr, "_mmap", None)
            if mm is not None:
                try:
                    mm.close()
                except Exception:
                    pass


def auto_detect_drive_backend(
    explicit_backend: Optional[DriveBackend] = None,
    fallback_mock_dir: Optional[Path] = None,
) -> DriveBackend:
    if explicit_backend is not None:
        return explicit_backend

    win_mount = Path(r"G:\My Drive")
    colab_mount = Path("/content/drive/MyDrive")
    if win_mount.exists():
        return MountedDriveBackend(win_mount / "LogosKG_Prov")
    if colab_mount.exists():
        return MountedDriveBackend(colab_mount / "LogosKG_Prov")

    creds_path = Path.home() / ".config" / "logoskg_prov" / "credentials.json"
    if creds_path.exists():
        return GDriveAPIBackend(credentials_path=creds_path)

    if fallback_mock_dir is not None:
        return MockDriveBackend(fallback_mock_dir)

    raise FileNotFoundError(
        "No mounted Google Drive (`G:\\My Drive` or `/content/drive/MyDrive`) or OAuth "
        "`~/.config/logoskg_prov/credentials.json` found, and no `fallback_mock_dir` provided."
    )


class TieredGDriveStorageManager:
    """
    Tiered storage manager coordinating Google Drive persistence with a safe local NVMe
    LRU partition cache (`~/.cache/logoskg_prov/`) and asynchronous Parquet WAL flushing.
    """

    REQUIRED_PARTITION_FILES: Tuple[str, ...] = (
        "local_heads.npy",
        "local_sub_indptr.npy",
        "sub_indices.npy",
        "obj_indptr.npy",
        "obj_indices.npy",
        "rel_indptr.npy",
        "rel_indices.npy",
        "m_valid.npy",
        "triplets_meta.parquet",
    )

    GLOBAL_SIDECAR_FILES: Tuple[str, ...] = (
        "entities.parquet",
        "relations.parquet",
        "partition_map.npy",
    )

    def __init__(
        self,
        backend: Optional[DriveBackend] = None,
        nvme_cache_dir: Optional[Path] = None,
        cache_size: int = 8,
        fallback_mock_dir: Optional[Path] = None,
        max_wal_workers: int = 2,
    ) -> None:
        self.backend = auto_detect_drive_backend(backend, fallback_mock_dir=fallback_mock_dir)
        default_cache = Path.home() / ".cache" / "logoskg_prov"
        self.nvme_cache_dir = Path(nvme_cache_dir or default_cache).resolve()
        self.cache_size = max(1, cache_size)

        self._assert_disjoint_from_drive()
        self.nvme_cache_dir.mkdir(parents=True, exist_ok=True)
        for sub in REMOTE_SUBDIRS:
            (self.nvme_cache_dir / sub).mkdir(parents=True, exist_ok=True)

        self._lru_partitions: OrderedDict[int, StagedPartition] = OrderedDict()
        self._global_mmap_handles: List[np.ndarray] = []
        self._eviction_count: int = 0
        self._manifest_cache: Optional[Dict[str, Any]] = None
        self._wal_lock = threading.Lock()
        self._wal_executor = ThreadPoolExecutor(
            max_workers=max_wal_workers, thread_name_prefix="logoskg-wal"
        )
        self._pending_wal_futures: List[Future[str]] = []

    def _assert_disjoint_from_drive(self) -> None:
        if isinstance(self.backend, _FilesystemDriveBackend):
            drive_root = self.backend.root_dir.resolve()
            if (
                self.nvme_cache_dir == drive_root
                or drive_root in self.nvme_cache_dir.parents
                or self.nvme_cache_dir in drive_root.parents
            ):
                raise UnsafeMmapPathError(
                    f"Unsafe NVMe cache path {self.nvme_cache_dir}: overlaps Drive folder {drive_root}. "
                    "Never mmap directly over a live Google Drive sync folder."
                )

    @property
    def eviction_count(self) -> int:
        return self._eviction_count

    @property
    def cached_partition_ids(self) -> List[int]:
        return list(self._lru_partitions.keys())

    # -------------------------------------------------------------------------
    # Base Partition + Global Sidecar Publishing & SHA-256 Verified Staging
    # -------------------------------------------------------------------------

    def publish_partition_directory(self, local_build_dir: Path) -> Dict[str, Any]:
        manifest_path = local_build_dir / "manifest.json"
        if not manifest_path.exists():
            raise FileNotFoundError(f"manifest.json missing in {local_build_dir}")

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

        # Upload global compact sidecars (`entities.parquet`, `relations.parquet`, `partition_map.npy`)
        for fname, expected_sha in manifest.get("global_sidecars_sha256", {}).items():
            src_sidecar = local_build_dir / fname
            actual_sha = compute_sha256(src_sidecar)
            if actual_sha != expected_sha:
                raise ChecksumMismatchError(f"Build checksum mismatch for sidecar {fname}")
            self.backend.upload_atomic(src_sidecar, f"g_base_partitions/{fname}")

        # Upload per-partition CSR + Arrow files
        for part_str, files_dict in manifest.get("partitions", {}).items():
            for fname, expected_sha in files_dict["sha256"].items():
                src_file = local_build_dir / f"part_{part_str}" / fname
                actual_sha = compute_sha256(src_file)
                if actual_sha != expected_sha:
                    raise ChecksumMismatchError(
                        f"Build checksum mismatch for part_{part_str}/{fname}"
                    )
                self.backend.upload_atomic(
                    src_file, f"g_base_partitions/part_{part_str}/{fname}"
                )

        # Upload manifest last so readers only observe complete shard sets
        self.backend.upload_atomic(manifest_path, "g_base_partitions/manifest.json")
        self._manifest_cache = manifest
        return manifest

    def load_manifest(self, force_refresh: bool = False) -> Dict[str, Any]:
        if self._manifest_cache is not None and not force_refresh:
            return self._manifest_cache

        local_manifest = self.nvme_cache_dir / "g_base_partitions" / "manifest.json"
        if force_refresh or not local_manifest.exists():
            self.backend.download_file("g_base_partitions/manifest.json", local_manifest)

        self._manifest_cache = json.loads(local_manifest.read_text(encoding="utf-8"))
        return self._manifest_cache

    def stage_global_sidecar(self, fname: str) -> Path:
        """Stage and SHA-256 verify `entities.parquet`, `relations.parquet`, or `partition_map.npy`."""
        manifest = self.load_manifest()
        sidecar_shas: Dict[str, str] = manifest.get("global_sidecars_sha256", {})
        local_file = self.nvme_cache_dir / "g_base_partitions" / fname
        expected_sha = sidecar_shas.get(fname)

        needs_download = not local_file.exists()
        if not needs_download and expected_sha and compute_sha256(local_file) != expected_sha:
            needs_download = True

        if needs_download:
            self.backend.download_file(f"g_base_partitions/{fname}", local_file)

        if expected_sha:
            actual_sha = compute_sha256(local_file)
            if actual_sha != expected_sha:
                local_file.unlink(missing_ok=True)
                raise ChecksumMismatchError(
                    f"SHA-256 verification failed for global sidecar {fname}: "
                    f"expected {expected_sha}, got {actual_sha}"
                )
        return local_file

    def load_global_partition_map_mmap(self) -> np.ndarray:
        """Memory-map `partition_map.npy` (`uint16`, 60 MB for 30M entities) in local NVMe cache."""
        p_path = self.stage_global_sidecar("partition_map.npy")
        arr = np.load(p_path, mmap_mode="r")
        self._global_mmap_handles.append(arr)
        return arr

    def get_partition(self, partition_id: int) -> StagedPartition:
        """
        Retrieve `partition_id` from the in-memory NVMe LRU cache, or stage from Google Drive
        into `~/.cache/logoskg_prov/g_base_partitions/part_{id}/` with strict SHA-256
        verification BEFORE `mmap`.
        """
        if partition_id in self._lru_partitions:
            self._lru_partitions.move_to_end(partition_id)
            return self._lru_partitions[partition_id]

        manifest = self.load_manifest()
        part_key = str(partition_id)
        if part_key not in manifest.get("partitions", {}):
            raise KeyError(f"Partition {partition_id} not registered in manifest.json")

        sha_map: Dict[str, str] = manifest["partitions"][part_key]["sha256"]
        part_nvme_dir = self.nvme_cache_dir / "g_base_partitions" / f"part_{partition_id}"
        part_nvme_dir.mkdir(parents=True, exist_ok=True)

        for fname, expected_sha in sha_map.items():
            local_file = part_nvme_dir / fname
            needs_download = not local_file.exists()
            if not needs_download and compute_sha256(local_file) != expected_sha:
                needs_download = True

            if needs_download:
                self.backend.download_file(
                    f"g_base_partitions/part_{partition_id}/{fname}", local_file
                )

            actual_sha = compute_sha256(local_file)
            if actual_sha != expected_sha:
                local_file.unlink(missing_ok=True)
                raise ChecksumMismatchError(
                    f"SHA-256 verification failed for staged shard part_{partition_id}/{fname}: "
                    f"expected {expected_sha}, got {actual_sha}"
                )

        dense_sub_path = part_nvme_dir / "sub_indptr.npy"
        dense_sub = (
            np.load(dense_sub_path, mmap_mode="r") if dense_sub_path.exists() else None
        )

        staged = StagedPartition(
            partition_id=partition_id,
            local_dir=part_nvme_dir,
            local_heads=np.load(part_nvme_dir / "local_heads.npy", mmap_mode="r"),
            local_sub_indptr=np.load(part_nvme_dir / "local_sub_indptr.npy", mmap_mode="r"),
            sub_indices=np.load(part_nvme_dir / "sub_indices.npy", mmap_mode="r"),
            obj_indptr=np.load(part_nvme_dir / "obj_indptr.npy", mmap_mode="r"),
            obj_indices=np.load(part_nvme_dir / "obj_indices.npy", mmap_mode="r"),
            rel_indptr=np.load(part_nvme_dir / "rel_indptr.npy", mmap_mode="r"),
            rel_indices=np.load(part_nvme_dir / "rel_indices.npy", mmap_mode="r"),
            m_valid_base=np.load(part_nvme_dir / "m_valid.npy", mmap_mode="r"),
            triplets_meta=pq.read_table(part_nvme_dir / "triplets_meta.parquet", memory_map=False),
            sub_indptr=dense_sub,
        )

        while len(self._lru_partitions) >= self.cache_size:
            _, evicted = self._lru_partitions.popitem(last=False)
            evicted.close()
            self._eviction_count += 1

        self._lru_partitions[partition_id] = staged
        return staged

    # -------------------------------------------------------------------------
    # Append-Only `G_delta` Parquet WAL & Multi-Session Reload
    # -------------------------------------------------------------------------

    WAL_SCHEMA = pa.schema(
        [
            ("triple_id", pa.uint64()),
            ("head", pa.string()),
            ("relation", pa.string()),
            ("tail", pa.string()),
            ("head_type", pa.string()),
            ("tail_type", pa.string()),
            ("sign", pa.int8()),
            ("weight", pa.float64()),
            ("source_id", pa.string()),
            ("pub_yyyymm", pa.uint32()),
            ("tax_id", pa.uint32()),
            ("cell_type_id", pa.uint32()),
            ("assay_tier", pa.uint8()),
            ("is_valid", pa.bool_()),
        ]
    )

    def append_delta_wal_async(self, records: Sequence[Dict[str, Any]]) -> Optional[Future[str]]:
        if not records:
            return None

        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        seg_name = f"delta_seg_{ts}_{uuid.uuid4().hex[:10]}.parquet"
        local_wal_dir = self.nvme_cache_dir / "g_delta_wal"
        local_wal_dir.mkdir(parents=True, exist_ok=True)

        tmp_local = local_wal_dir / f".{seg_name}.tmp"
        final_local = local_wal_dir / seg_name

        cols = {field.name: [row[field.name] for row in records] for field in self.WAL_SCHEMA}
        table = pa.Table.from_pydict(cols, schema=self.WAL_SCHEMA)
        pq.write_table(table, tmp_local, compression="snappy")
        os.replace(tmp_local, final_local)

        def _upload_task() -> str:
            self.backend.upload_atomic(final_local, f"g_delta_wal/{seg_name}")
            return seg_name

        with self._wal_lock:
            fut = self._wal_executor.submit(_upload_task)
            self._pending_wal_futures.append(fut)
            return fut

    def flush_pending_wal(self, timeout: float = 30.0) -> List[str]:
        with self._wal_lock:
            pending = list(self._pending_wal_futures)
            self._pending_wal_futures.clear()
        return [f.result(timeout=timeout) for f in pending]

    def load_all_delta_wal_records(self) -> List[Dict[str, Any]]:
        self.flush_pending_wal()
        remote_segments = sorted(
            name
            for name in self.backend.list_files("g_delta_wal")
            if name.startswith("delta_seg_") and name.endswith(".parquet")
        )
        local_wal_dir = self.nvme_cache_dir / "g_delta_wal"
        local_wal_dir.mkdir(parents=True, exist_ok=True)

        by_triple_id: Dict[int, Dict[str, Any]] = {}
        for seg_name in remote_segments:
            local_seg = local_wal_dir / seg_name
            if not local_seg.exists():
                self.backend.download_file(f"g_delta_wal/{seg_name}", local_seg)
            table = pq.read_table(local_seg, memory_map=False)
            for row in table.to_pylist():
                by_triple_id[int(row["triple_id"])] = row

        return [by_triple_id[k] for k in sorted(by_triple_id.keys())]

    # -------------------------------------------------------------------------
    # Passage Store (`LogosKG_Prov/passage_store/` keyed by PMID / NCT ID)
    # -------------------------------------------------------------------------

    @staticmethod
    def _sanitize_doc_key(source_id: str) -> str:
        safe = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in source_id)
        return f"{safe}.json"

    def put_passage(self, source_id: str, payload: Dict[str, Any]) -> str:
        fname = self._sanitize_doc_key(source_id)
        local_dir = self.nvme_cache_dir / "passage_store"
        local_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = local_dir / f".{fname}.{uuid.uuid4().hex}.tmp"
        final_path = local_dir / fname
        record = {"source_id": source_id, **payload}
        tmp_path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, final_path)
        self.backend.upload_atomic(final_path, f"passage_store/{fname}")
        return fname

    def get_passage(self, source_id: str) -> Optional[Dict[str, Any]]:
        fname = self._sanitize_doc_key(source_id)
        local_path = self.nvme_cache_dir / "passage_store" / fname
        if not local_path.exists():
            if not self.backend.exists(f"passage_store/{fname}"):
                return None
            self.backend.download_file(f"passage_store/{fname}", local_path)
        return json.loads(local_path.read_text(encoding="utf-8"))

    def close(self) -> None:
        self.flush_pending_wal()
        while self._lru_partitions:
            _, staged = self._lru_partitions.popitem(last=False)
            staged.close()
        for mm_arr in self._global_mmap_handles:
            mm = getattr(mm_arr, "_mmap", None)
            if mm is not None:
                try:
                    mm.close()
                except Exception:
                    pass
        self._global_mmap_handles.clear()
        self._wal_executor.shutdown(wait=True)
