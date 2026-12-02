//! LogosKG-Prov Core Semiring & Two-Stage Incidence CSR Hop Kernel
//!
//! Generalizes `LARK-NLP-Lab/LogosKG`'s two-stage sparse matrix hop kernel
//! (`H_{k+1} = H_k @ M_sub @ M_obj`, Cheng et al., ACL 2026, CC BY-NC 4.0)
//! to the canonical Dual Signed How-Provenance Polynomial Semiring `(N[X]^+, N[X]^-)`,
//! aligned with `ProvSQL` (`src/semiring/How.h`, Pierre Senellart, MIT) and
//! `PERAG` (GLOW @ ISWC 2026, MIT).
//!
//! Includes Phase-1 Scale Architecture:
//!   - `BitMask`: bitpacked `Vec<u64>` O(1) validity bitmask (8x smaller than `Vec<bool>`)
//!   - `CompactSourceTable`: lossless `u64` tagged encoding for `PMID:*` / `NCT*` with string-pool fallback
//!   - `ColumnarProvGraph`: compressed local-head CSR + flat columnar attributes with lazy edge
//!     materialization, true O(|active|) sparse frontier hops, and hub `beam_width` pruning.

use std::collections::{BTreeMap, BTreeSet, HashMap};

#[cfg(feature = "python")]
mod py_bindings;

/// Biological & modality scope used to separate Apparent vs. Substantive conflicts.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, PartialOrd, Ord, Default)]
pub struct ScopeSignature {
    pub tax_id: u32,       // e.g., 9606 (Human), 10090 (Mouse), 0 (Unspecified)
    pub cell_type_id: u32, // Cell Ontology / Cellosaurus ID (0 = Unspecified)
    pub assay_tier: u8,    // 3 = Phase II/III Trial, 2 = Primary Experimental, 1 = Preprint
}

impl ScopeSignature {
    pub fn compose(self, next: Self) -> Self {
        Self {
            tax_id: if next.tax_id != 0 {
                next.tax_id
            } else {
                self.tax_id
            },
            cell_type_id: if next.cell_type_id != 0 {
                next.cell_type_id
            } else {
                self.cell_type_id
            },
            assay_tier: match (self.assay_tier, next.assay_tier) {
                (0, b) => b,
                (a, 0) => a,
                (a, b) => a.min(b),
            },
        }
    }
}

/// Indeterminate variable x_t in X for How-provenance N[X].
#[derive(Clone, Debug, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub struct ProvVar {
    pub triple_id: u64,
    pub source_id: String, // e.g., "PMID:39102411" or "NCT06123456"
    pub pub_yyyymm: u32,
}

/// Canonical How-provenance Monomial (matching ProvSQL src/semiring/How.h):
/// Ordered map (ProvVar -> exponent >= 1), representing product \prod_i x_i^{e_i}.
/// Empty map represents the multiplicative identity monomial `1`.
pub type Monomial = BTreeMap<ProvVar, u32>;

pub fn multiply_monomials(a: &Monomial, b: &Monomial) -> Monomial {
    let mut out = a.clone();
    for (var, &exp) in b {
        if exp > 0 {
            *out.entry(var.clone()).or_insert(0) += exp;
        }
    }
    out
}

/// Coefficient entry in N[X] paired with continuous trust/Viterbi weight for Top-k ranking.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct PolyCoeff {
    pub count: u64,      // Exact N[X] derivation multiplicity (summed under ⊕, multiplied under ⊗)
    pub max_weight: f64, // Viterbi path confidence under semiring homomorphism
}

/// Target numerical semirings for Green et al. (PODS 2007) / PERAG homomorphism evaluation.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SemiringEvalMode {
    /// Pure algebraic homomorphism into (R+, +, *, 0, 1): \sum_m c_m \prod_{x \in m} v(x)^{exp(x)}
    PureRPlus,
    /// Assay-tier-weighted trust evaluation matching PERAG & provenance_separator.py
    TierWeightedTrust,
    /// Viterbi most-probable derivation semiring ([0, 1], max, *, 0, 1)
    Viterbi,
    /// Fuzzy min-max bottleneck semiring ([0, 1], max, min, 0, 1)
    FuzzyMinMax,
}

/// Canonical How-Provenance Polynomial in N[X], partitioned by ScopeSignature.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct HowPolynomial {
    pub terms: BTreeMap<(ScopeSignature, Monomial), PolyCoeff>,
    pub top_k_per_scope: usize,
}

impl HowPolynomial {
    pub fn zero(top_k: usize) -> Self {
        Self {
            terms: BTreeMap::new(),
            top_k_per_scope: top_k.max(1),
        }
    }

    /// Multiplicative identity `1` in N[X]: empty monomial with count = 1, weight = 1.0.
    pub fn one(top_k: usize) -> Self {
        let mut terms = BTreeMap::new();
        terms.insert(
            (ScopeSignature::default(), BTreeMap::new()),
            PolyCoeff {
                count: 1,
                max_weight: 1.0,
            },
        );
        Self {
            terms,
            top_k_per_scope: top_k.max(1),
        }
    }

    /// Atomic provenance generator `x_t` in N[X] with exponent 1 and count 1.
    pub fn from_var(var: ProvVar, scope: ScopeSignature, weight: f64, top_k: usize) -> Self {
        let mut mono = BTreeMap::new();
        mono.insert(var, 1);
        let mut terms = BTreeMap::new();
        terms.insert(
            (scope, mono),
            PolyCoeff {
                count: 1,
                max_weight: weight,
            },
        );
        Self {
            terms,
            top_k_per_scope: top_k.max(1),
        }
    }

    pub fn is_zero(&self) -> bool {
        self.terms.is_empty()
    }

    pub fn max_viterbi_weight(&self) -> f64 {
        self.terms
            .values()
            .map(|c| c.max_weight)
            .fold(0.0_f64, f64::max)
    }

    pub fn total_derivation_count(&self) -> u64 {
        self.terms
            .values()
            .fold(0_u64, |acc, c| acc.saturating_add(c.count))
    }

