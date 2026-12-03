#!/usr/bin/env bash
set -euo pipefail

# VeriBioKG Unix / macOS / Colab Bootstrap Script (modeled on snap-stanford/Biomni)
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if ! command -v cargo >/dev/null 2>&1; then
  echo "Error: Rust toolchain (cargo/rustc) not found. Install from https://rustup.rs" >&2
  exit 1
fi

if ! command -v uv >/dev/null 2>&1; then
  echo "Error: uv not found. Install from https://docs.astral.sh/uv/" >&2
  exit 1
fi

uv venv .venv --python 3.12
uv pip install --python .venv/bin/python \
  numpy scipy pyarrow pydantic httpx fastmcp pytest maturin networkx numba

unset CONDA_PREFIX || true
export VIRTUAL_ENV="$ROOT_DIR/.venv"
.venv/bin/maturin develop --release \
  --manifest-path crates/logos_semiring/Cargo.toml \
  --features extension-module

echo "Setup complete. Verify with: make check"
