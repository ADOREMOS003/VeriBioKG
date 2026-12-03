<<<<<<< HEAD
=======

>>>>>>> eaa32ccc999e831f835c8dce41399fffbc8987dd
# VeriBioKG

<p align="center">
  <strong>A Biomedical Knowledge Graph for Finding and Resolving Conflicting Research</strong><br/>
  <em>Paper-Level Citations &middot; PubMed Data &middot; Fast Local Search &middot; Live NIH Updates</em>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT%20%2F%20CC--BY--NC--4.0-blue.svg" alt="License"/></a>
  <img src="https://img.shields.io/badge/Python-3.10%2B-blue.svg" alt="Python 3.10+"/>
  <img src="https://img.shields.io/badge/Built%20With-Rust-orange.svg" alt="Rust"/>
  <img src="https://img.shields.io/badge/Order%20Consistency-100%25-brightgreen.svg" alt="Order Consistency"/>
  <img src="https://img.shields.io/badge/Benchmarks-Reproducible-purple.svg" alt="Reproducible Benchmarks"/>
</p>

---

Most biomedical knowledge graphs only tell you *if* two concepts are connected, losing track of which papers agree or disagree. Standard AI search tools paste abstracts into a prompt—often changing their answer when papers are reordered, or mixing mouse studies together with human clinical trials.

