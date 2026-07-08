"""Single source of truth for schemas, endpoints, and configuration.

Every module imports from here. Do not redefine these constants elsewhere.
"""
from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = REPO_ROOT / "data"
DIMS_DIR = REPO_ROOT / "dims"
REPORTS_DIR = REPO_ROOT / "reports"

ALIASES_CSV = DIMS_DIR / "street_aliases.csv"
ZONES_CSV = DIMS_DIR / "corridor_zones.csv"

# ---------------------------------------------------------------- IMPACT endpoints
CLOSED_HOST = "https://gis.massdot.state.ma.us/arcgis/rest/services"
OPEN_HOST = "https://gis.crashdata.dot.mass.gov/arcgis/rest/services/MassDOT"


def impact_service_url(year: int) -> str:
    """FeatureServer URL for a crash year. Three era patterns, verified live 2026-07-07."""
    if 2002 <= year <= 2019:
        return f"{CLOSED_HOST}/CrashClosedYear/CrashClosedYear{year}/FeatureServer"
    if year == 2020:
        return f"{CLOSED_HOST}/Roads/CrashClosedYears/FeatureServer"
    name = "MASSDOT_ODP_OPEN_2023v" if year == 2023 else f"MASSDOT_ODP_OPEN_{year}"
    return f"{OPEN_HOST}/{name}/FeatureServer"


# Layer NAMES to look up per service (order differs between eras; never use indexes).
IMPACT_LAYER_NAMES = {"crash": ["crash"], "person": ["person"], "vehicle": ["vehicle"]}

TOWN_WHERE = "CITY_TOWN_NAME='SCITUATE'"

# ---------------------------------------------------------------- PD log sources
PD_LOG_PAGES = {
    2023: ["https://www.scituatema.gov/1425/Weekly-Police-Logs-2023"],
    2024: ["https://www.scituatema.gov/1424/Weekly-Police-Logs-2024"],
    2025: [
        "https://www.scituatema.gov/1422/Weekly-Police-Logs-2025",
        "https://www.scituatema.gov/1423/Weekly-Police-Logs-2025",
    ],
}
# Old-site year pages recoverable only through the Wayback Machine (2018 never existed;
# Sept-Dec 2019 never posted; 2022 mostly lost even there).
WAYBACK_YEARS = [2019, 2020, 2021, 2022]
WAYBACK_PAGE_PATTERN = (
    "scituatema.gov/police-department/public-information/pages/weekly-police-logs-{year}"
)

# ---------------------------------------------------------------- column contracts
MVA_COLUMNS = [
    "row_id", "date", "time", "call_type", "mva_subtype", "location_raw",
    "location_qualifier", "premise_code", "refer_to_case", "source_file", "page",
]
COVERAGE_COLUMNS = [
    "week_start", "week_end", "source_file", "parsed_row_count", "mva_count", "status",
]
REVIEW_COLUMNS = ["row_id", "source_file", "page", "reason", "raw_text"]
OVERRIDE_COLUMNS = ["row_id", "field", "value", "note"]
PARCEL_COLUMNS = [
    "zone", "loc_id", "site_addr", "owner", "use_code", "use_desc", "lot_size_acres",
    "total_value", "dist_ft", "publicly_owned", "residential", "source_url",
]
MATCH_COLUMNS = [
    "pd_row_id", "crash_numb", "match_method", "score", "tier", "zone", "zone_proximity",
    "pd_date", "pd_time", "pd_location", "pd_subtype", "impact_date", "impact_time",
    "impact_rdwy", "impact_severity", "crash_rpt_ids", "rmv_doc_ids", "crash_status",
    "snapshot_date",
]
DISCREPANCY_COLUMNS = MATCH_COLUMNS + [
    "review_status", "verified_absent", "source_file", "source_url",
]

MVA_SUBTYPES = ["Personal Injury", "Property Damage Only", "Paper Exchange Only", "Unspecified"]
TIERS = [
    "matched", "probable", "pd_only_injury", "pd_only_pdo", "pd_only_nonreportable",
    "pd_only_recent", "impact_only", "no_pd_coverage",
]

# ---------------------------------------------------------------- matching config
MATCH_CONFIG = {
    "block_days": 1,
    "delayed_block_days": 7,
    "delayed_keywords": ["REPORTED", "PAST", "EARLIER", "YESTERDAY", "LAST WEEK"],
    "weights": {"time": 0.45, "location": 0.45, "severity": 0.10},
    "time_full_credit_hours": 2.0,
    "time_zero_hours": 24.0,
    "matched_threshold": 0.80,
    "probable_threshold": 0.50,
    "lag_days": 90,
}

# ---------------------------------------------------------------- Databricks
CATALOG = "workspace"  # Free Edition default catalog; override via bundle variable
SCHEMA = "crash"
VOLUME_ROOT = f"/Volumes/{CATALOG}/{SCHEMA}/raw"
