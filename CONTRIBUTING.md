# Contributing to `VeriBioKG`

Contributions are welcome across Rust semiring kernels, `PKG25S4` Table C loaders, FastMCP biomedical connectors, and conflict benchmarks!

## 1. Local Development Setup

- **Linux / macOS:** `make install && make check`
- **Windows (PowerShell):** `.\scripts\dev.ps1 install; .\scripts\dev.ps1 check`

## 2. Adding a New FastMCP Biomedical Tool
1. Implement the HTTP client method (with `_get_with_retry` and `CountingTransportWrapper` tracking) in `src/mcp_gateway/clients.py`.
2. Normalize extracted assertions to the 9 `PKG25S4` bio-entity classes and pass through `QuarantineGate` (`src/mcp_gateway/quarantine.py`).
3. Expose the `@mcp.tool()` handler inside `create_biomedical_mcp_server` (`src/mcp_gateway/server.py`).
4. Add unit tests using deterministic `httpx.MockTransport` inside `tests/`.

## 3. Adding Semiring Homomorphisms or Conflict Benchmarks
1. Implement pure mathematical operators in both `crates/logos_semiring/src/lib.rs` (`HowPolynomial::eval_polynomial_with`) and `src/conflict_eval/provenance_separator.py`.
2. Verify exact floating-point isomorphism (`rel_tol=1e-12`) in `tests/test_semiring_laws.py`.
3. Follow `.agent/skills/leakage-audit/SKILL.md` for every temporal or conflict benchmark:
   - Mask held-out PMIDs in $O(1)$ via `m_valid`.
   - Enforce `cutoff_yyyymm` (`pub_yyyymm <= T_0`, missing dates masked).
   - Assert **0.0% document-order prediction flip rate** across at least 50 random permutations.

## 4. Pull Request Checklist
- [ ] `cargo test` passes with 0 warnings/failures.
- [ ] `pytest` passes across all test suites.
- [ ] `make demo` (or `.\scripts\dev.ps1 demo`) executes cleanly.
- [ ] Attribution headers preserved on any files touching `src/logos_ref/`.
