"""
Automated Hugging Face Hub Tiered Storage Manager (`src/storage/hf_sync.py`).

Implements:
1. Multi-mode remote/local storage backends:
   - `HuggingFaceHubBackend` (`huggingface.co/datasets/{repo_id}` via `huggingface_hub.HfApi`
     when installed or built-in `httpx` Dataset Hub API + `HF_TOKEN` auth)
   - `LocalStoreBackend` (local or mounted dataset repository mirror)
   - `MockHubBackend` (deterministic local object-store simulator for CI & offline tests)
2. Canonical repository layout under `{repo_id}/`:
   - `raw_pkg25s4/`         (raw PKG25S4 Table C TSVs)
   - `g_base_partitions/`   (Columnar + LogosKGLarge-compatible CSR shards + Arrow sidecars + manifest.json)
   - `g_delta_wal/`         (append-only `delta_seg_{timestamp}_{uuid}.parquet` WAL segments)
   - `passage_store/`       (auxiliary abstract/trial store keyed by `pmid` / `nct_id`)
3. Safe Local NVMe LRU Cache (`~/.cache/veribiokg/`):
   - NEVER `mmap`s directly over a live synced repository directory.
   - Verifies SHA-256 checksums against `manifest.json` before `mmap` loading CSR arrays.
   - Supports global compact sidecars (`entities.parquet`, `relations.parquet`, `partition_map.npy`)
     and compressed local-head CSR (`local_heads.npy`, `local_sub_indptr.npy`) for 30M+ entity KGs.
   - Flushes immutable `G_delta` Parquet WAL segments asynchronously via atomic writes.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
import base64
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

import httpx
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
    """Raised if an attempt is made to place the NVMe mmap cache inside a live dataset store folder."""


class StorageBackend(ABC):
    """Abstract transport interface for remote Hugging Face Hub or local dataset storage."""

    @abstractmethod
    def ensure_layout(self) -> None:
        """Ensure the 4 canonical dataset subdirectories exist."""

    @abstractmethod
    def list_files(self, rel_dir: str) -> List[str]:
        """List filenames inside `<repo>/<rel_dir>`."""

    @abstractmethod
    def exists(self, rel_path: str) -> bool:
        """Return True if `<repo>/<rel_path>` exists."""

    @abstractmethod
    def download_file(self, rel_path: str, local_dest: Path) -> None:
        """Download `<repo>/<rel_path>` to `local_dest`."""

    @abstractmethod
    def upload_atomic(self, local_src: Path, rel_dest: str) -> None:
        """Atomically upload `local_src` to `<repo>/<rel_dest>`."""

    @property
    @abstractmethod
    def root_identifier(self) -> str:
        """Human-readable identifier or URI of the remote dataset root."""


class _FilesystemHubBackend(StorageBackend):
    """Shared atomic filesystem backend for local dataset stores/shards and `MockHubBackend`."""

    def __init__(self, root_dir: Path) -> None:
        self.root_dir = Path(root_dir).resolve()
        self.ensure_layout()

    @property
    def root_identifier(self) -> str:
        return str(self.root_dir)

    def _is_flat_layout(self) -> bool:
        """Return True for a flat partition build directory (`<root>/manifest.json`)."""
        return (self.root_dir / "manifest.json").is_file() and not (
            self.root_dir / "g_base_partitions" / "manifest.json"
        ).is_file()

    def _resolve_rel_path(self, rel_path: str) -> Path:
        clean = rel_path.strip("/")
        if self._is_flat_layout():
            if clean == "g_base_partitions":
                return self.root_dir
            prefix = "g_base_partitions/"
            if clean.startswith(prefix):
                return self.root_dir / clean[len(prefix) :]
        return self.root_dir / clean

    def ensure_layout(self) -> None:
        self.root_dir.mkdir(parents=True, exist_ok=True)
        if self._is_flat_layout():
            return
        for sub in REMOTE_SUBDIRS:
            (self.root_dir / sub).mkdir(parents=True, exist_ok=True)

    def list_files(self, rel_dir: str) -> List[str]:
        target = self._resolve_rel_path(rel_dir).resolve()
        if not target.exists():
            return []
        return sorted(
            p.name
            for p in target.iterdir()
            if p.is_file() and not p.name.endswith(".tmp")
        )

    def exists(self, rel_path: str) -> bool:
        return self._resolve_rel_path(rel_path).exists()

    def download_file(self, rel_path: str, local_dest: Path) -> None:
        src = self._resolve_rel_path(rel_path)
        if not src.exists():
            raise FileNotFoundError(f"Dataset object not found: {rel_path}")
        local_dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_dest = local_dest.with_name(f".{local_dest.name}.{uuid.uuid4().hex}.tmp")
        shutil.copy2(src, tmp_dest)
        os.replace(tmp_dest, local_dest)

    def upload_atomic(self, local_src: Path, rel_dest: str) -> None:
        dest = self._resolve_rel_path(rel_dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_remote = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}.tmp")
        shutil.copy2(local_src, tmp_remote)
        os.replace(tmp_remote, dest)


class LocalStoreBackend(_FilesystemHubBackend):
    """Local dataset store or flat partition build directory (`VERIBIOKG_STORE_DIR` / `--local-dir`)."""


class MockHubBackend(_FilesystemHubBackend):
    """Deterministic local object-store simulator for CI and multi-session reload tests."""


class HuggingFaceHubBackend(StorageBackend):
    """
    Hugging Face Hub Dataset Repository Backend (`huggingface.co/datasets/{repo_id}`).

    Uses `huggingface_hub.HfApi` when installed (and no custom `httpx.BaseTransport` is injected),
    or falls back to built-in `httpx` Dataset Hub API endpoints with `HF_TOKEN` authentication
    and atomic `.tmp` + `os.replace` local downloads.
    """

    HF_ENDPOINT = "https://huggingface.co"

    def __init__(
        self,
        repo_id: str = "ADOREMOS003/VeriBioKG-PKG25S4",
        revision: str = "main",
        token: Optional[str] = None,
        hf_api: Optional[Any] = None,
        transport: Optional[httpx.BaseTransport] = None,
        timeout: float = 30.0,
    ) -> None:
        self.repo_id = repo_id.strip("/")
        self.revision = revision
        self.token = (
            token
            if token is not None
            else (os.environ.get("HF_TOKEN", "").strip() or None)
        )
        self._hf_api = hf_api
        if self._hf_api is None and transport is None:
            try:
                from huggingface_hub import HfApi

                self._hf_api = HfApi(token=self.token)
            except ImportError:
                self._hf_api = None

        headers: Dict[str, str] = {
            "User-Agent": "VeriBioKG/0.1 (HuggingFace Dataset Tiered Storage)"
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        self._http = httpx.Client(
            transport=transport or httpx.HTTPTransport(),
            timeout=timeout,
            headers=headers,
            follow_redirects=True,
        )

    @property
    def root_identifier(self) -> str:
        return f"hf://datasets/{self.repo_id}@{self.revision}"

    def ensure_layout(self) -> None:
        # Hugging Face Hub Git repositories create subdirectories implicitly on commit
        return None

    @staticmethod
    def _clean_rel(rel_path: str) -> str:
        return str(rel_path).replace("\\", "/").strip("/")

    def list_files(self, rel_dir: str) -> List[str]:
        clean_dir = self._clean_rel(rel_dir)
        if self._hf_api is not None:
            try:
                entries = self._hf_api.list_repo_tree(
                    repo_id=self.repo_id,
                    path_in_repo=clean_dir,
                    revision=self.revision,
                    repo_type="dataset",
                    recursive=False,
                )
            except Exception:
                return []
            names: List[str] = []
            prefix = f"{clean_dir}/" if clean_dir else ""
            for item in entries:
                path_val = getattr(item, "path", "")
                if path_val and not getattr(item, "tree_id", None):
                    fname = path_val[len(prefix) :] if path_val.startswith(prefix) else Path(path_val).name
                    if fname and not fname.endswith(".tmp"):
                        names.append(fname)
            return sorted(names)

        url = f"{self.HF_ENDPOINT}/api/datasets/{self.repo_id}/tree/{self.revision}/{clean_dir}"
        resp = self._http.get(url)
        if resp.status_code == 404:
            return []
        resp.raise_for_status()
        items = resp.json()
        prefix = f"{clean_dir}/" if clean_dir else ""
        out: List[str] = []
        for entry in items:
            if entry.get("type") == "file":
                p = str(entry.get("path", ""))
                fname = p[len(prefix) :] if p.startswith(prefix) else Path(p).name
                if fname and not fname.endswith(".tmp"):
                    out.append(fname)
        return sorted(out)

    def exists(self, rel_path: str) -> bool:
        clean_path = self._clean_rel(rel_path)
        if self._hf_api is not None:
            return bool(
                self._hf_api.file_exists(
                    repo_id=self.repo_id,
                    filename=clean_path,
                    revision=self.revision,
                    repo_type="dataset",
                )
            )
        url = f"{self.HF_ENDPOINT}/datasets/{self.repo_id}/resolve/{self.revision}/{clean_path}"
        resp = self._http.head(url)
        return resp.status_code == 200

    def download_file(self, rel_path: str, local_dest: Path) -> None:
        clean_path = self._clean_rel(rel_path)
        local_dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_dest = local_dest.with_name(f".{local_dest.name}.{uuid.uuid4().hex}.tmp")

        if self._hf_api is not None:
            downloaded = Path(
                self._hf_api.hf_hub_download(
                    repo_id=self.repo_id,
                    filename=clean_path,
                    revision=self.revision,
                    repo_type="dataset",
                )
            )
            shutil.copy2(downloaded, tmp_dest)
            os.replace(tmp_dest, local_dest)
            return

        url = f"{self.HF_ENDPOINT}/datasets/{self.repo_id}/resolve/{self.revision}/{clean_path}"
        resp = self._http.get(url)
        if resp.status_code == 404:
            raise FileNotFoundError(f"Hugging Face dataset file missing: {clean_path}")
        resp.raise_for_status()
        tmp_dest.write_bytes(resp.content)
        os.replace(tmp_dest, local_dest)

    def upload_atomic(self, local_src: Path, rel_dest: str) -> None:
        clean_dest = self._clean_rel(rel_dest)
        if self._hf_api is not None:
            self._hf_api.upload_file(
                path_or_fileobj=str(local_src),
                path_in_repo=clean_dest,
                repo_id=self.repo_id,
                revision=self.revision,
                repo_type="dataset",
                commit_message=f"VeriBioKG atomic upload: {clean_dest}",
            )
            return

        payload_b64 = base64.b64encode(Path(local_src).read_bytes()).decode("ascii")
        ndjson_lines = [
            json.dumps(
                {
                    "key": "header",
                    "value": {"summary": f"VeriBioKG atomic upload: {clean_dest}"},
                }
            ),
            json.dumps(
                {
                    "key": "file",
                    "value": {
                        "content": payload_b64,
                        "path": clean_dest,
                        "encoding": "base64",
                    },
                }
            ),
        ]
        url = f"{self.HF_ENDPOINT}/api/datasets/{self.repo_id}/commit/{self.revision}"
        resp = self._http.post(
            url,
            content="\n".join(ndjson_lines),
            headers={"Content-Type": "application/x-ndjson"},
        )
        resp.raise_for_status()

    def close(self) -> None:
        self._http.close()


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


def auto_detect_hub_backend(
    explicit_backend: Optional[StorageBackend] = None,
    hf_repo_id: Optional[str] = None,
    local_store_dir: Optional[Path] = None,
    fallback_mock_dir: Optional[Path] = None,
    token: Optional[str] = None,
) -> StorageBackend:
    """
    Resolve storage backend in priority order (local-first):
      1. Explicit `StorageBackend` instance
      2. Local dataset mirror or flat partition folder (`local_store_dir` or `VERIBIOKG_STORE_DIR`)
      3. Built local partitions in `./data/partitions/pkg25s4` if present
      4. `HuggingFaceHubBackend` (`hf_repo_id` or `VERIBIOKG_HF_REPO`)
      5. `MockHubBackend` if `fallback_mock_dir` is provided
      6. Default `HuggingFaceHubBackend("ADOREMOS003/VeriBioKG-PKG25S4")`
    """
    if explicit_backend is not None:
        return explicit_backend

    env_store = os.environ.get("VERIBIOKG_STORE_DIR", "").strip()
    store_path = local_store_dir or (Path(env_store) if env_store else None)
    if store_path is not None:
        return LocalStoreBackend(store_path)

    default_local_parts = Path("data/partitions/pkg25s4")
    if (default_local_parts / "manifest.json").is_file() or (
        default_local_parts / "g_base_partitions" / "manifest.json"
    ).is_file():
        return LocalStoreBackend(default_local_parts)

    env_repo = os.environ.get("VERIBIOKG_HF_REPO", "").strip()
    repo_val = hf_repo_id or (env_repo if env_repo else None)
    if repo_val is not None:
        return HuggingFaceHubBackend(repo_id=repo_val, token=token)

    if fallback_mock_dir is not None:
        return MockHubBackend(fallback_mock_dir)

    return HuggingFaceHubBackend(repo_id="ADOREMOS003/VeriBioKG-PKG25S4", token=token)


class TieredHubStorageManager:
    """
    Tiered storage manager coordinating local or Hugging Face Hub dataset stores with a safe
    local NVMe LRU partition cache (`~/.cache/veribiokg/`) and async Parquet WAL flushing.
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
        backend: Optional[StorageBackend] = None,
        nvme_cache_dir: Optional[Path] = None,
        cache_size: int = 8,
        hf_repo_id: Optional[str] = None,
        local_store_dir: Optional[Path] = None,
        fallback_mock_dir: Optional[Path] = None,
        token: Optional[str] = None,
        max_wal_workers: int = 2,
    ) -> None:
        self.backend = auto_detect_hub_backend(
            explicit_backend=backend,
            hf_repo_id=hf_repo_id,
            local_store_dir=local_store_dir,
            fallback_mock_dir=fallback_mock_dir,
            token=token,
        )
        root_slug = hashlib.sha256(self.backend.root_identifier.encode("utf-8")).hexdigest()[:12]
        default_cache = Path.home() / ".cache" / "veribiokg" / root_slug
        self.nvme_cache_dir = Path(nvme_cache_dir or default_cache).resolve()
        self.cache_size = max(1, cache_size)

        self._assert_disjoint_from_store()
        self.nvme_cache_dir.mkdir(parents=True, exist_ok=True)
        for sub in REMOTE_SUBDIRS:
            (self.nvme_cache_dir / sub).mkdir(parents=True, exist_ok=True)

        self._lru_partitions: OrderedDict[int, StagedPartition] = OrderedDict()
        self._global_mmap_handles: List[np.ndarray] = []
        self._eviction_count: int = 0
        self._manifest_cache: Optional[Dict[str, Any]] = None
        self._wal_lock = threading.Lock()
        self._wal_executor = ThreadPoolExecutor(
            max_workers=max_wal_workers, thread_name_prefix="veribiokg-wal"
        )
        self._pending_wal_futures: List[Future[str]] = []

    def _assert_disjoint_from_store(self) -> None:
        if isinstance(self.backend, _FilesystemHubBackend):
            store_root = self.backend.root_dir.resolve()
            if (
                self.nvme_cache_dir == store_root
                or store_root in self.nvme_cache_dir.parents
                or self.nvme_cache_dir in store_root.parents
            ):
                raise UnsafeMmapPathError(
                    f"Unsafe NVMe cache path {self.nvme_cache_dir}: overlaps store folder {store_root}. "
                    "Never mmap directly over a live dataset store folder."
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

        for fname, expected_sha in manifest.get("global_sidecars_sha256", {}).items():
            src_sidecar = local_build_dir / fname
            actual_sha = compute_sha256(src_sidecar)
            if actual_sha != expected_sha:
                raise ChecksumMismatchError(f"Build checksum mismatch for sidecar {fname}")
            self.backend.upload_atomic(src_sidecar, f"g_base_partitions/{fname}")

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
        Retrieve `partition_id` from the in-memory NVMe LRU cache, or stage from Hugging Face Hub
        into `~/.cache/veribiokg/g_base_partitions/part_{id}/` with strict SHA-256 verification
        BEFORE `mmap`.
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
    # Passage Store (`passage_store/` keyed by PMID / NCT ID)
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
        if isinstance(self.backend, HuggingFaceHubBackend):
            self.backend.close()
        self._wal_executor.shutdown(wait=True)
