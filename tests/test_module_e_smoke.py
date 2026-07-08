"""Smoke tests for Module E: everything compiles and the local runner's CLI works.

These deliberately require NO peer crashlib modules and NO pyspark: py_compile only
parses/byte-compiles, and ``run_local.py --help`` exercises the argparse path, whose
heavy imports are deferred into ``run()``.
"""
from __future__ import annotations

import py_compile
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Every Module-E python file that must at least byte-compile.
MODULE_E_PY_FILES = [
    REPO_ROOT / "run_local.py",
    REPO_ROOT / "src" / "run_pipeline.py",
    REPO_ROOT / "src" / "bronze.py",
    REPO_ROOT / "src" / "silver.py",
    REPO_ROOT / "src" / "gold_match.py",
    REPO_ROOT / "ingest" / "upload.py",
    REPO_ROOT / "crashlib" / "pipeline.py",
]


def test_module_e_files_exist():
    for path in MODULE_E_PY_FILES:
        assert path.exists(), f"missing Module E file: {path}"


def test_module_e_py_compile():
    for path in MODULE_E_PY_FILES:
        # Raises PyCompileError (fails the test) on any syntax error.
        py_compile.compile(str(path), doraise=True)


def test_config_files_exist():
    for rel in ("databricks.yml", "resources/job.yml", "README.md"):
        assert (REPO_ROOT / rel).exists(), f"missing {rel}"


def test_run_local_help_works():
    """`python run_local.py --help` exits 0 and prints usage, without peer modules."""
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "run_local.py"), "--help"],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
    )
    assert result.returncode == 0, f"stderr:\n{result.stderr}"
    assert "usage" in result.stdout.lower()
    assert "--skip-reports" in result.stdout


def test_upload_help_works():
    """`python ingest/upload.py --help` exits 0 and documents --dry-run / --profile."""
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "ingest" / "upload.py"), "--help"],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
    )
    assert result.returncode == 0, f"stderr:\n{result.stderr}"
    assert "--dry-run" in result.stdout
    assert "--profile" in result.stdout


def test_run_pipeline_help_works():
    """`python src/run_pipeline.py --help` exits 0 without needing pyspark."""
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "src" / "run_pipeline.py"), "--help"],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
    )
    assert result.returncode == 0, f"stderr:\n{result.stderr}"
    assert "--catalog" in result.stdout
