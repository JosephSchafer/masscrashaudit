"""Tests for crashlib.match (module D).

Module A (crashlib.normalize / crashlib.zones) ships separately, so these tests
supply faithful in-code doubles that implement the documented contract signatures
and inject them through ``run_matching(normalize_module=..., zones_module=...)``.
The doubles are deliberately small but honor the exact normalization order and
zone rules from CONTRACTS.md so the matching logic is exercised the same way it
will be against the real module A.

All fixtures are synthetic and built in-code (no on-disk fixtures needed).
"""
from __future__ import annotations

import re
from types import SimpleNamespace

import pandas as pd
import pytest

from crashlib import match
from crashlib import schema


# ============================================================ module-A doubles


# Generic tokens dropped by tokenize (from the normalize contract).
_GENERIC = {
    "ROAD", "STREET", "HIGHWAY", "AVENUE", "LANE", "DRIVE", "COURT", "PARKWAY",
    "WAY", "NORTH", "SOUTH", "EAST", "WEST", "N", "S", "E", "W", "OF", "THE",
}

# Suffix expansion (contract order). Applied only to a trailing token so a leading
# "ST" (Saint) in "ST MARYS PARKING LOT" is NOT turned into STREET.
_SUFFIX = {
    "RD": "ROAD", "ST": "STREET", "AVE": "AVENUE", "HWY": "HIGHWAY",
    "PKWY": "PARKWAY", "LN": "LANE", "DR": "DRIVE", "CT": "COURT",
}

# Alias map (raw_pattern -> canonical), longest-first. Mirrors the seed rows the
# contract calls out: Route 3A variants collapse to ROUTE 3A; MAPLE AVE/ST drift
# is handled by suffix stripping (both tokenize to {MAPLE}).
_ALIAS_PAIRS = [
    ("CHIEF JUSTICE CUSHING HIGHWAY", "ROUTE 3A"),
    ("CHIEF JUSTICE CUSHING HWY", "ROUTE 3A"),
    ("CJC HIGHWAY", "ROUTE 3A"),
    ("CJC HWY", "ROUTE 3A"),
    ("MA-3A", "ROUTE 3A"),
    ("MA 3A", "ROUTE 3A"),
    ("BOOTHHILL ROAD", "BOOTH HILL ROAD"),
]


def _load_aliases():
    """Doubles the normalize.load_aliases return shape: (raw, canonical) longest-first."""
    return sorted(_ALIAS_PAIRS, key=lambda pair: len(pair[0]), reverse=True)


def _expand_suffixes(text: str) -> str:
    words = text.split()
    if words and words[-1] in _SUFFIX:
        words[-1] = _SUFFIX[words[-1]]
    # Also expand a suffix that sits before an intersection separator handled later.
    return " ".join(_SUFFIX.get(w, w) if i == len(words) - 1 else w for i, w in enumerate(words))


def _strip_route_tokens(text: str) -> str:
    # Strip route-number noise but NOT the aliased 'ROUTE 3A' (which comes from CJC/MA-3A).
    text = re.sub(r"\bRTE\s+SR?3A\s*[NSEW]?\b", "", text)
    text = re.sub(r"\bRTE\s+\d+\s*[NSEW]?\b", "", text)
    text = re.sub(r"\bRTE\b", "", text)
    return text


