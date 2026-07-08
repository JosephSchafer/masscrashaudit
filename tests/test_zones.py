"""Tests for crashlib.zones (module A)."""
from __future__ import annotations

import pytest

from crashlib.normalize import load_aliases, normalize_location
from crashlib.zones import Zone, assign_zone, haversine_ft, load_zones


@pytest.fixture(scope="module")
def aliases():
    return load_aliases()


@pytest.fixture(scope="module")
def zones():
    return load_zones()


def _zone(zones, name: str) -> Zone:
    return next(z for z in zones if z.name == name)


# ---------------------------------------------------------------- load_zones


def test_load_zones_has_four_corridor_zones(zones):
    names = {z.name for z in zones}
    assert names == {"First Parish", "Mann Lot", "Booth Hill", "Henry Turner Bailey"}


def test_load_zones_fields(zones):
    booth = _zone(zones, "Booth Hill")
    assert booth.cross_canonical == "BOOTH HILL ROAD"
    assert booth.radius_ft == 250.0
    assert booth.lat == pytest.approx(42.213739)
    assert booth.lon == pytest.approx(-70.789254)


# ---------------------------------------------------------------- haversine


def test_haversine_zero_distance(zones):
    booth = _zone(zones, "Booth Hill")
    assert haversine_ft(booth.lat, booth.lon, booth.lat, booth.lon) == pytest.approx(0.0)


def test_haversine_known_offset(zones):
    # ~0.00055 deg latitude is ~200 ft; loose tolerance since it's a coarse check.
    booth = _zone(zones, "Booth Hill")
    dist = haversine_ft(booth.lat + 0.00055, booth.lon, booth.lat, booth.lon)
    assert 190 < dist < 210


# ---------------------------------------------------------------- name-based path


def test_name_based_at_intersection(aliases, zones):
    canon = normalize_location("CHIEF JUSTICE CUSHING HWY + BOOTH HILL RD", aliases)
    assert assign_zone(canon, None, None, zones) == ("Booth Hill", "at")


def test_name_based_ma3a_variant(aliases, zones):
    canon = normalize_location("MA-3A Rte 1 S / Mann Lot Rd Rte 2 W", aliases)
    assert assign_zone(canon, None, None, zones) == ("Mann Lot", "at")


def test_name_based_all_four_zones(aliases, zones):
    cases = {
        "First Parish": "CHIEF JUSTICE CUSHING HWY / FIRST PARISH RD",
        "Mann Lot": "CHIEF JUSTICE CUSHING HWY / MANN LOT RD",
        "Booth Hill": "CHIEF JUSTICE CUSHING HWY / BOOTH HILL RD",
        "Henry Turner Bailey": "CHIEF JUSTICE CUSHING HWY / HENRY TURNER BAILEY RD",
    }
    for expected_zone, raw in cases.items():
        canon = normalize_location(raw, aliases)
        assert assign_zone(canon, None, None, zones) == (expected_zone, "at"), raw


def test_name_requires_both_3a_and_cross_street(aliases, zones):
    # 3A alone, no cross street -> no zone.
    canon_3a = normalize_location("CHIEF JUSTICE CUSHING HWY", aliases)
    assert assign_zone(canon_3a, None, None, zones) == (None, None)
    # Cross street alone, no 3A -> no zone.
    canon_cross = normalize_location("BOOTH HILL RD", aliases)
    assert assign_zone(canon_cross, None, None, zones) == (None, None)


def test_name_uses_subset_not_substring(aliases, zones):
    # Henry Turner Bailey needs ALL three cross tokens present; a partial name on 3A
    # must not match.
    partial = normalize_location("CHIEF JUSTICE CUSHING HWY / HENRY TURNER RD", aliases)
    assert assign_zone(partial, None, None, zones) == (None, None)


def test_name_beats_far_coordinates(aliases, zones):
    # A trustworthy name match wins even if coordinates are far from any zone.
    canon = normalize_location("ROUTE 3A / BOOTH HILL ROAD", aliases)
    assert assign_zone(canon, 42.0, -71.5, zones) == ("Booth Hill", "at")


# ---------------------------------------------------------------- coordinate path


def test_coord_at_intersection(zones):
    booth = _zone(zones, "Booth Hill")
    assert assign_zone("", booth.lat, booth.lon, zones) == ("Booth Hill", "at")


def test_coord_within_radius_is_at(zones):
    booth = _zone(zones, "Booth Hill")
    # ~200 ft (< 250 radius) -> at
    assert assign_zone("", booth.lat + 0.00055, booth.lon, zones) == ("Booth Hill", "at")


def test_coord_within_3x_radius_is_near(zones):
    booth = _zone(zones, "Booth Hill")
    # ~500 ft (> 250, < 750) -> near
    result = assign_zone("", booth.lat + 0.00137, booth.lon, zones)
    assert result == ("Booth Hill", "near")


def test_coord_beyond_3x_radius_is_none(zones):
    booth = _zone(zones, "Booth Hill")
    # ~1000 ft (> 750) -> no zone
    assert assign_zone("", booth.lat + 0.00274, booth.lon, zones) == (None, None)


def test_coord_nearest_zone_wins(zones):
    first_parish = _zone(zones, "First Parish")
    result = assign_zone("", first_parish.lat, first_parish.lon, zones)
    assert result == ("First Parish", "at")


# ---------------------------------------------------------------- no-match cases


def test_no_name_no_coords_is_none(zones):
    assert assign_zone("SOME OTHER ROAD", None, None, zones) == (None, None)


def test_landmark_location_no_coords_is_none(aliases, zones):
    canon = normalize_location("Location: ST MARYS PARKING LOT", aliases)
    assert assign_zone(canon, None, None, zones) == (None, None)


@pytest.mark.parametrize("lat,lon", [(None, -70.789), (42.21, None), (None, None)])
def test_partial_or_missing_coords_no_name(zones, lat, lon):
    assert assign_zone("SOME OTHER ROAD", lat, lon, zones) == (None, None)


def test_nan_coords_are_ignored(zones):
    nan = float("nan")
    assert assign_zone("SOME OTHER ROAD", nan, nan, zones) == (None, None)
