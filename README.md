# BioLogos

<p align="center">
  <strong>A Traceable Biomedical Knowledge Graph Engine for Finding and Resolving Conflicting Evidence</strong><br/>
  <em>Paper-Level Evidence Tracking &middot; PubMed Knowledge Graph 2.1 &middot; Fast Local Storage &middot; Live NIH Updates</em>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT%20(Core)%20%2F%20CC--BY--NC--4.0%20(LogosKG%20Ref)-blue.svg" alt="License"/></a>
  <img src="https://img.shields.io/badge/Python-3.10%2B-blue.svg" alt="Python 3.10+"/>
  <img src="https://img.shields.io/badge/Rust-PyO3%200.22-orange.svg" alt="Rust PyO3"/>
  <img src="https://img.shields.io/badge/Order%20Bias-0.0%25%20(50x%20Shuffles)-brightgreen.svg" alt="0.0% Flip Rate"/>
  <img src="https://img.shields.io/badge/Cached%20Query-%3C%200.15%20ms-purple.svg" alt="Latency"/>
</p>

---

Standard knowledge graphs only show *whether* two biomedical concepts are connected, losing track of which papers support or contradict the link. Standard LLM search tools (RAG) paste abstracts into a prompt—often changing their answer if papers are reordered, or blending a mouse study with a human clinical trial.

