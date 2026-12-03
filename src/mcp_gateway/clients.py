"""
Deterministic & Live-Hardened HTTP Clients for NCBI & Clinical Endpoints:
  1. PubTator 3.0 API:       https://www.ncbi.nlm.nih.gov/research/pubtator3-api
  2. LitVar 2.0 API:         https://www.ncbi.nlm.nih.gov/research/litvar2-api
  3. PubMed E-Utilities:     https://eutils.ncbi.nlm.nih.gov/entrez/eutils
  4. ClinicalTrials.gov v2:  https://clinicaltrials.gov/api/v2/studies

Production Hardening:
  - `NCBI_API_KEY` support (`10 req/s` authenticated vs `3 req/s` unauthenticated)
  - Thread-safe token-interval rate limiter (`_RateLimiter`)
  - Exponential backoff + `Retry-After` handling on HTTP `429`, `502`, `503`, `504`
  - PubTator 3.0 entity-ID autocomplete (`pubtator3_find_entity_id`) + dual schema parser
    supporting both live PubTator3 `/relations` array payloads and structured BioREx dicts.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence
import httpx

from src.pkg_loader.ingest_pkg import PKGEntityType, infer_assay_tier, normalize_pkg_entity_type


class CountingTransportWrapper(httpx.BaseTransport):
    """Wraps any `httpx.BaseTransport` to count exact outbound HTTP requests for Track B audits."""

    def __init__(self, inner: httpx.BaseTransport) -> None:
        self._inner = inner
        self.request_count: int = 0
        self.request_urls: List[str] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.request_count += 1
        self.request_urls.append(str(request.url))
        return self._inner.handle_request(request)

    def reset_counter(self) -> None:
        self.request_count = 0
        self.request_urls.clear()


class _RateLimiter:
    """Thread-safe minimum-interval rate limiter respecting NCBI API RPS policies."""

    def __init__(
        self,
        requests_per_second: Optional[float],
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.min_interval = (
            (1.0 / requests_per_second)
            if (requests_per_second is not None and requests_per_second > 0.0)
            else 0.0
        )
        self._sleep_fn = sleep_fn
        self._lock = threading.Lock()
        self._next_allowed_ts = 0.0

    def acquire(self) -> None:
        if self.min_interval <= 0.0:
            return
        with self._lock:
            now = time.monotonic()
            if now < self._next_allowed_ts:
                wait_s = self._next_allowed_ts - now
                self._next_allowed_ts += self.min_interval
            else:
                wait_s = 0.0
                self._next_allowed_ts = now + self.min_interval
        if wait_s > 0.0:
            self._sleep_fn(wait_s)


@dataclass
class ExtractedAssertion:
    """Normalized BioREx / ClinicalTrials assertion prior to Quarantine Gate admission."""

    head: str
    relation: str
    tail: str
    head_type: str
    tail_type: str
    sign: int
    weight: float
    source_id: str
    pub_yyyymm: int
    tax_id: int = 9606
    cell_type_id: int = 0
    assay_tier: int = 2
    abstract_text: str = ""
    extra_metadata: Dict[str, Any] = field(default_factory=dict)


def _infer_pubtator_tag_entity_type(identifier: str, fallback: str = "gene/protein") -> str:
    upper = identifier.upper()
    if upper.startswith("@GENE"):
        return PKGEntityType.GENE_PROTEIN.value
    if upper.startswith("@CHEMICAL"):
        return PKGEntityType.DRUG_CHEMICAL.value
    if upper.startswith("@DISEASE"):
        return PKGEntityType.DISEASE.value
    if upper.startswith("@SPECIES"):
        return PKGEntityType.SPECIES.value
    if upper.startswith("@VARIANT") or upper.startswith("@MUTATION"):
        return PKGEntityType.MUTATION.value
    if upper.startswith("@CELLLINE"):
        return PKGEntityType.CELL_LINE.value
    return normalize_pkg_entity_type(fallback)


def _clean_pubtator_entity_name(identifier: str) -> str:
    """Extract clean symbol/ID from PubTator `@TYPE_NAME` strings when needed."""
    if identifier.startswith("@") and "_" in identifier:
        return identifier.split("_", 1)[1]
    return identifier


class BiomedicalAPIClient:
    """
    Deterministic & Live-Hardened client for PubTator 3.0, LitVar 2.0, PubMed E-Utilities,
    and ClinicalTrials.gov v2.
    """

    PUBTATOR3_BASE = "https://www.ncbi.nlm.nih.gov/research/pubtator3-api"
    LITVAR2_BASE = "https://www.ncbi.nlm.nih.gov/research/litvar2-api"
    EUTILS_BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
    CTGOV_V2_BASE = "https://clinicaltrials.gov/api/v2"
    RETRYABLE_STATUS_CODES = frozenset({429, 502, 503, 504})

    def __init__(
        self,
        transport: Optional[httpx.BaseTransport] = None,
        timeout: float = 15.0,
        ncbi_api_key: Optional[str] = None,
        rate_limit_rps: Optional[float] = None,
        max_retries: int = 3,
        backoff_base_seconds: float = 0.5,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.ncbi_api_key = (
            ncbi_api_key
            if ncbi_api_key is not None
            else os.environ.get("NCBI_API_KEY", "").strip() or None
        )
        # Default to live NCBI RPS limits on real network transport (10 rps w/ key, 3 rps w/o),
        # and 0 delay when an offline MockTransport is injected unless explicitly overridden.
        if rate_limit_rps is None:
            effective_rps = (
                (10.0 if self.ncbi_api_key else 3.0) if transport is None else 0.0
            )
        else:
            effective_rps = rate_limit_rps

        self.effective_rps = effective_rps
        self.max_retries = max(0, int(max_retries))
        self.backoff_base_seconds = max(0.0, float(backoff_base_seconds))
        self._sleep_fn = sleep_fn
        self._rate_limiter = _RateLimiter(effective_rps, sleep_fn=sleep_fn)

        base_transport = transport or httpx.HTTPTransport()
        self.counting_transport = CountingTransportWrapper(base_transport)
        self._client = httpx.Client(
            transport=self.counting_transport,
            timeout=timeout,
            headers={"User-Agent": "VeriBioKG/0.1 (Academic Biomedical Provenance Research)"},
        )

    @property
    def http_request_count(self) -> int:
        return self.counting_transport.request_count

    def reset_http_counter(self) -> None:
        self.counting_transport.reset_counter()

    def _get_with_retry(
        self,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        attach_ncbi_key: bool = False,
    ) -> httpx.Response:
        req_params = dict(params or {})
        if attach_ncbi_key and self.ncbi_api_key and "api_key" not in req_params:
            req_params["api_key"] = self.ncbi_api_key

        attempt = 0
        while True:
            self._rate_limiter.acquire()
            resp = self._client.get(url, params=req_params)
            if (
                resp.status_code in self.RETRYABLE_STATUS_CODES
                and attempt < self.max_retries
            ):
                retry_after = resp.headers.get("Retry-After")
                if retry_after is not None:
                    try:
                        delay = float(retry_after)
                    except ValueError:
                        delay = self.backoff_base_seconds * (2**attempt)
                else:
                    delay = self.backoff_base_seconds * (2**attempt)
                attempt += 1
                if delay > 0.0:
                    self._sleep_fn(delay)
                continue

            resp.raise_for_status()
            return resp

    def pubtator3_find_entity_id(
        self, mention: str, concept_type: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """
        Resolve a free-text biomedical name (e.g. 'BRAF' or 'Dabrafenib') to its canonical
        PubTator 3.0 identifier (`@GENE_673`, `@CHEMICAL_D000077208`, etc.).
        """
        params: Dict[str, Any] = {"query": mention, "limit": 5}
        if concept_type:
            params["concept"] = concept_type
        resp = self._get_with_retry(
            f"{self.PUBTATOR3_BASE}/entity/autocomplete/",
            params=params,
            attach_ncbi_key=True,
        )
        items = resp.json()
        if not isinstance(items, list) or not items:
            return None
        top = items[0]
        ent_id = str(top.get("_id") or top.get("id") or "")
        if not ent_id:
            return None
        biotype = str(top.get("biotype") or "")
        return {
            "query": mention,
            "pubtator_id": ent_id,
            "name": str(top.get("name", mention)),
            "entity_type": normalize_pkg_entity_type(biotype)
            if biotype
            else _infer_pubtator_tag_entity_type(ent_id),
        }

    def pubtator3_normalize_and_extract(
        self,
        entities: Sequence[str],
        mindate: str = "2025-09",
        resolve_entity_ids: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        Query PubTator 3.0 `/relations` endpoint and normalize BioREx directional
        assertions (`+1` positive/activates/treats, `-1` negative/inhibits/blocks) to
        `PKG25S4`'s 9 bio-entity classes. Supports both structured dict payloads and
        live PubTator 3.0 top-level relation arrays.
        """
        query_terms: List[str] = []
        alias_to_original: Dict[str, str] = {}
        for ent in entities:
            if resolve_entity_ids and not ent.startswith("@"):
                resolved = self.pubtator3_find_entity_id(ent)
                if resolved and resolved.get("pubtator_id"):
                    pid = resolved["pubtator_id"]
                    query_terms.append(pid)
                    alias_to_original[pid] = ent
                    alias_to_original[_clean_pubtator_entity_name(pid)] = ent
                    continue
            query_terms.append(ent)

        if resolve_entity_ids and len(query_terms) == 1 and query_terms[0].startswith("@"):
            params: Dict[str, Any] = {"e1": query_terms[0], "format": "json"}
        else:
            params = {"q": " AND ".join(query_terms), "mindate": mindate, "format": "json"}

        resp = self._get_with_retry(
            f"{self.PUBTATOR3_BASE}/relations",
            params=params,
            attach_ncbi_key=True,
        )
        payload = resp.json()
        raw_items = (
            payload if isinstance(payload, list) else payload.get("relations", [])
        )

        default_ym = int("".join(ch for ch in mindate if ch.isdigit())[:6] or "202509")
        results: List[Dict[str, Any]] = []

        for item in raw_items:
            raw_head = str(item.get("head") or item.get("source") or "").strip()
            raw_tail = str(item.get("tail") or item.get("target") or "").strip()
            if not raw_head or not raw_tail:
                continue

            head = alias_to_original.get(raw_head, _clean_pubtator_entity_name(raw_head))
            tail = alias_to_original.get(raw_tail, _clean_pubtator_entity_name(raw_tail))
            rel_label = str(
                item.get("relation") or item.get("type") or "associated_with"
            ).strip()

            polarity = int(
                item.get(
                    "sign",
                    -1
                    if any(
                        neg_tok in rel_label.lower()
                        for neg_tok in (
                            "inhibit",
                            "suppress",
                            "antagon",
                            "block",
                            "negative",
                            "refute",
                        )
                    )
                    else 1,
                )
            )
            pmid_raw = str(item.get("pmid") or item.get("source_id") or "0").strip()
            if pmid_raw == "0" and isinstance(item.get("pmids"), list) and item["pmids"]:
                pmid_raw = str(item["pmids"][0])
            source_id = (
                pmid_raw
                if pmid_raw.startswith(("PMID:", "NCT", "PMC", "PUBTATOR:"))
                else (f"PMID:{pmid_raw}" if pmid_raw != "0" else f"PUBTATOR:{raw_head}_{raw_tail}")
            )

            head_type = (
                normalize_pkg_entity_type(item["head_type"])
                if "head_type" in item
                else _infer_pubtator_tag_entity_type(raw_head, "gene/protein")
            )
            tail_type = (
                normalize_pkg_entity_type(item["tail_type"])
                if "tail_type" in item
                else _infer_pubtator_tag_entity_type(raw_tail, "drug/chemical")
            )

            results.append(
                {
                    "head": head,
                    "relation": rel_label,
                    "tail": tail,
                    "head_type": head_type,
                    "tail_type": tail_type,
                    "sign": 1 if polarity >= 0 else -1,
                    "weight": float(item.get("score", 0.91)),
                    "source_id": source_id,
                    "pub_yyyymm": int(item.get("pub_yyyymm", default_ym)),
                    "tax_id": int(item.get("tax_id", 9606)),
                    "cell_type_id": int(item.get("cell_type_id", 0)),
                    "assay_tier": int(item.get("assay_tier", 2)),
                    "abstract": str(item.get("abstract", "")),
                }
            )
        return results

    def litvar2_resolve_mutation(self, variant_str: str) -> Dict[str, Any]:
        """Resolve free-text HGVS/protein mutation (e.g. `BRAF V600E`) to canonical dbSNP `rsID`."""
        resp = self._get_with_retry(
            f"{self.LITVAR2_BASE}/variant/autocomplete",
            params={"query": variant_str},
            attach_ncbi_key=True,
        )
        data = resp.json()
        matches = data if isinstance(data, list) else data.get("variants", [])
        if not matches:
            return {
                "query": variant_str,
                "rsid": None,
                "gene": None,
                "entity_type": PKGEntityType.MUTATION.value,
            }
        top = matches[0]
        return {
            "query": variant_str,
            "rsid": top.get("rsid"),
            "gene": (top.get("gene") or [None])[0]
            if isinstance(top.get("gene"), list)
            else top.get("gene"),
            "hgvs": top.get("hgvs", variant_str),
            "entity_type": PKGEntityType.MUTATION.value,
        }

    def pubmed_retraction_and_metadata(self, pmids: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        """Fetch PubMed publication metadata, retraction flags, and `assay_tier`."""
        clean_ids = [p.replace("PMID:", "").strip() for p in pmids if p.strip()]
        if not clean_ids:
            return {}
        resp = self._get_with_retry(
            f"{self.EUTILS_BASE}/esummary.fcgi",
            params={"db": "pubmed", "id": ",".join(clean_ids), "retmode": "json"},
            attach_ncbi_key=True,
        )
        result_map = resp.json().get("result", {})

        out: Dict[str, Dict[str, Any]] = {}
        for raw_id in clean_ids:
            doc = result_map.get(raw_id, {})
            pubtypes = [str(pt) for pt in doc.get("pubtype", [])]
            joined_pt = "; ".join(pubtypes)
            is_retracted = any("retract" in pt.lower() for pt in pubtypes) or bool(
                doc.get("is_retracted", False)
            )
            pubdate = str(doc.get("sortpubdate", doc.get("pubdate", "2025/08/01")))
            digits = "".join(ch for ch in pubdate if ch.isdigit())
            pub_yyyymm = int(digits[:6]) if len(digits) >= 6 else 202508
            pmid_key = f"PMID:{raw_id}"
            out[pmid_key] = {
                "source_id": pmid_key,
                "is_retracted": is_retracted,
                "assay_tier": infer_assay_tier(pub_type=joined_pt),
                "pub_yyyymm": pub_yyyymm,
                "pubtypes": pubtypes,
                "title": str(doc.get("title", "")),
            }
        return out

    def clinicaltrials_sync(
        self, entity_query: str, updated_after: str = "2025-09-01"
    ) -> List[Dict[str, Any]]:
        """Query ClinicalTrials.gov API v2 (`/api/v2/studies`) for interventional trial outcomes."""
        resp = self._get_with_retry(
            f"{self.CTGOV_V2_BASE}/studies",
            params={
                "query.term": entity_query,
                "filter.advanced": f"AREA[LastUpdatePostDate]RANGE[{updated_after},MAX]",
                "format": "json",
            },
            attach_ncbi_key=False,
        )
        studies = resp.json().get("studies", [])

        extracted: List[Dict[str, Any]] = []
        for st in studies:
            proto = st.get("protocolSection", {})
            nct_id = proto.get("identificationModule", {}).get("nctId", "")
            if not nct_id:
                continue
            status_mod = proto.get("statusModule", {})
            overall_status = status_mod.get("overallStatus", "ACTIVE_NOT_RECRUITING")
            last_update = status_mod.get("lastUpdatePostDateStruct", {}).get(
                "date", updated_after
            )
            digits = "".join(ch for ch in str(last_update) if ch.isdigit())
            pub_yyyymm = int(digits[:6]) if len(digits) >= 6 else 202601

            phases = proto.get("designModule", {}).get("phases", ["PHASE2"])
            phase_str = ", ".join(phases)
            tier = infer_assay_tier(trial_phase=phase_str)
            interventions = [
                iv.get("name", entity_query)
                for iv in proto.get("armsInterventionsModule", {}).get("interventions", [])
            ] or [entity_query]
            conditions = proto.get("conditionsModule", {}).get("conditions", [])
            outcome_sign = int(st.get("derivedOutcomeSign", 1))
            brief_summary = proto.get("descriptionModule", {}).get("briefSummary", "")

            for drug_name in interventions:
                extracted.append(
                    {
                        "nct_id": nct_id,
                        "head": drug_name,
                        "relation": "evaluated_in_trial",
                        "tail": nct_id,
                        "head_type": PKGEntityType.DRUG_CHEMICAL.value,
                        "tail_type": PKGEntityType.CLINICAL_TRIAL.value,
                        "sign": 1 if outcome_sign >= 0 else -1,
                        "weight": 0.96 if tier == 3 else 0.90,
                        "source_id": nct_id,
                        "pub_yyyymm": pub_yyyymm,
                        "tax_id": 9606,
                        "cell_type_id": 0,
                        "assay_tier": tier,
                        "overall_status": overall_status,
                        "conditions": conditions,
                        "summary": brief_summary,
                    }
                )
        return extracted

    def close(self) -> None:
        self._client.close()
