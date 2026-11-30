"""A hook entry asked to stop (SIGTERM) stops its running harness command with its tree.

The plugin launcher stops an adapter that is out of time this way (adapter spec, Plugin mode):
the adapter runs each harness command in a process group of its own, which no signal to the
adapter reaches, so the entry must unwind and stop it itself, or a commit or revert lands after
the launcher's denial. Driven through the real entry, the real runner, and a harness that
would write a file once it outlived the adapter.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from posix_shell import IS_WINDOWS
from real_harness_rig import ORCHESTRATOR, build_real_harness

pytestmark = pytest.mark.skipif(IS_WINDOWS, reason="SIGTERM is POSIX; Windows stops trees by parentage")

PLUGIN = "poesis-saf-agentic-organization"
SESSION = "cc5264f0-0ee1-4fcf-ab92-310faa224d3c"
_SLOW_HARNESS = """
import os, pathlib, sys, time
pathlib.Path(os.environ["SAF_TEST_STARTED"]).write_text("started")
time.sleep(4)
pathlib.Path(os.environ["SAF_TEST_OUTLIVED"]).write_text("the harness outlived the adapter")
"""
# H0 runs `start-session`: a harness command, on each host.
FIRINGS = {
    "github-copilot": (
        ["--event", "userPromptSubmitted", "--agent", ORCHESTRATOR],
        {"sessionId": SESSION, "prompt": "go", "timestamp": 1},
        2,
    ),
    "claude-code": (
        ["--event", "UserPromptSubmit"],
        {"session_id": SESSION, "prompt_id": "p-1", "prompt": "go",
         "agent_type": f"{PLUGIN}:{ORCHESTRATOR}"},
        1,
    ),
}


@pytest.mark.parametrize("host", sorted(FIRINGS))
def test_a_terminated_entry_stops_its_harness_command_before_it_exits(
    host: str, tmp_path: Path
) -> None:
    real = build_real_harness(tmp_path, host)
    (real.harness_root / "harness.py").write_text(_SLOW_HARNESS, encoding="utf-8")
    started, outlived = tmp_path / "started", tmp_path / "outlived"
    arguments, payload, failure_exit = FIRINGS[host]
    entry = subprocess.Popen(
        [sys.executable, str(real.adapter_dir(host) / "adapter.py"), "hook", *arguments,
         "--framework-dir", str(real.framework_dir)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env={**real.environment, "SAF_TEST_STARTED": str(started),
             "SAF_TEST_OUTLIVED": str(outlived)},
        cwd=real.workspace_dir,
    )
    assert entry.stdin is not None
    entry.stdin.write(json.dumps({**payload, "cwd": str(real.workspace_dir)}).encode("utf-8"))
    entry.stdin.close()
    entry.stdin = None
    deadline = time.monotonic() + 60
    while not started.exists():
        assert entry.poll() is None, entry.communicate()[1].decode("utf-8", "replace")
        assert time.monotonic() < deadline, "the harness command never started"
        time.sleep(0.05)

    entry.send_signal(signal.SIGTERM)
    entry.communicate(timeout=10)

    assert entry.returncode == failure_exit
    time.sleep(5)
    assert not outlived.exists()
    assert os.path.exists(started)
