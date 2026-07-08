"""Download Scituate PD weekly dispatch-log PDFs.

Runs LOCALLY. Two sources:
  1. live CivicPlus year pages (schema.PD_LOG_PAGES) -- extract
     /DocumentCenter/View/{id}/{name}pdf links, save to data/pd_logs/{year}/{MMDDYY}.pdf
  2. the Wayback Machine (schema.WAYBACK_YEARS) -- CDX query for the newest capture
     of each old-site year page, extract the old Drupal /sites/g/files/ PDF hrefs,
     then CDX-lookup each PDF and download via
     https://web.archive.org/web/{timestamp}id_/{original_url}. Unrecoverable PDFs
     are logged, not fatal (the plan expects gaps; records requests fill them).

Every downloaded file is appended to data/pd_log_sources.csv
(file, source_url, retrieved_at, sha256). Idempotent: already-recorded names and
already-recorded content hashes are skipped, so re-runs only fetch what is new.
Politeness: 1s sleep between Wayback requests.

Usage:
    python ingest/fetch_pd_logs.py
    python ingest/fetch_pd_logs.py --years 2024 --live-only --limit 2
"""
from __future__ import annotations

import argparse
import csv
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from crashlib import schema
from crashlib.fetch_util import (
    CDX_API,
    FetchError,
    download,
    extract_document_center_links,
    extract_wayback_pdf_urls,
    get_json,
    get_text,
    newest_capture,
    parse_cdx,
    pdf_filename_from_name,
    sha256_file,
    wayback_pdf_filename,
)

LIVE_BASE = "https://www.scituatema.gov"
PD_LOGS_DIR = schema.DATA_DIR / "pd_logs"
SOURCES_CSV = schema.DATA_DIR / "pd_log_sources.csv"
SOURCES_COLUMNS = ["file", "source_url", "retrieved_at", "sha256"]
WAYBACK_SLEEP_S = 1.0


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class SourceLedger:
    """data/pd_log_sources.csv as an idempotency ledger (skip by name or sha256)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.names: set[str] = set()
        self.shas: set[str] = set()
        if path.exists():
            with open(path, newline="", encoding="utf-8") as fh:
                for row in csv.DictReader(fh):
                    self.names.add(row.get("file", ""))
                    self.shas.add(row.get("sha256", ""))

    def has_name(self, file: str) -> bool:
        return file in self.names

    def has_sha(self, sha: str) -> bool:
        return sha in self.shas

    def append(self, file: str, source_url: str, sha: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_header = not self.path.exists()
        with open(self.path, "a", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=SOURCES_COLUMNS)
            if write_header:
                writer.writeheader()
            writer.writerow(
                {"file": file, "source_url": source_url, "retrieved_at": _now_iso(), "sha256": sha}
            )
        self.names.add(file)
        self.shas.add(sha)


class Budget:
    """--limit N: cap the number of NEW downloads in one run (0 = unlimited)."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.used = 0

    def exhausted(self) -> bool:
        return self.limit > 0 and self.used >= self.limit

    def spend(self) -> None:
        self.used += 1


def _rel_path(dest: Path) -> str:
    return dest.relative_to(schema.REPO_ROOT).as_posix()


def _already_have(dest: Path, rel: str, source_url: str, ledger: SourceLedger) -> bool:
    """True if this file needs no download; re-records an on-disk file missing
    from the ledger so the CSV stays a complete manifest."""
    if ledger.has_name(rel):
        print(f"  skip (in ledger): {rel}")
        return True
    if dest.exists():
        sha = sha256_file(dest)
        if not ledger.has_sha(sha):
            ledger.append(rel, source_url, sha)
            print(f"  re-recorded existing file: {rel}")
        else:
            print(f"  skip (exists on disk): {rel}")
        return True
    return False


def _download_and_record(url: str, dest: Path, rel: str, ledger: SourceLedger) -> bool:
    """Download one PDF; drop it again if the content is already recorded."""
    sha = download(url, dest)
    if ledger.has_sha(sha):
        dest.unlink()
        print(f"  skip (duplicate content): {rel}")
        return False
    ledger.append(rel, url, sha)
    print(f"  ok: {rel} sha256={sha[:12]}...")
    return True


