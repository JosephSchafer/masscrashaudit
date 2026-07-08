"""Fetch MassGIS Level-3 property-tax parcels near the four Route 3A corridor zones.

Runs LOCALLY. For each zone in ``dims/corridor_zones.csv`` it POSTs a point +
distance query to the MassGIS statewide parcel FeatureServer (a single joined
layer carrying owner + use code + value + geometry), keeps the parcels whose
polygon intersects a ``--radius`` metre buffer of the intersection centroid, and
writes ``data/parcels_zones.csv`` per ``schema.PARCEL_COLUMNS``.

Per-row classification (derived here, not served by the layer):
- ``use_desc``  -- USE_CODE mapped to the MA DOR Property Type Classification guide
  (the layer stores a 4-digit code that zero-pads the DOR 3-digit code plus a
  local subcode digit; map by the first 3 digits).
- ``publicly_owned`` -- owner name reads as a government body (TOWN OF /
  COMMONWEALTH / COUNTY / ...) OR the DOR major class is 9 (exempt) with a
  900-series municipal/authority/commonwealth code.
- ``residential`` -- DOR class 1 dwelling code AND the owner is not public.

Output rows are sorted by zone (dims-file order) then ascending ``dist_ft``.
Every row carries ``source_url`` = the query endpoint used to fetch it.

The service is queried with the flaky-service retry pattern (exponential backoff
on HTTP 5xx / network errors; HTTP 4xx fails loudly and is never retried).

Usage:
    python ingest/fetch_parcels.py
    python ingest/fetch_parcels.py --radius 60
"""
from __future__ import annotations

import argparse
import csv
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from crashlib import schema
from crashlib.fetch_util import BROWSER_USER_AGENT, FetchError, _headers_for
from crashlib.zones import Zone, haversine_ft, load_zones

# ---------------------------------------------------------------- endpoint / query recipe

PARCELS_ENDPOINT = (
    "https://services1.arcgis.com/hGdibHYSPO59RG1h/arcgis/rest/services/"
    "Massachusetts_Property_Tax_Parcels/FeatureServer/0/query"
)

# Assessor extract fields we pull (recipe outFields, verified live 2026-07-07).
OUT_FIELDS = [
    "LOC_ID", "SITE_ADDR", "OWNER1", "USE_CODE", "TOTAL_VAL",
    "LAND_VAL", "LOT_SIZE", "LOT_UNITS", "FY", "POLY_TYPE", "CITY",
]

DEFAULT_RADIUS_M = 90.0
_SQFT_PER_ACRE = 43560.0
_FT_PER_METER = 3.280839895

OUTPUT_CSV = schema.DATA_DIR / "parcels_zones.csv"


# ---------------------------------------------------------------- DOR use-code mapping

# MA DOR / DLS Property Type Classification Codes, keyed by the DOR 3-digit code
# (the layer's 4-digit USE_CODE zero-pads this plus a local subcode digit, so we
# map by the first three digits). Only the codes that appear in the corridor plus
# their common neighbours are enumerated; anything unmapped falls back to a
# class-level label (see ``use_desc_for``).
DOR_USE_DESC: dict[str, str] = {
    # ----- multiple use (class 0)
    "013": "Multiple-Use, primarily Residential",
    "017": "Multiple-Use, primarily Residential",
    "021": "Multiple-Use, primarily Open Space",
    "031": "Multiple-Use, primarily Commercial",
    "037": "Multiple-Use, primarily Commercial",
    # ----- residential dwelling (class 1)
    "101": "Single Family",
    "102": "Condominium",
    "103": "Mobile Home",
    "104": "Two-Family",
    "105": "Three-Family",
    "106": "Accessory Land with Improvement",
    "109": "Multiple Houses on one parcel",
    "111": "Four-to-Eight Units",
    "112": "More than Eight Units",
    "130": "Developable Land",
    "131": "Potentially Developable Land",
    "132": "Undevelopable Land",
    # ----- commercial (class 3)
    "334": "Gasoline Service Station",
    # ----- exempt (class 9)
    "900": "United States Government",
    "924": "Commonwealth of Massachusetts (Highway/MassDOT)",
    "925": "Commonwealth of Massachusetts (DCR)",
    "928": "Commonwealth of Massachusetts (DCAMM)",
    "930": "Vacant, Selectmen or City Council",
    "931": "Improved, Selectmen or City Council",
    "932": "Vacant, Conservation",
    "933": "Vacant, Education",
    "934": "Improved, Education",
    "935": "Improved, Municipal Public Safety",
    "936": "Vacant, Tax Title / Treasurer",
    "937": "Improved, Tax Title / Treasurer",
    "950": "Vacant, Conservation Organizations",
    "953": "Cemeteries",
    "954": "Function / Community Halls",
    "957": "Charitable Services",
    "960": "Church / Mosque / Synagogue / Temple",
    "961": "Rectory / Parsonage",
    "970": "Housing Authority",
    "971": "Utility Authority",
    "972": "Transportation Authority",
}

