"""`claude-code` entry, plugin renderer and launcher: fail-closed exits, the rendered plugin,
and the launcher's governance context."""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path

import pytest

from claude_rig import ADAPTER_DIR, PLUGIN, SESSION, load_script

ENTRY = load_script("claude_code_entry", "adapter.py")
RENDER = load_script("claude_code_render_plugin", "render_plugin.py")
MODULE = load_script("claude_code_launcher", "plugin/launcher.py")
LAUNCHER = MODULE.LAUNCHER


def _run_entry(event: str, payload: dict, framework_dir: Path) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    code = ENTRY.run_hook(
        ["hook", "--event", event, "--framework-dir", str(framework_dir)],
        io.BytesIO(json.dumps(payload).encode("utf-8")),
        stdout,
        stderr,
    )
    return code, stdout.getvalue(), stderr.getvalue()


@pytest.mark.parametrize(("event", "code"), [("PreToolUse", 2), ("Stop", 1), ("SubagentStop", 1), ("UserPromptSubmit", 1)])
def test_a_broken_bootstrap_blocks_only_where_the_runtime_can_veto(
    tmp_path: Path, event: str, code: int
) -> None:
    exit_code, stdout, stderr = _run_entry(event, {"session_id": SESSION}, tmp_path / "missing")
    assert (exit_code, stdout) == (code, "")
    assert "failing closed" in stderr


def test_a_prompt_hook_failing_before_h0_holds_the_turn_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Copilot review of #42: a UserPromptSubmit whose bootstrap fails (exit 1, which Claude
    Code does not block on) leaves an unregistered turn record, never no record."""
    from saf_host_adapter.layout import resolve_state_dir
    from saf_host_adapter.tracker import SessionTracker

    monkeypatch.setenv("SAF_HARNESS_STATE_DIR", str(tmp_path / "state"))
    tracker = SessionTracker(resolve_state_dir("claude-code"))
    prompt = {"session_id": SESSION, "agent_type": f"{PLUGIN}:orch", "prompt_id": "p-1"}
    for skipped in ({**prompt, "agent_id": "a1"}, {"session_id": SESSION}):
        assert _run_entry("UserPromptSubmit", skipped, tmp_path / "missing")[0] == 1
        assert tracker.read(SESSION) is None
    assert _run_entry("UserPromptSubmit", prompt, tmp_path / "missing")[0] == 1
    record = tracker.read(SESSION)
    assert record is not None and not record.registered and record.agent == "orch"
    assert record.session_id == f"{SESSION}-tp-1"


def test_a_malformed_command_line_never_traps_a_stopping_agent(capsys) -> None:
    assert ENTRY.main(["hook", "--event", "Stop", "--unknown"]) == 1
    assert ENTRY.main(["hook", "--event", "PreToolUse", "--unknown"]) == 2


def test_the_hook_deadline_stays_inside_the_registered_timeout() -> None:
    assert ENTRY.hook_deadline("PreToolUse", False, 0.0) == 90.0
    with pytest.raises(ValueError):
        ENTRY.hook_deadline("Notification", False, 0.0)


def test_the_hook_deadline_counts_from_the_launchers_start(tmp_path: Path) -> None:
    """Issue #44: the time the launcher spent before the adapter ran is spent."""
    import time

    seen: list[float] = []

    def build(framework_dir, workspace_dir, overrides, deadline):
        seen.append(deadline)
        raise RuntimeError("built")

    before = time.monotonic()
    code = ENTRY.run_hook(
        ["hook", "--event", "PreToolUse", "--started-at", f"{time.time() - 30:.6f}"],
        io.BytesIO(b"{}"), io.StringIO(), io.StringIO(), build=build,
    )
    assert code == 2
    assert before + 59 < seen[-1] < time.monotonic() + 61


def test_the_rendered_hooks_reach_the_shim_through_the_plugin_root() -> None:
    hooks = RENDER.render_hooks()["hooks"]
    assert set(hooks) == {
        "SessionStart", "UserPromptSubmit", "SubagentStart", "PreToolUse", "PostToolUse",
        "PostToolUseFailure", "SubagentStop", "Stop", "SessionEnd",
    }
    for event, (group,) in hooks.items():
        (entry,) = group["hooks"]
        assert entry["command"] == f'sh "${{CLAUDE_PLUGIN_ROOT}}/bin/saf-hook.sh" {event}'
        assert ("matcher" in group) == (event in RENDER.TOOL_EVENTS)
    assert hooks["SessionStart"][0]["hooks"][0]["timeout"] == 300


