"""Mirror local CSVs to the Unity Catalog raw volume via the Databricks SDK.

Runs LOCALLY. Uploads the pipeline's input CSVs to ``/Volumes/workspace/crash/raw/``
and DELETES any remote file that no longer exists locally, so a re-run leaves the
volume an exact mirror of the local inputs and bronze never re-ingests a stale week.

Local files uploaded (idempotent, ``overwrite=True``):
- ``data/*.csv`` at the top level (the parsed/fetched pipeline inputs)
- ``dims/*.csv`` (versioned dimension tables)
- ``known_crashes.csv`` (Joe's ground-truth fixture)

Explicitly SKIPPED: ``data/pd_logs/**`` (the raw PDFs -- huge, never ingested) and
any nested ``data/`` subdirectory. Only flat top-level CSVs cross the wire.

Auth: a Databricks CLI profile, resolved (in order) from ``--profile``, the
``DATABRICKS_CONFIG_PROFILE`` env var, or the SDK default. Nothing is hardcoded.
The intended profile is ``crashaudit`` (OAuth U2M against the Free Edition
workspace).

Usage:
    python ingest/upload.py                       # profile from env / --profile
    python ingest/upload.py --profile crashaudit
    python ingest/upload.py --dry-run             # show the plan, touch nothing
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from crashlib import schema

REPO_ROOT = schema.REPO_ROOT
REMOTE_ROOT = schema.VOLUME_ROOT  # /Volumes/workspace/crash/raw


def collect_local_files() -> dict[str, Path]:
    """Map remote basename -> local path for every CSV that should be mirrored.

    Top-level ``data/*.csv``, ``dims/*.csv``, and ``known_crashes.csv``. Nested
    directories (notably ``data/pd_logs/``) are skipped. Basenames must be unique
    across the sources; a collision raises rather than silently clobbering.
    """
    files: dict[str, Path] = {}
    sources: list[Path] = []
    sources.extend(sorted(schema.DATA_DIR.glob("*.csv")))
    sources.extend(sorted(schema.DIMS_DIR.glob("*.csv")))
    known = REPO_ROOT / "known_crashes.csv"
    if known.exists():
        sources.append(known)
    for path in sources:
        if not path.is_file():
            continue
        name = path.name
        if name in files:
            raise ValueError(
                f"duplicate basename {name!r}: {files[name]} and {path} "
                "both map to the same remote path"
            )
        files[name] = path
    return files


def build_client(profile: str | None):
    """Construct a WorkspaceClient for the resolved profile (imported lazily).

    NEVER falls back to the DEFAULT profile: on this machine DEFAULT points at
    Joe's work workspace. The crash project always talks to the Free Edition
    workspace via the 'crashaudit' profile unless told otherwise explicitly.
    """
    from databricks.sdk import WorkspaceClient

    resolved = profile or os.environ.get("DATABRICKS_CONFIG_PROFILE") or "crashaudit"
    return WorkspaceClient(profile=resolved)


def list_remote(client) -> set[str]:
    """Basenames of files currently in the remote raw volume (empty if absent)."""
    from databricks.sdk.errors import NotFound

    try:
        entries = client.files.list_directory_contents(REMOTE_ROOT)
        return {
            Path(entry.path).name
            for entry in entries
            if not entry.is_directory
        }
    except NotFound:
        return set()


def upload_file(client, local: Path, remote_name: str) -> None:
    """Upload one local file to the remote volume, overwriting."""
    remote_path = f"{REMOTE_ROOT}/{remote_name}"
    with open(local, "rb") as handle:
        client.files.upload(remote_path, handle, overwrite=True)


def delete_remote(client, remote_name: str) -> None:
    """Delete one remote file no longer present locally."""
    client.files.delete(f"{REMOTE_ROOT}/{remote_name}")


def plan(local: dict[str, Path], remote: set[str]) -> tuple[list[str], list[str]]:
    """(names to upload, names to delete) given local map and remote basename set."""
    to_upload = sorted(local)
    to_delete = sorted(remote - set(local))
    return to_upload, to_delete


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--profile",
        default=None,
        help="Databricks CLI profile (default: $DATABRICKS_CONFIG_PROFILE, then SDK default)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the upload/delete plan without contacting the workspace to modify it",
    )
    args = parser.parse_args(argv)

    local = collect_local_files()
    if not local:
        print(
            f"no CSVs found under {schema.DATA_DIR} or {schema.DIMS_DIR}; "
            "run the fetch/parse ingest steps first.",
            file=sys.stderr,
        )
        return 1

    print(f"mirroring {len(local)} local CSV(s) -> {REMOTE_ROOT}")

    if args.dry_run:
        # Dry run still shows what WOULD be deleted, which needs a remote listing;
        # only attempt it if a profile is resolvable, else show uploads only.
        try:
            client = build_client(args.profile)
            remote = list_remote(client)
        except Exception as exc:  # noqa: BLE001 -- dry run must never hard-fail
            print(f"(dry-run: could not list remote to compute deletions: {exc})")
            remote = set()
        to_upload, to_delete = plan(local, remote)
        for name in to_upload:
            print(f"  UPLOAD {name}  ({local[name]})")
        for name in to_delete:
            print(f"  DELETE {name}  (not present locally)")
        print(f"dry-run: {len(to_upload)} upload(s), {len(to_delete)} deletion(s); nothing changed")
        return 0

    client = build_client(args.profile)
    remote = list_remote(client)
    to_upload, to_delete = plan(local, remote)

    for name in to_upload:
        upload_file(client, local[name], name)
        print(f"  uploaded {name}")
    for name in to_delete:
        delete_remote(client, name)
        print(f"  deleted stale remote {name}")

    print(f"done: {len(to_upload)} uploaded, {len(to_delete)} deleted. Volume mirrors local inputs.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
