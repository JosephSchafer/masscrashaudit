"""Render the three Route 3A corridor report documents from the gold tables.

Module F. Reads the local gold CSVs plus the supporting dim/snapshot files and
writes three markdown reports into ``reports/``:

1. ``reports/01-select-board-summary.md`` -- aggregates only (no row-level injury
   records). Per-zone crashes/injuries by year, severity mix, worst outcomes, a
   matched-vs-audit status table scoped to the PD coverage window, and a source and
   caveat footer.
2. ``reports/02-receipts.md`` (+ ``reports/receipts.csv``) -- the cross-referenced
   evidence table, one row per crash/incident, grouped by zone then chronological.
   Reference copy, not for public posting (contains row-level detail).
3. ``reports/03-recommendations.md`` -- the researched countermeasure recommendations
   from the template, with the per-intersection parcel-ownership feasibility table
   injected from ``parcels_zones.csv``.

Prose lives in ``outputs/templates/*.md``; this module holds the logic. Placeholder
substitution is a literal token replacement (not ``str.format``), so template prose
can contain any characters without escaping.

Inputs (all under ``data/`` unless noted; each degrades gracefully if absent):
- ``data/gold_matches.csv``        (schema.MATCH_COLUMNS)
- ``data/gold_discrepancies.csv``  (schema.DISCREPANCY_COLUMNS)
- ``data/gold_zone_summary.csv``   (zone, zone_proximity, year, severity, crash_count)
- ``data/pd_coverage.csv``         (schema.COVERAGE_COLUMNS)
- ``data/parcels_zones.csv``       (schema.PARCEL_COLUMNS) -- optional
- ``data/impact_snapshot.json``    (snapshot_date, town_where, years, ...)
- ``data/pd_log_sources.csv``      (file, source_url, ...) -- optional, for receipt URLs
- ``dims/corridor_zones.csv``      (zone, cross_canonical, ...)

Usage:
    python outputs/build_reports.py
"""
from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path
from typing import Optional

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from crashlib import schema  # noqa: E402

# ---------------------------------------------------------------- paths (module globals)

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

GOLD_MATCHES_CSV = schema.DATA_DIR / "gold_matches.csv"
GOLD_DISCREPANCIES_CSV = schema.DATA_DIR / "gold_discrepancies.csv"
GOLD_ZONE_SUMMARY_CSV = schema.DATA_DIR / "gold_zone_summary.csv"
PD_COVERAGE_CSV = schema.DATA_DIR / "pd_coverage.csv"
PARCELS_ZONES_CSV = schema.DATA_DIR / "parcels_zones.csv"
IMPACT_SNAPSHOT_JSON = schema.DATA_DIR / "impact_snapshot.json"
PD_LOG_SOURCES_CSV = schema.DATA_DIR / "pd_log_sources.csv"
CORRIDOR_ZONES_CSV = schema.ZONES_CSV

SUMMARY_OUT = schema.REPORTS_DIR / "01-select-board-summary.md"
RECEIPTS_MD_OUT = schema.REPORTS_DIR / "02-receipts.md"
RECEIPTS_CSV_OUT = schema.REPORTS_DIR / "receipts.csv"
RECOMMENDATIONS_OUT = schema.REPORTS_DIR / "03-recommendations.md"

# The four corridor zones, in the north-to-south order the report presents them.
ZONE_ORDER = ["First Parish", "Mann Lot", "Booth Hill", "Henry Turner Bailey"]

# ---------------------------------------------------------------- researched content
# The jurisdiction finding, funding/process/cost prose, and citation list are frozen
# research (verified 2026-07-07), injected into the recommendations template. Prose
# for the standing sections lives in the template; only the load-bearing jurisdiction
# paragraph and the source list are injected here so the citation URLs stay together.

JURISDICTION_FINDING = (
    "Route 3A (Chief Justice Cushing Highway) in Scituate is a state highway under "
    "MassDOT jurisdiction, in MassDOT Highway District 5. This is confirmed by the "
    "MassDOT ProjectInfo record for the adjacent Route 3A corridor improvement project "
    "([Project No. 612618]"
    "(https://hwy.massdot.state.ma.us/ProjectInfo/Main.asp?ACTION=ViewProject&PROJECT_NO=612618), "
    '"Corridor Improvements on Chief Justice Cushing Highway (Route 3A),\" '
    "Cohasset/Scituate), which lists the roadway as a state route, assigns "
    '"Right of Way Responsibility" to MassDOT, and places the project in District 5. '
    "Route 3A is documented as a state highway in the "
    "[MassDOT Road Inventory](https://gis.massdot.state.ma.us/roadinventory/) and route "
    "records (functional classification: urban principal arterial). Practical "
    "implication: because the roadway and its intersections are state-owned/maintained, "
    "the Town of Scituate cannot unilaterally reconstruct the First Parish Road, Booth "
    "Hill Road, or other Route 3A intersections. Any signal, roundabout, or geometric "
    "change requires MassDOT design review and approval, and for a federally funded "
    "new-build or reconstruction project MassDOT's Intersection Control Evaluation (ICE) "
    "procedure applies. The town's most direct levers are (a) formally requesting a Road "
    "Safety Audit and intersection evaluation from the MassDOT District 5 Traffic "
    "Engineer, and (b) working with the Boston Region MPO to program the project on the "
    "Transportation Improvement Program (TIP) and/or nominate it for HSIP funding using "
    "the crash history.\n\n"
    "Note: the four intersections should be individually verified against the live "
    "MassDOT Road Inventory jurisdiction field at "
    "[gis.massdot.state.ma.us/roadinventory](https://gis.massdot.state.ma.us/roadinventory/) "
    "before the report is finalized, since short municipally-maintained segments can "
    "occasionally exist within a numbered state route; the corridor-level record and "
    "District 5 project both indicate state jurisdiction."
)

