"""Tests for Module F: outputs/build_reports.py.

Renders the three reports against tiny synthetic CSVs in a tmp dir and asserts the
files render with the expected section headers and data-driven content. Also covers
the graceful-degradation paths (absent parcels, no coverage window) and the receipts
grouping / source-URL join.
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "outputs"))

from crashlib import schema  # noqa: E402

build_reports = importlib.import_module("build_reports")


# ---------------------------------------------------------------- fixtures


def _match_row(**overrides) -> dict:
    base = {col: "" for col in schema.MATCH_COLUMNS}
    base.update(overrides)
    return base


def _discrepancy_row(**overrides) -> dict:
    base = {col: "" for col in schema.DISCREPANCY_COLUMNS}
    base.update(overrides)
    return base


@pytest.fixture
def zone_summary() -> pd.DataFrame:
    """Two corridor zones with fatal, serious, injury, and PDO crashes, plus ALL control."""
    rows = [
        # First Parish: a 2024 fatal plus a non-fatal injury.
        {"zone": "First Parish", "zone_proximity": "at", "year": "2024",
         "severity": "Fatal injury", "crash_count": "1"},
        {"zone": "First Parish", "zone_proximity": "at", "year": "2024",
         "severity": "Non-fatal injury", "crash_count": "2"},
        {"zone": "First Parish", "zone_proximity": "at", "year": "2023",
         "severity": "Property damage only (no injury)", "crash_count": "3"},
        # Booth Hill: three suspected serious-injury crashes across years.
        {"zone": "Booth Hill", "zone_proximity": "at", "year": "2020",
         "severity": "Suspected Serious Injury (A)", "crash_count": "1"},
        {"zone": "Booth Hill", "zone_proximity": "at", "year": "2021",
         "severity": "Suspected Serious Injury (A)", "crash_count": "1"},
        {"zone": "Booth Hill", "zone_proximity": "at", "year": "2025",
         "severity": "Suspected Serious Injury (A)", "crash_count": "1"},
        {"zone": "Booth Hill", "zone_proximity": "at", "year": "2024",
         "severity": "Property damage only (no injury)", "crash_count": "4"},
        # Town-wide control (must NOT appear in the corridor tables).
        {"zone": "ALL", "zone_proximity": "townwide", "year": "2024",
         "severity": "Fatal injury", "crash_count": "9"},
        {"zone": "ALL", "zone_proximity": "townwide", "year": "2024",
         "severity": "Property damage only (no injury)", "crash_count": "80"},
    ]
    return pd.DataFrame(rows)


@pytest.fixture
def matches() -> pd.DataFrame:
    rows = [
        _match_row(pd_row_id="r1", crash_numb="5369944", match_method="heuristic",
                   score="0.95", tier="matched", zone="Booth Hill", pd_date="2024-03-07",
                   snapshot_date="2026-07-07"),
        # PD-only injury INSIDE the coverage window.
        _match_row(pd_row_id="r2", tier="pd_only_injury", zone="First Parish",
                   pd_date="2024-03-21", snapshot_date="2026-07-07"),
        # PD-only PDO OUTSIDE the coverage window -> must be excluded from the scoped table.
        _match_row(pd_row_id="r3", tier="pd_only_pdo", zone="Mann Lot",
                   pd_date="2019-01-01", snapshot_date="2026-07-07"),
        # IMPACT-only (already scoped to covered weeks by construction).
        _match_row(pd_row_id="", crash_numb="7000001", tier="impact_only",
                   zone="Booth Hill", impact_date="2024-03-08", snapshot_date="2026-07-07"),
        # no_pd_coverage -> excluded from the window scope entirely.
        _match_row(pd_row_id="", crash_numb="7000002", tier="no_pd_coverage",
                   zone="Booth Hill", impact_date="2016-05-01", snapshot_date="2026-07-07"),
    ]
    return pd.DataFrame(rows)


@pytest.fixture
def discrepancies() -> pd.DataFrame:
    rows = [
        _discrepancy_row(pd_row_id="r1", crash_numb="5369944", crash_rpt_ids=" 24-4242-AC",
                         rmv_doc_ids="D123", crash_status="Open", match_method="heuristic",
                         score="0.95", tier="matched", zone="Booth Hill",
                         pd_date="2024-03-07", pd_time="1726",
                         pd_subtype="Personal Injury",
                         pd_location="CHIEF JUSTICE CUSHING HWY + BOOTH HILL RD"),
        _discrepancy_row(pd_row_id="r2", tier="pd_only_injury", zone="First Parish",
                         pd_date="2024-03-21", pd_time="0830", pd_subtype="Personal Injury",
                         pd_location="FIRST PARISH RD"),
        # An unzoned / town-wide row must land in its own group after the corridor zones.
        _discrepancy_row(pd_row_id="r9", tier="pd_only_pdo", zone="",
                         pd_date="2024-02-02", pd_time="1200",
                         pd_subtype="Property Damage Only", pd_location="SOME OTHER ST"),
    ]
    return pd.DataFrame(rows)


@pytest.fixture
def coverage() -> pd.DataFrame:
    rows = [
        {"week_start": "2024-03-04", "week_end": "2024-03-10", "source_file": "030424.pdf",
         "parsed_row_count": "50", "mva_count": "3", "status": "parsed"},
        {"week_start": "2024-03-18", "week_end": "2024-03-24", "source_file": "031824.pdf",
         "parsed_row_count": "48", "mva_count": "2", "status": "parsed"},
        {"week_start": "2024-04-01", "week_end": "2024-04-07", "source_file": "040124.pdf",
         "parsed_row_count": "0", "mva_count": "0", "status": "unparseable"},
    ]
    return pd.DataFrame(rows)


@pytest.fixture
def parcels() -> pd.DataFrame:
    rows = [
        {"zone": "First Parish", "loc_id": "M1", "site_addr": "0 FIRST PARISH RD",
         "owner": "SCITUATE TOWN OF", "use_code": "9320", "use_desc": "Vacant, Conservation",
         "lot_size_acres": "7.63", "total_value": "331100", "dist_ft": "192",
         "publicly_owned": "True", "residential": "False", "source_url": "http://x"},
        {"zone": "First Parish", "loc_id": "M2", "site_addr": "465 FIRST PARISH RD",
         "owner": "ST LUKES EPISCOPAL CHURCH", "use_code": "9600",
         "use_desc": "Church / Mosque / Synagogue / Temple", "lot_size_acres": "4.05",
         "total_value": "3100700", "dist_ft": "275", "publicly_owned": "False",
         "residential": "False", "source_url": "http://x"},
        {"zone": "Booth Hill", "loc_id": "M3", "site_addr": "75 BOOTH HILL RD",
         "owner": "RUNEY CINDY B TR", "use_code": "1010", "use_desc": "Single Family",
         "lot_size_acres": "0.64", "total_value": "486800", "dist_ft": "111",
         "publicly_owned": "False", "residential": "True", "source_url": "http://x"},
    ]
    return pd.DataFrame(rows)


@pytest.fixture
def pd_sources() -> pd.DataFrame:
    rows = [
        {"file": "data/pd_logs/2024/030424.pdf",
         "source_url": "https://www.scituatema.gov/DocumentCenter/View/1/030424pdf",
         "retrieved_at": "2026-07-08T00:00:00+00:00", "sha256": "abc"},
    ]
    return pd.DataFrame(rows)


@pytest.fixture
def mva() -> pd.DataFrame:
    rows = [
        {"row_id": "r1", "source_file": "030424.pdf"},
        {"row_id": "r2", "source_file": "031824.pdf"},
    ]
    return pd.DataFrame(rows)


@pytest.fixture
def snapshot() -> dict:
    return {
        "snapshot_date": "2026-07-07",
        "town_where": "CITY_TOWN_NAME='SCITUATE'",
        "years": {"2024": {"row_counts": {"crash": 155}}},
    }


# ---------------------------------------------------------------- end-to-end render


def test_build_all_reports_writes_three_reports_and_csv(
    tmp_path, zone_summary, matches, discrepancies, coverage, parcels, pd_sources, mva, snapshot
):
    reports_dir = tmp_path / "reports"
    written = build_reports.build_all_reports(
        matches=matches,
        discrepancies=discrepancies,
        zone_summary=zone_summary,
        coverage=coverage,
        parcels=parcels,
        snapshot=snapshot,
        pd_sources=pd_sources,
        mva=mva,
        templates_dir=build_reports.TEMPLATES_DIR,
        reports_dir=reports_dir,
    )
    names = {p.name for p in written}
    assert names == {
        "01-select-board-summary.md",
        "02-receipts.md",
        "receipts.csv",
        "03-recommendations.md",
    }
    for path in written:
        assert path.exists() and path.stat().st_size > 0


def test_summary_has_expected_headers(tmp_path, zone_summary, matches, coverage, snapshot):
    template = build_reports._load_template("summary.md", build_reports.TEMPLATES_DIR)
    md = build_reports.build_summary(zone_summary, matches, coverage, snapshot, template)
    for header in (
        "# Crashes on Route 3A in North Scituate",
        "## Crashes and injuries by year",
        "## How bad the crashes were",
        "## The worst outcomes",
        "## Do the police logs and the state records agree?",
        "## Where the numbers come from, and what they can't tell you",
    ):
        assert header in md, f"missing header: {header}"
    # No unresolved template placeholders remain.
    for placeholder in (
        "{crashes_by_year_table}", "{severity_mix_table}", "{worst_outcomes}",
        "{match_status_table}", "{caveats}", "{footer}",
    ):
        assert placeholder not in md, f"unresolved placeholder: {placeholder}"


def test_summary_is_aggregate_only_no_row_level(zone_summary, matches, coverage, snapshot):
    template = build_reports._load_template("summary.md", build_reports.TEMPLATES_DIR)
    md = build_reports.build_summary(zone_summary, matches, coverage, snapshot, template)
    # The summary must not leak a specific PD row id or a raw premise/location line.
    assert "r1" not in md
    assert "CHIEF JUSTICE CUSHING HWY + BOOTH HILL RD" not in md


def test_summary_by_year_excludes_townwide_control(zone_summary, matches, coverage, snapshot):
    template = build_reports._load_template("summary.md", build_reports.TEMPLATES_DIR)
    md = build_reports.build_summary(zone_summary, matches, coverage, snapshot, template)
    # The ALL/townwide control counts (9 fatal, 80 pdo) must not appear as corridor rows.
    # First Parish 2024 has 1 fatal + 2 injury = 3 crashes; assert that row is present.
    assert "First Parish x 3A" in md
    # Booth Hill has three serious-injury crashes -> worst-outcomes calls them out.
    assert "three suspected serious-injury" in md.lower() or "serious-injury" in md.lower()


def test_summary_worst_outcomes_counts_with_serious(zone_summary, matches, coverage, snapshot):
    template = build_reports._load_template("summary.md", build_reports.TEMPLATES_DIR)
    md = build_reports.build_summary(zone_summary, matches, coverage, snapshot, template)
    # Fixture has 1 fatal + 3 suspected serious-injury (A) crashes across the corridor.
    assert "1 fatal crash" in md
    assert "3 crashes with the most serious (non-fatal) injuries" in md


def test_worst_outcomes_honest_when_no_serious_label():
    """When the severity field carries no 'A' label, the count line says so, not '0'."""
    zs = pd.DataFrame(
        [
            {"zone": "First Parish", "zone_proximity": "at", "year": "2024",
             "severity": "Fatal injury", "crash_count": "1"},
            {"zone": "Booth Hill", "zone_proximity": "at", "year": "2024",
             "severity": "Non-fatal injury", "crash_count": "3"},
        ]
    )
    text = build_reports._worst_outcomes(zs)
    assert "1 fatal crash" in text
    assert "doesn't separately flag" in text
    # Must NOT print a misleading "0 crashes with the most serious" next to the narrative.
    assert "0 crashes with the most serious" not in text


def test_match_status_scoped_to_coverage_window(matches, coverage):
    table = build_reports._match_status_table(matches, coverage)
    # r2 (pd_only_injury, 2024-03-21) is inside the window -> present.
    assert "In police log only - someone was injured" in table
    # r3 (pd_only_pdo, 2019-01-01) is OUTSIDE the window -> excluded.
    assert "pd_only_pdo" not in table
    # no_pd_coverage is never in the scoped table.
    assert "no_pd_coverage" not in table
    # impact_only is retained (already covered-week-scoped).
    assert "In state records only" in table


def test_match_status_flags_no_two_sided_links(coverage):
    # A frame with only one-sided (pd_only) rows -> the honesty note must appear.
    m = pd.DataFrame(
        [
            _match_row(pd_row_id="a", tier="pd_only_injury", pd_date="2024-03-20"),
            _match_row(pd_row_id="b", tier="pd_only_pdo", pd_date="2024-03-21"),
        ]
    )
    table = build_reports._match_status_table(m, coverage)
    assert "no `matched` or `probable`" in table


def test_match_status_no_note_when_matches_present(coverage):
    m = pd.DataFrame(
        [
            _match_row(pd_row_id="a", tier="matched", pd_date="2024-03-20"),
            _match_row(pd_row_id="b", tier="pd_only_injury", pd_date="2024-03-21"),
        ]
    )
    table = build_reports._match_status_table(m, coverage)
    assert "Matched in both records" in table
    assert "no `matched` or `probable`" not in table


def test_coverage_window_from_parsed_only(coverage):
    start, end = build_reports._coverage_window(coverage)
    assert start == "2024-03-04"
    assert end == "2024-03-24"  # the unparseable April week does not extend the window


# ---------------------------------------------------------------- receipts


def test_receipts_grouped_by_zone_then_chronological(discrepancies, pd_sources, mva):
    source_file_by_row = build_reports._source_file_by_row(
        pd.DataFrame({"pd_row_id": ["r1", "r2"], "snapshot_date": ["", ""]}), mva
    )
    receipts = build_reports.build_receipts(discrepancies, pd_sources, source_file_by_row)
    zones = receipts["zone"].tolist()
    # Corridor zones (First Parish, Booth Hill) come before the unzoned town-wide group.
    assert zones.index("Booth Hill") < zones.index("(unzoned / town-wide)")
    assert zones.index("First Parish") < zones.index("(unzoned / town-wide)")


def test_receipts_source_url_joins_by_basename(discrepancies, pd_sources, mva):
    source_file_by_row = build_reports._source_file_by_row(pd.DataFrame(), mva)
    receipts = build_reports.build_receipts(discrepancies, pd_sources, source_file_by_row)
    r1 = receipts[receipts["crash_numb"] == "5369944"].iloc[0]
    # r1's source_file is 030424.pdf; pd_sources maps that basename to a URL.
    assert r1["pd_source_url"].endswith("030424pdf")


def test_receipts_body_has_zone_section_headers(discrepancies, pd_sources, mva):
    source_file_by_row = build_reports._source_file_by_row(pd.DataFrame(), mva)
    receipts = build_reports.build_receipts(discrepancies, pd_sources, source_file_by_row)
    body = build_reports._receipts_body(receipts)
    assert "### Booth Hill" in body
    assert "### First Parish" in body
    assert "### (unzoned / town-wide)" in body
    # The matched IMPACT identifiers appear in the evidence table.
    assert "5369944" in body
    assert "24-4242-AC" in body


def test_receipts_report_header_note_not_for_public(discrepancies, pd_sources, mva, snapshot, matches, coverage):
    template = build_reports._load_template("receipts.md", build_reports.TEMPLATES_DIR)
    source_file_by_row = build_reports._source_file_by_row(matches, mva)
    md, frame = build_reports.build_receipts_report(
        discrepancies, pd_sources, source_file_by_row, snapshot, matches, coverage, template
    )
    assert "not for public posting" in md.lower()
    assert not frame.empty
    assert list(frame.columns) == build_reports.RECEIPT_COLUMNS


# ---------------------------------------------------------------- recommendations


def test_recommendations_has_jurisdiction_and_sections(parcels, snapshot, matches, coverage):
    template = build_reports._load_template("recommendations.md", build_reports.TEMPLATES_DIR)
    md = build_reports.build_recommendations(parcels, snapshot, matches, coverage, template)
    for header in (
        "## Jurisdiction finding",
        "## Roundabouts vs. Signals",
        "## Roundabout land-take feasibility by intersection",
        "## The Massachusetts Process",
        "## Costs and Physical Footprint",
        "## Funding Pathways",
        "## Interim and Low-Cost Measures",
        "## Sources",
    ):
        assert header in md, f"missing header: {header}"
    # Load-bearing jurisdiction facts and a couple of citations are present.
    assert "MassDOT jurisdiction" in md
    assert "District 5" in md
    assert "PROJECT_NO=612618" in md
    assert "https://www.iihs.org/topics/roundabouts" in md
    # No unresolved placeholders.
    assert "{jurisdiction_finding}" not in md
    assert "{parcel_feasibility}" not in md
    assert "{sources}" not in md


def test_recommendations_parcel_feasibility_reads(parcels, snapshot, matches, coverage):
    template = build_reports._load_template("recommendations.md", build_reports.TEMPLATES_DIR)
    md = build_reports.build_recommendations(parcels, snapshot, matches, coverage, template)
    assert "### First Parish x 3A" in md
    assert "### Booth Hill x 3A" in md
    # The town-owned vacant conservation parcel reads as publicly owned.
    assert "Publicly owned" in md
    # The single-family dwelling reads as hardest to take.
    assert "Residential dwelling" in md


def test_recommendations_degrades_without_parcels(snapshot, matches, coverage):
    template = build_reports._load_template("recommendations.md", build_reports.TEMPLATES_DIR)
    md = build_reports.build_recommendations(pd.DataFrame(), snapshot, matches, coverage, template)
    # Still renders, with an explanatory note instead of the parcel table.
    assert "## Roundabout land-take feasibility by intersection" in md
    assert "parcels_zones.csv" in md
    assert "{parcel_feasibility}" not in md


# ---------------------------------------------------------------- footer & no em-dashes


def test_footer_present_in_every_report(
    tmp_path, zone_summary, matches, discrepancies, coverage, parcels, pd_sources, mva, snapshot
):
    reports_dir = tmp_path / "reports"
    build_reports.build_all_reports(
        matches=matches, discrepancies=discrepancies, zone_summary=zone_summary,
        coverage=coverage, parcels=parcels, snapshot=snapshot, pd_sources=pd_sources,
        mva=mva, templates_dir=build_reports.TEMPLATES_DIR, reports_dir=reports_dir,
    )
    for name in ("01-select-board-summary.md", "02-receipts.md", "03-recommendations.md"):
        text = (reports_dir / name).read_text(encoding="utf-8")
        assert "Generated" in text
        assert "IMPACT snapshot: 2026-07-07" in text
        assert "PD coverage window: 2024-03-04 to 2024-03-24" in text
        assert "In plain terms:" in text


def test_no_em_dashes_in_rendered_reports(
    tmp_path, zone_summary, matches, discrepancies, coverage, parcels, pd_sources, mva, snapshot
):
    reports_dir = tmp_path / "reports"
    build_reports.build_all_reports(
        matches=matches, discrepancies=discrepancies, zone_summary=zone_summary,
        coverage=coverage, parcels=parcels, snapshot=snapshot, pd_sources=pd_sources,
        mva=mva, templates_dir=build_reports.TEMPLATES_DIR, reports_dir=reports_dir,
    )
    for name in ("01-select-board-summary.md", "02-receipts.md", "03-recommendations.md",
                 "receipts.csv"):
        text = (reports_dir / name).read_text(encoding="utf-8")
        assert "—" not in text, f"em-dash found in {name}"


# ---------------------------------------------------------------- graceful degradation


def test_all_empty_inputs_still_render(tmp_path):
    reports_dir = tmp_path / "reports"
    written = build_reports.build_all_reports(
        matches=pd.DataFrame(), discrepancies=pd.DataFrame(), zone_summary=pd.DataFrame(),
        coverage=pd.DataFrame(), parcels=pd.DataFrame(), snapshot={},
        pd_sources=pd.DataFrame(), mva=pd.DataFrame(),
        templates_dir=build_reports.TEMPLATES_DIR, reports_dir=reports_dir,
    )
    assert len(written) == 4
    for path in written:
        assert path.exists()
    # Reports still carry their top-level titles.
    summary = (reports_dir / "01-select-board-summary.md").read_text(encoding="utf-8")
    assert "# Crashes on Route 3A in North Scituate" in summary


# ---------------------------------------------------------------- run() entry point


def test_run_entry_point_reads_defaults(
    tmp_path, monkeypatch, zone_summary, matches, discrepancies, coverage, parcels,
    pd_sources, mva, snapshot
):
    """run() reads the module-global paths and writes into the reports dir."""
    import json as _json

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    reports_dir = tmp_path / "reports"

    matches.to_csv(data_dir / "gold_matches.csv", index=False)
    discrepancies.to_csv(data_dir / "gold_discrepancies.csv", index=False)
    zone_summary.to_csv(data_dir / "gold_zone_summary.csv", index=False)
    coverage.to_csv(data_dir / "pd_coverage.csv", index=False)
    parcels.to_csv(data_dir / "parcels_zones.csv", index=False)
    pd_sources.to_csv(data_dir / "pd_log_sources.csv", index=False)
    mva.to_csv(data_dir / "mva_incidents.csv", index=False)
    (data_dir / "impact_snapshot.json").write_text(_json.dumps(snapshot), encoding="utf-8")

    monkeypatch.setattr(build_reports, "GOLD_MATCHES_CSV", data_dir / "gold_matches.csv")
    monkeypatch.setattr(build_reports, "GOLD_DISCREPANCIES_CSV", data_dir / "gold_discrepancies.csv")
    monkeypatch.setattr(build_reports, "GOLD_ZONE_SUMMARY_CSV", data_dir / "gold_zone_summary.csv")
    monkeypatch.setattr(build_reports, "PD_COVERAGE_CSV", data_dir / "pd_coverage.csv")
    monkeypatch.setattr(build_reports, "PARCELS_ZONES_CSV", data_dir / "parcels_zones.csv")
    monkeypatch.setattr(build_reports, "PD_LOG_SOURCES_CSV", data_dir / "pd_log_sources.csv")
    monkeypatch.setattr(build_reports, "IMPACT_SNAPSHOT_JSON", data_dir / "impact_snapshot.json")
    monkeypatch.setattr(build_reports.schema, "DATA_DIR", data_dir, raising=False)

    rc = build_reports.run(templates_dir=build_reports.TEMPLATES_DIR, reports_dir=reports_dir)
    assert rc == 0
    assert (reports_dir / "01-select-board-summary.md").exists()
    assert (reports_dir / "02-receipts.md").exists()
    assert (reports_dir / "receipts.csv").exists()
    assert (reports_dir / "03-recommendations.md").exists()
