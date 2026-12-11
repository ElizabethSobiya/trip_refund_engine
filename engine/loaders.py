"""CSV and YAML loaders.

This is the only layer that touches the filesystem. It parses, type-checks via
Pydantic, runs the validation suite, and hands back an immutable snapshot.

Blank cells become ``None``, not zero - the same discipline the engine applies
to unknown charges.
"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any, Iterator

import yaml

from engine import validation
from engine.fx import FxTable
from engine.models import (
    Booking,
    CancellationRequest,
    Component,
    Confidence,
    FxRate,
    Payment,
    PolicyWindow,
    Settings,
    Snapshot,
    SupplierPolicy,
)
from engine.timeutil import TimezoneRegistry, parse_ist


def _rows(path: Path) -> Iterator[dict[str, Any]]:
    if not path.exists():
        raise FileNotFoundError(f"missing data file: {path}")
    with path.open(newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            yield {k: (v.strip() if isinstance(v, str) else v) for k, v in row.items()}


def _blank_to_none(row: dict[str, Any], *fields: str) -> dict[str, Any]:
    for field in fields:
        if field in row and isinstance(row[field], str) and not row[field]:
            row[field] = None
    return row


# --------------------------------------------------------------------------- #
# individual files
# --------------------------------------------------------------------------- #

def load_bookings(path: Path) -> dict[str, Booking]:
    bookings = {}
    for row in _rows(path):
        booking = Booking(**row)
        if booking.booking_id in bookings:
            raise ValueError(f"duplicate booking_id {booking.booking_id} in {path.name}")
        bookings[booking.booking_id] = booking
    return bookings


def load_components(path: Path) -> tuple[dict[str, Component], dict[str, tuple[str, ...]]]:
    components: dict[str, Component] = {}
    by_booking: dict[str, list[str]] = {}
    for row in _rows(path):
        row = _blank_to_none(row, "service_time_local", "nights")
        component = Component(**row)
        if component.component_id in components:
            raise ValueError(
                f"duplicate component_id {component.component_id} in {path.name}"
            )
        components[component.component_id] = component
        by_booking.setdefault(component.booking_id, []).append(component.component_id)
    return components, {b: tuple(ids) for b, ids in by_booking.items()}


def load_payments(path: Path) -> tuple[Payment, ...]:
    return tuple(Payment(**row) for row in _rows(path))


def load_fx(path: Path) -> FxTable:
    return FxTable([FxRate(**row) for row in _rows(path)])


def load_requests(path: Path, request_tz) -> tuple[CancellationRequest, ...]:
    requests = []
    for row in _rows(path):
        row = dict(row)
        row["requested_at_ist"] = parse_ist(row["requested_at_ist"], request_tz)
        requests.append(CancellationRequest(**row))
    return tuple(requests)


# --------------------------------------------------------------------------- #
# configuration
# --------------------------------------------------------------------------- #

def load_timezones(path: str | Path) -> TimezoneRegistry:
    path = Path(path)
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or "cities" not in raw:
        raise ValueError(f"{path.name} must define a `cities` mapping")
    return TimezoneRegistry(raw["cities"], raw.get("request_tz", "Asia/Kolkata"))


def load_settings(path: str | Path) -> Settings:
    path = Path(path)
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"{path.name} must be a mapping")
    return Settings(**raw)


_POLICY_KEYS = {
    "supplier_id",
    "name",
    "type",
    "contract_currency",
    "confidence",
    "source_text",
    "windows",
    "version",
    "assumed_issued",
}
_WINDOW_KEYS = {
    "basis",
    "min_before",
    "max_before",
    "min_inclusive",
    "max_inclusive",
    "charge_type",
    "value",
    "currency",
    "unit",
    "source_clause",
}


def load_policies(path: str | Path) -> dict[str, SupplierPolicy]:
    """Parse and schema-check config/policies.yaml."""
    path = Path(path)
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or "policies" not in raw:
        raise ValueError(f"{path.name} must define a `policies` list")
    registry_version = str(raw.get("version", ""))

    policies: dict[str, SupplierPolicy] = {}
    for entry in raw["policies"]:
        if not isinstance(entry, dict):
            raise ValueError(f"{path.name}: each policy must be a mapping, got {entry!r}")
        unknown = set(entry) - _POLICY_KEYS
        if unknown:
            raise ValueError(
                f"{path.name}: unknown key(s) {sorted(unknown)} on {entry.get('supplier_id')}"
            )
        windows_raw = entry.get("windows") or []
        if not windows_raw:
            raise ValueError(
                f"{path.name}: {entry.get('supplier_id')} has no windows; use an explicit "
                "UNKNOWN window instead of an empty list"
            )
        windows = []
        for window in windows_raw:
            unknown = set(window) - _WINDOW_KEYS
            if unknown:
                raise ValueError(
                    f"{path.name}: unknown window key(s) {sorted(unknown)} "
                    f"on {entry.get('supplier_id')}"
                )
            windows.append(PolicyWindow(**window))

        policy = SupplierPolicy(
            supplier_id=entry["supplier_id"],
            name=entry["name"],
            type=entry["type"],
            contract_currency=entry.get("contract_currency"),
            windows=tuple(windows),
            confidence=Confidence(entry["confidence"]),
            source_text=(entry.get("source_text") or "").strip(),
            version=str(entry.get("version") or registry_version),
            assumed_issued=bool(entry.get("assumed_issued", False)),
        )
        if policy.supplier_id in policies:
            raise ValueError(f"{path.name}: duplicate policy for {policy.supplier_id}")
        policies[policy.supplier_id] = policy
    return policies


# --------------------------------------------------------------------------- #
# the snapshot
# --------------------------------------------------------------------------- #

def build_snapshot(
    data_dir: str | Path = "data",
    config_dir: str | Path = "config",
    strict: bool = True,
) -> Snapshot:
    """Load every file, validate, and return the snapshot the engine runs on.

    ``strict=False`` downgrades validation errors to a returned report, which
    the Streamlit app uses so a broken row shows up on screen rather than as a
    stack trace.
    """
    data_dir, config_dir = Path(data_dir), Path(config_dir)

    timezones = load_timezones(config_dir / "timezones.yaml")
    policies = load_policies(config_dir / "policies.yaml")

    bookings = load_bookings(data_dir / "bookings.csv")
    components, by_booking = load_components(data_dir / "components.csv")
    payments = load_payments(data_dir / "payments.csv")
    fx = load_fx(data_dir / "fx_rates.csv")
    requests = load_requests(data_dir / "cancellation_requests.csv", timezones.request_tz)

    snapshot = Snapshot(
        bookings=bookings,
        components=components,
        components_by_booking=by_booking,
        payments=payments,
        fx=fx,
        requests=requests,
        policies=policies,
        timezones=timezones,
    )

    report = validation.validate_snapshot(snapshot)
    if strict and report.errors:
        raise validation.SnapshotInvalid(report)
    return snapshot.model_copy(update={"validation_report": report})
