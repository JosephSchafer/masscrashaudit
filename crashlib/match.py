"""PD dispatch-log <-> IMPACT crash matching (module D).

Pure pandas. Two passes:

* Pass 1 -- exact join on PD report number. IMPACT ``CRASH_RPT_IDS`` carries the
  Scituate PD accident-report number (e.g. ``24-6357-AC`` -> ``24-6357``). The MVA
  frame has no report numbers today, so pass 1 no-ops unless a ``pd_report_no``
  column is present (it arrives with the records-request index).
* Pass 2 -- heuristic fallback. Block on crash date +/-1 day (+/-7 when a delayed-
  reporting keyword is present, capped at ``probable``). Score is a renormalized
  weighted sum of time proximity, location similarity, and severity agreement.
  Greedy 1:1 assignment by descending score; thresholds decide the tier.

Unmatched rows fall through to the one-sided tiers per CONTRACTS.md.

Location normalization and zone assignment are delegated to ``crashlib.normalize``
and ``crashlib.zones`` -- imported as modules so their functions resolve against
whatever module A ships (and so tests can supply doubles via the parameters).
"""
from __future__ import annotations

import math
import re
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable, Optional

import pandas as pd

from crashlib import schema

# Module A (normalize/zones) ships separately. Import if present; otherwise leave
# the references None so callers must inject doubles (tests do). ``run_matching``
# resolves the real modules lazily when a caller does not pass an override.
try:  # pragma: no cover - trivial import guard
    from crashlib import normalize as _normalize
except ImportError:  # pragma: no cover
    _normalize = None
try:  # pragma: no cover
    from crashlib import zones as _zones
except ImportError:  # pragma: no cover
    _zones = None

# Tokens that come from the Route 3A primary street after aliasing. A location whose
# only cross-agreement is one of these is "primary-3A-only" -- weak evidence.
ROUTE_3A_TOKENS = frozenset({"ROUTE", "3A"})


# ---------------------------------------------------------------- time parsing


def parse_pd_time(time_str: Any) -> Optional[int]:
    """PD dispatch time as minutes-past-midnight, or None.

    PD ``time`` is an HHMM string (e.g. ``'1726'`` -> 17*60+26). Tolerates a colon
    (``'17:26'``) and stray whitespace. Anything unparseable returns None.
    """
    if time_str is None:
        return None
    text = str(time_str).strip()
    if not text:
        return None
    digits = text.replace(":", "")
    if not digits.isdigit() or len(digits) not in (3, 4):
        return None
    padded = digits.zfill(4)
    hours = int(padded[:2])
    minutes = int(padded[2:])
    if hours > 23 or minutes > 59:
        return None
    return hours * 60 + minutes


_AMPM_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})(?::\d{2})?\s*([AaPp])\.?[Mm]\.?\s*$")


def parse_impact_time(time_str: Any) -> Optional[int]:
    """IMPACT crash time as minutes-past-midnight, or None.

    Handles ``CRASH_TIME_2`` (2018+, ``'5:26 PM'``) and ``CRASH_TIME`` (2015-2017,
    typically an HHMM string like ``'1726'`` or ``'526'``). Returns None on blanks
    or anything unrecognized.
    """
    if time_str is None:
        return None
    text = str(time_str).strip()
    if not text:
        return None
    match = _AMPM_RE.match(text)
    if match:
        hours = int(match.group(1))
        minutes = int(match.group(2))
        meridian = match.group(3).upper()
        if hours == 12:
            hours = 0
        if meridian == "P":
            hours += 12
        if hours > 23 or minutes > 59:
            return None
        return hours * 60 + minutes
    # Fall back to the HHMM form used by the closed-year CRASH_TIME field.
    return parse_pd_time(text)


def time_score(pd_minutes: Optional[int], impact_minutes: Optional[int], config: dict) -> Optional[float]:
    """Time-proximity component in [0, 1], or None when either time is missing.

    Full credit within ``time_full_credit_hours``; linear decay to zero at
    ``time_zero_hours``. The delta wraps around midnight (23:50 vs 00:10 is 20 min).
    """
    if pd_minutes is None or impact_minutes is None:
        return None
    raw = abs(pd_minutes - impact_minutes)
    delta_min = min(raw, 24 * 60 - raw)
    delta_hours = delta_min / 60.0
    full = float(config["time_full_credit_hours"])
    zero = float(config["time_zero_hours"])
    if delta_hours <= full:
        return 1.0
    if delta_hours >= zero:
        return 0.0
    return 1.0 - (delta_hours - full) / (zero - full)