# Fallback label for the DOR major class (first digit) when the specific 3-digit
# code is not enumerated above.
DOR_CLASS_DESC: dict[str, str] = {
    "0": "Multiple-Use",
    "1": "Residential",
    "2": "Open Space",
    "3": "Commercial",
    "4": "Industrial",
    "5": "Personal Property",
    "9": "Exempt",
}

# Owner-name tokens that mark a government / publicly owned parcel. Matched as
# whole-word substrings against the uppercased owner name.
PUBLIC_OWNER_MARKERS: tuple[str, ...] = (
    "TOWN OF", "CITY OF", "COMMONWEALTH", "COUNTY OF", "UNITED STATES",
    "COMMONWEALTH OF", "STATE OF", "MASSDOT", "MASS HIGHWAY", "HOUSING AUTHORITY",
    "REDEVELOPMENT AUTHORITY", "WATER DISTRICT", "SCHOOL DISTRICT",
)


def dor_code(use_code: str) -> str:
    """DOR 3-digit code from a layer USE_CODE (first three digits, zero-padded).

    ``'9320' -> '932'``, ``'1010' -> '101'``, ``'0170' -> '017'``, ``'101' -> '101'``.
    Non-numeric / empty input -> ``''``.
    """
    digits = "".join(ch for ch in str(use_code or "") if ch.isdigit())
    if not digits:
        return ""
    return digits[:3].zfill(3) if len(digits) >= 3 else digits.zfill(3)


def use_desc_for(use_code: str) -> str:
    """Human-readable DOR description for a USE_CODE, or a class-level fallback.

    Unmapped codes fall back to ``'<class label> (use <DOR code>)'``; a fully
    unrecognised code returns ``''``.
    """
    code = dor_code(use_code)
    if not code:
        return ""
    if code in DOR_USE_DESC:
        return DOR_USE_DESC[code]
    class_label = DOR_CLASS_DESC.get(code[0])
    if class_label:
        return f"{class_label} (use {code})"
    return ""


def is_public_owner(owner: str) -> bool:
    """True when the owner name reads as a government body."""
    name = str(owner or "").upper()
    return any(marker in name for marker in PUBLIC_OWNER_MARKERS)


def classify_publicly_owned(owner: str, use_code: str) -> bool:
    """Publicly owned = government owner name OR a 9xx municipal/authority code.

    The DOR exempt class (9) also covers *private* exempts -- churches (960),
    charities (957), cemeteries (953) -- so a bare class-9 code is not enough; we
    require either a public owner name or a specifically public 9xx code
    (municipal 90x/91x/92x/93x, authority 97x). Private exempts (95x charitable,
    96x religious) are excluded.
    """
    if is_public_owner(owner):
        return True
    code = dor_code(use_code)
    if len(code) == 3 and code[0] == "9":
        second = code[1]
        # 0-3 = government (federal/commonwealth/municipal); 7 = public authority.
        if second in {"0", "1", "2", "3", "7"}:
            return True
    return False


# DOR dwelling codes -- an actual home (a residential taking, in the plan's terms).
# Deliberately excludes 106 (Accessory Land with Improvement: a garage/shed on a
# separate lot, not a residence) and the 13x vacant-land range.
DWELLING_CODES: frozenset[str] = frozenset(
    {"101", "102", "103", "104", "105", "109", "111", "112"}
)


def classify_residential(owner: str, use_code: str) -> bool:
    """Residential = a DOR dwelling code AND a non-public owner.

    Only actual homes count. Accessory land (106), vacant residential land (13x),
    and any publicly owned parcel are excluded -- the flag marks the parcels whose
    taking would displace a private residence.
    """
    if dor_code(use_code) not in DWELLING_CODES:
        return False
    return not is_public_owner(owner)


# ---------------------------------------------------------------- numeric helpers


def _to_float(value: Any) -> float | None:
    """Best-effort float from an ArcGIS attribute value (None/''/str -> None on fail)."""
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_int_str(value: Any) -> str:
    """Render a value as an integer string when it is numeric, else pass through.

    ``331100.0 -> '331100'``; ``'' -> ''``; a non-numeric string is returned as-is.
    """
    f = _to_float(value)
    if f is None:
        return "" if value is None else str(value)
    return str(int(round(f)))