def normalize_location(raw: str, aliases) -> str:
    """Faithful-enough double of normalize.normalize_location.

    Order: uppercase -> strip premise codes [SCI nnn] -> strip route tokens ->
    punctuation (+,/ -> ' / ') -> expand suffixes per part -> alias map -> collapse ws.
    """
    if raw is None:
        return ""
    text = str(raw).upper().strip()
    text = re.sub(r"\[SCI\s*\d+\]", " ", text)
    text = _strip_route_tokens(text)
    # Normalize intersection separators.
    text = text.replace("+", " / ").replace("/", " / ")
    # Drop other punctuation.
    text = re.sub(r"[^A-Z0-9/\s-]", " ", text)
    # Apply aliases (longest-first) on the whole string first.
    for pattern, canonical in aliases:
        text = re.sub(r"\b" + re.escape(pattern) + r"\b", canonical, text)
    # Expand suffixes per intersection part.
    parts = [p.strip() for p in text.split("/")]
    parts = [_expand_suffixes(re.sub(r"\s+", " ", p).strip()) for p in parts if p.strip()]
    # Re-apply aliases per part (BOOTHHILL etc. may only match post-suffix).
    out_parts = []
    for part in parts:
        for pattern, canonical in aliases:
            part = re.sub(r"\b" + re.escape(pattern) + r"\b", canonical, part)
        out_parts.append(re.sub(r"\s+", " ", part).strip())
    return " / ".join(p for p in out_parts if p)


def tokenize(canonical: str) -> set[str]:
    """Double of normalize.tokenize: non-generic word tokens."""
    words = re.split(r"[\s/]+", canonical.upper())
    return {w for w in words if w and w not in _GENERIC}


def split_intersection(canonical: str) -> list[str]:
    """Double of normalize.split_intersection: split on ' / '."""
    return [p.strip() for p in canonical.split(" / ") if p.strip()]


NORMALIZE = SimpleNamespace(
    load_aliases=_load_aliases,
    normalize_location=normalize_location,
    tokenize=tokenize,
    split_intersection=split_intersection,
)


# ---- zones double ----

_ZONE_ROWS = [
    ("First Parish", "FIRST PARISH ROAD", 42.196746, -70.768746, 250.0),
    ("Mann Lot", "MANN LOT ROAD", 42.207203, -70.780528, 250.0),
    ("Booth Hill", "BOOTH HILL ROAD", 42.213739, -70.789254, 250.0),
    ("Henry Turner Bailey", "HENRY TURNER BAILEY ROAD", 42.216578, -70.794285, 250.0),
]


def _load_zones():
    return [
        SimpleNamespace(name=n, cross_canonical=c, lat=lat, lon=lon, radius_ft=r)
        for (n, c, lat, lon, r) in _ZONE_ROWS
    ]


def _haversine_ft(lat1, lon1, lat2, lon2) -> float:
    import math

    r_ft = 20925524.9  # earth radius in feet
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r_ft * math.asin(math.sqrt(a))


def assign_zone(canonical_location, lat, lon, zones):
    """Double of zones.assign_zone.

    Name-based: canonical co-mentions ROUTE 3A and a zone's cross street -> ('Zone','at').
    Coordinate-based: within radius -> 'at'; within 3x radius -> 'near'.
    """
    canon = (canonical_location or "").upper()
    if "ROUTE 3A" in canon:
        for zone in zones:
            cross_tokens = tokenize(zone.cross_canonical)
            if cross_tokens and cross_tokens <= tokenize(canon):
                return zone.name, "at"
    if lat is not None and lon is not None:
        best = None
        for zone in zones:
            dist = _haversine_ft(lat, lon, zone.lat, zone.lon)
            if dist <= zone.radius_ft:
                return zone.name, "at"
            if dist <= 3 * zone.radius_ft and (best is None or dist < best[1]):
                best = (zone.name, dist)
        if best is not None:
            return best[0], "near"
    return None, None


ZONES_MODULE = SimpleNamespace(load_zones=_load_zones, assign_zone=assign_zone)


ALIASES = _load_aliases()
ZONES = _load_zones()


# ============================================================ helpers


def _mva_row(**kw):
    row = {col: "" for col in schema.MVA_COLUMNS}
    row.update(kw)
    return row


def _impact_row(**kw):
    base = {
        "CRASH_NUMB": "",
        "CRASH_DATE": "",
        "CRASH_TIME_2": "",
        "CRASH_TIME": "",
        "RDWY": "",
        "CRASH_SEVERITY_DESCR": "",
        "CRASH_RPT_IDS": "",
        "RMV_DOC_IDS": "",
        "CRASH_STATUS": "",
        "LAT": "",
        "LON": "",
    }
    base.update(kw)
    return base


