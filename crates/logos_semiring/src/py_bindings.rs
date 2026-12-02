use std::collections::BTreeMap;
use pyo3::buffer::PyBuffer;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use crate::{
    prune_sparse_frontier_beam, step_bilinear_hop, BitMask, ColumnarProvGraph, CompactSourceTable,
    HowPolynomial, LogosProvGraph, Monomial, PolyCoeff, ProvVar, ScopeSignature, SemiringEvalMode,
    SignedHowElement,
};

fn read_u64_vec(obj: &Bound<'_, PyAny>) -> PyResult<Vec<u64>> {
    if let Ok(buf) = PyBuffer::<u64>::get_bound(obj) {
        buf.to_vec(obj.py())
    } else if let Ok(buf_i64) = PyBuffer::<i64>::get_bound(obj) {
        let v = buf_i64.to_vec(obj.py())?;
        Ok(v.into_iter().map(|x| x as u64).collect())
    } else {
        obj.extract::<Vec<u64>>()
    }
}

fn read_i8_vec(obj: &Bound<'_, PyAny>) -> PyResult<Vec<i8>> {
    if let Ok(buf) = PyBuffer::<i8>::get_bound(obj) {
        buf.to_vec(obj.py())
    } else {
        obj.extract::<Vec<i8>>()
    }
}

fn read_f64_vec(obj: &Bound<'_, PyAny>) -> PyResult<Vec<f64>> {
    if let Ok(buf) = PyBuffer::<f64>::get_bound(obj) {
        buf.to_vec(obj.py())
    } else {
        obj.extract::<Vec<f64>>()
    }
}

fn read_u8_vec(obj: &Bound<'_, PyAny>) -> PyResult<Vec<u8>> {
    if let Ok(buf) = PyBuffer::<u8>::get_bound(obj) {
        buf.to_vec(obj.py())
    } else {
        obj.extract::<Vec<u8>>()
    }
}

fn read_usize_vec(obj: &Bound<'_, PyAny>) -> PyResult<Vec<usize>> {
    if let Ok(buf_i64) = PyBuffer::<i64>::get_bound(obj) {
        let v = buf_i64.to_vec(obj.py())?;
        Ok(v.into_iter().map(|x| x as usize).collect())
    } else if let Ok(buf_u64) = PyBuffer::<u64>::get_bound(obj) {
        let v = buf_u64.to_vec(obj.py())?;
        Ok(v.into_iter().map(|x| x as usize).collect())
    } else if let Ok(buf_u32) = PyBuffer::<u32>::get_bound(obj) {
        let v = buf_u32.to_vec(obj.py())?;
        Ok(v.into_iter().map(|x| x as usize).collect())
    } else {
        obj.extract::<Vec<usize>>()
    }
}

fn read_u32_vec(obj: &Bound<'_, PyAny>) -> PyResult<Vec<u32>> {
    if let Ok(buf_u32) = PyBuffer::<u32>::get_bound(obj) {
        buf_u32.to_vec(obj.py())
    } else if let Ok(buf_i64) = PyBuffer::<i64>::get_bound(obj) {
        let v = buf_i64.to_vec(obj.py())?;
        Ok(v.into_iter().map(|x| x as u32).collect())
    } else if let Ok(buf_i32) = PyBuffer::<i32>::get_bound(obj) {
        let v = buf_i32.to_vec(obj.py())?;
        Ok(v.into_iter().map(|x| x as u32).collect())
    } else {
        obj.extract::<Vec<u32>>()
    }
}

fn parse_eval_mode(mode: &str) -> PyResult<SemiringEvalMode> {
    match mode.to_ascii_lowercase().as_str() {
        "pure_rplus" | "rplus" | "algebraic" => Ok(SemiringEvalMode::PureRPlus),
        "tier_weighted" | "tier_weighted_trust" | "trust" | "perag" => {
            Ok(SemiringEvalMode::TierWeightedTrust)
        }
        "viterbi" | "max_product" => Ok(SemiringEvalMode::Viterbi),
        "fuzzy_minmax" | "minmax" | "godel" => Ok(SemiringEvalMode::FuzzyMinMax),
        other => Err(PyValueError::new_err(format!(
            "Unsupported SemiringEvalMode '{}'. Choose from: pure_rplus, tier_weighted, viterbi, fuzzy_minmax.",
            other
        ))),
    }
}

