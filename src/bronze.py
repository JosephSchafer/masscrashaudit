"""Bronze stage: raw uploaded CSVs -> Delta tables, schema-on-read, full overwrite.

Reads every expected CSV under the UC volume raw dir (``/Volumes/{catalog}/crash/raw``)
with Spark, all columns as strings (schema-on-read -- IMPACT field drift across eras
is absorbed downstream, not here), adds ``_ingested_at`` and ``_source_file``, and
``CREATE OR REPLACE``s the matching ``{catalog}.crash.bronze_*`` table.

Full recompute is the idempotency strategy: at this data volume (a few thousand
rows town-wide) recomputing bronze/silver/gold from scratch every run is cheaper
than incremental logic and guarantees run-twice-identical output.

No ``df.cache()``/``persist`` -- raises on serverless. Spark only; import from here
is safe without pyspark because the pyspark import is inside ``run``.
"""
from __future__ import annotations

from crashlib import schema

# Uploaded CSV basename (in the volume) -> bronze table short name. Every entry is
# OPTIONAL: a run only ingests the files that were actually uploaded, so a fresh
# project without parcels still succeeds. mva_incidents is the PD dispatch data.
BRONZE_SOURCES: dict[str, str] = {
    "impact_crash.csv": "bronze_impact_crash",
    "impact_person.csv": "bronze_impact_person",
    "impact_vehicle.csv": "bronze_impact_vehicle",
    "mva_incidents.csv": "bronze_pd_logs",
    "pd_coverage.csv": "bronze_pd_coverage",
    "known_crashes.csv": "bronze_known",
    "street_aliases.csv": "bronze_street_aliases",
    "corridor_zones.csv": "bronze_corridor_zones",
    "parcels_zones.csv": "bronze_parcels",
}


def _volume_root(catalog: str) -> str:
    return f"/Volumes/{catalog}/{schema.SCHEMA}/raw"


def _list_raw_files(spark, catalog: str) -> set[str]:
    """Basenames of files present in the raw volume (via dbutils if available)."""
    root = _volume_root(catalog)
    try:
        # dbutils is injected into the serverless python task's globals.
        entries = dbutils.fs.ls(root)  # type: ignore[name-defined]  # noqa: F821
        return {entry.name.rstrip("/") for entry in entries}
    except Exception:
        # Fallback: probe each expected path directly (Spark read raises if absent).
        return set(BRONZE_SOURCES)


def _read_csv_all_strings(spark, path: str):
    """Read a CSV with header, every column a string (schema-on-read)."""
    return (
        spark.read.option("header", "true")
        .option("inferSchema", "false")
        .option("multiLine", "true")
        .option("escape", '"')
        .csv(path)
    )


def load_table(spark, catalog: str, filename: str, table_short: str) -> int:
    """Read one raw CSV, stamp provenance, CREATE OR REPLACE its bronze table.

    Returns the row count written. Raises if the file cannot be read.
    """
    from pyspark.sql import functions as F

    path = f"{_volume_root(catalog)}/{filename}"
    df = _read_csv_all_strings(spark, path)
    df = df.withColumn("_ingested_at", F.current_timestamp()).withColumn(
        "_source_file", F.lit(filename)
    )
    fq = f"`{catalog}`.`{schema.SCHEMA}`.`{table_short}`"
    df.write.mode("overwrite").option("overwriteSchema", "true").saveAsTable(fq)
    count = df.count()
    print(f"[bronze] {filename} -> {fq} ({count} rows)")
    return count


def run(spark, catalog: str) -> dict[str, int]:
    """Ingest every present raw CSV into its bronze table. Returns {table: rows}."""
    spark.sql(f"CREATE SCHEMA IF NOT EXISTS `{catalog}`.`{schema.SCHEMA}`")
    present = _list_raw_files(spark, catalog)
    written: dict[str, int] = {}
    for filename, table_short in BRONZE_SOURCES.items():
        if filename not in present:
            print(f"[bronze] skip {filename} (not uploaded)")
            continue
        written[table_short] = load_table(spark, catalog, filename, table_short)
    if not written:
        raise RuntimeError(
            f"[bronze] no known CSVs found under {_volume_root(catalog)}; "
            "did ingest/upload.py run?"
        )
    return written
