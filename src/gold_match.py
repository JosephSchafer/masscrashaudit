"""Gold stage: silver tables -> matched/discrepancy/zone-summary tables.

Reads ``silver_pd_incidents`` and ``silver_impact_crash`` (plus ``bronze_pd_coverage``
for the coverage-window tiering), runs ``crashlib.match.run_matching`` via the shared
``crashlib.pipeline`` wrapper, and writes three Delta tables:
- ``{catalog}.crash.gold_matches``       -- MATCH_COLUMNS
- ``{catalog}.crash.gold_discrepancies`` -- DISCREPANCY_COLUMNS
- ``{catalog}.crash.gold_zone_summary``  -- zone x year x severity crash counts,
  town-wide control (zone ``ALL``) included.

The matching itself lives in crashlib (pure pandas, unit-tested locally); this file
is the Spark read/write boundary only. No ``df.cache()``/``persist``.
"""
from __future__ import annotations

from datetime import date

import pandas as pd

from crashlib import pipeline, schema

# Reuse silver's pandas <-> Spark helpers so both stages read/write tables identically.
from silver import _fq, _read_pandas, _write_pandas  # noqa: E402


def _snapshot_date(impact: pd.DataFrame) -> str:
    """Extract-snapshot date for the gold tables: from IMPACT if present, else today."""
    if "_snapshot_date" in impact.columns:
        values = impact["_snapshot_date"].astype("string").fillna("").str.strip()
        non_empty = values[values.ne("")]
        if not non_empty.empty:
            return non_empty.iloc[0]
    return date.today().isoformat()


def run(spark, catalog: str) -> dict[str, int]:
    """Build gold_matches, gold_discrepancies, gold_zone_summary. Returns {table: rows}."""
    # Aliases/zones for matching -- match.py re-normalizes internally, so pass the
    # same dims silver used (loaded from the bronze dim tables).
    from silver import _load_aliases_from_bronze, _load_zones_from_bronze

    silver_pd = _read_pandas(spark, catalog, "silver_pd_incidents")
    silver_impact = _read_pandas(spark, catalog, "silver_impact_crash")
    coverage = _read_pandas(spark, catalog, "bronze_pd_coverage")

    aliases = _load_aliases_from_bronze(spark, catalog)
    zone_list = _load_zones_from_bronze(spark, catalog)

    snapshot = _snapshot_date(silver_impact)

    matches, discrepancies = pipeline.run_gold_matching(
        silver_pd=silver_pd,
        silver_impact=silver_impact,
        aliases=aliases,
        zone_list=zone_list,
        coverage=coverage,
        snapshot_date=snapshot,
    )
    zone_summary = pipeline.build_zone_summary(silver_impact)

    written: dict[str, int] = {}
    written["gold_matches"] = _write_pandas(spark, catalog, "gold_matches", matches)
    written["gold_discrepancies"] = _write_pandas(
        spark, catalog, "gold_discrepancies", discrepancies
    )
    written["gold_zone_summary"] = _write_pandas(
        spark, catalog, "gold_zone_summary", zone_summary
    )
    return written
