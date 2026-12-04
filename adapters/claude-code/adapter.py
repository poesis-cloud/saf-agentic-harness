#!/usr/bin/env python3
"""The `claude-code` hook entry: host event JSON on stdin, decision JSON on stdout.

    <python> adapter.py hook --event <Event> [--framework-dir <dir>] [--workspace-dir <dir>]
        [--workspace-root <slug>] [--started-at <seconds>]

The shared entry (`saf_host_adapter.entry`) runs it. In plugin mode the launcher
(`launcher.py`) passes the framework root the registry records, the workspace it resolved from
the session folder's marker, that marker's `root` (`--workspace-root`) and the firing's start
(`--started-at`).

Bootstrap failure (spec, as for every adapter): any failure escaping the hook handling fails
closed with a stderr diagnostic. Claude Code honors only exit 2 as a block (any other non-zero
exit is a non-blocking error, i.e. a fail OPEN), so the gating event (`PreToolUse`) answers
exit 2. Every other event answers exit 1: at `Stop`/`SubagentStop` an exit 2 would keep the
agent running, and at `UserPromptSubmit` it would erase the user's prompt — the gating event
already denies every tool call of a session whose bootstrap is broken. An adapter that cannot
even load follows the same rule, before any hook handling.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

ADAPTER_DIR = Path(__file__).resolve().parent
if str(ADAPTER_DIR) not in sys.path:
    sys.path.insert(0, str(ADAPTER_DIR))

EXIT_BLOCK = 2
EXIT_WARN = 1


def bootstrap_exit(argv: Sequence[str]) -> int:
    """The exit of a firing that failed before any hook handling (stdlib only): block where
    the runtime can veto (`PreToolUse`, exit 2), warn everywhere else (exit 1)."""
    arguments = list(argv)
    event = next((arguments[i + 1] for i, a in enumerate(arguments[:-1]) if a == "--event"), "")
    return EXIT_BLOCK if event == "PreToolUse" else EXIT_WARN


try:
    from claude_code_adapter import renderer
    from claude_code_adapter.core import (
        ADAPTER_ID,
        EVENTS,
        GATING_EVENT,
        USER_PROMPT_SUBMIT,
        Adapter,
    )
    from saf_host_adapter.core import hold_turn
    from saf_host_adapter.entry import HostEntry
    from saf_host_adapter.layout import resolve_state_dir
    from saf_host_adapter.payload import sanitize_identifier
    from saf_host_adapter.tracker import SessionTracker
except Exception as _import_failure:  # noqa: BLE001 - a broken runtime must never fail open
    if __name__ != "__main__":
        raise
    print(
        f"[claude-code] the adapter could not load — failing closed: "
        f"{type(_import_failure).__name__}: {_import_failure}",
        file=sys.stderr,
    )
    raise SystemExit(bootstrap_exit(sys.argv[1:])) from _import_failure

# Claude Code has no batched tool-call shape: the single-call probes gate every firing.
GATING_PROBES = (
    ("writeTools", "no write would ever be authorized (H3) or validated (H5)"),
    ("pathKeys", "no write target could be extracted — every write would be denied"),
    ("toolKeys", "no tool call would be named"),
    ("inputKeys", "no tool call's arguments could be read"),
    ("hostSessionKeys", "no event could be correlated to its session"),
    ("hostRootSessionKeys", "no subagent could be correlated to its conversation"),
    ("hostTurnAgentKeys", "no orchestrator turn would ever open (H0)"),
    ("dispatchTools", "no step dispatch would be gated (H2)"),
    ("dispatchAgentKeys", "no started subagent could be correlated to its dispatch (H1)"),
    ("mediatedCommandTools", "no harness command would be mediated (H4)"),
)


def failure_exit(event: str) -> int:
    """Fail closed where the runtime can veto (exit 2), warn everywhere else (exit 1)."""
    return EXIT_BLOCK if event == GATING_EVENT else EXIT_WARN


def hold_orchestrator_turn(event: str, payload: Mapping[str, Any]) -> None:
    """At a main-thread `UserPromptSubmit` naming an agent, record the turn as not opened
    yet, BEFORE the configuration and the binding load: a prompt hook failing there exits 1,
    which Claude Code does not block on, and must not leave the orchestrator recordless,
    hence ungoverned, at its next tool call. The payload keys are the captured ones
    (`tools.yaml` cannot be read yet); H0 replaces or deletes the record."""
    if event != USER_PROMPT_SUBMIT or payload.get("agent_id"):
        return
    agent, session = payload.get("agent_type"), payload.get("session_id")
    if not (isinstance(agent, str) and agent and isinstance(session, str) and session):
        return
    host_id = sanitize_identifier(session)
    stamp = payload.get("prompt_id") or str(time.time_ns() // 1_000_000)
    try:
        version: str | None = ENTRY.read_harness_version()
    except OSError:
        version = None
    hold_turn(
        SessionTracker(resolve_state_dir(ADAPTER_ID)),
        host_id,
        f"{host_id}-t{sanitize_identifier(str(stamp))}",
        agent.rpartition(":")[2],
        version,
    )


ENTRY = HostEntry(
    adapter_dir=ADAPTER_DIR,
    adapter_id=ADAPTER_ID,
    events=EVENTS,
    adapter=Adapter,
    render=renderer.render,
    failure_exit=failure_exit,
    gating_probes=GATING_PROBES,
    # Claude Code's shell tool is `Bash` on every OS (Git Bash on Windows): the request line
    # is rendered and parsed with POSIX quoting.
    posix_shell=True,
    # Claude Code's subagent start names no dispatcher, and the conversation's session id is
    # shared by every subagent: never take it for the dispatcher.
    dispatcher_from_session=False,
    hold=hold_orchestrator_turn,
)

build_adapter = ENTRY.build_adapter
hook_deadline = ENTRY.hook_deadline
read_harness_version = ENTRY.read_harness_version
run_hook = ENTRY.run_hook
main = ENTRY.main


if __name__ == "__main__":
    raise SystemExit(main())
