"""
Verification Proof 1: Exact Two-Stage Hop Parity (`Jaccard = 1.00`) against
`LARK-NLP-Lab/LogosKG` (`LogosKG.py` & `LogosKGLarge.py`) when projected to Boolean semiring.
"""

from __future__ import annotations

from pathlib import Path
import random
import sys
import tempfile
from typing import List, Set, Tuple

import pytest

from src.engine.read_through import LogosKGProvEngine
from src.logos_ref.partitioner import LogosKGBooleanReference
from src.pkg_loader.ingest_pkg import PKG25S4PartitionBuilder, PKGTripleRecord
from src.storage.gdrive_sync import MockDriveBackend, TieredGDriveStorageManager


SCRATCH_LOGOSKG_ROOT = Path(
    r"C:\Users\iador\.gemini\antigravity\brain\0e614f02-c746-444c-82db-6febe19d0d58\scratch\refs\LogosKG"
)


def jaccard_similarity(a: Set[str], b: Set[str]) -> float:
    if not a and not b:
        return 1.0
    return len(a & b) / len(a | b)


def generate_biomedical_multigraph(seed: int = 42) -> List[PKGTripleRecord]:
    rng = random.Random(seed)
    nodes = [f"ENT_{i:03d}" for i in range(60)]
    rels = ["activates", "inhibits", "binds", "phosphorylates", "treats"]
    records: List[PKGTripleRecord] = []
    for idx in range(220):
        h = rng.choice(nodes)
        t = rng.choice(nodes)
        r = rng.choice(rels)
        records.append(
            PKGTripleRecord(
                head=h,
                relation=r,
                tail=t,
                head_type="gene/protein",
                tail_type="gene/protein",
                source_id=f"PMID:{35000000 + idx}",
                pub_yyyymm=202401 + (idx % 12),
                sign=1 if idx % 3 != 0 else -1,
                weight=0.85,
                tax_id=9606,
                cell_type_id=10,
                assay_tier=2,
            )
        )
    return records


def test_boolean_projection_jaccard_1_00_vs_logoskg_reference(tmp_path: Path) -> None:
    records = generate_biomedical_multigraph(seed=2026)
    triplets: List[Tuple[str, str, str]] = [(r.head, r.relation, r.tail) for r in records]

    # Build partitioned LogosKG-Prov (4 partitions, LRU cache_size=2 to force shard swapping)
    build_dir = tmp_path / "build"
    PKG25S4PartitionBuilder(num_partitions=4).build_from_records(records, build_dir)
    storage = TieredGDriveStorageManager(
        backend=MockDriveBackend(tmp_path / "drive"),
        nvme_cache_dir=tmp_path / "nvme",
        cache_size=2,
    )
    storage.publish_partition_directory(build_dir)
    prov_engine = LogosKGProvEngine(storage=storage, top_k_per_scope=8, rust_partition_cache_size=2)

    bool_ref = LogosKGBooleanReference(triplets, num_partitions=4, cache_size=2)

    test_seed_sets = [
        ["ENT_000"],
        ["ENT_005"],
        ["ENT_001", "ENT_012"],
        ["ENT_020", "ENT_033", "ENT_045"],
    ]

    for seeds in test_seed_sets:
        for k_hops in (1, 2, 3):
            prov_res = prov_engine.query_k_hop_provenance(seed_entities=seeds, hops=k_hops)
            prov_reached = set(prov_res.frontier_by_entity.keys())

            ref_unpartitioned = set(
                bool_ref.retrieve_at_k_hop(seeds, hops=k_hops, shortest_path=False, use_partitions=False)
            )
            ref_partitioned = set(
                bool_ref.retrieve_at_k_hop(seeds, hops=k_hops, shortest_path=False, use_partitions=True)
            )

            assert jaccard_similarity(prov_reached, ref_unpartitioned) == 1.0
            assert jaccard_similarity(prov_reached, ref_partitioned) == 1.0

    assert storage.eviction_count > 0
    storage.close()


@pytest.mark.skipif(
    not (SCRATCH_LOGOSKG_ROOT / "LogosKG" / "LogosKG.py").exists(),
    reason="Cloned LARK-NLP-Lab/LogosKG repo not present in scratchpad",
)
def test_direct_parity_against_cloned_upstream_logoskg_and_logoskglarge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Upstream LogosKG imports `torch` unconditionally at module top-level even when using
    # `backend='scipy'` or `backend='numba'`. Provide a minimal Tensor stub if torch is absent
    # so upstream's unmodified SciPy & Numba CSR kernels execute directly.
    try:
        import torch  # noqa: F401
    except ImportError:
        import types

        torch_stub = types.ModuleType("torch")

        class _DummyTensor:
            pass

        cuda_stub = types.ModuleType("torch.cuda")
        cuda_stub.is_available = lambda: False  # type: ignore[attr-defined]
        torch_stub.Tensor = _DummyTensor  # type: ignore[attr-defined]
        torch_stub.cuda = cuda_stub  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "torch", torch_stub)
        monkeypatch.setitem(sys.modules, "torch.cuda", cuda_stub)

    if str(SCRATCH_LOGOSKG_ROOT) not in sys.path:
        sys.path.insert(0, str(SCRATCH_LOGOSKG_ROOT))
    from LogosKG.LogosKG import LogosKG as UpstreamLogosKG
    from LogosKG.LogosKGLarge import LogosKGLarge as UpstreamLogosKGLarge

    records = generate_biomedical_multigraph(seed=777)
    triplets = [(r.head, r.relation, r.tail) for r in records]

    upstream_small_scipy = UpstreamLogosKG(triplets=triplets, backend="scipy")
    upstream_small_numba = UpstreamLogosKG(triplets=triplets, backend="numba")

    part_dir = tmp_path / "upstream_parts"
    part_dir.mkdir(parents=True, exist_ok=True)
    upstream_large = UpstreamLogosKGLarge(
        partition_dir=str(part_dir),
        backend="scipy",
        cache_size=2,
        triplets=triplets,
        num_partitions=4,
    )

    build_dir = tmp_path / "build_upstream"
    PKG25S4PartitionBuilder(num_partitions=4).build_from_records(records, build_dir)
    storage = TieredGDriveStorageManager(
        backend=MockDriveBackend(tmp_path / "drive_up"),
        nvme_cache_dir=tmp_path / "nvme_up",
        cache_size=2,
    )
    storage.publish_partition_directory(build_dir)
    prov_engine = LogosKGProvEngine(storage=storage, top_k_per_scope=8)

    for seed in ["ENT_002", "ENT_015", "ENT_040"]:
        for hops in (1, 2, 3):
            prov_set = set(
                prov_engine.query_k_hop_provenance([seed], hops=hops).frontier_by_entity.keys()
            )
            up_scipy = set(
                upstream_small_scipy.retrieve_at_k_hop([seed], hops=hops, shortest_path=False)
            )
            up_numba = set(
                upstream_small_numba.retrieve_at_k_hop([seed], hops=hops, shortest_path=False)
            )
            up_large = set(
                upstream_large.retrieve_at_k_hop([seed], hops=hops, shortest_path=False)
            )

            assert jaccard_similarity(prov_set, up_scipy) == 1.0
            assert jaccard_similarity(prov_set, up_numba) == 1.0
            assert jaccard_similarity(prov_set, up_large) == 1.0

    prov_engine.close()
