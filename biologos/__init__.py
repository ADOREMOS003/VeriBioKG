"""
BioLogos: Signed How-Provenance Polynomial Semiring Biomedical Knowledge Graph Engine.

Public Python SDK (`biologos`) exposing:
  - Engine & Read-Through Overlay (`BioLogosEngine`, `LogosKGProvEngine`, `QueryProvenanceResult`, `FrontierMissReason`)
  - Dual Signed How-Provenance Semiring (`HowPolynomial`, `SignedHowElement`, `ScopeSignature`, `ProvVar`)
  - 4-State Biomedical Conflict Separation (`ConflictState`, `separate_and_classify_conflict`, `compute_macro_f1`)
  - Tiered Hugging Face Hub + Local NVMe LRU Storage (`TieredHubStorageManager`, `HuggingFaceHubBackend`, `LocalStoreBackend`, `MockHubBackend`)
  - PKG25S4 Streaming Partition Builder (`PKG25S4PartitionBuilder`, `PKGTripleRecord`, `PKGEntityType`, `stream_pkg25s4_table_c_dir`)
  - FastMCP Biomedical Gateway (`BiomedicalAPIClient`, `QuarantineGate`, `create_biomedical_mcp_server`)
  - Native Rust PyO3 Kernel (`logos_semiring`)
"""

from __future__ import annotations

import logos_semiring

from src.conflict_eval.provenance_separator import (
    ConflictState,
    HowPolynomial,
    Monomial,
    PolyCoeff,
    ProvVar,
    ScopeSignature,
    SignedHowElement,
    compute_macro_f1,
    separate_and_classify_conflict,
)
from src.engine.read_through import (
    BioLogosEngine,
    FrontierMissReason,
    LogosKGProvEngine,
    QueryProvenanceResult,
)
from src.mcp_gateway.clients import BiomedicalAPIClient
from src.mcp_gateway.quarantine import QuarantineGate
from src.mcp_gateway.server import create_biomedical_mcp_server
from src.pkg_loader.ingest_pkg import (
    PKG25S4PartitionBuilder,
    PKGEntityType,
    PKGTripleRecord,
    stream_pkg25s4_table_c_dir,
)
from src.storage.hf_sync import (
    HuggingFaceHubBackend,
    LocalStoreBackend,
    MockHubBackend,
    StorageBackend,
    TieredHubStorageManager,
)

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "logos_semiring",
    "BioLogosEngine",
    "LogosKGProvEngine",
    "QueryProvenanceResult",
    "FrontierMissReason",
    "StorageBackend",
    "TieredHubStorageManager",
    "HuggingFaceHubBackend",
    "LocalStoreBackend",
    "MockHubBackend",
    "PKG25S4PartitionBuilder",
    "PKGTripleRecord",
    "PKGEntityType",
    "stream_pkg25s4_table_c_dir",
    "BiomedicalAPIClient",
    "QuarantineGate",
    "create_biomedical_mcp_server",
    "ConflictState",
    "ScopeSignature",
    "ProvVar",
    "Monomial",
    "PolyCoeff",
    "HowPolynomial",
    "SignedHowElement",
    "separate_and_classify_conflict",
    "compute_macro_f1",
]
