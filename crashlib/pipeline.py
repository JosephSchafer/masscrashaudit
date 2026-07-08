"""Shared pandas transformations for the silver/gold stages.

These functions are the single implementation of the pipeline's business logic.
``src/silver.py`` and ``src/gold_match.py`` call them after a Spark ``toPandas()``
(the data is tiny); ``run_local.py`` calls the exact same functions with CSVs it
read directly. There is no Spark in this module and no duplication of logic across
the local and Databricks runners -- both paths funnel through here.

Location normalization, zone assignment, and matching all live in the sibling
``crashlib`` modules (``normalize``, ``zones``, ``match``); this module wires them
together over pandas frames and adds the silver-stage typing, dedupe, and the
gold-stage zone-summary aggregate.

Pure pandas, type-hinted, no printing (callers log). No ``df.cache()``/``persist``
anywhere -- those raise on Databricks serverless and are never needed here.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pandas as pd

from crashlib import normalize, schema, zones

# ---------------------------------------------------------------- constants

# The canonical-location column silver adds to each frame. Downstream code and
# crashlib.match key off this name.
CANONICAL_COL = "canonical_location"
ZONE_COL = "zone"
ZONE_PROXIMITY_COL = "zone_proximity"

# IMPACT road-description fields, primary first. IMPACT drifted field names across
# eras (RDWY vs the cross-street columns); we take the first populated one so the
# same code handles closed-year and open-year exports.
IMPACT_ROAD_FIELDS = ["RDWY", "STREETNAME", "STREET"]
IMPACT_CROSS_FIELDS = ["CROSS_ST", "CROSS_STREET", "NEAR_INT_RDWY", "RDWY2"]

# IMPACT coordinate fields (LAT/LON, never X/Y state-plane -- verified in the plan).
IMPACT_LAT_FIELDS = ["LAT", "LATITUDE", "LAT_2"]
IMPACT_LON_FIELDS = ["LON", "LONGITUDE", "LON_2", "LONG"]

# IMPACT time drifted: CRASH_TIME on closed years (2015-2017), CRASH_TIME_2 after.
IMPACT_TIME_FIELDS = ["CRASH_TIME_2", "CRASH_TIME"]
IMPACT_DATE_FIELDS = ["CRASH_DATE", "CRASH_DATE_TEXT", "DATE_TIME"]


@dataclass
class DedupeResult:
    """Outcome of PD-incident dedupe: the surviving frame plus a dropped count."""

    frame: pd.DataFrame
    dropped: int
    keys: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- small helpers


def _first_present_column(df: pd.DataFrame, candidates: list[str]) -> str | None:
    """First candidate column that exists AND has at least one non-empty value."""
    for name in candidates:
        if name in df.columns and df[name].astype(str).str.strip().ne("").any():
            return name
    # Fall back to the first candidate that merely exists (all-empty is still valid).
    for name in candidates:
        if name in df.columns:
            return name
    return None


def _coalesce_columns(df: pd.DataFrame, candidates: list[str]) -> pd.Series:
    """Row-wise first non-empty value across candidate columns (as strings)."""
    result = pd.Series([""] * len(df), index=df.index, dtype="object")
    for name in candidates:
        if name not in df.columns:
            continue
        values = df[name].astype("string").fillna("").str.strip()
        result = result.mask(result.eq("") & values.ne(""), values)
    return result


def _to_numeric(series: pd.Series) -> pd.Series:
    """Coerce a series to float; unparseable / empty -> NaN."""
    return pd.to_numeric(series, errors="coerce")


def _round_time_to_15(hhmm: str) -> str:
    """Round an ``HHMM`` string to the nearest 15 minutes; '' passes through.

    Used only as a dedupe fallback key, so being deterministic matters more than
    being exact. Out-of-range / unparseable values return the input unchanged.
    """
    text = str(hhmm).strip()
    if not text.isdigit() or len(text) not in (3, 4):
        return text
    minutes = int(text[:-2]) * 60 + int(text[-2:])
    if minutes >= 24 * 60:
        return text
    rounded = int(round(minutes / 15.0)) * 15
    rounded = min(rounded, 24 * 60 - 15)
    return f"{rounded // 60:02d}{rounded % 60:02d}"


# ---------------------------------------------------------------- silver: PD incidents


def type_mva_incidents(mva: pd.DataFrame) -> pd.DataFrame:
    """Type the raw ``mva_incidents`` frame: all columns present, page as Int, strings clean.

    Guarantees every ``schema.MVA_COLUMNS`` column exists (missing -> '') so
    downstream code never KeyErrors on a partial export.
    """
    out = mva.copy()
    for col in schema.MVA_COLUMNS:
        if col not in out.columns:
            out[col] = ""
    for col in schema.MVA_COLUMNS:
        if col == "page":
            continue
        out[col] = out[col].astype("string").fillna("").str.strip()
    out["page"] = _to_numeric(out.get("page", pd.Series(dtype="object"))).astype("Int64")
    return out


def normalize_pd_locations(
    mva: pd.DataFrame, aliases: list[tuple[str, str]]
) -> pd.DataFrame:
    """Add ``canonical_location`` to a typed MVA frame via crashlib.normalize."""
    out = mva.copy()
    out[CANONICAL_COL] = out["location_raw"].map(
        lambda raw: normalize.normalize_location(str(raw), aliases)
    )
    return out


def dedupe_pd_incidents(mva: pd.DataFrame) -> DedupeResult:
    """Dedupe PD MVA rows, keeping the earliest and aggregating source files.

    Key: ``refer_to_case`` where present; otherwise
    ``(date, time-rounded-to-15-min, canonical_location)``. "Earliest" is by
    ``(date, time)`` ascending. The surviving row's ``source_file`` becomes a
    comma-joined, de-duplicated, sorted list of every source file the group came
    from (provenance). Returns the surviving frame and the dropped-row count.

    Requires ``canonical_location`` present (call ``normalize_pd_locations`` first).
    """
    if CANONICAL_COL not in mva.columns:
        raise ValueError("dedupe_pd_incidents requires canonical_location; normalize first")
    if mva.empty:
        return DedupeResult(frame=mva.copy(), dropped=0)

    work = mva.copy()
    work["_orig_order"] = range(len(work))

    def _key(row: pd.Series) -> tuple[str, str, str]:
        refer = str(row.get("refer_to_case", "")).strip()
        if refer:
            return ("refer", refer, "")
        return (
            "fallback",
            f"{row.get('date', '')}|{_round_time_to_15(row.get('time', ''))}",
            str(row.get(CANONICAL_COL, "")),
        )

    work["_dedupe_key"] = work.apply(_key, axis=1)
    # Earliest by (date, time); stable tiebreak on original order.
    work = work.sort_values(
        by=["date", "time", "_orig_order"], kind="stable"
    ).reset_index(drop=True)

    kept_rows: list[pd.Series] = []
    provenance: dict[Any, list[str]] = {}
    seen: dict[Any, int] = {}
    dropped = 0
    for _, row in work.iterrows():
        key = row["_dedupe_key"]
        source = str(row.get("source_file", "")).strip()
        if key not in seen:
            seen[key] = len(kept_rows)
            kept_rows.append(row.copy())
            provenance[key] = [source] if source else []
        else:
            dropped += 1
            if source and source not in provenance[key]:
                provenance[key].append(source)

    kept = pd.DataFrame(kept_rows).reset_index(drop=True)
    for key, idx in seen.items():
        sources = sorted(set(provenance[key]))
        kept.at[idx, "source_file"] = ", ".join(sources)
    kept = kept.drop(columns=["_orig_order", "_dedupe_key"], errors="ignore")
    return DedupeResult(frame=kept, dropped=dropped)


def assign_pd_zones(
    mva: pd.DataFrame, zone_list: list[Any]
) -> pd.DataFrame:
    """Add ``zone`` and ``zone_proximity`` to a PD frame (no coordinates in PD data)."""
    out = mva.copy()
    assigned = out[CANONICAL_COL].map(
        lambda canonical: zones.assign_zone(str(canonical), None, None, zone_list)
    )
    out[ZONE_COL] = [pair[0] for pair in assigned]
    out[ZONE_PROXIMITY_COL] = [pair[1] for pair in assigned]
    return out


def build_silver_pd_incidents(
    mva_raw: pd.DataFrame,
    aliases: list[tuple[str, str]],
    zone_list: list[Any],
) -> tuple[pd.DataFrame, DedupeResult]:
    """Full PD silver transform: type -> normalize -> dedupe -> assign zones.

    Returns the silver frame and the DedupeResult (so callers can log the dropped
    count). Kept as one function so the local and Databricks runners are identical.
    """
    typed = type_mva_incidents(mva_raw)
    normalized = normalize_pd_locations(typed, aliases)
    deduped = dedupe_pd_incidents(normalized)
    zoned = assign_pd_zones(deduped.frame, zone_list)
    return zoned, deduped


# ---------------------------------------------------------------- silver: IMPACT crash


def type_impact_crash(impact: pd.DataFrame) -> pd.DataFrame:
    """Type the raw IMPACT crash frame and add pipeline columns.

    Adds, without dropping any raw column (they stay for the letter's provenance):
    - ``crash_time`` -- coalesced CRASH_TIME_2 / CRASH_TIME (open vs closed years)
    - ``crash_date`` -- first populated date field
    - ``impact_road`` / ``impact_cross`` -- primary and cross street text
    - ``impact_lat`` / ``impact_lon`` -- numeric LAT/LON (never X/Y)
    """
    out = impact.copy()
    out["crash_time"] = _coalesce_columns(out, IMPACT_TIME_FIELDS)
    out["crash_date"] = _coalesce_columns(out, IMPACT_DATE_FIELDS)
    out["impact_road"] = _coalesce_columns(out, IMPACT_ROAD_FIELDS)
    out["impact_cross"] = _coalesce_columns(out, IMPACT_CROSS_FIELDS)
    lat_col = _first_present_column(out, IMPACT_LAT_FIELDS)
    lon_col = _first_present_column(out, IMPACT_LON_FIELDS)
    out["impact_lat"] = _to_numeric(out[lat_col]) if lat_col else pd.NA
    out["impact_lon"] = _to_numeric(out[lon_col]) if lon_col else pd.NA
    return out


def normalize_impact_locations(
    impact: pd.DataFrame, aliases: list[tuple[str, str]]
) -> pd.DataFrame:
    """Add ``canonical_location`` to a typed IMPACT frame.

    IMPACT gives road and cross street separately; join them with the intersection
    separator ``/`` before normalizing so cross-street tokens survive to matching.
    """
    out = impact.copy()

    def _combine(row: pd.Series) -> str:
        road = str(row.get("impact_road", "")).strip()
        cross = str(row.get("impact_cross", "")).strip()
        if road and cross:
            return f"{road} / {cross}"
        return road or cross

    raw = out.apply(_combine, axis=1)
    out[CANONICAL_COL] = raw.map(lambda text: normalize.normalize_location(text, aliases))
    return out


def assign_impact_zones(impact: pd.DataFrame, zone_list: list[Any]) -> pd.DataFrame:
    """Add ``zone``/``zone_proximity`` to IMPACT rows (name- and coordinate-based)."""
    out = impact.copy()

    def _assign(row: pd.Series) -> tuple[Any, Any]:
        lat = row.get("impact_lat")
        lon = row.get("impact_lon")
        lat = float(lat) if pd.notna(lat) else None
        lon = float(lon) if pd.notna(lon) else None
        return zones.assign_zone(str(row.get(CANONICAL_COL, "")), lat, lon, zone_list)

    assigned = out.apply(_assign, axis=1)
    out[ZONE_COL] = [pair[0] for pair in assigned]
    out[ZONE_PROXIMITY_COL] = [pair[1] for pair in assigned]
    return out


def build_silver_impact_crash(
    impact_raw: pd.DataFrame,
    aliases: list[tuple[str, str]],
    zone_list: list[Any],
) -> pd.DataFrame:
    """Full IMPACT silver transform: type -> normalize -> assign zones."""
    typed = type_impact_crash(impact_raw)
    normalized = normalize_impact_locations(typed, aliases)
    return assign_impact_zones(normalized, zone_list)


# ---------------------------------------------------------------- gold: matching


def run_gold_matching(
    silver_pd: pd.DataFrame,
    silver_impact: pd.DataFrame,
    aliases: list[tuple[str, str]],
    zone_list: list[Any],
    coverage: pd.DataFrame,
    snapshot_date: str,
    config: dict | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Delegate to crashlib.match.run_matching; return (matches, discrepancies).

    Thin wrapper so both runners call matching identically and pass the frozen
    ``schema.MATCH_CONFIG`` unless a caller overrides it.
    """
    from crashlib import match  # imported here so tests can stub it without Spark

    return match.run_matching(
        mva=silver_pd,
        impact=silver_impact,
        aliases=aliases,
        zones=zone_list,
        coverage=coverage,
        config=config if config is not None else schema.MATCH_CONFIG,
        snapshot_date=snapshot_date,
    )


# ---------------------------------------------------------------- gold: zone summary


ZONE_SUMMARY_COLUMNS = ["zone", "zone_proximity", "year", "severity", "crash_count"]


def _impact_year(row: pd.Series) -> str:
    """Best-effort crash year from IMPACT: prefer _year, else parse crash_date."""
    year = str(row.get("_year", "")).strip()
    if year:
        return year[:4]
    date_text = str(row.get("crash_date", "")).strip()
    if len(date_text) >= 4 and date_text[:4].isdigit():
        return date_text[:4]
    return ""


def _impact_severity(row: pd.Series) -> str:
    """Severity label for the summary, from the first populated severity field."""
    for field_name in ("CRASH_SEVERITY_DESCR", "MAX_INJR_SVRTY_CL", "CRASH_SEVERITY"):
        value = str(row.get(field_name, "")).strip()
        if value:
            return value
    return "Unknown"


def build_zone_summary(silver_impact: pd.DataFrame) -> pd.DataFrame:
    """Town-wide zone x year x severity crash counts.

    Includes a town-wide control: every crash contributes one row under the
    synthetic zone ``ALL`` (proximity ``townwide``) in addition to its assigned
    zone, so the summary carries the town baseline alongside the four corridors.
    Un-zoned crashes appear only in the ``ALL`` control. Sorted deterministically.
    """
    if silver_impact.empty:
        return pd.DataFrame(columns=ZONE_SUMMARY_COLUMNS)

    work = silver_impact.copy()
    work["_year"] = work.apply(_impact_year, axis=1)
    work["_severity"] = work.apply(_impact_severity, axis=1)
    # Guarantee the zone columns exist so the grouping below never KeyErrors on an
    # IMPACT frame that skipped zone assignment.
    if ZONE_COL not in work.columns:
        work[ZONE_COL] = None
    if ZONE_PROXIMITY_COL not in work.columns:
        work[ZONE_PROXIMITY_COL] = ""

    parts: list[pd.DataFrame] = []

    # Per-zone rows (only crashes that landed in a zone).
    zoned = work[work[ZONE_COL].notna() & work[ZONE_COL].astype(str).str.strip().ne("")]
    if not zoned.empty:
        per_zone = (
            zoned.groupby([ZONE_COL, ZONE_PROXIMITY_COL, "_year", "_severity"], dropna=False)
            .size()
            .reset_index(name="crash_count")
        )
        per_zone.columns = ZONE_SUMMARY_COLUMNS
        parts.append(per_zone)

    # Town-wide control: every crash, under zone 'ALL'.
    control = (
        work.groupby(["_year", "_severity"], dropna=False)
        .size()
        .reset_index(name="crash_count")
    )
    control.insert(0, "zone", "ALL")
    control.insert(1, "zone_proximity", "townwide")
    control.columns = ZONE_SUMMARY_COLUMNS
    parts.append(control)

    summary = pd.concat(parts, ignore_index=True)
    summary["zone_proximity"] = summary["zone_proximity"].fillna("").astype(str)
    summary["year"] = summary["year"].fillna("").astype(str)
    summary["severity"] = summary["severity"].fillna("Unknown").astype(str)
    summary = summary.sort_values(
        by=["zone", "zone_proximity", "year", "severity"], kind="stable"
    ).reset_index(drop=True)
    return summary[ZONE_SUMMARY_COLUMNS]