fn poly_to_py_terms(
    poly: &HowPolynomial,
) -> Vec<((u32, u32, u8), Vec<((u64, String, u32), u32)>, (u64, f64))> {
    let mut out = Vec::with_capacity(poly.terms.len());
    for ((sc, mono), coeff) in &poly.terms {
        let m_vec: Vec<((u64, String, u32), u32)> = mono
            .iter()
            .map(|(v, &exp)| ((v.triple_id, v.source_id.clone(), v.pub_yyyymm), exp))
            .collect();
        out.push((
            (sc.tax_id, sc.cell_type_id, sc.assay_tier),
            m_vec,
            (coeff.count, coeff.max_weight),
        ));
    }
    out
}

#[pyclass(name = "ScopeSignature")]
#[derive(Clone, Copy, Debug)]
pub struct PyScopeSignature {
    pub inner: ScopeSignature,
}

#[pymethods]
impl PyScopeSignature {
    #[new]
    #[pyo3(signature = (tax_id=0, cell_type_id=0, assay_tier=0))]
    pub fn new(tax_id: u32, cell_type_id: u32, assay_tier: u8) -> Self {
        Self {
            inner: ScopeSignature {
                tax_id,
                cell_type_id,
                assay_tier,
            },
        }
    }

    #[getter]
    pub fn tax_id(&self) -> u32 {
        self.inner.tax_id
    }

    #[getter]
    pub fn cell_type_id(&self) -> u32 {
        self.inner.cell_type_id
    }

    #[getter]
    pub fn assay_tier(&self) -> u8 {
        self.inner.assay_tier
    }

    pub fn compose(&self, next: &PyScopeSignature) -> PyScopeSignature {
        PyScopeSignature {
            inner: self.inner.compose(next.inner),
        }
    }

    pub fn to_tuple(&self) -> (u32, u32, u8) {
        (
            self.inner.tax_id,
            self.inner.cell_type_id,
            self.inner.assay_tier,
        )
    }

    pub fn __repr__(&self) -> String {
        format!(
            "ScopeSignature(tax_id={}, cell_type_id={}, assay_tier={})",
            self.inner.tax_id, self.inner.cell_type_id, self.inner.assay_tier
        )
    }
}

#[pyclass(name = "ProvVar")]
#[derive(Clone, Debug)]
pub struct PyProvVar {
    pub inner: ProvVar,
}

#[pymethods]
impl PyProvVar {
    #[new]
    pub fn new(triple_id: u64, source_id: String, pub_yyyymm: u32) -> Self {
        Self {
            inner: ProvVar {
                triple_id,
                source_id,
                pub_yyyymm,
            },
        }
    }

    #[getter]
    pub fn triple_id(&self) -> u64 {
        self.inner.triple_id
    }

    #[getter]
    pub fn source_id(&self) -> String {
        self.inner.source_id.clone()
    }

    #[getter]
    pub fn pub_yyyymm(&self) -> u32 {
        self.inner.pub_yyyymm
    }

    pub fn to_tuple(&self) -> (u64, String, u32) {
        (
            self.inner.triple_id,
            self.inner.source_id.clone(),
            self.inner.pub_yyyymm,
        )
    }
}

#[pyclass(name = "HowPolynomial")]
#[derive(Clone, Debug)]
pub struct PyHowPolynomial {
    pub inner: HowPolynomial,
}

#[pymethods]
impl PyHowPolynomial {
    #[new]
    #[pyo3(signature = (top_k=8))]
    pub fn new(top_k: usize) -> Self {
        Self {
            inner: HowPolynomial::zero(top_k),
        }
    }

