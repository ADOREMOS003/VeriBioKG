"""
PubMed Knowledge Graph 2.1 (`PKG25S4`, August 2026 Baseline) Out-of-Core Streaming
Partitioned Topology Builder (`src/pkg_loader/ingest_pkg.py`).

Implements Phase-2 Out-of-Core Streaming Architecture:
  - Pass 1 (Streaming Spill + Degree Pass): Streams `PKGTripleRecord`s in bounded `chunk_size`
    batches to compressed Parquet spill files while accumulating vertex degrees without
    calling `list(records)` in RAM.
  - Writes compact global Arrow/NumPy sidecars:
      * `entities.parquet`    (entity_idx, entity_name, entity_type, partition_id)
      * `relations.parquet`   (rel_idx, relation_name)
      * `partition_map.npy`   (`uint16` memmap array — 60 MB for 30M entities)
  - Pass 2 (Partitioned External Bucket Spill & Per-Shard CSR Build):
    Routes integer-encoded chunks into `P` per-partition Parquet writers and builds one shard
    at a time, writing compressed local-head CSR (`local_heads.npy`, `local_sub_indptr.npy`)
    so row-pointer storage scales as O(|E| / P) instead of O(|E|) per shard.
"""

from __future__ import annotations

from collections import defaultdict
import csv
from dataclasses import dataclass
from enum import Enum
import json
from pathlib import Path
import shutil
from typing import Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from src.logos_ref.partitioner import DeterministicKGPartitioner
from src.storage.gdrive_sync import compute_sha256


class PKGEntityType(str, Enum):
    """Canonical 9 `PKG25S4` / `iBKH` bio-entity classes plus Table C cross-domain nodes."""

    GENE_PROTEIN = "gene/protein"
    DISEASE = "disease"
    DRUG_CHEMICAL = "drug/chemical"
    SPECIES = "species"
    MUTATION = "mutation"
    CELL_LINE = "cell_line"
    CELL_TYPE = "cell_type"
    DNA = "DNA"
    RNA = "RNA"
    ARTICLE = "article"
    CLINICAL_TRIAL = "clinical_trial"
    PATENT = "patent"
    NIH_PROJECT = "nih_project"


PKG_BIO_ENTITY_CLASSES: Tuple[str, ...] = (
    PKGEntityType.GENE_PROTEIN.value,
    PKGEntityType.DISEASE.value,
    PKGEntityType.DRUG_CHEMICAL.value,
    PKGEntityType.SPECIES.value,
    PKGEntityType.MUTATION.value,
    PKGEntityType.CELL_LINE.value,
    PKGEntityType.CELL_TYPE.value,
    PKGEntityType.DNA.value,
    PKGEntityType.RNA.value,
)

ENTITY_SYNONYM_MAP: Dict[str, str] = {
    "gene": PKGEntityType.GENE_PROTEIN.value,
    "protein": PKGEntityType.GENE_PROTEIN.value,
    "gene/protein": PKGEntityType.GENE_PROTEIN.value,
    "disease": PKGEntityType.DISEASE.value,
    "drug": PKGEntityType.DRUG_CHEMICAL.value,
    "chemical": PKGEntityType.DRUG_CHEMICAL.value,
    "drug/chemical": PKGEntityType.DRUG_CHEMICAL.value,
    "species": PKGEntityType.SPECIES.value,
    "organism": PKGEntityType.SPECIES.value,
    "mutation": PKGEntityType.MUTATION.value,
    "variant": PKGEntityType.MUTATION.value,
    "snp": PKGEntityType.MUTATION.value,
    "cellline": PKGEntityType.CELL_LINE.value,
    "cell_line": PKGEntityType.CELL_LINE.value,
    "celltype": PKGEntityType.CELL_TYPE.value,
    "cell_type": PKGEntityType.CELL_TYPE.value,
    "dna": PKGEntityType.DNA.value,
    "rna": PKGEntityType.RNA.value,
    "article": PKGEntityType.ARTICLE.value,
    "clinical_trial": PKGEntityType.CLINICAL_TRIAL.value,
    "patent": PKGEntityType.PATENT.value,
    "nih_project": PKGEntityType.NIH_PROJECT.value,
}


