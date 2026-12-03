"""
Tutorial 01: Quickstart Signed How-Provenance Queries (`tutorials/examples/01_quickstart_provenance.py`).

Demonstrates the ergonomic `biologos` SDK on the committed `data/sample_pkg25s4/` dataset:
  1. Import local Table C TSVs or pre-built shards via `BioLogosEngine.from_local` (or `from_tsv_dir`).
  2. Run a 2-hop query (`rs113488022 -> BRAF -> Dabrafenib`) and print `(P+, P-)` monomials.
  3. Run a 3-hop query (`rs113488022 -> BRAF -> Dabrafenib -> NCT06123456`) and inspect conflict status.
"""

from __future__ import annotations

import json
from pathlib import Path

from biologos import BioLogosEngine, HowPolynomial


def _summarize_poly(poly: HowPolynomial) -> list[dict]:
    items = []
    for (scope, mono), coeff in poly.terms.items():
        factors = [f"{v.source_id}^{e}" if e > 1 else v.source_id for v, e in mono]
        items.append(
            {
                "monomial": " * ".join(factors) if factors else "1",
                "count": coeff.count,
                "max_weight": round(coeff.max_weight, 4),
                "scope": {
                    "tax_id": scope.tax_id,
                    "cell_type_id": scope.cell_type_id,
                    "assay_tier": scope.assay_tier,
                },
            }
        )
    return items


def main() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    sample_dir = repo_root / "data" / "sample_pkg25s4"

    engine = BioLogosEngine.from_local(sample_dir, num_partitions=4)
    try:
        print(
            f"Loaded PKG25S4 sample: {engine.num_entities} entities, "
            f"{engine.total_base_triplets} base triplets across {engine.num_partitions} partitions."
        )

        # 1. 2-hop query: rs113488022 -> BRAF -> Dabrafenib
        res_2hop = engine.query_k_hop_provenance(
            seed_entities=["rs113488022"],
            hops=2,
            target_entity="Dabrafenib",
            allowed_relations_per_hop=[{"activates_kinase"}, {"inhibited_by_drug"}],
        )
        dab_elem = res_2hop.frontier_by_entity["Dabrafenib"]
        print("\n=== 2-Hop Pathway: rs113488022 -> Dabrafenib ===")
        print(f"Elapsed: {res_2hop.elapsed_ms:.3f} ms")
        print("P+ terms:", json.dumps(_summarize_poly(dab_elem.pos), indent=2))
        print("P- terms:", json.dumps(_summarize_poly(dab_elem.neg), indent=2))
        print("Conflict report:", json.dumps(res_2hop.target_conflict_report, indent=2))

        # Note: Sorafenib_Retracted (PMID:38100003, IsRetracted=1) is masked in O(1) by m_valid
        assert "Sorafenib_Retracted" not in res_2hop.frontier_by_entity

        # 2. 3-hop query: rs113488022 -> BRAF -> Dabrafenib -> NCT06123456
        res_3hop = engine.query_k_hop_provenance(
            seed_entities=["rs113488022"],
            hops=3,
            target_entity="NCT06123456",
            allowed_relations_per_hop=[
                {"activates_kinase"},
                {"inhibited_by_drug"},
                {"evaluated_in_trial"},
            ],
        )
        print("\n=== 3-Hop Pathway: rs113488022 -> NCT06123456 ===")
        print(f"Elapsed: {res_3hop.elapsed_ms:.3f} ms")
        print("Conflict report:", json.dumps(res_3hop.target_conflict_report, indent=2))
    finally:
        engine.close()


if __name__ == "__main__":
    main()
