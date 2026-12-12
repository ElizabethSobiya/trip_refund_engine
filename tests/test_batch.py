"""The batch entry point.

`run_all.py` had no coverage, which is how a crash in its closing summary
survived: the files were written correctly and only the line reporting where
they went blew up. These tests drive `main` the way an agent or a reviewer
would, including the custom `--out` paths that broke it.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from run_all import _display_path, main

ROOT = Path(__file__).resolve().parents[1]


def _run(out: str | Path, extra: list[str] | None = None) -> int:
    return main(["--no-llm", "--out", str(out), *(extra or [])])


def _assert_complete(out_dir: Path) -> None:
    rows = list(csv.DictReader((out_dir / "results.csv").open(encoding="utf-8")))
    assert len(rows) == 21
    assert all(row["status"] for row in rows)

    traces = json.loads((out_dir / "traces.json").read_text(encoding="utf-8"))
    assert len(traces["requests"]) == 21


class TestDisplayPath:
    def test_a_path_inside_the_repo_is_shown_relative_to_it(self):
        assert _display_path(ROOT / "results" / "results.csv") == "results/results.csv"

    def test_a_path_outside_the_repo_is_shown_as_given(self, tmp_path):
        target = tmp_path / "results.csv"
        assert _display_path(target) == str(target)

    def test_a_relative_path_is_shown_as_given(self):
        assert _display_path(Path("elsewhere/results.csv")) == "elsewhere/results.csv"


class TestOutputPaths:
    """Every form of --out has to exit 0 and report where the files went."""

    def test_an_absolute_path_outside_the_repo_succeeds(self, tmp_path, capsys):
        assert _run(tmp_path) == 0
        _assert_complete(tmp_path)

        printed = capsys.readouterr().out
        assert str(tmp_path / "results.csv") in printed
        assert str(tmp_path / "traces.json") in printed

    def test_a_relative_path_succeeds(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        assert _run("batch-output") == 0
        _assert_complete(tmp_path / "batch-output")
        assert "batch-output/results.csv" in capsys.readouterr().out

    def test_a_path_inside_the_repo_is_reported_relative_to_it(self, capsys):
        out = ROOT / "results"
        if not out.exists():
            pytest.skip("no results/ directory to write into")
        assert _run(out) == 0
        printed = capsys.readouterr().out
        assert "results/results.csv (21 rows)" in printed
        assert str(ROOT) not in printed

    def test_quiet_writes_the_files_and_prints_nothing(self, tmp_path, capsys):
        assert _run(tmp_path, ["--quiet"]) == 0
        _assert_complete(tmp_path)
        assert capsys.readouterr().out == ""

    def test_a_missing_output_directory_is_created(self, tmp_path):
        out = tmp_path / "deep" / "nested" / "out"
        assert _run(out) == 0
        _assert_complete(out)
