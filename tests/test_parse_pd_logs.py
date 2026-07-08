"""Tests for the PD dispatch-log parser (crashlib.parse) and the ingest script.

Runs against the three frozen REAL Scituate PD PDFs under tests/fixtures/ plus
small synthetic PDFs (built by tests/fixtures/_synthetic.py) for edge cases the
real files lack: a bare ``M V A -``, a location line on the next page, a bare
``Location:`` label, and an image-only PDF.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from crashlib import schema
from crashlib.parse import parse_log_pdf

FIXTURES = Path(__file__).resolve().parent / "fixtures"

REAL_2024 = FIXTURES / "031024.pdf"
REAL_2025 = FIXTURES / "061025.pdf"
REAL_2019 = FIXTURES / "012119_wayback.pdf"


# ---------------------------------------------------------------- synthetic fixtures


def _load_synthetic_module():
    spec = importlib.util.spec_from_file_location(
        "_synthetic", FIXTURES / "_synthetic.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def synthetic():
    """Write the synthetic PDFs into tests/fixtures/ and return their paths."""
    module = _load_synthetic_module()
    paths = {}
    for name, pages in module.synthetic_specs().items():
        paths[name] = module.write_pdf(FIXTURES / name, pages)
    return paths


# ---------------------------------------------------------------- real fixtures present


def test_real_fixtures_exist():
    for path in (REAL_2024, REAL_2025, REAL_2019):
        assert path.exists(), f"missing real fixture {path}"
        assert path.read_bytes()[:5] == b"%PDF-", f"{path} is not a PDF"


# ---------------------------------------------------------------- 031024.pdf (2024)


def test_2024_header_week_from_pdf_not_filename():
    result = parse_log_pdf(REAL_2024)
    cov = result["coverage"]
    assert cov["week_start"] == "2024-03-04"
    assert cov["week_end"] == "2024-03-10"
    assert cov["source_file"] == "031024.pdf"
    assert cov["status"] == "parsed"
    assert cov["parsed_row_count"] > cov["mva_count"] > 0


def test_2024_exactly_four_mvas():
    """The week of 2024-03-04..03-10 has exactly these four MVAs (spec-verified)."""
    result = parse_log_pdf(REAL_2024)
    got = {
        (e["date"], e["time"], e["mva_subtype"]) for e in result["entries"]
    }
    expected = {
        ("2024-03-04", "1435", "Property Damage Only"),
        ("2024-03-07", "1726", "Personal Injury"),
        ("2024-03-09", "1343", "Property Damage Only"),
        ("2024-03-10", "1456", "Property Damage Only"),
    }
    assert got == expected
    assert len(result["entries"]) == 4
    assert result["coverage"]["mva_count"] == 4


def test_2024_mva_locations_and_premise():
    result = parse_log_pdf(REAL_2024)
    by_key = {(e["date"], e["time"]): e for e in result["entries"]}

    # 03/04 1435: Vicinity of [SCI 551] CHIEF JUSTICE CUSHING HWY
    e0304 = by_key[("2024-03-04", "1435")]
    assert e0304["location_qualifier"] == "vicinity"
    assert e0304["premise_code"] == "SCI 551"
    assert e0304["location_raw"] == "CHIEF JUSTICE CUSHING HWY"
    assert "[" not in e0304["location_raw"]  # premise stripped

    # 03/07 1726 Personal Injury: intersection, Location/Address (address)
    e0307 = by_key[("2024-03-07", "1726")]
    assert e0307["mva_subtype"] == "Personal Injury"
    assert e0307["location_qualifier"] == "address"
    assert e0307["location_raw"] == "CHIEF JUSTICE CUSHING HWY + BOOTH HILL RD"
    assert e0307["premise_code"] == ""

    # 03/09 1343: Vicinity of [SCI 364] MARSHFIELD AVE
    e0309 = by_key[("2024-03-09", "1343")]
    assert e0309["premise_code"] == "SCI 364"
    assert e0309["location_raw"] == "MARSHFIELD AVE"

    # 03/10 1456: FRONT ST
    e0310 = by_key[("2024-03-10", "1456")]
    assert e0310["location_raw"] == "FRONT ST"


def test_2024_rows_conform_to_schema():
    result = parse_log_pdf(REAL_2024)
    for entry in result["entries"]:
        assert set(entry) == set(schema.MVA_COLUMNS)
        assert entry["source_file"] == "031024.pdf"
        assert isinstance(entry["page"], int) and entry["page"] >= 1
        assert entry["mva_subtype"] in schema.MVA_SUBTYPES
        assert entry["location_qualifier"] in {"address", "vicinity", "location", "none"}
    assert list(result["coverage"]) == schema.COVERAGE_COLUMNS


def test_row_id_is_stable_sha1_16():
    a = parse_log_pdf(REAL_2024)["entries"]
    b = parse_log_pdf(REAL_2024)["entries"]
    assert [e["row_id"] for e in a] == [e["row_id"] for e in b]
    for entry in a:
        assert len(entry["row_id"]) == 16
        int(entry["row_id"], 16)  # hex
    ids = [e["row_id"] for e in a]
    assert len(ids) == len(set(ids))  # unique within a file


# ---------------------------------------------------------------- 061025.pdf (9-day 2025)


def test_2025_nine_for_date_sections():
    """The 9-day overlapping log spans 06/02..06/10 -> nine distinct MVA dates
    are reachable and the header week matches the 9-day span."""
    result = parse_log_pdf(REAL_2025)
    cov = result["coverage"]
    assert cov["week_start"] == "2025-06-02"
    assert cov["week_end"] == "2025-06-10"
    # Nine calendar days in the span.
    span = pd.to_datetime(cov["week_end"]) - pd.to_datetime(cov["week_start"])
    assert span.days == 8  # inclusive 9-day window


def test_2025_for_date_section_count_in_text():
    """Directly count 'For Date:' sections in the extracted text == 9."""
    from pypdf import PdfReader

    reader = PdfReader(str(REAL_2025))
    count = 0
    for page in reader.pages:
        for line in (page.extract_text() or "").split("\n"):
            if "For Date:" in line:
                count += 1
    assert count == 9


def test_2025_subtypes_and_premise_variants():
    result = parse_log_pdf(REAL_2025)
    subtypes = sorted(e["mva_subtype"] for e in result["entries"])
    assert subtypes == ["Paper Exchange Only", "Paper Exchange Only", "Property Damage Only"]
    # '[SCI SCI]' premise variant is captured verbatim.
    premises = {e["premise_code"] for e in result["entries"]}
    assert "SCI SCI" in premises


# ---------------------------------------------------------------- 012119_wayback.pdf (2019)


def test_2019_parses_and_dates_from_for_date():
    result = parse_log_pdf(REAL_2019)
    cov = result["coverage"]
    assert cov["status"] == "parsed"
    assert cov["week_start"] == "2019-01-21"
    assert cov["week_end"] == "2019-01-27"
    # Every MVA date lands inside the coverage week.
    for entry in result["entries"]:
        assert cov["week_start"] <= entry["date"] <= cov["week_end"]


def test_2019_intersection_and_refer_to_case():
    result = parse_log_pdf(REAL_2019)
    by_key = {(e["date"], e["time"]): e for e in result["entries"]}

    # Intersection 'A + B' preserved.
    e_int = by_key[("2019-01-24", "1220")]
    assert e_int["location_raw"] == "FIRST PARISH RD + LAURELWOOD DR"

    # 1014 MVA carries a Refer To Summons number in its entry block.
    e_ref = by_key[("2019-01-22", "1014")]
    assert e_ref["refer_to_case"] == "19-1492-AR"
    assert e_ref["location_raw"] == "THE DRIFTWAY + NEW KENT ST"


# ---------------------------------------------------------------- synthetic edge cases


def test_bare_mva_maps_to_unspecified(synthetic):
    result = parse_log_pdf(synthetic["syn_bare_mva.pdf"])
    assert len(result["entries"]) == 1
    entry = result["entries"][0]
    assert entry["mva_subtype"] == "Unspecified"
    assert entry["call_type"].replace(" ", "").startswith("MVA")
    # Bare 'Location:' label -> qualifier 'location'.
    assert entry["location_qualifier"] == "location"
    assert entry["location_raw"] == "ST MARYS PARKING LOT"


def test_location_line_on_next_page(synthetic):
    """The location line (and a Refer To) sit on page 2, behind a footer, a
    repeated header, and a column header; they must still attach to the page-1
    MVA time line."""
    result = parse_log_pdf(synthetic["syn_page_break.pdf"])
    assert len(result["entries"]) == 1
    entry = result["entries"][0]
    assert entry["page"] == 1  # anchored to the time line, not the location page
    assert entry["mva_subtype"] == "Personal Injury"
    assert entry["premise_code"] == "SCI 551"
    assert entry["location_raw"] == "CHIEF JUSTICE CUSHING HWY + BOOTH HILL RD"
    assert entry["refer_to_case"] == "24-4926-A-AR"


def test_image_only_pdf_is_unparseable(synthetic):
    result = parse_log_pdf(synthetic["syn_image_only.pdf"])
    assert result["entries"] == []
    assert result["coverage"]["status"] == "unparseable"
    assert result["coverage"]["mva_count"] == 0
    reasons = [r["reason"] for r in result["review"]]
    assert any("image_only" in r for r in reasons)


# ---------------------------------------------------------------- ingest pipeline


def _import_ingest():
    spec = importlib.util.spec_from_file_location(
        "parse_pd_logs", REPO_ROOT / "ingest" / "parse_pd_logs.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_ingest_writes_three_csvs_and_applies_overrides(tmp_path, monkeypatch):
    ingest = _import_ingest()

    # A tiny logs dir with one real PDF.
    logs_dir = tmp_path / "pd_logs" / "2024"
    logs_dir.mkdir(parents=True)
    (logs_dir / "031024.pdf").write_bytes(REAL_2024.read_bytes())

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setattr(ingest, "MVA_CSV", data_dir / "mva_incidents.csv")
    monkeypatch.setattr(ingest, "COVERAGE_CSV", data_dir / "pd_coverage.csv")
    monkeypatch.setattr(ingest, "REVIEW_CSV", data_dir / "parse_review.csv")
    monkeypatch.setattr(ingest, "OVERRIDES_CSV", data_dir / "manual_overrides.csv")
    monkeypatch.setattr(ingest.schema, "DATA_DIR", data_dir)

    # First run to discover a real row_id for the override.
    rc = ingest.main(["--logs-dir", str(tmp_path / "pd_logs")])
    assert rc == 0
    mva = pd.read_csv(data_dir / "mva_incidents.csv", dtype=str).fillna("")
    assert set(mva.columns) == set(schema.MVA_COLUMNS)
    assert len(mva) == 4

    cov = pd.read_csv(data_dir / "pd_coverage.csv", dtype=str).fillna("")
    assert set(cov.columns) == set(schema.COVERAGE_COLUMNS)
    assert list(cov["source_file"]) == ["031024.pdf"]

    review = pd.read_csv(data_dir / "parse_review.csv", dtype=str).fillna("")
    assert set(review.columns) == set(schema.REVIEW_COLUMNS)

    # Write an override for the first row, re-run, confirm it is applied LAST.
    target_id = mva.iloc[0]["row_id"]
    overrides = pd.DataFrame(
        [{"row_id": target_id, "field": "location_raw", "value": "OVERRIDDEN LOC", "note": "test"}],
        columns=schema.OVERRIDE_COLUMNS,
    )
    overrides.to_csv(data_dir / "manual_overrides.csv", index=False)

    rc = ingest.main(["--logs-dir", str(tmp_path / "pd_logs")])
    assert rc == 0
    mva2 = pd.read_csv(data_dir / "mva_incidents.csv", dtype=str).fillna("")
    overridden = mva2.loc[mva2["row_id"] == target_id].iloc[0]
    assert overridden["location_raw"] == "OVERRIDDEN LOC"
    # Non-overridden fields survive.
    assert overridden["mva_subtype"] in schema.MVA_SUBTYPES


def test_ingest_idempotent_row_counts(tmp_path, monkeypatch):
    ingest = _import_ingest()
    logs_dir = tmp_path / "pd_logs"
    (logs_dir / "2024").mkdir(parents=True)
    (logs_dir / "2024" / "031024.pdf").write_bytes(REAL_2024.read_bytes())
    (logs_dir / "2025").mkdir(parents=True)
    (logs_dir / "2025" / "061025.pdf").write_bytes(REAL_2025.read_bytes())

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setattr(ingest, "MVA_CSV", data_dir / "mva_incidents.csv")
    monkeypatch.setattr(ingest, "COVERAGE_CSV", data_dir / "pd_coverage.csv")
    monkeypatch.setattr(ingest, "REVIEW_CSV", data_dir / "parse_review.csv")
    monkeypatch.setattr(ingest, "OVERRIDES_CSV", data_dir / "manual_overrides.csv")
    monkeypatch.setattr(ingest.schema, "DATA_DIR", data_dir)

    ingest.main(["--logs-dir", str(logs_dir)])
    first = pd.read_csv(data_dir / "mva_incidents.csv").shape[0]
    cov_first = pd.read_csv(data_dir / "pd_coverage.csv").shape[0]
    ingest.main(["--logs-dir", str(logs_dir)])
    second = pd.read_csv(data_dir / "mva_incidents.csv").shape[0]
    cov_second = pd.read_csv(data_dir / "pd_coverage.csv").shape[0]

    assert first == second == 7  # 4 + 3 MVAs
    assert cov_first == cov_second == 2  # one coverage row per file
