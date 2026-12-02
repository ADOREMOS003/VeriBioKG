from __future__ import annotations
from dataclasses import dataclass, field
from enum import Enum
import math
from typing import Any, Callable, Dict, List, Sequence, Set, Tuple


class ConflictState(str, Enum):
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
    COMPATIBLE = "COMPATIBLE"
    APPARENT_CONFLICT = "APPARENT_CONFLICT"
    SUBSTANTIVE_CONFLICT = "SUBSTANTIVE_CONFLICT"


@dataclass(frozen=True, order=True)
class ScopeSignature:
    tax_id: int = 0        # 9606 = Human, 10090 = Mouse, 0 = Unspecified
    cell_type_id: int = 0  # Cell Ontology / Cellosaurus ID (0 = Unspecified)
    assay_tier: int = 0    # 3 = Phase II/III Trial, 2 = Primary Experimental, 1 = Preprint

    def compose(self, nxt: ScopeSignature) -> ScopeSignature:
        if self.assay_tier == 0:
            tier = nxt.assay_tier
        elif nxt.assay_tier == 0:
            tier = self.assay_tier
        else:
            tier = min(self.assay_tier, nxt.assay_tier)
        return ScopeSignature(
            tax_id=nxt.tax_id if nxt.tax_id != 0 else self.tax_id,
            cell_type_id=nxt.cell_type_id if nxt.cell_type_id != 0 else self.cell_type_id,
            assay_tier=tier,
        )


@dataclass(frozen=True, order=True)
class ProvVar:
    triple_id: int
    source_id: str         # e.g., "PMID:39102411" or "NCT06123456"
    pub_yyyymm: int


# Canonical How-provenance Monomial in N[X]: sorted tuple of (ProvVar, exponent >= 1)
Monomial = Tuple[Tuple[ProvVar, int], ...]


def multiply_monomials(m_a: Monomial, m_b: Monomial) -> Monomial:
    exponents: Dict[ProvVar, int] = dict(m_a)
    for var, exp in m_b:
        exponents[var] = exponents.get(var, 0) + exp
    return tuple(sorted(exponents.items()))


@dataclass(frozen=True)
class PolyCoeff:
    count: int             # Exact N[X] multiplicity (summed under +, multiplied under *)
    max_weight: float      # Viterbi confidence


@dataclass
class HowPolynomial:
    terms: Dict[Tuple[ScopeSignature, Monomial], PolyCoeff] = field(default_factory=dict)
    top_k_per_scope: int = 8

    @classmethod
    def one(cls, top_k: int = 8) -> HowPolynomial:
        return cls(
            terms={(ScopeSignature(), ()): PolyCoeff(count=1, max_weight=1.0)},
            top_k_per_scope=top_k,
        )

    @classmethod
    def from_var(
        cls,
        var: ProvVar,
        scope: ScopeSignature = ScopeSignature(),
        weight: float = 1.0,
        top_k: int = 8,
    ) -> HowPolynomial:
        return cls(
            terms={(scope, ((var, 1),)): PolyCoeff(count=1, max_weight=weight)},
            top_k_per_scope=top_k,
        )

    @staticmethod
    def _prune(
        raw: Dict[Tuple[ScopeSignature, Monomial], PolyCoeff], k: int
    ) -> Dict[Tuple[ScopeSignature, Monomial], PolyCoeff]:
        by_scope: Dict[ScopeSignature, List[Tuple[Monomial, PolyCoeff]]] = {}
        for (scope, mono), coeff in raw.items():
            if coeff.count > 0:
                by_scope.setdefault(scope, []).append((mono, coeff))

        pruned: Dict[Tuple[ScopeSignature, Monomial], PolyCoeff] = {}
        for scope in sorted(by_scope.keys()):
            bucket = sorted(
                by_scope[scope],
                key=lambda item: (-item[1].max_weight, -item[1].count, item[0]),
            )[:k]
            for mono, coeff in bucket:
                pruned[(scope, mono)] = coeff
        return pruned

    def plus(self, other: HowPolynomial) -> HowPolynomial:
        k = max(self.top_k_per_scope, other.top_k_per_scope, 1)
        merged = dict(self.terms)
        for key, rhs in other.terms.items():
            if key in merged:
                lhs = merged[key]
                merged[key] = PolyCoeff(
                    count=lhs.count + rhs.count,
                    max_weight=max(lhs.max_weight, rhs.max_weight),
                )
            else:
                merged[key] = rhs
        return HowPolynomial(terms=self._prune(merged, k), top_k_per_scope=k)

    def times(self, other: HowPolynomial) -> HowPolynomial:
        k = max(self.top_k_per_scope, other.top_k_per_scope, 1)
        if not self.terms or not other.terms:
            return HowPolynomial(terms={}, top_k_per_scope=k)

        raw: Dict[Tuple[ScopeSignature, Monomial], PolyCoeff] = {}
        for (sc_a, m_a), c_a in self.terms.items():
            for (sc_b, m_b), c_b in other.terms.items():
                key = (sc_a.compose(sc_b), multiply_monomials(m_a, m_b))
                prod_c = c_a.count * c_b.count
                prod_w = c_a.max_weight * c_b.max_weight
                if key in raw:
                    prev = raw[key]
                    raw[key] = PolyCoeff(
                        count=prev.count + prod_c,
                        max_weight=max(prev.max_weight, prod_w),
                    )
                else:
                    raw[key] = PolyCoeff(count=prod_c, max_weight=prod_w)
        return HowPolynomial(terms=self._prune(raw, k), top_k_per_scope=k)

    def evaluate_trust(self, var_trust_fn: Callable[[ProvVar], float]) -> float:
        """
        Universal How-semiring homomorphism (Green et al. PODS 2007; PERAG GLOW 2026):
        Evaluates \\sum c_m \\prod_{x \\in m} trust(x)^{exp(x)} in R+.
        """
        total = 0.0
        for (scope, mono), coeff in self.terms.items():
            mono_val = 1.0
            for var, exp in mono:
                mono_val *= var_trust_fn(var) ** exp
            tier_factor = max(scope.assay_tier, 1)
            total += coeff.count * tier_factor * mono_val
        return total

    def eval_polynomial(
        self,
        mode: str = "tier_weighted",
        var_trust_fn: Callable[[ProvVar], float] = lambda _v: 0.9,
    ) -> float:
        """Evaluate polynomial across target semiring homomorphisms without re-traversal."""
        m = mode.lower()
        if m in ("tier_weighted", "tier_weighted_trust", "trust", "perag"):
            return self.evaluate_trust(var_trust_fn)
        if m in ("pure_rplus", "rplus", "algebraic"):
            total = 0.0
            for (_scope, mono), coeff in self.terms.items():
                mono_val = 1.0
                for var, exp in mono:
                    mono_val *= var_trust_fn(var) ** exp
                total += coeff.count * mono_val
            return total
        if m in ("viterbi", "max_product"):
            best = 0.0
            for (_scope, mono), coeff in self.terms.items():
                if coeff.count <= 0:
                    continue
                mono_val = 1.0
                for var, exp in mono:
                    mono_val *= var_trust_fn(var) ** exp
                best = max(best, mono_val)
            return best
        if m in ("fuzzy_minmax", "minmax", "godel"):
            best = 0.0
            for (_scope, mono), coeff in self.terms.items():
                if coeff.count <= 0:
                    continue
                bottleneck = 1.0
                for var, _exp in mono:
                    bottleneck = min(bottleneck, var_trust_fn(var))
                best = max(best, bottleneck)
            return best
        raise ValueError(f"Unsupported evaluation mode: {mode}")


