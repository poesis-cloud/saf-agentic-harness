"""The hook entry every host adapter runs: host event JSON on stdin, decision JSON on stdout.

    <python> adapters/<host>/adapter.py hook --event <event> [--framework-dir <dir>]
        [--workspace-dir <dir>] [--workspace-root <slug>] [--started-at <seconds>]
        [--agent <slug>] [--layout FRAMEWORK_<X>_DIR=<path>]...

Each host's `adapter.py` is one `HostEntry`: its event names, its adapter and decision shapes,
its hook registrations and its failure rule. `--agent` and `--layout` exist only on a host with
agent-scoped hooks (their registrations, `scoped_registrations`). In plugin mode the launcher
passes the workspace it resolved from the session folder's marker, that marker's `root`
(`--workspace-root`), and the instant the host fired the hook (`--started-at`).

Bootstrap failure (spec, as for every adapter): any failure escaping the hook handling — a
missing or non-directory framework root, an unreadable or malformed `.env`, an off-contract
binding, an unreadable payload, an unexpected crash — fails closed with a stderr diagnostic and
the host's failure exit (`HostEntry.failure_exit`), never an exit the runtime fails open on. A
pass-through on failure is never chosen, even for a session without a record: a broken
bootstrap is exactly what keeps H0 from creating that record.

The deadline: every harness call of a firing ends well inside the timeout the event is
registered with, since a runtime fails a timed-out gating hook OPEN. It counts from the
firing's start (`--started-at`), so the time the launcher spent before the adapter ran is
already spent (issue #44).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Callable, Mapping, Sequence, TextIO

import yaml

from .binding import GATING_PROBES, ToolBinding, load_tool_binding
from .invocation import HarnessInvocation
from .layout import LAYOUT_VARIABLES, resolve_layout, resolve_state_dir
from .payload import HookInput
from .processes import unwind_on_sigterm
from .reports import ContextRenderer
from .runner import SubprocessCommandRunner
from .tracker import SessionTracker

# Harness calls must end this far before the registered `timeoutSec` (the larger of both).
DEADLINE_MARGIN_SECONDS = 5.0
DEADLINE_MARGIN_RATIO = 0.25

Build = Callable[
    [str | None, str | None, Mapping[str, str], "float | None"], "tuple[Any, ToolBinding]"
]


@dataclass(frozen=True)
class HostEntry:
    """One host's hook entry over the shared adapter core."""

    adapter_dir: Path
    adapter_id: str
    events: Sequence[str]
    # The host's `saf_host_adapter.core.Adapter` subclass.
    adapter: Callable[..., Any]
    # `decision, event -> stdout text` (empty for a pass-through).
    render: Callable[[Any, str], str]
    # The exit of a firing that fails closed (see the module docstring).
    failure_exit: Callable[[str], int]
    # `(file, key)` hook registrations, in this adapter folder, that carry `timeoutSec`.
    registrations: Sequence[tuple[str, str]] = (("hooks.yaml", "hooks"),)
    # The agent-scoped hook registrations: searched first for a firing that names its agent.
    scoped_registrations: Sequence[tuple[str, str]] = ()
    gating_probes: Sequence[tuple[str, str]] = GATING_PROBES
    # Whether the host's shell tool reads POSIX quoting on every OS (else Windows quoting
    # on Windows).
    posix_shell: bool = False
    # Whether the host session id names a starting subagent's dispatcher (`HookInput`).
    dispatcher_from_session: bool = True
    # Runs before the configuration loads, on the decoded payload (`event, payload`).
    hold: Callable[[str, Mapping[str, Any]], None] | None = None

    @property
    def harness_entrypoint(self) -> Path:
        return self.adapter_dir.parents[1] / "harness.py"

    def read_harness_version(self) -> str:
        """The installed harness version (`VERSION` at the harness root)."""
        return (self.adapter_dir.parents[1] / "VERSION").read_text(encoding="utf-8").strip()

    def hook_deadline(self, event: str, scoped: bool, started: float) -> float:
        """The instant every harness call of this firing must finish by: well inside the
        `timeoutSec` the event is registered with, counted from `started` (the firing's start
        on the monotonic clock). The registration is the renderers' own source of truth."""
        registrations = [*self.registrations, *self.scoped_registrations]
        if scoped:
            registrations = [*self.scoped_registrations, *self.registrations]
        for source, key in registrations:
            registered = yaml.safe_load((self.adapter_dir / source).read_text(encoding="utf-8"))
            entry = ((registered or {}).get(key) or {}).get(event)
            if isinstance(entry, Mapping):
                timeout = entry.get("timeoutSec")
                if not isinstance(timeout, (int, float)) or timeout <= 0:
                    raise ValueError(f"{source} gives '{event}' no positive timeoutSec")
                margin = max(DEADLINE_MARGIN_SECONDS, timeout * DEADLINE_MARGIN_RATIO)
                return started + timeout - margin
        raise ValueError(f"no hook registration names the event '{event}'")

    def build_adapter(
        self,
        framework_dir: str | None,
        workspace_dir: str | None = None,
        layout_overrides: Mapping[str, str] | None = None,
        deadline: float | None = None,
    ) -> tuple[Any, ToolBinding]:
        """Build the adapter and its binding from this directory and the framework layout."""
        layout = resolve_layout(
            framework_dir, workspace_dir=workspace_dir, overrides=layout_overrides
        )
        binding = load_tool_binding(
            self.adapter_dir, framework_dir=layout.framework_dir,
            gating_probes=self.gating_probes,
        )
        workspace = str(layout.resolve("FRAMEWORK_WORKSPACE_DIR"))
        adapter = self.adapter(
            binding=binding,
            tracker=SessionTracker(resolve_state_dir(self.adapter_id)),
            context_renderer=ContextRenderer(
                instructions_dir=layout.resolve("FRAMEWORK_INSTRUCTIONS_DIR"),
                skills_dir=layout.resolve("FRAMEWORK_SKILLS_DIR"),
            ),
            runner=SubprocessCommandRunner(
                harness_entrypoint=self.harness_entrypoint,
                layout_environment=layout.environment,
                deadline=deadline,
            ),
            workspace_dir=workspace,
            invocation=HarnessInvocation(
                python=sys.executable,
                harness=str(self.harness_entrypoint),
                windows=os.name == "nt" and not self.posix_shell,
                framework_dir=str(layout.framework_dir),
                workspace_dir=workspace,
            ),
            harness_version=self.read_harness_version(),
        )
        return adapter, binding

    def hook_input(self, arguments: argparse.Namespace, payload: Mapping[str, Any],
                   binding: ToolBinding) -> HookInput:
        return HookInput(
            event=arguments.event,
            payload=payload,
            binding=binding,
            scoping_agent=getattr(arguments, "agent", None),
            dispatcher_from_session=self.dispatcher_from_session,
        )

    def run_hook(
        self,
        argv: Sequence[str],
        stdin: BinaryIO,
        stdout: TextIO,
        stderr: TextIO,
        build: Build | None = None,
    ) -> int:
        started, now = time.monotonic(), time.time()
        arguments = self.parse_arguments(argv)
        build = build or self.build_adapter
        try:
            raw = stdin.read()
            payload = json.loads(raw.decode("utf-8-sig")) if raw.strip() else {}
            if not isinstance(payload, Mapping):
                raise ValueError("the hook payload is not a JSON object")
            if self.hold is not None:
                self.hold(arguments.event, payload)
            overrides = read_layout_overrides(getattr(arguments, "layout", ()))
            deadline = self.hook_deadline(
                arguments.event,
                getattr(arguments, "agent", None) is not None,
                firing_start(started, now, arguments.started_at),
            )
            if arguments.workspace_root is not None:
                require_workspace_root(arguments.framework_dir, overrides, arguments.workspace_root)
            adapter, binding = build(
                arguments.framework_dir, arguments.workspace_dir, overrides, deadline
            )
            hook = self.hook_input(arguments, payload, binding)
            # The session's workspace was fixed when its record was created (adapter spec,
            # Session identity): a later firing never re-resolves it.
            recorded = adapter.recorded_workspace(hook)
            if recorded and recorded != adapter.workspace_dir:
                adapter, binding = build(arguments.framework_dir, recorded, overrides, deadline)
                hook = self.hook_input(arguments, payload, binding)
            decision = adapter.handle(hook)
        except Exception as failure:  # noqa: BLE001 - the entry must never crash open
            print(
                f"[{self.adapter_id}] {arguments.event}: the hook failed — failing closed: "
                f"{type(failure).__name__}: {failure}",
                file=stderr,
            )
            stderr.flush()
            return self.failure_exit(arguments.event)
        output = self.render(decision, arguments.event)
        if output:
            stdout.write(output + "\n")
            stdout.flush()
        return 0

    def parse_arguments(self, argv: Sequence[str]) -> argparse.Namespace:
        parser = argparse.ArgumentParser(prog="adapter.py")
        parser.add_argument("command", choices=("hook",))
        parser.add_argument("--event", required=True, choices=self.events)
        if self.scoped_registrations:
            parser.add_argument("--agent", default=None)
        parser.add_argument("--framework-dir", default=None)
        parser.add_argument("--workspace-dir", default=None)
        parser.add_argument("--workspace-root", default=None)
        parser.add_argument("--started-at", default=None, type=float, metavar="SECONDS")
        if self.scoped_registrations:
            parser.add_argument(
                "--layout", action="append", default=[], metavar="FRAMEWORK_X_DIR=PATH"
            )
        return parser.parse_args(list(argv))

    def main(self, argv: Sequence[str] | None = None) -> int:
        force_utf8_stdio()
        # A launcher stopping a firing out of time asks first (SIGTERM): unwinding stops a
        # running harness command with its process tree before this process exits.
        unwind_on_sigterm()
        arguments = list(argv) if argv is not None else sys.argv[1:]
        try:
            return self.run_hook(
                argv=arguments, stdin=sys.stdin.buffer, stdout=sys.stdout, stderr=sys.stderr
            )
        except SystemExit as exit_:
            # argparse refuses a malformed command line with exit 2, and a SIGTERM unwinds:
            # the host's failure exit instead (exit 2 where the runtime can veto, never one
            # that traps an agent).
            return self.failure_exit(event_argument(arguments)) if exit_.code else 0


