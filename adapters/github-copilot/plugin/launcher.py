#!/usr/bin/env python3
"""The harness plugin's launcher: stdlib only, run by the `bin/saf-hook` shims.

    <python> launcher.py <event> [--framework <name>] [--agent <slug>]   (payload on stdin)

Adapter spec, Plugin mode. The shared launcher core (`saf_host_adapter.launcher`, shipped in
`adapters/common/`) resolves the governed workspace and the framework, provisions the runtime
at `sessionStart` only, keeps the firing inside its hook timeout, and fails closed only in a
governance context, with the exact remedy. This host adds, before the adapter ever runs:

- the payload families told apart: VS Code's Local runtime is refused in a governance
  context ("select Session Target: Copilot");
- the firing handed to the harness version the registry records for the host session;
- the host session's version recorded (`sessionStart`, H1) and, at a scoped H0, its intent
  record — before anything else can fail;
- an orchestrator selected outside a SAF workspace of its framework told so
  (`userPromptTransformed`).

The runtime vetoes a `preToolUse` on any non-zero exit, so the adapter's answer is relayed
unchanged and every launcher failure exits 2. It imports nothing outside the standard library,
so it decides even when the runtime is missing.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

_HERE = Path(__file__).resolve().parent
# The shared core ships in the plugin's `adapters/common/`; in a checkout this file is
# `adapters/github-copilot/plugin/launcher.py`.
_COMMON = _HERE / "adapters" / "common"
if not _COMMON.is_dir():
    _COMMON = _HERE.parents[1] / "common"
if str(_COMMON) not in sys.path:
    sys.path.insert(0, str(_COMMON))

try:
    from saf_host_adapter.launcher import (
        EXIT_BLOCK,
        NOT_A_WORKSPACE,
        NOT_REGISTERED,
        Firing,
        Launcher,
        OutOfTime,
        Unavailable,
        find_marker_file,
        read_entry,
        registry_dir,
        safe_id,
        started_at,
        write_entry,
    )
    from saf_host_adapter.processes import run_tree
except Exception as _failure:  # noqa: BLE001 - a broken plugin denies; it never crashes open
    if __name__ != "__main__":
        raise
    sys.stderr.write(
        f"[saf-agentic-harness] launcher failed: {type(_failure).__name__}: {_failure}\n"
    )
    raise SystemExit(2) from _failure

ROUTED_VARIABLE = "SAF_HARNESS_ROUTED"
STARTED_VARIABLE = "SAF_HOOK_STARTED_AT"
LOCAL_RUNTIME_KEYS = ("tool_name", "tool_input", "session_id", "hookEventName", "hook_event_name")
SCOPED_EVENTS = frozenset({"userPromptSubmitted", "userPromptTransformed"})
SESSION_START = "sessionStart"
GATING_EVENT = "preToolUse"
SELECT_COPILOT = "select Session Target: Copilot"

__all__ = [
    "LAUNCHER", "NOT_A_WORKSPACE", "NOT_REGISTERED", "SELECT_COPILOT", "CopilotLauncher",
    "Unavailable", "is_local_runtime", "read_entry", "registry_dir", "safe_id", "write_entry",
]


def is_local_runtime(payload: Mapping[str, Any]) -> bool:
    """Adapter spec, host fact 10: VS Code's Local runtime sends snake_case payloads."""
    return any(key in payload for key in LOCAL_RUNTIME_KEYS)


