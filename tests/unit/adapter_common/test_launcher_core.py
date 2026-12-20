"""The plugin launcher core every host shares (adapter spec, Plugin mode), function by function,
and the firing's end-to-end budget (issue #44), driven through both hosts' launchers."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from contract_assertions import contract_validator
from posix_shell import IS_WINDOWS, write_fake_interpreter
from saf_host_adapter import launcher as core

REPO_ROOT = Path(__file__).resolve().parents[3]
MARKER_CONTRACT = "gsmarc://saf/contracts/conf/workspace-marker/v1"
FRAMEWORK = "poesis-saf-agentic-organization"
SESSION = "1d793d07-adc6-4f25-bec3-5b03b44e949e"
HOSTS = ("github-copilot", "claude-code")


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


LAUNCHERS = {
    host: _load(f"{host.replace('-', '_')}_core_suite_launcher",
                REPO_ROOT / "adapters" / host / "plugin" / "launcher.py")
    for host in HOSTS
}
RENDERERS = {
    host: _load(f"{host.replace('-', '_')}_core_suite_renderer",
                REPO_ROOT / "adapters" / host / "render_plugin.py")
    for host in HOSTS
}


# The standard library only ---------------------------------------------------------------------


@pytest.mark.parametrize("host", HOSTS)
def test_every_launcher_loads_on_the_standard_library_alone(host: str) -> None:
    """Adapter spec: the launcher decides even when the runtime is missing. Without
    site-packages (`-S`) nothing but the standard library can be imported."""
    loader = (
        "import importlib.util, sys; "
        "spec = importlib.util.spec_from_file_location('launcher', sys.argv[1]); "
        "spec.loader.exec_module(importlib.util.module_from_spec(spec))"
    )
    done = subprocess.run(
        [sys.executable, "-I", "-S", "-c", loader,
         str(REPO_ROOT / "adapters" / host / "plugin" / "launcher.py")],
        capture_output=True, text=True, timeout=60,
    )
    assert done.returncode == 0, done.stderr


# Registry and marker -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "framework: poesis-saf\nroot: portfolio\n",
        "---\n# a comment\nframework: 'poesis-saf'  # trailing\nroot: \"portfolio\"\n",
    ],
)
def test_a_valid_marker_parses_as_the_contract_reads_it(text: str) -> None:
    parsed = core.parse_marker(text)

    assert parsed == {"framework": "poesis-saf", "root": "portfolio"}
    assert not contract_validator().validate_instance(MARKER_CONTRACT, parsed)


@pytest.mark.parametrize(
    ("text", "instance"),
    [
        ("framework: poesis-saf\n", {"framework": "poesis-saf"}),
        ("framework: Poesis\nroot: portfolio\n", {"framework": "Poesis", "root": "portfolio"}),
        (
            "framework: a\nroot: b\nextra: c\n",
            {"framework": "a", "root": "b", "extra": "c"},
        ),
    ],
    ids=["missing-root", "not-a-slug", "extra-property"],
)
def test_an_off_contract_marker_is_refused_like_the_contract_refuses_it(
    text: str, instance: dict
) -> None:
    with pytest.raises(ValueError):
        core.parse_marker(text)
    assert contract_validator().validate_instance(MARKER_CONTRACT, instance)


@pytest.mark.parametrize(
    "repositories",
    [
        "codeRepositories:\n  - slug: frontend\n    path: ../frontend\n    governed: false\n"
        "    writers: [frontend-developer]\n",
        "codeRepositories:\n- slug: frontend\n  path: ../frontend\n  governed: false\n"
        "  writers:\n  - frontend-developer\n",
    ],
    ids=["indented-sequence", "flush-sequence"],
)
def test_attached_code_repositories_are_left_to_the_core(repositories: str) -> None:
    """The launcher reads the two slugs only; the core validates `codeRepositories`."""
    import yaml

    text = f"framework: poesis-saf\n{repositories}root: portfolio\n"

    assert core.parse_marker(text) == {"framework": "poesis-saf", "root": "portfolio"}
    assert not contract_validator().validate_instance(MARKER_CONTRACT, yaml.safe_load(text))


def test_a_line_outside_the_code_repositories_block_is_read_as_before() -> None:
    with pytest.raises(ValueError, match="unknown properties: extra"):
        core.parse_marker("framework: poesis-saf\n  extra: x\nroot: portfolio\n")
    with pytest.raises(ValueError, match="line 4"):
        core.parse_marker("framework: a\nroot: b\nextra:\n  - c\n")
    assert core.parse_marker("  framework: a\n  root: b\n") == {"framework": "a", "root": "b"}


def test_the_block_ends_at_the_next_key_of_its_indentation() -> None:
    """A key after the block is read, even in a marker indented as a whole."""
    text = "  framework: a\n  codeRepositories:\n    - slug: x\n      path: ../x\n  root: b\n"

    assert core.parse_marker(text) == {"framework": "a", "root": "b"}


def test_a_duplicated_or_malformed_line_is_refused() -> None:
    with pytest.raises(ValueError, match="twice"):
        core.parse_marker("framework: a\nframework: b\nroot: c\n")
    with pytest.raises(ValueError, match="key: value"):
        core.parse_marker("framework a\n")


def test_the_registry_folder_follows_the_override_then_the_platform() -> None:
    assert core.registry_dir({"SAF_AGENTIC_REGISTRY_DIR": "/r"}) == Path("/r")
    if os.name != "nt":
        assert core.registry_dir({"XDG_STATE_HOME": "/x"}) == Path("/x/saf-agentic/registry")
    else:
        assert core.registry_dir({"LOCALAPPDATA": "C:\\L"}) == Path(
            "C:\\L\\saf-agentic\\registry"
        )


def test_registry_entries_are_one_line_and_written_by_rename(tmp_path: Path) -> None:
    entry = tmp_path / "harness" / "latest"
    core.write_entry(entry, "1.2.3")

    assert entry.read_text(encoding="utf-8") == "1.2.3\n"
    assert core.read_entry(entry) == "1.2.3"
    assert [path.name for path in entry.parent.iterdir()] == ["latest"]
    assert core.read_entry(tmp_path / "absent") is None


@pytest.mark.parametrize("absent", ["", 7, None])
def test_an_absent_host_session_id_names_no_registry_entry(absent: object) -> None:
    assert core.safe_id(absent) is None


@pytest.mark.parametrize(
    ("raw", "named"),
    [("../x", "---x"), ("A/b\\C", "a-b-c"), (".hidden", "-hidden"),
     ("1D793D07-ADC6", "1d793d07-adc6")],
)
def test_a_host_session_id_is_named_as_the_adapter_names_its_records(
    raw: str, named: str
) -> None:
    """The launcher, the shims and the adapter's tracker key one host session alike."""
    from saf_host_adapter.payload import sanitize_identifier

    assert core.safe_id(raw) == named == sanitize_identifier(raw)


