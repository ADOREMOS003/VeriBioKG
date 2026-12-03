# `data/` Directory Guide (`PKG25S4` & Partition Staging)

This directory mirrors the structured `data/` layout of `mims-harvard/PROTON`:

- `data/sample_pkg25s4/` *(tracked in Git)*: A ready-to-run mini `PKG25S4` Table C dataset covering all 9 bio-entity classes (`gene/protein`, `disease`, `drug/chemical`, `species`, `mutation`, `cell_line`, `cell_type`, `DNA`, `RNA`), clinical trials, patents, NIH project links, retracted papers, temporal cutoffs, apparent conflicts, and substantive conflicts.
- `data/raw_pkg25s4/` *(contents gitignored)*: Staging folder for full **PubMed Knowledge Graph 2.1 (`PKG25S4`)** Table C TSV dumps (`https://pubmedkg.github.io/`).
- `data/partitions/` *(contents gitignored)*: Default local destination for degree-balanced `ColumnarProvGraph` CSR + Arrow shards, ready for immediate local queries via `VeriBioKGEngine.from_local(...)` or `veribiokg query --local-dir ...` (or optional Hugging Face Hub sync).

---

## Quickstart on `data/sample_pkg25s4/`

```python
from veribiokg import VeriBioKGEngine

engine = VeriBioKGEngine.from_local("data/sample_pkg25s4")
res = engine.query_k_hop_provenance(["rs113488022"], hops=2, target_entity="Dabrafenib")
print(res.target_conflict_report)
engine.close()
```

Or ingest and query locally from the CLI:

```bash
veribiokg ingest --raw-dir data/sample_pkg25s4 --out-dir data/partitions/sample --partitions 4
veribiokg query --local-dir data/partitions/sample --seed rs113488022 --target Dabrafenib --hops 2
```

---

## Expected `PKG25S4` Table C TSV Files

| File | Description | Key Columns |
| :--- | :--- | :--- |
| `C01_Papers.tsv` | PubMed metadata, dates & retractions | `PMID`, `PubYYYYMM`, `PublicationType`, `IsRetracted` |
| `C06_BioEntity_Relations.tsv` | `iBKH`-aligned 9-class bio-entity assertions | `Head`, `Relation`, `Tail`, `HeadType`, `TailType`, `SourceID`, `PubYYYYMM`, `Sign`, `Weight`, `TaxID`, `CellTypeID`, `AssayTier`, `IsRetracted` |
| `C11_ClinicalTrials.tsv` | ClinicalTrials.gov trial links & outcomes | `NCT_ID`, `Intervention`, `Condition`, `Phase`, `UpdatedYYYYMM`, `OutcomeSign`, `Weight`, `TaxID` |
| `C15_Patents.tsv` | Patent-to-bio-entity links | `PatentID`, `BioEntity`, `EntityType`, `GrantYYYYMM`, `Weight` |
| `C18_Link_Papers_NIHProjects.tsv` | NIH ExPORTER project funding links | `PMID`, `ProjectNumber`, `FocusEntity`, `FocusEntityType` |