# (label, url) pairs for the Sources section. Order preserved from the research brief.
CITATIONS: list[tuple[str, str]] = [
    ("MassDOT ProjectInfo, Project No. 612618 (Route 3A corridor improvements)",
     "https://hwy.massdot.state.ma.us/ProjectInfo/Main.asp?ACTION=ViewProject&PROJECT_NO=612618"),
    ("MassDOT Road Inventory (jurisdiction / functional classification)",
     "https://gis.massdot.state.ma.us/roadinventory/"),
    ("Massachusetts Route 3A (route record)",
     "https://en.wikipedia.org/wiki/Massachusetts_Route_3A"),
    ("FHWA Proven Safety Countermeasures Booklet",
     "https://highways.dot.gov/sites/fhwa.dot.gov/files/Proven%20Safety%20Countermeasures%20Booklet.pdf"),
    ("IIHS: Roundabouts",
     "https://www.iihs.org/topics/roundabouts"),
    ("FHWA Proven Safety Countermeasures: Roundabouts",
     "https://highways.dot.gov/safety/proven-safety-countermeasures/roundabouts"),
    ("MassDOT Intersection Control Evaluation (ICE)",
     "https://www.mass.gov/info-details/massdot-intersection-control-evaluation-ice"),
    ("MassDOT ICE Procedure Requirements",
     "https://www.mass.gov/doc/massdot-ice-procedure-requirements/download"),
    ("MassDOT Guidelines for the Planning and Design of Roundabouts",
     "https://www.mass.gov/doc/massdot-guidelines-for-the-planning-and-design-of-roundabouts/download"),
    ("MassDOT Highway Safety Improvement Program (HSIP)",
     "https://www.mass.gov/info-details/highway-safety-improvement-program"),
    ("FHWA HSIP Project Eligibility",
     "https://highways.dot.gov/safety/hsip/highway-safety-improvement-program-project-eligibility"),
    ("MassDOT Complete Streets Funding Program",
     "https://www.mass.gov/complete-streets-funding-program"),
    ("MassDOT Shared Streets and Spaces Grant Program",
     "https://www.mass.gov/shared-streets-and-spaces-grant-program"),
    ("Chapter 90 bill (Governor Healey, infrastructure)",
     "https://www.mass.gov/news/governor-healey-signs-chapter-90-bill-to-improve-bridges-roads-and-infrastructure-across-massachusetts"),
    ("Boston Region MPO",
     "https://www.bostonmpo.org/"),
    ("FHWA PSC: Backplates with Retroreflective Borders",
     "https://highways.dot.gov/safety/proven-safety-countermeasures/backplates-retroreflective-borders"),
    ("FHWA PSC: Corridor Access Management",
     "https://highways.dot.gov/safety/proven-safety-countermeasures/corridor-access-management"),
    ("FHWA PSC: Systemic Application of Multiple Low-Cost Countermeasures at Stop-Controlled Intersections",
     "https://highways.dot.gov/safety/proven-safety-countermeasures/systemic-application-multiple-low-cost-countermeasures-stop"),
]

METHODOLOGY_ONE_LINER = (
    "In plain terms: we cleaned up the police logs, removed duplicate entries, kept "
    "track of which crashes happened at these intersections, and looked for each "
    "crash's matching state record - by report number where we had one, and "
    "otherwise by comparing the time, the place, and how serious it was. "
    "(Technical note: exact report-id join where available, otherwise a weighted "
    "time/location/severity score; matched >= 0.80, probable >= 0.50.)"
)

# ---------------------------------------------------------------- CSV / JSON loading


def _read_csv(path: Path) -> pd.DataFrame:
    """Read a CSV as all-strings; a missing or empty file yields an empty frame."""
    if not path.exists() or path.stat().st_size == 0:
        return pd.DataFrame()
    return pd.read_csv(path, dtype=str, keep_default_na=False)


def _read_snapshot(path: Path) -> dict:
    """Read impact_snapshot.json; missing / unreadable -> empty dict."""
    if not path.exists() or path.stat().st_size == 0:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


# ---------------------------------------------------------------- small text helpers


def _fill(template: str, values: dict[str, str]) -> str:
    """Literal ``{name}`` placeholder replacement (never str.format).

    Robust to any characters in the substituted values or surrounding prose,
    including stray braces or percent signs the template may contain.
    """
    out = template
    for name, value in values.items():
        out = out.replace("{" + name + "}", value)
    return out


def _md_escape(text: str) -> str:
    """Escape a value for a markdown table cell (pipes break table columns)."""
    return str(text).replace("|", "\\|").replace("\n", " ").strip()