    #[staticmethod]
    #[pyo3(signature = (top_k=8))]
    pub fn zero(top_k: usize) -> Self {
        Self {
            inner: HowPolynomial::zero(top_k),
        }
    }

    #[staticmethod]
    #[pyo3(signature = (top_k=8))]
    pub fn one(top_k: usize) -> Self {
        Self {
            inner: HowPolynomial::one(top_k),
        }
    }

    #[staticmethod]
    #[pyo3(signature = (triple_id, source_id, pub_yyyymm, tax_id=0, cell_type_id=0, assay_tier=0, weight=1.0, top_k=8))]
    #[allow(clippy::too_many_arguments)]
    pub fn from_var(
        triple_id: u64,
        source_id: String,
        pub_yyyymm: u32,
        tax_id: u32,
        cell_type_id: u32,
        assay_tier: u8,
        weight: f64,
        top_k: usize,
    ) -> Self {
        let var = ProvVar {
            triple_id,
            source_id,
            pub_yyyymm,
        };
        let scope = ScopeSignature {
            tax_id,
            cell_type_id,
            assay_tier,
        };
        Self {
            inner: HowPolynomial::from_var(var, scope, weight, top_k),
        }
    }

    #[staticmethod]
    #[pyo3(signature = (terms, top_k=8))]
    pub fn from_terms(
        terms: Vec<((u32, u32, u8), Vec<((u64, String, u32), u32)>, (u64, f64))>,
        top_k: usize,
    ) -> Self {
        let mut map: BTreeMap<(ScopeSignature, Monomial), PolyCoeff> = BTreeMap::new();
        for ((tax_id, cell_type_id, assay_tier), m_vec, (count, max_weight)) in terms {
            if count == 0 {
                continue;
            }
            let sc = ScopeSignature {
                tax_id,
                cell_type_id,
                assay_tier,
            };
            let mut mono = BTreeMap::new();
            for ((tid, src, ym), exp) in m_vec {
                if exp > 0 {
                    mono.insert(
                        ProvVar {
                            triple_id: tid,
                            source_id: src,
                            pub_yyyymm: ym,
                        },
                        exp,
                    );
                }
            }
            map.insert(
                (sc, mono),
                PolyCoeff {
                    count,
                    max_weight,
                },
            );
        }
        Self {
            inner: HowPolynomial {
                terms: map,
                top_k_per_scope: top_k.max(1),
            },
        }
    }

    pub fn is_zero(&self) -> bool {
        self.inner.is_zero()
    }

    pub fn num_terms(&self) -> usize {
        self.inner.terms.len()
    }

    pub fn plus(&self, other: &PyHowPolynomial) -> PyHowPolynomial {
        PyHowPolynomial {
            inner: self.inner.plus(&other.inner),
        }
    }

    pub fn times(&self, other: &PyHowPolynomial) -> PyHowPolynomial {
        PyHowPolynomial {
            inner: self.inner.times(&other.inner),
        }
    }

    #[pyo3(signature = (source_weights=None, default_trust=0.9))]
    pub fn evaluate_trust(
        &self,
        source_weights: Option<BTreeMap<String, f64>>,
        default_trust: f64,
    ) -> f64 {
        let weights = source_weights.unwrap_or_default();
        self.inner
            .evaluate_trust(|v| weights.get(&v.source_id).copied().unwrap_or(default_trust))
    }

    #[pyo3(signature = (mode="tier_weighted", source_weights=None, default_trust=0.9))]
    pub fn eval_polynomial(
        &self,
        mode: &str,
        source_weights: Option<BTreeMap<String, f64>>,
        default_trust: f64,
    ) -> PyResult<f64> {
        let eval_mode = parse_eval_mode(mode)?;
        let weights = source_weights.unwrap_or_default();
        Ok(self.inner.eval_polynomial_with(eval_mode, |v| {
            weights.get(&v.source_id).copied().unwrap_or(default_trust)
        }))
    }

    pub fn to_terms(&self) -> Vec<((u32, u32, u8), Vec<((u64, String, u32), u32)>, (u64, f64))> {
        poly_to_py_terms(&self.inner)
    }
}

