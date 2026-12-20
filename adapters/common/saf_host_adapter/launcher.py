"""The harness plugin launcher core, shared by every host: stdlib only.

Each host's `plugin/launcher.py` is a thin `Launcher` subclass: its event names, its answer
shapes, its failure rule, and what it records in the registry. This module is everything the
hosts share (adapter spec, Plugin mode). Before the adapter ever runs, a launcher:

- records what the host session must keep before anything else can fail (the host's
  `record`: an orchestrator's intent record);
- resolves the governed workspace from the session folder's committed `.saf/workspace.yaml`,
  and the framework root from the registry;
- provisions the runtime at the session start, never at any other event;
- fails closed only in a governance context, with the exact remedy;
- keeps the whole firing inside the timeout the host enforces (issue #44): the budget counts
  from the firing's start, every subprocess it runs gets only the time left, the adapter is
  told when the firing started (`--started-at`), and a firing out of time is denied at the
  gating event while the host still honors the answer.

It imports nothing outside the standard library, so a launcher decides even when the runtime
is missing. It ships in every harness plugin under `adapters/common/`.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from .processes import run_tree, start_detached, unwind_on_sigterm

MARKER = Path(".saf") / "workspace.yaml"
REQUIREMENTS_LOCK = "requirements.lock"
REQUIRED_MODULES = ("yaml", "jsonschema", "celpy", "packaging")
MINIMUM_GIT = (2, 38)
READY_STAMP = ".ready"
REGISTRY_VARIABLE = "SAF_AGENTIC_REGISTRY_DIR"
STATE_VARIABLE = "SAF_HARNESS_STATE_DIR"
PYTHON_VARIABLE = "SAF_HARNESS_PYTHON"
SLUG = re.compile(r"^[a-z0-9](?:[a-z0-9.-]{0,62}[a-z0-9])?$")
UNSAFE_ID_CHARACTER = re.compile(r"[^a-z0-9-]")
# Each Git call is bounded, whatever budget is left; so are the provisioning steps.
GIT_TIMEOUT_SECONDS = 20.0
LOCK_TIMEOUT_SECONDS = 900.0
INSTALL_STEP_TIMEOUT_SECONDS = 600.0
IMPORT_CHECK_TIMEOUT_SECONDS = 120.0
# The launcher answers this far before the host's timeout (the larger of both): enough to stop
# a late subprocess and write the denial. The adapter stops its harness calls earlier still
# (`saf_host_adapter.entry`: 25 %, at least 5 s).
REPLY_MARGIN_SECONDS = 2.0
REPLY_MARGIN_RATIO = 0.05
# A host failure exit that blocks where the runtime can veto (both hosts block on it).
EXIT_BLOCK = 2

NOT_A_WORKSPACE = "this folder is not a SAF workspace; ask me to initialise it"
NOT_REGISTERED = "the SAF plugins are not registered yet: start a new session"


class Unavailable(Exception):
    """The runtime cannot serve this firing; the message is the remedy."""


class OutOfTime(Unavailable):
    """The firing's budget is spent: the runtime may be fine, but its answer would come after
    the host's timeout."""


# Registry ----------------------------------------------------------------------------------


def registry_dir(environment: Mapping[str, str] | None = None) -> Path:
    """`SAF_AGENTIC_REGISTRY_DIR`, else `%LOCALAPPDATA%` (Windows) or `$XDG_STATE_HOME`."""
    environment = os.environ if environment is None else environment
    explicit = environment.get(REGISTRY_VARIABLE)
    if explicit:
        return Path(explicit)
    if os.name == "nt" and environment.get("LOCALAPPDATA"):
        return Path(environment["LOCALAPPDATA"]) / "saf-agentic" / "registry"
    state_home = environment.get("XDG_STATE_HOME")
    base = Path(state_home) if state_home else Path.home() / ".local" / "state"
    return base / "saf-agentic" / "registry"


