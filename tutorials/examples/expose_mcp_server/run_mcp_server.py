"""
Expose VeriBioKG as a FastMCP Biomedical Tool Server (`tutorials/examples/expose_mcp_server/run_mcp_server.py`).

Modeled after `snap-stanford/Biomni`'s `tutorials/examples/expose_biomni_server/run_mcp_server.py`.
Usage:
    python tutorials/examples/expose_mcp_server/run_mcp_server.py --transport stdio
    python tutorials/examples/expose_mcp_server/run_mcp_server.py --local-dir data/partitions/pkg25s4
"""

from __future__ import annotations

import argparse
from typing import Optional

from veribiokg import (
    VeriBioKGEngine,
    BiomedicalAPIClient,
    create_biomedical_mcp_server,
)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Launch the VeriBioKG FastMCP Biomedical Gateway Server"
    )
    parser.add_argument(
        "--local-dir",
        default=None,
        help="Local TSV directory or pre-built partition folder (defaults to local sample/partitions).",
    )
    parser.add_argument(
        "--hf-repo",
        default=None,
        help="Optional Hugging Face Dataset repo ID (e.g. ADOREMOS003/VeriBioKG-PKG25S4).",
    )
    parser.add_argument(
        "--store-dir",
        default=None,
        help="Optional local dataset store directory. Defaults to data/sample_pkg25s4.",
    )
    parser.add_argument(
        "--transport",
        default="stdio",
        choices=["stdio", "sse"],
        help="FastMCP transport protocol",
    )
    args = parser.parse_args()

    api_client = BiomedicalAPIClient()
    engine: Optional[VeriBioKGEngine] = None
    if args.local_dir:
        engine = VeriBioKGEngine.from_local(args.local_dir, api_client=api_client)
    elif args.hf_repo or args.store_dir:
        engine = VeriBioKGEngine.from_hub(repo_id=args.hf_repo, store_dir=args.store_dir)
        engine.api_client = api_client
    else:
        try:
            engine = VeriBioKGEngine.from_local(api_client=api_client)
        except FileNotFoundError:
            engine = None

    mcp = create_biomedical_mcp_server(api_client=api_client, engine=engine)
    try:
        mcp.run(transport=args.transport)
    finally:
        if engine is not None:
            engine.close()
        api_client.close()


if __name__ == "__main__":
    main()