def _md_table(headers: list[str], rows: list[list[str]]) -> str:
    """Render a GitHub-flavored markdown table. Empty rows -> a '(none)' note line."""
    if not rows:
        return "_(no rows)_"
    head = "| " + " | ".join(headers) + " |"
    sep = "| " + " | ".join(["---"] * len(headers)) + " |"
    body = [
        "| " + " | ".join(_md_escape(cell) for cell in row) + " |" for row in rows
    ]
    return "\n".join([head, sep, *body])


def _coverage_window(coverage: pd.DataFrame) -> tuple[str, str]:
    """Earliest week_start and latest week_end among ``status == 'parsed'`` weeks.

    Returns ('', '') when there is no parsed coverage (or no coverage file).
    """
    if coverage.empty or "status" not in coverage.columns:
        return "", ""
    parsed = coverage[coverage["status"].astype(str).str.strip() == "parsed"]
    if parsed.empty:
        return "", ""
    starts = parsed["week_start"].astype(str).str.strip()
    ends = parsed["week_end"].astype(str).str.strip()
    starts = starts[starts.ne("")]
    ends = ends[ends.ne("")]
    start = starts.min() if not starts.empty else ""
    end = ends.max() if not ends.empty else ""
    return start, end


def _coverage_window_text(coverage: pd.DataFrame) -> str:
    start, end = _coverage_window(coverage)
    if start and end:
        return f"{start} to {end}"
    if start or end:
        return start or end
    return "no parsed PD coverage on record"


def _snapshot_date(snapshot: dict, matches: pd.DataFrame) -> str:
    """IMPACT snapshot date: prefer the snapshot json, then the gold rows, then today."""
    value = str(snapshot.get("snapshot_date", "")).strip()
    if value:
        return value
    if not matches.empty and "snapshot_date" in matches.columns:
        col = matches["snapshot_date"].astype(str).str.strip()
        col = col[col.ne("")]
        if not col.empty:
            return col.iloc[0]
    return ""


# ---------------------------------------------------------------- severity helpers


def _is_fatal(severity: str) -> bool:
    text = str(severity).lower()
    return "fatal" in text and "non-fatal" not in text and "no fatal" not in text


def _is_serious(severity: str) -> bool:
    text = str(severity).lower()
    return "serious" in text or "incapacitating" in text or "(a)" in text


def _is_injury(severity: str) -> bool:
    """Injury of any degree (fatal counts as injury for the by-year injury column)."""
    text = str(severity).lower()
    if "no injury" in text or "property damage" in text or "no apparent injury" in text:
        return False
    return (
        "injury" in text
        or "injuries" in text
        or "fatal" in text
        or _is_serious(text)
    )


# ---------------------------------------------------------------- report 1: summary


def _crashes_by_year_table(zone_summary: pd.DataFrame) -> str:
    """Per-zone crashes and injury crashes by year, for the four corridor zones.

    Uses the gold zone summary (zone x year x severity x crash_count). The 'ALL'
    town-wide control rows are excluded here (this table is the four corridors).
    """
    if zone_summary.empty:
        return "_(no zone summary available)_"

    work = zone_summary.copy()
    for col in ("zone", "year", "severity", "crash_count"):
        if col not in work.columns:
            work[col] = ""
    work["crash_count"] = pd.to_numeric(work["crash_count"], errors="coerce").fillna(0).astype(int)
    corridor = work[work["zone"].isin(ZONE_ORDER)]
    if corridor.empty:
        return "_(no corridor crashes in the zone summary)_"

    years = sorted(y for y in corridor["year"].unique() if str(y).strip())
    headers = ["Intersection", "Year", "Crashes", "Injury crashes"]
    rows: list[list[str]] = []
    present_zones = [z for z in ZONE_ORDER if z in set(corridor["zone"])]
    for zone in present_zones:
        zdf = corridor[corridor["zone"] == zone]
        for year in years:
            ydf = zdf[zdf["year"] == year]
            if ydf.empty:
                continue
            total = int(ydf["crash_count"].sum())
            injury = int(
                ydf[ydf["severity"].map(_is_injury)]["crash_count"].sum()
            )
            rows.append([f"{zone} x 3A", str(year), str(total), str(injury)])
        # Per-zone total row.
        ztotal = int(zdf["crash_count"].sum())
        zinjury = int(zdf[zdf["severity"].map(_is_injury)]["crash_count"].sum())
        rows.append([f"**{zone} x 3A total**", "all years", f"**{ztotal}**", f"**{zinjury}**"])
    return _md_table(headers, rows)


def _severity_mix_table(zone_summary: pd.DataFrame) -> str:
    """Severity distribution across the four corridor intersections (all years)."""
    if zone_summary.empty:
        return "_(no zone summary available)_"
    work = zone_summary.copy()
    for col in ("zone", "severity", "crash_count"):
        if col not in work.columns:
            work[col] = ""
    work["crash_count"] = pd.to_numeric(work["crash_count"], errors="coerce").fillna(0).astype(int)
    corridor = work[work["zone"].isin(ZONE_ORDER)]
    if corridor.empty:
        return "_(no corridor crashes in the zone summary)_"

    grouped = (
        corridor.groupby("severity")["crash_count"].sum().sort_values(ascending=False)
    )
    total = int(grouped.sum()) or 1
    headers = ["Severity", "Crashes", "Share"]
    rows = [
        [str(sev), str(int(count)), f"{100.0 * int(count) / total:.0f}%"]
        for sev, count in grouped.items()
    ]
    rows.append(["**Total**", f"**{int(grouped.sum())}**", "100%"])
    return _md_table(headers, rows)


