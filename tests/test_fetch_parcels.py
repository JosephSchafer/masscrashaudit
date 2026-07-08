"""Unit tests for ingest/fetch_parcels.py (module G).

Covers the pure logic -- DOR use-code mapping, publicly-owned / residential
classification, lot-size-to-acres conversion, ring centroid + distance,
POST-body construction, row assembly, and sort order -- plus a monkeypatched
POST that exercises the retry pattern and the end-to-end zone fetch. Nothing
here touches the real network.

Ground-truth classifications (publicly_owned / private_home) are lifted from the
researcher's verified parcel list for the four Route 3A corridor corners, so the
classifier is checked against real Scituate parcels, not invented ones.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from crashlib import schema
from crashlib.zones import Zone
from ingest import fetch_parcels
from ingest.fetch_parcels import (
    build_query_params,
    classify_publicly_owned,
    classify_residential,
    dor_code,
    feature_to_row,
    fetch_zone,
    is_public_owner,
    lot_size_to_acres,
    parcel_distance_ft,
    post_json,
    ring_centroid,
    rows_for_zone,
    use_desc_for,
    write_parcels_csv,
)
from crashlib.fetch_util import FetchError

# A zone matching the First Parish corridor corner (from dims/corridor_zones.csv).
FIRST_PARISH = Zone(
    name="First Parish",
    cross_canonical="FIRST PARISH ROAD",
    lat=42.196746,
    lon=-70.768746,
    radius_ft=250.0,
)


# ---------------------------------------------------------------- dor_code


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("9320", "932"),   # DOR 932 + local subcode 0
        ("1010", "101"),   # single family
        ("0170", "017"),   # mixed-use, leading zero preserved
        ("101", "101"),    # already 3-digit
        ("3340", "334"),   # gas station
        ("", ""),
        (None, ""),
        ("N/A", ""),       # no digits
    ],
)
def test_dor_code(raw, expected):
    assert dor_code(raw) == expected


# ---------------------------------------------------------------- use_desc_for


def test_use_desc_known_codes():
    assert use_desc_for("1010") == "Single Family"
    assert use_desc_for("9320") == "Vacant, Conservation"
    assert use_desc_for("9600") == "Church / Mosque / Synagogue / Temple"
    assert use_desc_for("9570") == "Charitable Services"
    assert use_desc_for("3340") == "Gasoline Service Station"
    assert use_desc_for("0170") == "Multiple-Use, primarily Residential"
    assert use_desc_for("9350") == "Improved, Municipal Public Safety"


def test_use_desc_unmapped_falls_back_to_class():
    # 205 is not enumerated but class 2 = Open Space.
    assert use_desc_for("2050") == "Open Space (use 205)"
    # 445 not enumerated, class 4 = Industrial.
    assert use_desc_for("4450") == "Industrial (use 445)"


def test_use_desc_empty_when_no_code():
    assert use_desc_for("") == ""
    assert use_desc_for(None) == ""


# ---------------------------------------------------------------- owner classification


@pytest.mark.parametrize(
    "owner, expected",
    [
        ("SCITUATE TOWN OF", True),
        ("TOWN OF SCITUATE", True),
        ("COMMONWEALTH OF MASSACHUSETTS", True),
        ("ST LUKES EPISCOPAL CHURCH", False),
        ("SCITUATE COMMUNITY", False),
        ("NOTARANGELO PAUL J &", False),
        ("", False),
    ],
)
def test_is_public_owner(owner, expected):
    assert is_public_owner(owner) is expected


# ---------------------------------------------------------------- publicly_owned / residential
# Ground truth: (owner, use_code, expected_public, expected_residential) taken
# verbatim from the researcher's verified corridor parcel list.

GROUND_TRUTH = [
    ("SCITUATE TOWN OF", "9320", True, False),           # town conservation
    ("ST LUKES EPISCOPAL CHURCH", "9600", False, False),  # religious exempt (private)
    ("LONBORG JAMES & ROSEMARY TR", "1060", False, False),  # accessory land (not dwelling)
    ("SCITUATE TOWN OF", "9310", True, False),           # improved municipal
    ("SCITUATE COMMUNITY", "9570", False, False),        # charitable (private exempt)
    ("SCARSILLONI EDWARD H TR", "3340", False, False),   # gas station (commercial)
    ("TOWN OF SCITUATE", "9350", True, False),           # municipal public safety
    ("NOTARANGELO PAUL J &", "1010", False, True),       # single family home
    ("SCARSILLONI EDWARD H", "1300", False, False),      # developable vacant land
    ("CERELLI MARK JOSEPH", "1010", False, True),        # single family home
    ("RUNEY CINDY B TR", "1320", False, False),          # undevelopable vacant land
    ("ADAMS JOHN J & LINDA M", "1090", False, True),     # multiple houses (residential)
    ("FITZGERALD TIMOTHY G &", "0170", False, False),    # mixed-use, not class 1
    ("MONCY CHARLES E TRS", "1320", False, False),       # undevelopable vacant land
    ("SCITUATE ROD & GUN CLUB INC", "9570", False, False),  # charitable club (private)
    ("SCITUATE HOUSING AUTHORITY", "9700", True, False),  # authority (public)
]


@pytest.mark.parametrize("owner, use_code, expected_public, expected_res", GROUND_TRUTH)
def test_classification_against_ground_truth(owner, use_code, expected_public, expected_res):
    assert classify_publicly_owned(owner, use_code) is expected_public
    assert classify_residential(owner, use_code) is expected_res


def test_church_and_charity_are_not_public():
    # class-9 exempt but privately owned -- must NOT be publicly_owned.
    assert classify_publicly_owned("ST LUKES EPISCOPAL CHURCH", "9600") is False
    assert classify_publicly_owned("FRIENDS OF THE SCITUATE", "9570") is False


def test_vacant_residential_land_is_not_residential():
    # 13x is DOR class 1 but vacant land, not a dwelling.
    for code in ("1300", "1310", "1320"):
        assert classify_residential("PRIVATE OWNER", code) is False


def test_public_owner_on_residential_code_not_residential():
    # A town-owned single-family code is public land, not a private residence.
    assert classify_residential("TOWN OF SCITUATE", "1010") is False


# ---------------------------------------------------------------- lot_size_to_acres


def test_lot_size_sqft_to_acres():
    # 332363 sq ft / 43560 = 7.6300 acres.
    assert lot_size_to_acres(332363, "Sq. Ft.") == "7.6300"


def test_lot_size_acres_passthrough():
    assert lot_size_to_acres(2.5, "Acres") == "2.5000"


def test_lot_size_unknown_units_assumed_sqft():
    assert lot_size_to_acres(43560, "") == "1.0000"


def test_lot_size_missing_value():
    assert lot_size_to_acres(None, "Sq. Ft.") == ""
    assert lot_size_to_acres("", "Sq. Ft.") == ""


# ---------------------------------------------------------------- geometry


def test_ring_centroid_square():
    rings = [[[-70.0, 42.0], [-70.0, 42.2], [-69.8, 42.2], [-69.8, 42.0], [-70.0, 42.0]]]
    centroid = ring_centroid(rings)
    assert centroid is not None
    lat, lon = centroid
    assert lat == pytest.approx(42.08, abs=1e-6)   # (42.0*3 + 42.2*2)/5
    assert lon == pytest.approx(-69.92, abs=1e-6)  # (-70.0*3 + -69.8*2)/5


def test_ring_centroid_none_when_empty():
    assert ring_centroid([]) is None
    assert ring_centroid(None) is None
    assert ring_centroid([[]]) is None


def test_parcel_distance_ft_zero_at_centroid():
    # A parcel whose centroid sits exactly on the zone centroid -> 0 ft.
    rings = [[[FIRST_PARISH.lon, FIRST_PARISH.lat]]]
    assert parcel_distance_ft({"rings": rings}, FIRST_PARISH) == "0"


def test_parcel_distance_ft_empty_without_geometry():
    assert parcel_distance_ft(None, FIRST_PARISH) == ""
    assert parcel_distance_ft({"rings": []}, FIRST_PARISH) == ""


def test_parcel_distance_ft_reasonable_magnitude():
    # A point ~58 m from the corner should read as roughly 190 ft (58 m ~ 190 ft).
    # Offset ~0.00052 deg lat ~ 58 m.
    rings = [[[FIRST_PARISH.lon, FIRST_PARISH.lat + 0.00052]]]
    dist = float(parcel_distance_ft({"rings": rings}, FIRST_PARISH))
    assert 180 < dist < 200


# ---------------------------------------------------------------- query params


def test_build_query_params_recipe_fields():
    params = build_query_params(42.196746, -70.768746, 90.0)
    assert params["geometryType"] == "esriGeometryPoint"
    assert params["inSR"] == "4326"
    assert params["outSR"] == "4326"
    assert params["spatialRel"] == "esriSpatialRelIntersects"
    assert params["distance"] == "90.0"
    assert params["units"] == "esriSRUnit_Meter"
    assert params["returnGeometry"] == "true"
    assert params["f"] == "json"
    # geometry carries the point and WGS84 spatial reference.
    assert '"x":-70.768746' in params["geometry"]
    assert '"y":42.196746' in params["geometry"]
    assert '"wkid":4326' in params["geometry"]
    # outFields carries the recipe field list.
    for field in ("LOC_ID", "OWNER1", "USE_CODE", "TOTAL_VAL", "LOT_SIZE", "LOT_UNITS"):
        assert field in params["outFields"]


def test_build_query_params_custom_radius():
    params = build_query_params(1.0, 2.0, 60.0)
    assert params["distance"] == "60.0"


# ---------------------------------------------------------------- feature_to_row


def _feature(**attrs):
    geometry = attrs.pop("_geometry", None)
    feature = {"attributes": attrs}
    if geometry is not None:
        feature["geometry"] = geometry
    return feature


def test_feature_to_row_full():
    feature = _feature(
        LOC_ID="M_260391_883103",
        SITE_ADDR="0 FIRST PARISH RD",
        OWNER1="SCITUATE TOWN OF",
        USE_CODE="9320",
        TOTAL_VAL=331100,
        LOT_SIZE=332363,
        LOT_UNITS="Sq. Ft.",
        _geometry={"rings": [[[FIRST_PARISH.lon, FIRST_PARISH.lat]]]},
    )
    row = feature_to_row(feature, FIRST_PARISH, "http://example/query?x=1")
    assert row["zone"] == "First Parish"
    assert row["loc_id"] == "M_260391_883103"
    assert row["site_addr"] == "0 FIRST PARISH RD"
    assert row["owner"] == "SCITUATE TOWN OF"
    assert row["use_code"] == "9320"
    assert row["use_desc"] == "Vacant, Conservation"
    assert row["lot_size_acres"] == "7.6300"
    assert row["total_value"] == "331100"
    assert row["dist_ft"] == "0"
    assert row["publicly_owned"] is True
    assert row["residential"] is False
    assert row["source_url"] == "http://example/query?x=1"
    # exactly the schema columns, nothing extra.
    assert set(row) == set(schema.PARCEL_COLUMNS)


def test_feature_to_row_handles_missing_fields():
    row = feature_to_row(_feature(LOC_ID="X"), FIRST_PARISH, "url")
    assert row["loc_id"] == "X"
    assert row["owner"] == ""
    assert row["use_desc"] == ""
    assert row["total_value"] == ""
    assert row["dist_ft"] == ""  # no geometry


def test_feature_to_row_float_total_value_rendered_as_int():
    row = feature_to_row(_feature(TOTAL_VAL=331100.0), FIRST_PARISH, "url")
    assert row["total_value"] == "331100"


# ---------------------------------------------------------------- rows_for_zone (sort + error)


def test_rows_for_zone_sorted_by_distance():
    def near(offset):
        return _feature(_geometry={"rings": [[[FIRST_PARISH.lon, FIRST_PARISH.lat + offset]]]})

    payload = {"features": [near(0.002), near(0.0005), near(0.001)]}
    rows = rows_for_zone(payload, FIRST_PARISH, "url")
    dists = [float(r["dist_ft"]) for r in rows]
    assert dists == sorted(dists)


def test_rows_for_zone_geometryless_sort_last():
    with_geom = _feature(_geometry={"rings": [[[FIRST_PARISH.lon, FIRST_PARISH.lat + 0.001]]]})
    without = _feature(LOC_ID="NO_GEO")
    rows = rows_for_zone({"features": [without, with_geom]}, FIRST_PARISH, "url")
    assert rows[-1]["loc_id"] == "NO_GEO"


def test_rows_for_zone_error_payload_raises():
    with pytest.raises(FetchError, match="parcel query failed"):
        rows_for_zone({"error": {"code": 400, "message": "bad"}}, FIRST_PARISH, "url")


def test_rows_for_zone_empty_features():
    assert rows_for_zone({"features": []}, FIRST_PARISH, "url") == []


# ---------------------------------------------------------------- post_json (mocked HTTP)


class _FakeResponse:
    def __init__(self, status_code, json_data=None):
        self.status_code = status_code
        self._json = json_data

    def json(self):
        if self._json is None:
            raise ValueError("no json")
        return self._json


def test_post_json_retries_on_500_then_succeeds(monkeypatch):
    calls = {"n": 0}

    def fake_post(url, data=None, timeout=None, headers=None):
        calls["n"] += 1
        if calls["n"] < 3:
            return _FakeResponse(500)
        return _FakeResponse(200, json_data={"features": []})

    monkeypatch.setattr(fetch_parcels.requests, "post", fake_post)
    monkeypatch.setattr(fetch_parcels.time, "sleep", lambda *_: None)
    assert post_json("https://services1.arcgis.com/x", {"f": "json"}, retries=4) == {"features": []}
    assert calls["n"] == 3


def test_post_json_does_not_retry_4xx(monkeypatch):
    calls = {"n": 0}

    def fake_post(url, data=None, timeout=None, headers=None):
        calls["n"] += 1
        return _FakeResponse(404)

    monkeypatch.setattr(fetch_parcels.requests, "post", fake_post)
    monkeypatch.setattr(fetch_parcels.time, "sleep", lambda *_: None)
    with pytest.raises(FetchError, match="404"):
        post_json("https://services1.arcgis.com/x", {"f": "json"}, retries=4)
    assert calls["n"] == 1


def test_post_json_exhausts_retries(monkeypatch):
    def fake_post(url, data=None, timeout=None, headers=None):
        return _FakeResponse(503)

    monkeypatch.setattr(fetch_parcels.requests, "post", fake_post)
    monkeypatch.setattr(fetch_parcels.time, "sleep", lambda *_: None)
    with pytest.raises(FetchError, match="after 3 attempts"):
        post_json("https://services1.arcgis.com/x", {"f": "json"}, retries=2)


def test_post_json_non_json_raises(monkeypatch):
    monkeypatch.setattr(
        fetch_parcels.requests, "post",
        lambda url, data=None, timeout=None, headers=None: _FakeResponse(200),
    )
    monkeypatch.setattr(fetch_parcels.time, "sleep", lambda *_: None)
    with pytest.raises(FetchError, match="non-JSON"):
        post_json("https://services1.arcgis.com/x", {"f": "json"})


# ---------------------------------------------------------------- fetch_zone (mocked HTTP)


def test_fetch_zone_end_to_end(monkeypatch):
    captured = {}

    def fake_post(url, data=None, timeout=None, headers=None):
        captured["url"] = url
        captured["data"] = data
        payload = {
            "features": [
                {
                    "attributes": {
                        "LOC_ID": "M_260499_883142",
                        "OWNER1": "ST LUKES EPISCOPAL CHURCH",
                        "USE_CODE": "9600",
                        "SITE_ADDR": "465 FIRST PARISH RD",
                        "TOTAL_VAL": 3100700,
                        "LOT_SIZE": 176418,
                        "LOT_UNITS": "Sq. Ft.",
                    },
                    "geometry": {"rings": [[[FIRST_PARISH.lon, FIRST_PARISH.lat + 0.001]]]},
                },
                {
                    "attributes": {
                        "LOC_ID": "M_260391_883103",
                        "OWNER1": "SCITUATE TOWN OF",
                        "USE_CODE": "9320",
                        "SITE_ADDR": "0 FIRST PARISH RD",
                        "TOTAL_VAL": 331100,
                        "LOT_SIZE": 332363,
                        "LOT_UNITS": "Sq. Ft.",
                    },
                    "geometry": {"rings": [[[FIRST_PARISH.lon, FIRST_PARISH.lat + 0.0002]]]},
                },
            ]
        }
        return _FakeResponse(200, json_data=payload)

    monkeypatch.setattr(fetch_parcels.requests, "post", fake_post)
    monkeypatch.setattr(fetch_parcels.time, "sleep", lambda *_: None)

    rows = fetch_zone(FIRST_PARISH, 90.0)
    assert captured["url"] == fetch_parcels.PARCELS_ENDPOINT
    assert captured["data"]["distance"] == "90.0"
    # sorted nearest-first: town parcel (closer) precedes church.
    assert [r["loc_id"] for r in rows] == ["M_260391_883103", "M_260499_883142"]
    assert rows[0]["publicly_owned"] is True
    assert rows[0]["use_desc"] == "Vacant, Conservation"
    assert rows[1]["publicly_owned"] is False
    # every row carries the query URL as provenance.
    assert all(r["source_url"].startswith(fetch_parcels.PARCELS_ENDPOINT + "?") for r in rows)


# ---------------------------------------------------------------- CSV output


def test_write_parcels_csv_header_and_bools(tmp_path):
    rows = [
        feature_to_row(
            _feature(
                LOC_ID="A", OWNER1="TOWN OF SCITUATE", USE_CODE="9320",
                LOT_SIZE=43560, LOT_UNITS="Sq. Ft.", TOTAL_VAL=100,
                _geometry={"rings": [[[FIRST_PARISH.lon, FIRST_PARISH.lat]]]},
            ),
            FIRST_PARISH, "url",
        ),
        feature_to_row(
            _feature(LOC_ID="B", OWNER1="SMITH JOHN", USE_CODE="1010"),
            FIRST_PARISH, "url",
        ),
    ]
    out = tmp_path / "parcels_zones.csv"
    write_parcels_csv(out, rows)

    lines = out.read_text(encoding="utf-8").splitlines()
    assert lines[0] == ",".join(schema.PARCEL_COLUMNS)
    # bools serialise as True/False.
    assert ",True," in lines[1] or lines[1].endswith("True,url") or "True" in lines[1]
    # read it back with csv to check the residential flag round-trips.
    import csv as _csv

    with open(out, newline="", encoding="utf-8") as fh:
        back = list(_csv.DictReader(fh))
    assert back[0]["publicly_owned"] == "True"
    assert back[0]["residential"] == "False"
    assert back[1]["residential"] == "True"
    assert back[1]["publicly_owned"] == "False"
