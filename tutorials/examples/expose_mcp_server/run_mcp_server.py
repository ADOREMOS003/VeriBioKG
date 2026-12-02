"""
Expose BioLogos as a FastMCP Biomedical Tool Server (`tutorials/examples/expose_mcp_server/run_mcp_server.py`).

Modeled after `snap-stanford/Biomni`'s `tutorials/examples/expose_biomni_server/run_mcp_server.py`.
Usage:
    python tutorials/examples/expose_mcp_server/run_mcp_server.py --transport stdio
    python tutorials/examples/expose_mcp_server/run_mcp_server.py --drive-dir "G:/My Drive/LogosKG_Prov"
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Optional

from biologos import (
    BioLogosEngine,
    BiomedicalAPIClient,
    create_biomedical_mcp_server,
)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Launch the BioLogos FastMCP Biomedical Gateway Server"
    )
    parser.add_argument(
        "--drive-dir",
        default=None,
        help="Optional Google Drive root (e.g. G:/My Drive/LogosKG_Prov). Defaults to data/sample_pkg25s4.",
    )
    parser.add_argument(
        "--transport",
        default="stdio",
        choices=["stdio", "sse"],
        help="FastMCP transport protocol",
    )
    args = parser.parse_args()

    api_client = BiomedicalAPIClient()
    engine: Optional[BioLogosEngine] = None
    if args.drive_dir:
        engine = BioLogosEngine.from_drive(drive_dir=args.drive_dir)
        engine.api_client = api_client
    else:
        sample_dir = Path(__file__).resolve().parents[3] / "data" / "sample_pkg25s4"
        if sample_dir.exists():
            engine = BioLogosEngine.from_tsv_dir(sample_dir, api_client=api_client)

    mcp = create_biomedical_mcp_server(api_client=api_client, engine=engine)
    try:
        mcp.run(transport=args.transport)
    finally:
        if engine is not None:
            engine.close()
        api_client.close()


if __name__ == "__main__":
    main()