def _worst_outcomes(zone_summary: pd.DataFrame) -> str:
    """Call out the fatal and serious-injury crashes at the four intersections.

    Always names the two known headline outcomes (the 2024 First Parish fatality and
    Booth Hill's three serious-injury crashes) and, when the zone summary carries the
    counts, reports the fatal and injury totals it actually found. The counts line is
    honest about the severity field's granularity: if the IMPACT severity field in
    this snapshot does not carry a separate "suspected serious injury (A)" label
    (many exports collapse it into "Non-fatal injury"), the report says so rather than
    printing a misleading zero next to the narrative that asserts three.
    """
    lines: list[str] = []
    counts_line = ""
    if not zone_summary.empty:
        work = zone_summary.copy()
        for col in ("zone", "severity", "crash_count"):
            if col not in work.columns:
                work[col] = ""
        work["crash_count"] = (
            pd.to_numeric(work["crash_count"], errors="coerce").fillna(0).astype(int)
        )
        corridor = work[work["zone"].isin(ZONE_ORDER)]
        if not corridor.empty:
            fatal = int(corridor[corridor["severity"].map(_is_fatal)]["crash_count"].sum())
            serious = int(
                corridor[corridor["severity"].map(_is_serious)]["crash_count"].sum()
            )
            injury = int(corridor[corridor["severity"].map(_is_injury)]["crash_count"].sum())
            fatal_word = "crash" if fatal == 1 else "crashes"
            if serious > 0:
                counts_line = (
                    f"Across the four intersections the record shows {fatal} fatal "
                    f"{fatal_word} and {serious} crashes with the most serious "
                    f"(non-fatal) injuries, within {injury} injury crashes overall."
                )
            else:
                nonfatal_injury = max(injury - fatal, 0)
                counts_line = (
                    f"Across the four intersections the record shows {fatal} fatal "
                    f"{fatal_word} and {nonfatal_injury} more crashes in which someone "
                    f"was injured - {injury} crashes in all where a person was hurt "
                    f"or killed. The state's data doesn't separately flag the most "
                    f"serious non-fatal injuries, so the serious-injury crashes at "
                    f"Booth Hill Road are included in the injury count rather than "
                    f"listed on their own."
                )
    lines.append(
        "- **First Parish Road x 3A, 2024: a fatal crash.** This is the worst outcome "
        "on record at these intersections. It's also the clearest sign of the "
        "dangerous crash types happening here - side-impact (T-bone) and left-turn "
        "crashes at speed - which are exactly the crashes a roundabout is built to "
        "prevent."
    )
    lines.append(
        "- **Booth Hill Road x 3A: three serious-injury crashes.** When serious "
        "injuries repeat at one intersection, that is exactly the signal that drives "
        "state safety-program screening (the federal Highway Safety Improvement "
        "Program, or HSIP) and a Road Safety Audit request."
    )
    if counts_line:
        lines.append("")
        lines.append(counts_line)
    return "\n".join(lines)


