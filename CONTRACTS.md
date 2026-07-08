# Module contracts — masscrashaudit

Single source of truth for interfaces between modules. If you are building one module,
import from `crashlib.schema` and match these signatures EXACTLY. Full context in
`../crash-pipeline-plan.md` (the plan). Python 3.11+, pandas for logic, no Spark outside `src/`.

## Repo layout and ownership

```
crashlib/            pure-python logic, importable locally AND on Databricks
  schema.py          constants: columns, endpoints, config  (WRITTEN — import, don't redefine)
  normalize.py       location normalization + aliases       (module A)
  zones.py           corridor zone assignment               (module A)
  parse.py           PD dispatch-log PDF parser             (module B)
  match.py           PD<->IMPACT matching                   (module D)
ingest/              runs LOCALLY only
  fetch_impact.py    ArcGIS pull, 3 layers x 2015-present   (module C)
  fetch_pd_logs.py   live CivicPlus + Wayback PDF download  (module C)
  parse_pd_logs.py   PDFs -> mva_incidents/coverage/review  (module B)
  fetch_parcels.py   MassGIS parcels near the 4 zones       (module G)
  upload.py          mirror data/+dims/ to UC volume        (module E)
src/                 Databricks-side (Spark at the boundary only)
  bronze.py silver.py gold_match.py                          (module E)
outputs/
  build_reports.py   gold tables -> 3 report documents      (module F)
  templates/         report markdown templates              (module F)
dims/
  street_aliases.csv raw_pattern,canonical                  (module A seeds)
  corridor_zones.csv (WRITTEN — do not modify)
tests/               pytest; fixtures under tests/fixtures/ (each module tests its own)
run_local.py         end-to-end local pipeline runner       (module E)
databricks.yml, resources/job.yml                            (module E)
```

## DataFrame / CSV schemas (exact column names, in `crashlib/schema.py`)

- `data/mva_incidents.csv`: MVA_COLUMNS = row_id, date (ISO YYYY-MM-DD), time (HHMM string),
  call_type (raw reason text), mva_subtype (one of: `Personal Injury`, `Property Damage Only`,
  `Paper Exchange Only`, `Unspecified`), location_raw, location_qualifier
  (`address`|`vicinity`|`location`|`none`), premise_code (e.g. `SCI 551`, may be empty),
  refer_to_case (e.g. `24-4926-A-AR`, may be empty), source_file, page (int).
  MVA rows only. row_id = sha1(source_file|page|raw_line)[:16].
- `data/pd_coverage.csv`: COVERAGE_COLUMNS = week_start, week_end (ISO dates from the PDF
  From/Thru header, never the filename), source_file, parsed_row_count (all call types),
  mva_count, status (`parsed`|`unparseable`|`not_posted`|`pending_records_request`).
- `data/parse_review.csv`: REVIEW_COLUMNS = row_id, source_file, page, reason, raw_text.
- `data/manual_overrides.csv`: OVERRIDE_COLUMNS = row_id, field, value, note. Applied LAST by
  parse_pd_logs.py (overwrite that field on that row).
- `data/impact_{crash,person,vehicle}.csv`: raw union of `outFields=*` across years, plus
  `_year`, `_service_url`, `_snapshot_date` (ISO). Missing columns filled with ''.
- `data/pd_log_sources.csv`: file, source_url, retrieved_at, sha256.
- `data/parcels_zones.csv`: PARCEL_COLUMNS = zone, loc_id, site_addr, owner, use_code,
  use_desc, lot_size_acres, total_value, dist_ft, publicly_owned (bool), residential (bool),
  source_url.
- gold matches: MATCH_COLUMNS = pd_row_id, crash_numb, match_method
  (`report_id_exact`|`heuristic`), score (float or ''), tier, zone, zone_proximity,
  pd_date, pd_time, pd_location, pd_subtype, impact_date, impact_time, impact_rdwy,
  impact_severity, crash_rpt_ids, rmv_doc_ids, crash_status, snapshot_date.
- gold discrepancies: DISCREPANCY_COLUMNS = MATCH_COLUMNS + review_status ('' initially),
  verified_absent ('' initially), source_file, source_url.

Tiers (schema.TIERS): matched, probable, pd_only_injury, pd_only_pdo, pd_only_nonreportable,
pd_only_recent, impact_only, no_pd_coverage.

## Function signatures

`crashlib/normalize.py` (module A):
- `load_aliases(path) -> list[tuple[str, str]]`  # (raw_pattern, canonical), longest-first
- `normalize_location(raw: str, aliases) -> str`  # uppercase -> strip premise codes `[SCI nnn]`
  -> strip route tokens (`Rte 3A`, `Rte SR3A N`, `Rte 800`, `Rte 1 S`, bare `Rte`) -> strip
  punctuation (keep `+` and `/` as intersection separators, normalize both to ` / `) ->
  expand suffixes (RD->ROAD, ST->STREET, AVE->AVENUE, HWY->HIGHWAY, PKWY->PARKWAY, LN->LANE,
  DR->DRIVE, CT->COURT) -> apply alias map -> collapse whitespace
- `tokenize(canonical: str) -> set[str]`  # excludes GENERIC_TOKENS (ROAD, STREET, HIGHWAY,
  AVENUE, LANE, DRIVE, COURT, PARKWAY, WAY, NORTH, SOUTH, EAST, WEST, N, S, E, W, OF, THE)
