"""Run the whole pipeline locally, with no Spark and no Databricks.

This is the fast inner loop and the offline system-of-record path: it reads the
local input CSVs, runs the EXACT same normalize / dedupe / zone / match logic the
Databricks stages run (all of it lives in ``crashlib.pipeline`` + the sibling
``crashlib`` modules, so there is one implementation, not two), and writes the gold
tables back to ``data/`` as CSVs. Then, unless suppressed, it hands off to
``outputs/build_reports.py`` to render the report documents.

Inputs (from ``data/`` and ``dims/``):
- ``data/impact_crash.csv``      -- IMPACT crash rows (from ingest/fetch_impact.py)
- ``data/mva_incidents.csv``     -- parsed PD dispatch MVA rows
- ``data/pd_coverage.csv``       -- PD weekly coverage manifest (for tiering)
- ``dims/street_aliases.csv``    -- location aliases (module A seed)
- ``dims/corridor_zones.csv``    -- the four corridor zones

Outputs (to ``data/``):
- ``data/gold_matches.csv``
- ``data/gold_discrepancies.csv``
- ``data/gold_zone_summary.csv``

Usage:
    python run_local.py
    python run_local.py --skip-reports
"""
from __future__ import annotations

import argparse
import runpy
import sys
from datetime import date
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))

# Only `schema` (which has no heavy deps) is imported at module load. The
# normalize/zones/pipeline imports are deferred into run() so `--help` and imports
# never require the full crashlib logic stack to be present.
from crashlib import schema

IMPACT_CRASH_CSV = schema.DATA_DIR / "impact_crash.csv"
MVA_CSV = schema.DATA_DIR / "mva_incidents.csv"
COVERAGE_CSV = schema.DATA_DIR / "pd_coverage.csv"

GOLD_MATCHES_CSV = schema.DATA_DIR / "gold_matches.csv"
GOLD_DISCREPANCIES_CSV = schema.DATA_DIR / "gold_discrepancies.csv"
GOLD_ZONE_SUMMARY_CSV = schema.DATA_DIR / "gold_zone_summary.csv"

BUILD_REPORTS = schema.REPO_ROOT / "outputs" / "build_reports.py"


def _read_csv(path: Path) -> pd.DataFrame:
    """Read a CSV as all-strings; a missing/empty file yields an empty frame."""
    if not path.exists() or path.stat().st_size == 0:
        print(f"  (missing {path.name}; using empty frame)")
        return pd.DataFrame()
    return pd.read_csv(path, dtype=str, keep_default_na=False)


def _snapshot_date(impact: pd.DataFrame) -> str:
    if "_snapshot_date" in impact.columns:
        values = impact["_snapshot_date"].astype(str).str.strip()
        non_empty = values[values.ne("")]
        if not non_empty.empty:
            return non_empty.iloc[0]
    return date.today().isoformat()


def run(skip_reports: bool = False) -> int:
    """Execute the local pipeline. Returns a process exit code."""
    from crashlib import normalize, pipeline, zones

    print(f"[run_local] reading inputs from {schema.DATA_DIR}")
    impact_raw = _read_csv(IMPACT_CRASH_CSV)
    mva_raw = _read_csv(MVA_CSV)
    coverage = _read_csv(COVERAGE_CSV)

    aliases = normalize.load_aliases(schema.ALIASES_CSV)
    zone_list = zones.load_zones(schema.ZONES_CSV)

    print("[run_local] silver: PD incidents")
    silver_pd, dedupe = pipeline.build_silver_pd_incidents(mva_raw, aliases, zone_list)
    print(f"  {len(silver_pd)} PD rows after dedupe ({dedupe.dropped} dropped)")

    print("[run_local] silver: IMPACT crash")
    silver_impact = pipeline.build_silver_impact_crash(impact_raw, aliases, zone_list)
    print(f"  {len(silver_impact)} IMPACT crash rows")

    snapshot = _snapshot_date(silver_impact)
    print(f"[run_local] gold: matching (snapshot {snapshot})")
    matches, discrepancies = pipeline.run_gold_matching(
        silver_pd=silver_pd,
        silver_impact=silver_impact,
        aliases=aliases,
        zone_list=zone_list,
        coverage=coverage,
        snapshot_date=snapshot,
    )
    zone_summary = pipeline.build_zone_summary(silver_impact)

    schema.DATA_DIR.mkdir(parents=True, exist_ok=True)
    matches.to_csv(GOLD_MATCHES_CSV, index=False)
    discrepancies.to_csv(GOLD_DISCREPANCIES_CSV, index=False)
    zone_summary.to_csv(GOLD_ZONE_SUMMARY_CSV, index=False)
    print(f"[run_local] wrote {GOLD_MATCHES_CSV.name} ({len(matches)} rows)")
    print(f"[run_local] wrote {GOLD_DISCREPANCIES_CSV.name} ({len(discrepancies)} rows)")
    print(f"[run_local] wrote {GOLD_ZONE_SUMMARY_CSV.name} ({len(zone_summary)} rows)")

    if skip_reports:
        print("[run_local] --skip-reports set; not building reports")
        return 0
    if not BUILD_REPORTS.exists():
        print(f"[run_local] {BUILD_REPORTS} not present yet; skipping report build")
        return 0

    print(f"[run_local] building reports via {BUILD_REPORTS}")
    # Run as __main__ so build_reports.py's own entry point fires.
    runpy.run_path(str(BUILD_REPORTS), run_name="__main__")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--skip-reports",
        action="store_true",
        help="write the gold CSVs but do not invoke outputs/build_reports.py",
    )
    args = parser.parse_args(argv)
    return run(skip_reports=args.skip_reports)


if __name__ == "__main__":
    sys.exit(main())
