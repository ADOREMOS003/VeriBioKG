# VeriBioKG

<p align="center">
  <strong>A Traceable Multi-Hop Reasoning Engine to Trace Contradictory Evidence in Large Biomedical Datasets and Libraries</strong><br/>
  <em>Exact Paper-Level Provenance &middot; PubMed Knowledge Graph 2.1 (<code>PKG25S4</code>) &middot; Local Dataset Import &amp; SSD Cache &middot; Live NIH Read-Through</em>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT%20(Core)%20%2F%20CC--BY--NC--4.0%20(LogosKG%20Ref)-blue.svg" alt="License"/></a>
  <img src="https://img.shields.io/badge/Python-3.10%2B-blue.svg" alt="Python 3.10+"/>
  <img src="https://img.shields.io/badge/Rust-PyO3%200.22-orange.svg" alt="Rust PyO3"/>
  <img src="https://img.shields.io/badge/Order%20Sensitivity-0.0%25%20(50x%20Shuffles)-brightgreen.svg" alt="0.0% Flip Rate"/>
  <img src="https://img.shields.io/badge/Warm%20Query%20Latency-%3C%200.15%20ms-purple.svg" alt="Latency"/>
</p>

---

Standard knowledge graphs tell you *whether* two biomedical concepts are connected, erasing which papers support vs. contradict the link. Standard LLM RAG pastes abstracts into a prompt—often flipping its answer when you shuffle document order, or averaging a mouse study together with a human Phase III clinical trial.