    /// Canonical N[X] addition (⊕): coefficient-wise sum of identical (scope, monomial) keys,
    /// followed by deterministic Top-k pruning within each biological ScopeSignature bucket.
    pub fn plus(&self, other: &Self) -> Self {
        if self.is_zero() {
            return other.clone();
        }
        if other.is_zero() {
            return self.clone();
        }
        let k = self.top_k_per_scope.max(other.top_k_per_scope).max(1);
        let mut merged = self.terms.clone();

        for (key, rhs) in &other.terms {
            merged
                .entry(key.clone())
                .and_modify(|lhs| {
                    lhs.count = lhs.count.saturating_add(rhs.count);
                    if rhs.max_weight > lhs.max_weight {
                        lhs.max_weight = rhs.max_weight;
                    }
                })
                .or_insert(*rhs);
        }

        Self {
            terms: Self::prune_per_scope(merged, k),
            top_k_per_scope: k,
        }
    }

    /// Canonical N[X] Cauchy multiplication (⊗): sums variable exponents and multiplies counts.
    pub fn times(&self, other: &Self) -> Self {
        let k = self.top_k_per_scope.max(other.top_k_per_scope).max(1);
        if self.is_zero() || other.is_zero() {
            return Self::zero(k);
        }

        let mut raw: BTreeMap<(ScopeSignature, Monomial), PolyCoeff> = BTreeMap::new();
        for ((scope_a, mono_a), coeff_a) in &self.terms {
            for ((scope_b, mono_b), coeff_b) in &other.terms {
                let prod_scope = scope_a.compose(*scope_b);
                let prod_mono = multiply_monomials(mono_a, mono_b);
                let prod_count = coeff_a.count.saturating_mul(coeff_b.count);
                let prod_weight = coeff_a.max_weight * coeff_b.max_weight;

                raw.entry((prod_scope, prod_mono))
                    .and_modify(|c| {
                        c.count = c.count.saturating_add(prod_count);
                        if prod_weight > c.max_weight {
                            c.max_weight = prod_weight;
                        }
                    })
                    .or_insert(PolyCoeff {
                        count: prod_count,
                        max_weight: prod_weight,
                    });
            }
        }

        Self {
            terms: Self::prune_per_scope(raw, k),
            top_k_per_scope: k,
        }
    }

    /// Universal How-semiring homomorphism (Green et al. PODS 2007 Theorem 3.1; PERAG GLOW 2026):
    /// Evaluates \sum c_m * max(assay_tier, 1) * \prod_{x \in m} trust(x)^{exp(x)} in R+.
    pub fn evaluate_trust<F>(&self, var_trust_fn: F) -> f64
    where
        F: Fn(&ProvVar) -> f64,
    {
        self.eval_polynomial_with(SemiringEvalMode::TierWeightedTrust, var_trust_fn)
    }

    /// Evaluates this How-polynomial under any target semiring homomorphism without re-traversing.
    pub fn eval_polynomial_with<F>(&self, mode: SemiringEvalMode, var_trust_fn: F) -> f64
    where
        F: Fn(&ProvVar) -> f64,
    {
        match mode {
            SemiringEvalMode::PureRPlus => {
                let mut total = 0.0;
                for ((_scope, mono), coeff) in &self.terms {
                    let mut mono_val = 1.0_f64;
                    for (var, &exp) in mono {
                        mono_val *= var_trust_fn(var).powi(exp as i32);
                    }
                    total += (coeff.count as f64) * mono_val;
                }
                total
            }
            SemiringEvalMode::TierWeightedTrust => {
                let mut total = 0.0;
                for ((scope, mono), coeff) in &self.terms {
                    let mut mono_val = 1.0_f64;
                    for (var, &exp) in mono {
                        mono_val *= var_trust_fn(var).powi(exp as i32);
                    }
                    let tier_factor = (scope.assay_tier.max(1)) as f64;
                    total += (coeff.count as f64) * tier_factor * mono_val;
                }
                total
            }
            SemiringEvalMode::Viterbi => {
                let mut best = 0.0_f64;
                for ((_scope, mono), coeff) in &self.terms {
                    if coeff.count == 0 {
                        continue;
                    }
                    let mut mono_val = 1.0_f64;
                    for (var, &exp) in mono {
                        mono_val *= var_trust_fn(var).powi(exp as i32);
                    }
                    if mono_val > best {
                        best = mono_val;
                    }
                }
                best
            }
            SemiringEvalMode::FuzzyMinMax => {
                let mut best = 0.0_f64;
                for ((_scope, mono), coeff) in &self.terms {
                    if coeff.count == 0 {
                        continue;
                    }
                    let mut bottleneck = 1.0_f64;
                    for (var, _exp) in mono {
                        let v = var_trust_fn(var);
                        if v < bottleneck {
                            bottleneck = v;
                        }
                    }
                    if bottleneck > best {
                        best = bottleneck;
                    }
                }
                best
            }
        }
    }

    pub fn latest_pub_yyyymm(&self) -> Option<u32> {
        let mut latest: Option<u32> = None;
        for ((_sc, mono), _c) in &self.terms {
            for var in mono.keys() {
                latest = Some(match latest {
                    Some(prev) => prev.max(var.pub_yyyymm),
                    None => var.pub_yyyymm,
                });
            }
        }
        latest
    }

    pub fn max_assay_tier(&self) -> u8 {
        self.terms
            .keys()
            .map(|(sc, _)| sc.assay_tier)
            .max()
            .unwrap_or(0)
    }

    fn prune_per_scope(
        map: BTreeMap<(ScopeSignature, Monomial), PolyCoeff>,
        k: usize,
    ) -> BTreeMap<(ScopeSignature, Monomial), PolyCoeff> {
        let mut by_scope: BTreeMap<ScopeSignature, Vec<(Monomial, PolyCoeff)>> = BTreeMap::new();
        for ((scope, mono), coeff) in map {
            if coeff.count > 0 {
                by_scope.entry(scope).or_default().push((mono, coeff));
            }
        }

        let mut pruned = BTreeMap::new();
        for (scope, mut bucket) in by_scope {
            bucket.sort_by(|(m_a, c_a), (m_b, c_b)| {
                c_b.max_weight
                    .total_cmp(&c_a.max_weight)
                    .then_with(|| c_b.count.cmp(&c_a.count))
                    .then_with(|| m_a.cmp(m_b))
            });
            bucket.truncate(k);
            for (mono, coeff) in bucket {
                pruned.insert((scope, mono), coeff);
            }
        }
        pruned
    }
}

