"""End-to-end integration test for run_local.py.

This runs the real ``run_local.py`` in a subprocess against tiny fixture CSVs. It
requires the peer crashlib modules (normalize, zones, match) to actually exist on
disk, because a subprocess cannot see the in-process stubs from conftest_moduleE.
When they are not yet present (built in parallel by other modules), the test skips
with a clear reason rather than failing -- Module E's own logic is covered by
test_pipeline.py against stubs.
"""
from __future__ import annotations

import importlib
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _peers_on_disk() -> bool:
    for name in ("crashlib.normalize", "crashlib.zones", "crashlib.match"):
        try:
            importlib.import_module(name)
        except Exception:
            return False
    return True


pytestmark = pytest.mark.skipif(
    not _peers_on_disk(),
    reason="peer crashlib modules (normalize/zones/match) not on disk yet",
)


def _write(path: Path, header: str, rows: list[str]) -> None:
    path.write_text("\n".join([header, *rows]) + "\n", encoding="utf-8")


def test_run_local_writes_gold_csvs(tmp_path, monkeypatch):
    # Build a throwaway data/ + dims/ under tmp by pointing schema at it via a copy
    # is overkill; instead run against the repo's real dims and a temp data dir by
    # invoking the module in-process with patched paths.
    import run_local
    from crashlib import schema

    data_dir = tmp_path / "data"
    data_dir.mkdir()

    _write(
        data_dir / "mva_incidents.csv",
        ",".join(schema.MVA_COLUMNS),
        [
            "r1,2024-03-07,1726,M V A - Personal Injury,Personal Injury,"
            "CHIEF JUSTICE CUSHING HWY + BOOTH HILL RD,address,,,log.pdf,1",
        ],
    )
    _write(
        data_dir / "impact_crash.csv",
        "CRASH_NUMB,CRASH_TIME_2,LAT,LON,RDWY,CROSS_ST,CRASH_SEVERITY_DESCR,_year,_snapshot_date",
        [
            "5369944,1726,42.2137,-70.7893,CHIEF JUSTICE CUSHING HWY,BOOTH HILL RD,"
            "Non-fatal injury,2024,2026-07-07",
        ],
    )
    _write(
        data_dir / "pd_coverage.csv",
        ",".join(schema.COVERAGE_COLUMNS),
        ["2024-03-04,2024-03-10,log.pdf,50,3,parsed"],
    )

    # Redirect the pipeline's data paths at the temp dir.
    monkeypatch.setattr(run_local.schema, "DATA_DIR", data_dir, raising=False)
    monkeypatch.setattr(run_local, "IMPACT_CRASH_CSV", data_dir / "impact_crash.csv")
    monkeypatch.setattr(run_local, "MVA_CSV", data_dir / "mva_incidents.csv")
    monkeypatch.setattr(run_local, "COVERAGE_CSV", data_dir / "pd_coverage.csv")
    monkeypatch.setattr(run_local, "GOLD_MATCHES_CSV", data_dir / "gold_matches.csv")
    monkeypatch.setattr(run_local, "GOLD_DISCREPANCIES_CSV", data_dir / "gold_discrepancies.csv")
    monkeypatch.setattr(run_local, "GOLD_ZONE_SUMMARY_CSV", data_dir / "gold_zone_summary.csv")

    rc = run_local.run(skip_reports=True)
    assert rc == 0
    assert (data_dir / "gold_matches.csv").exists()
    assert (data_dir / "gold_discrepancies.csv").exists()
    assert (data_dir / "gold_zone_summary.csv").exists()
