"""Silver stage: bronze tables -> cleaned, normalized, deduped silver tables.

The data is tiny (a few thousand rows town-wide), so silver does the honest thing:
``toPandas()`` each bronze table and run the SAME pandas transforms that the local
runner uses (``crashlib.pipeline``). Spark is only the read/write boundary.

Writes two tables:
- ``{catalog}.crash.silver_pd_incidents`` -- typed, canonicalized, deduped PD MVA
  rows with ``zone``/``zone_proximity`` assigned. Dropped-duplicate count is logged.
- ``{catalog}.crash.silver_impact_crash`` -- typed IMPACT crash rows (CRASH_TIME vs
  CRASH_TIME_2 resolved, LAT/LON numeric) with ``zone``/``zone_proximity`` assigned.

Aliases and corridor zones come from the bronze dim tables (which were uploaded to
the volume), so silver depends only on data already in the catalog. No
``df.cache()``/``persist``.
"""
from __future__ import annotations

import pandas as pd

from crashlib import pipeline, schema, zones


def _fq(catalog: str, table: str) -> str:
    return f"`{catalog}`.`{schema.SCHEMA}`.`{table}`"


def _read_pandas(spark, catalog: str, table: str) -> pd.DataFrame:
    """Read a bronze table into pandas. Missing table -> empty frame (logged)."""
    fq = _fq(catalog, table)
    if not spark.catalog.tableExists(fq):
        print(f"[silver] {fq} does not exist; using empty frame")
        return pd.DataFrame()
    return spark.table(fq).toPandas()


def _write_pandas(spark, catalog: str, table: str, pdf: pd.DataFrame) -> int:
    """CREATE OR REPLACE a silver table from a pandas frame; return row count.

    Everything is written as strings for stable schema-on-read downstream; empty
    frames still create the (schemaless-but-present) table so gold never KeyErrors.
    """
    fq = _fq(catalog, table)
    safe = pdf.copy()
    # Delta column names are case-INSENSITIVE while pandas is case-sensitive: the
    # raw 2018 'CRASH_DATE' collides with the derived lowercase 'crash_date'. In a
    # collision group, the all-lowercase name (crashlib's derived column, which gold
    # reads) keeps its name; raw variants get a '_raw<N>' suffix.
    groups: dict[str, list[str]] = {}
    for col in safe.columns:
        groups.setdefault(col.lower(), []).append(col)
    renames: dict[str, str] = {}
    for cols in groups.values():
        if len(cols) < 2:
            continue
        keeper = next((c for c in cols if c == c.lower()), cols[0])
        n = 0
        for col in cols:
            if col is keeper:
                continue
            n += 1
            renames[col] = f"{col}_raw{n}"
    if renames:
        safe = safe.rename(columns=renames)
        print(f"[silver] case-colliding columns renamed: {renames}")
    for col in safe.columns:
        safe[col] = safe[col].astype("string").fillna("")
    if safe.empty:
        # An empty pandas frame has no usable schema for Spark; drop a marker table.
        spark.sql(f"CREATE OR REPLACE TABLE {fq} (placeholder STRING)")
        print(f"[silver] {fq} (0 rows)")
        return 0
    sdf = spark.createDataFrame(safe)
    sdf.write.mode("overwrite").option("overwriteSchema", "true").saveAsTable(fq)
    print(f"[silver] {fq} ({len(safe)} rows)")
    return len(safe)


def _load_aliases_from_bronze(spark, catalog: str) -> list[tuple[str, str]]:
    """Build the (raw_pattern, canonical) alias list from the bronze dim table.

    Sorted longest-first to match ``crashlib.normalize.load_aliases`` semantics.
    Empty when the dim was not uploaded (normalization then just canonicalizes).
    """
    pdf = _read_pandas(spark, catalog, "bronze_street_aliases")
    if pdf.empty or "raw_pattern" not in pdf.columns or "canonical" not in pdf.columns:
        return []
    pairs = [
        (str(r["raw_pattern"]).strip(), str(r["canonical"]).strip())
        for _, r in pdf.iterrows()
        if str(r["raw_pattern"]).strip()
    ]
    pairs.sort(key=lambda pair: len(pair[0]), reverse=True)
    return pairs


def _load_zones_from_bronze(spark, catalog: str) -> list:
    """Build the Zone list from the bronze corridor-zones dim table."""
    pdf = _read_pandas(spark, catalog, "bronze_corridor_zones")
    if pdf.empty:
        return []
    result = []
    for _, r in pdf.iterrows():
        result.append(
            zones.Zone(
                name=str(r.get("zone", "")).strip(),
                cross_canonical=str(r.get("cross_canonical", "")).strip(),
                lat=float(r["lat"]) if str(r.get("lat", "")).strip() else None,
                lon=float(r["lon"]) if str(r.get("lon", "")).strip() else None,
                radius_ft=float(r["radius_ft"]) if str(r.get("radius_ft", "")).strip() else 0.0,
            )
        )
    return result


def run(spark, catalog: str) -> dict[str, int]:
    """Build silver_pd_incidents and silver_impact_crash. Returns {table: rows}."""
    aliases = _load_aliases_from_bronze(spark, catalog)
    zone_list = _load_zones_from_bronze(spark, catalog)

    mva_raw = _read_pandas(spark, catalog, "bronze_pd_logs")
    impact_raw = _read_pandas(spark, catalog, "bronze_impact_crash")

    silver_pd, dedupe = pipeline.build_silver_pd_incidents(mva_raw, aliases, zone_list)
    print(f"[silver] PD dedupe dropped {dedupe.dropped} duplicate row(s)")
    silver_impact = pipeline.build_silver_impact_crash(impact_raw, aliases, zone_list)

    written: dict[str, int] = {}
    written["silver_pd_incidents"] = _write_pandas(
        spark, catalog, "silver_pd_incidents", silver_pd
    )
    written["silver_impact_crash"] = _write_pandas(
        spark, catalog, "silver_impact_crash", silver_impact
    )
    return written