/// Dual Signed How-Provenance Element (P+, P-) in N[X]^2.
/// Preserves positive and negative causal derivations without cancellation.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct SignedHowElement {
    pub pos: HowPolynomial,
    pub neg: HowPolynomial,
}

impl SignedHowElement {
    pub fn zero(top_k: usize) -> Self {
        Self {
            pos: HowPolynomial::zero(top_k),
            neg: HowPolynomial::zero(top_k),
        }
    }

    pub fn one_positive(top_k: usize) -> Self {
        Self {
            pos: HowPolynomial::one(top_k),
            neg: HowPolynomial::zero(top_k),
        }
    }

    pub fn from_signed_var(
        var: ProvVar,
        sign: i8,
        scope: ScopeSignature,
        weight: f64,
        top_k: usize,
    ) -> Self {
        let poly = HowPolynomial::from_var(var, scope, weight, top_k);
        if sign >= 0 {
            Self {
                pos: poly,
                neg: HowPolynomial::zero(top_k),
            }
        } else {
            Self {
                pos: HowPolynomial::zero(top_k),
                neg: poly,
            }
        }
    }

    pub fn is_zero(&self) -> bool {
        self.pos.is_zero() && self.neg.is_zero()
    }

    pub fn max_viterbi_weight(&self) -> f64 {
        self.pos
            .max_viterbi_weight()
            .max(self.neg.max_viterbi_weight())
    }

    pub fn total_derivation_count(&self) -> u64 {
        self.pos
            .total_derivation_count()
            .saturating_add(self.neg.total_derivation_count())
    }

    pub fn plus(&self, other: &Self) -> Self {
        Self {
            pos: self.pos.plus(&other.pos),
            neg: self.neg.plus(&other.neg),
        }
    }

    /// Signed convolution: (+ * + = +), (- * - = +), (+ * - = -), (- * + = -)
    pub fn times(&self, other: &Self) -> Self {
        let pos = self.pos.times(&other.pos).plus(&self.neg.times(&other.neg));
        let neg = self.pos.times(&other.neg).plus(&self.neg.times(&other.pos));
        Self { pos, neg }
    }
}

// =============================================================================
// Phase 1 Scale Primitives: BitMask, CompactSourceTable & ColumnarProvGraph
// =============================================================================

/// Bitpacked `u64` validity bitmask (8x smaller than `Vec<bool>`, cache-line friendly).
#[derive(Clone, Debug, Default)]
pub struct BitMask {
    words: Vec<u64>,
    len: usize,
}

impl BitMask {
    pub fn all_ones(len: usize) -> Self {
        let n_words = len.div_ceil(64);
        Self {
            words: vec![!0_u64; n_words],
            len,
        }
    }

    pub fn from_u8_flags(flags: &[u8]) -> Self {
        let n_words = flags.len().div_ceil(64);
        let mut words = vec![0_u64; n_words];
        for (i, &b) in flags.iter().enumerate() {
            if b != 0 {
                words[i >> 6] |= 1_u64 << (i & 63);
            }
        }
        Self {
            words,
            len: flags.len(),
        }
    }

    pub fn from_bools(flags: &[bool]) -> Self {
        let n_words = flags.len().div_ceil(64);
        let mut words = vec![0_u64; n_words];
        for (i, &b) in flags.iter().enumerate() {
            if b {
                words[i >> 6] |= 1_u64 << (i & 63);
            }
        }
        Self {
            words,
            len: flags.len(),
        }
    }

    #[inline]
    pub fn len(&self) -> usize {
        self.len
    }

    #[inline]
    pub fn is_empty(&self) -> bool {
        self.len == 0
    }

    #[inline]
    pub fn get(&self, idx: usize) -> bool {
        if idx >= self.len {
            return false;
        }
        ((self.words[idx >> 6] >> (idx & 63)) & 1) != 0
    }

    #[inline]
    pub fn set(&mut self, idx: usize, val: bool) {
        if idx >= self.len {
            return;
        }
        if val {
            self.words[idx >> 6] |= 1_u64 << (idx & 63);
        } else {
            self.words[idx >> 6] &= !(1_u64 << (idx & 63));
        }
    }
}

const TAG_PMID: u64 = 1_u64 << 56;
const TAG_NCT8: u64 = 2_u64 << 56;
const TAG_POOL: u64 = 0xFF_u64 << 56;
const PAYLOAD_MASK: u64 = (1_u64 << 56) - 1;

/// Lossless `u64` compact encoder for biomedical provenance source IDs (`PMID:*`, `NCT*`, etc.).
/// Standard `PMID:<u56>` and 8-digit `NCT########` IDs require zero heap strings!
#[derive(Clone, Debug, Default)]
pub struct CompactSourceTable {
    pool: Vec<String>,
    pool_lookup: HashMap<String, u64>,
}

impl CompactSourceTable {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn encode(&mut self, s: &str) -> u64 {
        if let Some(code) = Self::try_encode_inline(s) {
            return code;
        }
        if let Some(&idx) = self.pool_lookup.get(s) {
            return TAG_POOL | idx;
        }
        let idx = self.pool.len() as u64;
        self.pool.push(s.to_string());
        self.pool_lookup.insert(s.to_string(), idx);
        TAG_POOL | idx
    }

    pub fn lookup_code(&self, s: &str) -> Option<u64> {
        if let Some(code) = Self::try_encode_inline(s) {
            return Some(code);
        }
        self.pool_lookup.get(s).map(|&idx| TAG_POOL | idx)
    }

