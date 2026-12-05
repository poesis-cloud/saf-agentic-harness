#!/usr/bin/env python3
"""The `github-copilot` hook entry: host event JSON on stdin, decision JSON on stdout.

    <python> adapter.py hook --event <camelCaseEvent> [--agent <slug>] [--framework-dir <dir>]
        [--workspace-dir <dir>] [--workspace-root <slug>] [--started-at <seconds>]
        [--layout FRAMEWORK_<X>_DIR=<path>]...

The shared entry (`saf_host_adapter.entry`) runs it. In plugin mode the launcher
(`launcher.py`) passes the workspace it resolved from the session folder's marker, that
marker's `root` (`--workspace-root`) and the firing's start (`--started-at`).

The installer renders every hook entry to run THIS file with an explicit interpreter, so
no shell (and no bash on Windows) sits between the runtime and the adapter. The orchestrators'
agent-scoped H0 hooks (`agent-hooks.yaml`) carry `--agent` and, with no `env` of their own,
the install-time layout (`--layout`).

Bootstrap failure: exit 2 with a stderr diagnostic at every event. The Copilot CLI runtime
turns any non-zero exit into a DENY at `preToolUse` and into a user-visible warning at every
other event, so even an adapter that cannot load fails closed.
"""

from __future__ import annotations

import sys
from pathlib import Path

ADAPTER_DIR = Path(__file__).resolve().parent
if str(ADAPTER_DIR) not in sys.path:
    sys.path.insert(0, str(ADAPTER_DIR))

from github_copilot_adapter import renderer  # noqa: E402
from github_copilot_adapter.core import ADAPTER_ID, EVENTS, Adapter  # noqa: E402
from saf_host_adapter.entry import HostEntry  # noqa: E402

EXIT_FAIL_CLOSED = 2

ENTRY = HostEntry(
    adapter_dir=ADAPTER_DIR,
    adapter_id=ADAPTER_ID,
    events=EVENTS,
    adapter=Adapter,
    render=lambda decision, event: renderer.render(decision),
    failure_exit=lambda event: EXIT_FAIL_CLOSED,
    registrations=(("hooks.yaml", "hooks"),),
    scoped_registrations=(("agent-hooks.yaml", "agentHooks"),),
)

build_adapter = ENTRY.build_adapter
hook_deadline = ENTRY.hook_deadline
read_harness_version = ENTRY.read_harness_version
run_hook = ENTRY.run_hook
main = ENTRY.main


if __name__ == "__main__":
    raise SystemExit(main())
