"""
Quarantine Gate (`src/mcp_gateway/quarantine.py`).

Validates external MCP triples against `PKG25S4` entity schemas and retraction checks,
assigns monotonically increasing global `triple_id`s (`t >= |T_base|`) or deterministic
canonical hashes for ephemeral closed-pack evaluation (`leakage-audit`), appends validated
assertions to `G_delta` + async Google Drive Parquet WAL, and stores raw abstracts/summaries
in `LogosKG_Prov/passage_store/`.
"""

from __future__ import annotations

import hashlib
import struct
import threading
from typing import Any, Dict, Iterable, List, Optional, Set

from src.pkg_loader.ingest_pkg import normalize_pkg_entity_type
from src.storage.gdrive_sync import TieredGDriveStorageManager


def canonical_ephemeral_triple_offset(
    source_id: str,
    head: str,
    relation: str,
    tail: str,
    sign: int,
    tax_id: int,
    cell_type_id: int,
    assay_tier: int,
) -> int:
    """
    Compute a deterministic 52-bit non-negative integer offset from the canonical tuple
    representation so ephemeral closed-pack ingestion (`Track A`) produces bit-for-bit
    identical `ProvVar.triple_id` values under ANY document-order permutation!
    """
    payload = (
        f"{source_id}|{head}|{relation}|{tail}|{1 if sign >= 0 else -1}|"
        f"{tax_id}|{cell_type_id}|{assay_tier}"
    ).encode("utf-8")
    digest = hashlib.sha256(payload).digest()[:8]
    raw_u64 = struct.unpack(">Q", digest)[0]
    # Keep comfortably within 53-bit IEEE/JSON/int64 safe positive range above base_offset
    return (raw_u64 & ((1 << 52) - 1)) + 1


class QuarantineGate:
    """
    Normalizes, filters, and admits external biomedical assertions into `G_delta`
    (persisted via `TieredGDriveStorageManager` or kept ephemeral for closed-pack audits).
    """

    def __init__(
        self,
        base_triplet_count: int,
        storage: Optional[TieredGDriveStorageManager] = None,
        retracted_sources: Optional[Set[str]] = None,
        persist_to_wal: bool = True,
        deterministic_ephemeral_ids: bool = False,
    ) -> None:
        self.base_triplet_count = max(0, int(base_triplet_count))
        self.storage = storage
        self.retracted_sources: Set[str] = set(retracted_sources or set())
        self.persist_to_wal = persist_to_wal
        self.deterministic_ephemeral_ids = deterministic_ephemeral_ids
        self._lock = threading.Lock()
        self._next_triple_id = self.base_triplet_count

    def reset_counter(self, next_triple_id: int) -> None:
        with self._lock:
            self._next_triple_id = max(self.base_triplet_count, int(next_triple_id))

    def register_retractions(self, source_ids: Iterable[str]) -> None:
        with self._lock:
            self.retracted_sources.update(source_ids)

    def admit_assertions(
        self, raw_assertions: Iterable[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """
        Validate entity classes, drop retracted sources or malformed rows, assign `triple_id >= |T_base|`,
        persist raw abstracts to `passage_store/`, and enqueue async Parquet WAL flush if enabled.
        """
        admitted: List[Dict[str, Any]] = []
        passages_to_write: Dict[str, Dict[str, Any]] = {}

        with self._lock:
            for item in raw_assertions:
                head = str(item.get("head", "")).strip()
                relation = str(item.get("relation", "")).strip()
                tail = str(item.get("tail", "")).strip()
                source_id = str(item.get("source_id", "")).strip()
                if not head or not relation or not tail or not source_id:
                    continue
                if source_id in self.retracted_sources or bool(item.get("is_retracted", False)):
                    continue

                head_type = normalize_pkg_entity_type(str(item.get("head_type", "gene/protein")))
                tail_type = normalize_pkg_entity_type(str(item.get("tail_type", "gene/protein")))
                sign = 1 if int(item.get("sign", 1)) >= 0 else -1
                weight = float(item.get("weight", 0.90))
                if weight <= 0.0:
                    continue
                pub_yyyymm = int(item.get("pub_yyyymm", 202509))
                tax_id = int(item.get("tax_id", 0))
                cell_type_id = int(item.get("cell_type_id", 0))
                assay_tier = int(item.get("assay_tier", 2))

                if self.deterministic_ephemeral_ids:
                    tid = self.base_triplet_count + canonical_ephemeral_triple_offset(
                        source_id=source_id,
                        head=head,
                        relation=relation,
                        tail=tail,
                        sign=sign,
                        tax_id=tax_id,
                        cell_type_id=cell_type_id,
                        assay_tier=assay_tier,
                    )
                else:
                    tid = self._next_triple_id
                    self._next_triple_id += 1

                record = {
                    "triple_id": tid,
                    "head": head,
                    "relation": relation,
                    "tail": tail,
                    "head_type": head_type,
                    "tail_type": tail_type,
                    "sign": sign,
                    "weight": min(max(weight, 1e-6), 1.0),
                    "source_id": source_id,
                    "pub_yyyymm": pub_yyyymm,
                    "tax_id": tax_id,
                    "cell_type_id": cell_type_id,
                    "assay_tier": assay_tier,
                    "is_valid": True,
                }
                admitted.append(record)

                abstract_txt = str(item.get("abstract") or item.get("summary") or "").strip()
                if abstract_txt and source_id not in passages_to_write:
                    passages_to_write[source_id] = {
                        "pub_yyyymm": pub_yyyymm,
                        "assay_tier": assay_tier,
                        "text": abstract_txt,
                    }

        if self.storage is not None and self.persist_to_wal and admitted:
            for src_id, doc_payload in passages_to_write.items():
                self.storage.put_passage(src_id, doc_payload)
            self.storage.append_delta_wal_async(admitted)

        return admitted
