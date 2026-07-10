"""Build data/review_queue.csv: the human-review worklist for gold matches.

One row per gold row needing a human decision (tier ``probable`` or
``pd_only_injury``), with both sides' fields laid out side by side, an
auto-computed ``impact_within_1day`` evidence count, and three decision
columns Joe fills in:

- ``review_status``   -- '' | 'accepted' | 'rejected'
- ``verified_absent`` -- '' | 'yes' | 'no'   (pd_only_injury rows only)
- ``reviewer_notes``  -- free text

Re-running REGENERATES the queue from the latest gold tables but PRESERVES
previously entered decisions, keyed on (pd_row_id, crash_numb). Zone rows
(the four Route 3A intersections) sort to the top, pd_only_injury before
probable, then chronological.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from crashlib import schema  # noqa: E402

QUEUE_CSV = schema.DATA_DIR / "review_queue.csv"

CARRY_COLUMNS = ["pd_row_id", "tier", "zone", "zone_proximity", "pd_date", "pd_time",
                 "pd_subtype", "pd_location", "source_file", "crash_numb", "impact_date",
                 "impact_time", "impact_rdwy", "impact_severity", "crash_rpt_ids",
                 "match_method", "score"]
DECISION_COLUMNS = ["review_status", "verified_absent", "reviewer_notes"]
REVIEW_TIERS = ["pd_only_injury", "probable"]


def _parse_iso(value: str) -> datetime | None:
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d")
    except ValueError:
        return None


def _impact_dates(impact: pd.DataFrame) -> list[datetime]:
    """Crash dates for every IMPACT row, tolerant of the three date encodings."""
    from crashlib.match import _parse_date  # same tolerant parser the matcher uses

    dates = []
    for _, row in impact.iterrows():
        for col in ("CRASH_DATE_TEXT", "CRASH_DATETIME", "CRASH_DATE"):
            value = row.get(col)
            if pd.notna(value) and str(value).strip():
                parsed = _parse_date(value)
                if parsed is not None:
                    dates.append(parsed)
                break
    return dates


def build_queue(
    discrepancies_path: Path = schema.DATA_DIR / "gold_discrepancies.csv",
    impact_path: Path = schema.DATA_DIR / "impact_crash.csv",
    queue_path: Path = QUEUE_CSV,
) -> pd.DataFrame:
    gold = pd.read_csv(discrepancies_path, dtype=str).fillna("")
    queue = gold[gold["tier"].isin(REVIEW_TIERS)].copy()
    queue = queue[[c for c in CARRY_COLUMNS if c in queue.columns]]

    # Machine pre-check: how many IMPACT crashes exist within +/-1 day of the PD
    # date, town-wide. 0 makes 'verified_absent' fast; >0 tells the reviewer how
    # many candidate records to eyeball.
    impact_dates = _impact_dates(pd.read_csv(impact_path, dtype=str))
    counts = []
    for _, row in queue.iterrows():
        pd_date = _parse_iso(row["pd_date"])
        if pd_date is None:
            counts.append("")
            continue
        window = sum(1 for d in impact_dates if abs((d - pd_date).days) <= 1)
        counts.append(str(window))
    queue["impact_within_1day"] = counts

    for col in DECISION_COLUMNS:
        queue[col] = ""

    # Preserve any decisions already entered in an existing queue file.
    preserved = 0
    if queue_path.exists():
        old = pd.read_csv(queue_path, dtype=str).fillna("")
        if all(c in old.columns for c in ("pd_row_id", "crash_numb", *DECISION_COLUMNS)):
            old_key = old.set_index(["pd_row_id", "crash_numb"])
            for idx, row in queue.iterrows():
                key = (row["pd_row_id"], row["crash_numb"])
                if key in old_key.index:
                    prior = old_key.loc[key]
                    if isinstance(prior, pd.DataFrame):
                        prior = prior.iloc[0]
                    for col in DECISION_COLUMNS:
                        if str(prior.get(col, "")).strip():
                            queue.at[idx, col] = prior[col]
                            preserved += 1

    tier_rank = {tier: i for i, tier in enumerate(REVIEW_TIERS)}
    queue["_zone_rank"] = (queue["zone"].str.strip() == "").astype(int)
    queue["_tier_rank"] = queue["tier"].map(tier_rank)
    queue = queue.sort_values(["_zone_rank", "_tier_rank", "pd_date", "pd_time"])
    queue = queue.drop(columns=["_zone_rank", "_tier_rank"])

    queue.to_csv(queue_path, index=False)
    print(f"[review_queue] wrote {queue_path} ({len(queue)} rows; "
          f"{(queue['tier'] == 'pd_only_injury').sum()} pd_only_injury, "
          f"{(queue['tier'] == 'probable').sum()} probable; "
          f"{preserved} prior decision cells preserved)")
    remaining = (queue["review_status"].str.strip() == "").sum()
    print(f"[review_queue] rows still needing a decision: {remaining}")
    return queue


if __name__ == "__main__":
    build_queue()
