"""Parse a Scituate PD weekly dispatch-log PDF into MVA rows + coverage + review.

The internal PDF layout is a stable CentralSquare / IMC "Dispatch Log" used
across 2019-2025. One parser handles every year; the drift lives in file naming
and hosting, not in the page layout.

Layout, verified against the frozen fixtures under ``tests/fixtures/``:

- A header line on every page::

    Dispatch Log  From: MM/DD/YYYY  Thru: MM/DD/YYYY   0000 - 2359  Printed: ...

  The From/Thru dates define the coverage week (never the filename).
- Day sections open with::

    For Date: MM/DD/YYYY - Weekday

  A section runs until the next ``For Date:`` -- it spans page breaks, so the
  "current date" is tracked across pages, not reset per page.
- Entries start with a time line::

    HHMM  <call reason>

  optionally followed by a location line and/or ``Refer To Arrest/Summons:``
  detail lines, up to the next time line or ``For Date:``.
- Motor-vehicle accidents read ``M V A`` with spaces between the letters (the
  PDF text layer splits them); we match whitespace-insensitively. Subtypes:
  ``Personal Injury``, ``Property Damage Only``, ``Paper Exchange Only``, or a
  bare ``M V A -`` which maps to ``Unspecified``.
- Location lines come as ``Location/Address:``, ``Vicinity of:``, or a bare
  ``Location:`` -- or are absent. Bracketed premise codes (``[SCI 551]`` /
  ``[SCI SCI]``) are pulled into ``premise_code`` and stripped from the
  location text. The location line may fall on the *next* page after a page
  break; page footers (``Scituate Police Department Page: N``) and the repeated
  ``Dispatch Log`` header are skipped when looking ahead.

An image-only PDF (zero extractable text) yields no entries and a coverage row
with ``status='unparseable'`` plus a file-level review row.

Pure module: no printing, no filesystem writes beyond reading the given PDF.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta
from pathlib import Path

from pypdf import PdfReader

from crashlib import schema

# ---------------------------------------------------------------- line patterns

# "Dispatch Log  From: 03/04/2024  Thru: 03/10/2024 ..."
_HEADER_RE = re.compile(
    r"Dispatch\s+Log\s+From:\s*(\d{2}/\d{2}/\d{4})\s+Thru:\s*(\d{2}/\d{2}/\d{4})",
    re.IGNORECASE,
)
# "For Date: 03/07/2024  -  Thursday"
_FOR_DATE_RE = re.compile(r"For\s+Date:\s*(\d{2}/\d{2}/\d{4})", re.IGNORECASE)
# Page footer: "Scituate Police Department Page:   7"
_FOOTER_RE = re.compile(r"Scituate\s+Police\s+Department\s+Page:", re.IGNORECASE)
# Column header printed once per page: "Time    Call    Reason"
_COLHEAD_RE = re.compile(r"^\s*Time\s+Call\s+Reason\s*$", re.IGNORECASE)

# Entry time line: leading whitespace, HHMM, whitespace, then the call reason.
_TIME_RE = re.compile(r"^\s*(\d{4})\s+(\S.*?)\s*$")

# Location line: one of three labels, then the address text.
_LOCATION_RE = re.compile(
    r"^\s*(Location/Address|Vicinity of|Location)\s*:\s*(.*?)\s*$",
    re.IGNORECASE,
)
_QUALIFIER_BY_LABEL = {
    "location/address": "address",
    "vicinity of": "vicinity",
    "location": "location",
}

# "M V A" with any whitespace between the letters (the letters split in the PDF).
_MVA_RE = re.compile(r"\bM\s*V\s*A\b", re.IGNORECASE)

# "Refer To Arrest: 24-4926-A-AR" / "Refer To Summons: 19-1439-AR"
_REFER_RE = re.compile(
    r"Refer\s+To\s+(?:Arrest|Summons)\s*:\s*([0-9]{2}-[0-9]+(?:-[A-Z0-9]+)*-AR)",
    re.IGNORECASE,
)

# Bracketed premise code inside a location: "[SCI 551]" or "[SCI SCI]".
_PREMISE_RE = re.compile(r"\[\s*(SCI[^\]]*?)\s*\]", re.IGNORECASE)

# Subtype text -> canonical MVA_SUBTYPES value. Matched case-insensitively.
_SUBTYPE_MAP = {
    "personal injury": "Personal Injury",
    "property damage only": "Property Damage Only",
    "paper exchange only": "Paper Exchange Only",
}


# ---------------------------------------------------------------- helpers


def _iso_date(mmddyyyy: str) -> str:
    """'03/07/2024' -> '2024-03-07'."""
    mm, dd, yyyy = mmddyyyy.split("/")
    return f"{yyyy}-{mm}-{dd}"


def _row_id(source_file: str, page: int, raw_line: str) -> str:
    """sha1(source_file|page|raw_line) truncated to 16 hex chars."""
    key = f"{source_file}|{page}|{raw_line}"
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def _is_noise(line: str) -> bool:
    """Page footers, the repeated header, and the column header are skipped when
    scanning forward for an entry's location line."""
    return bool(
        _FOOTER_RE.search(line)
        or _HEADER_RE.search(line)
        or _COLHEAD_RE.match(line)
        or _FOR_DATE_RE.search(line)
        or not line.strip()
    )


