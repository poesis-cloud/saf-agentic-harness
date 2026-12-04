"""A stalled harness call must become a DENIAL before the host's hook timeout.

The runtime treats a timed-out `preToolUse` as an allow (host fact 3). So every harness call
of a firing is bounded by a deadline well inside the event's registered `timeoutSec`, and
expiry is a `HarnessCommandError`, which every gating boundary renders as a denial.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from cli_rig import HOST, WORKSPACE, Rig, load_script, pre_tool_use
from saf_host_adapter.runner import HarnessCommandError, SubprocessCommandRunner

ENTRY = load_script("github_copilot_adapter_entry_deadline", "adapter.py")


def _runner(tmp_path: Path, deadline: float, script: str = "print('{}')") -> SubprocessCommandRunner:
    entry = tmp_path / "harness.py"
    entry.write_text(script, encoding="utf-8")
    return SubprocessCommandRunner(entry, {}, deadline=deadline)


def test_a_command_is_not_started_once_the_deadline_has_passed(tmp_path: Path) -> None:
    spawned = []
    runner = SubprocessCommandRunner(
        tmp_path / "harness.py",
        {},
        run_process=lambda *arguments: spawned.append(arguments) or (0, "{}", ""),
        deadline=10.0,
        clock=lambda: 10.0,
    )
    with pytest.raises(HarnessCommandError, match="deadline has passed"):
        runner.run_function("check-step-authorization", {"sessionId": "s"})
    assert spawned == []


def test_each_command_gets_only_the_time_left(tmp_path: Path) -> None:
    timeouts = []
    now = [100.0]

    def process(argv, environment, timeout):
        timeouts.append(timeout)
        now[0] += 30.0
        return 0, "{}", ""

    runner = SubprocessCommandRunner(
        tmp_path / "harness.py", {}, run_process=process, deadline=190.0, clock=lambda: now[0]
    )
    runner.run_function("check-step-authorization", {})
    runner.run_function("check-step-authorization", {})
    assert timeouts == [90.0, 60.0]


def test_a_stalled_harness_process_is_stopped_at_the_deadline(tmp_path: Path) -> None:
    runner = _runner(tmp_path, time.monotonic() + 0.5, "import time\ntime.sleep(30)\n")
    started = time.monotonic()
    with pytest.raises(HarnessCommandError, match="before the hook deadline"):
        runner.run_function("check-step-preconditions", {"sessionId": "s"})
    assert time.monotonic() - started < 10


def test_a_stalled_authorization_denies_the_write(rig: Rig, tmp_path: Path) -> None:
    rig.open_turn()
    rig.runner.script["check-step-authorization"] = HarnessCommandError(
        "harness command 'check-step-authorization' did not answer before the hook deadline"
    )
    decision = rig.fire(
        "preToolUse", pre_tool_use(("create", {"path": WORKSPACE + r"\portfolio\a.md"}))
    )
    assert decision is not None and decision["permissionDecision"] == "deny"
    assert "unavailable" in decision["permissionDecisionReason"]


@pytest.mark.parametrize(
    "event, scoped, budget",
    [
        ("preToolUse", False, 90.0),
        ("sessionStart", False, 22.5),
        ("errorOccurred", False, 10.0),
        ("userPromptTransformed", True, 90.0),
    ],
)
def test_the_deadline_sits_well_inside_the_registered_timeout(event, scoped, budget) -> None:
    assert ENTRY.hook_deadline(event, scoped, 1000.0) == pytest.approx(1000.0 + budget)


def test_an_unregistered_event_has_no_deadline_and_fails_closed() -> None:
    with pytest.raises(ValueError):
        ENTRY.hook_deadline("noSuchEvent", False, 0.0)


def test_the_entry_hands_the_deadline_to_the_build(rig: Rig) -> None:
    import io
    import json

    seen = []

    def build(*arguments):
        seen.append(arguments)
        return rig.adapter, rig.binding

    stdin = io.BytesIO(json.dumps({"sessionId": HOST}).encode())
    before = time.monotonic()
    code = ENTRY.run_hook(
        ["hook", "--event", "preToolUse"], stdin, io.StringIO(), io.StringIO(), build=build
    )
    assert code == 0
    deadline = seen[-1][3]
    assert before + 85 < deadline < time.monotonic() + 91


@pytest.mark.parametrize("scoped", [False, True])
def test_the_deadline_counts_from_the_firings_start(rig: Rig, scoped: bool) -> None:
    """Issue #44: in plugin mode the launcher passes the instant the host fired the hook
    (`--started-at`), so the time it spent before the adapter ran is spent."""
    import io
    import json

    seen = []

    def build(*arguments):
        seen.append(arguments)
        return rig.adapter, rig.binding

    event = "userPromptTransformed" if scoped else "preToolUse"
    argv = ["hook", "--event", event, "--started-at", f"{time.time() - 30:.6f}"]
    if scoped:
        argv += ["--agent", "orchestrator"]
    before = time.monotonic()
    code = ENTRY.run_hook(
        argv, io.BytesIO(json.dumps({"sessionId": HOST}).encode()), io.StringIO(),
        io.StringIO(), build=build,
    )
    assert code == 0
    assert before + 59 < seen[-1][3] < time.monotonic() + 61


@pytest.mark.parametrize("started_at", ["nan", "inf"])
def test_a_firing_start_that_is_no_instant_fails_closed(rig: Rig, started_at: str) -> None:
    import io

    stderr = io.StringIO()
    code = ENTRY.run_hook(
        ["hook", "--event", "preToolUse", "--started-at", started_at],
        io.BytesIO(b"{}"), io.StringIO(), stderr, build=lambda *_: (rig.adapter, rig.binding),
    )
    assert code == 2 and "is not an instant" in stderr.getvalue()


def test_a_firing_start_that_is_no_number_fails_closed() -> None:
    assert ENTRY.main(["hook", "--event", "preToolUse", "--started-at", "soon"]) == 2


def test_the_real_subprocess_runner_honors_its_timeout() -> None:
    from saf_host_adapter.runner import run_subprocess

    with pytest.raises(subprocess.TimeoutExpired):
        run_subprocess(
            [sys.executable, "-c", "import time; time.sleep(30)"], dict(os.environ), 0.3
        )



_TREE_SCRIPT = """
import subprocess, sys, time
marker = sys.argv[1]
child = (
    "import time, pathlib; time.sleep(2.5); "
    f"pathlib.Path({marker!r}).write_text('child survived')"
)
subprocess.Popen([sys.executable, "-c", child])
time.sleep(30)
"""


def test_a_timeout_kills_the_whole_process_tree(tmp_path: Path) -> None:
    """The harness starts git children (commit, revert): on expiry they must die with it,
    or they go on changing the workspace after the adapter reported failure."""
    from saf_host_adapter.runner import run_subprocess

    script = tmp_path / "tree.py"
    script.write_text(_TREE_SCRIPT, encoding="utf-8")
    marker = tmp_path / "survived.txt"
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        run_subprocess([sys.executable, str(script), str(marker)], dict(os.environ), 1.0)
    assert time.monotonic() - started < 10
    time.sleep(3.5)
    assert not marker.exists()