def run(mva_rows, impact_rows, coverage_rows=None, snapshot_date="2026-07-07", config=None):
    mva = pd.DataFrame(mva_rows) if mva_rows else pd.DataFrame(columns=schema.MVA_COLUMNS)
    impact = pd.DataFrame(impact_rows) if impact_rows else pd.DataFrame()
    coverage = (
        pd.DataFrame(coverage_rows)
        if coverage_rows
        else pd.DataFrame(columns=schema.COVERAGE_COLUMNS)
    )
    return match.run_matching(
        mva,
        impact,
        ALIASES,
        ZONES,
        coverage,
        config=config or schema.MATCH_CONFIG,
        snapshot_date=snapshot_date,
        normalize_module=NORMALIZE,
        zones_module=ZONES_MODULE,
    )


def _rows_for_pd(matches, row_id):
    return matches[matches["pd_row_id"] == row_id]


# ============================================================ unit tests: helpers


def test_parse_pd_time():
    assert match.parse_pd_time("1726") == 17 * 60 + 26
    assert match.parse_pd_time("0005") == 5
    assert match.parse_pd_time("5") is None  # too short to be HHMM
    assert match.parse_pd_time("526") == 5 * 60 + 26
    assert match.parse_pd_time("2400") is None
    assert match.parse_pd_time("") is None
    assert match.parse_pd_time(None) is None


def test_parse_impact_time_ampm_and_hhmm():
    assert match.parse_impact_time("5:26 PM") == 17 * 60 + 26
    assert match.parse_impact_time("12:10 AM") == 10
    assert match.parse_impact_time("12:00 PM") == 12 * 60
    assert match.parse_impact_time("11:59 PM") == 23 * 60 + 59
    # closed-year CRASH_TIME HHMM form
    assert match.parse_impact_time("1726") == 17 * 60 + 26
    assert match.parse_impact_time("") is None


def test_time_score_curve():
    cfg = schema.MATCH_CONFIG
    # <= 2h full credit
    assert match.time_score(600, 600, cfg) == 1.0
    assert match.time_score(600, 600 + 120, cfg) == 1.0
    # 0 at >= 24h (wraps, so max separation is 12h; test the interior instead)
    mid = match.time_score(0, 13 * 60, cfg)  # 13h apart
    assert 0.0 < mid < 1.0
    # missing -> None
    assert match.time_score(None, 600, cfg) is None


def test_time_score_wraps_midnight():
    cfg = schema.MATCH_CONFIG
    # 23:54 vs 00:16 next day = 22 min apart -> full credit
    assert match.time_score(23 * 60 + 54, 16, cfg) == 1.0


def test_clean_report_ids():
    assert match.clean_report_ids(" 24-6357-AC") == ["24-6357"]
    assert match.clean_report_ids("24-6357-AC, 24-6358") == ["24-6357", "24-6358"]
    assert match.clean_report_ids("25-12716") == ["25-12716"]
    assert match.clean_report_ids("24-1 24-1") == ["24-1"]  # dedup
    assert match.clean_report_ids("") == []


def test_severity_score():
    assert match.severity_score("Personal Injury", "Injury (suspected minor)") == (1.0, False)
    assert match.severity_score("Property Damage Only", "Property damage only") == (1.0, False)
    conflict = match.severity_score("Personal Injury", "Property damage only (none injured)")
    assert conflict == (0.0, True)
    assert match.severity_score("Unspecified", "") == (None, False)


def test_location_score_landmark_flag():
    # Landmark on one side -> landmark_only True.
    score, landmark, three_a = match.location_score(
        "MARYS PARKING LOT", "BOOTH HILL ROAD", NORMALIZE
    )
    assert landmark is True


