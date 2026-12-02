"""
Verification Proof 2: Exact N[X] How-Provenance Semiring Laws, Non-Idempotent Exponent
Summation (x_t^1 * x_t^1 = x_t^2), Rust/Python Isomorphism, and Homomorphism Parity.
"""

from __future__ import annotations

import math
import logos_semiring as rs

from src.conflict_eval.provenance_separator import (
    HowPolynomial,
    ProvVar,
    ScopeSignature,
    SignedHowElement,
    from_rust_how_polynomial,
    from_rust_signed_element,
)


def test_python_and_rust_semiring_laws_isomorphism() -> None:
    k = 16
    sc1 = ScopeSignature(tax_id=9606, cell_type_id=101, assay_tier=3)
    sc2 = ScopeSignature(tax_id=9606, cell_type_id=101, assay_tier=2)

    py_a = HowPolynomial.from_var(ProvVar(1, "PMID:101", 202501), sc1, weight=0.95, top_k=k)
    py_b = HowPolynomial.from_var(ProvVar(2, "PMID:102", 202502), sc2, weight=0.88, top_k=k)
    py_c = HowPolynomial.from_var(ProvVar(3, "PMID:103", 202503), sc1, weight=0.91, top_k=k)

    rs_a = rs.HowPolynomial.from_var(1, "PMID:101", 202501, 9606, 101, 3, 0.95, k)
    rs_b = rs.HowPolynomial.from_var(2, "PMID:102", 202502, 9606, 101, 2, 0.88, k)
    rs_c = rs.HowPolynomial.from_var(3, "PMID:103", 202503, 9606, 101, 3, 0.91, k)

    # 1. Commutativity & associativity of plus (⊕)
    assert py_a.plus(py_b) == py_b.plus(py_a)
    assert py_a.plus(py_b).plus(py_c) == py_a.plus(py_b.plus(py_c))
    assert from_rust_how_polynomial(rs_a.plus(rs_b), k) == py_a.plus(py_b)

    # 2. Associativity & identity of times (⊗)
    assert py_a.times(HowPolynomial.one(k)) == py_a
    assert HowPolynomial.one(k).times(py_a) == py_a
    assert py_a.times(py_b).times(py_c) == py_a.times(py_b.times(py_c))

    # 3. Left and right distributivity of ⊗ over ⊕
    assert py_a.times(py_b.plus(py_c)) == py_a.times(py_b).plus(py_a.times(py_c))
    assert py_b.plus(py_c).times(py_a) == py_b.times(py_a).plus(py_c.times(py_a))

    rs_dist = rs_a.times(rs_b.plus(rs_c))
    assert from_rust_how_polynomial(rs_dist, k) == py_a.times(py_b.plus(py_c))


def test_cyclic_witness_exponent_summation_xt_squared() -> None:
    """
    Verify x_t^1 * x_t^1 = x_t^2 both directly on polynomials AND across a 2-hop
    self-looping CSR graph traversal (confirming genuine How-provenance N[X] vs Why-sets).
    """
    k = 8
    # Self-loop 0 -> 0 with witness PMID:999999 (triple_id=7)
    g = rs.LogosProvGraph(
        1,
        1,
        [0, 1],
        [0],
        [7],
        ["PMID:999999"],
        [202505],
        [-1],
        [0.9],
        [9606],
        [0],
        [2],
        [0, 1],
        [0],
        [0],
        [202505],
        k,
    )
    h0 = {0: rs.SignedHowElement.one_positive(k)}
    h1 = g.step_hop_sparse(h0, [True], top_k=k)
    h2 = g.step_hop_sparse(h1, [True], top_k=k)

    # (-x_7) * (-x_7) = +(x_7^2)
    py_h2 = from_rust_signed_element(h2[0], top_k=k)
    assert not py_h2.neg.terms
    assert len(py_h2.pos.terms) == 1
    (scope, mono), coeff = next(iter(py_h2.pos.terms.items()))
    assert scope == ScopeSignature(9606, 0, 2)
    assert coeff.count == 1
    assert len(mono) == 1
    var, exponent = mono[0]
    assert var.triple_id == 7
    assert var.source_id == "PMID:999999"
    assert exponent == 2  # Exact N[X] exponent summation!


def test_evaluate_trust_homomorphism_parity_rust_vs_python() -> None:
    k = 32
    weights = {"PMID:A": 0.9, "PMID:B": 0.75, "PMID:C": 0.6}
    trust_fn = lambda v: weights.get(v.source_id, 0.5)

    rs_a = rs.HowPolynomial.from_var(1, "PMID:A", 202501, 9606, 0, 3, 0.9, k)
    rs_b = rs.HowPolynomial.from_var(2, "PMID:B", 202502, 9606, 0, 2, 0.75, k)
    rs_c = rs.HowPolynomial.from_var(3, "PMID:C", 202503, 9606, 0, 3, 0.6, k)

    rs_expr = rs_a.plus(rs_b).times(rs_c).plus(rs_a.times(rs_a))
    py_expr = from_rust_how_polynomial(rs_expr, top_k=k)

    # Check all 4 semiring evaluation modes match between Rust and Python to 1e-12
    for mode in ("tier_weighted", "pure_rplus", "viterbi", "fuzzy_minmax"):
        r_val = rs_expr.eval_polynomial(mode=mode, source_weights=weights, default_trust=0.5)
        p_val = py_expr.eval_polynomial(mode=mode, var_trust_fn=trust_fn)
        assert math.isclose(r_val, p_val, rel_tol=1e-12, abs_tol=1e-12)

    # Verify algebraic homomorphism identity in PureRPlus:
    # eval((A + B) * C) == (eval(A) + eval(B)) * eval(C)
    prod = rs_a.plus(rs_b).times(rs_c)
    lhs = prod.eval_polynomial("pure_rplus", weights, 0.5)
    rhs = (
        rs_a.eval_polynomial("pure_rplus", weights, 0.5)
        + rs_b.eval_polynomial("pure_rplus", weights, 0.5)
    ) * rs_c.eval_polynomial("pure_rplus", weights, 0.5)
    assert math.isclose(lhs, rhs, rel_tol=1e-12, abs_tol=1e-12)

    # Verify dual cancellation-free preservation in SignedHowElement: (+x) + (-x) keeps both!
    pos_el = SignedHowElement(pos=from_rust_how_polynomial(rs_a, k))
    neg_el = SignedHowElement(neg=from_rust_how_polynomial(rs_a, k))
    combined = pos_el.plus(neg_el)
    assert len(combined.pos.terms) == 1
    assert len(combined.neg.terms) == 1