    #[inline]
    fn try_encode_inline(s: &str) -> Option<u64> {
        if let Some(rest) = s.strip_prefix("PMID:") {
            if !rest.is_empty() && (rest == "0" || !rest.starts_with('0')) {
                if let Ok(num) = rest.parse::<u64>() {
                    if num <= PAYLOAD_MASK {
                        return Some(TAG_PMID | num);
                    }
                }
            }
        } else if let Some(rest) = s.strip_prefix("NCT") {
            if rest.len() == 8 && rest.bytes().all(|b| b.is_ascii_digit()) {
                if let Ok(num) = rest.parse::<u64>() {
                    if num <= PAYLOAD_MASK {
                        return Some(TAG_NCT8 | num);
                    }
                }
            }
        }
        None
    }

    pub fn decode(&self, code: u64) -> String {
        let tag = code & (0xFF_u64 << 56);
        let payload = code & PAYLOAD_MASK;
        if tag == TAG_PMID {
            format!("PMID:{}", payload)
        } else if tag == TAG_NCT8 {
            format!("NCT{:08}", payload)
        } else {
            self.pool
                .get(payload as usize)
                .cloned()
                .unwrap_or_else(|| "UNKNOWN:0".to_string())
        }
    }
}

/// Deterministic hub-aware frontier beam pruning (`O(|frontier| log |frontier|)`).
/// Ranks candidate entities by `max_viterbi_weight / ln(e + out_degree)` so generic
/// high-degree hubs (`Homo_sapiens`, `TP53`) do not crowd out specific pathways.
pub fn prune_sparse_frontier_beam<F>(
    frontier: BTreeMap<usize, SignedHowElement>,
    beam_width: usize,
    degree_fn: F,
) -> BTreeMap<usize, SignedHowElement>
where
    F: Fn(usize) -> usize,
{
    if beam_width == 0 || frontier.len() <= beam_width {
        return frontier;
    }

    let euler = std::f64::consts::E;
    let mut scored: Vec<(f64, u64, usize, SignedHowElement)> = frontier
        .into_iter()
        .map(|(ent_id, elem)| {
            let deg = degree_fn(ent_id) as f64;
            let score = elem.max_viterbi_weight() / (euler + deg).ln();
            let count = elem.total_derivation_count();
            (score, count, ent_id, elem)
        })
        .collect();

    scored.sort_by(|a, b| {
        b.0.total_cmp(&a.0)
            .then_with(|| b.1.cmp(&a.1))
            .then_with(|| a.2.cmp(&b.2))
    });
    scored.truncate(beam_width);

    let mut out = BTreeMap::new();
    for (_sc, _cnt, ent_id, elem) in scored {
        out.insert(ent_id, elem);
    }
    out
}

/// Billion-Edge Scale Columnar Partition Graph:
///   - Stores compressed `local_heads` (`u32`) + `local_sub_indptr` (`usize`) instead of
///     dense `O(|E|)` row pointers per shard (shrinking shard `indptr` memory by `P`x).
///   - Stores flat primitive columns (`signs`, `weights`, `tax_ids`, `cell_ids`, `assay_tiers`,
///     `source_codes`, `pub_yyyymm`) and constructs `SignedHowElement` LAZILY only on active rows.
///   - Executes hops over sparse `BTreeMap<usize, SignedHowElement>` with ZERO `O(|E|)` vectors.
#[derive(Clone, Debug)]
pub struct ColumnarProvGraph {
    pub num_entities: usize,
    pub num_triplets: usize,
    // Compressed subject CSR: sorted unique active head entity IDs in this partition
    pub local_heads: Vec<u32>,
    pub local_sub_indptr: Vec<usize>,
    pub sub_triplet_indices: Vec<u32>,
    // Object CSR (triplet t -> tail entity IDs)
    pub obj_indptr: Vec<usize>,
    pub obj_entity_indices: Vec<u32>,
    // Flat triplet metadata columns (length = num_triplets)
    pub rel_ids: Vec<u32>,
    pub triple_ids: Vec<u64>,
    pub source_codes: Vec<u64>,
    pub source_table: CompactSourceTable,
    pub pub_yyyymm: Vec<u32>,
    pub signs: Vec<i8>,
    pub weights: Vec<f64>,
    pub tax_ids: Vec<u32>,
    pub cell_ids: Vec<u32>,
    pub assay_tiers: Vec<u8>,
    // Bitpacked base + dynamic retraction validity mask (length = num_triplets)
    pub valid_bits: BitMask,
}

impl ColumnarProvGraph {
    #[inline]
    pub fn out_degree(&self, ent_id: usize) -> usize {
        if let Ok(pos) = self.local_heads.binary_search(&(ent_id as u32)) {
            self.local_sub_indptr[pos + 1] - self.local_sub_indptr[pos]
        } else {
            0
        }
    }

    /// Clear `valid_bits` in O(nnz) for any newly retracted `source_id` strings.
    pub fn mask_retracted_sources(&mut self, retracted: &[String]) -> usize {
        let mut target_codes = BTreeSet::new();
        for s in retracted {
            if let Some(code) = self.source_table.lookup_code(s) {
                target_codes.insert(code);
            }
        }
        if target_codes.is_empty() {
            return 0;
        }
        let mut cleared = 0;
        for (t_idx, &code) in self.source_codes.iter().enumerate() {
            if target_codes.contains(&code) && self.valid_bits.get(t_idx) {
                self.valid_bits.set(t_idx, false);
                cleared += 1;
            }
        }
        cleared
    }

    #[inline]
    fn materialize_triplet_weight(&self, t_idx: usize, top_k: usize) -> SignedHowElement {
        let var = ProvVar {
            triple_id: self.triple_ids[t_idx],
            source_id: self.source_table.decode(self.source_codes[t_idx]),
            pub_yyyymm: self.pub_yyyymm[t_idx],
        };
        let scope = ScopeSignature {
            tax_id: self.tax_ids[t_idx],
            cell_type_id: self.cell_ids[t_idx],
            assay_tier: self.assay_tiers[t_idx],
        };
        SignedHowElement::from_signed_var(
            var,
            self.signs[t_idx],
            scope,
            self.weights[t_idx],
            top_k,
        )
    }