- `split_intersection(canonical: str) -> list[str]`  # on ' / '

`crashlib/zones.py` (module A):
- `load_zones(path=schema.ZONES_CSV) -> list[Zone]`  # Zone dataclass: name, cross_canonical,
  lat, lon, radius_ft
- `assign_zone(canonical_location: str, lat, lon, zones) -> tuple[str|None, str|None]`
  # name-based: canonical mentions a 3A canonical (CHIEF JUSTICE CUSHING HIGHWAY or MA-3A —
  after aliasing both collapse to ROUTE 3A, see aliases) AND the zone cross street -> ('Zone','at')
  # coordinate-based: haversine within radius_ft -> ('Zone','at'); within 3x radius -> ('Zone','near')
  # name-based with distance qualifier upstream is handled by caller passing proximity hint

`crashlib/parse.py` (module B):
- `parse_log_pdf(pdf_path: str|Path) -> dict` with keys:
  `entries: list[dict]` (MVA_COLUMNS minus source_file/page filled by caller? NO — include them),
  `coverage: dict` (COVERAGE_COLUMNS for this file), `review: list[dict]` (REVIEW_COLUMNS).
  Must handle: `M V A` spaced letters (whitespace-insensitive regex), three location labels
  (`Location/Address:`, `Vicinity of:`, `Location:`) plus missing location, `For Date:` section
  tracking, entries whose location line falls on the next page, 9-day overlapping logs,
  `_redacted` files, image-only PDFs (zero text -> coverage.status='unparseable').

`crashlib/match.py` (module D):
- `run_matching(mva: DataFrame, impact: DataFrame, aliases, zones, coverage: DataFrame,
   config: dict = schema.MATCH_CONFIG, snapshot_date: str) -> tuple[DataFrame, DataFrame]`
  # returns (matches, discrepancies) per MATCH_COLUMNS/DISCREPANCY_COLUMNS
  # Pass 1: exact join on report id — impact.CRASH_RPT_IDS split on ',' / whitespace, strip,
  #   optional '-AC' suffix, vs a pd report-number column when the records-request index arrives
  #   (mva has no report numbers today: pass 1 is a no-op unless column `pd_report_no` present).
  # Pass 2: block on date +/-1 day (+/-7 when config['delayed_keywords'] hit in call_type/location),
  #   score = renormalized weighted sum, weights: time .45, location .45, severity .10;
  #   time: full credit <=2h, linear to 0 at 24h; location: token overlap on normalized names,
  #   cross-street agreement counts double, primary-3A-only agreement capped at 0.5 of the
  #   location component, landmark-only (0 street tokens) -> force tier<=probable;
  #   severity conflict (both present, disagree PI vs PDO) caps tier at probable.
  # Greedy 1:1 assignment by descending score. Thresholds: matched>=.8, probable>=.5.
  # Tiering of unmatched PD rows: subtype Personal Injury & older than lag_days(90) ->
  #   pd_only_injury; Property Damage Only -> pd_only_pdo; Paper Exchange Only/Unspecified ->
  #   pd_only_nonreportable; younger than lag_days -> pd_only_recent.
  # Unmatched IMPACT rows: week in coverage.status=='parsed' -> impact_only, else no_pd_coverage.

## Verified facts to build against (do NOT re-research)

- IMPACT endpoints (in schema.py): 2015-2019 `CrashClosedYear{Y}` (layers 0=Crash,1=Person,2=Vehicle);
  2020 `Roads/CrashClosedYears` (0=Crash,1=Person,2=Vehicle); 2021+ `MASSDOT_ODP_OPEN_{Y}`
  (2023='MASSDOT_ODP_OPEN_2023v'; layers 0=Crash,1=Vehicle,2=Person — SWAPPED). Select layers by
  NAME. `where=CITY_TOWN_NAME='SCITUATE'`, outFields=*, returnGeometry=false. Retry on HTTP 500
  (2026 service flaky). Fail loudly on missing service.
- PD log pages: /1425 (2023), /1424 (2024), /1422 + /1423 (2025, overlapping — union). PDFs at
  `/DocumentCenter/View/{id}/{MMDDYY}pdf`. Wayback CDX for 2019-2022 year pages; download via
  `https://web.archive.org/web/{ts}id_/{original}`. 2018 never existed; Sept-Dec 2019 never posted.
- Report IDs: `CRASH_RPT_IDS` like ' 24-6357-AC' through early 2025, bare ' 25-12716' after.
- Time equivalence verified: PD log HHMM == IMPACT CRASH_TIME_2 to the minute (9/12 March 2024).
- CRASH_TIME (2015-2017) vs CRASH_TIME_2 (2018+). Use LAT/LON not X/Y.
- Zone centroids (in dims/corridor_zones.csv): First Parish 42.196746,-70.768746; Mann Lot
  42.207203,-70.780528; Booth Hill 42.213739,-70.789254; Henry Turner Bailey 42.216578,-70.794285.

## Style

Match plan terminology. Type hints. No print in crashlib (return data); ingest scripts print
progress. Every ingest script idempotent and re-runnable. No em-dashes in report prose.
