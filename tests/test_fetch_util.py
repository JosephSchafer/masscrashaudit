"""Unit tests for crashlib.fetch_util pure parsers (no network).

Covers the link/CDX/layer helpers the two ingest fetchers depend on:
- DocumentCenter link extraction (live CivicPlus pages)
- MMDDYY filename derivation for both live and Wayback PDFs
- CDX output=json parsing and newest-capture selection
- Wayback archived-page PDF href extraction (old Drupal /sites/g/files/ paths)
- ArcGIS FeatureServer layer selection by NAME (Feature Layer only)
- browser User-Agent header selection

Network functions (get_json/get_text/download) are exercised only through
these pure helpers plus a monkeypatched-requests retry test; nothing here
touches the real internet.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

# Make `crashlib` importable no matter which directory pytest is launched from.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from crashlib import fetch_util
from crashlib.fetch_util import (
    BROWSER_USER_AGENT,
    FetchError,
    _headers_for,
    download,
    extract_document_center_links,
    extract_wayback_pdf_urls,
    get_json,
    newest_capture,
    parse_cdx,
    pdf_filename_from_name,
    select_layers,
    sha256_file,
    wayback_pdf_filename,
)

LIVE_BASE = "https://www.scituatema.gov"


# ---------------------------------------------------------------- header selection


def test_headers_browser_ua_for_scituate():
    headers = _headers_for("https://www.scituatema.gov/1425/Weekly-Police-Logs-2023")
    assert headers["User-Agent"] == BROWSER_USER_AGENT


def test_headers_browser_ua_for_wayback():
    headers = _headers_for("http://web.archive.org/cdx/search/cdx")
    assert headers["User-Agent"] == BROWSER_USER_AGENT


def test_headers_no_ua_for_massdot():
    # The ArcGIS hosts accept the default requests UA; no override sent.
    assert _headers_for("https://gis.massdot.state.ma.us/arcgis/rest") == {}
    assert _headers_for("https://gis.crashdata.dot.mass.gov/arcgis") == {}


def test_headers_extra_merged_and_overridable():
    headers = _headers_for("https://www.scituatema.gov/x", {"Accept": "text/html"})
    assert headers["Accept"] == "text/html"
    assert headers["User-Agent"] == BROWSER_USER_AGENT


# ---------------------------------------------------------------- DocumentCenter links

# A realistic slice of a CivicPlus year page: weekly-log PDFs (dotless 'pdf'
# suffix), a non-PDF document, a duplicate, a relative and an absolute href.
LIVE_PAGE_HTML = """
<div class="documentList">
  <a href="/DocumentCenter/View/12345/010224pdf">Week of Jan 2</a>
  <a href='https://www.scituatema.gov/DocumentCenter/View/12346/010924pdf'>Week of Jan 9</a>
  <a href="/DocumentCenter/View/12347/011624pdf?csf=1">Week of Jan 16</a>
  <a href="/DocumentCenter/View/500/parking-map-jpg">A map, not a log</a>
  <a href="/DocumentCenter/View/12345/010224pdf">duplicate of Jan 2</a>
  <a href="/some/other/link.html">unrelated</a>
