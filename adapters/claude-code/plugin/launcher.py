#!/usr/bin/env python3
"""The Claude Code harness plugin's launcher: stdlib only, run by the `bin/saf-hook.sh` shim.

    <python> launcher.py <Event>   (payload on stdin)

Adapter spec (claude-code), Plugin mode. The shared launcher core (`saf_host_adapter.launcher`,
shipped in `adapters/common/`) resolves the governed workspace and the framework root,
provisions the runtime at `SessionStart` only, keeps the firing inside its hook timeout, and
fails closed only in a governance context, with the exact remedy. This host adds, before the
adapter ever runs:

- at an orchestrator's `UserPromptSubmit`, the conversation's intent record — before anything
  else can fail — when its `agent_type` names a registered framework plugin;
- the framework root from this host's registry entry (`hosts/claude-code/frameworks/<name>/root`);
- an orchestrator selected in an unmarked folder told that it is not a SAF workspace.

It serves `SessionEnd` detached (`detached_events`): Claude Code cancels that hook past a short
budget on exit, before the closure ends (issue #52).

Claude Code blocks a tool call only on exit 2 or a structured deny, so the adapter's answer is
relayed only when it is one, a launcher defect exits 2 at `PreToolUse` and 1 everywhere else
(an exit 2 at `Stop` would keep the agent running). It imports nothing outside the standard
library, so it decides even when the runtime is missing.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

GATING_EVENT = "PreToolUse"

_HERE = Path(__file__).resolve().parent
# The shared core ships in the plugin's `adapters/common/`; in a checkout this file is
# `adapters/claude-code/plugin/launcher.py`.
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
        SLUG,
        Firing,
        Launcher,
        Unavailable,
        read_entry,
        registry_dir,
        safe_id,
        write_entry,
    )
except Exception as _failure:  # noqa: BLE001 - a broken plugin blocks; it never crashes open
    if __name__ != "__main__":
        raise
    sys.stderr.write(
        f"[saf-agentic-harness] launcher failed: {type(_failure).__name__}: {_failure}\n"
    )
    raise SystemExit(2 if sys.argv[1:2] == [GATING_EVENT] else 1) from _failure

ADAPTER_ID = "claude-code"
SESSION_START = "SessionStart"
TURN_EVENT = "UserPromptSubmit"
SUBAGENT_START = "SubagentStart"
SESSION_END = "SessionEnd"
NAMESPACE_SEPARATOR = ":"
EXIT_WARN = 1

__all__ = [
    "LAUNCHER", "NOT_A_WORKSPACE", "NOT_REGISTERED", "ClaudeCodeLauncher", "Unavailable",
    "is_decision", "read_entry", "registry_dir", "safe_id", "turn_framework", "write_entry",
]


def turn_framework(event: str, payload: Mapping[str, Any]) -> str | None:
    """The framework plugin an orchestrator's turn names: the namespace of the main
    thread's `agent_type` (`<plugin>:<agent>`), at `UserPromptSubmit` only."""
    agent = payload.get("agent_type")
    if event != TURN_EVENT or payload.get("agent_id") or not isinstance(agent, str):
        return None
    namespace, separator, _ = agent.rpartition(NAMESPACE_SEPARATOR)
    return namespace if separator and SLUG.match(namespace) else None


def is_decision(stdout: str) -> bool:
    """Empty (a pass) or ONE JSON object: anything else Claude Code would read as plain text,
    which at `PreToolUse` lets the call run."""
    text = stdout.strip()
    if not text:
        return True
    try:
        return isinstance(json.loads(text), dict)
    except ValueError:
        return False


