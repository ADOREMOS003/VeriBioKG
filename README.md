# BioLogos

<p align="center">
  <strong>A Biomedical Knowledge Graph for Finding and Resolving Conflicting Research</strong><br/>
  <em>Paper-Level Citations &middot; PubMed Data &middot; Fast Local Search &middot; Live Updates</em>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT%20%2F%20CC--BY--NC--4.0-blue.svg" alt="License"/></a>
  <img src="https://img.shields.io/badge/Python-3.10%2B-blue.svg" alt="Python 3.10+"/>
  <img src="https://img.shields.io/badge/Built%20With-Rust-orange.svg" alt="Rust"/>
  <img src="https://img.shields.io/badge/Order%20Consistency-100%25-brightgreen.svg" alt="Order Consistency"/>
  <img src="https://img.shields.io/badge/Repeat%20Query-%3C%200.15%20ms-purple.svg" alt="Speed"/>
</p>

---

Most biomedical knowledge graphs only tell you *if* two concepts are connected, losing track of which papers agree or disagree. Standard AI search tools paste abstracts into a prompt—often changing their answer when papers are reordered, or mixing mouse studies together with human clinical trials.

**BioLogos** solves both problems. Built in Rust (extending [LogosKG](https://github.com/LARK-NLP-Lab/LogosKG), [ProvSQL](https://github.com/PierreSenellart/provsql), and [PERAG](https://github.com/ZubariaForthAcc/PERAGv1)), it tracks **supporting** and **opposing** papers separately across multi-step links, notes the study context (such as species, cell type, and trial stage), and pulls live updates when needed from PubMed.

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
    CHECK -->|"No — Already Saved (< 0.15 ms, Offline)"| S4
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

### Step by Step

1. **Fast Local Loading:** Load PubMed datasets directly from your computer (`BioLogosEngine.from_local(...)`), or optionally sync them from Hugging Face. Only the parts needed for your question are loaded so searches stay fast.
2. **Tracks Every Paper:** Instead of giving a simple yes or no, BioLogos traces the exact chain of papers behind each answer. It keeps supporting and opposing studies separate and skips retracted or future-dated papers.
3. **Live NIH Updates When Needed:** If local data is missing, outdated, or unclear, BioLogos checks public NIH databases (such as PubMed and ClinicalTrials.gov) for fresh evidence. New findings are checked and saved locally so repeat searches run in under 0.15 ms offline.
4. **Clear Conflict Handling:** Rather than blending conflicting papers into one guess, BioLogos separates studies done in different settings (like mice vs. human cells) from direct disagreements. When studies directly disagree, it gives more weight to clinical trials than early preprints while still showing the opposing papers.

---

## Installation

Requires **Python 3.10+**, [`uv`](https://docs.astral.sh/uv/), and **Rust** (`cargo`).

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

*(Optional)* Copy `.env.example` to `.env` if you want to add an NCBI API key (for faster live lookups) or Hugging Face credentials.

---

## Python Quickstart

Try BioLogos right away with the included sample dataset ([`data/sample_pkg25s4/`](data/sample_pkg25s4)):

```python
from biologos import BioLogosEngine

engine = BioLogosEngine.from_local("data/sample_pkg25s4", num_partitions=4)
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
make demo        # Run the example scripts (Windows: .\scripts\dev.ps1 demo)
make benchmark   # Run accuracy and speed tests
make jupyterlab  # Open the interactive walkthrough notebook
```

---

## Command-Line Usage

```bash
# Prepare local PubMed files for fast searching
biologos ingest --raw-dir data/raw_pkg25s4 --out-dir data/partitions/pkg25s4 --partitions 64

# Search across 3 steps with an Aug 2025 date limit and live NIH lookup
biologos query --local-dir data/partitions/pkg25s4 --seed rs113488022 --target NCT06123456 --hops 3 --cutoff 202508 --beam-width 2000 --read-through

# Start the local tool server for AI assistants
biologos mcp-serve --local-dir data/partitions/pkg25s4 --transport stdio
```

---

## Repository Structure

```text
BioLogos/
├── .agent/skills/leakage-audit/  # Checks that tests stay fair and consistent
├── .github/workflows/ci.yml      # Automated tests on Linux and Windows
├── benchmarks/                   # Accuracy and speed tests
├── biologos/                     # Main Python library and command-line tool
├── crates/logos_semiring/        # Fast Rust search engine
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
| **Matches LogosKG** | [tests/test_logos_parity.py](https://github.com/ADOREMOS003/BioLogos/blob/main/tests/test_logos_parity.py) | 100% identical results |
| **Math Accuracy** | [crates/logos_semiring/src/lib.rs](https://github.com/ADOREMOS003/BioLogos/blob/main/crates/logos_semiring/src/lib.rs), [tests/test_semiring_laws.py](https://github.com/ADOREMOS003/BioLogos/blob/main/tests/test_semiring_laws.py) | Verified exact across all core checks |
| **Consistent Order** | [benchmarks/track_a_conflict_pack.py](https://github.com/ADOREMOS003/BioLogos/blob/main/benchmarks/track_a_conflict_pack.py) | 0 changed answers across 50 shuffled runs (100% accuracy) |
| **Repeat Query Speed** | [benchmarks/track_b_open_world.py](https://github.com/ADOREMOS003/BioLogos/blob/main/benchmarks/track_b_open_world.py) | Under 0.15 ms offline with no internet calls |

---

## License

- **Core Code** (`crates/logos_semiring/`, `biologos/`, `src/conflict_eval/`, `src/engine/`, `src/storage/`, `src/pkg_loader/`, `src/mcp_gateway/`): [MIT License](https://github.com/ADOREMOS003/BioLogos/blob/main/LICENSE).
- **Adapted LogosKG Code** (`src/logos_ref/`): Adapted from [LARK-NLP-Lab/LogosKG](https://github.com/LARK-NLP-Lab/LogosKG) (Cheng et al., ACL 2026) under **CC BY-NC 4.0** (academic and non-commercial use).
- See [LICENSE_INFO.md](https://github.com/ADOREMOS003/BioLogos/blob/main/LICENSE_INFO.md) for full details.

---

## Citation

If you use BioLogos in your work, please cite it using GitHub's **Cite this repository** button ([CITATION.cff](https://github.com/ADOREMOS003/BioLogos/blob/main/CITATION.cff)):

```bibtex
@software{adoremos_biologos_2026,
  title   = {BioLogos: Signed How-Provenance Polynomial Semiring Biomedical Knowledge Graph Engine},
  author  = {Adoremos, I.},
  year    = {2026},
  url     = {https://github.com/ADOREMOS003/BioLogos},
  version = {0.1.0}
}
```
