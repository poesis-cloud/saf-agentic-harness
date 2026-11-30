"""The Copilot plugin launcher's own decisions (adapter spec, Plugin mode), over the shared
launcher core (`tests/unit/adapter_common/test_launcher_core.py`)."""

from __future__ import annotations

import io
import json
import time

import pytest

from cli_rig import ADAPTER_DIR

import importlib.util
import sys

_SPEC = importlib.util.spec_from_file_location(
    "github_copilot_plugin_launcher", ADAPTER_DIR / "plugin" / "launcher.py"
)
assert _SPEC is not None and _SPEC.loader is not None
MODULE = importlib.util.module_from_spec(_SPEC)
sys.modules["github_copilot_plugin_launcher"] = MODULE
_SPEC.loader.exec_module(MODULE)
LAUNCHER = MODULE.LAUNCHER


@pytest.mark.parametrize(
    ("payload", "local"),
    [
        ({"sessionId": "s", "toolName": "bash", "toolArgs": {}}, False),
        ({"sessionId": "s", "toolCalls": []}, False),
        ({"session_id": "s", "tool_name": "Bash", "tool_input": {}}, True),
        ({"hookEventName": "PreToolUse"}, True),
        ({"hook_event_name": "PreToolUse"}, True),
    ],
)
def test_the_local_runtime_is_told_apart_by_its_payload_family(
    payload: dict, local: bool
) -> None:
    """Adapter spec, host fact 10."""
    assert MODULE.is_local_runtime(payload) is local


def test_the_deny_is_the_adapters_structured_shape() -> None:
    out = io.StringIO()
    assert LAUNCHER.deny("Git >= 2.38 required (found 2.30.0)", out) == 0
    assert json.loads(out.getvalue()) == {
        "permissionDecision": "deny",
        "permissionDecisionReason": "SAFe agentic harness: Git >= 2.38 required (found 2.30.0)",
    }


def test_a_session_start_warning_is_a_non_zero_exit_on_stderr() -> None:
    out, err = io.StringIO(), io.StringIO()
    assert LAUNCHER.warn("no Git", out, err) == 1
    assert (out.getvalue(), err.getvalue()) == ("", "[saf-agentic-harness] no Git\n")


@pytest.mark.parametrize("event", ["preToolUse", "sessionStart", "agentStop", ""])
def test_every_launcher_failure_exits_2(event: str) -> None:
    """The runtime denies `preToolUse` on any non-zero exit and warns elsewhere."""
    assert LAUNCHER.failure_exit(event) == 2


def test_the_command_line_names_the_event_and_the_scoped_options() -> None:
    assert LAUNCHER.parse_arguments(
        ["userPromptSubmitted", "--framework", "fw", "--agent", "orchestrator"]
    ) == ("userPromptSubmitted", {"framework": "fw", "agent": "orchestrator"})
    for refused in ([], ["preToolUse", "--other", "x"], ["preToolUse", "--agent"]):
        with pytest.raises(ValueError):
            LAUNCHER.parse_arguments(refused)


def test_a_routed_firing_keeps_the_start_its_router_passed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue #44: the version a session was routed to spends what the router already spent."""
    now = time.time()
    monkeypatch.setenv("SAF_HOOK_STARTED_AT", f"{now - 30:.6f}")

    monkeypatch.delenv("SAF_HARNESS_ROUTED", raising=False)
    assert LAUNCHER.firing_started(now) == now
    monkeypatch.setenv("SAF_HARNESS_ROUTED", "1")
    assert LAUNCHER.firing_started(now) == pytest.approx(now - 30, abs=1e-5)
    for unusable in ("", "soon", "nan", "inf", f"{now + 3600:.6f}"):
        monkeypatch.setenv("SAF_HOOK_STARTED_AT", unusable)
        assert LAUNCHER.firing_started(now) == now