class ClaudeCodeLauncher(Launcher):
    """The Claude Code runtime (the `claude` CLI and every surface that runs it)."""

    adapter_id = ADAPTER_ID
    root_variable = "CLAUDE_PLUGIN_ROOT"
    data_variable = "CLAUDE_PLUGIN_DATA"
    data_folder = "harness-data-claude-code"
    session_start = SESSION_START
    gating_event = GATING_EVENT
    hooks_file = Path("hooks") / "hooks.json"
    late_framework_registration = True
    # Claude Code cancels a `SessionEnd` hook past a short budget on exit, before the closure
    # ends (issue #52): it runs detached, its diagnostics in `<state>/claude-code/session-end.log`.
    detached_events = frozenset({SESSION_END})

    def parse_arguments(self, argv: Sequence[str]) -> tuple[str, dict[str, str]]:
        if len(argv) != 1:
            raise ValueError("usage: launcher.py <Event>")
        return argv[0], {}

    def record(self, firing: Firing, registry: Path) -> Path | None:
        """Write (at an orchestrator's turn) or delete (at `SessionEnd`) the conversation's
        intent record; answer its path."""
        session = safe_id(firing.payload.get("session_id"))
        if session is None:
            return None
        intent = registry / "intents" / session
        framework = turn_framework(firing.event, firing.payload)
        if framework and self.framework_entry(registry, framework).is_file():
            # before anything else can fail
            write_entry(intent, str(firing.payload.get("agent_type")))
        if firing.event == SESSION_END:
            intent.unlink(missing_ok=True)
            return None
        return intent

    def recorded_ids(self, firing: Firing) -> Sequence[str | None]:
        """The subagent's own record, then its conversation's; a starting subagent has none
        yet and takes its conversation's first."""
        host_ids = [safe_id(firing.payload.get("agent_id")),
                    safe_id(firing.payload.get("session_id"))]
        if firing.event == SUBAGENT_START:
            host_ids.reverse()
        return host_ids

    def selected_framework(self, firing: Firing, registry: Path) -> str | None:
        framework = turn_framework(firing.event, firing.payload)
        if framework and self.framework_entry(registry, framework).is_file():
            return framework
        return None

    def not_a_workspace(self, firing: Firing, out: Any) -> int:
        return self.context(firing.event, NOT_A_WORKSPACE, out)

    def framework_entry(self, registry: Path, name: str) -> Path:
        """The registry entry a Claude Code framework plugin writes at its `SessionStart`."""
        return registry / "hosts" / ADAPTER_ID / "frameworks" / name / "root"

    def registered_timeout(self, event: str) -> float | None:
        """The `timeout` of this event's shim entry in the rendered `hooks/hooks.json`."""
        groups = self.rendered_hooks().get(event)
        for group in groups if isinstance(groups, list) else ():
            hooks = group.get("hooks") if isinstance(group, dict) else None
            for hook in hooks if isinstance(hooks, list) else ():
                if isinstance(hook, dict) and "saf-hook" in str(hook.get("command")):
                    timeout = hook.get("timeout")
                    if isinstance(timeout, (int, float)) and timeout > 0:
                        return float(timeout)
        return None

    def context(self, event: str, text: str, out: Any) -> int:
        out.write(json.dumps({"hookSpecificOutput": {
            "hookEventName": event, "additionalContext": text,
        }}) + "\n")
        out.flush()
        return 0

    def deny(self, reason: str, out: Any) -> int:
        """A structured `PreToolUse` denial carrying the remedy."""
        out.write(json.dumps({"hookSpecificOutput": {
            "hookEventName": GATING_EVENT,
            "permissionDecision": "deny",
            "permissionDecisionReason": f"SAFe agentic harness: {reason}",
        }}) + "\n")
        out.flush()
        return 0

    def warn(self, reason: str, out: Any, err: Any) -> int:
        """A `SessionStart` warning the user sees (`systemMessage`), never a veto."""
        out.write(json.dumps({"systemMessage": f"[saf-agentic-harness] {reason}"}) + "\n")
        out.flush()
        return 0

    def failure_exit(self, event: str) -> int:
        """Block where the runtime can veto (exit 2), warn everywhere else (exit 1)."""
        return EXIT_BLOCK if event == GATING_EVENT else EXIT_WARN

    def relay(self, event: str, code: int, stdout: bytes, stderr: bytes, out: Any,
              err: Any) -> int:
        """Relay the adapter's answer, or fail closed where the runtime can veto.

        Claude Code blocks only on exit 2 or a structured deny: an adapter that crashed (exit
        1, a signal) or answered something other than one JSON object must never let a
        governed tool call run. At `PreToolUse` that becomes a structured deny; elsewhere a
        warning (exit 1), never exit 2, which would keep a stopping agent running or erase the
        user's prompt.
        """
        answer = stdout.decode("utf-8", "replace")
        diagnostics = stderr.decode("utf-8", "replace")
        err.write(diagnostics)
        err.flush()
        if code == 0 and is_decision(answer):
            out.write(answer)
            out.flush()
            return 0
        lines = [line.strip() for line in diagnostics.splitlines() if line.strip()]
        cause = lines[-1][:300] if lines else (
            f"exit {code}" if code != 0 else "an answer that is not one JSON object"
        )
        if event == GATING_EVENT:
            return self.deny(f"the harness hook failed, so this call is refused ({cause})", out)
        if event == SESSION_START:
            return self.warn(f"the harness hook failed ({cause})", out, err)
        return EXIT_WARN


LAUNCHER = ClaudeCodeLauncher(_HERE)

if __name__ == "__main__":
    raise SystemExit(LAUNCHER.main())
