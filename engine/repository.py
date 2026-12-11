"""Repository boundary.

The engine never reads a file. It is handed a :class:`~engine.models.Snapshot`.
Everything about *where* the rows came from lives behind this interface, so
swapping the CSV pack for a Postgres table or an internal API is a matter of
writing one more subclass - no engine change, no test change.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path

from engine.models import Settings, Snapshot


class Repository(ABC):
    """Source of booking data, policies and configuration."""

    @abstractmethod
    def load_snapshot(self) -> Snapshot:
        """Return a fully built, validated snapshot."""

    @abstractmethod
    def load_settings(self) -> Settings:
        """Return the assumption settings."""


class CsvRepository(Repository):
    """The data pack: CSV files plus the YAML config directory."""

    def __init__(self, data_dir: str | Path = "data", config_dir: str | Path = "config"):
        self.data_dir = Path(data_dir)
        self.config_dir = Path(config_dir)

    def load_snapshot(self) -> Snapshot:
        from engine import loaders

        return loaders.build_snapshot(self.data_dir, self.config_dir)

    def load_settings(self) -> Settings:
        from engine import loaders

        return loaders.load_settings(self.config_dir / "settings.yaml")