def _classify_subtype(reason: str) -> str | None:
    """Return the MVA subtype for a call reason, or None if it is not an MVA.

    The reason has ``M V A`` (spaced). Text after the first '-' selects the
    subtype; a bare ``M V A -`` (or ``M V A`` with no known subtype) is
    'Unspecified'.
    """
    if not _MVA_RE.search(reason):
        return None
    tail = reason.split("-", 1)[1].lower() if "-" in reason else ""
    for needle, value in _SUBTYPE_MAP.items():
        if needle in tail:
            return value
    return "Unspecified"


def _parse_location(line: str) -> tuple[str, str, str]:
    """Parse a location line -> (qualifier, location_raw, premise_code).

    Strips the bracketed premise code out of the address text. The first
    premise code found becomes ``premise_code`` (e.g. 'SCI 551').
    """
    match = _LOCATION_RE.match(line)
    if not match:
        return "none", "", ""
    label = match.group(1).strip().lower()
    qualifier = _QUALIFIER_BY_LABEL.get(label, "location")
    text = match.group(2)

    premise = ""
    premise_match = _PREMISE_RE.search(text)
    if premise_match:
        premise = re.sub(r"\s+", " ", premise_match.group(1)).strip()
    location_raw = _PREMISE_RE.sub(" ", text)
    location_raw = re.sub(r"\s+", " ", location_raw).strip()
    return qualifier, location_raw, premise


def _read_lines(pdf_path: str | Path) -> list[tuple[int, str]]:
    """Flatten the PDF into (page_number, line) tuples in reading order.

    Page numbers are 1-indexed to match the human-facing 'Page: N' footer and
    the ``page`` column contract.
    """
    reader = PdfReader(str(pdf_path))
    lines: list[tuple[int, str]] = []
    for page_index, page in enumerate(reader.pages):
        text = page.extract_text() or ""
        for line in text.split("\n"):
            lines.append((page_index + 1, line))
    return lines


# ---------------------------------------------------------------- public API