    /// True O(|active|) two-stage sparse hop (`H_k @ M_sub @ M_obj`) with lazy edge materialization,
    /// bitpacked O(1) validity checking, query-time `masked_sources` filtering, and optional `beam_width`.
    pub fn step_hop_sparse(
        &self,
        active_frontier: &BTreeMap<usize, SignedHowElement>,
        masked_sources: Option<&[String]>,
        allowed_rels: Option<&[bool]>,
        cutoff_yyyymm: Option<u32>,
        top_k: usize,
        beam_width: Option<usize>,
    ) -> BTreeMap<usize, SignedHowElement> {
        if self.num_triplets == 0 || active_frontier.is_empty() || self.local_heads.is_empty() {
            return BTreeMap::new();
        }

        let excluded_codes: Option<BTreeSet<u64>> = masked_sources.map(|srcs| {
            srcs.iter()
                .filter_map(|s| self.source_table.lookup_code(s))
                .collect()
        });

        // Stage 1: Sparse Entity Frontier -> Sparse Active Triplet Map (T_k = H_k @ M_sub)
        let mut active_triplets: BTreeMap<usize, SignedHowElement> = BTreeMap::new();
        for (&ent_id, h_elem) in active_frontier {
            if h_elem.is_zero() {
                continue;
            }
            let Ok(local_row) = self.local_heads.binary_search(&(ent_id as u32)) else {
                continue;
            };
            let start = self.local_sub_indptr[local_row];
            let end = self.local_sub_indptr[local_row + 1];

            for ptr in start..end {
                let t_idx = self.sub_triplet_indices[ptr] as usize;
                if !self.valid_bits.get(t_idx) {
                    continue;
                }
                if let Some(cutoff) = cutoff_yyyymm {
                    let dt = self.pub_yyyymm[t_idx];
                    if dt == 0 || dt > cutoff {
                        continue;
                    }
                }
                if let Some(rel_mask) = allowed_rels {
                    let r_id = self.rel_ids[t_idx] as usize;
                    if r_id >= rel_mask.len() || !rel_mask[r_id] {
                        continue;
                    }
                }
                if let Some(ref ex) = excluded_codes {
                    if !ex.is_empty() && ex.contains(&self.source_codes[t_idx]) {
                        continue;
                    }
                }

                let edge_elem = self.materialize_triplet_weight(t_idx, top_k);
                let contrib = h_elem.times(&edge_elem);
                if !contrib.is_zero() {
                    active_triplets
                        .entry(t_idx)
                        .and_modify(|cur| *cur = cur.plus(&contrib))
                        .or_insert(contrib);
                }
            }
        }

        // Stage 2: Sparse Active Triplet Map -> Sparse Next Frontier (H_{k+1} = T_k @ M_obj)
        let mut next_frontier: BTreeMap<usize, SignedHowElement> = BTreeMap::new();
        for (t_idx, t_elem) in active_triplets {
            for ptr in self.obj_indptr[t_idx]..self.obj_indptr[t_idx + 1] {
                let tail_ent = self.obj_entity_indices[ptr] as usize;
                next_frontier
                    .entry(tail_ent)
                    .and_modify(|cur| *cur = cur.plus(&t_elem))
                    .or_insert_with(|| t_elem.clone());
            }
        }

        if let Some(bw) = beam_width {
            prune_sparse_frontier_beam(next_frontier, bw, |eid| self.out_degree(eid))
        } else {
            next_frontier
        }
    }
}

// =============================================================================
// Original Reference LogosProvGraph (Preserved 100% for Reference Compatibility)
// =============================================================================

/// LogosKG Aligned Incidence Topology (`LARK-NLP-Lab/LogosKG`):
///   - `sub_matrix`: |E| x |T| CSR mapping head entities -> triplet indices (carries x_t, sign, weight, scope)
///   - `obj_matrix`: |T| x |E| CSR mapping triplet indices -> tail entities
///   - `rel_ids`:    |T| array mapping each triplet index t -> relation_id
/// Hop Kernel: H_{k+1} = (H_k @ sub_matrix) @ obj_matrix
#[derive(Clone, Debug)]
pub struct LogosProvGraph {
    pub num_entities: usize,
    pub num_triplets: usize,
    // sub_matrix CSR (rows = entities, cols = triplet indices t)
    pub sub_indptr: Vec<usize>,
    pub sub_triplet_indices: Vec<usize>,
    pub sub_edge_weights: Vec<SignedHowElement>,
    // obj_matrix CSR (rows = triplet indices t, cols = tail entity indices)
    pub obj_indptr: Vec<usize>,
    pub obj_entity_indices: Vec<usize>,
    // rel_matrix compact index (triplet t -> relation type id)
    pub rel_ids: Vec<u32>,
    // publication timestamp per triplet index t (YYYYMM) for O(1) temporal cutoff checks
    pub triplet_pub_yyyymm: Vec<u32>,
}

impl LogosProvGraph {
    /// Executes one exact LogosKG hop: H_{k+1} = H_k @ M_sub @ M_obj
    /// `valid_triplet_mask` masks retracted/post-T_0/benchmark PMIDs in O(1) without CSR rebuild.
    pub fn step_hop(
        &self,
        frontier_h: &[SignedHowElement],
        valid_triplet_mask: &[bool],
        allowed_rels: Option<&[bool]>,
        top_k: usize,
    ) -> Vec<SignedHowElement> {
        self.step_hop_with_cutoff(frontier_h, valid_triplet_mask, allowed_rels, None, top_k)
    }

