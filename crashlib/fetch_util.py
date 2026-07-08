"""HTTP helpers and pure parsers for the local ingest fetchers.

Network helpers: ``get_json``, ``get_text``, ``download`` (returns sha256).
Pure parsers (unit-tested against inline fixtures, never touch the network):
``extract_document_center_links``, ``pdf_filename_from_name``, ``parse_cdx``,
``newest_capture``, ``extract_wayback_pdf_urls``, ``wayback_pdf_filename``,
``select_layers``.
"""
from __future__ import annotations

import hashlib
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import requests

# Hosts that reject the default python-requests User-Agent; send a browser UA.
BROWSER_UA_HOSTS = ("scituatema.gov", "web.archive.org")
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

CDX_API = "http://web.archive.org/cdx/search/cdx"

_CHUNK_SIZE = 65536


class FetchError(RuntimeError):
    """A URL could not be fetched (after retries, where retrying applies)."""


# ---------------------------------------------------------------- network helpers


def _headers_for(url: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    """Default headers for a URL: browser User-Agent for hosts that need it."""
    netloc = urlparse(url).netloc.lower()
    headers: dict[str, str] = {}
    if any(netloc == host or netloc.endswith("." + host) for host in BROWSER_UA_HOSTS):
        headers["User-Agent"] = BROWSER_USER_AGENT
    if extra:
        headers.update(extra)
    return headers


def _get_with_retries(
    url: str,
    params: dict[str, Any] | None,
    retries: int,
    timeout: float,
    headers: dict[str, str] | None = None,
    stream: bool = False,
) -> requests.Response:
    """GET with exponential backoff on HTTP 5xx and network errors.

    The 2026 IMPACT service intermittently returns HTTP 500; those are retried
    (sleep 1s, 2s, 4s, ...). HTTP 4xx is NOT retried: it means the resource is
    genuinely missing and callers must fail loudly rather than stall.
    Total attempts = retries + 1.
    """
    last_error = ""
    for attempt in range(retries + 1):
        if attempt > 0:
            time.sleep(2 ** (attempt - 1))
        try:
            resp = requests.get(
                url,
                params=params,
                timeout=timeout,
                headers=_headers_for(url, headers),
                stream=stream,
            )
        except requests.RequestException as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            continue
        if resp.status_code >= 500:
            last_error = f"HTTP {resp.status_code}"
            continue
        if resp.status_code >= 400:
            raise FetchError(f"GET {url} returned HTTP {resp.status_code} (not retried)")
        return resp
    raise FetchError(f"GET {url} failed after {retries + 1} attempts (last error: {last_error})")


def get_json(
    url: str,
    params: dict[str, Any] | None = None,
    retries: int = 4,
    timeout: float = 90,
    headers: dict[str, str] | None = None,
) -> Any:
    """GET a JSON document (dict or list) with retry on 5xx / network errors."""
    resp = _get_with_retries(url, params, retries, timeout, headers=headers)
    try:
        return resp.json()
    except ValueError as exc:
        raise FetchError(f"GET {url} returned non-JSON response: {exc}") from exc


def get_text(
    url: str,
    params: dict[str, Any] | None = None,
    retries: int = 4,
    timeout: float = 90,
    headers: dict[str, str] | None = None,
) -> str:
    """GET a text document (HTML page) with retry on 5xx / network errors."""
    return _get_with_retries(url, params, retries, timeout, headers=headers).text


def download(
    url: str,
    dest: str | Path,
    headers: dict[str, str] | None = None,
    retries: int = 4,
    timeout: float = 90,
) -> str:
    """Download ``url`` to ``dest`` (atomic via .part rename), return sha256 hex."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    resp = _get_with_retries(url, None, retries, timeout, headers=headers, stream=True)
    digest = hashlib.sha256()
    tmp = dest.with_name(dest.name + ".part")
    with open(tmp, "wb") as fh:
        for chunk in resp.iter_content(_CHUNK_SIZE):
            if chunk:
                fh.write(chunk)
                digest.update(chunk)
    tmp.replace(dest)
    return digest.hexdigest()


def sha256_file(path: str | Path) -> str:
    """sha256 hex digest of a file already on disk."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------- live CivicPlus parsing

_DOC_CENTER_RE = re.compile(
    r"""href\s*=\s*["']"""
    r"""([^"']*?/DocumentCenter/View/\d+(?:/([^"'?#]*))?(?:[?#][^"']*)?)"""
    r"""["']""",
    re.IGNORECASE,
)


def extract_document_center_links(html: str, base_url: str) -> list[tuple[str, str]]:
    """Extract ``/DocumentCenter/View/{id}/{name}pdf`` links from a CivicPlus page.

    Returns (absolute_url, name) pairs in page order, deduplicated by URL.
    Only links whose name segment ends in 'pdf' (CivicPlus drops the dot) count.
    """
    links: list[tuple[str, str]] = []
    seen: set[str] = set()
    for match in _DOC_CENTER_RE.finditer(html):
        href, name = match.group(1), match.group(2) or ""
        if not name.lower().endswith("pdf"):
            continue
        url = urljoin(base_url, href)
        if url in seen:
            continue
        seen.add(url)
        links.append((url, name))
    return links


def pdf_filename_from_name(name: str) -> str:
    """Local filename for a DocumentCenter name segment: '010224pdf' -> '010224.pdf'."""
    stem = re.sub(r"\.?pdf$", "", name, flags=re.IGNORECASE)
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-")
    if not stem:
        stem = "document"
    return stem + ".pdf"


# ---------------------------------------------------------------- Wayback CDX parsing


def parse_cdx(payload: Any) -> list[dict[str, str]]:
    """Parse CDX API output=json (first row = field names) into a list of dicts."""
    if not isinstance(payload, list) or not payload:
        return []
    header = [str(field) for field in payload[0]]
    return [dict(zip(header, (str(value) for value in row))) for row in payload[1:]]


def newest_capture(
    captures: list[dict[str, str]],
    allowed_statuses: tuple[str, ...] = ("200", "-"),
) -> dict[str, str] | None:
    """Newest usable capture ('-' status = revisit record), or None if none exist."""
    usable = [
        cap for cap in captures
        if cap.get("statuscode", "-") in allowed_statuses and cap.get("timestamp")
    ]
    if not usable:
        return None
    return max(usable, key=lambda cap: cap["timestamp"])


_HREF_RE = re.compile(r"""href\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_WAYBACK_PREFIX_RE = re.compile(
    r"^(?:(?:https?:)?//web\.archive\.org)?/web/\d+[a-z_]*/", re.IGNORECASE
)


def extract_wayback_pdf_urls(
    html: str, original_base: str = "https://www.scituatema.gov"
) -> list[str]:
    """Extract original-site PDF URLs (old Drupal ``/sites/g/files/`` paths) from
    an archived page, stripping any Wayback ``/web/{timestamp}.../`` rewriting.

    Returns absolute original URLs in page order, deduplicated.
    """
    urls: list[str] = []
    seen: set[str] = set()
    for match in _HREF_RE.finditer(html):
        href = _WAYBACK_PREFIX_RE.sub("", match.group(1))
        href = href.split("#", 1)[0].split("?", 1)[0]
        if "/sites/g/files/" not in href or not href.lower().endswith(".pdf"):
            continue
        url = href if href.lower().startswith("http") else urljoin(original_base + "/", href)
        if url in seen:
            continue
        seen.add(url)
        urls.append(url)
    return urls


_SIX_DIGITS_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")


def wayback_pdf_filename(original_url: str) -> str:
    """Local filename for an old-site PDF URL: prefer the MMDDYY run in the basename."""
    basename = urlparse(original_url).path.rsplit("/", 1)[-1]
    stem = re.sub(r"\.pdf$", "", basename, flags=re.IGNORECASE)
    match = _SIX_DIGITS_RE.search(stem)
    if match:
        return match.group(1) + ".pdf"
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-")
    if not stem:
        stem = "document"
    return stem + ".pdf"


# ---------------------------------------------------------------- ArcGIS layer selection


def select_layers(service_json: dict, keywords: dict[str, list[str]]) -> dict[str, dict]:
    """Pick FeatureServer layers by NAME keyword (case-insensitive), one per role.

    Only entries with type 'Feature Layer' are considered (the 2020 service also
    exposes a table view). Raises LookupError when a role has zero or more than
    one match -- never guess silently.
    """
    feature_layers = [
        layer
        for layer in service_json.get("layers", [])
        if str(layer.get("type", "")).lower() == "feature layer"
    ]
    available = [str(layer.get("name", "")) for layer in feature_layers]

    def hits(layer: dict, kws: list[str]) -> bool:
        name = str(layer.get("name", "")).lower()
        return any(kw.lower() in name for kw in kws)

    selected: dict[str, dict] = {}
    for role, kws in keywords.items():
        matches = [layer for layer in feature_layers if hits(layer, kws)]
        if len(matches) > 1:
            # Real services name every layer with 'Crash' (e.g. '2015 Crashes',
            # '2015 Person Level Crash Details'): a layer that also matches a
            # DIFFERENT role's keywords belongs to that role, not this one.
            other_kws = [kw for r, k in keywords.items() if r != role for kw in k]
            narrowed = [layer for layer in matches if not hits(layer, other_kws)]
            if narrowed:
                matches = narrowed
        if len(matches) > 1:
            # The 2020 service also exposes a database view named like
            # 'MASSDOT.dbo.vCRASHCLOSEDYEAR2020_CRASH' with type 'Feature Layer'.
            # Prefer the human-named layer (no dots in the name).
            named = [
                layer for layer in matches if "." not in str(layer.get("name", ""))
            ]
            if named:
                matches = named
        if not matches:
            raise LookupError(
                f"no Feature Layer matching {role!r} (keywords {kws}); available: {available}"
            )
        if len(matches) > 1:
            names = [str(layer.get("name", "")) for layer in matches]
            raise LookupError(f"ambiguous Feature Layers for {role!r}: {names}")
        selected[role] = matches[0]
    return selected