</div>
"""


def test_extract_document_center_links_basic():
    links = extract_document_center_links(LIVE_PAGE_HTML, LIVE_BASE)
    urls = [u for u, _ in links]
    names = [n for _, n in links]
    assert urls == [
        "https://www.scituatema.gov/DocumentCenter/View/12345/010224pdf",
        "https://www.scituatema.gov/DocumentCenter/View/12346/010924pdf",
        "https://www.scituatema.gov/DocumentCenter/View/12347/011624pdf?csf=1",
    ]
    assert names == ["010224pdf", "010924pdf", "011624pdf"]


def test_extract_document_center_links_dedupes_by_url():
    links = extract_document_center_links(LIVE_PAGE_HTML, LIVE_BASE)
    assert len(links) == len(set(u for u, _ in links))


def test_extract_document_center_links_excludes_non_pdf():
    links = extract_document_center_links(LIVE_PAGE_HTML, LIVE_BASE)
    assert all("parking-map-jpg" not in u for u, _ in links)


def test_extract_document_center_links_keeps_query_string_url():
    # Regression: a ?query after the name must NOT drop the link, and the query
    # must survive in the download URL (CivicPlus sometimes needs it), while the
    # captured name stays clean for filename derivation.
    html = '<a href="/DocumentCenter/View/12347/011624pdf?csf=1">x</a>'
    (url, name), = extract_document_center_links(html, LIVE_BASE)
    assert url.endswith("011624pdf?csf=1")
    assert name == "011624pdf"


def test_extract_document_center_links_keeps_fragment_url():
    html = '<a href="/DocumentCenter/View/444/010224pdf#page=2">x</a>'
    (url, name), = extract_document_center_links(html, LIVE_BASE)
    assert url.endswith("010224pdf#page=2")
    assert name == "010224pdf"


def test_extract_document_center_links_empty_when_none():
    assert extract_document_center_links("<p>no documents here</p>", LIVE_BASE) == []


# ---------------------------------------------------------------- filename derivation


@pytest.mark.parametrize(
    "name, expected",
    [
        ("010224pdf", "010224.pdf"),   # dotless CivicPlus form
        ("010224.pdf", "010224.pdf"),  # already dotted
        ("010224PDF", "010224.pdf"),   # uppercase suffix
        ("12 24 23pdf", "12_24_23.pdf"),  # spaces sanitized
    ],
)
def test_pdf_filename_from_name(name, expected):
    assert pdf_filename_from_name(name) == expected


def test_pdf_filename_from_name_empty_stem():
    assert pdf_filename_from_name("pdf") == "document.pdf"


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://www.scituatema.gov/sites/g/files/x/f/uploads/010520.pdf", "010520.pdf"),
        # MMDDYY embedded among other tokens is preferred.
        ("https://www.scituatema.gov/sites/g/files/x/2020-01-05-week-010520.pdf", "010520.pdf"),
        # No 6-digit run: fall back to a sanitized basename.
        ("https://www.scituatema.gov/sites/g/files/x/weekly-log.pdf", "weekly-log.pdf"),
    ],
)
def test_wayback_pdf_filename(url, expected):
    assert wayback_pdf_filename(url) == expected


# ---------------------------------------------------------------- CDX parsing

CDX_JSON = [
    ["urlkey", "timestamp", "original", "mimetype", "statuscode", "digest", "length"],
    ["gov,x)/a", "20190101000000", "https://x/a.pdf", "application/pdf", "200", "AAA", "100"],
    ["gov,x)/a", "20210601120000", "https://x/a.pdf", "application/pdf", "200", "BBB", "110"],
    ["gov,x)/a", "20200101000000", "https://x/a.pdf", "warc/revisit", "-", "AAA", "0"],
    ["gov,x)/a", "20220101000000", "https://x/a.pdf", "application/pdf", "404", "-", "0"],
]


def test_parse_cdx_zips_header():
    rows = parse_cdx(CDX_JSON)
    assert len(rows) == 4
    assert rows[0]["timestamp"] == "20190101000000"
    assert rows[0]["statuscode"] == "200"
    assert rows[0]["original"] == "https://x/a.pdf"


def test_parse_cdx_empty_inputs():
    assert parse_cdx([]) == []
    assert parse_cdx([["header-only"]]) == []
    assert parse_cdx("not a list") == []
    assert parse_cdx(None) == []


def test_parse_cdx_stringifies_values():
    payload = [["timestamp", "statuscode"], [20200101, 200]]
    rows = parse_cdx(payload)
    assert rows == [{"timestamp": "20200101", "statuscode": "200"}]


def test_newest_capture_picks_latest_ok():
    cap = newest_capture(parse_cdx(CDX_JSON))
    # The 404 (20220101) is not usable; the newest 200/revisit is 20210601.
    assert cap is not None
    assert cap["timestamp"] == "20210601120000"


def test_newest_capture_accepts_revisit_status():
    revisit_only = [
        {"timestamp": "20200101000000", "statuscode": "-", "original": "https://x/a.pdf"},
    ]
    cap = newest_capture(revisit_only)
    assert cap is not None
    assert cap["timestamp"] == "20200101000000"


def test_newest_capture_none_when_all_failed():
    failed = [
        {"timestamp": "20220101000000", "statuscode": "404", "original": "https://x/a.pdf"},
        {"timestamp": "20230101000000", "statuscode": "500", "original": "https://x/a.pdf"},
    ]
    assert newest_capture(failed) is None


def test_newest_capture_none_when_empty():
    assert newest_capture([]) is None


# ---------------------------------------------------------------- Wayback PDF hrefs

# An archived old-site (Drupal) year page: PDF links live under /sites/g/files/,
# each rewritten with a Wayback /web/{ts}/ prefix. Non-PDF and non-Drupal links
# must be ignored.
ARCHIVED_PAGE_HTML = """
<ul>
  <li><a href="/web/20200115000000/https://www.scituatema.gov/sites/g/files/vyhlif/f/uploads/010520.pdf">Jan 5</a></li>
  <li><a href="/web/20200115000000/https://www.scituatema.gov/sites/g/files/vyhlif/f/uploads/011220.pdf">Jan 12</a></li>
  <li><a href="https://web.archive.org/web/20200115000000/https://www.scituatema.gov/sites/g/files/vyhlif/f/uploads/011920.pdf">Jan 19</a></li>
  <li><a href="/web/20200115000000/https://www.scituatema.gov/police-department">department page</a></li>
  <li><a href="/web/20200115000000/https://www.scituatema.gov/sites/g/files/vyhlif/f/uploads/010520.pdf">Jan 5 dup</a></li>