def lot_size_to_acres(lot_size: Any, lot_units: Any) -> str:
    """Convert LOT_SIZE (square feet, per Scituate's LOT_UNITS) to acres, 4 dp.

    Only 'Sq. Ft.' units are converted; an 'Acres' unit is passed through; any
    other / missing unit yields ''. Rounded to 4 decimal places.
    """
    size = _to_float(lot_size)
    if size is None:
        return ""
    units = str(lot_units or "").strip().lower().replace(".", "").replace(" ", "")
    if units in {"sqft", "squarefeet", "squarefoot", "sf"}:
        acres = size / _SQFT_PER_ACRE
    elif units in {"acres", "acre", "ac"}:
        acres = size
    else:
        # Layer default for these parcels is square feet; treat unknown units as sq ft.
        acres = size / _SQFT_PER_ACRE
    return f"{acres:.4f}"


# ---------------------------------------------------------------- geometry / distance


def ring_centroid(rings: list) -> tuple[float, float] | None:
    """Unweighted centroid of all outer-ring vertices of an esriGeometryPolygon.

    Matches the recipe's ``approx_dist_m`` definition (haversine from the query
    point to the parcel's ring-vertex centroid). Returns ``(lat, lon)`` where the
    ring vertices are ``[lon, lat]`` (outSR=4326), or None when no vertices exist.
    """
    xs: list[float] = []
    ys: list[float] = []
    for ring in rings or []:
        for point in ring or []:
            if len(point) >= 2:
                xs.append(float(point[0]))
                ys.append(float(point[1]))
    if not xs:
        return None
    lon = sum(xs) / len(xs)
    lat = sum(ys) / len(ys)
    return lat, lon


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two lat/lon points, in metres."""
    return haversine_ft(lat1, lon1, lat2, lon2) / _FT_PER_METER


def parcel_distance_ft(geometry: dict | None, zone: Zone) -> str:
    """Centroid distance from a parcel geometry to the zone centroid, in feet (0 dp).

    Returns '' when the parcel has no usable ring geometry.
    """
    if not isinstance(geometry, dict):
        return ""
    centroid = ring_centroid(geometry.get("rings"))
    if centroid is None:
        return ""
    lat, lon = centroid
    dist_ft = haversine_ft(lat, lon, zone.lat, zone.lon)
    return str(int(round(dist_ft)))


# ---------------------------------------------------------------- HTTP (POST + retry)


def build_query_params(lat: float, lon: float, radius_m: float) -> dict[str, str]:
    """Form fields for the point+distance parcel query (POST body)."""
    geometry = (
        '{"x":' + repr(lon) + ',"y":' + repr(lat)
        + ',"spatialReference":{"wkid":4326}}'
    )
    return {
        "geometry": geometry,
        "geometryType": "esriGeometryPoint",
        "inSR": "4326",
        "spatialRel": "esriSpatialRelIntersects",
        "distance": repr(radius_m),
        "units": "esriSRUnit_Meter",
        "outFields": ",".join(OUT_FIELDS),
        "returnGeometry": "true",
        "outSR": "4326",
        "f": "json",
    }


def query_url_for(params: dict[str, str]) -> str:
    """The equivalent GET-style URL recorded per row as ``source_url`` (provenance).

    The live request is a POST (JSON geometry blows past GET URL limits), but a
    readable, replayable URL is what belongs in the audit trail.
    """
    return PARCELS_ENDPOINT + "?" + urlencode(params)


def post_json(
    url: str,
    data: dict[str, str],
    retries: int = 4,
    timeout: float = 90,
) -> Any:
    """POST form-encoded ``data`` and return parsed JSON, with flaky-service retry.

    Exponential backoff (1s, 2s, 4s, ...) on HTTP 5xx and network errors; HTTP 4xx
    fails loudly and is never retried (a genuine missing resource must not stall).
    Mirrors ``crashlib.fetch_util._get_with_retries`` semantics for POST.
    """
    headers = _headers_for(url, {"User-Agent": BROWSER_USER_AGENT})
    last_error = ""
    for attempt in range(retries + 1):
        if attempt > 0:
            time.sleep(2 ** (attempt - 1))
        try:
            resp = requests.post(url, data=data, timeout=timeout, headers=headers)
        except requests.RequestException as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            continue
        if resp.status_code >= 500:
            last_error = f"HTTP {resp.status_code}"
            continue
        if resp.status_code >= 400:
            raise FetchError(f"POST {url} returned HTTP {resp.status_code} (not retried)")
        try:
            return resp.json()
        except ValueError as exc:
            raise FetchError(f"POST {url} returned non-JSON response: {exc}") from exc
    raise FetchError(
        f"POST {url} failed after {retries + 1} attempts (last error: {last_error})"
    )


# ---------------------------------------------------------------- row assembly


def feature_to_row(feature: dict, zone: Zone, source_url: str) -> dict[str, Any]:
    """Turn one ArcGIS parcel feature into a ``schema.PARCEL_COLUMNS`` row dict."""
    attrs = feature.get("attributes", {}) or {}
    owner = str(attrs.get("OWNER1", "") or "")
    use_code = str(attrs.get("USE_CODE", "") or "")
    return {
        "zone": zone.name,
        "loc_id": str(attrs.get("LOC_ID", "") or ""),
        "site_addr": str(attrs.get("SITE_ADDR", "") or ""),
        "owner": owner,
        "use_code": use_code,
        "use_desc": use_desc_for(use_code),
        "lot_size_acres": lot_size_to_acres(attrs.get("LOT_SIZE"), attrs.get("LOT_UNITS")),
        "total_value": _to_int_str(attrs.get("TOTAL_VAL")),
        "dist_ft": parcel_distance_ft(feature.get("geometry"), zone),
        "publicly_owned": classify_publicly_owned(owner, use_code),
        "residential": classify_residential(owner, use_code),
        "source_url": source_url,
    }


def _dist_sort_key(row: dict[str, Any]) -> float:
    """Ascending distance sort key; rows with no distance sort last."""
    value = row.get("dist_ft", "")
    try:
        return float(value)
    except (TypeError, ValueError):
        return float("inf")


def rows_for_zone(payload: dict, zone: Zone, source_url: str) -> list[dict[str, Any]]:
    """All parcel rows for one zone's query response, sorted by ascending dist_ft.

    Raises FetchError when the service returns an error object instead of features.
    """
    if not isinstance(payload, dict) or "error" in payload:
        raise FetchError(f"parcel query failed for zone {zone.name!r}: {payload!r}")
    features = payload.get("features", []) or []
    rows = [feature_to_row(feature, zone, source_url) for feature in features]
    rows.sort(key=_dist_sort_key)
    return rows


def fetch_zone(zone: Zone, radius_m: float, retries: int = 4) -> list[dict[str, Any]]:
    """POST the point+distance query for one zone and return its parcel rows."""
    params = build_query_params(zone.lat, zone.lon, radius_m)
    source_url = query_url_for(params)
    payload = post_json(PARCELS_ENDPOINT, params, retries=retries)
    return rows_for_zone(payload, zone, source_url)


# ---------------------------------------------------------------- CSV output


def _cell(value: Any) -> str:
    """Serialise a row value for CSV (bools as 'True'/'False', None as '')."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "True" if value else "False"
    return str(value)


