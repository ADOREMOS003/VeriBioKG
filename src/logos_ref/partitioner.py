"""
Adapted Degree-Aware Knowledge Graph Partitioner & Reference Boolean CSR Engine.

Attribution & License Notice:
    Adapted from `LARK-NLP-Lab/LogosKG` (`utils/KGPartitioner.py`, `LogosKG/LogosKG.py`,
    `LogosKG/LogosKGLarge.py`) by He Cheng & Yanjun Gao (LARK Lab at CU Anschutz, ACL 2026).
    Upstream repository licensed under Creative Commons Attribution-NonCommercial 4.0
    International (CC BY-NC 4.0) for academic and non-commercial research use:
    https://github.com/LARK-NLP-Lab/LogosKG

Enhancements in `LogosKG-Prov`:
    - Replaces Python's per-process salted `hash(vertex)` with deterministic CRC32
      (`zlib.crc32`) so subject-to-partition routing is 100% reproducible across sessions.
    - Preserves exact three-matrix CSR shapes (`sub_matrix`: |E| x |T|,
      `obj_matrix`: |T| x |E|, `rel_matrix`: |T| x |R|) for Boolean Jaccard = 1.00
      parity verification against `LogosProvGraph`.
"""

from __future__ import annotations

from collections import OrderedDict, defaultdict
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple
import zlib

import numpy as np
import scipy.sparse as sp


def deterministic_partition_hash(vertex: str, num_partitions: int) -> int:
    """Process-invariant hash routing matching KGPartitioner's fallback bucket assignment."""
    if num_partitions <= 1:
        return 0
    return zlib.crc32(vertex.encode("utf-8")) % num_partitions