    /// Sparse-frontier accelerated exact two-stage LogosKG hop with optional O(1) `cutoff_yyyymm`.
    pub fn step_hop_with_cutoff(
        &self,
        frontier_h: &[SignedHowElement],
        valid_triplet_mask: &[bool],
        allowed_rels: Option<&[bool]>,
        cutoff_yyyymm: Option<u32>,
        top_k: usize,
    ) -> Vec<SignedHowElement> {
        assert_eq!(frontier_h.len(), self.num_entities);
        assert_eq!(valid_triplet_mask.len(), self.num_triplets);

        if self.num_triplets == 0 || self.num_entities == 0 {
            return vec![SignedHowElement::zero(top_k); self.num_entities];
        }

        // Stage 1: Entity Frontier -> Active Triplet Vector (T_k = H_k @ M_sub)
        let mut active_triplets: BTreeMap<usize, SignedHowElement> = BTreeMap::new();
        for (ent_id, h_elem) in frontier_h.iter().enumerate() {
            if h_elem.is_zero() {
                continue;
            }
            for ptr in self.sub_indptr[ent_id]..self.sub_indptr[ent_id + 1] {
                let t_idx = self.sub_triplet_indices[ptr];
                if !valid_triplet_mask[t_idx] {
                    continue;
                }
                if let Some(cutoff) = cutoff_yyyymm {
                    let pub_dt = self.triplet_pub_yyyymm.get(t_idx).copied().unwrap_or(0);
                    if pub_dt == 0 || pub_dt > cutoff {
                        continue;
                    }
                }
                if let Some(rel_mask) = allowed_rels {
                    let r_id = self.rel_ids[t_idx] as usize;
                    if r_id >= rel_mask.len() || !rel_mask[r_id] {
                        continue;
                    }
                }
                let contrib = h_elem.times(&self.sub_edge_weights[ptr]);
                if !contrib.is_zero() {
                    active_triplets
                        .entry(t_idx)
                        .and_modify(|cur| *cur = cur.plus(&contrib))
                        .or_insert(contrib);
                }
            }
        }

        // Stage 2: Active Triplet Vector -> Next Entity Frontier (H_{k+1} = T_k @ M_obj)
        let mut next_h = vec![SignedHowElement::zero(top_k); self.num_entities];
        for (t_idx, t_elem) in active_triplets {
            for ptr in self.obj_indptr[t_idx]..self.obj_indptr[t_idx + 1] {
                let tail_ent = self.obj_entity_indices[ptr];
                next_h[tail_ent] = next_h[tail_ent].plus(&t_elem);
            }
        }
        next_h
    }

    /// True O(|active|) sparse hop on `LogosProvGraph` (no O(|E|) vector allocation).
    pub fn step_hop_sparse_map(
        &self,
        active_frontier: &BTreeMap<usize, SignedHowElement>,
        valid_triplet_mask: &[bool],
        allowed_rels: Option<&[bool]>,
        cutoff_yyyymm: Option<u32>,
        _top_k: usize,
        beam_width: Option<usize>,
    ) -> BTreeMap<usize, SignedHowElement> {
        assert_eq!(valid_triplet_mask.len(), self.num_triplets);
        if self.num_triplets == 0 || active_frontier.is_empty() {
            return BTreeMap::new();
        }

        let mut active_triplets: BTreeMap<usize, SignedHowElement> = BTreeMap::new();
        for (&ent_id, h_elem) in active_frontier {
            if ent_id >= self.num_entities || h_elem.is_zero() {
                continue;
            }
            for ptr in self.sub_indptr[ent_id]..self.sub_indptr[ent_id + 1] {
                let t_idx = self.sub_triplet_indices[ptr];
                if !valid_triplet_mask[t_idx] {
                    continue;
                }
                if let Some(cutoff) = cutoff_yyyymm {
                    let pub_dt = self.triplet_pub_yyyymm.get(t_idx).copied().unwrap_or(0);
                    if pub_dt == 0 || pub_dt > cutoff {
                        continue;
                    }
                }
                if let Some(rel_mask) = allowed_rels {
                    let r_id = self.rel_ids[t_idx] as usize;
                    if r_id >= rel_mask.len() || !rel_mask[r_id] {
                        continue;
                    }
                }
                let contrib = h_elem.times(&self.sub_edge_weights[ptr]);
                if !contrib.is_zero() {
                    active_triplets
                        .entry(t_idx)
                        .and_modify(|cur| *cur = cur.plus(&contrib))
                        .or_insert(contrib);
                }
            }
        }

        let mut next_frontier: BTreeMap<usize, SignedHowElement> = BTreeMap::new();
        for (t_idx, t_elem) in active_triplets {
            for ptr in self.obj_indptr[t_idx]..self.obj_indptr[t_idx + 1] {
                let tail_ent = self.obj_entity_indices[ptr];
                next_frontier
                    .entry(tail_ent)
                    .and_modify(|cur| *cur = cur.plus(&t_elem))
                    .or_insert_with(|| t_elem.clone());
            }
        }

        if let Some(bw) = beam_width {
            prune_sparse_frontier_beam(next_frontier, bw, |eid| {
                if eid < self.num_entities {
                    self.sub_indptr[eid + 1] - self.sub_indptr[eid]
                } else {
                    0
                }
            })
        } else {
            next_frontier
        }
    }

    /// Projects a SignedHowElement frontier to the Boolean semiring ({false, true}, |, &)
    /// to verify Jaccard = 1.00 reachability parity against `LARK-NLP-Lab/LogosKG`.
    pub fn project_boolean(frontier_h: &[SignedHowElement]) -> Vec<bool> {
        frontier_h.iter().map(|e| !e.is_zero()).collect()
    }
}

/// Bilinear Base + Read-Through Delta Hop Kernel:
///   T_k = (H_k ⊗ M_{sub, base}) ⊕ (H_k ⊗ M_{sub, delta})
///   H_{k+1} = (T_k ⊗ M_{obj, base}) ⊕ (T_k ⊗ M_{obj, delta})
pub fn step_bilinear_hop(
    frontier_h: &[SignedHowElement],
    base_shards: &[(&LogosProvGraph, &[bool])],
    delta_shard: Option<(&LogosProvGraph, &[bool])>,
    allowed_rels: Option<&[bool]>,
    cutoff_yyyymm: Option<u32>,
    top_k: usize,
) -> Vec<SignedHowElement> {
    let num_entities = frontier_h.len();
    let mut combined = vec![SignedHowElement::zero(top_k); num_entities];

    for (base_graph, base_mask) in base_shards {
        let part_next = base_graph.step_hop_with_cutoff(
            frontier_h,
            base_mask,
            allowed_rels,
            cutoff_yyyymm,
            top_k,
        );
        for ent_id in 0..num_entities {
            if !part_next[ent_id].is_zero() {
                combined[ent_id] = combined[ent_id].plus(&part_next[ent_id]);
            }
        }
    }

    if let Some((d_graph, d_mask)) = delta_shard {
        let delta_next = d_graph.step_hop_with_cutoff(
            frontier_h,
            d_mask,
            allowed_rels,
            cutoff_yyyymm,
            top_k,
        );
        for ent_id in 0..num_entities {
            if !delta_next[ent_id].is_zero() {
                combined[ent_id] = combined[ent_id].plus(&delta_next[ent_id]);
            }
        }
    }

    combined
}