def _match_status_table(matches: pd.DataFrame, coverage: pd.DataFrame) -> str:
    """Matched-vs-audit tier counts, scoped to the PD coverage window.

    PD-side rows (tiers other than impact_only / no_pd_coverage) are counted only
    when their ``pd_date`` falls inside the parsed coverage window. IMPACT-side
    ``impact_only`` rows are already, by construction, inside covered weeks.
    ``no_pd_coverage`` rows are reported separately, not inside the window scope.
    """
    if matches.empty or "tier" not in matches.columns:
        return "_(no gold matches available)_"

    start, end = _coverage_window(coverage)
    work = matches.copy()
    for col in ("tier", "pd_date"):
        if col not in work.columns:
            work[col] = ""

    def _in_window(row: pd.Series) -> bool:
        if not (start and end):
            return True  # no window on record -> do not exclude anything
        tier = str(row.get("tier", "")).strip()
        if tier in ("impact_only",):
            return True  # IMPACT-only rows are already scoped to covered weeks
        if tier == "no_pd_coverage":
            return False
        pd_date = str(row.get("pd_date", "")).strip()
        if not pd_date:
            return False
        return start <= pd_date <= end

    scoped = work[work.apply(_in_window, axis=1)]
    order = [t for t in schema.TIERS if t != "no_pd_coverage"]
    counts = scoped["tier"].value_counts()
    plain_labels = {
        "matched": "Matched in both records",
        "probable": "Probable match (a person still needs to confirm)",
        "pd_only_injury": "In police log only - someone was injured",
        "pd_only_pdo": "In police log only - property damage only",
        "pd_only_nonreportable": "In police log only - no state report required by law",
        "pd_only_recent": "Too recent to judge",
        "impact_only": "In state records only (no police log entry that week)",
    }
    headers = ["What we found", "Count"]
    rows = [
        [plain_labels.get(t, t), str(int(counts.get(t, 0)))]
        for t in order
        if int(counts.get(t, 0)) > 0
    ]
    if not rows:
        return "_(no PD entries inside the parsed coverage window)_"
    rows.append(["**Total (in the weeks we have logs for)**", f"**{int(scoped.shape[0])}**"])
    table = _md_table(headers, rows)

    # Scope reconciliation: readers will compare this town-wide injury-gap count
    # with the four-intersection number used in the infographic and letter. The
    # verified/under-review split comes from the review queue's machine pre-check
    # (impact_within_1day == 0 means no state record within a day, town-wide).
    gap_total = int(counts.get("pd_only_injury", 0))
    if "zone" in scoped.columns and gap_total:
        gap_zone = int(
            ((scoped["tier"] == "pd_only_injury") & (scoped["zone"].str.strip() != "")).sum()
        )
        line = (
            f"\n\nOf the {gap_total} police-log injury crashes with no state "
            f"record found, {gap_zone} happened at the four Route 3A "
            f"intersections this report covers; the rest are spread across "
            f"the whole town."
        )
        queue_path = schema.DATA_DIR / "review_queue.csv"
        if queue_path.exists():
            queue = pd.read_csv(queue_path, dtype=str).fillna("")
            zone_gaps = queue[
                (queue["tier"] == "pd_only_injury") & (queue["zone"].str.strip() != "")
            ]
            if len(zone_gaps):
                zero = int((zone_gaps["impact_within_1day"] == "0").sum())
                pending = len(zone_gaps) - zero
                line += (
                    f" For {zero} of the {len(zone_gaps)} intersection cases, no "
                    f"state record exists within a day of the crash anywhere in "
                    f"town; the other {pending} have nearby records still being "
                    f"checked by hand before any conclusion is drawn."
                )
        table += line

    # Honesty guard: if the matcher produced no two-sided links at all, say so. An
    # all-`pd_only` table is an upstream matching signal, not a clean reconciliation.
    two_sided = int(counts.get("matched", 0)) + int(counts.get("probable", 0))
    if two_sided == 0:
        table += (
            "\n\n_Note: this snapshot produced no `matched` or `probable` two-sided "
            "links, so every in-window PD entry is currently one-sided. That points to "
            "an upstream matching or coverage-window issue (verify the PD report-id "
            "join and the coverage manifest dates) rather than a completed audit; the "
            "counts above should not be read as confirmed missing crashes._"
        )
    return table


def _caveats(snapshot: dict, coverage: pd.DataFrame, snapshot_date: str) -> str:
    """Data-source citations, snapshot date, coverage window, and the open-year caveat."""
    town_where = str(snapshot.get("town_where", schema.TOWN_WHERE)).strip()
    window = _coverage_window_text(coverage)
    lines = [
        "- **Crash records:** MassDOT IMPACT crash database "
        f"(query `where={town_where or schema.TOWN_WHERE}`), snapshot dated "
        f"{snapshot_date or 'unknown'}.",
        "- **Police response records:** Scituate Police Department weekly dispatch logs.",
        f"- **PD coverage window (parsed weeks):** {window}. Weeks outside this window "
        "are excluded from the matched-vs-audit comparison.",
        "- **Open-year caveat:** 2021 and later records are preliminary and subject to "
        "change, per MassDOT's disclaimer on open crash years. Counts for those years "
        "may rise or fall as reports are finalized.",
        "- **Privacy:** this exhibit reports aggregate counts only. Row-level injury "
        "detail is never published; it lives only in the internal reference receipts.",
    ]
    return "\n".join(lines)


def _report_footer(snapshot_date: str, coverage: pd.DataFrame) -> str:
    """Shared footer: generated date, snapshot date, coverage window, methodology, sources."""
    generated = date.today().isoformat()
    window = _coverage_window_text(coverage)
    source_lines = [f"- [{label}]({url})" for label, url in CITATIONS[:3]]
    return "\n".join(
        [
            "---",
            "",
            f"_Generated {generated}. IMPACT snapshot: {snapshot_date or 'unknown'}. "
            f"PD coverage window: {window}._",
            "",
            METHODOLOGY_ONE_LINER,
            "",
            "**Primary sources:** MassDOT IMPACT crash database; Scituate PD weekly "
            "dispatch logs; MassGIS property tax parcels. Full countermeasure and "
            "jurisdiction citations appear in the recommendations report.",
        ]
    )


def build_summary(
    zone_summary: pd.DataFrame,
    matches: pd.DataFrame,
    coverage: pd.DataFrame,
    snapshot: dict,
    template: str,
) -> str:
    """Render report 1 (Select Board summary) markdown text."""
    snapshot_date = _snapshot_date(snapshot, matches)
    values = {
        "crashes_by_year_table": _crashes_by_year_table(zone_summary),
        "severity_mix_table": _severity_mix_table(zone_summary),
        "worst_outcomes": _worst_outcomes(zone_summary),
        "match_status_table": _match_status_table(matches, coverage),
        "caveats": _caveats(snapshot, coverage, snapshot_date),
        "footer": _report_footer(snapshot_date, coverage),
    }
    return _fill(template, values)