class DeterministicKGPartitioner:
    """
    Two-pass degree-aware subject partitioner aligned with `LARK-NLP-Lab/LogosKG`
    `KnowledgeGraphPartitioner` (`utils/KGPartitioner.py`).

    Pass 1: Accumulate total degree (in_degree + out_degree) per unique entity in O(|V|).
    Pass 2: Assign top high-degree hubs via greedy min-load balancing, and remaining
            vertices via deterministic CRC32 modulo `num_partitions`.
    """

    def __init__(self, num_partitions: int = 4) -> None:
        if num_partitions < 1:
            raise ValueError("num_partitions must be >= 1")
        self.num_partitions = num_partitions

    def assign_from_triplets(
        self, triplets: Iterable[Tuple[str, str, str]]
    ) -> Tuple[Dict[str, int], Dict[str, int]]:
        out_degree: Dict[str, int] = defaultdict(int)
        in_degree: Dict[str, int] = defaultdict(int)
        for head, _rel, tail in triplets:
            out_degree[head] += 1
            in_degree[tail] += 1

        all_vertices = sorted(set(out_degree.keys()) | set(in_degree.keys()))
        vertex_degrees = {
            v: out_degree.get(v, 0) + in_degree.get(v, 0) for v in all_vertices
        }
        return self.assign_from_degrees(vertex_degrees), vertex_degrees

    def assign_from_degrees(self, vertex_degrees: Dict[str, int]) -> Dict[str, int]:
        if not vertex_degrees:
            return {}
        if self.num_partitions == 1:
            return {v: 0 for v in vertex_degrees}

        n_verts = len(vertex_degrees)
        if n_verts > 10_000:
            sorted_degs = sorted(vertex_degrees.values(), reverse=True)
            threshold = sorted_degs[min(10_000, n_verts // 10)]
        else:
            threshold = 0

        high_degree = [
            (v, d) for v, d in vertex_degrees.items() if d >= threshold
        ]
        # Deterministic tie-break on vertex string when degrees match
        high_degree.sort(key=lambda item: (-item[1], item[0]))

        assignments: Dict[str, int] = {}
        partition_loads = [0] * self.num_partitions

        for vertex, deg in high_degree:
            min_part = min(
                range(self.num_partitions), key=lambda p: (partition_loads[p], p)
            )
            assignments[vertex] = min_part
            partition_loads[min_part] += deg

        for vertex in sorted(vertex_degrees.keys()):
            if vertex not in assignments:
                part_id = deterministic_partition_hash(vertex, self.num_partitions)
                assignments[vertex] = part_id
                partition_loads[part_id] += vertex_degrees[vertex]

        return assignments


class LogosKGBooleanReference:
    """
    Exact SciPy three-matrix CSR Boolean engine (`H_{k+1} = H_k @ M_sub @ M_obj`)
    matching `LARK-NLP-Lab/LogosKG` (`LogosKG.py` & `LogosKGLarge.py`) for reachability
    parity verification (`Jaccard = 1.00`).
    """

    def __init__(
        self,
        triplets: Sequence[Tuple[str, str, str]],
        num_partitions: int = 1,
        cache_size: int = 4,
    ) -> None:
        entities: Set[str] = set()
        relations: Set[str] = set()
        for h, r, t in triplets:
            entities.add(h)
            entities.add(t)
            relations.add(r)

        self.entity_to_idx: Dict[str, int] = {
            e: i for i, e in enumerate(sorted(entities))
        }
        self.idx_to_entity: Dict[int, str] = {
            i: e for e, i in self.entity_to_idx.items()
        }
        self.relation_to_idx: Dict[str, int] = {
            r: i for i, r in enumerate(sorted(relations))
        }
        self.idx_to_relation: Dict[int, str] = {
            i: r for r, i in self.relation_to_idx.items()
        }
        self.num_entities = len(self.entity_to_idx)
        self.num_relations = len(self.relation_to_idx)
        self.num_triplets = len(triplets)
        self.num_partitions = max(1, num_partitions)
        self.cache_size = max(1, cache_size)

        heads = np.array(
            [self.entity_to_idx[h] for h, _, _ in triplets], dtype=np.int32
        )
        rels = np.array(
            [self.relation_to_idx[r] for _, r, _ in triplets], dtype=np.int32
        )
        tails = np.array(
            [self.entity_to_idx[t] for _, _, t in triplets], dtype=np.int32
        )
        t_arange = np.arange(self.num_triplets, dtype=np.int32)

        # Full in-memory three-matrix CSR decomposition (LogosKG.py lines 536-550)
        self.sub_matrix = sp.csr_matrix(
            (np.ones(self.num_triplets, dtype=bool), (heads, t_arange)),
            shape=(self.num_entities, self.num_triplets),
        ).sorted_indices()
        self.rel_matrix = sp.csr_matrix(
            (np.ones(self.num_triplets, dtype=bool), (t_arange, rels)),
            shape=(self.num_triplets, self.num_relations),
        ).sorted_indices()
        self.obj_matrix = sp.csr_matrix(
            (np.ones(self.num_triplets, dtype=bool), (t_arange, tails)),
            shape=(self.num_triplets, self.num_entities),
        ).sorted_indices()

        # Partitioned shards + OrderedDict LRU cache (LogosKGLarge.py lines 579-605)
        partitioner = DeterministicKGPartitioner(self.num_partitions)
        subj_map, _ = partitioner.assign_from_triplets(triplets)
        self.partition_map: Dict[int, int] = {
            self.entity_to_idx[e]: p for e, p in subj_map.items()
        }
        self._raw_partitions: Dict[int, List[Tuple[int, int, int]]] = defaultdict(list)
        for h_idx, r_idx, t_idx in zip(heads.tolist(), rels.tolist(), tails.tolist()):
            p_id = self.partition_map[h_idx]
            self._raw_partitions[p_id].append((h_idx, r_idx, t_idx))
        self.partition_cache: OrderedDict[int, Dict[str, sp.csr_matrix]] = OrderedDict()

    def _get_partition(self, partition_id: int) -> Dict[str, sp.csr_matrix]:
        if partition_id in self.partition_cache:
            self.partition_cache.move_to_end(partition_id)
            return self.partition_cache[partition_id]

        rows = self._raw_partitions.get(partition_id, [])
        n_t = len(rows)
        if n_t == 0:
            part = {
                "sub_matrix": sp.csr_matrix((self.num_entities, 0), dtype=bool),
                "rel_matrix": sp.csr_matrix((0, self.num_relations), dtype=bool),
                "obj_matrix": sp.csr_matrix((0, self.num_entities), dtype=bool),
            }
        else:
            h_arr = np.array([r[0] for r in rows], dtype=np.int32)
            r_arr = np.array([r[1] for r in rows], dtype=np.int32)
            t_arr = np.array([r[2] for r in rows], dtype=np.int32)
            idx = np.arange(n_t, dtype=np.int32)
            part = {
                "sub_matrix": sp.csr_matrix(
                    (np.ones(n_t, dtype=bool), (h_arr, idx)),
                    shape=(self.num_entities, n_t),
                ).sorted_indices(),
                "rel_matrix": sp.csr_matrix(
                    (np.ones(n_t, dtype=bool), (idx, r_arr)),
                    shape=(n_t, self.num_relations),
                ).sorted_indices(),
                "obj_matrix": sp.csr_matrix(
                    (np.ones(n_t, dtype=bool), (idx, t_arr)),
                    shape=(n_t, self.num_entities),
                ).sorted_indices(),
            }

        if len(self.partition_cache) >= self.cache_size:
            self.partition_cache.popitem(last=False)
        self.partition_cache[partition_id] = part
        return part

    def retrieve_at_k_hop(
        self,
        entity_ids: Sequence[str],
        hops: int,
        shortest_path: bool = False,
        use_partitions: bool = False,
        valid_triplet_mask: Optional[np.ndarray] = None,
    ) -> List[str]:
        if hops < 0:
            raise ValueError("hops cannot be negative")
        valid_seeds = [e for e in entity_ids if e in self.entity_to_idx]
        if not valid_seeds:
            return []
        if hops == 0:
            return sorted(set(valid_seeds))

        frontier = np.zeros(self.num_entities, dtype=bool)
        for s in valid_seeds:
            frontier[self.entity_to_idx[s]] = True
        visited = frontier.copy() if shortest_path else None

        for _ in range(hops):
            if use_partitions and valid_triplet_mask is None:
                active = np.where(frontier)[0]
                groups: Dict[int, List[int]] = defaultdict(list)
                for ent_idx in active:
                    groups[self.partition_map[int(ent_idx)]].append(int(ent_idx))
                nxt = np.zeros(self.num_entities, dtype=bool)
                for p_id, ents in groups.items():
                    part = self._get_partition(p_id)
                    vec = sp.csr_matrix(
                        (np.ones(len(ents), dtype=bool), (np.zeros(len(ents), dtype=int), ents)),
                        shape=(1, self.num_entities),
                    )
                    res = vec @ part["sub_matrix"] @ part["obj_matrix"]
                    nxt[res.indices] = True
                frontier = nxt
            else:
                vec = sp.csr_matrix(frontier.reshape(1, -1))
                t_vec = vec @ self.sub_matrix
                if valid_triplet_mask is not None:
                    mask_diag = sp.diags(valid_triplet_mask.astype(bool), format="csr")
                    t_vec = t_vec @ mask_diag
                frontier = (t_vec @ self.obj_matrix).toarray().ravel() > 0

            if shortest_path and visited is not None:
                frontier &= ~visited
                if not frontier.any():
                    return []
                visited |= frontier

        return [self.idx_to_entity[int(i)] for i in np.where(frontier)[0]]
