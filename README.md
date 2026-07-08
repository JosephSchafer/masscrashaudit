# masscrashaudit

A repeatable civic data pipeline that assembles the crash history of the four major
Route 3A intersections in North Scituate, Massachusetts (First Parish Rd, Mann Lot Rd,
Booth Hill Rd, Henry Turner Bailey Rd) from MassDOT IMPACT and Scituate Police
dispatch records, and audits police-responded crashes against the state crash
database town-wide.

The heavy lifting (scraping, parsing, scoring, matching) is plain pandas in
`crashlib/`, unit-testable with no cloud. Spark appears only at the Delta read/write
boundary inside `src/`. The same normalize/dedupe/zone/match logic runs two ways:
locally via `run_local.py`, and on Databricks Free Edition serverless via the asset
bundle.

## Quickstart

Python 3.11+ required. From the repo root:

```bash
# 1. Install dependencies
python -m pip install -r requirements.txt

# 2. Fetch source data LOCALLY (the Databricks workspace has no outbound internet)
python ingest/fetch_impact.py          # MassDOT IMPACT crash/person/vehicle CSVs
python ingest/fetch_pd_logs.py         # Scituate PD weekly dispatch-log PDFs

# 3. Parse the PD PDFs into the tabular inputs
python ingest/parse_pd_logs.py         # -> data/mva_incidents.csv, data/pd_coverage.csv

# 4. Run the whole pipeline locally (no Spark, no cloud) and export the gold CSVs
python run_local.py                    # -> data/gold_matches.csv, data/gold_discrepancies.csv,
                                       #    data/gold_zone_summary.csv, then builds reports
python run_local.py --skip-reports     # gold CSVs only, skip the report render
```

`run_local.py` is the fast inner loop and the offline system of record. The gold
CSVs it writes are authoritative; the Databricks workspace is disposable and
rebuildable from the same inputs.

### Databricks Free Edition (serverless) run

One time, authenticate the CLI profile (OAuth U2M against the Free Edition
workspace). Every command below passes `--profile crashaudit` explicitly, because the
default CLI profile points at a different (work) account:

```bash
databricks auth login --profile crashaudit --host https://dbc-3f5fca86-1c49.cloud.databricks.com
```

Then upload the local inputs to the Unity Catalog volume and run the job:

```bash
# Mirror data/*.csv + dims/*.csv + known_crashes.csv to /Volumes/workspace/crash/raw/
python ingest/upload.py --profile crashaudit          # add --dry-run to preview
python ingest/upload.py --profile crashaudit --dry-run

# Validate, deploy, and run the single serverless job
databricks bundle validate --profile crashaudit
databricks bundle deploy -t dev --profile crashaudit
databricks bundle run crash_pipeline_job --profile crashaudit
```

A fresh clone reaches a working pipeline in two commands: `ingest/upload.py`, then
`bundle deploy && bundle run`.

The job is a single serverless task that runs bronze then silver then gold
in-process (`src/run_pipeline.py`). There are no cluster specs anywhere in the bundle,
which is what selects serverless on Free Edition. Deps (pandas, pypdf) install through
the serverless `environment` spec in `resources/job.yml`; `crashlib/` ships with the
bundle sync.

Free Edition notes: the default catalog is `workspace` (there is no `main`); it is a
bundle variable, so `--var="catalog=..."` moves the whole pipeline. Quota is per
account and unforgiving, so the job is manually triggered with no schedule.

## Repo map

