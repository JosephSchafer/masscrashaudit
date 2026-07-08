"""Pull Scituate crash/person/vehicle rows from MassDOT IMPACT ArcGIS services.

Runs LOCALLY. For each year 2015..current: resolve the FeatureServer via
crashlib.schema.impact_service_url, select layers by NAME (never index), query
with the town WHERE clause, and accumulate into data/impact_{crash,person,vehicle}.csv
(union of columns across years, missing='') plus data/impact_snapshot.json.

A year whose service is missing or erroring FAILS the whole run with a nonzero
exit -- a year is never silently skipped. Re-running with --years refreshes just
those years in place (rows for other years are kept).

Usage:
    python ingest/fetch_impact.py
    python ingest/fetch_impact.py --years 2024 2025 --crash-only
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from crashlib import schema
from crashlib.fetch_util import FetchError, get_json, select_layers

FIRST_YEAR = 2015
ALL_ROLES = ["crash", "person", "vehicle"]
META_COLUMNS = ["_year", "_service_url", "_snapshot_date"]
SNAPSHOT_JSON = schema.DATA_DIR / "impact_snapshot.json"


def query_layer_rows(layer_url: str, where: str) -> list[dict]:
    """All attribute rows from one layer, paging defensively with resultOffset."""
    rows: list[dict] = []
    offset = 0
    while True:
        payload = get_json(
            layer_url + "/query",
            params={
                "where": where,
                "outFields": "*",
                "returnGeometry": "false",
                "f": "json",
                "resultOffset": offset,
            },
        )
        if not isinstance(payload, dict) or "error" in payload:
            raise FetchError(f"query failed for {layer_url}: {payload!r}")
        features = payload.get("features", [])
        rows.extend(feature.get("attributes", {}) for feature in features)
        if not features or not payload.get("exceededTransferLimit"):
            break
        offset += len(features)
    return rows


def fetch_year(year: int, snapshot_date: str, roles: list[str]) -> dict[str, list[dict]]:
    """Fetch the requested layers for one year; raises FetchError/LookupError loudly."""
    service_url = schema.impact_service_url(year)
    root = get_json(service_url, params={"f": "json"})
    if not isinstance(root, dict) or "error" in root or "layers" not in root:
        raise FetchError(
            f"IMPACT service for {year} is missing or erroring at {service_url}: "
            f"{root if not isinstance(root, dict) else root.get('error', 'no layers key')!r}"
        )
    layers = select_layers(root, {role: schema.IMPACT_LAYER_NAMES[role] for role in roles})
    per_role: dict[str, list[dict]] = {}
    for role in roles:
        layer = layers[role]
        rows = query_layer_rows(f"{service_url}/{layer['id']}", schema.TOWN_WHERE)
        for row in rows:
            row["_year"] = year
            row["_service_url"] = service_url
            row["_snapshot_date"] = snapshot_date
        per_role[role] = rows
        print(f"  {year} {role}: {len(rows)} rows (layer {layer['id']} {layer.get('name')!r})")
    return per_role


def read_existing_rows(path: Path, exclude_years: set[str]) -> list[dict]:
    """Rows already in a CSV, minus the years being refreshed this run."""
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as fh:
        return [row for row in csv.DictReader(fh) if row.get("_year") not in exclude_years]


def write_union_csv(path: Path, rows: list[dict]) -> None:
    """Write rows with the union of all columns (first-seen order, meta last, missing='')."""
    columns: list[str] = []
    for row in rows:
        for key in row:
            if key not in META_COLUMNS and key not in columns:
                columns.append(key)
    columns.extend(META_COLUMNS)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns, restval="")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: ("" if value is None else value) for key, value in row.items()})


def load_snapshot() -> dict:
    if SNAPSHOT_JSON.exists():
        try:
            existing = json.loads(SNAPSHOT_JSON.read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                return existing
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--years", nargs="+", type=int, metavar="YYYY",
        help=f"subset of years to fetch (default {FIRST_YEAR}..current year)",
    )
    parser.add_argument(
        "--crash-only", action="store_true",
        help="fetch only the crash layer (person/vehicle CSVs left untouched)",
    )
    args = parser.parse_args(argv)

    years = args.years or list(range(FIRST_YEAR, date.today().year + 1))
    roles = ["crash"] if args.crash_only else ALL_ROLES
    snapshot_date = date.today().isoformat()

    accumulated: dict[str, list[dict]] = {role: [] for role in roles}
    snapshot = load_snapshot()
    snapshot_years = snapshot.setdefault("years", {})

    for year in years:
        print(f"fetching IMPACT {year} ({schema.impact_service_url(year)})")
        try:
            per_role = fetch_year(year, snapshot_date, roles)
        except (FetchError, LookupError) as exc:
            print(f"ERROR: IMPACT year {year} failed: {exc}", file=sys.stderr)
            print(
                "Refusing to continue -- a missing year must never be silently skipped. "
                "Check whether the service moved (era map in crashlib/schema.py) or use "
                "the CDP extraction form as a manual fallback.",
                file=sys.stderr,
            )
            return 1
        for role in roles:
            accumulated[role].extend(per_role[role])
        entry = snapshot_years.setdefault(str(year), {})
        entry["service_url"] = schema.impact_service_url(year)
        entry["snapshot_date"] = snapshot_date
        entry.setdefault("row_counts", {}).update(
            {role: len(per_role[role]) for role in roles}
        )

    schema.DATA_DIR.mkdir(parents=True, exist_ok=True)
    fetched_years = {str(year) for year in years}
    for role in roles:
        path = schema.DATA_DIR / f"impact_{role}.csv"
        rows = read_existing_rows(path, fetched_years) + accumulated[role]
        write_union_csv(path, rows)
        print(f"wrote {path} ({len(rows)} rows total, {len(accumulated[role])} from this run)")

    snapshot["snapshot_date"] = snapshot_date
    snapshot["generated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    snapshot["town_where"] = schema.TOWN_WHERE
    snapshot["last_run"] = {"years": [str(y) for y in years], "roles": roles}
    SNAPSHOT_JSON.write_text(json.dumps(snapshot, indent=2, sort_keys=True), encoding="utf-8")
    print(f"wrote {SNAPSHOT_JSON}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
