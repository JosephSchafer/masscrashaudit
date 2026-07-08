"""Unit tests for crashlib.pipeline (Module E's shared pandas transforms).

Peer modules (crashlib.normalize / zones / match) are used when present and stubbed
otherwise (see conftest_moduleE). We import pipeline AFTER ensuring peers, so the
module-level ``from crashlib import normalize, zones`` binds successfully either way.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from conftest_moduleE import ensure_peer_modules  # noqa: E402

PEER_STATUS = ensure_peer_modules()

from crashlib import pipeline, schema  # noqa: E402


# ---------------------------------------------------------------- helpers


def _mva_row(**overrides) -> dict:
    base = {col: "" for col in schema.MVA_COLUMNS}
    base.update(overrides)
    return base


# ---------------------------------------------------------------- time rounding


def test_round_time_to_15():
    assert pipeline._round_time_to_15("1726") == "1730"
    assert pipeline._round_time_to_15("1722") == "1715"
    assert pipeline._round_time_to_15("0000") == "0000"
    assert pipeline._round_time_to_15("0007") == "0000"
    # Passes through unparseable / empty unchanged.
    assert pipeline._round_time_to_15("") == ""
    assert pipeline._round_time_to_15("abcd") == "abcd"


# ---------------------------------------------------------------- typing


def test_type_mva_incidents_fills_missing_columns():
    df = pd.DataFrame([{"date": "2024-03-07", "location_raw": "MAIN ST"}])
    typed = pipeline.type_mva_incidents(df)
    for col in schema.MVA_COLUMNS:
        assert col in typed.columns
    assert typed.loc[0, "call_type"] == ""
    assert str(typed["page"].dtype) == "Int64"


def test_type_impact_crash_resolves_time_and_coords():
    df = pd.DataFrame(
        [
            {"CRASH_TIME_2": "1726", "CRASH_TIME": "9999", "LAT": "42.21", "LON": "-70.79",
             "RDWY": "CHIEF JUSTICE CUSHING HWY", "CROSS_ST": "BOOTH HILL RD"},
            {"CRASH_TIME_2": "", "CRASH_TIME": "0815", "LAT": "", "LON": "",
             "RDWY": "FIRST PARISH RD", "CROSS_ST": ""},
        ]
    )
    typed = pipeline.type_impact_crash(df)
    # Open-year time wins when present; closed-year time used when _2 is blank.
    assert typed.loc[0, "crash_time"] == "1726"
    assert typed.loc[1, "crash_time"] == "0815"
    assert typed.loc[0, "impact_lat"] == pytest.approx(42.21)
    assert pd.isna(typed.loc[1, "impact_lat"])
    assert typed.loc[0, "impact_road"] == "CHIEF JUSTICE CUSHING HWY"
    assert typed.loc[0, "impact_cross"] == "BOOTH HILL RD"


# ---------------------------------------------------------------- dedupe


def test_dedupe_by_refer_to_case_keeps_earliest_and_aggregates_sources():
    rows = [
        _mva_row(date="2024-03-17", time="1300", refer_to_case="24-4926-A-AR",
                 location_raw="ELM ST", source_file="a.pdf", canonical_location="ELM STREET"),
        _mva_row(date="2024-03-17", time="1305", refer_to_case="24-4926-A-AR",
                 location_raw="ELM ST", source_file="b.pdf", canonical_location="ELM STREET"),
    ]
    df = pd.DataFrame(rows)
    result = pipeline.dedupe_pd_incidents(df)
    assert result.dropped == 1
    assert len(result.frame) == 1
    kept = result.frame.iloc[0]
    assert kept["time"] == "1300"  # earliest kept
    assert kept["source_file"] == "a.pdf, b.pdf"  # provenance aggregated, sorted


def test_dedupe_fallback_key_rounds_time_and_uses_location():
    rows = [
        _mva_row(date="2024-03-07", time="1726", location_raw="CJC HWY",
                 source_file="x.pdf", canonical_location="ROUTE 3A / BOOTH HILL ROAD"),
        # 3 minutes later, same canonical location -> same 15-min bucket -> dup.
        _mva_row(date="2024-03-07", time="1729", location_raw="CJC HWY",
                 source_file="y.pdf", canonical_location="ROUTE 3A / BOOTH HILL ROAD"),
        # Different location, same time -> distinct.
        _mva_row(date="2024-03-07", time="1726", location_raw="FIRST PARISH",
                 source_file="z.pdf", canonical_location="FIRST PARISH ROAD"),
    ]
    df = pd.DataFrame(rows)
    result = pipeline.dedupe_pd_incidents(df)
    assert result.dropped == 1
    assert len(result.frame) == 2


def test_dedupe_requires_canonical_column():
    df = pd.DataFrame([_mva_row(date="2024-01-01")])
    with pytest.raises(ValueError):
        pipeline.dedupe_pd_incidents(df)


def test_dedupe_empty_frame():
    df = pd.DataFrame(columns=[*schema.MVA_COLUMNS, pipeline.CANONICAL_COL])
    result = pipeline.dedupe_pd_incidents(df)
    assert result.dropped == 0
    assert result.frame.empty


# ---------------------------------------------------------------- zone summary


def test_build_zone_summary_has_townwide_control():
    df = pd.DataFrame(
        [
            {"_year": "2024", "CRASH_SEVERITY_DESCR": "Property damage only (none injured)",
             "zone": "Booth Hill", "zone_proximity": "at"},
            {"_year": "2024", "CRASH_SEVERITY_DESCR": "Non-fatal injury",
             "zone": "Booth Hill", "zone_proximity": "at"},
            {"_year": "2024", "CRASH_SEVERITY_DESCR": "Non-fatal injury",
             "zone": None, "zone_proximity": ""},  # un-zoned, control only
        ]
    )
    summary = pipeline.build_zone_summary(df)
    assert list(summary.columns) == pipeline.ZONE_SUMMARY_COLUMNS
    # Town-wide control present under zone 'ALL'.
    control = summary[summary["zone"] == "ALL"]
    assert not control.empty
    assert control["crash_count"].sum() == 3  # every crash counted town-wide
    # Booth Hill zone rows exclude the un-zoned row.
    booth = summary[summary["zone"] == "Booth Hill"]
    assert booth["crash_count"].sum() == 2


def test_build_zone_summary_empty():
    summary = pipeline.build_zone_summary(pd.DataFrame())
    assert list(summary.columns) == pipeline.ZONE_SUMMARY_COLUMNS
    assert summary.empty


def test_build_zone_summary_without_zone_columns():
    # An IMPACT frame that never had zone assignment still summarizes town-wide.
    df = pd.DataFrame(
        [{"_year": "2024", "CRASH_SEVERITY_DESCR": "Non-fatal injury"}]
    )
    summary = pipeline.build_zone_summary(df)
    assert list(summary.columns) == pipeline.ZONE_SUMMARY_COLUMNS
    assert (summary["zone"] == "ALL").all()  # only the control, no per-zone rows
    assert summary["crash_count"].sum() == 1


def test_build_zone_summary_is_deterministic():
    df = pd.DataFrame(
        [
            {"_year": "2024", "CRASH_SEVERITY_DESCR": "Non-fatal injury",
             "zone": "Mann Lot", "zone_proximity": "at"},
            {"_year": "2023", "CRASH_SEVERITY_DESCR": "Fatal injury",
             "zone": "First Parish", "zone_proximity": "at"},
        ]
    )
    first = pipeline.build_zone_summary(df)
    second = pipeline.build_zone_summary(df.sample(frac=1, random_state=1))
    pd.testing.assert_frame_equal(first, second)


# ---------------------------------------------------------------- full silver build


def test_build_silver_pd_incidents_end_to_end():
    aliases = []  # empty aliases still valid; normalize just canonicalizes
    zone_list = []
    rows = [
        _mva_row(date="2024-03-07", time="1726", call_type="M V A - Personal Injury",
                 mva_subtype="Personal Injury", location_raw="CJC HWY + BOOTH HILL RD",
                 source_file="a.pdf"),
        _mva_row(date="2024-03-07", time="1728", call_type="M V A - Personal Injury",
                 mva_subtype="Personal Injury", location_raw="CJC HWY + BOOTH HILL RD",
                 source_file="b.pdf"),
    ]
    df = pd.DataFrame(rows)
    silver, dedupe = pipeline.build_silver_pd_incidents(df, aliases, zone_list)
    assert pipeline.CANONICAL_COL in silver.columns
    assert pipeline.ZONE_COL in silver.columns
    assert pipeline.ZONE_PROXIMITY_COL in silver.columns
    # Same location within a 15-min bucket -> one row survives.
    assert dedupe.dropped == 1
    assert len(silver) == 1


def test_build_silver_impact_crash_end_to_end():
    df = pd.DataFrame(
        [
            {"_year": "2024", "CRASH_TIME_2": "1726", "LAT": "42.2137", "LON": "-70.7893",
             "RDWY": "CHIEF JUSTICE CUSHING HWY", "CROSS_ST": "BOOTH HILL RD",
             "CRASH_SEVERITY_DESCR": "Non-fatal injury"},
        ]
    )
    silver = pipeline.build_silver_impact_crash(df, [], [])
    assert pipeline.CANONICAL_COL in silver.columns
    assert pipeline.ZONE_COL in silver.columns
    assert silver.loc[0, "crash_time"] == "1726"


# ---------------------------------------------------------------- gold wrapper


def test_run_gold_matching_returns_contract_columns():
    silver_pd = pd.DataFrame(columns=[*schema.MVA_COLUMNS, pipeline.CANONICAL_COL,
                                      pipeline.ZONE_COL, pipeline.ZONE_PROXIMITY_COL])
    silver_impact = pd.DataFrame(columns=["_year", "canonical_location", "zone"])
    coverage = pd.DataFrame(columns=schema.COVERAGE_COLUMNS)
    matches, discrepancies = pipeline.run_gold_matching(
        silver_pd=silver_pd,
        silver_impact=silver_impact,
        aliases=[],
        zone_list=[],
        coverage=coverage,
        snapshot_date="2026-07-07",
    )
    # Every MATCH_COLUMNS/DISCREPANCY_COLUMNS name must be present (contract).
    for col in schema.MATCH_COLUMNS:
        assert col in matches.columns, f"missing match column {col}"
    for col in schema.DISCREPANCY_COLUMNS:
        assert col in discrepancies.columns, f"missing discrepancy column {col}"