#[pyclass(name = "SignedHowElement")]
#[derive(Clone, Debug)]
pub struct PySignedHowElement {
    pub inner: SignedHowElement,
}

#[pymethods]
impl PySignedHowElement {
    #[new]
    #[pyo3(signature = (top_k=8))]
    pub fn new(top_k: usize) -> Self {
        Self {
            inner: SignedHowElement::zero(top_k),
        }
    }

    #[staticmethod]
    #[pyo3(signature = (top_k=8))]
    pub fn zero(top_k: usize) -> Self {
        Self {
            inner: SignedHowElement::zero(top_k),
        }
    }

    #[staticmethod]
    #[pyo3(signature = (top_k=8))]
    pub fn one_positive(top_k: usize) -> Self {
        Self {
            inner: SignedHowElement::one_positive(top_k),
        }
    }

    #[staticmethod]
    #[pyo3(signature = (triple_id, source_id, pub_yyyymm, sign=1, tax_id=0, cell_type_id=0, assay_tier=0, weight=1.0, top_k=8))]
    #[allow(clippy::too_many_arguments)]
    pub fn from_signed_var(
        triple_id: u64,
        source_id: String,
        pub_yyyymm: u32,
        sign: i8,
        tax_id: u32,
        cell_type_id: u32,
        assay_tier: u8,
        weight: f64,
        top_k: usize,
    ) -> Self {
        let var = ProvVar {
            triple_id,
            source_id,
            pub_yyyymm,
        };
        let scope = ScopeSignature {
            tax_id,
            cell_type_id,
            assay_tier,
        };
        Self {
            inner: SignedHowElement::from_signed_var(var, sign, scope, weight, top_k),
        }
    }

    #[getter]
    pub fn pos(&self) -> PyHowPolynomial {
        PyHowPolynomial {
            inner: self.inner.pos.clone(),
        }
    }

    #[getter]
    pub fn neg(&self) -> PyHowPolynomial {
        PyHowPolynomial {
            inner: self.inner.neg.clone(),
        }
    }

    pub fn is_zero(&self) -> bool {
        self.inner.is_zero()
    }

    pub fn max_viterbi_weight(&self) -> f64 {
        self.inner.max_viterbi_weight()
    }

    pub fn plus(&self, other: &PySignedHowElement) -> PySignedHowElement {
        PySignedHowElement {
            inner: self.inner.plus(&other.inner),
        }
    }

    pub fn times(&self, other: &PySignedHowElement) -> PySignedHowElement {
        PySignedHowElement {
            inner: self.inner.times(&other.inner),
        }
    }

    pub fn latest_pub_yyyymm(&self) -> Option<u32> {
        match (
            self.inner.pos.latest_pub_yyyymm(),
            self.inner.neg.latest_pub_yyyymm(),
        ) {
            (Some(a), Some(b)) => Some(a.max(b)),
            (Some(a), None) => Some(a),
            (None, Some(b)) => Some(b),
            (None, None) => None,
        }
    }

    pub fn max_assay_tier(&self) -> u8 {
        self.inner
            .pos
            .max_assay_tier()
            .max(self.inner.neg.max_assay_tier())
    }

    #[allow(clippy::type_complexity)]
    pub fn to_terms_pair(
        &self,
    ) -> (
        Vec<((u32, u32, u8), Vec<((u64, String, u32), u32)>, (u64, f64))>,
        Vec<((u32, u32, u8), Vec<((u64, String, u32), u32)>, (u64, f64))>,
    ) {
        (
            poly_to_py_terms(&self.inner.pos),
            poly_to_py_terms(&self.inner.neg),
        )
    }
}

/// Phase-1 Scale Graph exposed to Python: reads NumPy `mmap` buffers directly via `PyBuffer`
/// (avoiding Python `.tolist()` copies), stores bitpacked `u64` `m_valid` and `u64`-encoded
/// provenance source IDs, and executes true O(|active|) sparse hops with optional `beam_width`.
#[pyclass(name = "ColumnarProvGraph")]
#[derive(Clone, Debug)]
pub struct PyColumnarProvGraph {
    pub inner: ColumnarProvGraph,
}