def test_location_score_three_a_only_capped():
    score, landmark, three_a = match.location_score(
        "ROUTE 3A", "ROUTE 3A", NORMALIZE
    )
    assert three_a is True
    assert score <= 0.5


def test_location_score_missing_side_is_none():
    # One side blank -> no location signal (None), not a contradiction.
    score, landmark, three_a = match.location_score("BOOTH HILL ROAD", "", NORMALIZE)
    assert score is None
    assert landmark is False


def test_location_score_disjoint_streets_is_zero():
    # Both populated, no shared tokens -> real contradiction (0.0).
    score, landmark, three_a = match.location_score(
        "GANNETT ROAD", "COUNTRY WAY", NORMALIZE
    )
    assert score == 0.0


def test_missing_impact_location_renormalizes_not_rejects():
    # IMPACT roadway blank: location excluded, score renormalizes over time+severity.
    mva = [
        _mva_row(
            row_id="nl", date="2024-09-01", time="1000",
            call_type="M V A - Personal Injury", mva_subtype="Personal Injury",
            location_raw="BOOTH HILL RD",
        )
    ]
    impact = [
        _impact_row(
            CRASH_NUMB="nl1", CRASH_DATE="2024-09-01", CRASH_TIME_2="10:05 AM",
            RDWY="", CRASH_SEVERITY_DESCR="Non-fatal injury",
        )
    ]
    matches, _ = run(mva, impact)
    row = _rows_for_pd(matches, "nl").iloc[0]
    # Time 1.0 + severity 1.0, renormalized over 0.55 weight -> 1.0 -> matched.
    assert row["crash_numb"] == "nl1"
    assert row["tier"] == "matched"


# ============================================================ fixture 1: exact-minute


def test_fixture1_exact_minute_match():
    mva = [
        _mva_row(
            row_id="pd1", date="2024-03-07", time="1726",
            call_type="M V A - Personal Injury", mva_subtype="Personal Injury",
            location_raw="CJC HWY + BOOTH HILL RD",
        )
    ]
    impact = [
        _impact_row(
            CRASH_NUMB="5369944", CRASH_DATE="2024-03-07", CRASH_TIME_2="5:26 PM",
            RDWY="CHIEF JUSTICE CUSHING HWY / BOOTH HILL RD",
            CRASH_SEVERITY_DESCR="Non-fatal injury",
            LAT="42.213739", LON="-70.789254",
        )
    ]
    matches, _ = run(mva, impact)
    row = _rows_for_pd(matches, "pd1").iloc[0]
    assert row["tier"] == "matched"
    assert row["match_method"] == "heuristic"
    assert float(row["score"]) >= 0.8
    assert row["crash_numb"] == "5369944"
    assert row["zone"] == "Booth Hill"


# ============================================================ fixture 2: midnight boundary


def test_fixture2_midnight_boundary_blocks_in():
    mva = [
        _mva_row(
            row_id="pd2", date="2024-03-07", time="2354",
            call_type="M V A - Property Damage Only", mva_subtype="Property Damage Only",
            location_raw="FIRST PARISH RD",
        )
    ]
    impact = [
        _impact_row(
            CRASH_NUMB="900", CRASH_DATE="2024-03-08", CRASH_TIME_2="12:10 AM",
            RDWY="FIRST PARISH RD",
            CRASH_SEVERITY_DESCR="Property damage only",
            LAT="42.196746", LON="-70.768746",
        )
    ]
    matches, _ = run(mva, impact)
    row = _rows_for_pd(matches, "pd2").iloc[0]
    # Blocked in (date +/-1) and scored high (16 min apart, same street, sev agree).
    assert row["crash_numb"] == "900"
    assert row["tier"] == "matched"
    assert float(row["score"]) >= 0.8


# ============================================================ fixture 3: collision (THE test)