def read_entry(path: Path) -> str | None:
    """One registry entry: a one-line UTF-8 file, surrounding whitespace stripped."""
    try:
        value = path.read_text(encoding="utf-8-sig").strip()
    except OSError:
        return None
    return value or None


def write_entry(path: Path, value: str) -> None:
    """Write through a temporary file in the same folder, then rename over the entry."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(value + "\n")
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def safe_id(value: Any) -> str | None:
    """A host session id as the adapter names its records: lowercase, every character
    outside `[a-z0-9-]` mapped to `-` (`sanitize_identifier`). None when absent."""
    if not isinstance(value, str) or not value:
        return None
    return UNSAFE_ID_CHARACTER.sub("-", value.lower())


# The firing's budget -------------------------------------------------------------------------


class Budget:
    """One firing's end-to-end time budget (issue #44).

    It counts from the firing's start (`started`, wall-clock seconds), not from this process's
    own start, inside the timeout the host enforces for the event (`timeout`): a timed-out
    gating hook fails OPEN, so the launcher must answer before it. With no known timeout
    (an event this plugin does not register), only each Git call is bounded.
    """

    def __init__(self, started: float, timeout: float | None) -> None:
        self.started = started
        self.timeout = timeout
        self._cutoff: float | None = None
        # How long a child stopped at the cutoff may take to stop its own children: half the
        # reply margin, the other half answers the host.
        self.grace = 0.0
        if timeout is not None:
            margin = max(REPLY_MARGIN_SECONDS, timeout * REPLY_MARGIN_RATIO)
            self.grace = margin / 2
            # Measured on the monotonic clock from here on: a wall-clock step cannot move it.
            self._cutoff = time.monotonic() + (started + timeout - margin - time.time())

    def left(self, cap: float | None = None) -> float | None:
        """The seconds left before the launcher must answer, at most `cap`; None for no bound.

        Raises `OutOfTime` once none is left."""
        if self._cutoff is None:
            return cap
        left = self._cutoff - time.monotonic()
        if left <= 0:
            raise OutOfTime(self.expired())
        return left if cap is None else min(cap, left)

    def expired(self) -> str:
        return (
            f"the hook ran out of its {self.timeout:g} s budget before the harness answered "
            "(a slow Git, install or harness)"
        )


# Workspace ---------------------------------------------------------------------------------


def git(
    arguments: Sequence[str], cwd: Path | None = None, budget: Budget | None = None
) -> subprocess.CompletedProcess[str]:
    """Run Git within `GIT_TIMEOUT_SECONDS` and the firing's budget; a stall is `Unavailable`."""
    timeout = budget.left(GIT_TIMEOUT_SECONDS) if budget else GIT_TIMEOUT_SECONDS
    try:
        return subprocess.run(
            ["git", *arguments],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as stalled:
        if budget is not None:
            budget.left()  # raises when the firing's budget is what ran out
        raise Unavailable(
            f"git {arguments[0]} did not answer within {timeout:.0f} s: retry"
        ) from stalled


def require_git(budget: Budget | None = None) -> None:
    """Git >= 2.38 (`git merge-tree --write-tree`), or the remedy."""
    if shutil.which("git") is None:
        raise Unavailable("Git is not installed: install Git >= 2.38, then start a new session")
    completed = git(["--version"], budget=budget)
    found = re.search(r"(\d+)\.(\d+)", completed.stdout)
    version = (int(found.group(1)), int(found.group(2))) if found else (0, 0)
    if version < MINIMUM_GIT:
        shown = completed.stdout.strip().removeprefix("git version ") or "unknown"
        raise Unavailable(f"Git >= 2.38 required (found {shown})")


def find_marker_file(folder: Path) -> Path | None:
    """The nearest folder at or above `folder` holding `.saf/workspace.yaml`, by file tests."""
    for candidate in (folder, *folder.parents):
        if (candidate / MARKER).is_file():
            return candidate
    return None


# Marker properties the core reads and validates, never the launcher: their lines are skipped.
_CORE_MARKER_PROPERTIES = frozenset({"codeRepositories"})


def parse_marker(text: str) -> dict[str, str]:
    """Read the marker's two slug properties (contracts/conf/workspace-marker.schema.json).

    `codeRepositories` (core spec, Terminology: attached code repository) is the core's: the
    launcher skips its block, the lines indented deeper than its key or starting with `-` at
    its indentation, and the core validates the whole marker at initialization. Every other
    line is read as before.
    """
    values: dict[str, str] = {}
    block_indent: int | None = None  # the indentation of a core property's key, in its block
    for number, raw in enumerate(text.splitlines(), 1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or stripped == "---":
            continue
        indent = len(raw) - len(raw.lstrip())
        if block_indent is not None and (
            indent > block_indent or (indent == block_indent and stripped.startswith("-"))
        ):
            continue
        line = stripped.split(" #", 1)[0].strip()
        key, separator, value = line.partition(":")
        key, value = key.strip(), value.strip()
        if not separator or not key:
            raise ValueError(f"line {number} is not 'key: value'")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if key in values:
            raise ValueError(f"'{key}' is declared twice")
        values[key] = value
        block_indent = indent if key in _CORE_MARKER_PROPERTIES else None
    unknown = sorted(set(values) - {"framework", "root"} - _CORE_MARKER_PROPERTIES)
    if unknown:
        raise ValueError(f"unknown properties: {', '.join(unknown)}")
    for key in _CORE_MARKER_PROPERTIES:
        values.pop(key, None)
    for key in ("framework", "root"):
        if key not in values:
            raise ValueError(f"'{key}' is required")
        if not SLUG.match(values[key]):
            raise ValueError(f"'{key}' is not a slug: {values[key]!r}")
    return values


@dataclass(frozen=True)
class Workspace:
    """The SAF workspace a session folder belongs to: its Git top-level and its marker."""

    toplevel: Path
    framework: str
    root: str


def resolve_workspace(folder: Path, budget: Budget | None = None) -> Workspace | None:
    """Adapter spec, Workspace resolution: the Git top-level holding a COMMITTED marker.

    None for an unmarked folder. Raises `Unavailable` when a marker is there but cannot be
    used: Git missing, too old or stalled, the marker not committed, or off its contract.
    """
    if find_marker_file(folder) is None:
        return None
    require_git(budget)
    toplevel = git(["rev-parse", "--show-toplevel"], cwd=folder, budget=budget)
    if toplevel.returncode != 0:
        return None
    top = Path(toplevel.stdout.strip())
    if not (top / MARKER).is_file():
        return None
    committed = git(["show", f"HEAD:{MARKER.as_posix()}"], cwd=top, budget=budget)
    if committed.returncode != 0:
        raise Unavailable(
            f"{top / MARKER} is not committed: commit it to make this folder a SAF workspace"
        )
    try:
        marker = parse_marker(committed.stdout)
    except ValueError as failure:
        raise Unavailable(f"the SAF workspace marker {top / MARKER} is invalid: {failure}")
    return Workspace(top, marker["framework"], marker["root"])


# Provisioning helpers ---------------------------------------------------------------------------


def environment_python(venv: Path) -> Path:
    return venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def platform_python() -> str:
    """This interpreter, as a provisioning failure names it: version and platform."""
    return f"{sys.version.split()[0]} ({sysconfig.get_platform()})"


class ExclusiveLock:
    """An exclusive OS file lock (`fcntl.flock` / `msvcrt.locking`), polled until free."""

    def __init__(self, path: Path, timeout: float = 900.0) -> None:
        self._path, self._timeout, self._handle = path, timeout, -1

    def __enter__(self) -> "ExclusiveLock":
        self._path.parent.mkdir(parents=True, exist_ok=True)
        handle = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o644)
        deadline = time.monotonic() + self._timeout
        while True:
            try:
                _lock(handle)
            except OSError:
                if time.monotonic() >= deadline:
                    os.close(handle)
                    raise Unavailable(f"another session holds {self._path}: start a new session")
                time.sleep(0.1)
                continue
            self._handle = handle
            return self

    def __exit__(self, *_: object) -> None:
        try:
            _unlock(self._handle)
        finally:
            os.close(self._handle)


def _lock(handle: int) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(handle, 0, os.SEEK_SET)
        msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(handle: int) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(handle, 0, os.SEEK_SET)
        msvcrt.locking(handle, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle, fcntl.LOCK_UN)


# The launcher ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Firing:
    """One hook firing as the launcher received it."""

    event: str
    argv: tuple[str, ...]
    raw: bytes
    payload: Mapping[str, Any]
    budget: Budget
    # Host-specific command-line options (`--framework`, `--agent` on Copilot), without `--`.
    options: Mapping[str, str] = field(default_factory=dict)


def read_payload(raw: bytes) -> Mapping[str, Any]:
    """The host's JSON object, or an empty one: the launcher decides on what it can read and
    hands the adapter the untouched bytes, which it refuses itself."""
    try:
        payload = json.loads(raw.decode("utf-8-sig")) if raw.strip() else {}
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


class Launcher:
    """One host's plugin launcher. A host sets the attributes below and implements the host
    methods (`parse_arguments` to `failure_exit`); the rest is shared."""

    adapter_id: str  # adapters/<adapter_id>/adapter.py, and the adapter's state subfolder
    root_variable: str  # the plugin root the host exports to the plugin's hooks
    data_variable: str  # the plugin's persistent data folder the host exports
    data_folder: str  # the data folder beside the registry when the host exports none
    session_start: str  # the event that provisions the runtime
    gating_event: str  # the one event whose answer can veto a tool call
    hooks_file: Path  # the rendered hook registration, relative to the plugin root
    # Hosts do not order two plugins' session-start hooks: whether a framework registered a
    # moment after this one is silent at the session start (else a warning).
    late_framework_registration = False
    # Events whose adapter run would be cancelled by the host before it ends: the launcher
    # starts it detached and answers at once (`close_detached`). Empty: every firing is
    # served inline, inside its budget.
    detached_events: frozenset[str] = frozenset()

    def __init__(self, default_root: Path) -> None:
        self.root = Path(os.environ.get(self.root_variable) or default_root)

    # Host methods ----------------------------------------------------------------------------

    def parse_arguments(self, argv: Sequence[str]) -> tuple[str, dict[str, str]]:
        """The firing's event and host options, or ValueError."""
        raise NotImplementedError

    def record(self, firing: Firing, registry: Path) -> Path | None:
        """Write (or delete) the registry entries this firing owns, before anything else can
        fail; answer the session's intent record path, if it can have one."""
        raise NotImplementedError

    def recorded_ids(self, firing: Firing) -> Sequence[str | None]:
        """The host ids whose adapter record may hold the session's workspace, in order."""
        raise NotImplementedError

    def selected_framework(self, firing: Firing, registry: Path) -> str | None:
        """The framework of an orchestrator this firing selects, if any."""
        raise NotImplementedError

    def not_a_workspace(self, firing: Firing, out: Any) -> int:
        """Tell an orchestrator selected outside a SAF workspace of its framework so."""
        raise NotImplementedError

    def framework_entry(self, registry: Path, name: str) -> Path:
        """The registry entry naming framework `name`'s root for this host."""
        raise NotImplementedError

    def registered_timeout(self, event: str) -> float | None:
        """The timeout the host enforces for this event's hook, from the rendered hooks."""
        raise NotImplementedError

    def deny(self, reason: str, out: Any) -> int:
        """A structured gating-event denial carrying the remedy."""
        raise NotImplementedError

    def warn(self, reason: str, out: Any, err: Any) -> int:
        """A session-start warning the user sees, never a veto."""
        raise NotImplementedError

    def failure_exit(self, event: str) -> int:
        """The exit of a firing that fails closed: blocking where the runtime can veto,
        never trapping the agent elsewhere."""
        raise NotImplementedError

    # Overridable steps -------------------------------------------------------------------------

    def firing_started(self, started: float) -> float:
        """The instant the firing started (wall clock): this launcher's own start."""
        return started

    def route(self, firing: Firing, registry: Path, out: Any, err: Any) -> int | None:
        """Hand the firing to another launcher and answer its exit, or None to serve it."""
        return None

    def screen(self, firing: Firing, registry: Path, workspace: Workspace | None,
               unreadable: str | None, governed: bool, out: Any, err: Any) -> int | None:
        """Answer a firing before the runtime is needed, or None to go on: an orchestrator
        selected outside a SAF workspace of its framework is told so, and stays ungoverned."""
        framework = self.selected_framework(firing, registry)
        if framework and unreadable is None and (
            workspace is None or workspace.framework != framework
        ):
            return self.not_a_workspace(firing, out)
        return None

    def adapter_arguments(self, firing: Firing) -> list[str]:
        """Host arguments the adapter takes after the shared ones."""
        return []

    def relay(self, event: str, code: int, stdout: bytes, stderr: bytes, out: Any,
              err: Any) -> int:
        """Relay the adapter's answer unchanged (a runtime that vetoes on any failure)."""
        out.write(stdout.decode("utf-8", "replace"))
        err.write(stderr.decode("utf-8", "replace"))
        out.flush()
        err.flush()
        return code

    # Shared steps ------------------------------------------------------------------------------

    def fail(self, event: str, reason: str, out: Any, err: Any) -> int:
        """A firing the adapter could not complete: denied at the gating event, a warning at
        the session start, and the host's failure exit elsewhere."""
        if event == self.gating_event:
            return self.deny(reason, out)
        if event == self.session_start:
            return self.warn(reason, out, err)
        err.write(f"[saf-agentic-harness] {reason}\n")
        err.flush()
        return self.failure_exit(event)

    def read_version(self) -> str:
        return (self.root / "VERSION").read_text(encoding="utf-8").strip()

    def rendered_hooks(self) -> Mapping[str, Any]:
        """The plugin's rendered hook registration (`hooks_file`), empty when unreadable."""
        try:
            hooks = json.loads((self.root / self.hooks_file).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        found = hooks.get("hooks") if isinstance(hooks, dict) else None
        return found if isinstance(found, dict) else {}

    def data_dir(self, environment: Mapping[str, str] | None = None) -> Path:
        """The host's plugin data folder, else a per-user folder beside the registry."""
        environment = os.environ if environment is None else environment
        explicit = environment.get(self.data_variable)
        if explicit:
            return Path(explicit)
        return registry_dir(environment).parent / self.data_folder

    def state_dir(self) -> Path:
        """The adapter's state folder: `SAF_HARNESS_STATE_DIR`, else `<plugin data>/state`."""
        return Path(os.environ.get(STATE_VARIABLE) or self.data_dir() / "state")

    def environment_key(self) -> str:
        """`<version>-<lock sha256[:12]>-<Python ABI tag>-<platform tag>`."""
        lock = self.root / REQUIREMENTS_LOCK
        digest = hashlib.sha256(lock.read_bytes()).hexdigest()[:12] if lock.is_file() else "nolock"
        abi = f"{sys.implementation.name}{sys.version_info[0]}{sys.version_info[1]}"
        platform = re.sub(r"[^A-Za-z0-9]+", "_", sysconfig.get_platform())
        return f"{self.read_version()}-{digest}-{abi}-{platform}"

    def environment_dir(self) -> Path:
        return self.data_dir() / "venv" / self.environment_key()

    def runtime_python(self) -> Path:
        """The interpreter the adapter runs under, or the remedy when it is not ready."""
        if os.environ.get(PYTHON_VARIABLE):
            return Path(sys.executable)
        venv = self.environment_dir()
        if not (venv / READY_STAMP).is_file():
            failure = read_entry(venv.with_name(venv.name + ".failed"))
            raise Unavailable(
                f"the SAF harness runtime could not be provisioned: {failure}"
                if failure
                else "the SAF harness runtime is not provisioned yet (see the "
                f"{self.session_start} warning): start a new session"
            )
        return environment_python(venv)

    def provision(self, budget: Budget | None = None) -> Path:
        """Adapter spec, Python provisioning: build the keyed environment once, `.ready` last.

        Within the session start's `budget`: waiting for another session's build, each
        installer step and the import check get only the time left, so a slow install ends as
        the session start warning, with the remedy, before the host's timeout.
        """
        if os.environ.get(PYTHON_VARIABLE):
            self.check_imports(Path(sys.executable), budget)
            return Path(sys.executable)
        venv = self.environment_dir()
        failed = venv.with_name(venv.name + ".failed")
        wait = budget.left(LOCK_TIMEOUT_SECONDS) if budget else LOCK_TIMEOUT_SECONDS
        with ExclusiveLock(venv.with_name(venv.name + ".lock"), wait):
            if (venv / READY_STAMP).is_file():
                return environment_python(venv)
            try:
                self.build_environment(venv, budget)
            except Unavailable as failure:
                write_entry(failed, str(failure))
                raise
            failed.unlink(missing_ok=True)
            write_entry(venv / READY_STAMP, self.read_version())
        return environment_python(venv)

    def installer_steps(self, venv: Path, lock: Path) -> list[list[str]]:
        """`uv` when it is on PATH, else `venv` + `pip`; hashes required, binaries only."""
        uv = shutil.which("uv")
        if uv:
            return [
                [uv, "venv", "--quiet", "--python", sys.executable, str(venv)],
                [uv, "pip", "install", "--quiet", "--python", str(environment_python(venv)),
                 "--require-hashes", "--only-binary", ":all:", "-r", str(lock)],
            ]
        return [
            [sys.executable, "-m", "venv", str(venv)],
            [str(environment_python(venv)), "-m", "pip", "install", "--quiet",
             "--disable-pip-version-check", "--require-hashes", "--only-binary=:all:",
             "-r", str(lock)],
        ]

    def build_environment(self, venv: Path, budget: Budget | None = None) -> None:
        lock = self.root / REQUIREMENTS_LOCK
        if not lock.is_file():
            raise Unavailable(f"the harness plugin ships no {REQUIREMENTS_LOCK}")
        shutil.rmtree(venv, ignore_errors=True)
        child = {key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"}
        try:
            for step in self.installer_steps(venv, lock):
                timeout = (
                    budget.left(INSTALL_STEP_TIMEOUT_SECONDS) if budget
                    else INSTALL_STEP_TIMEOUT_SECONDS
                )
                completed = run_tree(step, env=child, timeout=timeout, text=True)
                if completed.returncode != 0:
                    detail = " / ".join(
                        (completed.stderr or completed.stdout).strip().splitlines()[-3:]
                    )
                    raise Unavailable(
                        f"installing the harness requirements for Python {platform_python()} "
                        f"failed ({Path(step[0]).name}): {detail or 'no output'}. Check the "
                        "network, or set PIP_INDEX_URL / UV_INDEX_URL; if no wheel fits this "
                        "interpreter, set SAF_HARNESS_PYTHON to another Python >= 3.10; then "
                        "start a new session"
                    )
            self.check_imports(environment_python(venv), budget)
        except (OutOfTime, subprocess.TimeoutExpired) as late:
            raise Unavailable(
                f"installing the harness requirements for Python {platform_python()} did not "
                f"finish within the {self.session_start} hook's time: check the network, or "
                "set PIP_INDEX_URL / UV_INDEX_URL; then start a new session to retry"
            ) from late

    def check_imports(self, python: Path, budget: Budget | None = None) -> None:
        timeout = (
            budget.left(IMPORT_CHECK_TIMEOUT_SECONDS) if budget
            else IMPORT_CHECK_TIMEOUT_SECONDS
        )
        try:
            completed = subprocess.run(
                [str(python), "-c", f"import {', '.join(REQUIRED_MODULES)}"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as late:
            raise Unavailable(
                f"{python} did not import the harness requirements "
                f"({', '.join(REQUIRED_MODULES)}) within {timeout:.0f} s"
            ) from late
        if completed.returncode != 0:
            last = (completed.stderr.strip().splitlines() or ["no output"])[-1]
            raise Unavailable(
                f"{python} cannot import the harness requirements "
                f"({', '.join(REQUIRED_MODULES)}): {last}"
            )

    def recorded_folder(self, firing: Firing) -> Path | None:
        """The workspace the session was fixed to when its adapter record was created.

        Adapter spec, Workspace resolution: later firings never re-resolve it; a starting
        subagent takes its dispatcher's. None when no record names one.
        """
        for host_id in self.recorded_ids(firing):
            if host_id is None:
                continue
            record = self.state_dir() / self.adapter_id / "sessions" / f"{host_id}.json"
            try:
                workspace = json.loads(record.read_text(encoding="utf-8")).get("workspace")
            except (OSError, ValueError, AttributeError):
                continue
            if isinstance(workspace, str) and workspace:
                return Path(workspace)
        return None

    def adapter_environment(self) -> dict[str, str]:
        """The adapter derives the layout from the framework's `.env`: no inherited
        FRAMEWORK_*."""
        environment = {
            key: value for key, value in os.environ.items() if not key.startswith("FRAMEWORK_")
        }
        environment[STATE_VARIABLE] = str(self.state_dir())
        environment.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
        return environment

    def close_detached(self, event: str, command: Sequence[str], raw: bytes) -> int:
        """Start the adapter for `event` in a process of its own and answer at once.

        For an event the host cancels before its closure ends (`detached_events`): Claude Code
        gives `SessionEnd` hooks a short budget on exit, and the closure (the adapter, then
        `end-session`) takes about 2 s; run inline, it was cut short and left the session open,
        holding its workflow instance (issue #52). Detached, it outlives the hook; the hook's
        budget no longer bounds it, the adapter's own deadline does. Its diagnostics go to
        `<state>/<adapter>/<event>.log`.
        """
        log = self.state_dir() / self.adapter_id / f"{_kebab(event)}.log"
        start_detached(command, input=raw, env=self.adapter_environment(), log=log)
        return 0

    def run(self, argv: Sequence[str], stdin: Any, out: Any, err: Any,
            started: float | None = None) -> int:
        """Serve one firing; `started` is when the process started (wall clock)."""
        event, options = self.parse_arguments(argv)
        started = self.firing_started(time.time() if started is None else started)
        raw = stdin.read()
        firing = Firing(event, tuple(argv), raw, read_payload(raw),
                        Budget(started, self.registered_timeout(event)), options)
        registry = registry_dir()

        routed = self.route(firing, registry, out, err)
        if routed is not None:
            return routed

        intent = self.record(firing, registry)
        folder = self.recorded_folder(firing) or Path(str(firing.payload.get("cwd") or os.getcwd()))
        unusable: Unavailable | None = None
        try:
            workspace = resolve_workspace(folder, firing.budget)
        except Unavailable as failure:
            workspace, unusable = None, failure
        unreadable = None if unusable is None else str(unusable)
        marked = workspace is not None or unusable is not None
        governed = marked or (intent is not None and intent.is_file())

        screened = self.screen(firing, registry, workspace, unreadable, governed, out, err)
        if screened is not None:
            return screened
        if not governed and event != self.session_start:
            return 0

        try:
            if event == self.session_start:
                python = self.provision(firing.budget)
            else:
                python = self.runtime_python()
            if unusable is not None:
                raise unusable
            if workspace is None:
                # No marker, so Git is unchecked: an intent in an unmarked folder, or the
                # session start of any folder, still names a missing or old Git.
                require_git(firing.budget)
                return 0  # no governance context, or an intent in an unmarked folder
            framework_root = read_entry(self.framework_entry(registry, workspace.framework))
            if not framework_root or not Path(framework_root).is_dir():
                if event == self.session_start and self.late_framework_registration:
                    return 0  # only a gating event needs it now
                raise Unavailable(NOT_REGISTERED)
            timeout = firing.budget.left()
        except OutOfTime as late:
            # The runtime may be fine; the governed firing just cannot be served in time.
            return self.fail(event, str(late), out, err)
        except Unavailable as failure:
            if event == self.gating_event and governed:
                return self.deny(str(failure), out)
            if event == self.session_start:
                return self.warn(str(failure), out, err)
            return 0

        command = [
            str(python), str(self.root / "adapters" / self.adapter_id / "adapter.py"), "hook",
            "--event", event, "--framework-dir", framework_root,
            "--workspace-dir", str(workspace.toplevel), "--workspace-root", workspace.root,
            "--started-at", f"{firing.budget.started:.6f}", *self.adapter_arguments(firing),
        ]
        if event in self.detached_events:
            return self.close_detached(event, command, raw)
        try:
            # Out of time, the adapter is asked to stop first: it stops a running harness
            # command with its tree (`processes.unwind_on_sigterm`), then it is killed. It
            # stays in this process group, so a host cancelling the hook reaches it.
            completed = run_tree(command, input=raw, env=self.adapter_environment(),
                                 timeout=timeout, grace=firing.budget.grace, group=False)
        except subprocess.TimeoutExpired as late:
            err.write((late.stderr or b"").decode("utf-8", "replace"))
            return self.fail(event, firing.budget.expired(), out, err)
        return self.relay(event, completed.returncode, completed.stdout, completed.stderr,
                          out, err)

    def main(self, argv: Sequence[str] | None = None) -> int:
        started = time.time()
        unwind_on_sigterm()
        for stream in (sys.stdout, sys.stderr):
            reconfigure = getattr(stream, "reconfigure", None)
            if reconfigure is not None:
                reconfigure(encoding="utf-8", errors="replace")
        arguments = list(sys.argv[1:] if argv is None else argv)
        try:
            return self.run(arguments, sys.stdin.buffer, sys.stdout, sys.stderr, started)
        except Exception as failure:  # noqa: BLE001 - a defect denies; it never crashes open
            sys.stderr.write(
                f"[saf-agentic-harness] launcher failed: {type(failure).__name__}: {failure}\n"
            )
            return self.failure_exit(arguments[0] if arguments else "")


def started_at(value: str | None) -> float | None:
    """A firing start passed along as text (wall-clock seconds), None when absent or not a
    finite past instant."""
    try:
        instant = float(value) if value else None
    except ValueError:
        return None
    if instant is None or not math.isfinite(instant) or instant > time.time():
        return None
    return instant


def _kebab(event: str) -> str:
    """`SessionEnd` / `sessionEnd` → `session-end`: an event name as a file name."""
    return re.sub(r"(?<!^)(?=[A-Z])", "-", event).lower()


__all__ = [
    "Budget",
    "EXIT_BLOCK",
    "ExclusiveLock",
    "Firing",
    "Launcher",
    "MARKER",
    "NOT_A_WORKSPACE",
    "NOT_REGISTERED",
    "OutOfTime",
    "READY_STAMP",
    "SLUG",
    "Unavailable",
    "Workspace",
    "find_marker_file",
    "git",
    "parse_marker",
    "read_entry",
    "read_payload",
    "registry_dir",
    "require_git",
    "resolve_workspace",
    "safe_id",
    "started_at",
    "write_entry",
]