@dataclass
class SignedHowElement:
    pos: HowPolynomial = field(default_factory=HowPolynomial)
    neg: HowPolynomial = field(default_factory=HowPolynomial)

    def plus(self, other: SignedHowElement) -> SignedHowElement:
        return SignedHowElement(
            pos=self.pos.plus(other.pos),
            neg=self.neg.plus(other.neg),
        )

    def times(self, other: SignedHowElement) -> SignedHowElement:
        return SignedHowElement(
            pos=self.pos.times(other.pos).plus(self.neg.times(other.neg)),
            neg=self.pos.times(other.neg).plus(self.neg.times(other.pos)),
        )


def _terms_list_to_how_poly(raw_terms: Sequence[Any], top_k: int = 8) -> HowPolynomial:
    terms: Dict[Tuple[ScopeSignature, Monomial], PolyCoeff] = {}
    for sc_tup, mono_list, coeff_tup in raw_terms:
        scope = ScopeSignature(
            tax_id=int(sc_tup[0]),
            cell_type_id=int(sc_tup[1]),
            assay_tier=int(sc_tup[2]),
        )
        mono: Monomial = tuple(
            sorted(
                (
                    ProvVar(
                        triple_id=int(v_tup[0]),
                        source_id=str(v_tup[1]),
                        pub_yyyymm=int(v_tup[2]),
                    ),
                    int(exp),
                )
                for v_tup, exp in mono_list
            )
        )
        terms[(scope, mono)] = PolyCoeff(
            count=int(coeff_tup[0]), max_weight=float(coeff_tup[1])
        )
    return HowPolynomial(terms=terms, top_k_per_scope=top_k)


def from_rust_how_polynomial(rust_poly: Any, top_k: int = 8) -> HowPolynomial:
    """Convert a PyO3 `logos_semiring.HowPolynomial` into a Python `HowPolynomial`."""
    return _terms_list_to_how_poly(rust_poly.to_terms(), top_k=top_k)


def from_rust_signed_element(rust_elem: Any, top_k: int = 8) -> SignedHowElement:
    """Convert a PyO3 `logos_semiring.SignedHowElement` into a Python `SignedHowElement`."""
    pos_raw, neg_raw = rust_elem.to_terms_pair()
    return SignedHowElement(
        pos=_terms_list_to_how_poly(pos_raw, top_k=top_k),
        neg=_terms_list_to_how_poly(neg_raw, top_k=top_k),
    )


