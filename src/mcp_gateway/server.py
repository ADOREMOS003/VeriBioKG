"""
FastMCP Biomedical Gateway Server (`src/mcp_gateway/server.py`).

Exposes the four deterministic NCBI & Clinical MCP tools:
  1. `pubtator3_normalize_and_extract(entities, mindate)`
  2. `litvar2_resolve_mutation(variant_str)`
  3. `pubmed_retraction_and_metadata(pmids)`
  4. `clinicaltrials_sync(entity_query, updated_after)`
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, List, Optional

from fastmcp import FastMCP

from .clients import BiomedicalAPIClient

if TYPE_CHECKING:
    from src.engine.read_through import LogosKGProvEngine


def create_biomedical_mcp_server(
    api_client: Optional[BiomedicalAPIClient] = None,
    engine: Optional["LogosKGProvEngine"] = None,
) -> FastMCP:
    """Create and configure the `FastMCP` server bound to `api_client` and optional `engine`."""
    client = api_client or BiomedicalAPIClient()
    mcp = FastMCP("VeriBioKG-Biomedical-Gateway")

    @mcp.tool()
    def pubtator3_normalize_and_extract(
        entities: List[str], mindate: str = "2025-09"
    ) -> List[Dict[str, Any]]:
        """
        Extract BioREx directional (+1 / -1) biomedical triples from PubTator 3.0
        normalized to PKG25S4's 9 bio-entity classes, admitting validated triples via QuarantineGate.
        """
        raw = client.pubtator3_normalize_and_extract(entities=entities, mindate=mindate)
        if engine is not None:
            return engine.ingest_delta_assertions(raw, persist_to_wal=True)
        return raw

    @mcp.tool()
    def litvar2_resolve_mutation(variant_str: str) -> Dict[str, Any]:
        """Resolve a sequence variant string (e.g., 'BRAF V600E') to canonical dbSNP rsID."""
        return client.litvar2_resolve_mutation(variant_str=variant_str)

    @mcp.tool()
    def pubmed_retraction_and_metadata(pmids: List[str]) -> Dict[str, Dict[str, Any]]:
        """
        Check PubMed retraction notices and assign ScopeSignature assay_tier;
        immediately masks any newly retracted PMIDs in O(1) via m_valid.
        """
        meta = client.pubmed_retraction_and_metadata(pmids=pmids)
        if engine is not None:
            retracted = [src for src, info in meta.items() if info.get("is_retracted")]
            if retracted:
                engine.mark_retracted_sources(retracted)
        return meta

    @mcp.tool()
    def clinicaltrials_sync(
        entity_query: str, updated_after: str = "2025-09-01"
    ) -> List[Dict[str, Any]]:
        """
        Sync interventional NCT trial status and Phase II/III outcomes from ClinicalTrials.gov v2
        into G_delta + Hugging Face Hub Parquet WAL.
        """
        trials = client.clinicaltrials_sync(
            entity_query=entity_query, updated_after=updated_after
        )
        if engine is not None:
            return engine.ingest_delta_assertions(trials, persist_to_wal=True)
        return trials

    return mcp