class CopilotLauncher(Launcher):
    """The GitHub Copilot agent runtime: Copilot CLI, Copilot app, VS Code (Session Target:
    Copilot)."""

    adapter_id = "github-copilot"
    root_variable = "PLUGIN_ROOT"
    data_variable = "PLUGIN_DATA"
    data_folder = "harness-data"
    session_start = SESSION_START
    gating_event = GATING_EVENT
    hooks_file = Path("com.github.copilot") / "hooks" / "hooks.json"

    def parse_arguments(self, argv: Sequence[str]) -> tuple[str, dict[str, str]]:
        if not argv:
            raise ValueError("usage: launcher.py <event> [--framework <name>] [--agent <slug>]")
        event, rest = argv[0], list(argv[1:])
        options: dict[str, str] = {}
        while rest:
            flag = rest.pop(0)
            if flag not in ("--framework", "--agent") or not rest:
                raise ValueError(f"unexpected argument {flag!r}")
            options[flag[2:]] = rest.pop(0)
        return event, options

    def firing_started(self, started: float) -> float:
        """A firing another version's launcher routed here keeps the start it was given."""
        if os.environ.get(ROUTED_VARIABLE):
            return started_at(os.environ.get(STARTED_VARIABLE)) or started
        return started

    def route(self, firing: Firing, registry: Path, out: Any, err: Any) -> int | None:
        """Hand the firing to the harness version the registry records for the host session,
        within the firing's budget."""
        host_id = safe_id(firing.payload.get("sessionId"))
        if os.environ.get(ROUTED_VARIABLE) or host_id is None:
            return None
        recorded = read_entry(registry / "sessions" / host_id)
        if not recorded or recorded == self.read_version():
            return None
        root = read_entry(registry / "harness" / recorded / "root")
        if not root or not (Path(root) / "launcher.py").is_file():
            return None
        environment = dict(
            os.environ, PLUGIN_ROOT=root,
            **{ROUTED_VARIABLE: "1", STARTED_VARIABLE: f"{firing.budget.started:.6f}"},
        )
        data = read_entry(registry / "harness" / recorded / "data")
        if data:
            environment["PLUGIN_DATA"] = data
        try:
            # Out of time, the routed launcher is asked to stop first, then killed: it stops
            # its adapter's tree as it unwinds (an older version cannot).
            completed = run_tree(
                [sys.executable, str(Path(root) / "launcher.py"), *firing.argv],
                input=firing.raw, env=environment, timeout=firing.budget.left(),
                grace=firing.budget.grace, group=False,
            )
        except (OutOfTime, subprocess.TimeoutExpired):
            # Routing comes before the workspace is resolved: fail closed only where the
            # session may be governed, as the shims judge it without Git.
            if self.may_be_governed(firing, registry):
                return self.fail(firing.event, firing.budget.expired(), out, err)
            return 0
        return self.relay(firing.event, completed.returncode, completed.stdout,
                          completed.stderr, out, err)

    def may_be_governed(self, firing: Firing, registry: Path) -> bool:
        """By file tests only, as the shims judge it: the session's folder or an ancestor
        holds the marker, an orchestrator was selected in it (its intent record), or the
        adapter recorded the session."""
        host_id = safe_id(firing.payload.get("sessionId"))
        folder = Path(str(firing.payload.get("cwd") or os.getcwd()))
        return (
            find_marker_file(folder) is not None
            or (host_id is not None and (registry / "intents" / host_id).is_file())
            or self.recorded_folder(firing) is not None
        )

    def record(self, firing: Firing, registry: Path) -> Path | None:
        """The host session's version, and at a scoped H0 its intent: written before anything
        else can fail, deleted at `sessionEnd`."""
        event, payload = firing.event, firing.payload
        agent = firing.options.get("agent")
        host_id = safe_id(payload.get("sessionId"))
        intent = registry / "intents" / host_id if host_id else None
        if agent and event in SCOPED_EVENTS and intent is not None:
            write_entry(intent, agent)  # before anything else can fail
        if event == SESSION_START and host_id:
            write_entry(registry / "sessions" / host_id, self.read_version())
        if event == "subagentStart":
            agent_id = safe_id(payload.get("agentId"))
            if agent_id:
                write_entry(registry / "sessions" / agent_id, self.read_version())
        if event == "sessionEnd" and host_id and intent is not None:
            (registry / "sessions" / host_id).unlink(missing_ok=True)
            intent.unlink(missing_ok=True)
            return None
        return intent

    def recorded_ids(self, firing: Firing) -> Sequence[str | None]:
        """The session's own record; a starting subagent takes its dispatcher's first."""
        host_ids = [safe_id(firing.payload.get("sessionId"))]
        if firing.event == "subagentStart":
            host_ids.insert(0, safe_id(firing.payload.get("parentAgentId")))
        return host_ids

    def screen(self, firing: Firing, registry: Path, workspace: Any, unreadable: str | None,
               governed: bool, out: Any, err: Any) -> int | None:
        """The Local runtime first: refused at a governed `preToolUse`, passed elsewhere."""
        if is_local_runtime(firing.payload):
            if governed and firing.event == GATING_EVENT:
                err.write(f"SAFe agentic harness: {SELECT_COPILOT}\n")
                return EXIT_BLOCK
            return 0
        return super().screen(firing, registry, workspace, unreadable, governed, out, err)

    def selected_framework(self, firing: Firing, registry: Path) -> str | None:
        """A scoped H0 (`--agent`) names its framework plugin (`--framework`)."""
        if firing.options.get("agent") is None or firing.event not in SCOPED_EVENTS:
            return None
        return firing.options.get("framework")

    def not_a_workspace(self, firing: Firing, out: Any) -> int:
        """The H0 context of an unmarked folder (`userPromptSubmitted` output is ignored)."""
        if firing.event == "userPromptTransformed":
            transformed = firing.payload.get("transformedPrompt")
            prompt = (
                f"{NOT_A_WORKSPACE}\n\n{transformed}"
                if isinstance(transformed, str) and transformed
                else NOT_A_WORKSPACE
            )
            out.write(json.dumps({"modifiedTransformedPrompt": prompt}) + "\n")
        return 0

    def framework_entry(self, registry: Path, name: str) -> Path:
        """The registry entry a Copilot framework plugin writes at its `sessionStart`."""
        return registry / "frameworks" / name / "root"

    def registered_timeout(self, event: str) -> float | None:
        """The `timeoutSec` of this event's shim entry (`sessionStart` also registers)."""
        entries = self.rendered_hooks().get(event)
        for entry in entries if isinstance(entries, list) else ():
            if isinstance(entry, dict) and "saf-hook" in str(entry.get("bash")):
                timeout = entry.get("timeoutSec")
                if isinstance(timeout, (int, float)) and timeout > 0:
                    return float(timeout)
        return None  # a scoped H0: the framework registers it

    def adapter_arguments(self, firing: Firing) -> list[str]:
        agent = firing.options.get("agent")
        return ["--agent", agent] if agent else []

    def deny(self, reason: str, out: Any) -> int:
        """A structured `preToolUse` denial carrying the remedy."""
        out.write(json.dumps({
            "permissionDecision": "deny",
            "permissionDecisionReason": f"SAFe agentic harness: {reason}",
        }) + "\n")
        out.flush()
        return 0

    def warn(self, reason: str, out: Any, err: Any) -> int:
        """A `sessionStart` warning: a non-zero exit the host shows the user, never a veto."""
        err.write(f"[saf-agentic-harness] {reason}\n")
        err.flush()
        return 1

    def failure_exit(self, event: str) -> int:
        """Any non-zero exit denies at `preToolUse` and warns elsewhere: exit 2 everywhere."""
        return EXIT_BLOCK


LAUNCHER = CopilotLauncher(_HERE)

if __name__ == "__main__":
    raise SystemExit(LAUNCHER.main())