#[pymethods]
impl PyColumnarProvGraph {
    #[new]
    #[pyo3(signature = (
        num_entities,
        num_triplets,
        local_heads,
        local_sub_indptr,
        sub_triplet_indices,
        obj_indptr,
        obj_entity_indices,
        rel_ids,
        triple_ids,
        source_ids,
        pub_yyyymm,
        signs,
        weights,
        tax_ids,
        cell_ids,
        assay_tiers,
        m_valid_flags
    ))]
    #[allow(clippy::too_many_arguments)]
    pub fn new(
        num_entities: usize,
        num_triplets: usize,
        local_heads: &Bound<'_, PyAny>,
        local_sub_indptr: &Bound<'_, PyAny>,
        sub_triplet_indices: &Bound<'_, PyAny>,
        obj_indptr: &Bound<'_, PyAny>,
        obj_entity_indices: &Bound<'_, PyAny>,
        rel_ids: &Bound<'_, PyAny>,
        triple_ids: &Bound<'_, PyAny>,
        source_ids: Vec<String>,
        pub_yyyymm: &Bound<'_, PyAny>,
        signs: &Bound<'_, PyAny>,
        weights: &Bound<'_, PyAny>,
        tax_ids: &Bound<'_, PyAny>,
        cell_ids: &Bound<'_, PyAny>,
        assay_tiers: &Bound<'_, PyAny>,
        m_valid_flags: &Bound<'_, PyAny>,
    ) -> PyResult<Self> {
        let lh = read_u32_vec(local_heads)?;
        let l_indptr = read_usize_vec(local_sub_indptr)?;
        if l_indptr.len() != lh.len() + 1 {
            return Err(PyValueError::new_err(format!(
                "local_sub_indptr length {} != local_heads length + 1 ({})",
                l_indptr.len(),
                lh.len() + 1
            )));
        }
        let sub_t = read_u32_vec(sub_triplet_indices)?;
        let o_indptr = read_usize_vec(obj_indptr)?;
        let o_ent = read_u32_vec(obj_entity_indices)?;
        let r_ids = read_u32_vec(rel_ids)?;
        let t_ids = read_u64_vec(triple_ids)?;
        let ym = read_u32_vec(pub_yyyymm)?;
        let sg = read_i8_vec(signs)?;
        let wt = read_f64_vec(weights)?;
        let tx = read_u32_vec(tax_ids)?;
        let cl = read_u32_vec(cell_ids)?;
        let tr = read_u8_vec(assay_tiers)?;

        let valid_bits = if let Ok(buf_u8) = PyBuffer::<u8>::get_bound(m_valid_flags) {
            let bytes = buf_u8.to_vec(m_valid_flags.py())?;
            BitMask::from_u8_flags(&bytes)
        } else if let Ok(bools) = m_valid_flags.extract::<Vec<bool>>() {
            BitMask::from_bools(&bools)
        } else {
            let bytes = m_valid_flags.extract::<Vec<u8>>()?;
            BitMask::from_u8_flags(&bytes)
        };

        if source_ids.len() != num_triplets
            || t_ids.len() != num_triplets
            || valid_bits.len() != num_triplets
        {
            return Err(PyValueError::new_err(
                "Columnar triplet metadata arrays must equal num_triplets.",
            ));
        }

        let mut source_table = CompactSourceTable::new();
        let mut source_codes = Vec::with_capacity(num_triplets);
        for s in &source_ids {
            source_codes.push(source_table.encode(s));
        }

        Ok(Self {
            inner: ColumnarProvGraph {
                num_entities,
                num_triplets,
                local_heads: lh,
                local_sub_indptr: l_indptr,
                sub_triplet_indices: sub_t,
                obj_indptr: o_indptr,
                obj_entity_indices: o_ent,
                rel_ids: r_ids,
                triple_ids: t_ids,
                source_codes,
                source_table,
                pub_yyyymm: ym,
                signs: sg,
                weights: wt,
                tax_ids: tx,
                cell_ids: cl,
                assay_tiers: tr,
                valid_bits,
            },
        })
    }

    #[getter]
    pub fn num_entities(&self) -> usize {
        self.inner.num_entities
    }

    #[getter]
    pub fn num_triplets(&self) -> usize {
        self.inner.num_triplets
    }

    #[getter]
    pub fn num_active_heads(&self) -> usize {
        self.inner.local_heads.len()
    }

    pub fn mask_retracted_sources(&mut self, retracted_sources: Vec<String>) -> usize {
        self.inner.mask_retracted_sources(&retracted_sources)
    }

    #[pyo3(signature = (
        active_frontier,
        masked_sources=None,
        allowed_rels=None,
        cutoff_yyyymm=None,
        top_k=8,
        beam_width=None
    ))]
    pub fn step_hop_sparse(
        &self,
        active_frontier: BTreeMap<usize, PySignedHowElement>,
        masked_sources: Option<Vec<String>>,
        allowed_rels: Option<Vec<bool>>,
        cutoff_yyyymm: Option<u32>,
        top_k: usize,
        beam_width: Option<usize>,
    ) -> BTreeMap<usize, PySignedHowElement> {
        let raw_in: BTreeMap<usize, SignedHowElement> = active_frontier
            .into_iter()
            .map(|(k, v)| (k, v.inner))
            .collect();

        let next = self.inner.step_hop_sparse(
            &raw_in,
            masked_sources.as_deref(),
            allowed_rels.as_deref(),
            cutoff_yyyymm,
            top_k,
            beam_width,
        );

        next.into_iter()
            .map(|(k, inner)| (k, PySignedHowElement { inner }))
            .collect()
    }
}

