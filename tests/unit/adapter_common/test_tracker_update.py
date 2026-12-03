"""A session record is changed under its lock (Copilot review of #53): concurrent hook
processes of one session never erase each other's field."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from saf_host_adapter.tracker import SessionRecord, SessionTracker

HOST = "cc5264f0-0ee1-4fcf-ab92-310faa224d3c"


def _record() -> SessionRecord:
    return SessionRecord(session_id=f"{HOST}-tp", agent="orchestrator", origin="turn")


def test_an_update_changes_the_current_record_not_a_stale_copy(tmp_path: Path) -> None:
    tracker = SessionTracker(tmp_path)
    tracker.write(HOST, _record())
    stale = tracker.read(HOST)
    assert stale is not None

    tracker.update(HOST, lambda current: current.with_resolution("portfolio-manager", "r1"))
    tracker.update(HOST, SessionRecord.with_context_injected)

    record = tracker.read(HOST)
    assert record is not None and record.context_injected
    assert (record.resolved_actor, record.resolution_id) == ("portfolio-manager", "r1")
    assert tracker.update("absent-host", SessionRecord.with_stopped) is None


_UPDATER = """
import sys
from pathlib import Path
from saf_host_adapter.tracker import SessionTracker
tracker, field = SessionTracker(Path(sys.argv[1])), sys.argv[2]
for index in range(40):
    if field == "resolution":
        tracker.update(sys.argv[3], lambda r, i=index: r.with_resolution("actor", f"r{i}"))
    else:
        tracker.update(sys.argv[3], lambda r: r.with_stopped().with_context_injected())
"""


def test_concurrent_updates_of_two_fields_both_land(tmp_path: Path) -> None:
    tracker = SessionTracker(tmp_path)
    tracker.write(HOST, _record())
    common = Path(__file__).resolve().parents[3] / "adapters" / "common"
    environment = {**os.environ, "PYTHONPATH": str(common)}
    updaters = [
        subprocess.Popen([sys.executable, "-c", _UPDATER, str(tmp_path), field, HOST],
                         env=environment)
        for field in ("resolution", "flags")
    ]
    assert [updater.wait(timeout=120) for updater in updaters] == [0, 0]

    record = tracker.read(HOST)
    assert record is not None
    assert record.stopped and record.context_injected
    assert (record.resolved_actor, record.resolution_id) == ("actor", "r39")