**`VeriBioKG`** solves both problems: its Rust sparse-matrix engine ([`LogosKG`](https://github.com/LARK-NLP-Lab/LogosKG) CSR layout + [`ProvSQL`](https://github.com/PierreSenellart/provsql)/[`PERAG`](https://github.com/ZubariaForthAcc/PERAGv1) How-provenance algebra) tracks **supporting (`P+`)** and **opposing (`P-`)** source papers across multi-hop pathways without letting them cancel out, tags every path with its biological context (species, cell type, clinical trial tier), and pulls live NIH updates on demand.

---

## Architecture Overview

```mermaid
flowchart TD
    Q(["Biomedical Query — e.g., BRAF V600E -> BRAF -> Dabrafenib -> Melanoma"]):::query

    subgraph S1["1. Local Dataset Import & SSD Cache"]
        LOC["Local Dataset Import (PubMed KG 2.1 TSVs / Built Shards / Optional HF Sync)"]:::storage
        NVME["Local SSD LRU Cache (SHA-256 Verified Shards)"]:::storage
        LOC -->|"Stages active slices on demand"| NVME
    end

    subgraph S2["2. Rust Multi-Hop Provenance Engine (PyO3)"]
        MASK["Instant Bitmask Filter (Hides Retracted Papers & Future Dates)"]:::rust
        HOP["Two-Stage Sparse Matrix Hop (Tracks Supporting P+ & Opposing P- Papers)"]:::rust
        NVME --> MASK --> HOP
    end

    subgraph S3["3. Smart Live NIH Read-Through (FastMCP)"]
        CHECK{"Missing, Outdated, or Tied Evidence?"}:::decision
        NIH["Live NIH & Clinical APIs (PubTator 3, LitVar 2, PubMed, ClinicalTrials.gov)"]:::live
        GATE["Quarantine Gate (Validates Entities & Appends to Delta Log)"]:::live
    end

    subgraph S4["4. Order-Invariant Scientific Conflict Adjudicator"]
        OUT1["INSUFFICIENT EVIDENCE — No valid causal chain found"]:::out
        OUT2["COMPATIBLE — All studies agree on direction"]:::out
        OUT3["APPARENT CONFLICT — Split by context (e.g., Mouse vs. Human)"]:::out
        OUT4["SUBSTANTIVE CONFLICT — Head-to-head clash (weighs Phase III trials over preprints)"]:::out
    end

    Q --> MASK
    HOP --> CHECK
    CHECK -->|"No — Warm Cache Hit (< 0.15 ms, 0 API calls)"| S4
    CHECK -->|"Yes — Cold Miss Only"| NIH
    NIH --> GATE
    GATE -->|"Updates live delta"| HOP
    GATE -.->|"Persists WAL locally"| LOC

    classDef query fill:#eef2ff,stroke:#4f46e5,stroke-width:2px,color:#1e1b4b
    classDef storage fill:#e0f2fe,stroke:#0284c7,stroke-width:1.5px,color:#0c4a6e
    classDef rust fill:#ffedd5,stroke:#ea580c,stroke-width:2px,color:#7c2d12
    classDef decision fill:#fef9c3,stroke:#ca8a04,stroke-width:2px,color:#713f12
    classDef live fill:#dcfce7,stroke:#16a34a,stroke-width:1.5px,color:#14532d
    classDef out fill:#f3e8ff,stroke:#9333ea,stroke-width:1.5px,color:#3b0764
```

### How a Query Flows Through `VeriBioKG`
1. **Local Dataset Import, SSD Speed:** Import raw `PKG25S4` TSVs or pre-built partitions directly from disk (`VeriBioKGEngine.from_local(...)`)—with optional Hugging Face Hub sync—staging only active slices into a SHA-256-verified local SSD cache.
2. **Rust Multi-Hop Paper Tracking:** Instead of passing `True`/`False` across hops, the Rust kernel builds exact algebraic evidence chains—keeping supporting (`P+`) and opposing (`P-`) papers separate while filtering retracted papers or future dates in $O(1)$ time.
3. **Live NIH Updates Only When Needed:** If a query hits a gap, outdated papers, or an unresolved preclinical tie, `VeriBioKG` queries **PubTator 3.0**, **LitVar 2.0**, **PubMed**, and **ClinicalTrials.gov v2**, validates the new facts, and saves them to an append-only log so repeat queries finish in **`< 0.15 ms` with zero network calls**.
4. **4-Way Scientific Conflict Separation (`0.0%` Order Bias):** Rather than guessing a noisy consensus, `VeriBioKG` separates context differences (**Apparent Conflict**, e.g., works in mice vs. fails in human cells) from genuine head-to-head disagreements (**Substantive Conflict**, weighing Phase II/III trials over preprints while preserving opposing PMIDs under `limitations`).

---

## Quick Installation

Requires **Python 3.10+** (`3.12` pinned in [`.python-version`](.python-version)), [`uv`](https://docs.astral.sh/uv/), and the **Rust toolchain** (`cargo` / `rustc`).

### Option 1: Linux / macOS (`Makefile` + `uv`, `PROTON`-style)
```bash
git clone https://github.com/ADOREMOS003/VeriBioKG.git
cd VeriBioKG

make install
make check
```

### Option 2: Windows PowerShell (`scripts/dev.ps1`)
```powershell
git clone https://github.com/ADOREMOS003/VeriBioKG.git
cd VeriBioKG

.\scripts\dev.ps1 install
.\scripts\dev.ps1 check
```

*(Optional)* Copy `.env.example` to `.env` to configure `NCBI_API_KEY` (raises live NCBI rate limit from `3 req/s` to `10 req/s`), `HF_TOKEN`, and `VERIBIOKG_HF_REPO`.

---

## 5-Line Python SDK Quickstart (`Biomni`-style)

Run directly on the included [`data/sample_pkg25s4/`](data/sample_pkg25s4) mini `PKG25S4` dataset:

```python
from veribiokg import VeriBioKGEngine

engine = VeriBioKGEngine.from_local("data/sample_pkg25s4", num_partitions=4)
try:
    # 1. Multi-hop translational chain: rs113488022 -> BRAF -> Dabrafenib -> NCT06123456
    res = engine.query_k_hop_provenance(["rs113488022"], hops=3, target_entity="NCT06123456")
    print(res.target_conflict_report)

    # 2. Non-reductive conflict separation across species (Mouse vs Human) or shared scope
    apparent = engine.query_k_hop_provenance(["IL6_Blockade"], hops=1, target_entity="Mucosal_Healing")
    print(apparent.target_conflict_report["state"])  # -> APPARENT_CONFLICT
finally:
    engine.close()
```

Or run the turnkey tutorials and notebooks:
```bash
make demo        # or .\scripts\dev.ps1 demo on Windows
make benchmark   # Track A (50x permutation flip audit) + Track B (open-world latency)
make jupyterlab  # Open notebooks/01_veribiokg_walkthrough.ipynb
```

---

## Turnkey CLI (`veribiokg`)

```bash
# Import local PKG25S4 Table C TSVs out-of-core into 64 degree-balanced local shards
veribiokg ingest --raw-dir data/raw_pkg25s4 --out-dir data/partitions/pkg25s4 --partitions 64

# Query directly from local shards or TSVs with O(1) temporal cutoff, beam pruning & MCP read-through
veribiokg query --local-dir data/partitions/pkg25s4 --seed rs113488022 --target NCT06123456 --hops 3 --cutoff 202508 --beam-width 2000 --read-through

# Expose all 4 FastMCP tools (PubTator 3.0, LitVar 2.0, PubMed, ClinicalTrials.gov v2)
veribiokg mcp-serve --local-dir data/partitions/pkg25s4 --transport stdio
```

---

### Repository Structure

```text
VeriBioKG/
├── .agent/skills/leakage-audit/  # Checks for data leakage and order bias
├── .github/workflows/ci.yml      # Automated tests for Ubuntu and Windows
├── benchmarks/                   # Conflict-handling and live-query benchmarks
├── veribiokg/                     # Main Python package and CLI
├── crates/logos_semiring/        # High-speed Rust graph engine
├── data/
│   ├── sample_pkg25s4/           # Ready-to-run sample dataset
│   ├── raw_pkg25s4/              # Full raw PubMed data files (gitignored)
│   └── partitions/               # Local graph shards (gitignored)
├── logoskg_prov/                 # Compatibility wrapper for older imports
├── notebooks/                    # Interactive Jupyter notebook walkthroughs
├── scripts/                      # Setup and helper scripts
├── src/                          # Core engine, storage, data loaders, conflict logic, and MCP tools
├── tests/                        # Unit, accuracy, leakage, and scale tests
└── tutorials/examples/           # Python quickstarts and MCP server examples
```

### Verified Guarantees

| What Is Tested | Test File | Result |
| --- | --- | --- |
| **Match with LogosKG** | [tests/test_logos_parity.py](https://github.com/ADOREMOS003/VeriBioKG/blob/main/tests/test_logos_parity.py) | 100% agreement with reference backends (`Jaccard = 1.00`) |
| **Evidence Math Consistency** | [crates/logos_semiring/src/lib.rs](https://github.com/ADOREMOS003/VeriBioKG/blob/main/crates/logos_semiring/src/lib.rs), [tests/test_semiring_laws.py](https://github.com/ADOREMOS003/VeriBioKG/blob/main/tests/test_semiring_laws.py) | Exact match across all 4 evaluation rules (error `< 1e-12`) |
| **Order Independence** | [benchmarks/track_a_conflict_pack.py](https://github.com/ADOREMOS003/VeriBioKG/blob/main/benchmarks/track_a_conflict_pack.py) | 0% result changes across 50 shuffled runs (0/196), `Macro-F1 = 1.00` |
| **Repeat Query Speed** | [benchmarks/track_b_open_world.py](https://github.com/ADOREMOS003/VeriBioKG/blob/main/benchmarks/track_b_open_world.py) | Under 0.15 ms for cached 3-hop queries, 0 network calls |

### Licensing & Attribution

- **Core Code** (`crates/logos_semiring/`, `veribiokg/`, `src/conflict_eval/`, `src/engine/`, `src/storage/`, `src/pkg_loader/`, `src/mcp_gateway/`): Open-sourced under the [MIT License](https://github.com/ADOREMOS003/VeriBioKG/blob/main/LICENSE).
- **Adapted LogosKG Code** (`src/logos_ref/`): Adapted from [LARK-NLP-Lab/LogosKG](https://github.com/LARK-NLP-Lab/LogosKG) (Cheng et al., ACL 2026) under **CC BY-NC 4.0** (academic and non-commercial research).
- See [LICENSE_INFO.md](https://github.com/ADOREMOS003/VeriBioKG/blob/main/LICENSE_INFO.md) for the full module and dataset license breakdown.

### Citation

If you use VeriBioKG in your research, please cite it using GitHub's **Cite this repository** button ([CITATION.cff](https://github.com/ADOREMOS003/VeriBioKG/blob/main/CITATION.cff)):

```bibtex
@software{adoremos_veribiokg_2026,
  title   = {VeriBioKG: Signed How-Provenance Polynomial Semiring Biomedical Knowledge Graph Engine},
  author  = {Adoremos, I.},
  year    = {2026},
  url     = {https://github.com/ADOREMOS003/VeriBioKG},
  version = {0.1.0}
}
```
