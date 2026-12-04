"""The Claude Code harness plugin bootstraps from its lock (adapter spec claude-code, Plugin
mode; Python provisioning as on Copilot).

Run by the CI plugin job on every OS × Python of the matrix, over a Claude Code plugin rendered
with the real, hash-locked `requirements.lock`:

    SAF_PLUGIN_BOOTSTRAP_ROOT=<rendered Claude Code plugin> \\
        pytest tests/functional/plugin/test_claude_code_plugin_bootstrap.py

It needs the network (or a mirror), so it is skipped unless that variable names a rendered
Claude Code plugin. No `SAF_HARNESS_PYTHON`: `SessionStart` provisions the keyed environment
in `CLAUDE_PLUGIN_DATA`, and a governed conversation then runs end to end on it. Every hook
runs its rendered `hooks/hooks.json` command string through bash, as Claude Code does (Git
Bash on Windows).
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import pytest

from posix_shell import child_environment, find_git_bash
from real_harness_rig import ORCHESTRATOR, WORKFLOW, build_real_harness

BOOTSTRAP_ROOT = os.environ.get("SAF_PLUGIN_BOOTSTRAP_ROOT")
FRAMEWORK = "poesis-saf-agentic-organization"
SESSION = "cc5264f0-0ee1-4fcf-ab92-310faa224d3c"

pytestmark = pytest.mark.skipif(
    not BOOTSTRAP_ROOT
    or not (Path(BOOTSTRAP_ROOT) / ".claude-plugin" / "plugin.json").is_file(),
    reason="set SAF_PLUGIN_BOOTSTRAP_ROOT to a rendered Claude Code plugin",
)


@dataclass
class ClaudeRig:
    plugin: Path
    data: Path
    workspace: Path
    environment: dict[str, str]

    @property
    def version(self) -> str:
        return (self.plugin / "VERSION").read_text(encoding="utf-8").strip()

    def hook(self, event: str, **fields: Any) -> tuple[int, Mapping[str, Any] | None, str]:
        """Run the RENDERED hook entry of `event` through bash, the payload on stdin."""
        hooks = json.loads((self.plugin / "hooks" / "hooks.json").read_text("utf-8"))["hooks"]
        (group,) = hooks[event]
        (entry,) = group["hooks"]
        bash = find_git_bash()
        if bash is None:
            pytest.skip("bash is required to run Claude Code's hook command strings")
        payload = {"session_id": SESSION, "hook_event_name": event,
                   "cwd": str(self.workspace), **fields}
        done = subprocess.run(
            [bash, "-c", entry["command"]], input=json.dumps(payload).encode("utf-8"),
            capture_output=True, env=child_environment(self.environment), cwd=self.workspace,
            timeout=entry["timeout"],
        )
        stdout = done.stdout.decode("utf-8", "replace")
        decision = json.loads(stdout) if stdout.strip() else None
        return done.returncode, decision, done.stderr.decode("utf-8", "replace")


@pytest.fixture
def bootstrap(tmp_path: Path) -> ClaudeRig:
    plugin = Path(str(BOOTSTRAP_ROOT)).resolve()
    real = build_real_harness(tmp_path / "framework-rig", "claude-code")
    registry = tmp_path / "registry"
    entry = registry / "hosts" / "claude-code" / "frameworks" / FRAMEWORK / "root"
    entry.parent.mkdir(parents=True)
    entry.write_text(f"{real.framework_dir}\n", encoding="utf-8")
    environment = {
        key: value for key, value in os.environ.items()
        if key not in ("SAF_HARNESS_PYTHON", "VIRTUAL_ENV", "PYTHONPATH")
        and not key.startswith("FRAMEWORK_")
    }
    environment.update(
        HOME=str(tmp_path / "home"),
        USERPROFILE=str(tmp_path / "home"),
        XDG_STATE_HOME=str(tmp_path / "xdg"),
        LOCALAPPDATA=str(tmp_path / "localappdata"),
        CLAUDE_PLUGIN_ROOT=str(plugin),
        CLAUDE_PLUGIN_DATA=str(tmp_path / "data"),
        SAF_AGENTIC_REGISTRY_DIR=str(registry),
    )
    workspace = real.workspace_dir.resolve()
    marker = workspace / ".saf" / "workspace.yaml"
    marker.parent.mkdir()
    marker.write_text(f"framework: {FRAMEWORK}\nroot: report\n", encoding="utf-8")
    subprocess.run(["git", "add", ".saf"], cwd=workspace, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-q", "-m", "marker"], cwd=workspace, check=True,
                   capture_output=True)
    return ClaudeRig(plugin, tmp_path / "data", workspace, environment)


def test_session_start_provisions_from_the_lock_and_a_governed_conversation_runs(
    bootstrap: ClaudeRig,
) -> None:
    rig = bootstrap
    code, announce, stderr = rig.hook("SessionStart", source="startup")
    assert code == 0, stderr
    assert announce is not None, stderr
    assert "SAFe agentic harness" in announce["hookSpecificOutput"]["additionalContext"]
    stamps = list((rig.data / "venv").glob(f"{rig.version}-*/.ready"))
    assert len(stamps) == 1

    orchestrator = f"{FRAMEWORK}:{ORCHESTRATOR}"
    code, opened, stderr = rig.hook("UserPromptSubmit", prompt_id="p-1", prompt="go",
                                    agent_type=orchestrator)
    assert code == 0, stderr
    assert "SAFe agentic harness" in opened["hookSpecificOutput"]["additionalContext"]

    command = f"python {rig.plugin / 'harness.py'} resolve-step --workflow-slug {WORKFLOW}"
    code, resolved, stderr = rig.hook(
        "PreToolUse", agent_type=orchestrator, tool_name="Bash", tool_use_id="toolu_r",
        tool_input={"command": command, "description": "resolve"},
    )
    assert code == 0, stderr
    reason = resolved["hookSpecificOutput"]["permissionDecisionReason"]
    assert reason.startswith("SAFe agentic harness RESULT (resolve-step)"), reason
    assert json.loads(reason.split("\n\n", 1)[1])["outcome"]["status"] == "step-resolution"

    code, _, stderr = rig.hook("SessionStart", source="resume")
    assert code == 0, stderr
    assert list((rig.data / "venv").glob(f"{rig.version}-*/.ready")) == stamps