def test_fixture3_two_pd_one_impact_collision():
    # Two PD crashes same afternoon on ROUTE 3A, one IMPACT record. Greedy assigns
    # the closer-in-time PD row; the other falls to a pd_only tier.
    mva = [
        _mva_row(
            row_id="pd_close", date="2024-06-01", time="1500",
            call_type="M V A - Property Damage Only", mva_subtype="Property Damage Only",
            location_raw="CJC HWY",
        ),
        _mva_row(
            row_id="pd_far", date="2024-06-01", time="1200",
            call_type="M V A - Property Damage Only", mva_subtype="Property Damage Only",
            location_raw="CJC HWY",
        ),
    ]
    impact = [
        _impact_row(
            CRASH_NUMB="7001", CRASH_DATE="2024-06-01", CRASH_TIME_2="3:05 PM",
            RDWY="MA-3A", CRASH_SEVERITY_DESCR="Property damage only",
            LAT="", LON="",
        )
    ]
    matches, _ = run(mva, impact)
    close = _rows_for_pd(matches, "pd_close").iloc[0]
    far = _rows_for_pd(matches, "pd_far").iloc[0]
    # The close one wins the single IMPACT record.
    assert close["crash_numb"] == "7001"
    assert close["tier"] in ("matched", "probable")
    # The far one gets no IMPACT partner and falls to a one-sided PD tier.
    assert far["crash_numb"] == ""
    assert far["tier"].startswith("pd_only")
    # Only one IMPACT row consumed: no impact_only row present.
    assert (matches["tier"] == "impact_only").sum() == 0
    assert (matches["tier"] == "no_pd_coverage").sum() == 0


# ============================================================ fixture 4: alias AVE vs ST


def test_fixture4_maple_ave_vs_maple_street():
    mva = [
        _mva_row(
            row_id="pd4", date="2024-03-11", time="0930",
            call_type="M V A - Property Damage Only", mva_subtype="Property Damage Only",
            location_raw="MAPLE AVE",
        )
    ]
    impact = [
        _impact_row(
            CRASH_NUMB="4242", CRASH_DATE="2024-03-11", CRASH_TIME_2="9:40 AM",
            RDWY="MAPLE ST", CRASH_SEVERITY_DESCR="Property damage only",
        )
    ]
    matches, _ = run(mva, impact)
    row = _rows_for_pd(matches, "pd4").iloc[0]
    assert row["crash_numb"] == "4242"
    assert row["tier"] == "matched"


# ============================================================ fixture 5: severity conflict cap


def test_fixture5_severity_conflict_caps_probable():
    # Perfect time + location but PI vs PDO conflict -> capped at probable.
    mva = [
        _mva_row(
            row_id="pd5", date="2024-04-01", time="1000",
            call_type="M V A - Personal Injury", mva_subtype="Personal Injury",
            location_raw="BOOTH HILL RD",
        )
    ]
    impact = [
        _impact_row(
            CRASH_NUMB="5001", CRASH_DATE="2024-04-01", CRASH_TIME_2="10:05 AM",
            RDWY="BOOTH HILL RD",
            CRASH_SEVERITY_DESCR="Property damage only (no injury)",
        )
    ]
    matches, _ = run(mva, impact)
    row = _rows_for_pd(matches, "pd5").iloc[0]
    assert row["crash_numb"] == "5001"
    assert row["tier"] == "probable"  # capped despite strong time+location


# ============================================================ fixture 6: landmark-only cap


def test_fixture6_landmark_only_caps_probable():
    mva = [
        _mva_row(
            row_id="pd6", date="2024-05-01", time="1200",
            call_type="M V A - Personal Injury", mva_subtype="Personal Injury",
            location_raw="ST MARYS PARKING LOT",
        )
    ]
    impact = [
        _impact_row(
            CRASH_NUMB="6001", CRASH_DATE="2024-05-01", CRASH_TIME_2="12:00 PM",
            RDWY="ST MARYS PARKING LOT",
            CRASH_SEVERITY_DESCR="Non-fatal injury",
        )
    ]
    matches, _ = run(mva, impact)
    row = _rows_for_pd(matches, "pd6").iloc[0]
    # Landmark-only forces the tier cap at probable even with perfect time+severity.
    assert row["tier"] == "probable"