def normalize_pkg_entity_type(raw_type: str) -> str:
    key = raw_type.strip().lower().replace("-", "_").replace(" ", "_")
    if raw_type in PKG_BIO_ENTITY_CLASSES:
        return raw_type
    if key in ENTITY_SYNONYM_MAP:
        return ENTITY_SYNONYM_MAP[key]
    raise ValueError(
        f"Unrecognized entity class '{raw_type}'. Expected one of PKG25S4's 9 bio-entity "
        f"classes {PKG_BIO_ENTITY_CLASSES} or Table C node types."
    )


@dataclass(frozen=True)
class PKGTripleRecord:
    """Single normalized biomedical assertion ready for CSR + Arrow ingestion."""

    head: str
    relation: str
    tail: str
    head_type: str
    tail_type: str
    source_id: str          # e.g. "PMID:39102411" or "NCT06123456"
    pub_yyyymm: int         # YYYYMM (e.g., 202508)
    sign: int = 1           # +1 (activating/positive/supports) or -1 (inhibitory/negative/refutes)
    weight: float = 0.90    # Confidence weight in (0, 1]
    tax_id: int = 0         # NCBI Taxonomy ID (e.g., 9606 Human, 10090 Mouse)
    cell_type_id: int = 0   # Cell Ontology / Cellosaurus integer ID
    assay_tier: int = 2     # 3 = Phase II/III Trial, 2 = Primary Experimental, 1 = Preprint
    is_retracted: bool = False


def infer_assay_tier(pub_type: str = "", trial_phase: str = "") -> int:
    pt = pub_type.lower()
    ph = trial_phase.lower()
    if any(tok in ph for tok in ("phase 2", "phase 3", "phase ii", "phase iii", "phase2", "phase3")):
        return 3
    if any(
        tok in pt
        for tok in ("clinical trial, phase ii", "clinical trial, phase iii", "randomized controlled trial")
    ):
        return 3
    if "preprint" in pt or "biorxiv" in pt or "medrxiv" in pt:
        return 1
    return 2