#[cfg(test)]
mod tests {
    use super::*;

    fn var(id: u64, src: &str, ym: u32) -> ProvVar {
        ProvVar {
            triple_id: id,
            source_id: src.to_string(),
            pub_yyyymm: ym,
        }
    }

    #[test]
    fn test_semiring_laws_commutativity_associativity_distributivity() {
        let k = 16;
        let sc = ScopeSignature {
            tax_id: 9606,
            cell_type_id: 0,
            assay_tier: 2,
        };
        let a = HowPolynomial::from_var(var(1, "PMID:1001", 202401), sc, 0.9, k);
        let b = HowPolynomial::from_var(var(2, "PMID:1002", 202402), sc, 0.85, k);
        let c = HowPolynomial::from_var(var(3, "PMID:1003", 202403), sc, 0.8, k);
        let zero = HowPolynomial::zero(k);
        let one = HowPolynomial::one(k);

        assert_eq!(a.plus(&zero), a);
        assert_eq!(zero.plus(&a), a);
        assert_eq!(a.plus(&b), b.plus(&a));
        assert_eq!(a.plus(&b).plus(&c), a.plus(&b.plus(&c)));

        assert_eq!(a.times(&one), a);
        assert_eq!(one.times(&a), a);
        assert!(a.times(&zero).is_zero());
        assert!(zero.times(&a).is_zero());
        assert_eq!(a.times(&b).times(&c), a.times(&b.times(&c)));

        let lhs = a.times(&b.plus(&c));
        let rhs = a.times(&b).plus(&a.times(&c));
        assert_eq!(lhs, rhs);
    }

    #[test]
    fn test_how_provenance_exponent_summation_not_idempotent() {
        let k = 16;
        let sc = ScopeSignature::default();
        let x1 = var(42, "PMID:39102411", 202506);
        let p = HowPolynomial::from_var(x1.clone(), sc, 0.9, k);

        let sq = p.times(&p);
        assert_eq!(sq.terms.len(), 1);
        let ((_, mono), coeff) = sq.terms.iter().next().unwrap();
        assert_eq!(mono.get(&x1), Some(&2));
        assert_eq!(coeff.count, 1);

        let two_p = p.plus(&p);
        let prod = two_p.times(&p);
        let ((_, mono2), coeff2) = prod.terms.iter().next().unwrap();
        assert_eq!(mono2.get(&x1), Some(&2));
        assert_eq!(coeff2.count, 2);
    }

    #[test]
    fn test_semiring_homomorphism_parity() {
        let k = 32;
        let sc = ScopeSignature::default();
        let a = HowPolynomial::from_var(var(1, "PMID:1", 202401), sc, 0.9, k);
        let b = HowPolynomial::from_var(var(2, "PMID:2", 202402), sc, 0.8, k);
        let c = HowPolynomial::from_var(var(3, "PMID:3", 202403), sc, 0.7, k);

        let trust_fn = |v: &ProvVar| match v.triple_id {
            1 => 0.9,
            2 => 0.8,
            3 => 0.7,
            _ => 0.5,
        };

        let poly = a.plus(&b).times(&c);
        let eval_poly = poly.eval_polynomial_with(SemiringEvalMode::PureRPlus, trust_fn);
        let eval_direct = (a.eval_polynomial_with(SemiringEvalMode::PureRPlus, trust_fn)
            + b.eval_polynomial_with(SemiringEvalMode::PureRPlus, trust_fn))
            * c.eval_polynomial_with(SemiringEvalMode::PureRPlus, trust_fn);
        assert!((eval_poly - eval_direct).abs() < 1e-12);

        let viterbi = poly.eval_polynomial_with(SemiringEvalMode::Viterbi, trust_fn);
        assert!((viterbi - 0.63).abs() < 1e-12);
    }

    #[test]
    fn test_two_stage_csr_hop_masking_and_bilinear_delta() {
        let top_k = 8;
        let sc_human = ScopeSignature {
            tax_id: 9606,
            cell_type_id: 0,
            assay_tier: 2,
        };
        let w0 = SignedHowElement::from_signed_var(var(0, "PMID:10", 202401), 1, sc_human, 0.95, top_k);
        let w1 = SignedHowElement::from_signed_var(var(1, "PMID:11", 202405), -1, sc_human, 0.92, top_k);
        let w2 = SignedHowElement::from_signed_var(var(2, "PMID:99", 202610), 1, sc_human, 0.90, top_k);

        let base = LogosProvGraph {
            num_entities: 4,
            num_triplets: 3,
            sub_indptr: vec![0, 1, 2, 3, 3],
            sub_triplet_indices: vec![0, 1, 2],
            sub_edge_weights: vec![w0, w1, w2],
            obj_indptr: vec![0, 1, 2, 3],
            obj_entity_indices: vec![1, 2, 3],
            rel_ids: vec![0, 1, 2],
            triplet_pub_yyyymm: vec![202401, 202405, 202610],
        };

        let mask = vec![true, true, true];
        let mut h0 = vec![SignedHowElement::zero(top_k); 4];
        h0[0] = SignedHowElement::one_positive(top_k);

        let h1 = step_bilinear_hop(&h0, &[(&base, &mask)], None, None, Some(202508), top_k);
        let h2 = step_bilinear_hop(&h1, &[(&base, &mask)], None, None, Some(202508), top_k);
        let h3_blocked = step_bilinear_hop(&h2, &[(&base, &mask)], None, None, Some(202508), top_k);

        assert!(!h2[2].neg.is_zero());
        assert!(h3_blocked[3].is_zero());

        let sc_trial = ScopeSignature {
            tax_id: 9606,
            cell_type_id: 0,
            assay_tier: 3,
        };
        let w_delta = SignedHowElement::from_signed_var(
            var(3, "NCT06123456", 202609),
            1,
            sc_trial,
            0.98,
            top_k,
        );
        let delta = LogosProvGraph {
            num_entities: 4,
            num_triplets: 1,
            sub_indptr: vec![0, 0, 0, 1, 1],
            sub_triplet_indices: vec![0],
            sub_edge_weights: vec![w_delta],
            obj_indptr: vec![0, 1],
            obj_entity_indices: vec![3],
            rel_ids: vec![2],
            triplet_pub_yyyymm: vec![202609],
        };
        let d_mask = vec![true];

        let base_t0_mask = vec![true, true, false];
        let h3_open = step_bilinear_hop(
            &h2,
            &[(&base, &base_t0_mask)],
            Some((&delta, &d_mask)),
            None,
            None,
            top_k,
        );
        assert!(!h3_open[3].neg.is_zero());
    }