# ============================================================ fixture 7: unmatched PD tiering


def test_fixture7_pd_only_tiers():
    # snapshot far in the future so nothing counts as recent unless dated recently.
    snapshot = "2026-07-07"
    mva = [
        _mva_row(  # Paper Exchange -> nonreportable
            row_id="pe", date="2024-01-10", time="0800",
            call_type="M V A - Paper Exchange Only", mva_subtype="Paper Exchange Only",
            location_raw="SOME PRIVATE LOT",
        ),
        _mva_row(  # PDO old -> pd_only_pdo
            row_id="pdo", date="2024-01-11", time="0900",
            call_type="M V A - Property Damage Only", mva_subtype="Property Damage Only",
            location_raw="GANNETT RD",
        ),
        _mva_row(  # PI old -> pd_only_injury
            row_id="pi", date="2024-01-12", time="1000",
            call_type="M V A - Personal Injury", mva_subtype="Personal Injury",
            location_raw="COUNTRY WAY",
        ),
        _mva_row(  # recent (< 90 days before snapshot) -> pd_only_recent
            row_id="recent", date="2026-06-20", time="1100",
            call_type="M V A - Personal Injury", mva_subtype="Personal Injury",
            location_raw="HATHERLY RD",
        ),
    ]
    matches, _ = run(mva, [], snapshot_date=snapshot)
    tiers = {r["pd_row_id"]: r["tier"] for _, r in matches.iterrows()}
    assert tiers["pe"] == "pd_only_nonreportable"
    assert tiers["pdo"] == "pd_only_pdo"
    assert tiers["pi"] == "pd_only_injury"
    assert tiers["recent"] == "pd_only_recent"


def test_fixture7_unspecified_is_nonreportable():
    mva = [
        _mva_row(
            row_id="u", date="2024-01-10", time="0800",
            call_type="M V A -", mva_subtype="Unspecified", location_raw="X RD",
        )
    ]
    matches, _ = run(mva, [], snapshot_date="2026-07-07")
    assert _rows_for_pd(matches, "u").iloc[0]["tier"] == "pd_only_nonreportable"


def test_fixture7_recent_pdo_also_recent():
    # Even a PDO row younger than lag_days is suppressed to pd_only_recent.
    mva = [
        _mva_row(
            row_id="rp", date="2026-06-25", time="0800",
            call_type="M V A - Property Damage Only", mva_subtype="Property Damage Only",
            location_raw="X RD",
        )
    ]
    matches, _ = run(mva, [], snapshot_date="2026-07-07")
    assert _rows_for_pd(matches, "rp").iloc[0]["tier"] == "pd_only_recent"


# ============================================================ fixture 8: impact-only vs no coverage


def test_fixture8_impact_only_vs_no_pd_coverage():
    impact = [
        _impact_row(  # week is parsed -> impact_only
            CRASH_NUMB="8001", CRASH_DATE="2024-02-06", CRASH_TIME_2="1:00 PM",
            RDWY="TILDEN RD", CRASH_SEVERITY_DESCR="Property damage only",
            LAT="", LON="",
        ),
        _impact_row(  # week is not covered -> no_pd_coverage
            CRASH_NUMB="8002", CRASH_DATE="2016-08-06", CRASH_TIME_2="2:00 PM",
            RDWY="TILDEN RD", CRASH_SEVERITY_DESCR="Property damage only",
            LAT="", LON="",
        ),
    ]
    coverage = [
        {
            "week_start": "2024-02-05", "week_end": "2024-02-11",
            "source_file": "020524.pdf", "parsed_row_count": 100, "mva_count": 3,
            "status": "parsed",
        },
        {
            "week_start": "2020-03-02", "week_end": "2020-03-08",
            "source_file": "030220.pdf", "parsed_row_count": 0, "mva_count": 0,
            "status": "unparseable",
        },
    ]
    matches, _ = run([], impact, coverage_rows=coverage)
    by_numb = {r["crash_numb"]: r["tier"] for _, r in matches.iterrows()}
    assert by_numb["8001"] == "impact_only"
    assert by_numb["8002"] == "no_pd_coverage"