def test_the_plugin_renders_the_runtime_with_the_shared_base(tmp_path: Path) -> None:
    lock = tmp_path / "requirements.lock"
    lock.write_text("pyyaml==6.0.2 --hash=sha256:00\n", encoding="utf-8")
    manifest = RENDER.render(tmp_path / "plugin", lock)
    plugin = manifest.parents[1]
    assert json.loads(manifest.read_text(encoding="utf-8"))["name"] == "poesis-saf-agentic-harness"
    for path in (
        "hooks/hooks.json", "launcher.py", "bin/saf-hook.sh", "harness.py", "VERSION",
        "requirements.lock", "adapters/binding_contract.py",
        "adapters/common/saf_host_adapter/core.py", "adapters/claude-code/adapter.py",
        "adapters/claude-code/claude_code_adapter/core.py",
        "adapters/claude-code/contracts/hook-stdout.schema.json",
    ):
        assert (plugin / path).is_file(), path
    assert not list(plugin.rglob("__pycache__"))
    with pytest.raises(RENDER.RenderError):
        RENDER.render(plugin, lock)


def _payload(event: str, cwd: Path, **fields: str) -> io.BytesIO:
    body = {"session_id": SESSION, "hook_event_name": event, "cwd": str(cwd), **fields}
    return io.BytesIO(json.dumps(body).encode("utf-8"))