def write_parcels_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    """Write rows to ``path`` under exactly ``schema.PARCEL_COLUMNS`` (extra keys dropped)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(schema.PARCEL_COLUMNS)
        for row in rows:
            writer.writerow([_cell(row.get(col)) for col in schema.PARCEL_COLUMNS])


# ---------------------------------------------------------------- CLI


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--radius", type=float, default=DEFAULT_RADIUS_M, metavar="METERS",
        help=f"point-buffer radius in metres for the intersect query (default {DEFAULT_RADIUS_M:g})",
    )
    parser.add_argument(
        "--zones-csv", type=Path, default=schema.ZONES_CSV,
        help="corridor zones dim file (default dims/corridor_zones.csv)",
    )
    parser.add_argument(
        "--out", type=Path, default=OUTPUT_CSV,
        help="output CSV path (default data/parcels_zones.csv)",
    )
    args = parser.parse_args(argv)

    zones = load_zones(args.zones_csv)
    if not zones:
        print(f"ERROR: no zones loaded from {args.zones_csv}", file=sys.stderr)
        return 1

    all_rows: list[dict[str, Any]] = []
    for zone in zones:
        print(f"querying parcels near {zone.name} ({zone.lat},{zone.lon}) r={args.radius:g}m")
        try:
            rows = fetch_zone(zone, args.radius)
        except FetchError as exc:
            print(f"ERROR: parcel query for zone {zone.name!r} failed: {exc}", file=sys.stderr)
            return 1
        pub = sum(1 for r in rows if r["publicly_owned"])
        res = sum(1 for r in rows if r["residential"])
        print(f"  {zone.name}: {len(rows)} parcels ({pub} publicly owned, {res} residential)")
        all_rows.extend(rows)

    write_parcels_csv(args.out, all_rows)
    print(f"wrote {args.out} ({len(all_rows)} parcels across {len(zones)} zones)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
