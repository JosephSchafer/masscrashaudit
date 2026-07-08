"""Location string normalization and street-name aliasing (module A).

The public entry point is :func:`normalize_location`, which turns a raw PD-log or
IMPACT location string into a canonical, comparable form. The fixed pipeline is:

    uppercase
    -> strip a leading ``Location:`` / ``Vicinity of:`` / ``Location/Address:`` label
    -> strip bracketed premise codes ``[SCI 551]``
    -> normalize intersection separators (``+`` and ``/`` both become `` / ``)
    -> strip route-designator tokens (``Rte 3A``, ``Rte SR3A N``, ``Rte 800``, ``Rte 1 S``)
    -> strip remaining punctuation (keeping ``/`` and the hyphen in ``MA-3A``)
    -> expand street suffixes (RD -> ROAD, HWY -> HIGHWAY, ...)
    -> apply the alias map (longest raw_pattern first)
    -> collapse whitespace

The suffix map and the generic-token set are properties of this module (they are
described in CONTRACTS.md but are not importable schema constants), so they are
defined here rather than in ``crashlib.schema``.
"""
from __future__ import annotations

import csv
import re
from pathlib import Path

from crashlib import schema

# Suffix expansion map, applied as whole-word substitutions after route-token
# stripping and before aliasing. Order does not matter (each key is a distinct word).
SUFFIX_EXPANSIONS: dict[str, str] = {
    "RD": "ROAD",
    "ST": "STREET",
    "AVE": "AVENUE",
    "HWY": "HIGHWAY",
    "PKWY": "PARKWAY",
    "LN": "LANE",
    "DR": "DRIVE",
    "CT": "COURT",
}

# Tokens excluded from :func:`tokenize` -- generic suffixes and directions that
# carry no discriminating signal when comparing two street names.
GENERIC_TOKENS: frozenset[str] = frozenset(
    {
        "ROAD",
        "STREET",
        "HIGHWAY",
        "AVENUE",
        "LANE",
        "DRIVE",
        "COURT",
        "PARKWAY",
        "WAY",
        "NORTH",
        "SOUTH",
        "EAST",
        "WEST",
        "N",
        "S",
        "E",
        "W",
        "OF",
        "THE",
    }
)

# Intersection separator once normalized.
SEP = " / "

# Location-label prefixes that appear at the very start of a raw line.
_LABEL_RE = re.compile(
    r"^\s*(?:LOCATION/ADDRESS|VICINITY OF|LOCATION|ADDRESS)\s*:\s*",
    re.IGNORECASE,
)

# Bracketed premise codes, e.g. ``[SCI 551]`` or ``[ SCI 380 ]``.
_PREMISE_RE = re.compile(r"\[[^\]]*\]")

# Route-annotation run following the abbreviation ``Rte`` / ``RT``. A designator
# token is a state-route code (SR3A, 3A, MA-3A), a bare number (800, 1), or a single
# direction letter (N/S/E/W). We consume ``Rte`` plus zero-or-more such tokens.
#
# The designator alternatives are ordered longest-first so ``SR3A`` is not mis-split
# into ``S`` + ``R3A``, and each is anchored by a trailing boundary (whitespace,
# ``/``, or end) so ``[NSEW]`` never bites the first letter of ``SR3A`` and a route
# letter is never taken from the middle of a real word.
#
# We deliberately do NOT treat the spelled-out word ``ROUTE`` as a route keyword:
# every 3A alias collapses to the canonical primary-street name ``ROUTE 3A``, which
# must survive as the street itself (the ``assign_zone`` contract compares against it).
# Real IMPACT/PD route noise is always the abbreviated ``Rte`` / ``RT`` form.
#
#   Rte 3A            -> ""
#   Rte SR3A N        -> ""
#   Rte 800           -> ""
#   Rte 1 S           -> ""
#   Rte 2 W           -> ""
#   Rte               -> ""   (bare)
_ROUTE_DESIGNATOR = (
    r"(?:(?:SR|MA|US|RT|RTE)-?\d+[A-Z]?|\d+[A-Z]?|[NSEW])(?=\s|/|$)"
)
_ROUTE_TOKEN_RE = re.compile(
    r"\b(?:RTE|RT)\b(?:\s+" + _ROUTE_DESIGNATOR + r")*",
)

# Word-boundary suffix replacement is built once from SUFFIX_EXPANSIONS.
_SUFFIX_RE = re.compile(
    r"\b(" + "|".join(sorted(SUFFIX_EXPANSIONS, key=len, reverse=True)) + r")\b"
)

# Punctuation to drop entirely. We keep ``/`` (intersection separator) and ``-``
# (needed by the ``MA-3A`` alias). Everything else that is not a word char or space
# is removed. The ``+`` has already been converted to `` / `` by this stage.
_DROP_PUNCT_RE = re.compile(r"[^\w\s/-]+")