# ---------------------------------------------------------------- report 2: receipts


RECEIPT_COLUMNS = [
    "zone",
    "pd_date",
    "pd_time",
    "pd_subtype",
    "pd_location",
    "pd_source_url",
    "crash_numb",
    "crash_rpt_ids",
    "rmv_doc_ids",
    "crash_status",
    "match_method",
    "score",
    "tier",
]

RECEIPT_HEADERS = [
    "PD date",
    "PD time",
    "PD subtype",
    "PD location",
    "Source PDF",
    "IMPACT CRASH_NUMB",
    "CRASH_RPT_IDS",
    "RMV_DOC_IDS",
    "CRASH_STATUS",
    "Match method",
    "Score",
    "Tier",
]


def _pd_source_url_lookup(pd_sources: pd.DataFrame) -> dict[str, str]:
    """Map a PD source-file basename to its source PDF URL.

    ``pd_log_sources.csv`` keys on a path (``file``); ``mva`` rows carry only the
    basename in ``source_file``. Key the lookup by basename so either joins.
    """
    lookup: dict[str, str] = {}
    if pd_sources.empty or "file" not in pd_sources.columns:
        return lookup
    url_col = "source_url" if "source_url" in pd_sources.columns else None
    if url_col is None:
        return lookup
    for _, row in pd_sources.iterrows():
        file_val = str(row.get("file", "")).strip()
        url_val = str(row.get(url_col, "")).strip()
        if not file_val or not url_val:
            continue
        base = Path(file_val).name
        lookup.setdefault(base, url_val)
    return lookup


def _receipt_source_url(pd_source_files: str, lookup: dict[str, str]) -> str:
    """Resolve a receipt row's source PDF URL from its (possibly comma-joined) files."""
    if not pd_source_files:
        return ""
    for token in str(pd_source_files).split(","):
        base = Path(token.strip()).name
        if base in lookup:
            return lookup[base]
    return ""


def build_receipts(
    discrepancies: pd.DataFrame,
    pd_sources: pd.DataFrame,
    source_file_by_row: dict[str, str],
) -> pd.DataFrame:
    """Build the receipts table (one row per crash/incident), grouped/sorted.

    Grouped by zone (the four corridor zones first, then any other/blank zone),
    then chronological by the best available date (pd_date, else impact_date).
    ``source_file_by_row`` maps ``pd_row_id`` -> the PD entry's source_file(s), so
    the receipt can cite the source PDF URL.
    """
    if discrepancies.empty:
        return pd.DataFrame(columns=RECEIPT_COLUMNS)

    work = discrepancies.copy()
    for col in schema.DISCREPANCY_COLUMNS:
        if col not in work.columns:
            work[col] = ""
    url_lookup = _pd_source_url_lookup(pd_sources)

    def _source_url(row: pd.Series) -> str:
        row_id = str(row.get("pd_row_id", "")).strip()
        files = source_file_by_row.get(row_id, "")
        return _receipt_source_url(files, url_lookup)

    def _sort_date(row: pd.Series) -> str:
        return str(row.get("pd_date", "")).strip() or str(row.get("impact_date", "")).strip()

    def _zone_rank(zone: str) -> int:
        z = str(zone).strip()
        return ZONE_ORDER.index(z) if z in ZONE_ORDER else len(ZONE_ORDER)

    work["_pd_source_url"] = work.apply(_source_url, axis=1)
    work["_sort_date"] = work.apply(_sort_date, axis=1)
    work["_zone_rank"] = work["zone"].map(_zone_rank)
    work["_zone_label"] = work["zone"].map(lambda z: str(z).strip() or "(unzoned / town-wide)")

    work = work.sort_values(
        by=["_zone_rank", "_zone_label", "_sort_date", "pd_time", "pd_row_id"],
        kind="stable",
    ).reset_index(drop=True)

    out = pd.DataFrame(
        {
            "zone": work["_zone_label"],
            "pd_date": work["pd_date"],
            "pd_time": work["pd_time"],
            "pd_subtype": work["pd_subtype"],
            "pd_location": work["pd_location"],
            "pd_source_url": work["_pd_source_url"],
            "crash_numb": work["crash_numb"],
            "crash_rpt_ids": work["crash_rpt_ids"],
            "rmv_doc_ids": work["rmv_doc_ids"],
            "crash_status": work["crash_status"],
            "match_method": work["match_method"],
            "score": work["score"],
            "tier": work["tier"],
        }
    )
    return out[RECEIPT_COLUMNS]


def _receipts_body(receipts: pd.DataFrame) -> str:
    """Render the receipts table grouped by zone into markdown sections."""
    if receipts.empty:
        return "_(no receipts: the gold discrepancies table is empty)_"
    sections: list[str] = []
    for zone_label in _ordered_zone_labels(receipts["zone"].tolist()):
        zdf = receipts[receipts["zone"] == zone_label]
        rows = [
            [
                r["pd_date"],
                r["pd_time"],
                r["pd_subtype"],
                r["pd_location"],
                _url_cell(r["pd_source_url"]),
                r["crash_numb"],
                r["crash_rpt_ids"],
                r["rmv_doc_ids"],
                r["crash_status"],
                r["match_method"],
                r["score"],
                r["tier"],
            ]
            for _, r in zdf.iterrows()
        ]
        sections.append(f"### {zone_label} ({len(zdf)} records)\n\n" + _md_table(RECEIPT_HEADERS, rows))
    return "\n\n".join(sections)


