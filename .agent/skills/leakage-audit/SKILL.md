---
name: leakage-audit
description: Enforces zero temporal leakage across PKG25S4 publication dates, zero benchmark PMID/NCT contamination, and 0.0% document-order sensitivity across Signed How-Provenance semiring evaluations and conflict benchmarks.
---

# Biomedical Provenance Leakage & Permutation Audit (`leakage-audit`)

Activate and follow this skill whenever ingesting `PKG25S4` shards, running `G_delta` read-through queries, or evaluating biomedical conflict benchmarks (`arXiv:2611.41125` / `HEALTHCONTRADICT` / open-world temporal splits).

## Mandatory Invariants

### 1. Zero Temporal Leakage ($T_0$ Cutoff Enforcement)
1. Every triple $t \in \mathcal{T}_{\text{base}} \cup \mathcal{T}_{\Delta}$ MUST carry an integer publication timestamp `pub_yyyymm` (`YYYYMM`, e.g., `202508` for August 2025; `999999` if unknown/unverified).
2. Whenever evaluating a temporal split at cutoff $T_0$:
   - Construct the $O(1)$ validity bitmask $m_{\text{valid}}[t] = \mathbb{I}[\text{pub\_yyyymm}[t] \le T_0 \land \neg \text{retracted}[t]]$.
   - Pass `valid_triplet_mask` AND `cutoff_yyyymm = T_0` directly into Stage 1 (`H_k @ sub_matrix`) of the Rust/Python hop kernel.
   - Verify post-run that **every** `ProvVar` appearing in any retained `(ScopeSignature, Monomial)` of `(P+, P-)` satisfies `var.pub_yyyymm <= T_0` (unless an explicit post-$T_0$ open-world MCP read-through step was intentionally triggered and logged).
   - Triples with missing dates (`pub_yyyymm == 0` or `999999`) MUST default to **masked (`False`)** during temporal split evaluations.

### 2. Zero Benchmark PMID / NCT Contamination
1. Before running any closed-pack conflict benchmark (`Track A`: `arXiv:2611.41125` or `HEALTHCONTRADICT`):
   - Extract the complete set of benchmark `source_id`s (`PMID:*`, `NCT*`, `PMC*`) associated with the evaluation instance or fold.
   - Clear bits in `m_valid` for every `G_base` triplet whose `source_id` belongs to the held-out benchmark set:
     ```python
     mask = topology.build_validity_mask(
         cutoff_yyyymm=cutoff,
         masked_source_ids=benchmark_pmids,
     )
     ```
   - Ingest the benchmark's supplied 2–4 context abstracts **exclusively** into an ephemeral `G_delta` overlay that is discarded (never flushed to shared `g_delta_wal/`) after scoring the instance.
2. Assert before classification that `active_base_sources & benchmark_pmids == set()`.

### 3. 0.0% Document-Order Sensitivity (Algebraic Commutativity Audit)
1. **Why LLM RAG Flips vs. Semiring Stability:** Standard prompt concatenation is sensitive to passage ordering. In `LogosKG-Prov`, evidence aggregation is governed by commutative $\mathbb{N}[X]$ addition ($\oplus$) and canonical `BTreeMap<ProvVar, u32>` monomial ordering.
2. **Canonical Tie-Breaking Requirement:**
   - `ProvVar` comparison MUST key deterministically on `(source_id, pub_yyyymm, triple_id)` or canonical content hash when ephemeral `triple_id`s depend on arrival order!
   - Specifically, for ephemeral closed-pack ingestion where documents arrive in permuted order $\pi$, assign canonical `triple_id`s by deterministic hash of `(source_id, head, rel, tail, sign, scope)` (or sort ingested triples canonically before assigning local delta offsets) so `ProvVar` identity itself is invariant to input document permutation $\pi$.
3. **Mandatory 50-Permutation Audit:**
   - Shuffle the input abstract pack across $N \ge 50$ seeded random permutations.
   - Re-ingest from scratch into a fresh ephemeral `G_delta`, run the two-stage hop kernel and `separate_and_classify_conflict`, and assert:
     - `flip_rate == 0.0` across `state`, `main_conclusion`, `supporting_source_ids`, `condition_branches`, and `limitations`.

## Audit Checklist Command
Run the automated leakage and permutation test suite before publishing any benchmark numbers:

```powershell
pytest tests/test_leakage_and_permutations.py -v
```