# ---------------------------------------------------------------- location scoring

# Street-type suffix words (post-expansion) plus route markers. A location part
# that contains one of these is a "street"; a part with none is a landmark. Used
# only to distinguish landmark-only locations (zero street tokens) from real
# street references -- the token-overlap scoring itself is suffix-agnostic because
# ``tokenize`` already drops the generic suffix words.
STREET_TYPE_WORDS = frozenset(
    {
        "STREET", "ROAD", "AVENUE", "HIGHWAY", "LANE", "DRIVE", "COURT",
        "PARKWAY", "WAY", "BOULEVARD", "TERRACE", "CIRCLE", "PLACE", "SQUARE",
        "ROUTE", "3A",
    }
)


def _part_is_street(part: str) -> bool:
    """True when an intersection part looks like a street (carries a street-type
    suffix or a route marker), False for a bare landmark like a parking lot."""
    words = {w for w in re.split(r"\s+", part.upper()) if w}
    return bool(words & STREET_TYPE_WORDS)


def _side_tokens(
    canonical: str, normalize_module
) -> tuple[set[str], bool]:
    """Return ``(content_tokens, has_street)`` for one location string.

    ``content_tokens`` are the non-generic tokens (from ``tokenize``). ``has_street``
    is True when at least one intersection part carries a street-type suffix or route
    marker -- i.e. the location has >=1 street token (not landmark-only).
    """
    tokens = set(normalize_module.tokenize(canonical))
    parts = [p for p in normalize_module.split_intersection(canonical) if p.strip()]
    has_street = any(_part_is_street(part) for part in parts)
    return tokens, has_street


def location_score(
    pd_canonical: str,
    impact_canonical: str,
    normalize_module,
) -> tuple[Optional[float], bool, bool]:
    """Location similarity in [0, 1] plus two flags.

    Returns ``(score, landmark_only, three_a_only)`` where:

    * ``score`` is None when neither side has any content tokens at all (no signal).
    * ``landmark_only`` is True when EITHER side has zero street tokens (a bare
      landmark like ``ST MARYS PARKING LOT``) -- caller caps the tier at probable.
    * ``three_a_only`` is True when the only agreement between the two sides is the
      Route 3A primary token(s) -- caller caps that agreement at half the component.

    Scoring model: token overlap over the non-generic tokens of both sides, weighted
    so cross-street (non-3A) agreement counts double the Route-3A primary agreement.
    A pair whose only overlap is the 3A route is capped at 0.5 of the component.
    """
    pd_tokens, pd_has_street = _side_tokens(pd_canonical, normalize_module)
    impact_tokens, impact_has_street = _side_tokens(impact_canonical, normalize_module)

    # No location signal on a side (blank / normalized to nothing) -> excluded from
    # scoring entirely. Only when BOTH sides carry content can we score them; a zero
    # overlap between two populated locations is a real contradiction (0.0), while a
    # missing side is merely absent (None).
    if not pd_tokens or not impact_tokens:
        return None, False, False

    # Landmark-only: a populated side that carries no street-type token.
    landmark_only = (not pd_has_street) or (not impact_has_street)

    shared = pd_tokens & impact_tokens
    union = pd_tokens | impact_tokens
    if not shared:
        return 0.0, landmark_only, False

    # Cross-street (non-3A) shared tokens vs 3A-only shared tokens.
    cross_shared = shared - ROUTE_3A_TOKENS
    three_a_shared = shared & ROUTE_3A_TOKENS
    three_a_only = bool(three_a_shared) and not cross_shared

    # Weighted OVERLAP COEFFICIENT (denominator = the smaller side), not Jaccard:
    # dispatch logs often carry an extra cross street ('FIRST PARISH RD + LANTERN LN'
    # vs IMPACT 'FIRST PARISH RD'); the extra token is corroboration, not a penalty.
    # Cross-street tokens count double, 3A tokens single.
    weighted_shared = 2.0 * len(cross_shared) + 1.0 * len(three_a_shared)
    pd_weight = 2.0 * len(pd_tokens - ROUTE_3A_TOKENS) + 1.0 * len(pd_tokens & ROUTE_3A_TOKENS)
    impact_weight = 2.0 * len(impact_tokens - ROUTE_3A_TOKENS) + 1.0 * len(
        impact_tokens & ROUTE_3A_TOKENS
    )
    denominator = min(pd_weight, impact_weight)
    score = weighted_shared / denominator if denominator else 0.0

    if three_a_only:
        # Primary-3A-only agreement is weak: cap at half the location component.
        score = min(score, 0.5)

    return score, landmark_only, three_a_only