_WS_RE = re.compile(r"\s+")


def load_aliases(path: str | Path = schema.ALIASES_CSV) -> list[tuple[str, str]]:
    """Load ``(raw_pattern, canonical)`` alias pairs, longest raw_pattern first.

    Each ``raw_pattern`` is defensively suffix-expanded and whitespace-collapsed so
    the CSV can be authored in either abbreviated or expanded form. Longest-first
    ordering ensures a more specific pattern wins over a shorter prefix of it.
    """
    pairs: list[tuple[str, str]] = []
    with open(path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            raw = _expand_suffixes(_normalize_ws(str(row["raw_pattern"]).upper()))
            canonical = _normalize_ws(str(row["canonical"]).upper())
            if raw:
                pairs.append((raw, canonical))
    pairs.sort(key=lambda pair: len(pair[0]), reverse=True)
    return pairs


def _normalize_ws(text: str) -> str:
    """Collapse internal whitespace runs to single spaces and strip the ends."""
    return _WS_RE.sub(" ", text).strip()


def _expand_suffixes(text: str) -> str:
    """Expand abbreviated street suffixes as whole words (RD -> ROAD, ...).

    A suffix is only expanded when it is NOT the first word of an intersection
    segment: a suffix always follows the street name, so a leading ``ST`` is
    ``SAINT`` (``ST MARYS``), not ``STREET``, and is left alone.
    """
    segments = text.split("/")
    expanded_segments: list[str] = []
    for segment in segments:
        words = segment.split()
        if len(words) > 1:
            head, tail = words[0], words[1:]
            tail = [
                SUFFIX_EXPANSIONS.get(word, word) if _SUFFIX_RE.fullmatch(word) else word
                for word in tail
            ]
            words = [head, *tail]
        expanded_segments.append(" ".join(words))
    return "/".join(expanded_segments)


def _apply_aliases(text: str, aliases: list[tuple[str, str]]) -> str:
    """Apply alias substitutions as whole-token replacements, longest pattern first.

    Each ``raw_pattern`` is matched on word boundaries so ``MA-3A`` inside a larger
    token is not clobbered and ``ROUTE 3A`` matches the standalone phrase. Patterns
    are already suffix-expanded and uppercased by :func:`load_aliases`.
    """
    for raw, canonical in aliases:
        pattern = re.compile(r"(?<!\w)" + re.escape(raw) + r"(?!\w)")
        text = pattern.sub(canonical, text)
    return text


def normalize_location(raw: str, aliases: list[tuple[str, str]]) -> str:
    """Normalize a raw location string to canonical, comparable form.

    See the module docstring for the fixed pipeline. Returns ``""`` for empty or
    whitespace-only input.
    """
    if raw is None:
        return ""
    text = str(raw).upper()

    # Leading location label, then bracketed premise codes.
    text = _LABEL_RE.sub("", text)
    text = _PREMISE_RE.sub(" ", text)

    # Intersection separators: both ``+`` and ``/`` become `` / ``.
    text = text.replace("+", SEP).replace("/", SEP)

    # Strip route-designator runs (``Rte 3A``, ``Rte SR3A N``, ``Rte 800``, ...).
    text = _ROUTE_TOKEN_RE.sub(" ", text)

    # Drop remaining punctuation (keep ``/`` and ``-``), then expand suffixes.
    text = _DROP_PUNCT_RE.sub(" ", text)
    text = _expand_suffixes(text)

    # Apply aliases, then tidy separators and whitespace.
    text = _apply_aliases(text, aliases)
    text = _tidy_separators(text)
    return _normalize_ws(text)


def _tidy_separators(text: str) -> str:
    """Normalize `` / `` separators: collapse repeats, drop empty leading/trailing."""
    parts = [_normalize_ws(part) for part in text.split("/")]
    parts = [part for part in parts if part]
    return SEP.join(parts)


def tokenize(canonical: str) -> set[str]:
    """Return the discriminating word tokens of a canonical string.

    Splits on non-word characters, uppercases, and drops :data:`GENERIC_TOKENS`
    (suffixes and direction words). The hyphen in ``MA-3A`` is treated as a split
    point, yielding ``{"MA", "3A"}`` -- callers that need the whole route token
    should compare on the aliased ``ROUTE 3A`` form instead.
    """
    tokens = re.split(r"[^\w]+", canonical.upper())
    return {tok for tok in tokens if tok and tok not in GENERIC_TOKENS}


def split_intersection(canonical: str) -> list[str]:
    """Split a canonical location on the `` / `` intersection separator.

    Returns the non-empty, whitespace-trimmed street segments in order. A string
    with no separator yields a single-element list.
    """
    return [part.strip() for part in canonical.split("/") if part.strip()]