@pytest.mark.parametrize("host", HOSTS)
def test_each_host_reads_the_timeout_its_rendered_hooks_register(
    host: str, tmp_path: Path, budget_environment: None
) -> None:
    """The budget is the timeout the host enforces: the rendered shim entry's, so 300 s at
    the session start (provisioning) whatever `hooks.yaml` gives the adapter."""
    launcher = LAUNCHERS[host].LAUNCHER
    root = tmp_path / "plugin"
    RENDERERS[host].render(root, _lock(tmp_path))
    rendered = type(launcher)(root)

    assert rendered.registered_timeout(launcher.gating_event) == 120.0
    assert rendered.registered_timeout(launcher.session_start) == 300.0
    assert rendered.registered_timeout("NoSuchEvent") is None
    assert type(launcher)(tmp_path / "nowhere").registered_timeout(launcher.gating_event) is None


@pytest.mark.parametrize("host", HOSTS)
def test_the_launcher_never_cuts_the_adapter_before_its_own_deadline(
    host: str, tmp_path: Path, budget_environment: None
) -> None:
    """Self review of #51: the launcher reads the rendered hooks, the adapter its
    `hooks.yaml`. Every rendered timeout must be at least the registered one, so the launcher's
    cutoff always comes after the adapter's deadline and the adapter denies first."""
    import yaml

    launcher = LAUNCHERS[host].LAUNCHER
    root = tmp_path / "plugin"
    RENDERERS[host].render(root, _lock(tmp_path))
    rendered = type(launcher)(root)
    registered = yaml.safe_load(
        (REPO_ROOT / "adapters" / host / "hooks.yaml").read_text(encoding="utf-8")
    )["hooks"]

    for event, settings in registered.items():
        timeout = rendered.registered_timeout(event)
        assert timeout is not None and timeout >= settings["timeoutSec"], event