# ---------------------------------------------------------------- severity scoring


def _pd_is_injury(subtype: Any) -> Optional[bool]:
    """True if the PD subtype is Personal Injury, False if a known non-injury
    subtype, None if unknown/blank (no severity signal)."""
    text = str(subtype or "").strip().lower()
    if not text:
        return None
    if "personal injury" in text or text == "injury":
        return True
    if text in {"property damage only", "paper exchange only", "unspecified"}:
        return False
    return None


def _impact_is_injury(severity_descr: Any) -> Optional[bool]:
    """True if the IMPACT severity mentions injury/fatal, False if explicitly
    property-damage/no-injury, None if blank/unknown.

    Negative phrases ('no injury', 'property damage only', 'not injured') are tested
    BEFORE the bare 'injury' substring so 'Property damage only (no injury)' reads as
    non-injury, not injury.
    """
    text = str(severity_descr or "").strip().lower()
    if not text:
        return None
    negatives = ("no injury", "no apparent injury", "not injured", "property damage",
                 "no injuries", "none injured")
    if any(neg in text for neg in negatives):
        return False
    if "injury" in text or "injuries" in text or "fatal" in text or "killed" in text:
        return True
    return None


def severity_score(pd_subtype: Any, impact_severity: Any) -> tuple[Optional[float], bool]:
    """Severity agreement in {0.0, 1.0} plus a ``conflict`` flag.

    Returns ``(score, conflict)``. Score is None when either side lacks a severity
    signal (component excluded from the weighted sum). Agreement -> 1.0; a true
    conflict (both present and disagree) -> 0.0 with ``conflict=True`` so the caller
    caps the tier at probable.
    """
    pd_inj = _pd_is_injury(pd_subtype)
    impact_inj = _impact_is_injury(impact_severity)
    if pd_inj is None or impact_inj is None:
        return None, False
    if pd_inj == impact_inj:
        return 1.0, False
    return 0.0, True


# ---------------------------------------------------------------- combined score


def combined_score(
    time_component: Optional[float],
    location_component: Optional[float],
    severity_component: Optional[float],
    weights: dict,
) -> float:
    """Renormalized weighted sum over the components that are present.

    A component that is None is excluded and its weight removed from the denominator.
    With no components present the score is 0.0.
    """
    parts = [
        (time_component, weights["time"]),
        (location_component, weights["location"]),
        (severity_component, weights["severity"]),
    ]
    numerator = 0.0
    denominator = 0.0
    for value, weight in parts:
        if value is None:
            continue
        numerator += value * weight
        denominator += weight
    if denominator == 0.0:
        return 0.0
    return numerator / denominator


# ---------------------------------------------------------------- report ids


_REPORT_ID_SPLIT_RE = re.compile(r"[,\s]+")
_AC_SUFFIX_RE = re.compile(r"-AC$", re.IGNORECASE)


def clean_report_ids(raw: Any) -> list[str]:
    """Split ``CRASH_RPT_IDS`` on comma/whitespace, strip, drop optional ``-AC``.

    ``' 24-6357-AC, 24-6358 '`` -> ``['24-6357', '24-6358']``. Empty tokens dropped;
    order preserved; duplicates removed.
    """
    text = str(raw or "").strip()
    if not text:
        return []
    ids: list[str] = []
    seen: set[str] = set()
    for token in _REPORT_ID_SPLIT_RE.split(text):
        token = token.strip()
        if not token:
            continue
        token = _AC_SUFFIX_RE.sub("", token).strip()
        if not token or token in seen:
            continue
        seen.add(token)
        ids.append(token)
    return ids


def _clean_pd_report_no(raw: Any) -> str:
    """Normalize a PD-side report number for the exact join (strip, drop -AC)."""
    text = str(raw or "").strip()
    if not text:
        return ""
    return _AC_SUFFIX_RE.sub("", text).strip()


# ---------------------------------------------------------------- dates


