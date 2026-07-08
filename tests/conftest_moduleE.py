"""Test-only peer-module stubs for Module E.

Module E (Databricks plumbing + local runner) depends on three sibling crashlib
modules built in parallel by other modules: ``crashlib.normalize`` (module A),
``crashlib.zones`` (module A), and ``crashlib.match`` (module D). When those real
modules are present on the path, Module E's tests use them unchanged. When they are
NOT yet present, this helper installs minimal, honest stand-ins into ``sys.modules``
so Module E's own wiring (dedupe, zone-summary aggregate, table round-trips, the
gold match wrapper) can still be exercised in isolation.

The stubs are intentionally simple but faithful to the documented contract
signatures in CONTRACTS.md, so a green Module E test suite means "E's plumbing is
correct given a conforming crashlib", not "E happens to match these fakes".

Import ``ensure_peer_modules`` from a real ``tests/conftest.py`` or call it at the
top of a test module before importing ``crashlib.pipeline``.
"""
from __future__ import annotations

import importlib
import sys
import types
from dataclasses import dataclass


def _real_module_available(name: str) -> bool:
    try:
        importlib.import_module(name)
        return True
    except Exception:
        return False


def _install_normalize_stub() -> None:
    mod = types.ModuleType("crashlib.normalize")

    def load_aliases(path):  # noqa: ANN001
        import csv
        from pathlib import Path

        p = Path(path)
        if not p.exists():
            return []
        with open(p, newline="", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        pairs = [
            (str(r.get("raw_pattern", "")).strip().upper(), str(r.get("canonical", "")).strip().upper())
            for r in rows
            if str(r.get("raw_pattern", "")).strip()
        ]
        pairs.sort(key=lambda pair: len(pair[0]), reverse=True)
        return pairs

    def normalize_location(raw, aliases):  # noqa: ANN001
        text = " ".join(str(raw).upper().split())
        for pattern, canonical in aliases or []:
            if pattern and pattern in text:
                text = text.replace(pattern, canonical)
        return " ".join(text.split())

    def tokenize(canonical):  # noqa: ANN001
        generic = {"ROAD", "STREET", "HIGHWAY", "AVENUE", "LANE", "DRIVE", "COURT",
                   "PARKWAY", "WAY", "NORTH", "SOUTH", "EAST", "WEST", "N", "S", "E",
                   "W", "OF", "THE"}
        return {t for t in str(canonical).replace("/", " ").split() if t and t not in generic}

    def split_intersection(canonical):  # noqa: ANN001
        return [p.strip() for p in str(canonical).split(" / ") if p.strip()]

    mod.load_aliases = load_aliases
    mod.normalize_location = normalize_location
    mod.tokenize = tokenize
    mod.split_intersection = split_intersection
    sys.modules["crashlib.normalize"] = mod


def _install_zones_stub() -> None:
    mod = types.ModuleType("crashlib.zones")

    @dataclass
    class Zone:
        name: str
        cross_canonical: str
        lat: float | None
        lon: float | None
        radius_ft: float

    def load_zones(path=None):  # noqa: ANN001
        import csv
        from pathlib import Path

        from crashlib import schema

        p = Path(path or schema.ZONES_CSV)
        if not p.exists():
            return []
        out = []
        with open(p, newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                out.append(
                    Zone(
                        name=str(r.get("zone", "")).strip(),
                        cross_canonical=str(r.get("cross_canonical", "")).strip().upper(),
                        lat=float(r["lat"]) if str(r.get("lat", "")).strip() else None,
                        lon=float(r["lon"]) if str(r.get("lon", "")).strip() else None,
                        radius_ft=float(r["radius_ft"]) if str(r.get("radius_ft", "")).strip() else 0.0,
                    )
                )
        return out

    def assign_zone(canonical_location, lat, lon, zones):  # noqa: ANN001
        text = str(canonical_location).upper()
        has_3a = "ROUTE 3A" in text or "3A" in text or "CUSHING" in text
        for zone in zones or []:
            cross = str(zone.cross_canonical).upper()
            if cross and cross in text and (has_3a or True):
                return (zone.name, "at")
        return (None, None)

    mod.Zone = Zone
    mod.load_zones = load_zones
    mod.assign_zone = assign_zone
    sys.modules["crashlib.zones"] = mod


def _install_match_stub() -> None:
    mod = types.ModuleType("crashlib.match")

    def run_matching(mva, impact, aliases, zones, coverage, config, snapshot_date):  # noqa: ANN001
        import pandas as pd

        from crashlib import schema

        matches = pd.DataFrame(columns=schema.MATCH_COLUMNS)
        discrepancies = pd.DataFrame(columns=schema.DISCREPANCY_COLUMNS)
        return matches, discrepancies

    mod.run_matching = run_matching
    sys.modules["crashlib.match"] = mod


def ensure_peer_modules() -> dict[str, bool]:
    """Install stubs for any absent peer module. Returns {module: used_stub}."""
    used_stub: dict[str, bool] = {}
    for name, installer in (
        ("crashlib.normalize", _install_normalize_stub),
        ("crashlib.zones", _install_zones_stub),
        ("crashlib.match", _install_match_stub),
    ):
        if _real_module_available(name):
            used_stub[name] = False
        else:
            installer()
            used_stub[name] = True
    return used_stub
