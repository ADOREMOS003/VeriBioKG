"""
Verification Proof 6: GitHub Repository Structure, Ergonomic Public SDK (`veribiokg`),
Committed `data/sample_pkg25s4/` Dataset, Runnable Tutorials, and Notebook Validity.
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import veribiokg
from veribiokg import VeriBioKGEngine, ConflictState
import logoskg_prov

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_public_sdk_exports_and_sample_tsv_convenience_loader() -> None:
    assert veribiokg.__version__ == "0.1.0"
    assert logoskg_prov.__version__ == "0.1.0"
    assert veribiokg.VeriBioKGEngine is logoskg_prov.LogosKGProvEngine

    sample_dir = REPO_ROOT / "data" / "sample_pkg25s4"
    assert sample_dir.exists()

    engine = VeriBioKGEngine.from_tsv_dir(sample_dir, num_partitions=4)
    owned_tmp = engine._owned_temp_dir
    assert owned_tmp is not None and owned_tmp.exists()

    try:
        # 1. Compatible inhibitory 2-hop chain
        res_2hop = engine.query_k_hop_provenance(
            ["rs113488022"], hops=2, target_entity="Dabrafenib"
        )
        assert res_2hop.target_conflict_report is not None
        assert res_2hop.target_conflict_report["state"] == ConflictState.COMPATIBLE.value
        assert "Sorafenib_Retracted" not in res_2hop.frontier_by_entity

        # 2. Apparent conflict (Mouse 10090 vs Human 9606)
        res_app = engine.query_k_hop_provenance(
            ["IL6_Blockade"], hops=1, target_entity="Mucosal_Healing"
        )
        assert res_app.target_conflict_report is not None
        assert res_app.target_conflict_report["state"] == ConflictState.APPARENT_CONFLICT.value

        # 3. Substantive conflict (shared Human scope 9606, 700)
        res_sub = engine.query_k_hop_provenance(
            ["SGLT2_Inhibitor"], hops=1, target_entity="HFpEF_Survival"
        )
        assert res_sub.target_conflict_report is not None
        assert res_sub.target_conflict_report["state"] == ConflictState.SUBSTANTIVE_CONFLICT.value
    finally:
        engine.close()

    # Temp directory must be cleanly removed after close() with zero Windows mmap locks
    assert not owned_tmp.exists()


def test_from_local_tsv_and_zero_removed_storage_remnants() -> None:
    # Default from_local() resolves local sample dataset offline without cloud access
    engine = VeriBioKGEngine.from_local()
    owned_tmp = engine._owned_temp_dir
    assert owned_tmp is not None and owned_tmp.exists()
    try:
        res = engine.query_k_hop_provenance(
            ["rs113488022"], hops=3, target_entity="NCT06123456"
        )
        assert res.target_conflict_report is not None
        assert res.target_conflict_report["state"] == ConflictState.COMPATIBLE.value
    finally:
        engine.close()
    assert not owned_tmp.exists()

    # Zero deprecated cloud-drive remnants across repo docs, source, tutorials, and notebooks
    forbidden_terms = ("google " + "drive", "g" + "drive")
    for sub in ("README.md", "data/README.md", ".env.example", "notebooks/01_veribiokg_walkthrough.ipynb"):
        text = (REPO_ROOT / sub).read_text(encoding="utf-8").lower()
        for term in forbidden_terms:
            assert term not in text
    for py_dir in ("src", "veribiokg", "tutorials", "benchmarks"):
        for py_file in (REPO_ROOT / py_dir).rglob("*.py"):
            content = py_file.read_text(encoding="utf-8").lower()
            for term in forbidden_terms:
                assert term not in content, f"Found {term!r} in {py_file}"


def test_runnable_tutorials_and_notebook_json_validity() -> None:
    tutorials = [
        REPO_ROOT / "tutorials" / "examples" / "01_quickstart_provenance.py",
        REPO_ROOT / "tutorials" / "examples" / "02_conflict_and_temporal_audit.py",
    ]
    for script in tutorials:
        proc = subprocess.run(
            [sys.executable, str(script)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"{script.name} failed:\n{proc.stderr}"

    nb_path = REPO_ROOT / "notebooks" / "01_veribiokg_walkthrough.ipynb"
    nb_data = json.loads(nb_path.read_text(encoding="utf-8"))
    assert nb_data["nbformat"] == 4
    assert len(nb_data["cells"]) >= 3