</ul>
"""


def test_extract_wayback_pdf_urls_strips_wayback_prefix():
    urls = extract_wayback_pdf_urls(ARCHIVED_PAGE_HTML)
    assert urls == [
        "https://www.scituatema.gov/sites/g/files/vyhlif/f/uploads/010520.pdf",
        "https://www.scituatema.gov/sites/g/files/vyhlif/f/uploads/011220.pdf",
        "https://www.scituatema.gov/sites/g/files/vyhlif/f/uploads/011920.pdf",
    ]


def test_extract_wayback_pdf_urls_excludes_non_pdf_and_non_drupal():
    urls = extract_wayback_pdf_urls(ARCHIVED_PAGE_HTML)
    assert all(u.lower().endswith(".pdf") for u in urls)
    assert all("/sites/g/files/" in u for u in urls)


def test_extract_wayback_pdf_urls_handles_idprefix_and_relative():
    # An 'id_'-suffixed timestamp prefix and a root-relative Drupal path.
    html = (
        '<a href="/web/20200115000000id_/https://www.scituatema.gov'
        '/sites/g/files/vyhlif/f/uploads/020220.pdf">feb</a>'
        '<a href="/sites/g/files/vyhlif/f/uploads/020920.pdf">feb rel</a>'
    )
    urls = extract_wayback_pdf_urls(html)
    assert urls == [
        "https://www.scituatema.gov/sites/g/files/vyhlif/f/uploads/020220.pdf",
        "https://www.scituatema.gov/sites/g/files/vyhlif/f/uploads/020920.pdf",
    ]


def test_extract_wayback_pdf_urls_empty_when_none():
    assert extract_wayback_pdf_urls("<p>archive of a blank page</p>") == []


# ---------------------------------------------------------------- ArcGIS layer select


def _service(*layers):
    return {"layers": list(layers)}


CLOSED_ERA = _service(
    {"id": 0, "name": "2015 Crashes", "type": "Feature Layer"},
    {"id": 1, "name": "2015 Persons", "type": "Feature Layer"},
    {"id": 2, "name": "2015 Vehicles", "type": "Feature Layer"},
)

# 2020 service: names carry the year AND there is an extra Table view we must skip.
YEAR_2020 = _service(
    {"id": 0, "name": "2020 Crashes", "type": "Feature Layer"},
    {"id": 1, "name": "2020 Persons", "type": "Feature Layer"},
    {"id": 2, "name": "2020 Vehicles", "type": "Feature Layer"},
    {"id": 3, "name": "2020 Crashes", "type": "Table"},
)

# Open era: layer order swaps (1=Vehicle, 2=Person) -- name selection must not care.
OPEN_ERA = _service(
    {"id": 0, "name": "MASSDOT_ODP_OPEN Crash", "type": "Feature Layer"},
    {"id": 1, "name": "MASSDOT_ODP_OPEN Vehicle", "type": "Feature Layer"},
    {"id": 2, "name": "MASSDOT_ODP_OPEN Person", "type": "Feature Layer"},
)

ROLES = {"crash": ["crash"], "person": ["person"], "vehicle": ["vehicle"]}


def test_select_layers_closed_era_by_name():
    sel = select_layers(CLOSED_ERA, ROLES)
    assert (sel["crash"]["id"], sel["person"]["id"], sel["vehicle"]["id"]) == (0, 1, 2)


def test_select_layers_open_era_swapped_order():
    sel = select_layers(OPEN_ERA, ROLES)
    # crash=0, but vehicle=1 and person=2 (the swap); name selection is index-agnostic.
    assert sel["crash"]["id"] == 0
    assert sel["vehicle"]["id"] == 1
    assert sel["person"]["id"] == 2


def test_select_layers_2020_skips_table_view():
    sel = select_layers(YEAR_2020, {"crash": ["crash"]})
    # The Table (id 3) shares the name 'Crashes' but must be ignored, leaving the
    # Feature Layer (id 0) as the single unambiguous match.
    assert sel["crash"]["id"] == 0
    assert sel["crash"]["type"] == "Feature Layer"


def test_select_layers_missing_role_raises():
    only_crash = _service({"id": 0, "name": "Crashes", "type": "Feature Layer"})
    with pytest.raises(LookupError, match="person"):
        select_layers(only_crash, {"person": ["person"]})


def test_select_layers_ambiguous_role_raises():
    two_crash = _service(
        {"id": 0, "name": "2020 Crashes", "type": "Feature Layer"},
        {"id": 1, "name": "Crash Detail", "type": "Feature Layer"},
    )
    with pytest.raises(LookupError, match="ambiguous"):
        select_layers(two_crash, {"crash": ["crash"]})


def test_select_layers_ignores_non_feature_layers_entirely():
    # A service that has ONLY a Table for crash must raise, not select the table.
    table_only = _service({"id": 0, "name": "Crashes", "type": "Table"})
    with pytest.raises(LookupError):
        select_layers(table_only, {"crash": ["crash"]})


# ---------------------------------------------------------------- network helpers (mocked)


class _FakeResponse:
    def __init__(self, status_code: int, json_data=None, content: bytes = b""):
        self.status_code = status_code
        self._json = json_data
        self._content = content

    def json(self):
        if self._json is None:
            raise ValueError("no json")
        return self._json

    def iter_content(self, chunk_size):
        for i in range(0, len(self._content), chunk_size):
            yield self._content[i : i + chunk_size]


def test_get_json_retries_on_500_then_succeeds(monkeypatch):
    calls = {"n": 0}

    def fake_get(url, params=None, timeout=None, headers=None, stream=False):
        calls["n"] += 1
        if calls["n"] < 3:
            return _FakeResponse(500)
        return _FakeResponse(200, json_data={"ok": True})

    monkeypatch.setattr(fetch_util.requests, "get", fake_get)
    monkeypatch.setattr(fetch_util.time, "sleep", lambda *_: None)  # no real backoff
    assert get_json("https://gis.crashdata.dot.mass.gov/x", retries=4) == {"ok": True}
    assert calls["n"] == 3


def test_get_json_does_not_retry_4xx(monkeypatch):
    calls = {"n": 0}

    def fake_get(url, params=None, timeout=None, headers=None, stream=False):
        calls["n"] += 1
        return _FakeResponse(404)

    monkeypatch.setattr(fetch_util.requests, "get", fake_get)
    monkeypatch.setattr(fetch_util.time, "sleep", lambda *_: None)
    with pytest.raises(FetchError, match="404"):
        get_json("https://gis.massdot.state.ma.us/missing", retries=4)
    assert calls["n"] == 1  # a genuine 404 is not retried


def test_get_json_exhausts_retries_and_raises(monkeypatch):
    def fake_get(url, params=None, timeout=None, headers=None, stream=False):
        return _FakeResponse(503)

    monkeypatch.setattr(fetch_util.requests, "get", fake_get)
    monkeypatch.setattr(fetch_util.time, "sleep", lambda *_: None)
    with pytest.raises(FetchError, match="after 3 attempts"):
        get_json("https://gis.crashdata.dot.mass.gov/x", retries=2)


def test_download_returns_sha256_and_writes_file(monkeypatch, tmp_path):
    payload = b"%PDF-1.4 fake police log bytes"

    def fake_get(url, params=None, timeout=None, headers=None, stream=False):
        assert stream is True
        return _FakeResponse(200, content=payload)

    monkeypatch.setattr(fetch_util.requests, "get", fake_get)
    monkeypatch.setattr(fetch_util.time, "sleep", lambda *_: None)

    dest = tmp_path / "nested" / "010224.pdf"
    sha = download("https://www.scituatema.gov/DocumentCenter/View/1/010224pdf", dest)

    assert dest.exists()
    assert dest.read_bytes() == payload
    assert sha == sha256_file(dest)  # returned digest matches file on disk
    assert not dest.with_name(dest.name + ".part").exists()  # temp cleaned up