#[pyclass(name = "LogosProvGraph")]
#[derive(Clone, Debug)]
pub struct PyLogosProvGraph {
    pub inner: LogosProvGraph,
}

#[pymethods]
impl PyLogosProvGraph {
    #[new]
    #[pyo3(signature = (
        num_entities,
        num_triplets,
        sub_indptr,
        sub_triplet_indices,
        edge_triple_ids,
        edge_source_ids,
        edge_pub_yyyymm,
        edge_signs,
        edge_weights,
        edge_tax_ids,
        edge_cell_ids,
        edge_assay_tiers,
        obj_indptr,
        obj_entity_indices,
        rel_ids,
        triplet_pub_yyyymm,
        top_k=8
    ))]
    #[allow(clippy::too_many_arguments)]
    pub fn new(
        num_entities: usize,
        num_triplets: usize,
        sub_indptr: Vec<usize>,
        sub_triplet_indices: Vec<usize>,
        edge_triple_ids: Vec<u64>,
        edge_source_ids: Vec<String>,
        edge_pub_yyyymm: Vec<u32>,
        edge_signs: Vec<i8>,
        edge_weights: Vec<f64>,
        edge_tax_ids: Vec<u32>,
        edge_cell_ids: Vec<u32>,
        edge_assay_tiers: Vec<u8>,
        obj_indptr: Vec<usize>,
        obj_entity_indices: Vec<usize>,
        rel_ids: Vec<u32>,
        triplet_pub_yyyymm: Vec<u32>,
        top_k: usize,
    ) -> PyResult<Self> {
        let nnz = sub_triplet_indices.len();
        if sub_indptr.len() != num_entities + 1 {
            return Err(PyValueError::new_err(format!(
                "sub_indptr length {} != num_entities + 1 ({})",
                sub_indptr.len(),
                num_entities + 1
            )));
        }
        if obj_indptr.len() != num_triplets + 1 {
            return Err(PyValueError::new_err(format!(
                "obj_indptr length {} != num_triplets + 1 ({})",
                obj_indptr.len(),
                num_triplets + 1
            )));
        }
        if edge_triple_ids.len() != nnz
            || edge_source_ids.len() != nnz
            || edge_pub_yyyymm.len() != nnz
            || edge_signs.len() != nnz
            || edge_weights.len() != nnz
            || edge_tax_ids.len() != nnz
            || edge_cell_ids.len() != nnz
            || edge_assay_tiers.len() != nnz
        {
            return Err(PyValueError::new_err(
                "All edge metadata vectors must match sub_triplet_indices length.",
            ));
        }

        let mut sub_edge_weights = Vec::with_capacity(nnz);
        for i in 0..nnz {
            let var = ProvVar {
                triple_id: edge_triple_ids[i],
                source_id: edge_source_ids[i].clone(),
                pub_yyyymm: edge_pub_yyyymm[i],
            };
            let scope = ScopeSignature {
                tax_id: edge_tax_ids[i],
                cell_type_id: edge_cell_ids[i],
                assay_tier: edge_assay_tiers[i],
            };
            sub_edge_weights.push(SignedHowElement::from_signed_var(
                var,
                edge_signs[i],
                scope,
                edge_weights[i],
                top_k,
            ));
        }

        Ok(Self {
            inner: LogosProvGraph {
                num_entities,
                num_triplets,
                sub_indptr,
                sub_triplet_indices,
                sub_edge_weights,
                obj_indptr,
                obj_entity_indices,
                rel_ids,
                triplet_pub_yyyymm,
            },
        })
    }

    #[getter]
    pub fn num_entities(&self) -> usize {
        self.inner.num_entities
    }

    #[getter]
    pub fn num_triplets(&self) -> usize {
        self.inner.num_triplets
    }

    /// Dense frontier hop matching the exact signature in Reference File 1.
    #[pyo3(signature = (frontier_h, valid_triplet_mask, allowed_rels=None, cutoff_yyyymm=None, top_k=8))]
    pub fn step_hop(
        &self,
        frontier_h: Vec<PySignedHowElement>,
        valid_triplet_mask: Vec<bool>,
        allowed_rels: Option<Vec<bool>>,
        cutoff_yyyymm: Option<u32>,
        top_k: usize,
    ) -> PyResult<Vec<PySignedHowElement>> {
        if frontier_h.len() != self.inner.num_entities {
            return Err(PyValueError::new_err("frontier_h length mismatch"));
        }
        if valid_triplet_mask.len() != self.inner.num_triplets {
            return Err(PyValueError::new_err("valid_triplet_mask length mismatch"));
        }
        let raw_h: Vec<SignedHowElement> = frontier_h.into_iter().map(|e| e.inner).collect();
        let next = self.inner.step_hop_with_cutoff(
            &raw_h,
            &valid_triplet_mask,
            allowed_rels.as_deref(),
            cutoff_yyyymm,
            top_k,
        );
        Ok(next
            .into_iter()
            .map(|inner| PySignedHowElement { inner })
            .collect())
    }

    /// True O(|active|) sparse-dictionary hop (no O(|E|) dense vector allocation).
    #[pyo3(signature = (active_frontier, valid_triplet_mask, allowed_rels=None, cutoff_yyyymm=None, top_k=8, beam_width=None))]
    pub fn step_hop_sparse(
        &self,
        active_frontier: BTreeMap<usize, PySignedHowElement>,
        valid_triplet_mask: Vec<bool>,
        allowed_rels: Option<Vec<bool>>,
        cutoff_yyyymm: Option<u32>,
        top_k: usize,
        beam_width: Option<usize>,
    ) -> PyResult<BTreeMap<usize, PySignedHowElement>> {
        if valid_triplet_mask.len() != self.inner.num_triplets {
            return Err(PyValueError::new_err("valid_triplet_mask length mismatch"));
        }
        let raw_in: BTreeMap<usize, SignedHowElement> = active_frontier
            .into_iter()
            .map(|(k, v)| (k, v.inner))
            .collect();
        let next = self.inner.step_hop_sparse_map(
            &raw_in,
            &valid_triplet_mask,
            allowed_rels.as_deref(),
            cutoff_yyyymm,
            top_k,
            beam_width,
        );
        Ok(next
            .into_iter()
            .map(|(k, inner)| (k, PySignedHowElement { inner }))
            .collect())
    }
}

