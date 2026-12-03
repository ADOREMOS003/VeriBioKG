"""
Read-Through Delta Overlay (`G_delta`) & Columnar Partitioned Two-Stage Semiring Engine
(`src/engine/read_through.py`).

Upgraded with Phase-1 + Phase-2 Scale Architecture:
  - Loads compact `entities.parquet`, `relations.parquet`, and `mmap` `partition_map.npy`
    sidecars when `manifest.json` omits inline dictionaries (`num_entities > 50,000`).
  - Uses PyO3 `logos_semiring.ColumnarProvGraph` backed by NumPy `PyBuffer` views (zero
    `.tolist()` copies on CSR arrays), bitpacked `u64` `m_valid`, O(1) dynamic retraction
    bit-clearing, true O(|active|) sparse frontiers, and hub-penalized `beam_width` pruning.
"""

from __future__ import annotations

from collections import OrderedDict, defaultdict
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
import shutil
import tempfile
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple, Union

import logos_semiring as rs
import numpy as np
import pyarrow.parquet as pq

from src.conflict_eval.provenance_separator import (
    SignedHowElement as PySignedHowElementModel,
    conflict_shannon_entropy,
    from_rust_signed_element,
    separate_and_classify_conflict,
)
from src.mcp_gateway.clients import BiomedicalAPIClient
from src.mcp_gateway.quarantine import QuarantineGate
from src.pkg_loader.ingest_pkg import PKG25S4PartitionBuilder, stream_pkg25s4_table_c_dir
from src.storage.hf_sync import (
    HuggingFaceHubBackend,
    LocalStoreBackend,
    MockHubBackend,
    StagedPartition,
    TieredHubStorageManager,
)


class FrontierMissReason(str, Enum):
    NONE = "NONE"
    EMPTY_FRONTIER = "EMPTY_FRONTIER"
    STALE_FRONTIER = "STALE_FRONTIER"
    HIGH_CONFLICT_ENTROPY = "HIGH_CONFLICT_ENTROPY"


@dataclass
class QueryProvenanceResult:
    """Structured provenance output from a multi-hop `LogosKGProvEngine` query."""

    seeds: List[str]
    hops: int
    frontier_by_entity: Dict[str, PySignedHowElementModel]
    rust_frontier_by_idx: Dict[int, rs.SignedHowElement]
    target_conflict_report: Optional[Dict[str, Any]]
    miss_reasons: List[str] = field(default_factory=list)
    mcp_calls_triggered: int = 0
    elapsed_ms: float = 0.0