**BioLogos** solves both problems. Powered by a fast Rust graph engine (building on [LogosKG](https://github.com/LARK-NLP-Lab/LogosKG), [ProvSQL](https://github.com/PierreSenellart/provsql), and [PERAG](https://github.com/ZubariaForthAcc/PERAGv1)), it tracks **supporting** and **opposing** papers separately across multi-step pathways, records the biological context of each study (species, cell type, and trial phase), and fetches live NIH updates only when needed.

---

## Architecture Overview

```mermaid
flowchart TD
    Q(["Biomedical Query — e.g., BRAF V600E -> BRAF -> Dabrafenib -> Melanoma"]):::query

    subgraph S1["1. Local Data & SSD Cache"]
        LOC["Local Dataset Import (PubMed KG 2.1 Files / Optional Hugging Face Sync)"]:::storage
        NVME["Verified Local SSD Cache"]:::storage
        LOC -->|"Loads needed sections"| NVME
    end

    subgraph S2["2. Rust Multi-Step Evidence Engine"]
        MASK["Fast Filter (Skips Retracted & Future-Dated Papers)"]:::rust
        HOP["Multi-Step Search (Tracks Supporting & Opposing Papers)"]:::rust
        NVME --> MASK --> HOP
    end

    subgraph S3["3. Live NIH Updates (Only When Needed)"]
        CHECK{"Missing, Outdated, or Tied Evidence?"}:::decision
        NIH["Live NIH APIs (PubMed, PubTator 3, LitVar 2, ClinicalTrials.gov)"]:::live
        GATE["Validation Gate (Checks New Facts & Saves Locally)"]:::live
    end

    subgraph S4["4. Conflict Handling"]
        OUT1["INSUFFICIENT EVIDENCE — No valid paper chain found"]:::out
        OUT2["COMPATIBLE — Studies agree"]:::out
        OUT3["APPARENT CONFLICT — Different contexts (e.g., Mouse vs. Human)"]:::out
        OUT4["SUBSTANTIVE CONFLICT — Direct clash (prioritizes Phase III trials over preprints)"]:::out
    end

    Q --> MASK
    HOP --> CHECK
    CHECK -->|"No — Cached Hit (< 0.15 ms, 0 API calls)"| S4
    CHECK -->|"Yes — Fetch Fresh Data"| NIH
    NIH --> GATE
    GATE -->|"Adds new evidence"| HOP
    GATE -.->|"Saves locally"| LOC

    classDef query fill:#eef2ff,stroke:#4f46e5,stroke-width:2px,color:#1e1b4b
    classDef storage fill:#e0f2fe,stroke:#0284c7,stroke-width:1.5px,color:#0c4a6e
    classDef rust fill:#ffedd5,stroke:#ea580c,stroke-width:2px,color:#7c2d12
    classDef decision fill:#fef9c3,stroke:#ca8a04,stroke-width:2px,color:#713f12
    classDef live fill:#dcfce7,stroke:#16a34a,stroke-width:1.5px,color:#14532d
    classDef out fill:#f3e8ff,stroke:#9333ea,stroke-width:1.5px,color:#3b0764
```

### How a Query Flows Through BioLogos

1. **Fast Local Loading:** Import PubMed knowledge graph files or pre-built shards directly from disk (`BioLogosEngine.from_local(...)`), with optional Hugging Face Hub sync. Only the sections needed for your query are loaded and verified in a local SSD cache.
2. **Paper-Level Evidence Tracking:** Instead of returning a simple yes or no, the Rust engine traces the chain of papers behind each answer. It keeps supporting and opposing studies separate while automatically filtering out retracted or future-dated papers.
3. **Live NIH Updates Only When Needed:** If local data is missing, outdated, or inconclusive, BioLogos checks public NIH databases (PubTator 3.0, LitVar 2.0, PubMed, and ClinicalTrials.gov) for fresh evidence. Verified updates are saved locally so repeat queries finish in under 0.15 ms with zero network calls.
4. **Clear Conflict Handling:** Rather than guessing a single consensus, BioLogos separates context differences (**Apparent Conflict**, such as mice vs. human cells) from direct scientific disagreements (**Substantive Conflict**, prioritizing Phase II/III trials over preprints while still listing opposing papers under `limitations`).

---

## Quick Installation

Requires **Python 3.10+** (`3.12` pinned in [`.python-version`](.python-version)), [`uv`](https://docs.astral.sh/uv/), and **Rust** (`cargo` / `rustc`).

### Linux / macOS
```bash
git clone https://github.com/ADOREMOS003/BioLogos.git
cd BioLogos

make install
make check
```

### Windows (PowerShell)
```powershell
git clone https://github.com/ADOREMOS003/BioLogos.git
cd BioLogos

.\scripts\dev.ps1 install
.\scripts\dev.ps1 check
```

*(Optional)* Copy `.env.example` to `.env` to set `NCBI_API_KEY` (increases the live NCBI rate limit from 3 to 10 requests/sec), `HF_TOKEN`, and `BIOLOGOS_HF_REPO`.

---

## Python Quickstart

Try BioLogos right away using the included sample dataset ([`data/sample_pkg25s4/`](data/sample_pkg25s4)):

```python
from biologos import BioLogosEngine

engine = BioLogosEngine.from_local("data/sample_pkg25s4", num_partitions=4)
try:
    # 1. Multi-step query: rs113488022 -> BRAF -> Dabrafenib -> NCT06123456
    res = engine.query_k_hop_provenance(["rs113488022"], hops=3, target_entity="NCT06123456")
    print(res.target_conflict_report)

    # 2. Check for conflicting results across different species (Mouse vs. Human)
    apparent = engine.query_k_hop_provenance(["IL6_Blockade"], hops=1, target_entity="Mucosal_Healing")
    print(apparent.target_conflict_report["state"])  # -> APPARENT_CONFLICT
finally:
    engine.close()
```

Or run the built-in tutorials, benchmarks, and notebook walkthrough:
```bash
make demo        # Run the example tutorials (Windows: .\scripts\dev.ps1 demo)
make benchmark   # Run conflict and speed benchmarks
make jupyterlab  # Open notebooks/01_biologos_walkthrough.ipynb
```

---

## Command-Line Interface

```bash
# Build 64 local graph shards from raw PubMed dataset files
biologos ingest --raw-dir data/raw_pkg25s4 --out-dir data/partitions/pkg25s4 --partitions 64

# Run a 3-step query with a date cutoff (Aug 2025) and live NIH updates
biologos query --local-dir data/partitions/pkg25s4 --seed rs113488022 --target NCT06123456 --hops 3 --cutoff 202508 --beam-width 2000 --read-through

# Start the MCP server with live NIH search tools (PubTator, LitVar, PubMed, ClinicalTrials.gov)
biologos mcp-serve --local-dir data/partitions/pkg25s4 --transport stdio
```

---

## Repository Structure

```text
BioLogos/
├── .agent/skills/leakage-audit/  # Checks for data leakage and order bias
├── .github/workflows/ci.yml      # Automated tests for Ubuntu and Windows
├── benchmarks/                   # Conflict-handling and live-query benchmarks
├── biologos/                     # Main Python package and CLI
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

---

## Verified Guarantees

| What Is Tested | Test File | Result |
| --- | --- | --- |
| **Match with LogosKG** | [tests/test_logos_parity.py](https://github.com/ADOREMOS003/BioLogos/blob/main/tests/test_logos_parity.py) | 100% agreement with reference backends (`Jaccard = 1.00`) |
| **Evidence Math Consistency** | [crates/logos_semiring/src/lib.rs](https://github.com/ADOREMOS003/BioLogos/blob/main/crates/logos_semiring/src/lib.rs), [tests/test_semiring_laws.py](https://github.com/ADOREMOS003/BioLogos/blob/main/tests/test_semiring_laws.py) | Exact match across all 4 evaluation rules (error `< 1e-12`) |
| **Order Independence** | [benchmarks/track_a_conflict_pack.py](https://github.com/ADOREMOS003/BioLogos/blob/main/benchmarks/track_a_conflict_pack.py) | 0% result changes across 50 shuffled runs (0/196), `Macro-F1 = 1.00` |
| **Repeat Query Speed** | [benchmarks/track_b_open_world.py](https://github.com/ADOREMOS003/BioLogos/blob/main/benchmarks/track_b_open_world.py) | Under 0.15 ms for cached 3-hop queries, 0 network calls |

---

## Licensing & Attribution

- **Core Code** (`crates/logos_semiring/`, `biologos/`, `src/conflict_eval/`, `src/engine/`, `src/storage/`, `src/pkg_loader/`, `src/mcp_gateway/`): Open-sourced under the [MIT License](https://github.com/ADOREMOS003/BioLogos/blob/main/LICENSE).
- **Adapted LogosKG Code** (`src/logos_ref/`): Adapted from [LARK-NLP-Lab/LogosKG](https://github.com/LARK-NLP-Lab/LogosKG) (Cheng et al., ACL 2026) under **CC BY-NC 4.0** (academic and non-commercial research).
- See [LICENSE_INFO.md](https://github.com/ADOREMOS003/BioLogos/blob/main/LICENSE_INFO.md) for the full module and dataset license breakdown.

---

## Citation

If you use BioLogos in your research, please cite it using GitHub's **Cite this repository** button ([CITATION.cff](https://github.com/ADOREMOS003/BioLogos/blob/main/CITATION.cff)):

```bibtex
@software{adoremos_biologos_2026,
  title   = {BioLogos: Signed How-Provenance Polynomial Semiring Biomedical Knowledge Graph Engine},
  author  = {Adoremos, I.},
  year    = {2026},
  url     = {https://github.com/ADOREMOS003/BioLogos},
  version = {0.1.0}
}
```
