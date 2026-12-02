# BioLogos

<p align="center">
  <strong>Signed How-Provenance Polynomial Semiring Biomedical Knowledge Graph Engine</strong><br/>
  <em>Rust (PyO3) CSR Hop Kernel &middot; PubMed Knowledge Graph 2.1 (<code>PKG25S4</code>) &middot; Google Drive Tiered Cache &middot; FastMCP Read-Through &middot; 4-State Biomedical Conflict Separation</em>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT%20(Core)%20%2F%20CC--BY--NC--4.0%20(LogosKG%20Ref)-blue.svg" alt="License"/></a>
  <img src="https://img.shields.io/badge/Python-3.10%2B-blue.svg" alt="Python 3.10+"/>
  <img src="https://img.shields.io/badge/Rust-PyO3%200.22-orange.svg" alt="Rust PyO3"/>
  <img src="https://img.shields.io/badge/Semiring-N%5BX%5D%5E2%20Signed%20How--Provenance-purple.svg" alt="Semiring"/>
  <img src="https://img.shields.io/badge/Flip%20Rate-0.0%25%20(50x%20Permutations)-brightgreen.svg" alt="0.0% Flip Rate"/>
</p>

---

**`BioLogos`** generalizes [`LARK-NLP-Lab/LogosKG`](https://github.com/LARK-NLP-Lab/LogosKG)'s two-stage Compressed Sparse Row (CSR) hop kernel ($H_{k+1} = H_k @ M_{\text{sub}} @ M_{\text{obj}}$) from Boolean/float reachability to the canonical **Dual Signed How-Provenance Polynomial Semiring** $(\mathbb{N}[X]^+, \mathbb{N}[X]^-)$ aligned with [`ProvSQL`](https://github.com/PierreSenellart/provsql) (`src/semiring/How.h`) and [`PERAG`](https://github.com/ZubariaForthAcc/PERAGv1).

Instead of flattening conflicting biomedical findings into a single score or prompt-order-biased LLM summary, every entity frontier retains exact non-canceling $(\mathcal{P}^+, \mathcal{P}^-)$ witness polynomials tagged by biological `ScopeSignature` `(tax_id, cell_type_id, assay_tier)`—enabling sub-millisecond multi-hop provenance queries and deterministic 4-state conflict separation.

---

## Architecture Overview

```mermaid
flowchart LR
    subgraph Storage["Tiered Storage (Google Drive + Local NVMe LRU)"]
        DRV["Google Drive (LogosKG_Prov/)<br/>g_base_partitions/ &middot; g_delta_wal/ &middot; passage_store/"]
        NVME["Local NVMe LRU Cache (~/.cache/logoskg_prov/)<br/>SHA-256 Verified &middot; mmap CSR + Arrow"]
        DRV -->|Stage + SHA-256 Verify| NVME
    end

    subgraph Kernel["Rust PyO3 Columnar Kernel (crates/logos_semiring)"]
        COL["ColumnarProvGraph<br/>local_heads CSR &middot; BitMask &middot; u64 Source IDs"]
        HOP["Bilinear Two-Stage Hop<br/>(H_k ⊗ M_sub,base ⊕ H_k ⊗ M_sub,Δ) ⊗ M_obj"]
        NVME --> COL --> HOP
    end

    subgraph ReadThrough["FastMCP Read-Through & Conflict Engine"]
        MISS["Frontier-Miss Detector<br/>Empty / Stale / High Conflict Entropy"]
        MCP["FastMCP Gateway<br/>PubTator 3.0 &middot; LitVar 2.0 &middot; PubMed &middot; CT.gov v2"]
        QUAR["Quarantine Gate<br/>G_delta (t >= |T_base|) + Async Parquet WAL"]
        SEP["4-State Conflict Separator<br/>INSUFFICIENT &middot; COMPATIBLE &middot; APPARENT &middot; SUBSTANTIVE"]
        HOP --> MISS -->|Cold Miss Only| MCP --> QUAR --> HOP
        QUAR -->|Atomic Flush| DRV
        HOP -->|"(P+, P-)"| SEP
    end
```

---

## Quick Installation

Requires **Python 3.10+** (`3.12` pinned in [`.python-version`](.python-version)), [`uv`](https://docs.astral.sh/uv/), and the **Rust toolchain** (`cargo` / `rustc`).

### Option 1: Linux / macOS (`Makefile` + `uv`, `PROTON`-style)
```bash
git clone https://github.com/ADOREMOS003/BioLogos.git
cd BioLogos

make install
make check
```

### Option 2: Windows PowerShell (`scripts/dev.ps1`)
```powershell
git clone https://github.com/ADOREMOS003/BioLogos.git
cd BioLogos

.\scripts\dev.ps1 install
.\scripts\dev.ps1 check
```

*(Optional)* Copy `.env.example` to `.env` to configure `NCBI_API_KEY` (raises live NCBI rate limit from `3 req/s` to `10 req/s`) and Google Drive paths.

---

## 5-Line Python SDK Quickstart (`Biomni`-style)

Run directly on the included [`data/sample_pkg25s4/`](data/sample_pkg25s4) mini `PKG25S4` dataset:

```python
from biologos import BioLogosEngine

engine = BioLogosEngine.from_tsv_dir("data/sample_pkg25s4", num_partitions=4)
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
make jupyterlab  # Open notebooks/01_biologos_walkthrough.ipynb
```

---

## Turnkey CLI (`biologos`)

```bash
# Stream PKG25S4 Table C TSVs out-of-core into 64 degree-balanced shards & publish to Drive
biologos ingest --raw-dir data/raw_pkg25s4 --out-dir data/partitions/pkg25s4 --partitions 64 --drive-dir "G:/My Drive/LogosKG_Prov"

# Query with O(1) temporal cutoff T_0 = 202508, hub beam pruning, and cold-miss MCP read-through
biologos query --drive-dir "G:/My Drive/LogosKG_Prov" --seed rs113488022 --target NCT06123456 --hops 3 --cutoff 202508 --beam-width 2000 --read-through

# Expose all 4 FastMCP tools (PubTator 3.0, LitVar 2.0, PubMed, ClinicalTrials.gov v2)
biologos mcp-serve --transport stdio
```

---

## Repository Structure

```text
BioLogos/
├── .agent/skills/leakage-audit/    # Enforces zero temporal/PMID leakage & 0.0% permutation flips
├── .github/workflows/ci.yml        # Automated Ubuntu + Windows CI (cargo + maturin + pytest)
├── benchmarks/                     # Track A (closed-pack 4-state F1) & Track B (open-world)
├── biologos/                       # Ergonomic public Python SDK & CLI wrapper
├── crates/logos_semiring/          # Rust + PyO3 N[X]^2 semiring & ColumnarProvGraph CSR kernel
├── data/
│   ├── sample_pkg25s4/             # Committed runnable Table C dataset (all 9 bio-entity classes)
│   ├── raw_pkg25s4/                # Staging dir for full PKG25S4 TSVs (gitignored)
│   └── partitions/                 # Local CSR shard output dir (gitignored)
├── logoskg_prov/                   # Backward-compatible import alias package
├── notebooks/                      # Interactive walkthrough Jupyter notebooks
├── scripts/                        # Cross-platform setup & PowerShell task runners
├── src/                            # Core modular engine, storage, loader, conflict & MCP code
├── tests/                          # Unit, parity (Jaccard=1.00), WAL, leakage & scale test suites
└── tutorials/examples/             # Runnable Python quickstarts & FastMCP server recipe
```

---

## Verified Guarantees

| Property | Verification Target | Measured Result |
| :--- | :--- | :--- |
| **Boolean Hop Parity vs. `LogosKG`** | [`tests/test_logos_parity.py`](tests/test_logos_parity.py) | `Jaccard = 1.00` (`scipy`, `numba`, `LogosKGLarge`) |
| **$\mathbb{N}[X]$ Semiring & $x_t^2$ Laws** | [`crates/logos_semiring/src/lib.rs`](crates/logos_semiring/src/lib.rs), [`tests/test_semiring_laws.py`](tests/test_semiring_laws.py) | Exact parity ($< 10^{-12}$) across all 4 homomorphisms |
| **Document-Order Invariance (50x)** | [`benchmarks/track_a_conflict_pack.py`](benchmarks/track_a_conflict_pack.py) | **`0.0%` flip rate** (`0/196`), `Macro-F1 = 1.00` |
| **Warm Read-Through Latency** | [`benchmarks/track_b_open_world.py`](benchmarks/track_b_open_world.py) | **`< 0.15 ms`** warm 3-hop hit, **`0` HTTP calls** |

---

## Licensing & Attribution

- **Core Codebase (`crates/logos_semiring/`, `biologos/`, `src/conflict_eval/`, `src/engine/`, `src/storage/`, `src/pkg_loader/`, `src/mcp_gateway/`):** Licensed under the [MIT License](LICENSE).
- **Adapted `LogosKG` Partitioning & CSR Layout (`src/logos_ref/`):** Adapted from [`LARK-NLP-Lab/LogosKG`](https://github.com/LARK-NLP-Lab/LogosKG) (Cheng et al., ACL 2026) under **CC BY-NC 4.0** (academic/non-commercial research). See [`LICENSE_INFO.md`](LICENSE_INFO.md) for the complete module & data license breakdown.

## Citation

If you use `BioLogos` in your research, please cite this repository via GitHub's **"Cite this repository"** button ([`CITATION.cff`](CITATION.cff)):

```bibtex
@software{adoremos_biologos_2026,
  title   = {BioLogos: Signed How-Provenance Polynomial Semiring Biomedical Knowledge Graph Engine},
  author  = {Adoremos, I.},
  year    = {2026},
  url     = {https://github.com/ADOREMOS003/BioLogos},
  version = {0.1.0}
}
```
