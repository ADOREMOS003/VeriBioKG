"""
Turnkey Command-Line Interface (`veribiokg`).

Subcommands:
  - `veribiokg ingest`:    Out-of-core streaming `PKG25S4` Table C TSV -> CSR/Arrow shards + Hugging Face Hub sync
  - `veribiokg query`:     Execute k-hop signed How-provenance queries + 4-state conflict separation
  - `veribiokg benchmark`: Run Track A (closed-pack + 50x permutations) and/or Track B (open-world)
  - `veribiokg mcp-serve`: Launch the FastMCP biomedical gateway server
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional

from benchmarks.track_a_conflict_pack import run_track_a_benchmark
from benchmarks.track_b_open_world import run_track_b_benchmark
from src.conflict_eval.provenance_separator import HowPolynomial
from src.engine.read_through import LogosKGProvEngine
from src.mcp_gateway.clients import BiomedicalAPIClient
from src.mcp_gateway.server import create_biomedical_mcp_server
from src.pkg_loader.ingest_pkg import PKG25S4PartitionBuilder
from src.storage.hf_sync import (
    HuggingFaceHubBackend,
    LocalStoreBackend,
    StorageBackend,
    TieredHubStorageManager,
)


def _format_polynomial_summary(poly: HowPolynomial, eval_mode: str) -> Dict[str, Any]:
    terms_out = []
    for (scope, mono), coeff in poly.terms.items():
        factors = [f"{var.source_id}^{exp}" if exp > 1 else var.source_id for var, exp in mono]
        terms_out.append(
            {
                "scope": {
                    "tax_id": scope.tax_id,
                    "cell_type_id": scope.cell_type_id,
                    "assay_tier": scope.assay_tier,
                },
                "monomial": " * ".join(factors) if factors else "1",
                "count": coeff.count,
                "max_weight": round(coeff.max_weight, 6),
            }
        )
    return {
        "num_terms": len(terms_out),
        "evaluated_score": round(poly.eval_polynomial(mode=eval_mode), 6),
        "terms": terms_out,
    }


def _resolve_cli_backend(args: argparse.Namespace) -> Optional[StorageBackend]:
    store_dir = getattr(args, "store_dir", None)
    hf_repo = getattr(args, "hf_repo", None)
    if store_dir:
        return LocalStoreBackend(Path(store_dir))
    if hf_repo:
        return HuggingFaceHubBackend(repo_id=hf_repo)
    return None


def _cmd_ingest(args: argparse.Namespace) -> int:
    builder = PKG25S4PartitionBuilder(
        num_partitions=args.partitions,
        chunk_size=args.chunk_size,
        inline_vocab_limit=args.inline_vocab_limit,
    )
    manifest = builder.build_from_table_c_dir(Path(args.raw_dir), Path(args.out_dir))

    published_to: Optional[str] = None
    backend = _resolve_cli_backend(args)
    if backend is not None:
        storage = TieredHubStorageManager(
            backend=backend,
            nvme_cache_dir=Path(args.nvme_cache_dir) if args.nvme_cache_dir else None,
        )
        storage.publish_partition_directory(Path(args.out_dir))
        published_to = backend.root_identifier
        storage.close()

    summary = {
        "status": "ok",
        "schema_version": manifest["schema_version"],
        "num_entities": manifest["num_entities"],
        "num_relations": manifest["num_relations"],
        "num_partitions": manifest["num_partitions"],
        "total_base_triplets": manifest["total_base_triplets"],
        "vocab_inlined": manifest["vocab_inlined"],
        "out_dir": str(Path(args.out_dir).resolve()),
        "published_to_hub": published_to,
    }
    print(json.dumps(summary, indent=2))
    return 0


def _cmd_query(args: argparse.Namespace) -> int:
    api_client: Optional[BiomedicalAPIClient] = None
    has_explicit_store = bool(
        getattr(args, "store_dir", None)
        or getattr(args, "hf_repo", None)
        or os.environ.get("VERIBIOKG_STORE_DIR", "").strip()
        or os.environ.get("VERIBIOKG_HF_REPO", "").strip()
    )
    if getattr(args, "local_dir", None) or not has_explicit_store:
        engine = LogosKGProvEngine.from_local(
            path=getattr(args, "local_dir", None),
            nvme_cache_dir=args.nvme_cache_dir,
            cache_size=args.cache_size,
            top_k_per_scope=args.top_k,
            default_beam_width=args.beam_width,
            read_through=args.read_through,
        )
    else:
        backend = _resolve_cli_backend(args)
        storage = TieredHubStorageManager(
            backend=backend,
            nvme_cache_dir=Path(args.nvme_cache_dir) if args.nvme_cache_dir else None,
            cache_size=args.cache_size,
        )
        api_client = BiomedicalAPIClient() if args.read_through else None
        engine = LogosKGProvEngine(
            storage=storage,
            api_client=api_client,
            top_k_per_scope=args.top_k,
            default_beam_width=args.beam_width,
        )

    try:
        res = engine.query_k_hop_provenance(
            seed_entities=args.seed,
            hops=args.hops,
            target_entity=args.target,
            base_cutoff_yyyymm=args.cutoff,
            allow_mcp_read_through=args.read_through,
            beam_width=args.beam_width,
        )

        inspect_entities = (
            [args.target]
            if args.target
            else sorted(res.frontier_by_entity.keys())[: args.max_entities]
        )
        frontier_summary = {}
        for ent in inspect_entities:
            if ent in res.frontier_by_entity:
                elem = res.frontier_by_entity[ent]
                frontier_summary[ent] = {
                    "P_pos": _format_polynomial_summary(elem.pos, args.eval_mode),
                    "P_neg": _format_polynomial_summary(elem.neg, args.eval_mode),
                }

        output = {
            "seeds": res.seeds,
            "hops": res.hops,
            "reached_entity_count": len(res.frontier_by_entity),
            "elapsed_ms": round(res.elapsed_ms, 4),
            "mcp_calls_triggered": res.mcp_calls_triggered,
            "miss_reasons": res.miss_reasons,
            "target_conflict_report": res.target_conflict_report,
            "frontier_polynomials": frontier_summary,
        }
        print(json.dumps(output, indent=2))
    finally:
        engine.close()
        if api_client is not None:
            api_client.close()
    return 0


def _cmd_benchmark(args: argparse.Namespace) -> int:
    out: Dict[str, Any] = {}
    if args.track in ("all", "a"):
        out["track_a"] = run_track_a_benchmark(num_permutations=args.permutations)
    if args.track in ("all", "b"):
        out["track_b"] = run_track_b_benchmark(warm_trials=args.warm_trials)
    print(json.dumps(out, indent=2))
    return 0


def _cmd_mcp_serve(args: argparse.Namespace) -> int:
    client = BiomedicalAPIClient()
    engine: Optional[LogosKGProvEngine] = None
    backend = _resolve_cli_backend(args)
    if getattr(args, "local_dir", None):
        engine = LogosKGProvEngine.from_local(
            path=args.local_dir,
            nvme_cache_dir=args.nvme_cache_dir,
            api_client=client,
        )
    elif backend is not None:
        storage = TieredHubStorageManager(
            backend=backend,
            nvme_cache_dir=Path(args.nvme_cache_dir) if args.nvme_cache_dir else None,
        )
        engine = LogosKGProvEngine(storage=storage, api_client=client)
    else:
        try:
            engine = LogosKGProvEngine.from_local(
                nvme_cache_dir=args.nvme_cache_dir,
                api_client=client,
            )
        except FileNotFoundError:
            engine = None

    mcp = create_biomedical_mcp_server(api_client=client, engine=engine)
    try:
        mcp.run(transport=args.transport)
    finally:
        if engine is not None:
            engine.close()
        client.close()
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="veribiokg",
        description="VeriBioKG: Signed How-Provenance Semiring Biomedical Knowledge Graph CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # ingest
    p_ing = sub.add_parser(
        "ingest", help="Stream PKG25S4 Table C TSVs out-of-core into CSR/Arrow partitions"
    )
    p_ing.add_argument("--raw-dir", required=True, help="Directory containing PKG25S4 Table C TSVs")
    p_ing.add_argument("--out-dir", required=True, help="Local output directory for built partitions")
    p_ing.add_argument("--partitions", type=int, default=16, help="Number of degree-balanced shards")
    p_ing.add_argument("--chunk-size", type=int, default=50_000, help="Streaming spill batch size")
    p_ing.add_argument(
        "--inline-vocab-limit",
        type=int,
        default=50_000,
        help="Max entities to inline in manifest.json before switching purely to Parquet/NPY sidecars",
    )
    p_ing.add_argument("--hf-repo", default=None, help="Hugging Face Dataset repo ID, e.g. ADOREMOS003/VeriBioKG-PKG25S4")
    p_ing.add_argument("--store-dir", default=None, help="Local dataset store directory")
    p_ing.add_argument("--nvme-cache-dir", default=None, help="Optional local NVMe staging cache path")
    p_ing.set_defaults(func=_cmd_ingest)

    # query
    p_qry = sub.add_parser(
        "query", help="Execute multi-hop signed How-provenance query and 4-state conflict separation"
    )
    p_qry.add_argument(
        "--local-dir",
        default=None,
        help="Local TSV directory or pre-built partition directory (defaults to local sample/partitions)",
    )
    p_qry.add_argument("--hf-repo", default=None, help="Optional Hugging Face Dataset repo ID, e.g. ADOREMOS003/VeriBioKG-PKG25S4")
    p_qry.add_argument("--store-dir", default=None, help="Local dataset store directory")
    p_qry.add_argument("--nvme-cache-dir", default=None, help="Local NVMe LRU cache directory")
    p_qry.add_argument("--seed", action="append", required=True, help="Seed entity name (repeatable)")
    p_qry.add_argument("--target", default=None, help="Optional target entity for 4-state conflict report")
    p_qry.add_argument("--hops", type=int, default=2, help="Number of CSR semiring hops")
    p_qry.add_argument("--cutoff", type=int, default=None, help="Temporal cutoff YYYYMM (e.g. 202508)")
    p_qry.add_argument("--beam-width", type=int, default=None, help="Max intermediate frontier beam width")
    p_qry.add_argument("--top-k", type=int, default=8, help="Max monomials retained per ScopeSignature")
    p_qry.add_argument("--cache-size", type=int, default=8, help="Number of partitions kept in NVMe LRU")
    p_qry.add_argument("--read-through", action="store_true", help="Enable cold-miss FastMCP read-through")
    p_qry.add_argument(
        "--eval-mode",
        default="tier_weighted",
        choices=["tier_weighted", "pure_rplus", "viterbi", "fuzzy_minmax"],
        help="Target semiring homomorphism for numerical polynomial scoring",
    )
    p_qry.add_argument("--max-entities", type=int, default=20, help="Max frontier entities printed when --target omitted")
    p_qry.set_defaults(func=_cmd_query)

    # benchmark
    p_bench = sub.add_parser("benchmark", help="Run Track A and/or Track B reproducible benchmarks")
    p_bench.add_argument("--track", default="all", choices=["all", "a", "b"])
    p_bench.add_argument("--permutations", type=int, default=50, help="Permutations per pack in Track A")
    p_bench.add_argument("--warm-trials", type=int, default=25, help="Warm timing trials in Track B")
    p_bench.set_defaults(func=_cmd_benchmark)

    # mcp-serve
    p_mcp = sub.add_parser("mcp-serve", help="Start the FastMCP biomedical gateway server")
    p_mcp.add_argument(
        "--local-dir",
        default=None,
        help="Local TSV directory or pre-built partition directory (defaults to local sample/partitions)",
    )
    p_mcp.add_argument("--hf-repo", default=None, help="Optional Hugging Face Dataset repo ID, e.g. ADOREMOS003/VeriBioKG-PKG25S4")
    p_mcp.add_argument("--store-dir", default=None, help="Local dataset store directory")
    p_mcp.add_argument("--nvme-cache-dir", default=None, help="Optional local NVMe cache directory")
    p_mcp.add_argument("--transport", default="stdio", choices=["stdio", "sse"])
    p_mcp.set_defaults(func=_cmd_mcp_serve)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
