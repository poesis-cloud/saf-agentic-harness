"""Child processes bounded in time and stopped with everything they started: stdlib only.

Two layers run a child that starts children of its own, and neither may let them outlive a
failure it reports:

- the adapter runs each harness command, which starts Git children: a commit or a revert must
  not go on changing the workspace after the adapter reported the command failed;
- the plugin launcher runs the adapter, which runs harness commands, each in a process group
  of its own: a firing the launcher denies for lack of time must not leave a harness command
  running behind the denial. The launcher asks the adapter to stop first (SIGTERM, on POSIX);
  the adapter unwinds (`unwind_on_sigterm`) and stops its harness command's tree itself. The
  adapter stays in the launcher's process group (`group=False`), so a host cancelling the
  hook's process group still reaches it.

One child is the exception: a closure the host would cancel before it ends (Claude Code's
`SessionEnd`, issue #52) is started detached (`start_detached`), outside the hook's process
group, and left to finish on its own.

Windows stops a tree by parentage (`taskkill /T`), which reaches every descendant whatever its
process group.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

# Bounded: a reaped-late zombie must not eat the hook's remaining budget.
REAP_SECONDS = 2.0


def run_tree(
    argv: Sequence[str],
    *,
    input: bytes | str | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
    grace: float = 0.0,
    text: bool = False,
    group: bool = True,
) -> subprocess.CompletedProcess[Any]:
    """Run `argv` and answer its outcome.

    Past `timeout` seconds, or on any exception (a signal unwinding this process included),
    it is stopped with its whole tree (`stop_tree`, with `grace`) before the exception is
    raised; a `TimeoutExpired` carries what the child wrote. Without `input` the child
    inherits this process's stdin.

    `group`: the child gets a process group of its own (POSIX: its own session), stopped as
    a whole; else it stays in this process's group, where whoever cancels this process's
    group reaches it too, and only the child itself is signalled.
    """
    options: dict[str, Any] = {}
    if group and os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    elif group:
        options["start_new_session"] = True
    if text:
        options.update(text=True, encoding="utf-8", errors="replace")
    process = subprocess.Popen(
        list(argv),
        stdin=subprocess.PIPE if input is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=None if env is None else dict(env),
        **options,
    )
    try:
        stdout, stderr = process.communicate(input, timeout=timeout)
    except subprocess.TimeoutExpired as expired:
        expired.stdout, expired.stderr = stop_tree(process, grace, group)
        raise
    except BaseException:
        stop_tree(process, grace, group)
        raise
    return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)


def stop_tree(
    process: subprocess.Popen[Any], grace: float = 0.0, group: bool = True
) -> tuple[Any, Any]:
    """Stop `process` and every descendant, wait until they are gone, and answer what it wrote.

    On POSIX, with a `grace`, the process (its process group, when it leads one) is first
    asked to stop (SIGTERM) and given that long, so a child that started process groups of
    its own can stop them; then it is killed. A SIGTERM to THIS process waits until the tree
    is stopped: unwinding in the middle would let the tree outlive it.
    """
    signal_child = _signal_group if group else _signal_process
    with _sigterm_deferred():
        output: tuple[Any, Any] | None = None
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                capture_output=True,
                check=False,
            )
            process.kill()
        else:
            if grace > 0:
                signal_child(process.pid, signal.SIGTERM)
                try:
                    output = process.communicate(timeout=grace)
                except subprocess.TimeoutExpired:
                    pass
            if output is None or group:
                signal_child(process.pid, signal.SIGKILL)
        if output is None:
            try:
                output = process.communicate(timeout=REAP_SECONDS)
            except subprocess.TimeoutExpired:
                process.kill()
                output = process.communicate()
        if group and os.name != "nt":
            deadline = time.monotonic() + REAP_SECONDS
            while time.monotonic() < deadline:
                try:
                    os.killpg(process.pid, 0)
                except (ProcessLookupError, PermissionError):
                    break
                time.sleep(0.05)
    return output


def start_detached(
    argv: Sequence[str],
    *,
    input: bytes,
    env: Mapping[str, str] | None = None,
    log: Path,
) -> None:
    """Start `argv` in a process of its own, feed it `input` and return at once.

    The child has its own session on POSIX (a detached process in a process group of its own on
    Windows), so a host cancelling the hook's process group does not reach it; it outlives the
    caller and appends its stdout and stderr to `log`.
    """
    options: dict[str, Any] = {"start_new_session": True}
    if os.name == "nt":
        options = {"creationflags": getattr(subprocess, "DETACHED_PROCESS", 0)
                   | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("ab") as sink:
        process = subprocess.Popen(
            list(argv),
            stdin=subprocess.PIPE,
            stdout=sink,
            stderr=sink,
            env=None if env is None else dict(env),
            **options,
        )
    assert process.stdin is not None
    try:
        process.stdin.write(input)
        process.stdin.close()
    except OSError:
        pass  # the child reads an empty payload and fails closed in its own log


def unwind_on_sigterm() -> None:
    """Make a SIGTERM unwind this process like an exception (POSIX), so that a child it runs
    through `run_tree` is stopped with its tree before the process exits instead of
    outliving it. The plugin launcher stops an adapter (and a launcher it routed a firing
    to) this way."""
    if os.name != "nt":
        signal.signal(signal.SIGTERM, _unwind)


def _unwind(signum: int, _frame: Any) -> None:
    raise SystemExit(128 + signum)


def _signal_group(group: int, signum: int) -> None:
    try:
        os.killpg(group, signum)
    except (ProcessLookupError, PermissionError):
        pass


def _signal_process(pid: int, signum: int) -> None:
    try:
        os.kill(pid, signum)
    except (ProcessLookupError, PermissionError):
        pass


@contextlib.contextmanager
def _sigterm_deferred() -> Iterator[None]:
    mask = getattr(signal, "pthread_sigmask", None)
    if os.name == "nt" or mask is None:
        yield
        return
    previous = mask(signal.SIG_BLOCK, {signal.SIGTERM})
    try:
        yield
    finally:
        mask(signal.SIG_SETMASK, previous)


__all__ = ["REAP_SECONDS", "run_tree", "stop_tree", "unwind_on_sigterm"]
