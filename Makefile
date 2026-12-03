.PHONY: help install build check test benchmark demo mcp-serve jupyterlab clean

UV ?= uv
CARGO ?= cargo
VENV_PY ?= .venv/bin/python
PYTEST ?= .venv/bin/pytest
MATURIN ?= .venv/bin/maturin

help: ## Show available VeriBioKG targets (modeled on mims-harvard/PROTON)
	@grep -E '^[a-zA-Z0-9_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

install: ## Provision venv via uv and compile the Rust PyO3 kernel in release mode
	bash scripts/setup.sh

build: ## Rebuild the PyO3 logos_semiring Rust extension (--release)
	env -u CONDA_PREFIX $(MATURIN) develop --release --manifest-path crates/logos_semiring/Cargo.toml --features extension-module

check: ## Verify Rust tests, PyO3 import, and core pytest suite
	$(CARGO) test
	$(VENV_PY) -c "import veribiokg; print('veribiokg', veribiokg.__version__, 'OK')"
	$(PYTEST) -v

test: check ## Alias for check

benchmark: ## Run Track A (50x permutation flip audit) and Track B (open-world latency)
	$(VENV_PY) -m veribiokg.cli benchmark --track all

demo: ## Run both Biomni-style runnable tutorial scripts on data/sample_pkg25s4/
	$(VENV_PY) tutorials/examples/01_quickstart_provenance.py
	$(VENV_PY) tutorials/examples/02_conflict_and_temporal_audit.py

mcp-serve: ## Launch the FastMCP biomedical gateway over stdio
	$(VENV_PY) tutorials/examples/expose_mcp_server/run_mcp_server.py --transport stdio

jupyterlab: ## Start JupyterLab targeting notebooks/
	$(VENV_PY) -m jupyter lab --notebook-dir=notebooks

clean: ## Remove build artifacts and temporary pytest caches
	rm -rf target .pytest_cache .pytest_tmp* build dist *.egg-info