# Provisioning ----------------------------------------------------------------------------------


class TestProvisioning:
    """Adapter spec, Python provisioning, for every host's plugin data folder."""

    @pytest.fixture(params=HOSTS)
    def launcher(self, request: pytest.FixtureRequest, tmp_path: Path,
                 monkeypatch: pytest.MonkeyPatch) -> core.Launcher:
        root = tmp_path / "plugin"
        root.mkdir()
        (root / "VERSION").write_text("1.2.3\n", encoding="utf-8")
        (root / "requirements.lock").write_text("lock-1\n", encoding="utf-8")
        built = type(LAUNCHERS[request.param].LAUNCHER)(root)
        monkeypatch.setenv(built.data_variable, str(tmp_path / "data"))
        monkeypatch.delenv("SAF_HARNESS_PYTHON", raising=False)
        return built

    def test_the_environment_is_keyed_by_version_lock_abi_and_platform(
        self, launcher: core.Launcher, tmp_path: Path
    ) -> None:
        first = launcher.environment_key()
        (launcher.root / "requirements.lock").write_text("lock-2\n", encoding="utf-8")

        assert first.startswith("1.2.3-") and first != launcher.environment_key()
        assert f"{sys.version_info[0]}{sys.version_info[1]}" in first
        assert launcher.environment_dir().is_relative_to(tmp_path / "data" / "venv")

    def test_the_ready_stamp_is_written_last_and_reused(
        self, launcher: core.Launcher, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        built: list[Path] = []

        def build(venv: Path, budget: core.Budget | None = None) -> None:
            assert not (venv / core.READY_STAMP).exists()
            built.append(venv)
            venv.mkdir(parents=True)

        monkeypatch.setattr(launcher, "build_environment", build)

        first = launcher.provision()
        second = launcher.provision()

        assert len(built) == 1 and first == second
        assert (built[0] / core.READY_STAMP).read_text(encoding="utf-8") == "1.2.3\n"
        assert launcher.runtime_python() == first

    def test_until_ready_the_runtime_is_unavailable_with_the_remedy(
        self, launcher: core.Launcher
    ) -> None:
        with pytest.raises(core.Unavailable, match="not provisioned yet") as refused:
            launcher.runtime_python()
        assert f"see the {launcher.session_start} warning" in str(refused.value)

    def test_a_failed_provisioning_is_recorded_and_named(
        self, launcher: core.Launcher, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def build(venv: Path, budget: core.Budget | None = None) -> None:
            raise core.Unavailable("no network")

        monkeypatch.setattr(launcher, "build_environment", build)

        with pytest.raises(core.Unavailable):
            launcher.provision()
        with pytest.raises(core.Unavailable, match="could not be provisioned: no network"):
            launcher.runtime_python()

    def test_an_environment_without_its_stamp_is_rebuilt(
        self, launcher: core.Launcher, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        venv = launcher.environment_dir()
        (venv / "half-built").mkdir(parents=True)
        monkeypatch.setattr(
            launcher, "installer_steps", lambda venv, lock: [[sys.executable, "-c", "pass"]]
        )
        monkeypatch.setattr(launcher, "check_imports", lambda python, budget=None: None)

        launcher.provision()

        assert not (venv / "half-built").exists()
        assert (venv / core.READY_STAMP).is_file()

    def test_the_installers_require_hashes_and_binaries(
        self, launcher: core.Launcher, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        lock = launcher.root / "requirements.lock"
        for uv in ("/bin/uv", None):
            monkeypatch.setattr(core.shutil, "which", lambda name, uv=uv: uv)
            install = launcher.installer_steps(tmp_path / "venv", lock)[-1]
            assert "--require-hashes" in install and str(lock) in install
            assert "--only-binary=:all:" in install or (
                "--only-binary" in install and ":all:" in install
            )

    def test_an_installer_failure_names_the_mirror_remedy(
        self, launcher: core.Launcher, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(
            launcher,
            "installer_steps",
            lambda venv, lock: [[sys.executable, "-c", "import sys; sys.exit('offline')"]],
        )

        with pytest.raises(core.Unavailable, match="PIP_INDEX_URL / UV_INDEX_URL"):
            launcher.build_environment(tmp_path / "venv")

    def test_saf_harness_python_skips_provisioning(
        self, launcher: core.Launcher, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SAF_HARNESS_PYTHON", sys.executable)
        monkeypatch.setattr(
            launcher, "build_environment", lambda venv, budget=None: pytest.fail("built")
        )
        monkeypatch.setattr(launcher, "check_imports", lambda python, budget=None: None)

        assert launcher.provision() == Path(sys.executable)
        assert launcher.runtime_python() == Path(sys.executable)


    def test_a_slow_install_ends_within_the_budget_with_the_remedy(
        self, launcher: core.Launcher, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Copilot review of #51: the session start's budget bounds provisioning too, so a slow
        install is the session start warning, not the host's timeout."""
        monkeypatch.setattr(
            launcher, "installer_steps",
            lambda venv, lock: [[sys.executable, "-c", "import time; time.sleep(60)"]],
        )
        begun = time.monotonic()

        with pytest.raises(core.Unavailable, match="did not finish within") as late:
            launcher.provision(core.Budget(time.time(), 5.0))

        assert time.monotonic() - begun < 5.0
        assert "start a new session to retry" in str(late.value)
        assert not (launcher.environment_dir() / core.READY_STAMP).exists()
        with pytest.raises(core.Unavailable, match="could not be provisioned: installing"):
            launcher.runtime_python()

    def test_waiting_for_another_sessions_build_ends_within_the_budget(
        self, launcher: core.Launcher
    ) -> None:
        venv = launcher.environment_dir()
        begun = time.monotonic()

        with core.ExclusiveLock(venv.with_name(venv.name + ".lock")):
            with pytest.raises(core.Unavailable, match="another session holds"):
                launcher.provision(core.Budget(time.time(), 5.0))

        assert time.monotonic() - begun < 5.0
        assert not venv.with_name(venv.name + ".failed").exists()


# The firing's budget (issue #44) -------------------------------------------------------------


def test_a_budget_counts_from_the_firings_start_and_keeps_a_reply_margin() -> None:
    budget = core.Budget(time.time() - 100.0, 120.0)

    left = budget.left()
    assert left is not None and 13.0 < left <= 14.0  # 120 - 100 - 6 (5 %, at least 2 s)
    assert budget.left(5.0) == 5.0
    with pytest.raises(core.OutOfTime, match="ran out of its 120 s budget"):
        core.Budget(time.time() - 119.0, 120.0).left()
    assert budget.grace == 3.0


def test_an_unknown_timeout_bounds_nothing_but_the_cap() -> None:
    budget = core.Budget(time.time() - 1000.0, None)

    assert budget.left() is None and budget.left(20.0) == 20.0


@pytest.mark.skipif(IS_WINDOWS, reason="a stand-in git is a POSIX shell script")
def test_a_stalled_git_is_unavailable_within_the_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_fake_interpreter(tmp_path / "git", "sleep 30")
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    started = time.monotonic()

    with pytest.raises(core.Unavailable, match="ran out of its 4 s budget"):
        core.require_git(core.Budget(time.time(), 4.0))

    assert time.monotonic() - started < 4.0


def _lock(tmp_path: Path) -> Path:
    lock = tmp_path / "requirements.lock"
    lock.write_text("# offline suite: the runtime is SAF_HARNESS_PYTHON\n", encoding="utf-8")
    return lock


def _git(folder: Path, *arguments: str) -> None:
    subprocess.run(["git", *arguments], cwd=folder, check=True, capture_output=True)


_STUB_ADAPTER = """
import json, sys, time
from pathlib import Path
Path(sys.argv[0]).with_name("argv.json").write_text(json.dumps(sys.argv[1:]))
sys.stdin.buffer.read()
time.sleep(float(Path(sys.argv[0]).with_name("sleep").read_text()))
"""


class _Plugin:
    """A rendered plugin whose hooks register `timeout` seconds and whose adapter is a stub
    that records its command line and sleeps; a committed SAF workspace; a registry."""

    def __init__(self, host: str, tmp_path: Path, timeout: int) -> None:
        self.host = host
        self.root = tmp_path / "plugin"
        RENDERERS[host].render(self.root, _lock(tmp_path))
        hooks_file = self.root / LAUNCHERS[host].LAUNCHER.hooks_file
        hooks_file.write_text(
            json.dumps(_with_timeouts(json.loads(hooks_file.read_text("utf-8")), timeout)),
            encoding="utf-8",
        )
        self.adapter_dir = self.root / "adapters" / host
        (self.adapter_dir / "adapter.py").write_text(_STUB_ADAPTER, encoding="utf-8")
        self.sleep(0)
        self.launcher = type(LAUNCHERS[host].LAUNCHER)(self.root)
        self.registry = tmp_path / "registry"
        framework = tmp_path / "framework"
        framework.mkdir()
        core.write_entry(self.launcher.framework_entry(self.registry, FRAMEWORK), str(framework))
        self.workspace = tmp_path / "workspace"
        (self.workspace / ".saf").mkdir(parents=True)
        (self.workspace / ".saf" / "workspace.yaml").write_text(
            f"framework: {FRAMEWORK}\nroot: report\n", encoding="utf-8"
        )
        _git(self.workspace, "init", "-q")
        _git(self.workspace, "-c", "user.name=t", "-c", "user.email=t@t", "add", ".saf")
        _git(self.workspace, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
             "-m", "marker")

    def sleep(self, seconds: float) -> None:
        (self.adapter_dir / "sleep").write_text(str(seconds), encoding="utf-8")

    @property
    def adapter_argv(self) -> list[str]:
        return json.loads((self.adapter_dir / "argv.json").read_text(encoding="utf-8"))

    def fire(self, event: str, started: float | None = None,
             folder: Path | None = None) -> tuple[int, str, str, float]:
        folder = folder or self.workspace
        if self.host == "github-copilot":
            payload = {"sessionId": SESSION, "cwd": str(folder),
                       "toolCalls": [{"id": "c", "name": "bash", "args": {"command": "x"}}]}
        else:
            payload = {"session_id": SESSION, "cwd": str(folder),
                       "tool_name": "Bash", "tool_input": {"command": "x"}}
        out, err = io.StringIO(), io.StringIO()
        begun = time.monotonic()
        code = self.launcher.run(
            [event], io.BytesIO(json.dumps(payload).encode("utf-8")), out, err, started
        )
        return code, out.getvalue(), err.getvalue(), time.monotonic() - begun


def _with_timeouts(value: Any, timeout: int) -> Any:
    if isinstance(value, dict):
        return {key: timeout if key in ("timeoutSec", "timeout") else _with_timeouts(item, timeout)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_with_timeouts(item, timeout) for item in value]
    return value


@pytest.fixture
def budget_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SAF_AGENTIC_REGISTRY_DIR", str(tmp_path / "registry"))
    monkeypatch.setenv("SAF_HARNESS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("SAF_HARNESS_PYTHON", sys.executable)
    for host in HOSTS:
        monkeypatch.delenv(LAUNCHERS[host].LAUNCHER.root_variable, raising=False)


def _deny_reason(host: str, out: str) -> str:
    decision = json.loads(out)
    if host == "claude-code":
        decision = decision["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny"
    return decision["permissionDecisionReason"]


@pytest.mark.parametrize("host", HOSTS)
def test_the_adapter_is_told_when_the_firing_started(
    host: str, tmp_path: Path, budget_environment: None
) -> None:
    plugin = _Plugin(host, tmp_path, 120)
    started = time.time() - 7.25

    code, _, _, _ = plugin.fire(plugin.launcher.gating_event, started)

    assert code == 0
    argv = plugin.adapter_argv
    assert float(argv[argv.index("--started-at") + 1]) == pytest.approx(started, abs=1e-5)


_SESSION_END = {"github-copilot": "sessionEnd", "claude-code": "SessionEnd"}


@pytest.mark.parametrize("host", HOSTS)
def test_only_a_detached_event_answers_before_its_closure_ends(
    host: str, tmp_path: Path, budget_environment: None
) -> None:
    """Issue #52: Claude Code cancels `SessionEnd` before the closure ends, so its launcher
    answers at once and the closure finishes on its own, logging to `session-end.log`. No such
    cancellation was observed on Copilot: its closure stays inline, inside the budget."""
    plugin = _Plugin(host, tmp_path, 30)
    plugin.sleep(2)
    event = _SESSION_END[host]
    detached = event in plugin.launcher.detached_events
    assert detached == (host == "claude-code")

    code, out, _, elapsed = plugin.fire(event)

    assert (code, out) == (0, "")
    assert (elapsed < 1.5) == detached
    deadline = time.monotonic() + 30
    while not (plugin.adapter_dir / "argv.json").exists():
        assert time.monotonic() < deadline, "the closure never ran"
        time.sleep(0.1)
    assert plugin.adapter_argv[:3] == ["hook", "--event", event]
    log = tmp_path / "state" / host / "session-end.log"
    assert log.is_file() == detached


@pytest.mark.parametrize("host", HOSTS)
def test_an_adapter_outliving_the_budget_is_stopped_and_the_call_denied(
    host: str, tmp_path: Path, budget_environment: None
) -> None:
    """Issue #44: the host fails a timed-out gating hook OPEN; the launcher answers first."""
    plugin = _Plugin(host, tmp_path, 5)
    plugin.sleep(60)

    code, out, _, elapsed = plugin.fire(plugin.launcher.gating_event)

    assert code == 0 and elapsed < 5.0
    assert "ran out of its 5 s budget" in _deny_reason(host, out)


@pytest.mark.parametrize("host", HOSTS)
def test_an_adapter_outliving_the_budget_elsewhere_fails_with_the_hosts_exit(
    host: str, tmp_path: Path, budget_environment: None
) -> None:
    plugin = _Plugin(host, tmp_path, 5)
    plugin.sleep(60)
    event = "postToolUse" if host == "github-copilot" else "PostToolUse"

    code, out, err, elapsed = plugin.fire(event)

    assert (code, out) == (plugin.launcher.failure_exit(event), "") and elapsed < 5.0
    assert code == (2 if host == "github-copilot" else 1)
    assert "ran out of its 5 s budget" in err


@pytest.mark.parametrize("host", HOSTS)
def test_a_firing_already_out_of_time_is_denied_without_running_the_adapter(
    host: str, tmp_path: Path, budget_environment: None
) -> None:
    """The time spent before the launcher ran (the shim, a routing launcher) is spent."""
    plugin = _Plugin(host, tmp_path, 120)

    code, out, _, _ = plugin.fire(plugin.launcher.gating_event, time.time() - 119.0)

    assert code == 0 and "ran out of its 120 s budget" in _deny_reason(host, out)
    assert not (plugin.adapter_dir / "argv.json").exists()


@pytest.mark.parametrize("host", HOSTS)
def test_a_governed_firing_out_of_time_elsewhere_fails_with_the_hosts_exit(
    host: str, tmp_path: Path, budget_environment: None
) -> None:
    """Copilot review of #51: a post-tool firing (H5, H6) the adapter never ran for lack of
    time is a failure with its reason, never a silent pass."""
    plugin = _Plugin(host, tmp_path, 120)
    event = "postToolUse" if host == "github-copilot" else "PostToolUse"

    code, out, err, _ = plugin.fire(event, time.time() - 119.0)

    assert (code, out) == (plugin.launcher.failure_exit(event), "")
    assert "ran out of its 120 s budget" in err
    assert not (plugin.adapter_dir / "argv.json").exists()


@pytest.mark.parametrize("host", HOSTS)
def test_a_slow_provisioning_is_the_session_start_warning_within_the_budget(
    host: str, tmp_path: Path, budget_environment: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin = _Plugin(host, tmp_path, 5)
    monkeypatch.delenv("SAF_HARNESS_PYTHON")
    monkeypatch.setenv(plugin.launcher.data_variable, str(tmp_path / "data"))
    monkeypatch.setattr(
        plugin.launcher, "installer_steps",
        lambda venv, lock: [[sys.executable, "-c", "import time; time.sleep(60)"]],
    )

    code, out, err, elapsed = plugin.fire(plugin.launcher.session_start)

    assert elapsed < 5.0
    if host == "github-copilot":
        assert code == 1 and "did not finish within" in err
    else:
        assert code == 0 and "did not finish within" in json.loads(out)["systemMessage"]


_HARNESS_RUNNING_ADAPTER = """
import sys
from pathlib import Path
here = Path(sys.argv[0]).parent
sys.path.insert(0, str(here.parent / "common"))
from saf_host_adapter.processes import run_tree, unwind_on_sigterm
unwind_on_sigterm()
sys.stdin.buffer.read()
harness = (
    "import pathlib, sys, time; time.sleep(4); "
    "pathlib.Path(sys.argv[1]).write_text('the harness outlived the denial')"
)
run_tree([sys.executable, "-c", harness, str(here / "outlived")])
"""


@pytest.mark.parametrize("host", HOSTS)
def test_an_adapter_out_of_time_is_stopped_with_its_harness_command(
    host: str, tmp_path: Path, budget_environment: None
) -> None:
    """Copilot review of #51: the adapter runs each harness command in a process group of its
    own, so killing the adapter alone would let a commit or revert land after the denial.
    The adapter is asked to stop first and stops the command's tree; Windows stops the tree
    by parentage."""
    plugin = _Plugin(host, tmp_path, 5)
    (plugin.adapter_dir / "adapter.py").write_text(_HARNESS_RUNNING_ADAPTER, encoding="utf-8")

    code, out, _, elapsed = plugin.fire(plugin.launcher.gating_event)

    assert code == 0 and elapsed < 5.0
    assert "ran out of its 5 s budget" in _deny_reason(host, out)
    time.sleep(max(0.0, 6.0 - elapsed))
    assert not (plugin.adapter_dir / "outlived").exists()


@pytest.mark.skipif(IS_WINDOWS, reason="POSIX process groups")
@pytest.mark.parametrize("host", HOSTS)
def test_the_adapter_stays_in_the_launchers_process_group(
    host: str, tmp_path: Path, budget_environment: None
) -> None:
    """Self review of #51: a host cancelling the hook's process group (an interrupt, its own
    timeout) must still reach the adapter."""
    plugin = _Plugin(host, tmp_path, 120)
    (plugin.adapter_dir / "adapter.py").write_text(
        "import os, sys\nfrom pathlib import Path\nsys.stdin.buffer.read()\n"
        "Path(sys.argv[0]).with_name('group').write_text(str(os.getpgrp()))\n",
        encoding="utf-8",
    )

    assert plugin.fire(plugin.launcher.gating_event)[0] == 0

    assert int((plugin.adapter_dir / "group").read_text(encoding="utf-8")) == os.getpgrp()


_HUNG_LAUNCHER = "import sys, time\nsys.stdin.buffer.read()\ntime.sleep(60)\n"


@pytest.mark.parametrize("marked", [True, False], ids=["workspace", "unmarked-folder"])
def test_a_hung_routed_version_is_denied_only_where_the_session_may_be_governed(
    tmp_path: Path, budget_environment: None, marked: bool
) -> None:
    """Self review of #51: routing comes before the workspace is resolved; a routed launcher
    out of time fails closed in a workspace, and passes in an ungoverned folder."""
    plugin = _Plugin("github-copilot", tmp_path, 5)
    other = tmp_path / "other-version"
    other.mkdir()
    (other / "launcher.py").write_text(_HUNG_LAUNCHER, encoding="utf-8")
    core.write_entry(plugin.registry / "harness" / "9.9.9" / "root", str(other))
    core.write_entry(plugin.registry / "sessions" / SESSION, "9.9.9")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    code, out, _, elapsed = plugin.fire(
        "preToolUse", folder=plugin.workspace if marked else elsewhere
    )

    assert elapsed < 5.0
    if marked:
        assert code == 0 and "ran out of its 5 s budget" in _deny_reason("github-copilot", out)
    else:
        assert (code, out) == (0, "")


@pytest.mark.skipif(IS_WINDOWS, reason="a stand-in git is a POSIX shell script")
@pytest.mark.parametrize("host", HOSTS)
def test_a_slow_git_and_a_slow_adapter_together_still_answer_before_the_timeout(
    host: str, tmp_path: Path, budget_environment: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reproduction of issue #44, scaled down: every Git call is slow (four of them, 2 s
    in all), then the adapter stalls; the gating call is still denied inside the registered
    timeout."""
    plugin = _Plugin(host, tmp_path, 6)
    plugin.sleep(60)
    slow = tmp_path / "slow-git"
    slow.mkdir()
    write_fake_interpreter(slow / "git", ["sleep 0.5", f'exec "{shutil.which("git")}" "$@"'])
    monkeypatch.setenv("PATH", f"{slow}{os.pathsep}{os.environ['PATH']}")

    code, out, _, elapsed = plugin.fire(plugin.launcher.gating_event)

    assert code == 0 and elapsed < 6.0
    assert "ran out of its 6 s budget" in _deny_reason(host, out)
