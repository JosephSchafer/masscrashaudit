"""Tests for crashlib.normalize (module A)."""
from __future__ import annotations

import pytest

from crashlib.normalize import (
    GENERIC_TOKENS,
    SUFFIX_EXPANSIONS,
    load_aliases,
    normalize_location,
    split_intersection,
    tokenize,
)


@pytest.fixture(scope="module")
def aliases():
    return load_aliases()


# ---------------------------------------------------------------- load_aliases


def test_load_aliases_longest_first(aliases):
    lengths = [len(raw) for raw, _ in aliases]
    assert lengths == sorted(lengths, reverse=True)


def test_load_aliases_expands_and_uppercases_patterns(aliases):
    # The MAPLE AVE -> MAPLE STREET rule: the CSV pattern is defensively
    # suffix-expanded to MAPLE AVENUE on load.
    raws = [raw for raw, _ in aliases]
    assert "MAPLE AVENUE" in raws
    assert all(raw == raw.upper() for raw, _ in aliases)


def test_load_aliases_all_3a_variants_map_to_route_3a(aliases):
    amap = dict(aliases)
    for raw in ("CHIEF JUSTICE CUSHING HIGHWAY", "CJC HIGHWAY", "MA-3A", "MA 3A", "RTE 3A"):
        assert amap[raw] == "ROUTE 3A", raw


# ---------------------------------------------------------------- verbatim inputs

# Each real-world input mapped to its expected canonical form.
VERBATIM_CASES = [
    (" [SCI 551] CHIEF JUSTICE CUSHING HWY", "ROUTE 3A"),
    ("CHIEF JUSTICE CUSHING HWY + BOOTH HILL RD", "ROUTE 3A / BOOTH HILL ROAD"),
    (
        " CHIEF JUSTICE CUSHING HIGHWAY Rte SR3A N  / BOOTH HILL ROAD",
        "ROUTE 3A / BOOTH HILL ROAD",
    ),
    (
        " MA-3A Rte 1 S  / Booth Hill Rd Rte 2 W  / Booth Hill Rd Rte 1 E",
        "ROUTE 3A / BOOTH HILL ROAD / BOOTH HILL ROAD",
    ),
    ("CHIEF JUSTICE CUSHING HWY Rte 800 / MANN LOT RD", "ROUTE 3A / MANN LOT ROAD"),
    ("Location: ST MARYS PARKING LOT", "ST MARYS PARKING LOT"),
]


@pytest.mark.parametrize("raw,expected", VERBATIM_CASES)
def test_normalize_location_verbatim(aliases, raw, expected):
    assert normalize_location(raw, aliases) == expected


# ---------------------------------------------------------------- premise / labels


def test_strip_premise_code(aliases):
    assert normalize_location("[SCI 380] FRONT STREET", aliases) == "FRONT STREET"


@pytest.mark.parametrize(
    "label",
    ["Location/Address:", "Vicinity of:", "Location:", "Address:"],
)
def test_strip_location_label(aliases, label):
    assert normalize_location(f"{label} FRONT ST", aliases) == "FRONT STREET"


# ---------------------------------------------------------------- separators


def test_plus_and_slash_both_become_separator(aliases):
    plus = normalize_location("FRONT ST + JERICHO RD", aliases)
    slash = normalize_location("FRONT ST / JERICHO RD", aliases)
    assert plus == slash == "FRONT STREET / JERICHO ROAD"


def test_empty_and_whitespace_input(aliases):
    assert normalize_location("", aliases) == ""
    assert normalize_location("   ", aliases) == ""
    assert normalize_location(None, aliases) == ""  # type: ignore[arg-type]


# ---------------------------------------------------------------- suffix expansion


@pytest.mark.parametrize(
    "abbrev,full",
    list(SUFFIX_EXPANSIONS.items()),
)
def test_each_suffix_expands_in_tail_position(aliases, abbrev, full):
    assert normalize_location(f"MAIN {abbrev}", aliases) == f"MAIN {full}"


def test_leading_st_is_saint_not_street(aliases):
    # ST as the first word of a segment must NOT expand (Saint Marys, not Street).
    assert normalize_location("ST JAMES ST", aliases) == "ST JAMES STREET"
    assert normalize_location("ST MARYS PARKING LOT", aliases) == "ST MARYS PARKING LOT"


# ---------------------------------------------------------------- route tokens


@pytest.mark.parametrize(
    "raw",
    [
        "BOOTH HILL RD Rte 3A",
        "BOOTH HILL RD Rte SR3A N",
        "BOOTH HILL RD Rte 800",
        "BOOTH HILL RD Rte 1 S",
        "BOOTH HILL RD Rte 2 W",
        "BOOTH HILL RD Rte",
    ],
)
def test_route_tokens_stripped(aliases, raw):
    assert normalize_location(raw, aliases) == "BOOTH HILL ROAD"


def test_route_token_does_not_eat_real_street_words(aliases):
    # 'ROUTE' as a route keyword strips its numeric run, but a real word that only
    # starts with a direction letter (e.g. NORWELL) is untouched.
    assert normalize_location("NORWELL AVE Rte 3A", aliases) == "NORWELL AVENUE"
    # A real street named with 'ROAD' after a route run stays intact.
    out = normalize_location("CHIEF JUSTICE CUSHING HWY Rte 3A / BOOTH HILL RD", aliases)
    assert out == "ROUTE 3A / BOOTH HILL ROAD"


# ---------------------------------------------------------------- aliasing


def test_maple_ave_aliases_to_maple_street(aliases):
    # PD log says MAPLE AVE; IMPACT says MAPLE ST for the same crash. Both must land
    # on the same canonical form.
    assert normalize_location("MAPLE AVE", aliases) == "MAPLE STREET"
    assert normalize_location("MAPLE ST", aliases) == "MAPLE STREET"
    assert normalize_location("MAPLE AVENUE", aliases) == "MAPLE STREET"


def test_boothhill_single_token_aliases(aliases):
    assert normalize_location("BOOTHHILL", aliases) == "BOOTH HILL ROAD"


# ---------------------------------------------------------------- tokenize


def test_tokenize_drops_generic_tokens():
    tokens = tokenize("ROUTE 3A / BOOTH HILL ROAD")
    assert tokens == {"ROUTE", "3A", "BOOTH", "HILL"}
    assert not (tokens & GENERIC_TOKENS)


def test_tokenize_hyphen_and_direction():
    assert tokenize("MA-3A") == {"MA", "3A"}
    assert tokenize("MAIN STREET NORTH") == {"MAIN"}
    assert tokenize("") == set()


def test_tokenize_3a_is_whole_token_not_substring():
    # '3A' must be a token, never a fragment of '23A'.
    assert "3A" not in tokenize("23A DRIVE")
    assert tokenize("23A DRIVE") == {"23A"}


# ---------------------------------------------------------------- split_intersection


def test_split_intersection():
    assert split_intersection("ROUTE 3A / BOOTH HILL ROAD") == [
        "ROUTE 3A",
        "BOOTH HILL ROAD",
    ]
    assert split_intersection("FRONT STREET") == ["FRONT STREET"]
    assert split_intersection("") == []
