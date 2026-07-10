"""The review queue regenerates from gold but never loses Joe's decisions."""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from crashlib import schema  # noqa: E402
from outputs.build_review_queue import build_queue  # noqa: E402


def _gold_frame() -> pd.DataFrame:
    base = {c: "" for c in schema.DISCREPANCY_COLUMNS}
    rows = []
    for i, (tier, zone) in enumerate(
        [("probable", ""), ("pd_only_injury", "Booth Hill"), ("matched", "")]
    ):
        row = dict(base)
        row.update(
            pd_row_id=f"pd{i}", tier=tier, zone=zone, pd_date="2024-03-07",
            pd_time="1726", crash_numb="900" + str(i) if tier == "probable" else "",
        )
        rows.append(row)
    return pd.DataFrame(rows)


def _impact_frame() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {"CRASH_DATE_TEXT": "03 07 2024"},
            {"CRASH_DATE_TEXT": "03 08 2024"},
            {"CRASH_DATE_TEXT": "06 01 2024"},
        ]
    )


def test_queue_filters_tiers_sorts_zones_and_counts_window(tmp_path):
    gold_path = tmp_path / "gold.csv"
    impact_path = tmp_path / "impact.csv"
    queue_path = tmp_path / "queue.csv"
    _gold_frame().to_csv(gold_path, index=False)
    _impact_frame().to_csv(impact_path, index=False)

    queue = build_queue(gold_path, impact_path, queue_path)

    assert list(queue["tier"]) == ["pd_only_injury", "probable"]  # matched excluded, zone first
    assert set(queue["impact_within_1day"]) == {"2"}  # 03/07 + 03/08 inside +/-1 day


def test_rerun_preserves_decisions(tmp_path):
    gold_path = tmp_path / "gold.csv"
    impact_path = tmp_path / "impact.csv"
    queue_path = tmp_path / "queue.csv"
    _gold_frame().to_csv(gold_path, index=False)
    _impact_frame().to_csv(impact_path, index=False)

    build_queue(gold_path, impact_path, queue_path)
    first = pd.read_csv(queue_path, dtype=str).fillna("")
    first.loc[first["tier"] == "pd_only_injury", "review_status"] = "accepted"
    first.loc[first["tier"] == "pd_only_injury", "reviewer_notes"] = "checked by hand"
    first.to_csv(queue_path, index=False)

    queue = build_queue(gold_path, impact_path, queue_path)
    row = queue[queue["tier"] == "pd_only_injury"].iloc[0]
    assert row["review_status"] == "accepted"
    assert row["reviewer_notes"] == "checked by hand"