def test_fixture8_uncovered_week_status_not_parsed():
    # A week that exists in coverage but with status != parsed -> no_pd_coverage.
    impact = [
        _impact_row(
            CRASH_NUMB="8003", CRASH_DATE="2020-03-04", CRASH_TIME_2="2:00 PM",
            RDWY="TILDEN RD", CRASH_SEVERITY_DESCR="Property damage only",
        )
    ]
    coverage = [
        {
            "week_start": "2020-03-02", "week_end": "2020-03-08",
            "source_file": "030220.pdf", "parsed_row_count": 0, "mva_count": 0,
            "status": "unparseable",
        }
    ]
    matches, _ = run([], impact, coverage_rows=coverage)
    assert matches.iloc[0]["tier"] == "no_pd_coverage"


# ============================================================ fixture 9: negative control


def test_fixture9_same_day_different_street_no_match():
    # Times three hours apart: with contradicting streets this is a true negative.
    # (Same-minute different-street is a DIFFERENT case -- see fixture 9b.)
    mva = [
        _mva_row(
            row_id="pd9", date="2024-07-01", time="1200",
            call_type="M V A - Property Damage Only", mva_subtype="Property Damage Only",
            location_raw="GANNETT RD",
        )
    ]
    impact = [
        _impact_row(
            CRASH_NUMB="9001", CRASH_DATE="2024-07-01", CRASH_TIME_2="3:00 PM",
            RDWY="COUNTRY WAY", CRASH_SEVERITY_DESCR="Property damage only",
            LAT="", LON="",
        )
    ]
    matches, _ = run(mva, impact, coverage_rows=[
        {
            "week_start": "2024-07-01", "week_end": "2024-07-07",
            "source_file": "070124.pdf", "parsed_row_count": 100, "mva_count": 1,
            "status": "parsed",
        }
    ])
    pd_row = _rows_for_pd(matches, "pd9").iloc[0]
    # Different streets: must NOT match. PD falls to a one-sided tier, IMPACT too.
    assert pd_row["crash_numb"] == ""
    assert pd_row["tier"].startswith("pd_only")
    impact_row = matches[matches["crash_numb"] == "9001"].iloc[0]
    assert impact_row["pd_row_id"] == ""
    assert impact_row["tier"] == "impact_only"


def test_fixture9b_near_exact_time_contradicting_street_is_probable():
    # Real-world case (2024-03-13 Cole Pkwy vs Front St, both 1:55 PM): dispatch and
    # the crash report name adjacent streets for the same crash. A near-exact time
    # hit with contradicting location strings must surface as PROBABLE for human
    # review -- never 'matched', and never a claimable pd_only tier.
    mva = [
        _mva_row(
            row_id="pd9b", date="2024-03-13", time="1355",
            call_type="M V A - Personal Injury", mva_subtype="Personal Injury",
            location_raw="COLE PKWY",
        )
    ]
    impact = [
        _impact_row(
            CRASH_NUMB="9002", CRASH_DATE="03 13 2024", CRASH_TIME_2="1:55 PM",
            RDWY=" FRONT ST Rte", CRASH_SEVERITY_DESCR="Non-fatal injury",
            LAT="", LON="",
        )
    ]
    matches, _ = run(mva, impact, coverage_rows=[
        {
            "week_start": "2024-03-11", "week_end": "2024-03-17",
            "source_file": "031724.pdf", "parsed_row_count": 100, "mva_count": 1,
            "status": "parsed",
        }
    ])
    pd_row = _rows_for_pd(matches, "pd9b").iloc[0]
    assert pd_row["crash_numb"] == "9002"
    assert pd_row["tier"] == "probable"