def _ordered_zone_labels(labels: list[str]) -> list[str]:
    """Corridor zones first (north to south), then any others in first-seen order."""
    seen: list[str] = []
    for label in labels:
        if label not in seen:
            seen.append(label)
    corridor = [z for z in ZONE_ORDER if z in seen]
    others = [z for z in seen if z not in ZONE_ORDER]
    return corridor + others


def _url_cell(url: str) -> str:
    url = str(url).strip()
    return f"[PDF]({url})" if url else ""


def build_receipts_report(
    discrepancies: pd.DataFrame,
    pd_sources: pd.DataFrame,
    source_file_by_row: dict[str, str],
    snapshot: dict,
    matches: pd.DataFrame,
    coverage: pd.DataFrame,
    template: str,
) -> tuple[str, pd.DataFrame]:
    """Render report 2 (receipts) markdown and return (markdown, receipts_frame)."""
    receipts = build_receipts(discrepancies, pd_sources, source_file_by_row)
    snapshot_date = _snapshot_date(snapshot, matches)
    values = {
        "receipts_body": _receipts_body(receipts),
        "footer": _report_footer(snapshot_date, coverage),
    }
    return _fill(template, values), receipts


# ---------------------------------------------------------------- report 3: recommendations


def _feasibility_read(row: pd.Series) -> str:
    """One-line roundabout land-take feasibility read for a parcel."""
    publicly_owned = str(row.get("publicly_owned", "")).strip().lower() in ("true", "1", "yes")
    residential = str(row.get("residential", "")).strip().lower() in ("true", "1", "yes")
    use_desc = str(row.get("use_desc", "")).strip().lower()
    is_vacant = "vacant" in use_desc or "undevelopable" in use_desc or "developable land" in use_desc
    if publicly_owned:
        return "Publicly owned (most acquirable)"
    if is_vacant:
        return "Vacant / undevelopable (acquirable)"
    if residential:
        return "Residential dwelling (hardest to take)"
    return "Private, non-residential (case by case)"


def _parcel_feasibility(parcels: pd.DataFrame) -> str:
    """Per-intersection parcel-ownership table with a feasibility read, from parcels_zones.

    Degrades gracefully: an absent/empty parcels frame yields an explanatory note so
    the recommendations report still renders.
    """
    if parcels.empty:
        return (
            "_Parcel data (`data/parcels_zones.csv`) is not available in this build, so "
            "the per-intersection land-take feasibility read is omitted. Run "
            "`ingest/fetch_parcels.py` to populate it._"
        )
    work = parcels.copy()
    for col in schema.PARCEL_COLUMNS:
        if col not in work.columns:
            work[col] = ""
    work["_dist"] = pd.to_numeric(work.get("dist_ft", ""), errors="coerce")

    sections: list[str] = []
    headers = [
        "Parcel (site address)",
        "Owner",
        "Use",
        "Dist. (ft)",
        "Acres",
        "Land-take read",
    ]
    present = [z for z in ZONE_ORDER if z in set(work["zone"])]
    present += [z for z in work["zone"].unique() if z and z not in present]
    for zone in present:
        zdf = work[work["zone"] == zone].sort_values(by="_dist", kind="stable")
        rows = [
            [
                str(r.get("site_addr", "")).strip() or "(no address)",
                str(r.get("owner", "")).strip(),
                str(r.get("use_desc", "")).strip(),
                _fmt_dist(r.get("dist_ft", "")),
                str(r.get("lot_size_acres", "")).strip(),
                _feasibility_read(r),
            ]
            for _, r in zdf.iterrows()
        ]
        public_n = int(zdf.apply(lambda r: _feasibility_read(r).startswith("Publicly"), axis=1).sum())
        acquirable_n = int(
            zdf.apply(
                lambda r: _feasibility_read(r).startswith(("Publicly", "Vacant")), axis=1
            ).sum()
        )
        note = (
            f"_{zone} x 3A: {len(zdf)} nearby parcels, {public_n} publicly owned, "
            f"{acquirable_n} publicly owned or vacant/undevelopable (the acquirable "
            f"corners a roundabout footprint could draw from)._"
        )
        sections.append(f"### {zone} x 3A\n\n" + _md_table(headers, rows) + "\n\n" + note)
    return "\n\n".join(sections)


def _fmt_dist(value: object) -> str:
    text = str(value).strip()
    if not text:
        return ""
    try:
        return str(int(round(float(text))))
    except ValueError:
        return text


def _sources_section() -> str:
    return "\n".join(f"- [{label}]({url})" for label, url in CITATIONS)


def build_recommendations(
    parcels: pd.DataFrame,
    snapshot: dict,
    matches: pd.DataFrame,
    coverage: pd.DataFrame,
    template: str,
) -> str:
    """Render report 3 (recommendations) markdown text."""
    snapshot_date = _snapshot_date(snapshot, matches)
    values = {
        "jurisdiction_finding": JURISDICTION_FINDING,
        "parcel_feasibility": _parcel_feasibility(parcels),
        "injury_gap_line": _injury_gap_line(matches),
        "sources": _sources_section(),
        "footer": _report_footer(snapshot_date, coverage),
    }
    return _fill(template, values)


