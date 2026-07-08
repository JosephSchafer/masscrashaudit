"""Corridor zone assignment (module A).

A crash row is assigned to one of the four Route 3A corridor zones either by name
(its canonical location co-mentions ``ROUTE 3A`` and the zone's cross street) or by
coordinates (haversine distance to the zone centroid within the zone radius). Both
paths return ``(zone_name, proximity)`` where proximity is ``"at"`` or ``"near"``;
a row that matches no zone returns ``(None, None)``.
"""
from __future__ import annotations

import csv
import math
from dataclasses import dataclass
from pathlib import Path

from crashlib import schema
from crashlib.normalize import tokenize

# Canonical token that every Route 3A alias collapses to (see dims/street_aliases.csv).
ROUTE_3A_TOKENS: frozenset[str] = frozenset({"ROUTE", "3A"})

_FT_PER_METER = 3.280839895
_EARTH_RADIUS_M = 6371008.8  # mean Earth radius (meters)


@dataclass(frozen=True)
class Zone:
    """One corridor intersection: 3A crossed by ``cross_canonical`` at (lat, lon)."""

    name: str
    cross_canonical: str
    lat: float
    lon: float
    radius_ft: float


def load_zones(path: str | Path = schema.ZONES_CSV) -> list[Zone]:
    """Load corridor zones from ``dims/corridor_zones.csv``.

    Expected columns: ``zone``, ``cross_canonical``, ``lat``, ``lon``, ``radius_ft``
    (extra columns such as ``coord_source`` are ignored).
    """
    zones: list[Zone] = []
    with open(path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            zones.append(
                Zone(
                    name=str(row["zone"]).strip(),
                    cross_canonical=str(row["cross_canonical"]).strip().upper(),
                    lat=float(row["lat"]),
                    lon=float(row["lon"]),
                    radius_ft=float(row["radius_ft"]),
                )
            )
    return zones


def haversine_ft(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two lat/lon points, in feet."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    )
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return _EARTH_RADIUS_M * c * _FT_PER_METER


def _name_matches_zone(location_tokens: set[str], zone: Zone) -> bool:
    """True when the location co-mentions ROUTE 3A and all zone cross-street tokens.

    Uses subset logic on token sets, not substring matching, so ``BOOTH HILL`` does
    not spuriously match ``BOOTH HILL FARM`` and ``3A`` is a whole token, never a
    fragment of ``23A``.
    """
    if not ROUTE_3A_TOKENS.issubset(location_tokens):
        return False
    cross_tokens = tokenize(zone.cross_canonical)
    if not cross_tokens:
        return False
    return cross_tokens.issubset(location_tokens)


def assign_zone(
    canonical_location: str,
    lat: float | None,
    lon: float | None,
    zones: list[Zone],
) -> tuple[str | None, str | None]:
    """Assign a crash to a corridor zone by name, then by coordinates.

    Name path (checked first, most trustworthy): the canonical location's tokens
    include ``ROUTE 3A`` and every token of a zone's cross street -> ``(zone, "at")``.

    Coordinate path: haversine distance to a zone centroid within ``radius_ft``
    -> ``(zone, "at")``; within ``3 * radius_ft`` -> ``(zone, "near")``. The nearest
    zone wins. Coordinates are used only when both ``lat`` and ``lon`` are present.

    Returns ``(None, None)`` when no zone matches.
    """
    location_tokens = tokenize(canonical_location or "")
    for zone in zones:
        if _name_matches_zone(location_tokens, zone):
            return zone.name, "at"

    if lat is None or lon is None:
        return None, None
    try:
        lat_f = float(lat)
        lon_f = float(lon)
    except (TypeError, ValueError):
        return None, None
    if math.isnan(lat_f) or math.isnan(lon_f):
        return None, None

    best_zone: Zone | None = None
    best_dist = math.inf
    for zone in zones:
        dist = haversine_ft(lat_f, lon_f, zone.lat, zone.lon)
        if dist < best_dist:
            best_dist = dist
            best_zone = zone

    if best_zone is None:
        return None, None
    if best_dist <= best_zone.radius_ft:
        return best_zone.name, "at"
    if best_dist <= 3 * best_zone.radius_ft:
        return best_zone.name, "near"
    return None, None
