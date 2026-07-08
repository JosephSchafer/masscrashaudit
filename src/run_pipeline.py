"""Entry point for the single serverless task: bronze -> silver -> gold, in-process.

Databricks syncs the bundle to a workspace directory and runs this file with
``spark_python_task``. That file's parent-of-parent is the bundle root, where the
synced ``crashlib/`` package lives -- so we put it on ``sys.path`` before importing
anything from ``crashlib`` or the sibling ``src`` modules. (When run as a plain
script, ``__package__`` is empty and ``src`` is not importable as a package, hence
the path surgery rather than a relative import.)

Run stages in one task launch to stay inside Free Edition's per-account quota.
No ``df.cache()``/``persist`` anywhere in the pipeline -- they raise on serverless.

Usage (invoked by the job): ``python run_pipeline.py --catalog workspace``
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path


def _resolve_bundle_root(argv: list[str] | None) -> Path:
    """Bundle root, robust to serverless. Databricks spark_python_task runs this
    file via ``exec()`` WITHOUT defining ``__file__``, so the job passes
    ``--bundle-root=${workspace.file_path}`` explicitly and we prefer that.
    Fallbacks cover local invocation (``__file__``) and last-resort argv[0]."""
    args = argv if argv is not None else sys.argv[1:]
    for i, arg in enumerate(args):
        if arg.startswith("--bundle-root="):
            return Path(arg.split("=", 1)[1]).resolve()
        if arg == "--bundle-root" and i + 1 < len(args):
            return Path(args[i + 1]).resolve()
    if "__file__" in globals():
        return Path(__file__).resolve().parent.parent
    return Path(sys.argv[0]).resolve().parent.parent


_BUNDLE_ROOT = _resolve_bundle_root(None)
for _p in (str(_BUNDLE_ROOT), str(_BUNDLE_ROOT / "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from crashlib import schema  # noqa: E402  (after sys.path setup)


def _get_spark():
    """Return the active SparkSession (Databricks provides one on serverless)."""
    from pyspark.sql import SparkSession

    return SparkSession.builder.getOrCreate()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--catalog",
        default=schema.CATALOG,
        help=f"Unity Catalog catalog to read/write (default {schema.CATALOG!r})",
    )
    parser.add_argument(
        "--bundle-root",
        default=str(_BUNDLE_ROOT),
        help="Synced bundle root (passed by the job; consumed in _resolve_bundle_root)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    catalog = args.catalog

    # Imported here (not at module top) so `--help` and py_compile never need pyspark.
    import bronze
    import gold_match
    import silver

    spark = _get_spark()

    print(f"[run_pipeline] catalog={catalog} volume={schema.VOLUME_ROOT}")
    print("[run_pipeline] === BRONZE ===")
    bronze.run(spark, catalog)
    print("[run_pipeline] === SILVER ===")
    silver.run(spark, catalog)
    print("[run_pipeline] === GOLD ===")
    gold_match.run(spark, catalog)
    print("[run_pipeline] done.")
    return 0


if __name__ == "__main__":
    # Serverless runs this file via exec() and treats ANY SystemExit as a task
    # failure, including SystemExit(0) -- a successful run must simply return.
    rc = main()
    if rc != 0:
        sys.exit(rc)