@pytest.fixture
def launcher_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    registry = tmp_path / "registry"
    monkeypatch.setenv("SAF_AGENTIC_REGISTRY_DIR", str(registry))
    monkeypatch.setenv("SAF_HARNESS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("SAF_HARNESS_PYTHON", "python3")
    return registry


def _launch(event: str, stdin: io.BytesIO) -> tuple[int, str]:
    out, err = io.StringIO(), io.StringIO()
    code = LAUNCHER.run([event], stdin, out, err)
    return code, out.getvalue()


def test_the_turn_framework_is_the_main_threads_agent_namespace() -> None:
    agent = {"agent_type": f"{PLUGIN}:release-train-engineer"}
    assert MODULE.turn_framework("UserPromptSubmit", agent) == PLUGIN
    assert MODULE.turn_framework("PreToolUse", agent) is None
    assert MODULE.turn_framework("UserPromptSubmit", {**agent, "agent_id": "a1"}) is None
    assert MODULE.turn_framework("UserPromptSubmit", {"agent_type": "plain"}) is None


def test_an_ungoverned_folder_passes_without_running_the_adapter(launcher_env: Path, tmp_path: Path) -> None:
    assert _launch("PreToolUse", _payload("PreToolUse", tmp_path, tool_name="Bash")) == (0, "")
    assert _launch("UserPromptSubmit", _payload("UserPromptSubmit", tmp_path, agent_type="other:x")) == (0, "")


def test_an_orchestrator_in_an_unmarked_folder_is_told_and_its_intent_recorded(
    launcher_env: Path, tmp_path: Path
) -> None:
    entry = LAUNCHER.framework_entry(launcher_env, PLUGIN)
    MODULE.write_entry(entry, str(tmp_path))
    code, out = _launch(
        "UserPromptSubmit",
        _payload("UserPromptSubmit", tmp_path, agent_type=f"{PLUGIN}:release-train-engineer"),
    )
    assert code == 0
    assert json.loads(out)["hookSpecificOutput"] == {
        "hookEventName": "UserPromptSubmit", "additionalContext": MODULE.NOT_A_WORKSPACE,
    }
    intent = launcher_env / "intents" / SESSION
    assert intent.is_file()
    assert _launch("SessionEnd", _payload("SessionEnd", tmp_path)) == (0, "")
    assert not intent.exists()


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def test_a_workspace_whose_framework_is_not_registered_denies_tool_calls(
    launcher_env: Path, tmp_path: Path
) -> None:
    workspace = tmp_path / "ws"
    (workspace / ".saf").mkdir(parents=True)
    (workspace / ".saf" / "workspace.yaml").write_text(f"framework: {PLUGIN}\nroot: portfolio\n", encoding="utf-8")
    _git(workspace, "init", "-q")
    _git(workspace, "-c", "user.name=t", "-c", "user.email=t@t", "add", ".saf")
    _git(workspace, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
    code, out = _launch("PreToolUse", _payload("PreToolUse", workspace, tool_name="Bash"))
    decision = json.loads(out)["hookSpecificOutput"]
    assert code == 0 and decision["permissionDecision"] == "deny"
    assert MODULE.NOT_REGISTERED in decision["permissionDecisionReason"]
    assert _launch("SessionStart", _payload("SessionStart", workspace)) == (0, "")


def test_an_uncommitted_marker_denies_tool_calls_with_the_remedy(launcher_env: Path, tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    (workspace / ".saf").mkdir(parents=True)
    (workspace / ".saf" / "workspace.yaml").write_text(f"framework: {PLUGIN}\nroot: portfolio\n", encoding="utf-8")
    _git(workspace, "init", "-q")
    code, out = _launch("PreToolUse", _payload("PreToolUse", workspace, tool_name="Bash"))
    assert "is not committed" in json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"]
    code, out = _launch("SessionStart", _payload("SessionStart", workspace))
    assert "is not committed" in json.loads(out)["systemMessage"]


@pytest.mark.skipif(__import__("os").name == "nt", reason="POSIX shim")
def test_the_shim_blocks_a_governed_tool_call_when_no_python_is_found(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    (workspace / ".saf").mkdir(parents=True)
    (workspace / ".saf" / "workspace.yaml").write_text("framework: x\nroot: y\n", encoding="utf-8")
    tools = tmp_path / "bin"
    tools.mkdir()
    import shutil

    for tool in ("cat", "tr", "grep", "head", "sed", "dirname", "mkdir", "printf"):
        found = shutil.which(tool)
        if found:
            (tools / tool).symlink_to(found)
    environment = {"PATH": str(tools), "HOME": str(tmp_path),
                   "SAF_AGENTIC_REGISTRY_DIR": str(tmp_path / "registry")}
    shim = ADAPTER_DIR / "plugin" / "bin" / "saf-hook.sh"
    payload = json.dumps({"session_id": SESSION, "cwd": str(workspace), "tool_name": "Bash"})
    blocked = subprocess.run(["/bin/sh", str(shim), "PreToolUse"], input=payload, text=True,
                             capture_output=True, env=environment, cwd=tmp_path)
    assert blocked.returncode == 2 and "Python >= 3.10 was not found" in blocked.stderr
    elsewhere = json.dumps({"session_id": SESSION, "cwd": str(tmp_path), "tool_name": "Bash"})
    passed = subprocess.run(["/bin/sh", str(shim), "PreToolUse"], input=elsewhere, text=True,
                            capture_output=True, env=environment, cwd=tmp_path)
    assert passed.returncode == 0


@pytest.mark.parametrize(
    ("event", "code", "stdout", "expected_code", "denied"),
    [
        ("PreToolUse", 1, b"", 0, True),
        ("PreToolUse", -9, b"", 0, True),
        ("PreToolUse", 0, b"Traceback: not json", 0, True),
        ("PreToolUse", 0, b"[1, 2]", 0, True),
        ("Stop", 1, b"", 1, False),
        ("UserPromptSubmit", -9, b"", 1, False),
        ("SubagentStop", 0, b"not json", 1, False),
    ],
)
def test_a_failed_adapter_never_lets_a_governed_call_run(
    event: str, code: int, stdout: bytes, expected_code: int, denied: bool
) -> None:
    out, err = io.StringIO(), io.StringIO()
    assert LAUNCHER.relay(event, code, stdout, b"Traceback\nModuleNotFoundError: yaml\n", out, err) == expected_code
    if denied:
        decision = json.loads(out.getvalue())["hookSpecificOutput"]
        assert decision["permissionDecision"] == "deny"
        assert "ModuleNotFoundError: yaml" in decision["permissionDecisionReason"]
    else:
        assert out.getvalue() == ""
    assert "Traceback" in err.getvalue()


def test_a_failed_adapter_warns_at_session_start() -> None:
    out = io.StringIO()
    assert LAUNCHER.relay("SessionStart", 1, b"", b"boom\n", out, io.StringIO()) == 0
    assert "boom" in json.loads(out.getvalue())["systemMessage"]


@pytest.mark.parametrize("stdout", [b"", b"  \n", b'{"hookSpecificOutput": {"hookEventName": "PreToolUse"}}\n'])
def test_a_valid_adapter_answer_is_relayed_unchanged(stdout: bytes) -> None:
    out = io.StringIO()
    assert LAUNCHER.relay("PreToolUse", 0, stdout, b"", out, io.StringIO()) == 0
    assert out.getvalue() == stdout.decode("utf-8")


@pytest.mark.parametrize(("event", "code"), [("PreToolUse", 2), ("Stop", 1), ("SessionStart", 1)])
def test_an_adapter_that_cannot_load_fails_closed_only_where_the_runtime_can_veto(
    tmp_path: Path, event: str, code: int
) -> None:
    """A broken runtime (here: `yaml` cannot be imported) exits before any hook handling."""
    shadow = tmp_path / "shadow"
    shadow.mkdir()
    (shadow / "yaml.py").write_text("raise ImportError('yaml is broken')\n", encoding="utf-8")
    import os
    import sys

    done = subprocess.run(
        [sys.executable, str(ADAPTER_DIR / "adapter.py"), "hook", "--event", event],
        input=b"{}", capture_output=True, env={**os.environ, "PYTHONPATH": str(shadow)},
    )
    assert done.returncode == code
    assert b"could not load" in done.stderr and done.stdout == b""


def test_a_pending_dispatch_that_never_started_expires(tmp_path: Path) -> None:
    """Review of #42: a stale pending dispatch must not make a later one look ambiguous."""
    from saf_host_adapter.tracker import PENDING_DISPATCH_TTL_SECONDS, SessionTracker

    now = [10**18]
    tracker = SessionTracker(tmp_path, clock=lambda: now[0])
    tracker.add_pending_dispatch(SESSION, "old", "agent-a", "x:actor")
    now[0] += (PENDING_DISPATCH_TTL_SECONDS + 1) * 1_000_000_000
    tracker.add_pending_dispatch(SESSION, "new", "agent-b", "x:actor")
    assert tracker.claim_pending_dispatch(SESSION, "x:actor") == "agent-b"
    assert not list((tmp_path / "dispatches" / SESSION).glob("*.json"))


_CLAIM_ON_GO = """
import sys, time
from pathlib import Path
from saf_host_adapter.tracker import SessionTracker
state, go, agent = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
while not go.exists():
    time.sleep(0.001)
print(SessionTracker(state).claim_pending_dispatch(sys.argv[4], "x:actor", agent))
"""


def test_concurrent_starts_never_attribute_overlapping_dispatches(tmp_path: Path) -> None:
    """Review of #42: two subagents of one actor start at once, in separate hook processes,
    while both of their dispatches are pending. Each claims a dispatch of the right
    dispatcher, and neither call is attributed (they may have started in any order)."""
    import os
    import sys

    from saf_host_adapter.tracker import SessionTracker

    environment = {**os.environ, "PYTHONPATH": str(ADAPTER_DIR.parent / "common")}
    for run in range(8):
        state, go = tmp_path / f"state-{run}", tmp_path / f"go-{run}"
        tracker = SessionTracker(state)
        tracker.add_pending_dispatch(SESSION, "toolu_a", "dispatcher", "x:actor")
        tracker.add_pending_dispatch(SESSION, "toolu_b", "dispatcher", "x:actor")
        starts = [
            subprocess.Popen(
                [sys.executable, "-c", _CLAIM_ON_GO, str(state), str(go), agent, SESSION],
                stdout=subprocess.PIPE, env=environment,
            )
            for agent in ("worker-x", "worker-y")
        ]
        go.touch()
        claimed = [start.communicate(timeout=60)[0].decode().strip() for start in starts]
        assert claimed == ["dispatcher", "dispatcher"]
        assert tracker.take_claimed_dispatch(SESSION, "toolu_a") is None
        assert tracker.take_claimed_dispatch(SESSION, "toolu_b") is None


@pytest.mark.parametrize("windows", [True, False])
def test_a_claim_retries_a_windows_sharing_violation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, windows: bool
) -> None:
    """Windows CI of #42: a concurrent start holding the pending dispatch open makes its
    deletion fail for a moment (PermissionError). The claim retries it there; elsewhere a
    PermissionError is real and raised."""
    from saf_host_adapter import tracker as tracking

    monkeypatch.setattr(tracking, "_WINDOWS", windows)
    monkeypatch.setattr(tracking, "_SHARING_PAUSE_SECONDS", 0)
    store = tracking.SessionTracker(tmp_path)
    store.add_pending_dispatch(SESSION, "toolu_a", "dispatcher", "x:actor")
    unlink, held = Path.unlink, [2]

    def unlink_while_held(path: Path, *arguments: object, **options: object) -> None:
        if path.name.endswith("-toolu_a.json") and held[0]:
            held[0] -= 1
            raise PermissionError(13, "The process cannot access the file", str(path))
        unlink(path, *arguments, **options)

    monkeypatch.setattr(Path, "unlink", unlink_while_held)
    if windows:
        assert store.claim_pending_dispatch(SESSION, "x:actor", "worker") == "dispatcher"
        assert store.take_claimed_dispatch(SESSION, "toolu_a") == "worker"
    else:
        with pytest.raises(PermissionError):
            store.claim_pending_dispatch(SESSION, "x:actor", "worker")


@pytest.mark.skipif(__import__("os").name == "nt", reason="POSIX shim")
@pytest.mark.parametrize("override", [False, True])
def test_the_shim_and_the_launcher_agree_on_the_windows_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, override: bool
) -> None:
    """Review of #36: under Git Bash the shell scripts must use the registry the Python
    launcher reads on Windows (%LOCALAPPDATA%), and SAF_AGENTIC_REGISTRY_DIR wins over both."""
    import os
    import shutil

    tools = tmp_path / "bin"
    tools.mkdir()
    for tool in ("cat", "tr", "grep", "head", "sed", "dirname", "mkdir", "printf"):
        found = shutil.which(tool)
        if found:
            (tools / tool).symlink_to(found)
    local = tmp_path / "AppData" / "Local"
    environment = {"PATH": str(tools), "HOME": str(tmp_path / "home"), "OS": "Windows_NT",
                   "LOCALAPPDATA": str(local)}
    if override:
        environment["SAF_AGENTIC_REGISTRY_DIR"] = str(tmp_path / "explicit")
    from types import SimpleNamespace

    from saf_host_adapter import launcher as core

    with monkeypatch.context() as patched:
        # The launcher's Windows branch, without making pathlib Windows-flavoured here.
        patched.setattr(core, "os", SimpleNamespace(name="nt", environ=environment))
        registry = MODULE.registry_dir(environment)
    assert registry == (tmp_path / "explicit" if override else local / "saf-agentic" / "registry")
    MODULE.write_entry(LAUNCHER.framework_entry(registry, PLUGIN), str(tmp_path))
    payload = json.dumps({"session_id": SESSION, "cwd": str(tmp_path),
                          "agent_type": f"{PLUGIN}:release-train-engineer"})
    done = subprocess.run(["/bin/sh", str(ADAPTER_DIR / "plugin" / "bin" / "saf-hook.sh"),
                           "UserPromptSubmit"], input=payload, text=True, capture_output=True,
                          env=environment, cwd=tmp_path)
    assert done.returncode == 0, done.stderr
    assert (registry / "intents" / SESSION).is_file()
    assert not (tmp_path / "home" / ".local").exists()


_CLOSING_ADAPTER = """
import json, os, sys, time
from pathlib import Path
payload = sys.stdin.buffer.read()
time.sleep(1.5)
group = os.getsid(0) if hasattr(os, "getsid") else None
Path(sys.argv[0]).with_name("closed.json").write_text(
    json.dumps({"argv": sys.argv[1:], "payload": payload.decode(), "sid": group}))
"""


def test_session_end_closes_in_a_detached_process(
    launcher_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #52: Claude Code cancels a `SessionEnd` hook past a short budget, which cut the
    closure short and left the session holding its workflow instance. The launcher answers
    at once; the closure runs in a process of its own and finishes on its own."""
    import os
    import time

    root = tmp_path / "plugin"
    adapter = root / "adapters" / "claude-code" / "adapter.py"
    adapter.parent.mkdir(parents=True)
    adapter.write_text(_CLOSING_ADAPTER, encoding="utf-8")
    monkeypatch.setattr(LAUNCHER, "PLUGIN_ROOT", root)
    monkeypatch.setenv("SAF_HARNESS_PYTHON", __import__("sys").executable)
    framework = tmp_path / "framework"
    framework.mkdir()
    LAUNCHER.write_entry(LAUNCHER.framework_entry(launcher_env, PLUGIN), str(framework))
    workspace = tmp_path / "ws"
    (workspace / ".saf").mkdir(parents=True)
    (workspace / ".saf" / "workspace.yaml").write_text(
        f"framework: {PLUGIN}\nroot: portfolio\n", encoding="utf-8")
    _git(workspace, "init", "-q")
    _git(workspace, "-c", "user.name=t", "-c", "user.email=t@t", "add", ".saf")
    _git(workspace, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")

    begun = time.monotonic()
    assert _launch("SessionEnd", _payload("SessionEnd", workspace)) == (0, "")
    assert time.monotonic() - begun < 1.5

    closed = adapter.with_name("closed.json")
    deadline = time.monotonic() + 30
    while not closed.exists():
        assert time.monotonic() < deadline, "the detached closure never ran"
        time.sleep(0.1)
    time.sleep(0.2)
    record = json.loads(closed.read_text(encoding="utf-8"))
    assert record["argv"][:3] == ["hook", "--event", "SessionEnd"]
    assert json.loads(record["payload"])["session_id"] == SESSION
    if hasattr(os, "getsid"):
        assert record["sid"] != os.getsid(0)
