"""Parse every downloaded PD dispatch-log PDF into the analysis CSVs.

Runs LOCALLY. Reads every ``data/pd_logs/**/*.pdf`` and writes three CSVs per
schema:

  - ``data/mva_incidents.csv``  (schema.MVA_COLUMNS)     -- one row per MVA
  - ``data/pd_coverage.csv``    (schema.COVERAGE_COLUMNS) -- one row per PDF
  - ``data/parse_review.csv``   (schema.REVIEW_COLUMNS)   -- anomalies to triage

Then applies ``data/manual_overrides.csv`` (schema.OVERRIDE_COLUMNS) LAST, if
present: each override sets one field on one row_id in mva_incidents. Overrides
are applied after parsing so re-parses never destroy triage work.

Coverage rows are emitted only for files actually parsed. Weeks with no PDF are
left to a downstream gap report that diffs against the calendar; this script
does not synthesize ``not_posted`` rows unless a fetch left ``pd_log_sources.csv``
recording that the week was probed (kept simple: absent-week accounting is a
separate report).

Idempotent: the three CSVs are fully rewritten on every run.

Usage:
    python ingest/parse_pd_logs.py
    python ingest/parse_pd_logs.py --logs-dir data/pd_logs
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from crashlib import schema
from crashlib.parse import parse_log_pdf

PD_LOGS_DIR = schema.DATA_DIR / "pd_logs"
MVA_CSV = schema.DATA_DIR / "mva_incidents.csv"
COVERAGE_CSV = schema.DATA_DIR / "pd_coverage.csv"
REVIEW_CSV = schema.DATA_DIR / "parse_review.csv"
OVERRIDES_CSV = schema.DATA_DIR / "manual_overrides.csv"


def find_pdfs(logs_dir: Path) -> list[Path]:
    """Every ``*.pdf`` under ``logs_dir`` (recursive), sorted for stable output."""
    return sorted(logs_dir.rglob("*.pdf"))


def parse_all(pdf_paths: list[Path]) -> tuple[list[dict], list[dict], list[dict]]:
    """Parse each PDF; concatenate entries, coverage rows, and review rows.

    A PDF that raises (corrupt/unreadable) becomes a file-level coverage row
    with ``status='unparseable'`` and a review row, rather than aborting the run.
    """
    entries: list[dict] = []
    coverage: list[dict] = []
    review: list[dict] = []
    for path in pdf_paths:
        try:
            result = parse_log_pdf(path)
        except Exception as exc:  # noqa: BLE001 -- one bad PDF must not kill the batch
            source_file = path.name
            print(f"  ERROR parsing {source_file}: {exc}", file=sys.stderr)
            coverage.append(
                {
                    "week_start": "",
                    "week_end": "",
                    "source_file": source_file,
                    "parsed_row_count": 0,
                    "mva_count": 0,
                    "status": "unparseable",
                }
            )
            review.append(
                {
                    "row_id": "",
                    "source_file": source_file,
                    "page": 0,
                    "reason": f"pdf_read_error: {type(exc).__name__}",
                    "raw_text": str(exc)[:500],
                }
            )
            continue
        entries.extend(result["entries"])
        coverage.append(result["coverage"])
        review.extend(result["review"])
    return entries, coverage, review


def apply_overrides(mva: pd.DataFrame, overrides_path: Path) -> pd.DataFrame:
    """Apply ``manual_overrides.csv`` LAST: set (field) = (value) on (row_id).

    Unknown row_ids and unknown fields are skipped with a warning; the parser
    output is authoritative for everything not overridden.
    """
    if not overrides_path.exists():
        return mva
    overrides = pd.read_csv(overrides_path, dtype=str).fillna("")
    if overrides.empty:
        return mva
    mva = mva.set_index("row_id", drop=False)
    applied = 0
    for _, row in overrides.iterrows():
        row_id, field, value = row.get("row_id", ""), row.get("field", ""), row.get("value", "")
        if row_id not in mva.index:
            print(f"  override skipped (unknown row_id {row_id!r})", file=sys.stderr)
            continue
        if field not in mva.columns:
            print(f"  override skipped (unknown field {field!r})", file=sys.stderr)
            continue
        mva.loc[row_id, field] = value
        applied += 1
    if applied:
        print(f"  applied {applied} manual override(s)")
    return mva.reset_index(drop=True)


def _to_frame(rows: list[dict], columns: list[str]) -> pd.DataFrame:
    """Rows -> DataFrame with exactly ``columns`` (empty-safe, column order fixed)."""
    frame = pd.DataFrame(rows, columns=columns)
    return frame.reindex(columns=columns)


def write_outputs(
    entries: list[dict], coverage: list[dict], review: list[dict]
) -> pd.DataFrame:
    """Write the three CSVs (overrides already applied to ``entries`` frame).

    Returns the final MVA frame so the caller can print a summary.
    """
    schema.DATA_DIR.mkdir(parents=True, exist_ok=True)
    mva = _to_frame(entries, schema.MVA_COLUMNS)
    mva = apply_overrides(mva, OVERRIDES_CSV)
    mva = _to_frame(mva.to_dict("records"), schema.MVA_COLUMNS)

    coverage_frame = _to_frame(coverage, schema.COVERAGE_COLUMNS)
    review_frame = _to_frame(review, schema.REVIEW_COLUMNS)

    mva.to_csv(MVA_CSV, index=False)
    coverage_frame.to_csv(COVERAGE_CSV, index=False)
    review_frame.to_csv(REVIEW_CSV, index=False)
    return mva


def print_summary(mva: pd.DataFrame, coverage: list[dict], review: list[dict]) -> None:
    """Per-year coverage summary: files, MVA rows, subtype mix, review count."""
    print(f"\nwrote {MVA_CSV.name} ({len(mva)} MVA rows)")
    print(f"wrote {COVERAGE_CSV.name} ({len(coverage)} coverage rows)")
    print(f"wrote {REVIEW_CSV.name} ({len(review)} review rows)")

    print("\nper-year coverage:")
    by_year_files: Counter = Counter()
    by_year_mva: Counter = Counter()
    for cov in coverage:
        year = (cov.get("week_start") or "")[:4] or "????"
        by_year_files[year] += 1
        by_year_mva[year] += int(cov.get("mva_count", 0) or 0)
    for year in sorted(set(by_year_files) | set(by_year_mva)):
        print(
            f"  {year}: {by_year_files[year]:3d} file(s), "
            f"{by_year_mva[year]:4d} MVA row(s)"
        )

    if not mva.empty:
        print("\nMVA subtype mix:")
        for subtype, count in mva["mva_subtype"].value_counts().items():
            print(f"  {subtype:22s} {count}")

    unparseable = [c["source_file"] for c in coverage if c.get("status") == "unparseable"]
    if unparseable:
        print(f"\n{len(unparseable)} unparseable file(s):", file=sys.stderr)
        for name in unparseable:
            print(f"  UNPARSEABLE: {name}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--logs-dir",
        type=Path,
        default=PD_LOGS_DIR,
        help="directory to scan for *.pdf (default data/pd_logs)",
    )
    args = parser.parse_args(argv)

    logs_dir = args.logs_dir
    pdf_paths = find_pdfs(logs_dir)
    if not pdf_paths:
        print(f"no PDFs under {logs_dir}; nothing to parse", file=sys.stderr)
        # Still emit empty CSVs so downstream reads never fail on a missing file.
        write_outputs([], [], [])
        return 0

    print(f"parsing {len(pdf_paths)} PDF(s) under {logs_dir}")
    entries, coverage, review = parse_all(pdf_paths)
    mva = write_outputs(entries, coverage, review)
    print_summary(mva, coverage, review)
    return 0


if __name__ == "__main__":
    sys.exit(main())