def _parse_date(value: Any) -> Optional[datetime]:
    """Parse a date to midnight. Handles every format IMPACT actually ships:

    - ISO ``YYYY-MM-DD`` (PD side)
    - ``MM/DD/YYYY`` (closed years 2015-2017, 2019-2020 CRASH_DATE_TEXT)
    - ``MM DD YYYY`` space-separated (open years 2021+ CRASH_DATE_TEXT)
    - epoch milliseconds (2018 CRASH_DATE, all-year CRASH_DATETIME); MassDOT
      encodes local wall-clock time as if it were UTC, so no tz shift.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return datetime(value.year, value.month, value.day)
    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r"\d{12,14}", text):
        dt = datetime.utcfromtimestamp(int(text) / 1000.0)
        return datetime(dt.year, dt.month, dt.day)
    spaced = re.fullmatch(r"(\d{1,2}) (\d{1,2}) (\d{4})", text)
    if spaced:
        text = f"{spaced.group(1)}/{spaced.group(2)}/{spaced.group(3)}"
    # Take the leading date portion of anything longer.
    text = text.split("T", 1)[0].split(" ", 1)[0]
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%Y/%m/%d"):
        try:
            dt = datetime.strptime(text, fmt)
            return datetime(dt.year, dt.month, dt.day)
        except ValueError:
            continue
    return None


def _has_delayed_keyword(text: str, keywords: Iterable[str]) -> bool:
    upper = text.upper()
    return any(keyword.upper() in upper for keyword in keywords)


# ---------------------------------------------------------------- column access


def _impact_time_value(row: pd.Series) -> Any:
    """CRASH_TIME_2 (2018+) preferred, else CRASH_TIME (2015-2017)."""
    for col in ("CRASH_TIME_2", "CRASH_TIME"):
        if col in row.index:
            value = row[col]
            if value is not None and str(value).strip():
                return value
    return None


def _first_present(row: pd.Series, columns: Iterable[str]) -> Any:
    for col in columns:
        if col in row.index:
            value = row[col]
            if value is not None and str(value).strip():
                return value
    return None


# ---------------------------------------------------------------- candidate scoring


class _Candidate:
    """A scored PD<->IMPACT pair produced in pass 2."""

    __slots__ = ("pd_idx", "impact_idx", "score", "cap_probable")

    def __init__(self, pd_idx: Any, impact_idx: Any, score: float, cap_probable: bool):
        self.pd_idx = pd_idx
        self.impact_idx = impact_idx
        self.score = score
        self.cap_probable = cap_probable


def _score_pair(
    pd_row: pd.Series,
    impact_row: pd.Series,
    pd_canonical: str,
    impact_canonical: str,
    config: dict,
    normalize_module,
) -> tuple[float, bool]:
    """Score one PD<->IMPACT pair. Returns ``(score, cap_probable)``."""
    weights = config["weights"]

    pd_minutes = parse_pd_time(pd_row.get("time"))
    impact_minutes = parse_impact_time(_impact_time_value(impact_row))
    t_score = time_score(pd_minutes, impact_minutes, config)

    l_score, landmark_only, _three_a_only = location_score(
        pd_canonical, impact_canonical, normalize_module
    )

    # Location contradiction gate: when both sides carry a location but share zero
    # tokens (l_score == 0.0, not None), the pair names two different places. Time
    # and severity agreement alone must not carry it -- disqualify outright...
    # EXCEPT on a near-exact time hit (<=15 min). 'COLE PKWY' vs 'FRONT ST' at the
    # same minute is how one crash looks when dispatch and the report name adjacent
    # streets. Those must surface as probable candidates for human review rather
    # than polluting the claimable pd_only tiers.
    if l_score == 0.0:
        near_exact_time = False
        if pd_minutes is not None and impact_minutes is not None:
            raw = abs(pd_minutes - impact_minutes)
            near_exact_time = min(raw, 24 * 60 - raw) <= 15
        if not near_exact_time:
            return 0.0, True
        l_score = None  # location contradicts; score on time+severity only
        landmark_only = True  # force the probable cap

    impact_severity = _first_present(impact_row, ["CRASH_SEVERITY_DESCR"])
    s_score, severity_conflict = severity_score(pd_row.get("mva_subtype"), impact_severity)

    score = combined_score(t_score, l_score, s_score, weights)

    cap_probable = landmark_only or severity_conflict
    return score, cap_probable


# ---------------------------------------------------------------- tiering helpers


def _tier_from_score(score: float, cap_probable: bool, config: dict) -> str:
    """Map a pair score to ``matched``/``probable`` honoring the probable cap."""
    if score >= config["matched_threshold"] and not cap_probable:
        return "matched"
    return "probable"


def _unmatched_pd_tier(
    pd_row: pd.Series,
    pd_date: Optional[datetime],
    snapshot: Optional[datetime],
    config: dict,
) -> str:
    """Tier for a PD row that found no IMPACT partner."""
    subtype = str(pd_row.get("mva_subtype") or "").strip()
    lag_days = int(config["lag_days"])

    # Recent rows are suppressed regardless of subtype (RMV search window not elapsed).
    if pd_date is not None and snapshot is not None:
        age_days = (snapshot - pd_date).days
        if age_days < lag_days:
            return "pd_only_recent"

    if subtype == "Personal Injury":
        return "pd_only_injury"
    if subtype == "Property Damage Only":
        return "pd_only_pdo"
    # Paper Exchange Only, Unspecified, or anything else -> non-reportable.
    return "pd_only_nonreportable"


# ---------------------------------------------------------------- coverage lookup


def _build_coverage_lookup(coverage: pd.DataFrame) -> list[tuple[datetime, datetime, str]]:
    """List of (week_start, week_end, status) with parsed dates, blanks skipped."""
    weeks: list[tuple[datetime, datetime, str]] = []
    if coverage is None or coverage.empty:
        return weeks
    for _, row in coverage.iterrows():
        start = _parse_date(row.get("week_start"))
        end = _parse_date(row.get("week_end"))
        status = str(row.get("status") or "").strip()
        if start is None:
            continue
        if end is None:
            end = start
        weeks.append((start, end, status))
    return weeks


def _week_status_for(date: Optional[datetime], weeks: list[tuple[datetime, datetime, str]]) -> Optional[str]:
    """Status of the coverage week containing ``date`` (inclusive), else None."""
    if date is None:
        return None
    for start, end, status in weeks:
        if start <= date <= end:
            return status
    return None


# ---------------------------------------------------------------- zone assignment


def _assign_pd_zone(
    canonical: str, aliases, zones, zones_module
) -> tuple[str, str]:
    """Zone for a PD row (name-only; no coordinates)."""
    name, proximity = zones_module.assign_zone(canonical, None, None, zones)
    return name or "", proximity or ""


def _assign_impact_zone(
    row: pd.Series, canonical: str, zones, zones_module
) -> tuple[str, str]:
    """Zone for an IMPACT row (has LAT/LON)."""
    lat = _to_float(_first_present(row, ["LAT", "LATITUDE"]))
    lon = _to_float(_first_present(row, ["LON", "LONGITUDE", "LONG"]))
    name, proximity = zones_module.assign_zone(canonical, lat, lon, zones)
    return name or "", proximity or ""


def _to_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


# ---------------------------------------------------------------- row builders


def _pd_location_raw(row: pd.Series) -> str:
    return str(row.get("location_raw") or "").strip()


def _impact_rdwy(row: pd.Series) -> str:
    value = _first_present(row, ["RDWY", "STREET", "STREET_NAME", "ROAD_NAME"])
    return str(value or "").strip()


def _impact_crash_numb(row: pd.Series) -> str:
    value = _first_present(row, ["CRASH_NUMB", "CRASH_NUMBER", "OBJECTID"])
    return str(value or "").strip()


def _blank_match_record(snapshot_date: str) -> dict[str, Any]:
    record = {col: "" for col in schema.MATCH_COLUMNS}
    record["snapshot_date"] = snapshot_date
    return record


def _fill_pd_fields(record: dict[str, Any], pd_row: pd.Series) -> None:
    record["pd_row_id"] = str(pd_row.get("row_id") or "")
    record["pd_date"] = str(pd_row.get("date") or "")
    record["pd_time"] = str(pd_row.get("time") or "")
    record["pd_location"] = _pd_location_raw(pd_row)
    record["pd_subtype"] = str(pd_row.get("mva_subtype") or "")


def _fill_impact_fields(record: dict[str, Any], impact_row: pd.Series) -> None:
    record["crash_numb"] = _impact_crash_numb(impact_row)
    raw_impact_date = _first_present(
        impact_row, ["CRASH_DATE_TEXT", "CRASH_DATETIME", "CRASH_DATE", "DATE"]
    )
    parsed_impact_date = _parse_date(raw_impact_date)
    record["impact_date"] = (
        parsed_impact_date.strftime("%Y-%m-%d") if parsed_impact_date else str(raw_impact_date or "")
    )
    record["impact_time"] = str(_impact_time_value(impact_row) or "")
    record["impact_rdwy"] = _impact_rdwy(impact_row)
    record["impact_severity"] = str(_first_present(impact_row, ["CRASH_SEVERITY_DESCR"]) or "")
    record["crash_rpt_ids"] = str(impact_row.get("CRASH_RPT_IDS") or "").strip()
    record["rmv_doc_ids"] = str(impact_row.get("RMV_DOC_IDS") or "").strip()
    record["crash_status"] = str(_first_present(impact_row, ["CRASH_STATUS"]) or "")


# ---------------------------------------------------------------- main entry point


def run_matching(
    mva: pd.DataFrame,
    impact: pd.DataFrame,
    aliases,
    zones,
    coverage: pd.DataFrame,
    config: dict = schema.MATCH_CONFIG,
    snapshot_date: str = "",
    normalize_module=_normalize,
    zones_module=_zones,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Match PD MVA rows to IMPACT crashes; return ``(matches, discrepancies)``.

    ``matches`` holds MATCH_COLUMNS rows for every PD row and every IMPACT row
    (matched, probable, and one-sided tiers). ``discrepancies`` is the DISCREPANCY_
    COLUMNS view over the same rows with the extra review/provenance columns blank.

    ``normalize_module``/``zones_module`` default to ``crashlib.normalize`` /
    ``crashlib.zones``; tests may pass doubles implementing the same signatures.
    """
    if normalize_module is None:
        from crashlib import normalize as normalize_module  # noqa: PLC0415
    if zones_module is None:
        from crashlib import zones as zones_module  # noqa: PLC0415

    snapshot = _parse_date(snapshot_date)
    weeks = _build_coverage_lookup(coverage)

    mva = mva.reset_index(drop=True) if mva is not None else pd.DataFrame()
    impact = impact.reset_index(drop=True) if impact is not None else pd.DataFrame()

    # Precompute canonical locations and dates for both sides.
    pd_canonical: dict[Any, str] = {}
    pd_dates: dict[Any, Optional[datetime]] = {}
    for idx, row in mva.iterrows():
        pd_canonical[idx] = normalize_module.normalize_location(_pd_location_raw(row), aliases)
        pd_dates[idx] = _parse_date(row.get("date"))

    impact_canonical: dict[Any, str] = {}
    impact_dates: dict[Any, Optional[datetime]] = {}
    for idx, row in impact.iterrows():
        raw_loc = _impact_rdwy(row)
        impact_canonical[idx] = normalize_module.normalize_location(raw_loc, aliases)
        impact_dates[idx] = _parse_date(
            _first_present(row, ["CRASH_DATE_TEXT", "CRASH_DATETIME", "CRASH_DATE", "DATE"])
        )

    matched_pd: set[Any] = set()
    matched_impact: set[Any] = set()
    records: list[dict[str, Any]] = []

    # -------------------------------------------------- pass 1: exact report-id join
    if "pd_report_no" in mva.columns:
        impact_by_report: dict[str, Any] = {}
        for idx, row in impact.iterrows():
            for report_id in clean_report_ids(row.get("CRASH_RPT_IDS")):
                impact_by_report.setdefault(report_id, idx)
        for idx, row in mva.iterrows():
            report_no = _clean_pd_report_no(row.get("pd_report_no"))
            if not report_no:
                continue
            impact_idx = impact_by_report.get(report_no)
            if impact_idx is None or impact_idx in matched_impact:
                continue
            record = _make_matched_record(
                mva.loc[idx], impact.loc[impact_idx],
                pd_canonical[idx], impact_canonical[impact_idx],
                aliases, zones, zones_module, snapshot_date,
                method="report_id_exact", score="", tier="matched",
            )
            records.append(record)
            matched_pd.add(idx)
            matched_impact.add(impact_idx)

    # -------------------------------------------------- pass 2: heuristic candidates
    candidates: list[_Candidate] = []
    for pd_idx, pd_row in mva.iterrows():
        if pd_idx in matched_pd:
            continue
        pd_date = pd_dates[pd_idx]
        if pd_date is None:
            continue
        hint_text = f"{pd_row.get('call_type', '')} {pd_row.get('location_raw', '')}"
        delayed = _has_delayed_keyword(hint_text, config["delayed_keywords"])
        window = int(config["delayed_block_days"]) if delayed else int(config["block_days"])
        for impact_idx, impact_row in impact.iterrows():
            if impact_idx in matched_impact:
                continue
            impact_date = impact_dates[impact_idx]
            if impact_date is None:
                continue
            if abs((impact_date - pd_date).days) > window:
                continue
            score, cap_probable = _score_pair(
                pd_row, impact_row,
                pd_canonical[pd_idx], impact_canonical[impact_idx],
                config, normalize_module,
            )
            if delayed:
                cap_probable = True
            if score < config["probable_threshold"]:
                continue
            candidates.append(_Candidate(pd_idx, impact_idx, score, cap_probable))

    # Greedy 1:1 assignment by descending score (stable on ties by index).
    candidates.sort(key=lambda c: (-c.score, str(c.pd_idx), str(c.impact_idx)))
    for cand in candidates:
        if cand.pd_idx in matched_pd or cand.impact_idx in matched_impact:
            continue
        tier = _tier_from_score(cand.score, cand.cap_probable, config)
        record = _make_matched_record(
            mva.loc[cand.pd_idx], impact.loc[cand.impact_idx],
            pd_canonical[cand.pd_idx], impact_canonical[cand.impact_idx],
            aliases, zones, zones_module, snapshot_date,
            method="heuristic", score=round(cand.score, 4), tier=tier,
        )
        records.append(record)
        matched_pd.add(cand.pd_idx)
        matched_impact.add(cand.impact_idx)

    # -------------------------------------------------- unmatched PD rows
    for pd_idx, pd_row in mva.iterrows():
        if pd_idx in matched_pd:
            continue
        tier = _unmatched_pd_tier(pd_row, pd_dates[pd_idx], snapshot, config)
        record = _blank_match_record(snapshot_date)
        _fill_pd_fields(record, pd_row)
        record["match_method"] = ""
        record["score"] = ""
        record["tier"] = tier
        zone_name, zone_prox = _assign_pd_zone(
            pd_canonical[pd_idx], aliases, zones, zones_module
        )
        record["zone"] = zone_name
        record["zone_proximity"] = zone_prox
        records.append(record)

    # -------------------------------------------------- unmatched IMPACT rows
    for impact_idx, impact_row in impact.iterrows():
        if impact_idx in matched_impact:
            continue
        status = _week_status_for(impact_dates[impact_idx], weeks)
        tier = "impact_only" if status == "parsed" else "no_pd_coverage"
        record = _blank_match_record(snapshot_date)
        _fill_impact_fields(record, impact_row)
        record["match_method"] = ""
        record["score"] = ""
        record["tier"] = tier
        zone_name, zone_prox = _assign_impact_zone(
            impact_row, impact_canonical[impact_idx], zones, zones_module
        )
        record["zone"] = zone_name
        record["zone_proximity"] = zone_prox
        records.append(record)

    matches = pd.DataFrame(records, columns=schema.MATCH_COLUMNS)

    # Discrepancies view: same rows, extra review/provenance columns blank.
    discrepancies = matches.copy()
    for col in ("review_status", "verified_absent", "source_file", "source_url"):
        discrepancies[col] = ""
    discrepancies = discrepancies[schema.DISCREPANCY_COLUMNS]

    return matches, discrepancies


def _make_matched_record(
    pd_row: pd.Series,
    impact_row: pd.Series,
    pd_canonical: str,
    impact_canonical: str,
    aliases,
    zones,
    zones_module,
    snapshot_date: str,
    method: str,
    score: Any,
    tier: str,
) -> dict[str, Any]:
    """Build a two-sided (matched/probable) MATCH_COLUMNS record.

    Zone is taken from the IMPACT side when it resolves (it has coordinates), else
    from the PD side by name.
    """
    record = _blank_match_record(snapshot_date)
    _fill_pd_fields(record, pd_row)
    _fill_impact_fields(record, impact_row)
    record["match_method"] = method
    record["score"] = score
    record["tier"] = tier

    zone_name, zone_prox = _assign_impact_zone(impact_row, impact_canonical, zones, zones_module)
    if not zone_name:
        zone_name, zone_prox = _assign_pd_zone(pd_canonical, aliases, zones, zones_module)
    record["zone"] = zone_name
    record["zone_proximity"] = zone_prox
    return record