def conflict_shannon_entropy(
    elem: SignedHowElement,
    var_trust_fn: Callable[[ProvVar], float] = lambda _v: 0.9,
) -> float:
    """Binary Shannon entropy in [0, 1] bits over overlapping substantive conflict scores."""
    pos_scopes = {(sc.tax_id, sc.cell_type_id) for (sc, _m) in elem.pos.terms}
    neg_scopes = {(sc.tax_id, sc.cell_type_id) for (sc, _m) in elem.neg.terms}
    if not (pos_scopes & neg_scopes):
        return 0.0
    p_val = elem.pos.evaluate_trust(var_trust_fn)
    n_val = elem.neg.evaluate_trust(var_trust_fn)
    total = p_val + n_val
    if total <= 0.0:
        return 0.0
    p = p_val / total
    if p <= 0.0 or p >= 1.0:
        return 0.0
    return -(p * math.log2(p) + (1.0 - p) * math.log2(1.0 - p))


def separate_and_classify_conflict(
    elem: SignedHowElement,
    var_trust_fn: Callable[[ProvVar], float] = lambda _v: 0.9,
) -> dict:
    """
    Maps SignedHowElement (P+, P-) in N[X]^2 to the 4 operational states of
    Biomedical Evidence Conflicts (arXiv:2611.41125) via PERAG semiring evaluation.
    """
    has_pos = bool(elem.pos.terms)
    has_neg = bool(elem.neg.terms)

    def _sources(poly: HowPolynomial) -> List[str]:
        return sorted({var.source_id for (_sc, mono) in poly.terms for (var, _e) in mono})

    if not has_pos and not has_neg:
        return {
            "state": ConflictState.INSUFFICIENT_EVIDENCE.value,
            "main_conclusion": "Insufficient directed causal evidence in PKG25S4 + G_delta.",
            "supporting_source_ids": [],
            "condition_branches": [],
            "limitations": [],
        }

    if has_pos and not has_neg:
        return {
            "state": ConflictState.COMPATIBLE.value,
            "main_conclusion": "Uncontested positive pathway supported.",
            "supporting_source_ids": _sources(elem.pos),
            "condition_branches": [],
            "limitations": [],
        }

    if has_neg and not has_pos:
        return {
            "state": ConflictState.COMPATIBLE.value,
            "main_conclusion": "Uncontested negative/inhibitory pathway supported.",
            "supporting_source_ids": _sources(elem.neg),
            "condition_branches": [],
            "limitations": [],
        }

    pos_scopes: Set[Tuple[int, int]] = {
        (sc.tax_id, sc.cell_type_id) for (sc, _m) in elem.pos.terms
    }
    neg_scopes: Set[Tuple[int, int]] = {
        (sc.tax_id, sc.cell_type_id) for (sc, _m) in elem.neg.terms
    }
    overlap = pos_scopes & neg_scopes

    if not overlap:
        return {
            "state": ConflictState.APPARENT_CONFLICT.value,
            "main_conclusion": (
                "Apparent (condition-specific) divergence across distinct "
                "species/cell-type contexts."
            ),
            "supporting_source_ids": sorted(set(_sources(elem.pos) + _sources(elem.neg))),
            "condition_branches": [
                {"polarity": "POSITIVE", "contexts": sorted(pos_scopes), "sources": _sources(elem.pos)},
                {"polarity": "NEGATIVE", "contexts": sorted(neg_scopes), "sources": _sources(elem.neg)},
            ],
            "limitations": [],
        }

    pos_score = elem.pos.evaluate_trust(var_trust_fn)
    neg_score = elem.neg.evaluate_trust(var_trust_fn)
    if pos_score >= neg_score:
        dom_label, dom_poly, min_poly = "POSITIVE", elem.pos, elem.neg
    else:
        dom_label, dom_poly, min_poly = "NEGATIVE", elem.neg, elem.pos

    return {
        "state": ConflictState.SUBSTANTIVE_CONFLICT.value,
        "main_conclusion": (
            f"Substantive conflict in shared biological scope {sorted(overlap)}: "
            f"semiring-evaluated evidence favors {dom_label} ({max(pos_score, neg_score):.3f} "
            f"vs {min(pos_score, neg_score):.3f})."
        ),
        "supporting_source_ids": _sources(dom_poly),
        "condition_branches": [],
        "limitations": [
            {
                "opposing_polarity": "NEGATIVE" if dom_label == "POSITIVE" else "POSITIVE",
                "opposing_source_ids": _sources(min_poly),
                "overlapping_contexts": sorted(overlap),
            }
        ],
    }


def compute_macro_f1(y_true: Sequence[str], y_pred: Sequence[str]) -> float:
    """Compute unweighted 4-state Macro-F1 across all `ConflictState` labels."""
    labels = [s.value for s in ConflictState]
    f1_scores: List[float] = []
    for label in labels:
        tp = sum(1 for t, p in zip(y_true, y_pred) if t == label and p == label)
        fp = sum(1 for t, p in zip(y_true, y_pred) if t != label and p == label)
        fn = sum(1 for t, p in zip(y_true, y_pred) if t == label and p != label)
        denom = 2 * tp + fp + fn
        f1_scores.append((2.0 * tp / denom) if denom > 0 else 1.0)
    return sum(f1_scores) / len(labels)