def parse_log_pdf(pdf_path: str | Path) -> dict:
    """Parse one dispatch-log PDF.

    Returns a dict with keys:
      - ``entries``: list[dict] of MVA rows (schema.MVA_COLUMNS, fully filled,
        including ``source_file`` and ``page``).
      - ``coverage``: dict (schema.COVERAGE_COLUMNS) for this file.
      - ``review``: list[dict] (schema.REVIEW_COLUMNS) of anomalies.

    An image-only PDF (no extractable text) produces zero entries, a coverage
    row with ``status='unparseable'``, and a single file-level review row.
    """
    source_file = Path(pdf_path).name
    lines = _read_lines(pdf_path)

    entries: list[dict] = []
    review: list[dict] = []

    week_start = ""
    week_end = ""
    current_date = ""  # ISO, carried across pages until the next For Date
    parsed_row_count = 0  # every entry (all call types), for coverage
    any_text = any(line.strip() for _, line in lines)

    for index, (page, line) in enumerate(lines):
        header_match = _HEADER_RE.search(line)
        if header_match and not week_start:
            week_start = _iso_date(header_match.group(1))
            week_end = _iso_date(header_match.group(2))
            continue
        if header_match:
            continue

        for_date_match = _FOR_DATE_RE.search(line)
        if for_date_match:
            current_date = _iso_date(for_date_match.group(1))
            continue

        time_match = _TIME_RE.match(line)
        if not time_match:
            continue
        hh, mm = time_match.group(1)[:2], time_match.group(1)[2:]
        if not (0 <= int(hh) <= 23 and 0 <= int(mm) <= 59):
            continue  # a 4-digit run that is not a real time

        # This is an entry (any call type).
        parsed_row_count += 1
        reason = time_match.group(2)
        subtype = _classify_subtype(reason)
        if subtype is None:
            continue  # not an MVA; counted for coverage only

        qualifier, location_raw, premise_code, refer_to = _scan_entry_details(
            lines, index
        )

        row_id = _row_id(source_file, page, line)
        entry = {
            "row_id": row_id,
            "date": current_date,
            "time": time_match.group(1),
            "call_type": reason,
            "mva_subtype": subtype,
            "location_raw": location_raw,
            "location_qualifier": qualifier,
            "premise_code": premise_code,
            "refer_to_case": refer_to,
            "source_file": source_file,
            "page": page,
        }
        entries.append(entry)

        if not current_date:
            review.append(
                {
                    "row_id": row_id,
                    "source_file": source_file,
                    "page": page,
                    "reason": "mva_before_for_date",
                    "raw_text": line.strip(),
                }
            )

    # Header-typo guard: the town has printed impossible Thru dates (observed:
    # '04/23/2027' on the 2023-04-17 log). A dispatch log spans 7-9 days; clamp
    # anything longer than 14 to week_start + 6 and flag it for review.
    if week_start and week_end:
        try:
            start_dt = datetime.strptime(week_start, "%Y-%m-%d")
            end_dt = datetime.strptime(week_end, "%Y-%m-%d")
            span = (end_dt - start_dt).days
            if span < 0 or span > 14:
                clamped = start_dt + timedelta(days=6)
                review.append(
                    {
                        "row_id": _row_id(source_file, 0, f"<header-span:{week_end}>"),
                        "source_file": source_file,
                        "page": 0,
                        "reason": "implausible_thru_date_clamped",
                        "raw_text": f"From {week_start} Thru {week_end} (span {span}d); "
                        f"week_end clamped to {clamped.strftime('%Y-%m-%d')}",
                    }
                )
                week_end = clamped.strftime("%Y-%m-%d")
        except ValueError:
            pass

    status = "parsed" if any_text else "unparseable"
    if not any_text:
        review.append(
            {
                "row_id": _row_id(source_file, 0, "<no-text>"),
                "source_file": source_file,
                "page": 0,
                "reason": "image_only_pdf_no_text",
                "raw_text": "",
            }
        )

    coverage = {
        "week_start": week_start,
        "week_end": week_end,
        "source_file": source_file,
        "parsed_row_count": parsed_row_count,
        "mva_count": len(entries),
        "status": status,
    }
    return {"entries": entries, "coverage": coverage, "review": review}


def _scan_entry_details(
    lines: list[tuple[int, str]], time_index: int
) -> tuple[str, str, str, str]:
    """Scan the lines of one entry (after its time line) for a location and a
    Refer To case number.

    An entry runs from the line after its time line up to the next time line or
    the next ``For Date:``. Page footers, the repeated header, and the column
    header (which interleave across page breaks) are skipped, so a location line
    on the *next* page is still attached to this entry.

    Returns (qualifier, location_raw, premise_code, refer_to_case). When no
    location line is present: ('none', '', '', <refer_to or ''>).
    """
    qualifier, location_raw, premise_code = "none", "", ""
    refer_to = ""
    found_location = False

    for _, line in lines[time_index + 1 :]:
        if _FOR_DATE_RE.search(line):
            break
        if _is_noise(line):
            continue
        # A real time line ends this entry.
        time_match = _TIME_RE.match(line)
        if time_match:
            hh, mm = time_match.group(1)[:2], time_match.group(1)[2:]
            if 0 <= int(hh) <= 23 and 0 <= int(mm) <= 59:
                break

        if not found_location:
            loc_qualifier, loc_raw, loc_premise = _parse_location(line)
            if loc_qualifier != "none":
                qualifier, location_raw, premise_code = (
                    loc_qualifier,
                    loc_raw,
                    loc_premise,
                )
                found_location = True
                continue

        refer_match = _REFER_RE.search(line)
        if refer_match and not refer_to:
            refer_to = refer_match.group(1).upper()

    return qualifier, location_raw, premise_code, refer_to