def firing_start(started: float, now: float, started_at: float | None) -> float:
    """The firing's start on this process's monotonic clock (`started`, read with the wall
    clock's `now`): `started_at` (wall clock), never later than this process's own start."""
    if started_at is None:
        return started
    if not math.isfinite(started_at):
        raise ValueError(f"--started-at {started_at!r} is not an instant")
    return started - max(0.0, now - started_at)


def require_workspace_root(
    framework_dir: str | None, overrides: Mapping[str, str], root: str
) -> None:
    """The marker's `root` must name a top-level node of the framework's workspace layout.

    Adapter spec, Workspace resolution: otherwise a configuration error, failing closed.
    """
    layout = resolve_layout(framework_dir, overrides=overrides)
    source = layout.framework_dir / "conf" / "workspace.conf.yaml"
    loaded = yaml.safe_load(source.read_text(encoding="utf-8")) or {}
    nodes = loaded.get("nodes") if isinstance(loaded, Mapping) else None
    slugs = {node.get("slug") for node in nodes or () if isinstance(node, Mapping)}
    if root not in slugs:
        raise ValueError(
            f"the SAF workspace marker's root '{root}' is not a top-level node of {source}"
        )


def read_layout_overrides(pairs: Sequence[str]) -> dict[str, str]:
    """`--layout VAR=VALUE` pairs: the install-time layout a scoped hook (no `env`) carries."""
    overrides: dict[str, str] = {}
    for pair in pairs:
        variable, separator, value = pair.partition("=")
        if not separator or variable not in LAYOUT_VARIABLES or not value:
            raise ValueError(f"--layout {pair!r} is not FRAMEWORK_<X>_DIR=<path>")
        overrides[variable] = value
    return overrides


def event_argument(argv: Sequence[str]) -> str:
    """The `--event` value of a command line argparse could not read, else empty."""
    arguments = list(argv)
    return next((arguments[i + 1] for i, a in enumerate(arguments[:-1]) if a == "--event"), "")


def force_utf8_stdio() -> None:
    """Answer UTF-8 whatever the console codepage: scoped hooks carry no PYTHONUTF8."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


__all__ = [
    "DEADLINE_MARGIN_RATIO",
    "DEADLINE_MARGIN_SECONDS",
    "HostEntry",
    "event_argument",
    "firing_start",
    "force_utf8_stdio",
    "read_layout_overrides",
    "require_workspace_root",
]