```
crashlib/            pure-python logic, importable locally AND on Databricks
  schema.py          columns, endpoints, config  (single source of truth)
  normalize.py       location normalization + street aliases
  zones.py           corridor zone assignment (name + coordinate based)
  parse.py           PD dispatch-log PDF parser
  match.py           PD <-> IMPACT matching and tiering
  pipeline.py        shared pandas transforms (type/normalize/dedupe/zone/summary)
                     used by BOTH src/silver+gold and run_local -- one implementation
  fetch_util.py      HTTP helpers + pure parsers for the local fetchers
ingest/              runs LOCALLY only (workspace has no outbound internet)
  fetch_impact.py    ArcGIS pull, 3 layers x 2015-present
  fetch_pd_logs.py   live CivicPlus + Wayback PDF download
  parse_pd_logs.py   PDFs -> mva_incidents / pd_coverage / parse_review
  upload.py          mirror data/ + dims/ to the UC volume via databricks-sdk
src/                 Databricks-side (Spark only at the Delta boundary)
  bronze.py          raw CSVs -> bronze_* tables, schema-on-read, CREATE OR REPLACE
  silver.py          type, normalize, dedupe, assign zones -> silver_* tables
  gold_match.py      matching + tiered discrepancies + zone summary -> gold_* tables
  run_pipeline.py    the one serverless task: bronze -> silver -> gold in-process
outputs/
  build_reports.py   gold tables -> report documents
  templates/         report markdown templates
dims/
  street_aliases.csv raw_pattern,canonical
  corridor_zones.csv zone,cross_canonical,lat,lon,radius_ft
data/                local staging (gitignored; see privacy note)
tests/               pytest; fixtures under tests/fixtures/
run_local.py         end-to-end local pipeline runner (no Spark, no cloud)
databricks.yml       asset bundle: name, catalog variable, dev target, sync set
resources/job.yml    the single serverless job definition
known_crashes.csv    hand-curated ground truth (the acceptance fixture)
```

## Data sources (verified 2026-07-07)

All source data is downloaded locally; the Databricks workspace only ever sees files
we upload.

**MassDOT IMPACT crash data** (ArcGIS REST FeatureServers, three era patterns; select
layers by NAME, never index, because layer order differs across eras):

- 2015-2019: `https://gis.massdot.state.ma.us/arcgis/rest/services/CrashClosedYear/CrashClosedYear{YYYY}/FeatureServer`
  (layers 0=Crash, 1=Person, 2=Vehicle)
- 2020: `https://gis.massdot.state.ma.us/arcgis/rest/services/Roads/CrashClosedYears/FeatureServer`
  (layers 0=Crash, 1=Person, 2=Vehicle)
- 2021-present: `https://gis.crashdata.dot.mass.gov/arcgis/rest/services/MassDOT/MASSDOT_ODP_OPEN_{YYYY}/FeatureServer`
  (2023 is `MASSDOT_ODP_OPEN_2023v`; layers 0=Crash, 1=Vehicle, 2=Person, swapped)

Query: `where=CITY_TOWN_NAME='SCITUATE'`, `outFields=*`, `returnGeometry=false`,
`f=json`. The 2026 open-year service intermittently returns HTTP 500; the fetcher
retries. Manual fallback: the CDP Data Extraction form at
`apps.crashdata.dot.mass.gov/cdp/home`.

**Scituate PD weekly dispatch logs** (public under M.G.L. c.41 s.98F):

- Live CivicPlus year pages: `/1425` (2023), `/1424` (2024), `/1422` and `/1423`
  (2025, overlapping, union them). PDFs at
  `https://www.scituatema.gov/DocumentCenter/View/{id}/{MMDDYY}pdf`.
- 2019-2022 recovered through the Wayback Machine (CDX API for the archived year
  pages; download via `https://web.archive.org/web/{ts}id_/{original-url}`).
- Coverage gaps that only a records request can fill: 2018 (never posted online),
  Sept-Dec 2019, Wayback-lost weeks of 2020-2021, essentially all of 2022, and
  June 11 2025 onward.

**Corridor zone centroids** (`dims/corridor_zones.csv`, centroids of geocoded
at-intersection IMPACT crashes 2017-2025): First Parish 42.196746, -70.768746; Mann
Lot 42.207203, -70.780528; Booth Hill 42.213739, -70.789254; Henry Turner Bailey
42.216578, -70.794285.

The data is public domain, but note 23 USC s.409 shields it from use as evidence in
damages litigation. This is a records and safety project, not litigation support; do
not oversell the dataset as an official record. Official report copies come from the
RMV Crash Records Section.

## Privacy note

`data/` and `reports/` are gitignored **on purpose**. In a town of about 19,000, a
single row carrying date, time, location, and "Personal Injury" is effectively
identifying, so row-level injury detail never gets committed or published. Public
facing outputs (any dashboard, Select Board exhibit, or blog post) show aggregate
counts and rates only. Row-level detail goes only into a private records inquiry
letter. `data/manual_overrides.csv` is the one deliberate exception to the `data/`
ignore rule, since it is versioned triage work, not raw records.

## Development

```bash
python -m pip install -r requirements.txt
python -m pytest -q
```

Style: type hints, small pure functions, no `print` inside `crashlib` (return data;
the ingest scripts and runners print progress). No `df.cache()` / `df.persist()`
anywhere, they raise on Databricks serverless.