def fetch_live(years: set[int] | None, ledger: SourceLedger, budget: Budget) -> int:
    """Fetch PDFs linked from the live CivicPlus year pages. Returns new-download count."""
    downloaded = 0
    for year in sorted(schema.PD_LOG_PAGES):
        if years and year not in years:
            continue
        seen_urls: set[str] = set()  # the two 2025 pages overlap; union them
        for page_url in schema.PD_LOG_PAGES[year]:
            print(f"live {year}: {page_url}")
            html = get_text(page_url)
            links = extract_document_center_links(html, LIVE_BASE)
            print(f"  {len(links)} PDF links on page")
            for url, name in links:
                if budget.exhausted():
                    return downloaded
                if url in seen_urls:
                    continue
                seen_urls.add(url)
                dest = PD_LOGS_DIR / str(year) / pdf_filename_from_name(name)
                rel = _rel_path(dest)
                if _already_have(dest, rel, url, ledger):
                    continue
                if _download_and_record(url, dest, rel, ledger):
                    downloaded += 1
                    budget.spend()
    return downloaded


def fetch_wayback(
    years: set[int] | None, ledger: SourceLedger, budget: Budget
) -> tuple[int, list[str]]:
    """Fetch PDFs for the Wayback-only years. Returns (new-download count, unrecoverable)."""
    downloaded = 0
    unrecoverable: list[str] = []
    for year in schema.WAYBACK_YEARS:
        if years and year not in years:
            continue
        pattern = schema.WAYBACK_PAGE_PATTERN.format(year=year)
        print(f"wayback {year}: CDX query for year page {pattern}")
        captures = parse_cdx(get_json(CDX_API, params={"url": pattern, "output": "json"}))
        time.sleep(WAYBACK_SLEEP_S)
        page_capture = newest_capture(captures)
        if page_capture is None:
            unrecoverable.append(f"{year} year page: no Wayback capture of {pattern}")
            continue
        page_url = (
            f"https://web.archive.org/web/{page_capture['timestamp']}/{page_capture['original']}"
        )
        html = get_text(page_url)
        time.sleep(WAYBACK_SLEEP_S)
        pdf_urls = extract_wayback_pdf_urls(html)
        print(f"  capture {page_capture['timestamp']}: {len(pdf_urls)} PDF links")
        for pdf_url in pdf_urls:
            if budget.exhausted():
                return downloaded, unrecoverable
            dest = PD_LOGS_DIR / str(year) / wayback_pdf_filename(pdf_url)
            rel = _rel_path(dest)
            if _already_have(dest, rel, pdf_url, ledger):
                continue
            pdf_captures = parse_cdx(get_json(CDX_API, params={"url": pdf_url, "output": "json"}))
            time.sleep(WAYBACK_SLEEP_S)
            pdf_capture = newest_capture(pdf_captures)
            if pdf_capture is None:
                unrecoverable.append(f"{year}: no Wayback capture of {pdf_url}")
                continue
            snapshot_url = (
                f"https://web.archive.org/web/{pdf_capture['timestamp']}id_/"
                f"{pdf_capture['original']}"
            )
            try:
                if _download_and_record(snapshot_url, dest, rel, ledger):
                    downloaded += 1
                    budget.spend()
            except FetchError as exc:
                unrecoverable.append(f"{year}: download failed for {snapshot_url}: {exc}")
            time.sleep(WAYBACK_SLEEP_S)
    return downloaded, unrecoverable


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--years", nargs="+", type=int, metavar="YYYY", help="subset of years")
    parser.add_argument("--live-only", action="store_true", help="skip the Wayback fetcher")
    parser.add_argument("--wayback-only", action="store_true", help="skip the live fetcher")
    parser.add_argument(
        "--limit", type=int, default=0, metavar="N",
        help="stop after N new downloads (smoke tests); 0 = unlimited",
    )
    args = parser.parse_args(argv)
    if args.live_only and args.wayback_only:
        parser.error("--live-only and --wayback-only are mutually exclusive")

    years = set(args.years) if args.years else None
    ledger = SourceLedger(SOURCES_CSV)
    budget = Budget(args.limit)
    unrecoverable: list[str] = []
    total = 0

    try:
        if not args.wayback_only:
            total += fetch_live(years, ledger, budget)
        if not args.live_only:
            wayback_count, unrecoverable = fetch_wayback(years, ledger, budget)
            total += wayback_count
    except FetchError as exc:
        print(f"ERROR: fetch failed: {exc}", file=sys.stderr)
        return 1

    print(f"done: {total} new PDFs this run; ledger {SOURCES_CSV} ({len(ledger.names)} files)")
    if unrecoverable:
        print(f"{len(unrecoverable)} unrecoverable item(s):", file=sys.stderr)
        for item in unrecoverable:
            print(f"  UNRECOVERABLE: {item}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