/// Prune a merged global sparse frontier to at most `beam_width` entities.
#[pyfunction]
#[pyo3(signature = (active_frontier, beam_width, out_degrees=None))]
pub fn prune_frontier_beam_py(
    active_frontier: BTreeMap<usize, PySignedHowElement>,
    beam_width: usize,
    out_degrees: Option<BTreeMap<usize, usize>>,
) -> BTreeMap<usize, PySignedHowElement> {
    let deg_map = out_degrees.unwrap_or_default();
    let raw_in: BTreeMap<usize, SignedHowElement> = active_frontier
        .into_iter()
        .map(|(k, v)| (k, v.inner))
        .collect();
    let pruned =
        prune_sparse_frontier_beam(raw_in, beam_width, |eid| deg_map.get(&eid).copied().unwrap_or(1));
    pruned
        .into_iter()
        .map(|(k, inner)| (k, PySignedHowElement { inner }))
        .collect()
}

/// Bilinear multi-partition + G_delta hop function exposed to Python.
#[pyfunction]
#[pyo3(signature = (
    num_entities,
    active_frontier,
    base_shards,
    delta_shard=None,
    allowed_rels=None,
    cutoff_yyyymm=None,
    top_k=8
))]
pub fn bilinear_hop_sparse(
    num_entities: usize,
    active_frontier: BTreeMap<usize, PySignedHowElement>,
    base_shards: Vec<(PyRef<'_, PyLogosProvGraph>, Vec<bool>)>,
    delta_shard: Option<(PyRef<'_, PyLogosProvGraph>, Vec<bool>)>,
    allowed_rels: Option<Vec<bool>>,
    cutoff_yyyymm: Option<u32>,
    top_k: usize,
) -> PyResult<BTreeMap<usize, PySignedHowElement>> {
    let mut dense_h = vec![SignedHowElement::zero(top_k); num_entities];
    for (ent_id, elem) in active_frontier {
        if ent_id < num_entities {
            dense_h[ent_id] = elem.inner;
        }
    }

    for (g, m) in &base_shards {
        if g.inner.num_entities != num_entities || m.len() != g.inner.num_triplets {
            return Err(PyValueError::new_err(
                "Base shard entity count or valid_triplet_mask length mismatch.",
            ));
        }
    }
    if let Some((ref dg, ref dm)) = delta_shard {
        if dg.inner.num_entities != num_entities || dm.len() != dg.inner.num_triplets {
            return Err(PyValueError::new_err(
                "Delta shard entity count or valid_triplet_mask length mismatch.",
            ));
        }
    }

    let base_refs: Vec<(&LogosProvGraph, &[bool])> = base_shards
        .iter()
        .map(|(g, m)| (&g.inner, m.as_slice()))
        .collect();
    let delta_ref: Option<(&LogosProvGraph, &[bool])> = delta_shard
        .as_ref()
        .map(|(dg, dm)| (&dg.inner, dm.as_slice()));

    let next = step_bilinear_hop(
        &dense_h,
        &base_refs,
        delta_ref,
        allowed_rels.as_deref(),
        cutoff_yyyymm,
        top_k,
    );

    let mut out = BTreeMap::new();
    for (ent_id, inner) in next.into_iter().enumerate() {
        if !inner.is_zero() {
            out.insert(ent_id, PySignedHowElement { inner });
        }
    }
    Ok(out)
}

#[pymodule]
fn logos_semiring(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<PyScopeSignature>()?;
    m.add_class::<PyProvVar>()?;
    m.add_class::<PyHowPolynomial>()?;
    m.add_class::<PySignedHowElement>()?;
    m.add_class::<PyColumnarProvGraph>()?;
    m.add_class::<PyLogosProvGraph>()?;
    m.add_function(wrap_pyfunction!(prune_frontier_beam_py, m)?)?;
    m.add_function(wrap_pyfunction!(bilinear_hop_sparse, m)?)?;
    Ok(())
}
