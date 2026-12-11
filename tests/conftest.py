"""Shared fixtures.

The snapshot is built once per session: it is immutable, the engine is pure, and
loading it 60 times would just make the suite slow.
"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from engine.loaders import build_snapshot, load_settings  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")


@pytest.fixture(scope="session")
def snapshot():
    return build_snapshot(ROOT / "data", ROOT / "config")


@pytest.fixture(scope="session")
def settings():
    return load_settings(ROOT / "config" / "settings.yaml")


@pytest.fixture(scope="session")
def processed_at():
    """A fixed processing instant, so no test depends on the wall clock."""
    return datetime(2026, 12, 19, 10, 0, tzinfo=IST)


def ist(text: str) -> datetime:
    """Build an IST datetime from 'YYYY-MM-DD HH:MM'."""
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=IST)