<<<<<<< HEAD
**`VeriBioKG`** solves both problems: its Rust sparse-matrix engine ([`LogosKG`](https://github.com/LARK-NLP-Lab/LogosKG) CSR layout + [`ProvSQL`](https://github.com/PierreSenellart/provsql)/[`PERAG`](https://github.com/ZubariaForthAcc/PERAGv1) How-provenance algebra) tracks **supporting (`P+`)** and **opposing (`P-`)** source papers across multi-hop pathways without letting them cancel out, tags every path with its biological context (species, cell type, clinical trial tier), and pulls live NIH updates on demand.
=======
**VeriBioKG** solves both problems. Built in Rust, it adapts the graph storage layout of [LogosKG](https://github.com/LARK-NLP-Lab/LogosKG) (Cheng et al., ACL 2026) and applies provenance tracking ideas from semiring databases (Green et al., 2007; [ProvSQL](https://github.com/PierreSenellart/provsql)) and [PERAG](https://github.com/ZubariaForthAcc/PERAGv1) (Asma, Hernández, and Flouris, ICS-FORTH). Where PERAG showed that tracking evidence chains sharply reduces false claims—while leaving automated trust scoring as future work—**VeriBioKG** tracks **supporting** and **opposing** papers separately across multi-step links, notes each study's context (species, cell type, and trial stage), and pulls live NIH updates when needed.
>>>>>>> eaa32ccc999e831f835c8dce41399fffbc8987dd

---

## How It Works

```mermaid
flowchart TD
    Q(["Your Question — e.g., BRAF V600E -> BRAF -> Dabrafenib -> Melanoma"]):::query

    subgraph S1["1. Load Local Data"]
        LOC["Local Files (PubMed Data / Optional Online Sync)"]:::storage
        NVME["Fast Local Storage"]:::storage
        LOC -->|"Loads needed parts"| NVME
    end

    subgraph S2["2. Search & Filter Papers"]
        MASK["Skip Retracted & Future Papers"]:::rust
        HOP["Follow Links (Keep Supporting & Opposing Papers Separate)"]:::rust
        NVME --> MASK --> HOP
    end

    subgraph S3["3. Check NIH Live (If Needed)"]
        CHECK{"Missing or Outdated Data?"}:::decision
        NIH["Public NIH Databases (PubMed, PubTator, LitVar, ClinicalTrials.gov)"]:::live
        GATE["Verify & Save New Findings"]:::live
    end

    subgraph S4["4. Final Result"]
        OUT1["No Clear Evidence — No valid link found"]:::out
        OUT2["Papers Agree — Studies point the same way"]:::out
        OUT3["Different Contexts — e.g., Mice vs. Humans"]:::out
        OUT4["Direct Disagreement — Clinical trials weighed over preprints"]:::out
    end

    Q --> MASK
    HOP --> CHECK
    CHECK -->|"No — Already Saved (Offline)"| S4
    CHECK -->|"Yes — Look Online"| NIH
    NIH --> GATE
    GATE -->|"Updates search"| HOP
    GATE -.->|"Saves for next time"| LOC

    classDef query fill:#eef2ff,stroke:#4f46e5,stroke-width:2px,color:#1e1b4b
    classDef storage fill:#e0f2fe,stroke:#0284c7,stroke-width:1.5px,color:#0c4a6e
    classDef rust fill:#ffedd5,stroke:#ea580c,stroke-width:2px,color:#7c2d12
    classDef decision fill:#fef9c3,stroke:#ca8a04,stroke-width:2px,color:#713f12
    classDef live fill:#dcfce7,stroke:#16a34a,stroke-width:1.5px,color:#14532d
    classDef out fill:#f3e8ff,stroke:#9333ea,stroke-width:1.5px,color:#3b0764
```

<<<<<<< HEAD
### How a Query Flows Through `VeriBioKG`
1. **Local Dataset Import, SSD Speed:** Import raw `PKG25S4` TSVs or pre-built partitions directly from disk (`VeriBioKGEngine.from_local(...)`)—with optional Hugging Face Hub sync—staging only active slices into a SHA-256-verified local SSD cache.
2. **Rust Multi-Hop Paper Tracking:** Instead of passing `True`/`False` across hops, the Rust kernel builds exact algebraic evidence chains—keeping supporting (`P+`) and opposing (`P-`) papers separate while filtering retracted papers or future dates in $O(1)$ time.
3. **Live NIH Updates Only When Needed:** If a query hits a gap, outdated papers, or an unresolved preclinical tie, `VeriBioKG` queries **PubTator 3.0**, **LitVar 2.0**, **PubMed**, and **ClinicalTrials.gov v2**, validates the new facts, and saves them to an append-only log so repeat queries finish in **`< 0.15 ms` with zero network calls**.
4. **4-Way Scientific Conflict Separation (`0.0%` Order Bias):** Rather than guessing a noisy consensus, `VeriBioKG` separates context differences (**Apparent Conflict**, e.g., works in mice vs. fails in human cells) from genuine head-to-head disagreements (**Substantive Conflict**, weighing Phase II/III trials over preprints while preserving opposing PMIDs under `limitations`).
=======
### Step by Step

1. **Fast Local Loading:** Load PubMed datasets directly from your computer (`VeriBioKGEngine.from_local(...)`), or optionally sync them from Hugging Face. Only the parts needed for your question are loaded so searches stay fast.
2. **Tracks Every Paper:** Instead of giving a simple yes or no, VeriBioKG traces the exact chain of papers behind each answer. It keeps supporting and opposing studies separate and skips retracted or future-dated papers.
3. **Live NIH Updates When Needed:** If local data is missing, outdated, or unclear, VeriBioKG checks public NIH databases (such as PubMed and ClinicalTrials.gov) for fresh evidence. New findings are checked and saved locally so repeat searches run offline with no internet calls.
4. **Clear Conflict Handling:** Rather than blending conflicting papers into one guess, VeriBioKG separates studies done in different settings (like mice vs. human cells) from direct disagreements. When studies directly disagree, it gives more weight to clinical trials than early preprints while still showing the opposing papers.
>>>>>>> eaa32ccc999e831f835c8dce41399fffbc8987dd

---

## Installation

Requires **Python 3.10+**, [`uv`](https://docs.astral.sh/uv/), and **Rust** (`cargo`).

### Linux / macOS
```bash
git clone https://github.com/ADOREMOS003/VeriBioKG.git
cd VeriBioKG

make install
make check
```

### Windows (PowerShell)
```powershell
git clone https://github.com/ADOREMOS003/VeriBioKG.git
cd VeriBioKG

.\scripts\dev.ps1 install
.\scripts\dev.ps1 check
```

<<<<<<< HEAD
*(Optional)* Copy `.env.example` to `.env` to configure `NCBI_API_KEY` (raises live NCBI rate limit from `3 req/s` to `10 req/s`), `HF_TOKEN`, and `VERIBIOKG_HF_REPO`.
=======
*(Optional)* Copy `.env.example` to `.env` if you want to add an NCBI API key (for faster live lookups) or Hugging Face credentials (`HF_TOKEN`, `VERIBIOKG_HF_REPO`).
>>>>>>> eaa32ccc999e831f835c8dce41399fffbc8987dd

---

## Python Quickstart

Try VeriBioKG right away with the included sample dataset ([`data/sample_pkg25s4/`](data/sample_pkg25s4)):

```python
from veribiokg import VeriBioKGEngine

engine = VeriBioKGEngine.from_local("data/sample_pkg25s4", num_partitions=4)
try:
    # 1. Trace a 3-step link: rs113488022 -> BRAF -> Dabrafenib -> NCT06123456
    res = engine.query_k_hop_provenance(["rs113488022"], hops=3, target_entity="NCT06123456")
    print(res.target_conflict_report)

    # 2. Check for conflicting results across species (Mouse vs. Human)
    apparent = engine.query_k_hop_provenance(["IL6_Blockade"], hops=1, target_entity="Mucosal_Healing")
    print(apparent.target_conflict_report["state"])  # -> APPARENT_CONFLICT
finally:
    engine.close()
```

You can also run the built-in examples, tests, and notebook:
```bash
<<<<<<< HEAD
make demo        # or .\scripts\dev.ps1 demo on Windows
make benchmark   # Track A (50x permutation flip audit) + Track B (open-world latency)
make jupyterlab  # Open notebooks/01_veribiokg_walkthrough.ipynb
=======
make demo        # Run the example scripts (Windows: .\scripts\dev.ps1 demo)
make benchmark   # Run accuracy and speed tests
make jupyterlab  # Open the interactive walkthrough notebook
>>>>>>> eaa32ccc999e831f835c8dce41399fffbc8987dd
```

---

<<<<<<< HEAD
## Turnkey CLI (`veribiokg`)

```bash
# Import local PKG25S4 Table C TSVs out-of-core into 64 degree-balanced local shards
veribiokg ingest --raw-dir data/raw_pkg25s4 --out-dir data/partitions/pkg25s4 --partitions 64

# Query directly from local shards or TSVs with O(1) temporal cutoff, beam pruning & MCP read-through
veribiokg query --local-dir data/partitions/pkg25s4 --seed rs113488022 --target NCT06123456 --hops 3 --cutoff 202508 --beam-width 2000 --read-through

# Expose all 4 FastMCP tools (PubTator 3.0, LitVar 2.0, PubMed, ClinicalTrials.gov v2)
=======
## Command-Line Usage

```bash
# Prepare local PubMed files for fast searching
veribiokg ingest --raw-dir data/raw_pkg25s4 --out-dir data/partitions/pkg25s4 --partitions 64

# Search across 3 steps with an Aug 2025 date limit and live NIH lookup
veribiokg query --local-dir data/partitions/pkg25s4 --seed rs113488022 --target NCT06123456 --hops 3 --cutoff 202508 --beam-width 2000 --read-through

# Start the local tool server for AI assistants
>>>>>>> eaa32ccc999e831f835c8dce41399fffbc8987dd
veribiokg mcp-serve --local-dir data/partitions/pkg25s4 --transport stdio
```

---

## Repository Structure

```text
VeriBioKG/
<<<<<<< HEAD
├── .agent/skills/leakage-audit/  # Checks for data leakage and order bias
├── .github/workflows/ci.yml      # Automated tests for Ubuntu and Windows
├── benchmarks/                   # Conflict-handling and live-query benchmarks
├── veribiokg/                     # Main Python package and CLI
├── crates/logos_semiring/        # High-speed Rust graph engine
=======
├── .agent/skills/leakage-audit/  # Checks that tests stay fair and consistent
├── .github/workflows/ci.yml      # Automated tests on Linux and Windows
├── benchmarks/                   # Accuracy and speed tests
├── veribiokg/                    # Main Python library and command-line tool
├── crates/logos_semiring/        # Fast Rust search engine
>>>>>>> eaa32ccc999e831f835c8dce41399fffbc8987dd
├── data/
│   ├── sample_pkg25s4/           # Small sample dataset included in this repo
│   ├── raw_pkg25s4/              # Folder for full raw PubMed files
│   └── partitions/               # Processed data files saved locally
├── logoskg_prov/                 # Supports older import names
├── notebooks/                    # Step-by-step Jupyter notebooks
├── scripts/                      # Setup and helper scripts
├── src/                          # Core search, storage, data loading, and conflict logic
├── tests/                        # Automated test suite
└── tutorials/examples/           # Ready-to-run Python examples
```

---

## Test Results

| What Is Tested | Test File | Result |
| --- | --- | --- |
<<<<<<< HEAD
| **Match with LogosKG** | [tests/test_logos_parity.py](https://github.com/ADOREMOS003/VeriBioKG/blob/main/tests/test_logos_parity.py) | 100% agreement with reference backends (`Jaccard = 1.00`) |
| **Evidence Math Consistency** | [crates/logos_semiring/src/lib.rs](https://github.com/ADOREMOS003/VeriBioKG/blob/main/crates/logos_semiring/src/lib.rs), [tests/test_semiring_laws.py](https://github.com/ADOREMOS003/VeriBioKG/blob/main/tests/test_semiring_laws.py) | Exact match across all 4 evaluation rules (error `< 1e-12`) |
| **Order Independence** | [benchmarks/track_a_conflict_pack.py](https://github.com/ADOREMOS003/VeriBioKG/blob/main/benchmarks/track_a_conflict_pack.py) | 0% result changes across 50 shuffled runs (0/196), `Macro-F1 = 1.00` |
| **Repeat Query Speed** | [benchmarks/track_b_open_world.py](https://github.com/ADOREMOS003/VeriBioKG/blob/main/benchmarks/track_b_open_world.py) | Under 0.15 ms for cached 3-hop queries, 0 network calls |
=======
| **Matches LogosKG** | [tests/test_logos_parity.py](https://github.com/ADOREMOS003/VeriBioKG/blob/main/tests/test_logos_parity.py) | 100% identical results |
| **Math Accuracy** | [crates/logos_semiring/src/lib.rs](https://github.com/ADOREMOS003/VeriBioKG/blob/main/crates/logos_semiring/src/lib.rs), [tests/test_semiring_laws.py](https://github.com/ADOREMOS003/VeriBioKG/blob/main/tests/test_semiring_laws.py) | Verified exact across all core checks |
| **Consistent Order** | [benchmarks/track_a_conflict_pack.py](https://github.com/ADOREMOS003/VeriBioKG/blob/main/benchmarks/track_a_conflict_pack.py) | 0 changed answers across 50 shuffled runs (100% accuracy) |
| **Repeat Query Speed** | [benchmarks/track_b_open_world.py](https://github.com/ADOREMOS003/VeriBioKG/blob/main/benchmarks/track_b_open_world.py) | `< 0.15 ms` median on cached 3-step queries, 0 internet calls *(measured on `<dataset / edge count>`, `<CPU>`, warm local cache; reproduce via `make benchmark`)* |
>>>>>>> eaa32ccc999e831f835c8dce41399fffbc8987dd

---

<<<<<<< HEAD
- **Core Code** (`crates/logos_semiring/`, `veribiokg/`, `src/conflict_eval/`, `src/engine/`, `src/storage/`, `src/pkg_loader/`, `src/mcp_gateway/`): Open-sourced under the [MIT License](https://github.com/ADOREMOS003/VeriBioKG/blob/main/LICENSE).
- **Adapted LogosKG Code** (`src/logos_ref/`): Adapted from [LARK-NLP-Lab/LogosKG](https://github.com/LARK-NLP-Lab/LogosKG) (Cheng et al., ACL 2026) under **CC BY-NC 4.0** (academic and non-commercial research).
- See [LICENSE_INFO.md](https://github.com/ADOREMOS003/VeriBioKG/blob/main/LICENSE_INFO.md) for the full module and dataset license breakdown.
=======
## License
>>>>>>> eaa32ccc999e831f835c8dce41399fffbc8987dd

- **Core Code** (`crates/logos_semiring/`, `veribiokg/`, `src/conflict_eval/`, `src/engine/`, `src/storage/`, `src/pkg_loader/`, `src/mcp_gateway/`): [MIT License](https://github.com/ADOREMOS003/VeriBioKG/blob/main/LICENSE).
- **Adapted LogosKG Code** (`src/logos_ref/`): Adapted from [LARK-NLP-Lab/LogosKG](https://github.com/LARK-NLP-Lab/LogosKG) (Cheng et al., ACL 2026) under **CC BY-NC 4.0** (academic and non-commercial use).
- See [LICENSE_INFO.md](https://github.com/ADOREMOS003/VeriBioKG/blob/main/LICENSE_INFO.md) for full details.

<<<<<<< HEAD
If you use VeriBioKG in your research, please cite it using GitHub's **Cite this repository** button ([CITATION.cff](https://github.com/ADOREMOS003/VeriBioKG/blob/main/CITATION.cff)):
=======
---

## Citation

If you use VeriBioKG in your work, please cite it using GitHub's **Cite this repository** button ([CITATION.cff](https://github.com/ADOREMOS003/VeriBioKG/blob/main/CITATION.cff)):
>>>>>>> eaa32ccc999e831f835c8dce41399fffbc8987dd

```bibtex
@software{adoremos_veribiokg_2026,
  title   = {VeriBioKG: Signed How-Provenance Polynomial Semiring Biomedical Knowledge Graph Engine},
  author  = {Adoremos, I.},
  year    = {2026},
  url     = {https://github.com/ADOREMOS003/VeriBioKG},
  version = {0.1.0}
}
```
```

---

### 2. Updated Python Docstrings

**`veribiokg/__init__.py`**
```python
"""
VeriBioKG: Biomedical Knowledge Graph with Paper-Level Evidence Tracking.

Public Python package (`veribiokg`) providing:
  - Query Engine & Caching (`VeriBioKGEngine`, `LogosKGProvEngine`, `QueryProvenanceResult`, `FrontierMissReason`)
  - Evidence Tracking (`HowPolynomial`, `SignedHowElement`, `ScopeSignature`, `ProvVar`)
  - Conflict Handling (`ConflictState`, `separate_and_classify_conflict`, `compute_macro_f1`)
  - Local & Cloud Storage (`TieredGDriveStorageManager`, `MountedDriveBackend`, `GDriveAPIBackend`, `MockDriveBackend`)
  - PubMed Data Loader (`PKG25S4PartitionBuilder`, `PKGTripleRecord`, `PKGEntityType`, `stream_pkg25s4_table_c_dir`)
  - Live APIs & MCP Server (`BiomedicalAPIClient`, `QuarantineGate`, `create_biomedical_mcp_server`)
  - Rust Graph Engine (`logos_semiring`)
"""
```

**`tutorials/examples/01_quickstart_provenance.py`**
```python
"""
Tutorial 01: Quickstart (`tutorials/examples/01_quickstart_provenance.py`)

Shows how to use `veribiokg` with the included sample dataset (`data/sample_pkg25s4/`):
  1. Load the sample files with `VeriBioKGEngine.from_tsv_dir`.
  2. Run a 2-step query (`rs113488022 -> BRAF -> Dabrafenib`) to see supporting and opposing papers.
  3. Run a 3-step query (`rs113488022 -> BRAF -> Dabrafenib -> NCT06123456`) to check for conflicting evidence.
"""
```

**`tutorials/examples/02_conflict_and_temporal_audit.py`**
```python
"""
Tutorial 02: Date Cutoffs & Conflicting Studies
(`tutorials/examples/02_conflict_and_temporal_audit.py`)

Shows how VeriBioKG filters by date and handles disagreements between studies:
  1. Set a date cutoff (August 2025) to hide newer trials like NCT06123456 (September 2026).
  2. Separate results from different contexts (Mouse vs. Human) as `APPARENT_CONFLICT`.
  3. Handle direct disagreements in human heart cells as `SUBSTANTIVE_CONFLICT`,
     prioritizing Phase III trials over preprints while listing opposing papers under `limitations`.
"""
```


