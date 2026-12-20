"""Tests for `parse_artifact_path` — one workspace-relative path on every OS."""

from __future__ import annotations

from pathlib import Path

import pytest

from utils import parse_artifact_path


@pytest.mark.parametrize(
    ("raw", "parts"),
    [
        ("portfolio/epics/one.md", ("portfolio", "epics", "one.md")),
        ("portfolio\\epics\\one.md", ("portfolio", "epics", "one.md")),
        ("portfolio\\epics/one.md#frag", ("portfolio", "epics", "one.md#frag")),
    ],
)
def test_reads_both_separators(raw: str, parts: tuple[str, ...]) -> None:
    assert parse_artifact_path(raw).parts == parts


def test_answers_posix_rendering_whatever_the_host_named() -> None:
    assert parse_artifact_path("scratch\\notes.json").as_posix() == "scratch/notes.json"


@pytest.mark.parametrize("raw", ["/srv/frontend/a\\b.ts", "C:\\srv\\frontend\\a.ts"])
def test_keeps_an_absolute_path_as_written(raw: str) -> None:
    """An absolute path names a file outside the workspace (function 8, invariant 9): on
    POSIX a `\\` is part of a file name there, never a separator."""
    assert str(parse_artifact_path(raw)) == str(Path(raw))