def _injury_gap_line(matches: pd.DataFrame) -> str:
    """One sentence stating the injury-gap finding with numbers derived from the
    gold tables, so every document cites the same figures."""
    if matches.empty or "tier" not in matches.columns:
        return (
            "Injury crashes that Scituate officers responded to have no state "
            "record we could find"
        )
    gaps = matches[matches["tier"] == "pd_only_injury"]
    zone_n = int((gaps["zone"].str.strip() != "").sum()) if "zone" in gaps.columns else 0
    total_n = len(gaps)
    return (
        f"{_count_word(zone_n).capitalize()} injury crashes at these four "
        f"intersections ({total_n} town-wide across the years with surviving "
        f"logs) that Scituate officers responded to have no state record we "
        f"could find"
    )


_COUNT_WORDS = {2: "two", 3: "three", 4: "four", 5: "five", 6: "six",
                7: "seven", 8: "eight", 9: "nine"}


def _count_word(n: int) -> str:
    return _COUNT_WORDS.get(n, str(n))


# ---------------------------------------------------------------- orchestration


def _load_template(name: str, templates_dir: Path) -> str:
    path = templates_dir / name
    return path.read_text(encoding="utf-8")


def _source_file_by_row(matches: pd.DataFrame, mva: pd.DataFrame) -> dict[str, str]:
    """Map pd_row_id -> source_file(s). Prefers the mva frame; falls back to nothing.

    The gold match rows do not carry the PD source_file, so the receipts URL join
    needs the mva incidents frame (row_id -> source_file). When mva is unavailable
    the receipts still render, just without source PDF links.
    """
    lookup: dict[str, str] = {}
    if mva is None or mva.empty or "row_id" not in mva.columns:
        return lookup
    src_col = "source_file" if "source_file" in mva.columns else None
    if src_col is None:
        return lookup
    for _, row in mva.iterrows():
        row_id = str(row.get("row_id", "")).strip()
        source = str(row.get(src_col, "")).strip()
        if row_id and source:
            lookup[row_id] = source
    return lookup


def build_all_reports(
    *,
    matches: pd.DataFrame,
    discrepancies: pd.DataFrame,
    zone_summary: pd.DataFrame,
    coverage: pd.DataFrame,
    parcels: pd.DataFrame,
    snapshot: dict,
    pd_sources: pd.DataFrame,
    mva: pd.DataFrame,
    templates_dir: Path,
    reports_dir: Path,
) -> list[Path]:
    """Render and write all three reports (+ receipts.csv). Returns written paths."""
    reports_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []

    summary_md = build_summary(
        zone_summary, matches, coverage, snapshot,
        _load_template("summary.md", templates_dir),
    )
    summary_out = reports_dir / "01-select-board-summary.md"
    summary_out.write_text(summary_md, encoding="utf-8")
    written.append(summary_out)

    source_file_by_row = _source_file_by_row(matches, mva)
    receipts_md, receipts_frame = build_receipts_report(
        discrepancies, pd_sources, source_file_by_row, snapshot, matches, coverage,
        _load_template("receipts.md", templates_dir),
    )
    receipts_out = reports_dir / "02-receipts.md"
    receipts_out.write_text(receipts_md, encoding="utf-8")
    written.append(receipts_out)
    receipts_csv_out = reports_dir / "receipts.csv"
    receipts_frame.to_csv(receipts_csv_out, index=False)
    written.append(receipts_csv_out)

    recommendations_md = build_recommendations(
        parcels, snapshot, matches, coverage,
        _load_template("recommendations.md", templates_dir),
    )
    recommendations_out = reports_dir / "03-recommendations.md"
    recommendations_out.write_text(recommendations_md, encoding="utf-8")
    written.append(recommendations_out)

    return written


def run(templates_dir: Path = TEMPLATES_DIR, reports_dir: Path = schema.REPORTS_DIR) -> int:
    """Load the local inputs and write the three reports. Returns a process exit code."""
    matches = _read_csv(GOLD_MATCHES_CSV)
    discrepancies = _read_csv(GOLD_DISCREPANCIES_CSV)
    zone_summary = _read_csv(GOLD_ZONE_SUMMARY_CSV)
    coverage = _read_csv(PD_COVERAGE_CSV)
    parcels = _read_csv(PARCELS_ZONES_CSV)
    pd_sources = _read_csv(PD_LOG_SOURCES_CSV)
    mva = _read_csv(schema.DATA_DIR / "mva_incidents.csv")
    snapshot = _read_snapshot(IMPACT_SNAPSHOT_JSON)

    written = build_all_reports(
        matches=matches,
        discrepancies=discrepancies,
        zone_summary=zone_summary,
        coverage=coverage,
        parcels=parcels,
        snapshot=snapshot,
        pd_sources=pd_sources,
        mva=mva,
        templates_dir=templates_dir,
        reports_dir=reports_dir,
    )
    for path in written:
        print(f"[build_reports] wrote {path}")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    return run()


if __name__ == "__main__":
    sys.exit(main())
