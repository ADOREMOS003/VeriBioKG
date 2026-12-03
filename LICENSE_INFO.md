# Component & Dataset Licensing Information

Modeled after `snap-stanford/Biomni`'s `license_info.md`, this table documents the license boundaries of every core module, upstream mathematical kernel, and external biomedical data source integrated into `VeriBioKG`.

## 1. Repository Source Modules

| Module / Directory | License | Attribution & Notes |
| :--- | :--- | :--- |
| `crates/logos_semiring/` | **MIT** | Dual Signed $\mathbb{N}[X]^2$ How-Provenance Semiring (`ColumnarProvGraph`, `BitMask`, `CompactSourceTable`, `LogosProvGraph`) aligned with `ProvSQL` (`src/semiring/How.h`, Pierre Senellart, MIT) & `PERAG` (MIT) |
| `veribiokg/` (`logoskg_prov/` alias) | **MIT** | Ergonomic public Python SDK & CLI entrypoint |
| `src/conflict_eval/` | **MIT** | Non-reductive 4-state biomedical conflict separation (`arXiv:2611.41125`) & semiring evaluation homomorphisms |
| `src/engine/`, `src/storage/`, `src/pkg_loader/`, `src/mcp_gateway/` | **MIT** | Read-through overlay (`G_delta`), Hugging Face Hub + NVMe LRU shard sync, streaming `PKG25S4` builder, and FastMCP gateway |
| `src/logos_ref/` | **CC BY-NC 4.0** | Adapted degree-aware `DeterministicKGPartitioner` and Boolean three-matrix CSR reference (`sub_matrix`, `obj_matrix`, `rel_matrix`) from `LARK-NLP-Lab/LogosKG` (Cheng et al., ACL 2026). Academic / non-commercial use without separate permission from LogosKG authors. |

## 2. External Data & API Dependencies

| Resource | License / Terms | Endpoint / Reference |
| :--- | :--- | :--- |
| **PubMed Knowledge Graph 2.1 (`PKG25S4`)** | **MIT** | `https://pubmedkg.github.io/` |
| **PubTator 3.0 & LitVar 2.0 & PubMed E-Utilities** | **Public Domain (US NIH/NLM)** | `https://www.ncbi.nlm.nih.gov/research/pubtator3/api` |
| **ClinicalTrials.gov API v2** | **Public Domain (US NIH/NLM)** | `https://clinicaltrials.gov/data-api/api` |