    #[test]
    fn test_scope_composition_and_signed_convolution() {
        let sc_a = ScopeSignature {
            tax_id: 9606,
            cell_type_id: 0,
            assay_tier: 3,
        };
        let sc_b = ScopeSignature {
            tax_id: 0,
            cell_type_id: 541,
            assay_tier: 2,
        };
        let composed = sc_a.compose(sc_b);
        assert_eq!(composed.tax_id, 9606);
        assert_eq!(composed.cell_type_id, 541);
        assert_eq!(composed.assay_tier, 2);

        let neg1 = SignedHowElement::from_signed_var(var(1, "PMID:1", 202401), -1, sc_a, 0.9, 8);
        let neg2 = SignedHowElement::from_signed_var(var(2, "PMID:2", 202402), -1, sc_b, 0.8, 8);
        let prod = neg1.times(&neg2);
        assert!(!prod.pos.is_zero());
        assert!(prod.neg.is_zero());
    }

    #[test]
    fn test_top_k_per_scope_deterministic_tiebreak_and_fuzzy_minmax() {
        let sc = ScopeSignature {
            tax_id: 9606,
            cell_type_id: 10,
            assay_tier: 2,
        };
        let p1 = HowPolynomial::from_var(var(1, "PMID:A", 202401), sc, 0.9, 2);
        let p2 = HowPolynomial::from_var(var(2, "PMID:B", 202401), sc, 0.8, 2);
        let p3 = HowPolynomial::from_var(var(3, "PMID:C", 202401), sc, 0.7, 2);

        let abc = p1.plus(&p2).plus(&p3);
        let cba = p3.plus(&p2).plus(&p1);
        assert_eq!(abc, cba);
        assert_eq!(abc.terms.len(), 2);

        let join_poly = p1.times(&p2);
        let bottleneck = join_poly.eval_polynomial_with(SemiringEvalMode::FuzzyMinMax, |v| {
            if v.source_id == "PMID:A" {
                0.9
            } else {
                0.4
            }
        });
        assert!((bottleneck - 0.4).abs() < 1e-12);
    }

    #[test]
    fn test_columnar_graph_compact_sources_bitmask_and_beam_pruning() {
        // Simulate 30,000,000 entity space with ZERO O(|E|) allocation!
        let mut src_table = CompactSourceTable::new();
        let c_pmid = src_table.encode("PMID:39102411");
        let c_nct = src_table.encode("NCT06123456");
        let c_pat = src_table.encode("PATENT:US11456789B2");
        assert_eq!(src_table.decode(c_pmid), "PMID:39102411");
        assert_eq!(src_table.decode(c_nct), "NCT06123456");
        assert_eq!(src_table.decode(c_pat), "PATENT:US11456789B2");

        // Entity 500_000 -> {1_000_001, 1_000_002, 1_000_003}
        let mut col_graph = ColumnarProvGraph {
            num_entities: 30_000_000,
            num_triplets: 3,
            local_heads: vec![500_000],
            local_sub_indptr: vec![0, 3],
            sub_triplet_indices: vec![0, 1, 2],
            obj_indptr: vec![0, 1, 2, 3],
            obj_entity_indices: vec![1_000_001, 1_000_002, 1_000_003],
            rel_ids: vec![0, 0, 0],
            triple_ids: vec![10, 11, 12],
            source_codes: vec![c_pmid, c_nct, c_pat],
            source_table: src_table,
            pub_yyyymm: vec![202506, 202507, 202508],
            signs: vec![1, -1, 1],
            weights: vec![0.99, 0.95, 0.50],
            tax_ids: vec![9606, 9606, 9606],
            cell_ids: vec![0, 0, 0],
            assay_tiers: vec![2, 3, 1],
            valid_bits: BitMask::from_u8_flags(&[1, 1, 1]),
        };

        let mut h0 = BTreeMap::new();
        h0.insert(500_000_usize, SignedHowElement::one_positive(8));

        // Beam width = 2 retains top-2 highest-weight targets (1_000_001 and 1_000_002)
        let h1_beam = col_graph.step_hop_sparse(&h0, None, None, None, 8, Some(2));
        assert_eq!(h1_beam.len(), 2);
        assert!(h1_beam.contains_key(&1_000_001));
        assert!(h1_beam.contains_key(&1_000_002));
        assert!(!h1_beam.contains_key(&1_000_003));

        // Dynamic O(1) bitmask retraction on NCT06123456
        let cleared = col_graph.mask_retracted_sources(&["NCT06123456".to_string()]);
        assert_eq!(cleared, 1);
        let h1_after = col_graph.step_hop_sparse(&h0, None, None, None, 8, None);
        assert!(!h1_after.contains_key(&1_000_002));
        assert_eq!(h1_after.len(), 2);
    }
}