def stream_pkg25s4_table_c_dir(raw_dir: Path) -> Iterator[PKGTripleRecord]:
    """Stream normalized `PKGTripleRecord`s across `PKG25S4` Table C TSV files."""
    raw_dir = Path(raw_dir)
    article_meta: Dict[str, Tuple[int, int, bool]] = {}

    papers_tsv = raw_dir / "C01_Papers.tsv"
    if papers_tsv.exists():
        with open(papers_tsv, "r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f, delimiter="\t")
            for row in reader:
                pmid_raw = row.get("PMID", "").strip()
                if not pmid_raw:
                    continue
                pmid = pmid_raw if pmid_raw.startswith("PMID:") else f"PMID:{pmid_raw}"
                pub_ym = int(row.get("PubYYYYMM") or 202508)
                retracted = str(row.get("IsRetracted", "0")).strip().lower() in ("1", "true", "yes")
                tier = infer_assay_tier(pub_type=row.get("PublicationType", ""))
                article_meta[pmid] = (pub_ym, tier, retracted)

    bio_tsv = raw_dir / "C06_BioEntity_Relations.tsv"
    if bio_tsv.exists():
        with open(bio_tsv, "r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f, delimiter="\t")
            for row in reader:
                src = row.get("SourceID", "").strip()
                if src and not src.startswith(("PMID:", "NCT", "PMC", "PATENT:")):
                    src = f"PMID:{src}"
                default_ym, default_tier, default_ret = article_meta.get(src, (202508, 2, False))
                pub_ym = int(row.get("PubYYYYMM") or default_ym)
                tier = int(row.get("AssayTier") or default_tier)
                retracted = default_ret or (
                    str(row.get("IsRetracted", "0")).strip().lower() in ("1", "true", "yes")
                )
                sign_val = int(row.get("Sign") or 1)
                yield PKGTripleRecord(
                    head=row["Head"].strip(),
                    relation=row["Relation"].strip(),
                    tail=row["Tail"].strip(),
                    head_type=normalize_pkg_entity_type(row["HeadType"]),
                    tail_type=normalize_pkg_entity_type(row["TailType"]),
                    source_id=src or "PMID:0",
                    pub_yyyymm=pub_ym,
                    sign=1 if sign_val >= 0 else -1,
                    weight=float(row.get("Weight") or 0.90),
                    tax_id=int(row.get("TaxID") or 0),
                    cell_type_id=int(row.get("CellTypeID") or 0),
                    assay_tier=tier,
                    is_retracted=retracted,
                )

    trials_tsv = raw_dir / "C11_ClinicalTrials.tsv"
    if trials_tsv.exists():
        with open(trials_tsv, "r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f, delimiter="\t")
            for row in reader:
                nct_id = row["NCT_ID"].strip()
                intervention = row.get("Intervention", "").strip()
                condition = row.get("Condition", "").strip()
                pub_ym = int(row.get("UpdatedYYYYMM") or 202508)
                tier = infer_assay_tier(trial_phase=row.get("Phase", "Phase 2"))
                sign_val = int(row.get("OutcomeSign") or 1)
                tax_id = int(row.get("TaxID") or 9606)
                weight = float(row.get("Weight") or 0.95)
                if intervention:
                    yield PKGTripleRecord(
                        head=intervention,
                        relation="evaluated_in_trial",
                        tail=nct_id,
                        head_type=PKGEntityType.DRUG_CHEMICAL.value,
                        tail_type=PKGEntityType.CLINICAL_TRIAL.value,
                        source_id=nct_id,
                        pub_yyyymm=pub_ym,
                        sign=1 if sign_val >= 0 else -1,
                        weight=weight,
                        tax_id=tax_id,
                        cell_type_id=0,
                        assay_tier=tier,
                        is_retracted=False,
                    )
                if intervention and condition:
                    yield PKGTripleRecord(
                        head=intervention,
                        relation="clinical_trial_indication",
                        tail=condition,
                        head_type=PKGEntityType.DRUG_CHEMICAL.value,
                        tail_type=PKGEntityType.DISEASE.value,
                        source_id=nct_id,
                        pub_yyyymm=pub_ym,
                        sign=1 if sign_val >= 0 else -1,
                        weight=weight,
                        tax_id=tax_id,
                        cell_type_id=0,
                        assay_tier=tier,
                        is_retracted=False,
                    )

    patents_tsv = raw_dir / "C15_Patents.tsv"
    if patents_tsv.exists():
        with open(patents_tsv, "r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f, delimiter="\t")
            for row in reader:
                patent_id = row["PatentID"].strip()
                target_ent = row["BioEntity"].strip()
                target_type = normalize_pkg_entity_type(row.get("EntityType", "drug/chemical"))
                pub_ym = int(row.get("GrantYYYYMM") or 202501)
                yield PKGTripleRecord(
                    head=target_ent,
                    relation="claimed_in_patent",
                    tail=patent_id,
                    head_type=target_type,
                    tail_type=PKGEntityType.PATENT.value,
                    source_id=f"PATENT:{patent_id}",
                    pub_yyyymm=pub_ym,
                    sign=1,
                    weight=float(row.get("Weight") or 0.85),
                    tax_id=0,
                    cell_type_id=0,
                    assay_tier=2,
                    is_retracted=False,
                )

    nih_tsv = raw_dir / "C18_Link_Papers_NIHProjects.tsv"
    if nih_tsv.exists():
        with open(nih_tsv, "r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f, delimiter="\t")
            for row in reader:
                pmid_raw = row["PMID"].strip()
                pmid = pmid_raw if pmid_raw.startswith("PMID:") else f"PMID:{pmid_raw}"
                proj_num = row["ProjectNumber"].strip()
                pub_ym, tier, retracted = article_meta.get(pmid, (202501, 2, False))
                focus_entity = row.get("FocusEntity", "").strip()
                if focus_entity:
                    focus_type = normalize_pkg_entity_type(row.get("FocusEntityType", "gene/protein"))
                    yield PKGTripleRecord(
                        head=focus_entity,
                        relation="funded_by_nih_project",
                        tail=proj_num,
                        head_type=focus_type,
                        tail_type=PKGEntityType.NIH_PROJECT.value,
                        source_id=pmid,
                        pub_yyyymm=pub_ym,
                        sign=1,
                        weight=0.88,
                        tax_id=0,
                        cell_type_id=0,
                        assay_tier=tier,
                        is_retracted=retracted,
                    )


class PKG25S4PartitionBuilder:
    """
    Out-of-Core Streaming `PKG25S4` Partition Builder.

    Streams input records in bounded `chunk_size` batches through compressed Parquet disk
    spills so arbitrarily large Table C datasets build under a fixed RAM budget, emitting:
      - Global sidecars: `entities.parquet`, `relations.parquet`, `partition_map.npy`
      - Per-partition compressed local-head CSR (`local_heads.npy`, `local_sub_indptr.npy`)
        plus `sub_indices.npy`, `obj_indptr.npy`, `obj_indices.npy`, `rel_indptr.npy`,
        `rel_indices.npy`, `m_valid.npy`, and `triplets_meta.parquet`.
    """

    RAW_SPILL_SCHEMA = pa.schema(
        [
            ("head", pa.string()),
            ("relation", pa.string()),
            ("tail", pa.string()),
            ("source_id", pa.string()),
            ("pub_yyyymm", pa.uint32()),
            ("sign", pa.int8()),
            ("weight", pa.float64()),
            ("tax_id", pa.uint32()),
            ("cell_type_id", pa.uint32()),
            ("assay_tier", pa.uint8()),
            ("is_retracted", pa.bool_()),
        ]
    )

    BUCKET_SPILL_SCHEMA = pa.schema(
        [
            ("head_idx", pa.uint32()),
            ("rel_idx", pa.uint32()),
            ("tail_idx", pa.uint32()),
            ("source_id", pa.string()),
            ("pub_yyyymm", pa.uint32()),
            ("sign", pa.int8()),
            ("weight", pa.float64()),
            ("tax_id", pa.uint32()),
            ("cell_type_id", pa.uint32()),
            ("assay_tier", pa.uint8()),
            ("is_retracted", pa.bool_()),
        ]
    )

    META_SCHEMA = pa.schema(
        [
            ("local_t_idx", pa.uint32()),
            ("triple_id", pa.uint64()),
            ("head_idx", pa.uint32()),
            ("rel_idx", pa.uint32()),
            ("tail_idx", pa.uint32()),
            ("source_id", pa.string()),
            ("pub_yyyymm", pa.uint32()),
            ("sign", pa.int8()),
            ("weight", pa.float64()),
            ("tax_id", pa.uint32()),
            ("cell_type_id", pa.uint32()),
            ("assay_tier", pa.uint8()),
            ("is_retracted", pa.bool_()),
        ]
    )

    ENTITIES_SCHEMA = pa.schema(
        [
            ("entity_idx", pa.uint32()),
            ("entity_name", pa.string()),
            ("entity_type", pa.string()),
            ("partition_id", pa.uint16()),
        ]
    )

    RELATIONS_SCHEMA = pa.schema(
        [
            ("rel_idx", pa.uint32()),
            ("relation_name", pa.string()),
        ]
    )

    def __init__(
        self,
        num_partitions: int = 4,
        chunk_size: int = 50_000,
        inline_vocab_limit: int = 50_000,
    ) -> None:
        if num_partitions < 1 or num_partitions > 65535:
            raise ValueError("num_partitions must be in [1, 65535]")
        self.num_partitions = num_partitions
        self.chunk_size = max(256, int(chunk_size))
        self.inline_vocab_limit = max(0, int(inline_vocab_limit))
        self.partitioner = DeterministicKGPartitioner(self.num_partitions)

    def build_from_table_c_dir(self, raw_dir: Path, output_dir: Path) -> Dict[str, Any]:
        """Stream directly from a `PKG25S4` `raw_pkg25s4/` directory into partitioned shards."""
        return self.build_from_records(stream_pkg25s4_table_c_dir(raw_dir), output_dir)

    def _flush_raw_chunk(self, buf: List[PKGTripleRecord], dest: Path) -> None:
        cols = {
            "head": [r.head for r in buf],
            "relation": [r.relation for r in buf],
            "tail": [r.tail for r in buf],
            "source_id": [r.source_id for r in buf],
            "pub_yyyymm": [r.pub_yyyymm for r in buf],
            "sign": [1 if r.sign >= 0 else -1 for r in buf],
            "weight": [r.weight for r in buf],
            "tax_id": [r.tax_id for r in buf],
            "cell_type_id": [r.cell_type_id for r in buf],
            "assay_tier": [r.assay_tier for r in buf],
            "is_retracted": [r.is_retracted for r in buf],
        }
        pq.write_table(
            pa.Table.from_pydict(cols, schema=self.RAW_SPILL_SCHEMA),
            dest,
            compression="snappy",
        )

    def build_from_records(
        self,
        records: Iterable[PKGTripleRecord],
        output_dir: Path,
    ) -> Dict[str, Any]:
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        spill_dir = output_dir / ".spill_tmp"
        if spill_dir.exists():
            shutil.rmtree(spill_dir, ignore_errors=True)
        spill_dir.mkdir(parents=True, exist_ok=True)

        try:
            # -----------------------------------------------------------------
            # Pass 1: Bounded-chunk streaming spill + O(|V|) degree counting
            # -----------------------------------------------------------------
            vertex_degrees: Dict[str, int] = defaultdict(int)
            entity_types: Dict[str, str] = {}
            relations_set: Set[str] = set()
            raw_spill_files: List[Path] = []
            chunk_buf: List[PKGTripleRecord] = []

            for rec in records:
                entity_types[rec.head] = normalize_pkg_entity_type(rec.head_type)
                entity_types[rec.tail] = normalize_pkg_entity_type(rec.tail_type)
                vertex_degrees[rec.head] += 1
                vertex_degrees[rec.tail] += 1
                relations_set.add(rec.relation)
                chunk_buf.append(rec)

                if len(chunk_buf) >= self.chunk_size:
                    spill_path = spill_dir / f"raw_{len(raw_spill_files):05d}.parquet"
                    self._flush_raw_chunk(chunk_buf, spill_path)
                    raw_spill_files.append(spill_path)
                    chunk_buf.clear()

            if chunk_buf:
                spill_path = spill_dir / f"raw_{len(raw_spill_files):05d}.parquet"
                self._flush_raw_chunk(chunk_buf, spill_path)
                raw_spill_files.append(spill_path)
                chunk_buf.clear()

            sorted_entities = sorted(entity_types.keys())
            sorted_relations = sorted(relations_set)
            entity_to_idx = {e: i for i, e in enumerate(sorted_entities)}
            relation_to_idx = {r: i for i, r in enumerate(sorted_relations)}
            num_entities = len(sorted_entities)
            num_relations = len(sorted_relations)

            subj_to_part = self.partitioner.assign_from_degrees(dict(vertex_degrees))
            del vertex_degrees

            partition_map_arr = np.array(
                [subj_to_part.get(e, 0) for e in sorted_entities], dtype=np.uint16
            )
            np.save(output_dir / "partition_map.npy", partition_map_arr)

            entities_table = pa.Table.from_pydict(
                {
                    "entity_idx": list(range(num_entities)),
                    "entity_name": sorted_entities,
                    "entity_type": [entity_types[e] for e in sorted_entities],
                    "partition_id": partition_map_arr.tolist(),
                },
                schema=self.ENTITIES_SCHEMA,
            )
            pq.write_table(entities_table, output_dir / "entities.parquet", compression="snappy")
            del entities_table

            relations_table = pa.Table.from_pydict(
                {
                    "rel_idx": list(range(num_relations)),
                    "relation_name": sorted_relations,
                },
                schema=self.RELATIONS_SCHEMA,
            )
            pq.write_table(relations_table, output_dir / "relations.parquet", compression="snappy")
            del relations_table

            global_sidecars_sha256 = {
                fname: compute_sha256(output_dir / fname)
                for fname in ("entities.parquet", "relations.parquet", "partition_map.npy")
            }

            # -----------------------------------------------------------------
            # Pass 2: Route Pass-1 chunks into P partitioned Parquet spill files
            # -----------------------------------------------------------------
            part_writers: Dict[int, pq.ParquetWriter] = {}
            part_spill_paths: Dict[int, Path] = {}

            for raw_file in raw_spill_files:
                pf = pq.ParquetFile(raw_file)
                for batch in pf.iter_batches(batch_size=self.chunk_size):
                    cols = batch.to_pydict()
                    n_rows = batch.num_rows
                    grouped: Dict[int, Dict[str, list]] = {}

                    for i in range(n_rows):
                        h_str = cols["head"][i]
                        h_idx = entity_to_idx[h_str]
                        p_id = int(partition_map_arr[h_idx])
                        b_dict = grouped.get(p_id)
                        if b_dict is None:
                            b_dict = {f.name: [] for f in self.BUCKET_SPILL_SCHEMA}
                            grouped[p_id] = b_dict
                        b_dict["head_idx"].append(h_idx)
                        b_dict["rel_idx"].append(relation_to_idx[cols["relation"][i]])
                        b_dict["tail_idx"].append(entity_to_idx[cols["tail"][i]])
                        b_dict["source_id"].append(cols["source_id"][i])
                        b_dict["pub_yyyymm"].append(cols["pub_yyyymm"][i])
                        b_dict["sign"].append(cols["sign"][i])
                        b_dict["weight"].append(cols["weight"][i])
                        b_dict["tax_id"].append(cols["tax_id"][i])
                        b_dict["cell_type_id"].append(cols["cell_type_id"][i])
                        b_dict["assay_tier"].append(cols["assay_tier"][i])
                        b_dict["is_retracted"].append(cols["is_retracted"][i])

                    for p_id, b_dict in grouped.items():
                        if p_id not in part_writers:
                            b_path = spill_dir / f"bucket_part_{p_id}.parquet"
                            part_spill_paths[p_id] = b_path
                            part_writers[p_id] = pq.ParquetWriter(
                                b_path, self.BUCKET_SPILL_SCHEMA, compression="snappy"
                            )
                        part_writers[p_id].write_table(
                            pa.Table.from_pydict(b_dict, schema=self.BUCKET_SPILL_SCHEMA)
                        )
                del pf
                raw_file.unlink(missing_ok=True)

            for writer in part_writers.values():
                writer.close()
            part_writers.clear()

            # -----------------------------------------------------------------
            # Per-Partition CSR Construction (1 partition in memory at a time)
            # -----------------------------------------------------------------
            global_tid = 0
            partitions_manifest: Dict[str, Any] = {}
            write_dense_compat = num_entities <= self.inline_vocab_limit

            for p_id in range(self.num_partitions):
                part_dir = output_dir / f"part_{p_id}"
                part_dir.mkdir(parents=True, exist_ok=True)
                bucket_path = part_spill_paths.get(p_id)

                if bucket_path is None or not bucket_path.exists():
                    n_t = 0
                    local_heads = np.zeros(0, dtype=np.uint32)
                    local_sub_indptr = np.zeros(1, dtype=np.int64)
                    sub_indices = np.zeros(0, dtype=np.uint32)
                    obj_indptr = np.zeros(1, dtype=np.int64)
                    obj_indices = np.zeros(0, dtype=np.uint32)
                    rel_indptr = np.zeros(1, dtype=np.int64)
                    rel_indices = np.zeros(0, dtype=np.uint32)
                    m_valid = np.zeros(0, dtype=np.uint8)
                    meta_table = pa.Table.from_pydict(
                        {f.name: [] for f in self.META_SCHEMA}, schema=self.META_SCHEMA
                    )
                    if write_dense_compat:
                        dense_sub_indptr = np.zeros(num_entities + 1, dtype=np.int64)
                else:
                    raw_part_table = pq.read_table(bucket_path, memory_map=False)
                    # Canonical Arrow multi-column sort (in C++ Arrow engine!)
                    sorted_table = pc.take(
                        raw_part_table,
                        pc.sort_indices(
                            raw_part_table,
                            sort_keys=[
                                ("head_idx", "ascending"),
                                ("rel_idx", "ascending"),
                                ("tail_idx", "ascending"),
                                ("source_id", "ascending"),
                                ("pub_yyyymm", "ascending"),
                                ("sign", "ascending"),
                            ],
                        ),
                    )
                    del raw_part_table
                    bucket_path.unlink(missing_ok=True)

                    n_t = sorted_table.num_rows
                    heads = sorted_table["head_idx"].to_numpy(zero_copy_only=False).astype(np.uint32)
                    rels = sorted_table["rel_idx"].to_numpy(zero_copy_only=False).astype(np.uint32)
                    tails = sorted_table["tail_idx"].to_numpy(zero_copy_only=False).astype(np.uint32)
                    retracted_np = sorted_table["is_retracted"].to_numpy(zero_copy_only=False)

                    # Compressed local-head CSR: O(|E_active_p|) instead of O(|E|)
                    unique_heads, head_counts = np.unique(heads, return_counts=True)
                    local_heads = unique_heads.astype(np.uint32)
                    local_sub_indptr = np.zeros(len(local_heads) + 1, dtype=np.int64)
                    local_sub_indptr[1:] = np.cumsum(head_counts, dtype=np.int64)

                    sub_indices = np.arange(n_t, dtype=np.uint32)
                    obj_indptr = np.arange(n_t + 1, dtype=np.int64)
                    obj_indices = tails
                    rel_indptr = np.arange(n_t + 1, dtype=np.int64)
                    rel_indices = rels
                    m_valid = (~retracted_np).astype(np.uint8)

                    if write_dense_compat:
                        dense_counts = np.bincount(heads.astype(np.int64), minlength=num_entities)
                        dense_sub_indptr = np.zeros(num_entities + 1, dtype=np.int64)
                        dense_sub_indptr[1:] = np.cumsum(dense_counts)

                    meta_table = pa.Table.from_arrays(
                        [
                            pa.array(np.arange(n_t, dtype=np.uint32), type=pa.uint32()),
                            pa.array(
                                np.arange(global_tid, global_tid + n_t, dtype=np.uint64),
                                type=pa.uint64(),
                            ),
                            sorted_table["head_idx"],
                            sorted_table["rel_idx"],
                            sorted_table["tail_idx"],
                            sorted_table["source_id"],
                            sorted_table["pub_yyyymm"],
                            sorted_table["sign"],
                            sorted_table["weight"],
                            sorted_table["tax_id"],
                            sorted_table["cell_type_id"],
                            sorted_table["assay_tier"],
                            sorted_table["is_retracted"],
                        ],
                        schema=self.META_SCHEMA,
                    )
                    global_tid += n_t
                    del sorted_table

                np.save(part_dir / "local_heads.npy", local_heads)
                np.save(part_dir / "local_sub_indptr.npy", local_sub_indptr)
                np.save(part_dir / "sub_indices.npy", sub_indices)
                np.save(part_dir / "obj_indptr.npy", obj_indptr)
                np.save(part_dir / "obj_indices.npy", obj_indices)
                np.save(part_dir / "rel_indptr.npy", rel_indptr)
                np.save(part_dir / "rel_indices.npy", rel_indices)
                np.save(part_dir / "m_valid.npy", m_valid)
                pq.write_table(meta_table, part_dir / "triplets_meta.parquet", compression="snappy")

                tracked_files = [
                    "local_heads.npy",
                    "local_sub_indptr.npy",
                    "sub_indices.npy",
                    "obj_indptr.npy",
                    "obj_indices.npy",
                    "rel_indptr.npy",
                    "rel_indices.npy",
                    "m_valid.npy",
                    "triplets_meta.parquet",
                ]
                if write_dense_compat:
                    np.save(part_dir / "sub_indptr.npy", dense_sub_indptr)
                    tracked_files.append("sub_indptr.npy")

                sha_dict = {fname: compute_sha256(part_dir / fname) for fname in tracked_files}
                partitions_manifest[str(p_id)] = {
                    "num_triplets": n_t,
                    "num_active_heads": int(len(local_heads)),
                    "sub_matrix_shape": [num_entities, n_t],
                    "obj_matrix_shape": [n_t, num_entities],
                    "rel_matrix_shape": [n_t, num_relations],
                    "sha256": sha_dict,
                }

            manifest: Dict[str, Any] = {
                "schema_version": "PKG25S4-LogosProv-2.0-Columnar",
                "attribution": "Adapted three-matrix CSR layout from LARK-NLP-Lab/LogosKG (Cheng et al., ACL 2026, CC BY-NC 4.0)",
                "num_entities": num_entities,
                "num_relations": num_relations,
                "num_partitions": self.num_partitions,
                "total_base_triplets": global_tid,
                "vocab_inlined": write_dense_compat,
                "global_sidecars_sha256": global_sidecars_sha256,
                "partitions": partitions_manifest,
            }
            if write_dense_compat:
                manifest["entity_to_idx"] = entity_to_idx
                manifest["entity_types"] = entity_types
                manifest["relation_to_idx"] = relation_to_idx
                manifest["partition_map"] = {
                    str(i): int(partition_map_arr[i]) for i in range(num_entities)
                }

            (output_dir / "manifest.json").write_text(
                json.dumps(manifest, indent=2), encoding="utf-8"
            )
            return manifest
        finally:
            shutil.rmtree(spill_dir, ignore_errors=True)


def build_partition_validity_mask(
    base_m_valid: np.ndarray,
    triplets_meta: pa.Table,
    cutoff_yyyymm: Optional[int] = None,
    masked_source_ids: Optional[Set[str]] = None,
    retracted_source_ids: Optional[Set[str]] = None,
) -> List[bool]:
    """Reference Python helper for O(1) validity mask tests."""
    n_t = len(base_m_valid)
    if n_t == 0:
        return []

    mask = base_m_valid.astype(bool).copy()
    if cutoff_yyyymm is not None:
        pub_arr = triplets_meta["pub_yyyymm"].to_numpy(zero_copy_only=False)
        mask &= (pub_arr > 0) & (pub_arr <= cutoff_yyyymm)

    excluded = set()
    if masked_source_ids:
        excluded |= masked_source_ids
    if retracted_source_ids:
        excluded |= retracted_source_ids

    if excluded:
        sources = triplets_meta["source_id"].to_pylist()
        src_keep = np.array([s not in excluded for s in sources], dtype=bool)
        mask &= src_keep

    return mask.tolist()