# ============================================================ pass 1 + structure


def test_pass1_report_id_exact_join():
    mva = [
        _mva_row(
            row_id="p1", date="2024-03-17", time="1400",
            call_type="M V A - Personal Injury", mva_subtype="Personal Injury",
            location_raw="ELM ST",
        )
    ]
    # PD-side report number present (records index arrived).
    mva[0]["pd_report_no"] = "24-4926"
    impact = [
        _impact_row(
            CRASH_NUMB="4926", CRASH_DATE="2024-03-17", CRASH_TIME_2="2:00 PM",
            RDWY="ELM ST", CRASH_SEVERITY_DESCR="Non-fatal injury",
            CRASH_RPT_IDS=" 24-4926-AC",
        )
    ]
    matches, _ = run(mva, impact)
    row = _rows_for_pd(matches, "p1").iloc[0]
    assert row["match_method"] == "report_id_exact"
    assert row["tier"] == "matched"
    assert row["crash_numb"] == "4926"
    assert row["score"] == ""  # exact join carries no heuristic score


def test_pass1_noops_without_report_column():
    # No pd_report_no column -> pass 1 is a no-op; falls through to heuristic.
    mva = [
        _mva_row(
            row_id="p2", date="2024-03-17", time="1400",
            call_type="M V A - Personal Injury", mva_subtype="Personal Injury",
            location_raw="ELM ST",
        )
    ]
    impact = [
        _impact_row(
            CRASH_NUMB="4926", CRASH_DATE="2024-03-17", CRASH_TIME_2="2:00 PM",
            RDWY="ELM ST", CRASH_SEVERITY_DESCR="Non-fatal injury",
            CRASH_RPT_IDS=" 24-4926-AC",
        )
    ]
    matches, _ = run(mva, impact)
    row = _rows_for_pd(matches, "p2").iloc[0]
    assert row["match_method"] == "heuristic"


def test_delayed_keyword_widens_block_and_caps_probable():
    # PD row 5 days after crash with a 'REPORTED' hint -> blocked in (+/-7) but capped.
    mva = [
        _mva_row(
            row_id="dl", date="2024-08-10", time="1000",
            call_type="M V A - Property Damage Only REPORTED PAST", mva_subtype="Property Damage Only",
            location_raw="BOOTH HILL RD",
        )
    ]
    impact = [
        _impact_row(
            CRASH_NUMB="d1", CRASH_DATE="2024-08-05", CRASH_TIME_2="10:00 AM",
            RDWY="BOOTH HILL RD", CRASH_SEVERITY_DESCR="Property damage only",
        )
    ]
    matches, _ = run(mva, impact)
    row = _rows_for_pd(matches, "dl").iloc[0]
    assert row["crash_numb"] == "d1"          # blocked in via +/-7
    assert row["tier"] == "probable"           # delayed -> capped


def test_output_schemas_exact():
    mva = [_mva_row(row_id="s1", date="2024-01-01", time="1000",
                    mva_subtype="Property Damage Only", location_raw="X RD")]
    matches, disc = run(mva, [], snapshot_date="2026-07-07")
    assert list(matches.columns) == schema.MATCH_COLUMNS
    assert list(disc.columns) == schema.DISCREPANCY_COLUMNS
    # snapshot propagated
    assert matches.iloc[0]["snapshot_date"] == "2026-07-07"
    # discrepancy extra columns blank
    for col in ("review_status", "verified_absent", "source_file", "source_url"):
        assert disc.iloc[0][col] == ""


def test_empty_inputs():
    matches, disc = run([], [], snapshot_date="2026-07-07")
    assert list(matches.columns) == schema.MATCH_COLUMNS
    assert list(disc.columns) == schema.DISCREPANCY_COLUMNS
    assert len(matches) == 0


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