class LogosKGProvEngine:
    """
    Scale-Ready `VeriBioKG` query engine combining:
      - `TieredHubStorageManager` SHA-256 NVMe LRU partition & sidecar staging
      - Compiled Rust `logos_semiring.ColumnarProvGraph` shards (zero-copy buffer ingestion,
        compressed `local_heads` CSR, bitpacked `u64` `m_valid`, lazy edge materialization)
      - Dynamic `G_delta` CSR overlay (`t >= |T_base|`) backed by Parquet WAL
      - Frontier-Miss Detector + Quarantine Gate MCP read-through + hub `beam_width` cap
    """

    def __init__(
        self,
        storage: TieredHubStorageManager,
        api_client: Optional[BiomedicalAPIClient] = None,
        top_k_per_scope: int = 8,
        default_beam_width: Optional[int] = None,
        rust_partition_cache_size: Optional[int] = None,
        reload_wal_on_init: bool = True,
    ) -> None:
        self.storage = storage
        self.api_client = api_client
        self.top_k = max(1, int(top_k_per_scope))
        self.default_beam_width = default_beam_width
        self._owned_temp_dir: Optional[Path] = None
        self._owns_api_client: bool = False
        self.rust_cache_size = max(
            1, int(rust_partition_cache_size or storage.cache_size)
        )

        manifest = self.storage.load_manifest()
        self.base_num_entities: int = int(manifest["num_entities"])
        self.base_num_relations: int = int(manifest["num_relations"])
        self.num_partitions: int = int(manifest["num_partitions"])
        self.total_base_triplets: int = int(manifest["total_base_triplets"])

        if manifest.get("vocab_inlined", True) and "entity_to_idx" in manifest:
            self.entity_to_idx: Dict[str, int] = dict(manifest["entity_to_idx"])
            self.entity_types: Dict[str, str] = dict(manifest.get("entity_types", {}))
            self.relation_to_idx: Dict[str, int] = dict(manifest["relation_to_idx"])
            self._partition_map_dict: Optional[Dict[int, int]] = {
                int(k): int(v) for k, v in manifest["partition_map"].items()
            }
            self._partition_map_mmap: Optional[np.ndarray] = None
        else:
            ent_path = self.storage.stage_global_sidecar("entities.parquet")
            rel_path = self.storage.stage_global_sidecar("relations.parquet")
            ent_tbl = pq.read_table(ent_path, memory_map=False)
            rel_tbl = pq.read_table(rel_path, memory_map=False)

            e_names = ent_tbl["entity_name"].to_pylist()
            e_idxs = ent_tbl["entity_idx"].to_pylist()
            e_types = ent_tbl["entity_type"].to_pylist()
            self.entity_to_idx = dict(zip(e_names, e_idxs))
            self.entity_types = dict(zip(e_names, e_types))

            r_names = rel_tbl["relation_name"].to_pylist()
            r_idxs = rel_tbl["rel_idx"].to_pylist()
            self.relation_to_idx = dict(zip(r_names, r_idxs))

            self._partition_map_dict = None
            self._partition_map_mmap = self.storage.load_global_partition_map_mmap()

        self.idx_to_entity: Dict[int, str] = {
            idx: ent for ent, idx in self.entity_to_idx.items()
        }
        self.idx_to_relation: Dict[int, str] = {
            idx: rel for rel, idx in self.relation_to_idx.items()
        }

        self.retracted_sources: Set[str] = set()
        self._rust_base_lru: OrderedDict[int, Tuple[rs.ColumnarProvGraph, StagedPartition]] = (
            OrderedDict()
        )

        self.quarantine = QuarantineGate(
            base_triplet_count=self.total_base_triplets,
            storage=self.storage,
            retracted_sources=self.retracted_sources,
            persist_to_wal=True,
        )

        self._delta_records: List[Dict[str, Any]] = []
        self._delta_seen_keys: Set[Tuple[str, str, str, str, int]] = set()
        self._delta_graph_dirty: bool = True
        self._delta_rust_graph: Optional[rs.ColumnarProvGraph] = None

        if reload_wal_on_init:
            persisted = self.storage.load_all_delta_wal_records()
            if persisted:
                self._load_persisted_delta_records(persisted)

    def _partition_for_base_entity(self, ent_idx: int) -> Optional[int]:
        if ent_idx < 0 or ent_idx >= self.base_num_entities:
            return None
        if self._partition_map_mmap is not None:
            return int(self._partition_map_mmap[ent_idx])
        if self._partition_map_dict is not None:
            return self._partition_map_dict.get(ent_idx)
        return None

    @property
    def num_entities(self) -> int:
        return len(self.entity_to_idx)

    @property
    def num_relations(self) -> int:
        return len(self.relation_to_idx)

    @property
    def delta_triplet_count(self) -> int:
        return len(self._delta_records)

    def _ensure_entity(self, name: str, ent_type: str = "gene/protein") -> int:
        if name in self.entity_to_idx:
            return self.entity_to_idx[name]
        new_idx = len(self.entity_to_idx)
        self.entity_to_idx[name] = new_idx
        self.idx_to_entity[new_idx] = name
        self.entity_types[name] = ent_type
        self._delta_graph_dirty = True
        return new_idx

    def _ensure_relation(self, rel: str) -> int:
        if rel in self.relation_to_idx:
            return self.relation_to_idx[rel]
        new_idx = len(self.relation_to_idx)
        self.relation_to_idx[rel] = new_idx
        self.idx_to_relation[new_idx] = rel
        self._delta_graph_dirty = True
        return new_idx

    def _load_persisted_delta_records(self, rows: Sequence[Dict[str, Any]]) -> None:
        max_tid = self.total_base_triplets - 1
        for row in rows:
            self._ensure_entity(row["head"], row.get("head_type", "gene/protein"))
            self._ensure_entity(row["tail"], row.get("tail_type", "gene/protein"))
            self._ensure_relation(row["relation"])
            dedup_key = (
                row["source_id"],
                row["head"],
                row["relation"],
                row["tail"],
                int(row["sign"]),
            )
            if dedup_key not in self._delta_seen_keys:
                self._delta_seen_keys.add(dedup_key)
                self._delta_records.append(dict(row))
                max_tid = max(max_tid, int(row["triple_id"]))
        self.quarantine.reset_counter(max_tid + 1)
        self._delta_graph_dirty = True

    def mark_retracted_sources(self, source_ids: Iterable[str]) -> None:
        added = list(set(source_ids) - self.retracted_sources)
        if not added:
            return
        self.retracted_sources.update(added)
        self.quarantine.register_retractions(added)
        # Update already-loaded Rust shards in-place via O(nnz) bitmask clearing!
        for rust_graph, _staged in self._rust_base_lru.values():
            rust_graph.mask_retracted_sources(added)
        for rec in self._delta_records:
            if rec["source_id"] in self.retracted_sources:
                rec["is_valid"] = False
        if self._delta_rust_graph is not None:
            self._delta_rust_graph.mask_retracted_sources(added)

    def ingest_delta_assertions(
        self,
        raw_assertions: Iterable[Dict[str, Any]],
        persist_to_wal: bool = True,
        deterministic_ephemeral_ids: bool = False,
    ) -> List[Dict[str, Any]]:
        gate = (
            self.quarantine
            if (persist_to_wal and not deterministic_ephemeral_ids)
            else QuarantineGate(
                base_triplet_count=self.total_base_triplets,
                storage=self.storage if persist_to_wal else None,
                retracted_sources=self.retracted_sources,
                persist_to_wal=persist_to_wal,
                deterministic_ephemeral_ids=deterministic_ephemeral_ids,
            )
        )
        admitted = gate.admit_assertions(raw_assertions)
        newly_added: List[Dict[str, Any]] = []
        for rec in admitted:
            dedup_key = (
                rec["source_id"],
                rec["head"],
                rec["relation"],
                rec["tail"],
                int(rec["sign"]),
            )
            if dedup_key in self._delta_seen_keys:
                continue
            self._ensure_entity(rec["head"], rec["head_type"])
            self._ensure_entity(rec["tail"], rec["tail_type"])
            self._ensure_relation(rec["relation"])
            self._delta_seen_keys.add(dedup_key)
            self._delta_records.append(rec)
            newly_added.append(rec)

        if newly_added:
            self._delta_graph_dirty = True
        return newly_added

    def clear_ephemeral_delta(self) -> None:
        self._delta_records.clear()
        self._delta_seen_keys.clear()
        self._delta_rust_graph = None
        self._delta_graph_dirty = True
        persisted = self.storage.load_all_delta_wal_records()
        if persisted:
            self._load_persisted_delta_records(persisted)

    def _get_rust_base_partition(
        self, partition_id: int
    ) -> Tuple[rs.ColumnarProvGraph, StagedPartition]:
        if partition_id in self._rust_base_lru:
            self._rust_base_lru.move_to_end(partition_id)
            return self._rust_base_lru[partition_id]

        staged = self.storage.get_partition(partition_id)
        meta = staged.triplets_meta
        n_t = len(staged.m_valid_base)

        # Pass NumPy mmap buffers directly via PyBuffer (zero `.tolist()` array copies!)
        rust_graph = rs.ColumnarProvGraph(
            self.base_num_entities,
            n_t,
            staged.local_heads,
            staged.local_sub_indptr,
            staged.sub_indices,
            staged.obj_indptr,
            staged.obj_indices,
            meta["rel_idx"].to_numpy(zero_copy_only=False),
            meta["triple_id"].to_numpy(zero_copy_only=False),
            meta["source_id"].to_pylist(),
            meta["pub_yyyymm"].to_numpy(zero_copy_only=False),
            meta["sign"].to_numpy(zero_copy_only=False),
            meta["weight"].to_numpy(zero_copy_only=False),
            meta["tax_id"].to_numpy(zero_copy_only=False),
            meta["cell_type_id"].to_numpy(zero_copy_only=False),
            meta["assay_tier"].to_numpy(zero_copy_only=False),
            staged.m_valid_base,
        )
        if self.retracted_sources:
            rust_graph.mask_retracted_sources(sorted(self.retracted_sources))

        while len(self._rust_base_lru) >= self.rust_cache_size:
            self._rust_base_lru.popitem(last=False)
        self._rust_base_lru[partition_id] = (rust_graph, staged)
        return rust_graph, staged

    def _ensure_delta_rust_graph(self) -> Optional[rs.ColumnarProvGraph]:
        if not self._delta_records:
            return None
        if not self._delta_graph_dirty and self._delta_rust_graph is not None:
            return self._delta_rust_graph

        sorted_recs = sorted(
            self._delta_records,
            key=lambda r: (
                self.entity_to_idx[r["head"]],
                self.relation_to_idx[r["relation"]],
                self.entity_to_idx[r["tail"]],
                r["source_id"],
                int(r["triple_id"]),
            ),
        )
        n_ent = self.num_entities
        n_t = len(sorted_recs)
        heads = np.array([self.entity_to_idx[r["head"]] for r in sorted_recs], dtype=np.uint32)
        unique_heads, head_counts = np.unique(heads, return_counts=True)
        local_heads = unique_heads.astype(np.uint32)
        local_sub_indptr = np.zeros(len(local_heads) + 1, dtype=np.int64)
        local_sub_indptr[1:] = np.cumsum(head_counts, dtype=np.int64)

        sub_indices = np.arange(n_t, dtype=np.uint32)
        obj_indptr = np.arange(n_t + 1, dtype=np.int64)
        tails = np.array([self.entity_to_idx[r["tail"]] for r in sorted_recs], dtype=np.uint32)
        rels = np.array([self.relation_to_idx[r["relation"]] for r in sorted_recs], dtype=np.uint32)
        t_ids = np.array([int(r["triple_id"]) for r in sorted_recs], dtype=np.uint64)
        srcs = [str(r["source_id"]) for r in sorted_recs]
        yms = np.array([int(r["pub_yyyymm"]) for r in sorted_recs], dtype=np.uint32)
        signs = np.array([int(r["sign"]) for r in sorted_recs], dtype=np.int8)
        weights = np.array([float(r["weight"]) for r in sorted_recs], dtype=np.float64)
        taxes = np.array([int(r["tax_id"]) for r in sorted_recs], dtype=np.uint32)
        cells = np.array([int(r["cell_type_id"]) for r in sorted_recs], dtype=np.uint32)
        tiers = np.array([int(r["assay_tier"]) for r in sorted_recs], dtype=np.uint8)
        valids = np.array(
            [
                1
                if (bool(r.get("is_valid", True)) and r["source_id"] not in self.retracted_sources)
                else 0
                for r in sorted_recs
            ],
            dtype=np.uint8,
        )

        self._delta_rust_graph = rs.ColumnarProvGraph(
            n_ent,
            n_t,
            local_heads,
            local_sub_indptr,
            sub_indices,
            obj_indptr,
            tails,
            rels,
            t_ids,
            srcs,
            yms,
            signs,
            weights,
            taxes,
            cells,
            tiers,
            valids,
        )
        self._delta_graph_dirty = False
        return self._delta_rust_graph

    def _step_one_bilinear_hop(
        self,
        active_frontier: Dict[int, rs.SignedHowElement],
        base_cutoff_yyyymm: Optional[int],
        delta_cutoff_yyyymm: Optional[int],
        masked_source_ids: Optional[Set[str]],
        allowed_relations: Optional[Set[str]],
        beam_width: Optional[int],
    ) -> Dict[int, rs.SignedHowElement]:
        if not active_frontier:
            return {}

        base_rel_mask: Optional[List[bool]] = None
        delta_rel_mask: Optional[List[bool]] = None
        if allowed_relations is not None:
            base_rel_mask = [
                self.idx_to_relation[i] in allowed_relations
                for i in range(self.base_num_relations)
            ]
            delta_rel_mask = [
                self.idx_to_relation[i] in allowed_relations
                for i in range(self.num_relations)
            ]

        part_groups: Dict[int, Dict[int, rs.SignedHowElement]] = defaultdict(dict)
        for ent_idx, elem in active_frontier.items():
            p_id = self._partition_for_base_entity(ent_idx)
            if p_id is not None:
                part_groups[p_id][ent_idx] = elem

        merged: Dict[int, rs.SignedHowElement] = {}
        masked_list = sorted(masked_source_ids) if masked_source_ids else None

        for p_id in sorted(part_groups.keys()):
            rust_graph, _staged = self._get_rust_base_partition(p_id)
            part_out = rust_graph.step_hop_sparse(
                part_groups[p_id],
                masked_sources=masked_list,
                allowed_rels=base_rel_mask,
                cutoff_yyyymm=base_cutoff_yyyymm,
                top_k=self.top_k,
                beam_width=beam_width,
            )
            for tail_idx, elem in part_out.items():
                if tail_idx in merged:
                    merged[tail_idx] = merged[tail_idx].plus(elem)
                else:
                    merged[tail_idx] = elem

        d_graph = self._ensure_delta_rust_graph()
        if d_graph is not None:
            delta_out = d_graph.step_hop_sparse(
                active_frontier,
                masked_sources=None,
                allowed_rels=delta_rel_mask,
                cutoff_yyyymm=delta_cutoff_yyyymm,
                top_k=self.top_k,
                beam_width=beam_width,
            )
            for tail_idx, elem in delta_out.items():
                if tail_idx in merged:
                    merged[tail_idx] = merged[tail_idx].plus(elem)
                else:
                    merged[tail_idx] = elem

        if beam_width is not None and len(merged) > beam_width:
            merged = rs.prune_frontier_beam_py(merged, beam_width)

        return merged

    def detect_frontier_miss(
        self,
        next_frontier: Dict[int, rs.SignedHowElement],
        freshness_cutoff_yyyymm: Optional[int] = None,
        entropy_threshold: float = 0.85,
        target_entity: Optional[str] = None,
    ) -> FrontierMissReason:
        if not next_frontier:
            return FrontierMissReason.EMPTY_FRONTIER

        if target_entity is not None:
            t_idx = self.entity_to_idx.get(target_entity)
            if t_idx is None or t_idx not in next_frontier:
                return FrontierMissReason.EMPTY_FRONTIER
            inspect_items = [next_frontier[t_idx]]
        else:
            inspect_items = list(next_frontier.values())

        if freshness_cutoff_yyyymm is not None:
            latest_dates = [
                el.latest_pub_yyyymm() for el in inspect_items if el.latest_pub_yyyymm() is not None
            ]
            if not latest_dates or max(latest_dates) < freshness_cutoff_yyyymm:
                return FrontierMissReason.STALE_FRONTIER

        for rust_el in inspect_items:
            if rust_el.max_assay_tier() < 3:
                py_el = from_rust_signed_element(rust_el, top_k=self.top_k)
                if conflict_shannon_entropy(py_el) > entropy_threshold:
                    return FrontierMissReason.HIGH_CONFLICT_ENTROPY

        return FrontierMissReason.NONE

    def _trigger_mcp_read_through(
        self,
        current_frontier_entities: Sequence[str],
        mindate_yyyymm: Optional[int],
    ) -> int:
        if self.api_client is None or not current_frontier_entities:
            return 0

        calls = 0
        mindate_str = (
            f"{mindate_yyyymm // 100:04d}-{mindate_yyyymm % 100:02d}"
            if mindate_yyyymm
            else "2025-09"
        )
        updated_after = f"{mindate_str}-01"

        resolved_entities: List[str] = []
        for ent in current_frontier_entities:
            resolved_entities.append(ent)
            if " " in ent and any(ch.isdigit() for ch in ent) and not ent.startswith("rs"):
                lv = self.api_client.litvar2_resolve_mutation(ent)
                calls += 1
                if lv.get("rsid") and lv.get("gene"):
                    self.ingest_delta_assertions(
                        [
                            {
                                "head": ent,
                                "relation": "canonical_variant_of",
                                "tail": lv["gene"],
                                "head_type": "mutation",
                                "tail_type": "gene/protein",
                                "sign": 1,
                                "weight": 0.99,
                                "source_id": f"LITVAR:{lv['rsid']}",
                                "pub_yyyymm": mindate_yyyymm or 202509,
                                "tax_id": 9606,
                                "assay_tier": 2,
                            }
                        ],
                        persist_to_wal=True,
                    )

        pt_rows = self.api_client.pubtator3_normalize_and_extract(
            entities=resolved_entities, mindate=mindate_str
        )
        calls += 1
        if pt_rows:
            pmids = [r["source_id"] for r in pt_rows if r["source_id"].startswith("PMID:")]
            if pmids:
                meta = self.api_client.pubmed_retraction_and_metadata(pmids)
                calls += 1
                retracted = [k for k, v in meta.items() if v.get("is_retracted")]
                if retracted:
                    self.mark_retracted_sources(retracted)
                for r in pt_rows:
                    if r["source_id"] in meta:
                        r["assay_tier"] = meta[r["source_id"]]["assay_tier"]
                        r["is_retracted"] = meta[r["source_id"]]["is_retracted"]
            self.ingest_delta_assertions(pt_rows, persist_to_wal=True)

        for ent in current_frontier_entities:
            ent_type = self.entity_types.get(ent, "")
            if ent_type in ("drug/chemical", "gene/protein", ""):
                ct_rows = self.api_client.clinicaltrials_sync(
                    entity_query=ent, updated_after=updated_after
                )
                calls += 1
                if ct_rows:
                    self.ingest_delta_assertions(ct_rows, persist_to_wal=True)

        return calls

    def query_k_hop_provenance(
        self,
        seed_entities: Sequence[str],
        hops: int,
        target_entity: Optional[str] = None,
        base_cutoff_yyyymm: Optional[int] = None,
        delta_cutoff_yyyymm: Optional[int] = None,
        freshness_cutoff_yyyymm: Optional[int] = None,
        masked_source_ids: Optional[Set[str]] = None,
        allowed_relations_per_hop: Optional[Sequence[Optional[Set[str]]]] = None,
        allow_mcp_read_through: bool = False,
        beam_width: Optional[int] = None,
        var_trust_fn: Callable[..., float] = lambda _v: 0.9,
    ) -> QueryProvenanceResult:
        t_start = time.perf_counter()
        if hops < 0:
            raise ValueError("hops must be >= 0")

        effective_beam = beam_width if beam_width is not None else self.default_beam_width
        active: Dict[int, rs.SignedHowElement] = {}
        valid_seeds: List[str] = []
        for s in seed_entities:
            if s not in self.entity_to_idx and allow_mcp_read_through and self.api_client is not None:
                self._ensure_entity(s, "mutation" if s.startswith("rs") else "gene/protein")
            if s in self.entity_to_idx:
                active[self.entity_to_idx[s]] = rs.SignedHowElement.one_positive(self.top_k)
                valid_seeds.append(s)

        miss_reasons: List[str] = []
        mcp_calls = 0

        for hop_idx in range(hops):
            rel_filter = (
                allowed_relations_per_hop[hop_idx]
                if allowed_relations_per_hop and hop_idx < len(allowed_relations_per_hop)
                else None
            )
            # Only apply intermediate beam cap before final hop if target_entity is specified
            step_beam = (
                effective_beam
                if (hop_idx < hops - 1 or target_entity is None)
                else None
            )
            next_active = self._step_one_bilinear_hop(
                active_frontier=active,
                base_cutoff_yyyymm=base_cutoff_yyyymm,
                delta_cutoff_yyyymm=delta_cutoff_yyyymm,
                masked_source_ids=masked_source_ids,
                allowed_relations=rel_filter,
                beam_width=step_beam,
            )

            check_target = target_entity if hop_idx == hops - 1 else None
            miss = self.detect_frontier_miss(
                next_active,
                freshness_cutoff_yyyymm=freshness_cutoff_yyyymm,
                target_entity=check_target,
            )

            if miss != FrontierMissReason.NONE and allow_mcp_read_through and self.api_client is not None:
                miss_reasons.append(f"hop_{hop_idx + 1}:{miss.value}")
                frontier_names = [self.idx_to_entity[idx] for idx in sorted(active.keys())]
                mcp_calls += self._trigger_mcp_read_through(
                    frontier_names,
                    mindate_yyyymm=freshness_cutoff_yyyymm or base_cutoff_yyyymm,
                )
                next_active = self._step_one_bilinear_hop(
                    active_frontier=active,
                    base_cutoff_yyyymm=base_cutoff_yyyymm,
                    delta_cutoff_yyyymm=delta_cutoff_yyyymm,
                    masked_source_ids=masked_source_ids,
                    allowed_relations=rel_filter,
                    beam_width=step_beam,
                )

            active = next_active
            if not active:
                break

        py_frontier: Dict[str, PySignedHowElementModel] = {}
        for idx, rust_el in active.items():
            py_frontier[self.idx_to_entity[idx]] = from_rust_signed_element(
                rust_el, top_k=self.top_k
            )

        conflict_report: Optional[Dict[str, Any]] = None
        if target_entity is not None:
            target_el = py_frontier.get(target_entity, PySignedHowElementModel())
            conflict_report = separate_and_classify_conflict(target_el, var_trust_fn=var_trust_fn)

        elapsed_ms = (time.perf_counter() - t_start) * 1000.0
        return QueryProvenanceResult(
            seeds=valid_seeds,
            hops=hops,
            frontier_by_entity=py_frontier,
            rust_frontier_by_idx=active,
            target_conflict_report=conflict_report,
            miss_reasons=miss_reasons,
            mcp_calls_triggered=mcp_calls,
            elapsed_ms=elapsed_ms,
        )

    @classmethod
    def from_tsv_dir(
        cls,
        raw_dir: Union[str, Path],
        work_dir: Optional[Union[str, Path]] = None,
        num_partitions: int = 4,
        top_k_per_scope: int = 8,
        default_beam_width: Optional[int] = None,
        api_client: Optional[BiomedicalAPIClient] = None,
    ) -> "LogosKGProvEngine":
        """Build shards from a `PKG25S4` Table C TSV directory and return a ready engine."""
        owned_tmp: Optional[Path] = None
        if work_dir is None:
            base = Path(tempfile.mkdtemp(prefix="logoskg_prov_"))
            owned_tmp = base
        else:
            base = Path(work_dir)
            base.mkdir(parents=True, exist_ok=True)

        build_dir = base / "build"
        store_dir = base / "store"
        nvme_dir = base / "nvme"

        builder = PKG25S4PartitionBuilder(num_partitions=num_partitions)
        builder.build_from_records(stream_pkg25s4_table_c_dir(Path(raw_dir)), build_dir)

        storage = TieredHubStorageManager(
            backend=MockHubBackend(store_dir),
            nvme_cache_dir=nvme_dir,
            cache_size=max(4, num_partitions),
        )
        storage.publish_partition_directory(build_dir)

        engine = cls(
            storage=storage,
            api_client=api_client,
            top_k_per_scope=top_k_per_scope,
            default_beam_width=default_beam_width,
        )
        engine._owned_temp_dir = owned_tmp
        return engine

    @classmethod
    def from_hub(
        cls,
        repo_id: Optional[str] = None,
        store_dir: Optional[Union[str, Path]] = None,
        nvme_cache_dir: Optional[Union[str, Path]] = None,
        token: Optional[str] = None,
        cache_size: int = 8,
        top_k_per_scope: int = 8,
        default_beam_width: Optional[int] = None,
        read_through: bool = False,
    ) -> "LogosKGProvEngine":
        """Open a `VeriBioKGEngine` backed by a Hugging Face Hub Dataset or local store mirror."""
        if store_dir is not None:
            backend = LocalStoreBackend(Path(store_dir))
        elif repo_id is not None:
            backend = HuggingFaceHubBackend(repo_id=repo_id, token=token)
        else:
            backend = None

        storage = TieredHubStorageManager(
            backend=backend,
            nvme_cache_dir=Path(nvme_cache_dir) if nvme_cache_dir is not None else None,
            cache_size=cache_size,
            token=token,
        )
        api_client = BiomedicalAPIClient() if read_through else None
        engine = cls(
            storage=storage,
            api_client=api_client,
            top_k_per_scope=top_k_per_scope,
            default_beam_width=default_beam_width,
        )
        engine._owns_api_client = api_client is not None
        return engine

    @classmethod
    def from_local(
        cls,
        path: Optional[Union[str, Path]] = None,
        nvme_cache_dir: Optional[Union[str, Path]] = None,
        num_partitions: int = 4,
        cache_size: int = 8,
        top_k_per_scope: int = 8,
        default_beam_width: Optional[int] = None,
        read_through: bool = False,
        api_client: Optional[BiomedicalAPIClient] = None,
    ) -> "LogosKGProvEngine":
        """
        Import and open a local `VeriBioKGEngine` from disk with zero cloud dependencies.

        Automatically detects:
          - Pre-built partition directories (`<path>/manifest.json`)
          - Local dataset store directories (`<path>/g_base_partitions/manifest.json`)
          - Raw `PKG25S4` Table C `.tsv` directories (e.g., `data/sample_pkg25s4`)

        When `path` is omitted, searches `./data/partitions/pkg25s4`, `./data/raw_pkg25s4`,
        and `./data/sample_pkg25s4`.
        """
        repo_root = Path(__file__).resolve().parents[2]
        if path is None:
            search_roots = [Path.cwd(), repo_root]
            resolved_path: Optional[Path] = None
            for sub in ("data/partitions/pkg25s4",):
                for base in search_roots:
                    cand = base / sub
                    if (cand / "manifest.json").is_file() or (
                        cand / "g_base_partitions" / "manifest.json"
                    ).is_file():
                        resolved_path = cand
                        break
                if resolved_path is not None:
                    break
            if resolved_path is None:
                for sub in ("data/raw_pkg25s4", "data/sample_pkg25s4"):
                    for base in search_roots:
                        cand = base / sub
                        if cand.is_dir() and any(cand.glob("*.tsv")):
                            resolved_path = cand
                            break
                    if resolved_path is not None:
                        break
            if resolved_path is None:
                raise FileNotFoundError(
                    "No local VeriBioKG partition directory or Table C TSV dataset found."
                )
            local_path = resolved_path
        else:
            local_path = Path(path)

        resolved_client = api_client or (BiomedicalAPIClient() if read_through else None)
        owns_client = api_client is None and resolved_client is not None

        if (local_path / "manifest.json").is_file() or (
            local_path / "g_base_partitions" / "manifest.json"
        ).is_file():
            backend = LocalStoreBackend(local_path)
            storage = TieredHubStorageManager(
                backend=backend,
                nvme_cache_dir=Path(nvme_cache_dir) if nvme_cache_dir is not None else None,
                cache_size=cache_size,
            )
            engine = cls(
                storage=storage,
                api_client=resolved_client,
                top_k_per_scope=top_k_per_scope,
                default_beam_width=default_beam_width,
            )
            engine._owns_api_client = owns_client
            return engine

        if local_path.is_dir() and any(local_path.glob("*.tsv")):
            engine = cls.from_tsv_dir(
                local_path,
                work_dir=nvme_cache_dir,
                num_partitions=num_partitions,
                top_k_per_scope=top_k_per_scope,
                default_beam_width=default_beam_width,
                api_client=resolved_client,
            )
            engine._owns_api_client = owns_client
            return engine

        raise FileNotFoundError(
            f"No VeriBioKG manifest.json or Table C .tsv files found in local path: {local_path}"
        )

    def close(self) -> None:
        self._rust_base_lru.clear()
        self._partition_map_mmap = None
        self.storage.close()
        if self._owns_api_client and self.api_client is not None:
            self.api_client.close()
        if self._owned_temp_dir is not None:
            shutil.rmtree(self._owned_temp_dir, ignore_errors=True)
            self._owned_temp_dir = None


VeriBioKGEngine = LogosKGProvEngine
