"""
BioLogos: Biomedical Knowledge Graph Engine with Paper-Level Evidence Tracking.

Public Python package (`biologos`) providing:
  - Query Engine & Caching (`BioLogosEngine`, `LogosKGProvEngine`, `QueryProvenanceResult`, `FrontierMissReason`)
  - Evidence Tracking (`HowPolynomial`, `SignedHowElement`, `ScopeSignature`, `ProvVar`)
  - Conflict Handling (`ConflictState`, `separate_and_classify_conflict`, `compute_macro_f1`)
  - Google Drive & Local Storage (`TieredGDriveStorageManager`, `MountedDriveBackend`, `GDriveAPIBackend`, `MockDriveBackend`)
  - PubMed Data Loader (`PKG25S4PartitionBuilder`, `PKGTripleRecord`, `PKGEntityType`, `stream_pkg25s4_table_c_dir`)
  - Live APIs & MCP Server (`BiomedicalAPIClient`, `QuarantineGate`, `create_biomedical_mcp_server`)
  - Rust Graph Engine (`logos_semiring`)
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
from src.storage.gdrive_sync import (
    GDriveAPIBackend,
    MockDriveBackend,
    MountedDriveBackend,
    TieredGDriveStorageManager,
)

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "logos_semiring",
    "BioLogosEngine",
    "LogosKGProvEngine",
    "QueryProvenanceResult",
    "FrontierMissReason",
    "TieredGDriveStorageManager",
    "MountedDriveBackend",
    "GDriveAPIBackend",
    "MockDriveBackend",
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
