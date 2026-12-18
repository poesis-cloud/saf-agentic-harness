"""`claude-code` adapter: every boundary (H0–H7) over a fake command API."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from claude_rig import (
    CWD,
    HARNESS,
    PROMPT,
    WORKSPACE,
    ORCHESTRATOR,
    OTHER_WORKER,
    PLUGIN,
    SESSION,
    STDIN_CONTRACT,
    STEP_ACTOR,
    TURN_SESSION,
    WORKER,
    Rig,
    assert_matches_contract,
    build_error_report,
    build_report,
    captured_payloads,
    dispatch,
    event,
    in_worker,
    main_thread,
)
from claude_code_adapter import renderer
from harness_stub import build_failing_condition_check
from claude_code_adapter.core import HARNESS_RESULT
from saf_host_adapter.core import hold_turn
from saf_host_adapter.payload import HookInput
from saf_host_adapter.tracker import PENDING_DISPATCH_TTL_SECONDS


def _specific(decision) -> dict:
    return dict((decision or {}).get("hookSpecificOutput") or {})


def _denied(decision) -> bool:
    return _specific(decision).get("permissionDecision") == "deny"


def _deny_reason(decision) -> str:
    assert _denied(decision), decision
    return str(_specific(decision).get("permissionDecisionReason"))


def test_every_captured_payload_meets_the_stdin_contract_and_reads_its_session(binding) -> None:
    for payload in captured_payloads():
        assert_matches_contract(STDIN_CONTRACT, payload)
        hook = HookInput(event=payload["hook_event_name"], payload=payload, binding=binding,
                         dispatcher_from_session=False)
        assert hook.root_host_id == payload["session_id"]
        assert hook.host_id == payload.get("agent_id", payload["session_id"])
        assert hook.dispatcher_host_id is None


def test_the_captured_session_replays_silently_when_ungoverned(rig: Rig) -> None:
    """No orchestrator of a framework ever opened a turn: nothing runs, everything passes,
    except the stateless announce."""
    rig.runner.script["start-session"] = build_report("start-session", "not-applicable")
    for payload in captured_payloads():
        decision = rig.fire(payload)
        if payload["hook_event_name"] == "SessionStart":
            assert "SAFe agentic harness" in _specific(decision)["additionalContext"]
        else:
            assert decision is None, payload
    assert set(rig.runner.functions()) <= {"start-session"}
    assert rig.tracker.read(SESSION) is None


def test_h0_opens_the_turn_from_the_conversations_agent_and_injects_its_context(rig: Rig) -> None:
    decision = rig.open_turn()
    (inquiry,) = rig.runner.inquiries("start-session")
    assert inquiry == {"agent": ORCHESTRATOR, "sessionId": TURN_SESSION, "parentSessionId": None}
    context = _specific(decision)["additionalContext"]
    assert "Handle reports carefully." in context and HARNESS in context
    assert rig.tracker.read(SESSION).context_injected
    assert rig.fire(main_thread("UserPromptSubmit", prompt_id="next", prompt="again")) is None


def test_h0_ignores_a_conversation_without_a_selected_agent(rig: Rig) -> None:
    assert rig.fire(event("UserPromptSubmit", prompt_id="p", prompt="go")) is None
    assert rig.runner.calls == []


def test_h0_falls_back_to_load_directives_when_the_context_is_too_large(
    rig: Rig, monkeypatch, tmp_path: Path
) -> None:
    (tmp_path / "instructions" / "reports-handling.instructions.md").write_text(
        "Handle reports carefully.\n" + "x" * 4000, encoding="utf-8"
    )
    inline = _specific(rig.open_turn())["additionalContext"]
    rig.fire(main_thread("Stop", stop_hook_active=False))
    limit = len(inline.encode("utf-8")) - 1
    monkeypatch.setattr(renderer, "ADDITIONAL_CONTEXT_LIMIT", limit)
    context = _specific(rig.fire(main_thread("UserPromptSubmit", prompt_id="p2", prompt="go")))[
        "additionalContext"
    ]
    assert "Read `" in context and "Handle reports carefully." not in context
    assert len(context.encode("utf-8")) <= limit


def test_h1_attributes_the_started_subagent_to_the_dispatch_it_correlates(rig: Rig) -> None:
    rig.open_turn()
    decision = rig.open_step()
    inquiry = rig.runner.inquiries("start-session")[-1]
    assert inquiry == {"agent": STEP_ACTOR, "sessionId": WORKER, "parentSessionId": TURN_SESSION}
    assert "SAFe agentic harness" in _specific(decision)["additionalContext"]
    record = rig.tracker.read(WORKER)
    assert record.parent_host_id == SESSION and record.registered
    assert rig.tracker.dispatcher_of(WORKER) == SESSION


def _write(worker: str = WORKER) -> dict:
    return in_worker("PreToolUse", worker=worker, tool_name="Write", tool_use_id=f"toolu_w_{worker}",
                     tool_input={"file_path": f"{WORKSPACE}/notes/x.md", "content": "x"})


def _read(worker: str = WORKER) -> dict:
    return in_worker("PreToolUse", worker=worker, tool_name="Read", tool_use_id=f"toolu_r_{worker}",
                     tool_input={"file_path": f"{WORKSPACE}/notes/x.md"})


def _assert_unattributed(rig: Rig, worker: str = WORKER) -> None:
    """Fail closed: the subagent's writes are denied, its reads pass, nothing is authorized."""
    denied = rig.fire(_write(worker))
    assert _denied(denied) and "not attributed" in _specific(denied)["permissionDecisionReason"]
    assert rig.fire(_read(worker)) is None
    assert "check-step-authorization" not in rig.runner.functions()
    assert rig.tracker.read(worker) is None  # gated, never recorded


def test_h1_leaves_a_subagent_no_seen_dispatch_names_unattributed(rig: Rig) -> None:
    """Review of #42: in a governed conversation, a start that matches no dispatch the adapter
    let through is never ungoverned."""
    rig.open_turn()
    started = rig.fire(event("SubagentStart", agent_id=WORKER, agent_type=f"{PLUGIN}:{STEP_ACTOR}"))
    assert started is None
    _assert_unattributed(rig)


def test_a_worker_starting_after_its_dispatch_expired_is_unattributed(rig: Rig) -> None:
    """Copilot review of #42: an `Agent` call held past the pending-dispatch expiry (another
    hook asked for the user's approval) must not start an ungoverned worker."""
    rig.open_turn()
    now = rig.tracker._clock()
    rig.fire(dispatch("toolu_d"))
    rig.tracker._clock = lambda: now + (PENDING_DISPATCH_TTL_SECONDS + 1) * 1_000_000_000
    rig.fire(event("SubagentStart", agent_id=WORKER, agent_type=f"{PLUGIN}:{STEP_ACTOR}"))
    assert rig.runner.functions().count("start-session") == 1  # the turn's only
    _assert_unattributed(rig)


def test_a_subagent_whose_start_hook_never_ran_is_unattributed(rig: Rig) -> None:
    """A failed or timed-out SubagentStart hook does not block the subagent (host fact 7)."""
    rig.open_turn()
    rig.fire(dispatch("toolu_d"))
    _assert_unattributed(rig)


def test_a_turn_whose_prompt_hook_was_cut_short_is_fail_closed(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A UserPromptSubmit hook killed while start-session runs (a timeout) must not leave the
    orchestrator ungoverned; the next prompt opens the turn."""
    run_function = rig.runner.run_function

    def cut_short(function: str, inquiry: dict) -> dict:
        if function == "start-session":
            raise KeyboardInterrupt
        return run_function(function, inquiry)

    monkeypatch.setattr(rig.runner, "run_function", cut_short)
    with pytest.raises(KeyboardInterrupt):
        rig.fire(main_thread("UserPromptSubmit", prompt_id=PROMPT, prompt="go"))
    record = rig.tracker.read(SESSION)
    assert record is not None and not record.registered
    denied = rig.fire(main_thread("PreToolUse", tool_name="Write", tool_use_id="toolu_w",
                                  tool_input={"file_path": f"{WORKSPACE}/notes/x.md",
                                              "content": "x"}))
    assert _denied(denied) and "cut short" in _specific(denied)["permissionDecisionReason"]
    monkeypatch.setattr(rig.runner, "run_function", run_function)
    rig.fire(main_thread("UserPromptSubmit", prompt_id="again", prompt="go"))
    assert rig.tracker.read(SESSION).registered


def test_a_held_turn_is_fail_closed_until_h0_registers_it(rig: Rig) -> None:
    """Copilot review of #42: the entry holds the turn before its bootstrap can fail; until
    H0 registers it, the orchestrator's gated calls are denied."""
    hold_turn(rig.tracker, SESSION, TURN_SESSION, ORCHESTRATOR, "1.0.0a3")
    denied = rig.fire(main_thread("PreToolUse", tool_name="Write", tool_use_id="toolu_w",
                                  tool_input={"file_path": f"{WORKSPACE}/notes/x.md",
                                              "content": "x"}))
    assert _denied(denied) and "failed or was cut short" in _specific(denied)["permissionDecisionReason"]
    rig.open_turn()
    assert rig.tracker.read(SESSION).registered
    hold_turn(rig.tracker, SESSION, "other", ORCHESTRATOR, "1.0.0a3")  # never over a record
    assert rig.tracker.read(SESSION).registered


def test_a_registered_worker_without_its_record_is_unattributed(rig: Rig) -> None:
    """Copilot review of #42: only an explicit ungoverned outcome exempts a recordless
    subagent; a registered outcome whose record is missing stays fail closed."""
    rig.open_turn()
    rig.open_step()
    assert rig.tracker.worker_outcome(SESSION, WORKER) == "registered"
    rig.tracker.delete(WORKER)
    _assert_unattributed(rig)


def test_h1_writes_the_workers_record_before_resolving_its_context(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A SubagentStart cut short while the step context resolves (a hook timeout) still
    leaves a governed worker behind."""
    rig.open_turn()

    def cut_short(*_: object, **__: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(rig.adapter, "_resolve_context", cut_short)
    with pytest.raises(KeyboardInterrupt):
        rig.open_step()
    record = rig.tracker.read(WORKER)
    assert record is not None and record.registered and not record.context_injected


def _write_outside(worker: str) -> dict:
    return in_worker("PreToolUse", worker=worker, tool_name="Write", tool_use_id=f"toolu_o_{worker}",
                     tool_input={"file_path": "/home/user/scratch/x.md", "content": "x"})


def test_a_subagent_ungoverned_by_h1_stays_ungoverned(rig: Rig) -> None:
    """Not every recordless subagent is unattributed: a non-framework agent (`not-applicable`)
    and a subagent an ungoverned agent dispatched were attributed, and stay ungoverned: no
    harness function runs for them, and they write freely outside the workspace. Inside it
    they are denied (issue #52): a SAF workspace is written only by a workflow step."""
    rig.open_turn()
    helper, nested = "a0000000000000001", "a0000000000000002"
    started = rig.runner.script["start-session"]
    rig.runner.script["start-session"] = build_report("start-session", status="not-applicable")
    rig.fire(dispatch("toolu_g", subagent_type="general-purpose"))
    rig.fire(event("SubagentStart", agent_id=helper, agent_type="general-purpose"))
    rig.runner.script["start-session"] = started
    assert rig.tracker.read(helper) is None
    assert rig.fire(_write_outside(helper)) is None
    assert "not governed by the harness" in _deny_reason(rig.fire(_write(helper)))
    rig.fire(in_worker("PreToolUse", worker=helper, tool_name="Agent", tool_use_id="toolu_n",
                       tool_input={"subagent_type": f"{PLUGIN}:{STEP_ACTOR}", "prompt": "p",
                                   "run_in_background": False}))
    rig.fire(event("SubagentStart", agent_id=nested, agent_type=f"{PLUGIN}:{STEP_ACTOR}"))
    assert rig.fire(_write_outside(nested)) is None
    assert "not governed by the harness" in _deny_reason(rig.fire(_write(nested)))
    assert "check-step-authorization" not in rig.runner.functions()


def test_h1_refuses_a_subagent_whose_dispatcher_is_ambiguous(rig: Rig) -> None:
    rig.open_turn()
    rig.open_step()
    nested = in_worker("PreToolUse", tool_name="Agent", tool_use_id="toolu_n",
                       tool_input={"subagent_type": f"{PLUGIN}:{STEP_ACTOR}", "prompt": "p",
                                   "description": "d", "run_in_background": False})
    assert not _denied(rig.fire(nested))
    assert rig.fire(dispatch("toolu_e")) is None
    rig.fire(event("SubagentStart", agent_id=OTHER_WORKER, agent_type=f"{PLUGIN}:{STEP_ACTOR}"))
    record = rig.tracker.read(OTHER_WORKER)
    assert record is not None and not record.registered
    assert "cannot be told apart" in record.registration_failure
    write = in_worker("PreToolUse", worker=OTHER_WORKER, tool_name="Write", tool_use_id="w",
                      tool_input={"file_path": "/home/user/acme-notes/workspace/a.md", "content": "x"})
    assert _denied(rig.fire(write))


def test_h2_denies_a_dispatch_that_may_run_in_the_background(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the boolean false is synchronous; the denial names what arrived. Claude Code
    2.1.331 runs a dispatch without `run_in_background` in the background, and drops a value
    it cannot read as a boolean (the string "false" an interactive session's model sent)."""
    monkeypatch.delenv("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS", raising=False)
    rig.open_turn()
    for flag, received in ((True, "true"), ("false", '"false"'), (0, "0")):
        decision = rig.fire(dispatch(run_in_background=flag))
        assert _denied(decision)
        reason = _specific(decision)["permissionDecisionReason"]
        assert "the JSON boolean false, unquoted" in reason
        assert f"it arrived as {received}" in reason
    missing = dispatch("toolu_missing")
    del missing["tool_input"]["run_in_background"]
    reason = _specific(rig.fire(missing))["permissionDecisionReason"]
    assert "is missing, so the host runs it in the background" in reason
    assert "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1" in reason
    assert rig.fire(dispatch()) is None
    assert rig.runner.functions().count("check-step-preconditions") == 1


@pytest.mark.parametrize("value", ["1", "true"])
def test_h2_lets_a_dispatch_without_the_flag_through_when_background_is_off(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """With background tasks disabled for the session, Claude Code runs every subagent in
    the foreground (observed, 2.1.331): a dispatch without the flag is synchronous."""
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS", value)
    rig.open_turn()
    missing = dispatch("toolu_missing")
    del missing["tool_input"]["run_in_background"]
    assert rig.fire(missing) is None
    assert _denied(rig.fire(dispatch("toolu_true", run_in_background=True)))


def test_h2_relays_failing_preconditions(rig: Rig) -> None:
    rig.open_turn()
    rig.runner.script["check-step-preconditions"] = build_report(
        "check-step-preconditions", "fail",
        conditionChecks=[build_failing_condition_check("ready", "not ready")])
    assert "[ready] fail — not ready" in _specific(rig.fire(dispatch()))["permissionDecisionReason"]


def test_h3_resolves_an_upsert_write_by_whether_its_target_exists(rig: Rig, tmp_path: Path) -> None:
    rig.open_turn()
    rig.open_step()
    existing = tmp_path / "existing.md"
    existing.write_text("x", encoding="utf-8")
    for path in (existing, tmp_path / "missing.md"):
        payload = in_worker("PreToolUse", tool_name="Write", tool_use_id="w",
                            tool_input={"file_path": str(path), "content": "y"})
        assert rig.fire(payload) is None
    actions = [i["action"] for i in rig.runner.inquiries("check-step-authorization")]
    assert actions == ["update", "create"]
    edit = in_worker("PreToolUse", tool_name="Edit", tool_use_id="e",
                     tool_input={"file_path": str(existing), "old_string": "x", "new_string": "z"})
    rig.fire(edit)
    assert rig.runner.inquiries("check-step-authorization")[-1]["action"] == "update"


@pytest.mark.parametrize("exists_at_first", [False, True])
@pytest.mark.parametrize("second_allowed", [True, False])
def test_h3_authorizes_an_upsert_again_when_its_target_changed_before_the_lock(
    rig: Rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    exists_at_first: bool, second_allowed: bool,
) -> None:
    """Copilot review of #42: another step instance promotes the target (creates or deletes
    it) between the upsert sample and the artifact-lock claim. The action is sampled again
    once the lock is held, and a changed action must be authorized too."""
    rig.open_turn()
    rig.open_step()
    target = tmp_path / "report.md"
    if exists_at_first:
        target.write_text("x", encoding="utf-8")
    run_function, calls = rig.runner.run_function, []

    def promoted_meanwhile(function: str, inquiry: dict) -> dict:
        if function == "check-step-authorization":
            calls.append(inquiry["action"])
            if len(calls) == 1:
                target.unlink() if exists_at_first else target.write_text("y", encoding="utf-8")
            elif not second_allowed:
                return build_error_report("check-step-authorization", code="denied",
                                          message="no update privilege")
        return run_function(function, inquiry)

    monkeypatch.setattr(rig.runner, "run_function", promoted_meanwhile)
    decision = rig.fire(in_worker("PreToolUse", tool_name="Write", tool_use_id="w",
                                  tool_input={"file_path": str(target), "content": "z"}))
    first, second = ("update", "create") if exists_at_first else ("create", "update")
    assert calls == [first, second]
    assert _denied(decision) is not second_allowed


def test_h3_denies_an_unauthorized_write_and_a_write_without_a_path(rig: Rig) -> None:
    rig.open_turn()
    rig.open_step()
    rig.runner.script["check-step-authorization"] = build_report(
        "check-step-authorization", "denied", authorization={
            "actor": STEP_ACTOR, "artifactPath": "a.md", "action": "create", "resource": "epic",
            "failureMessage": "not granted"})
    write = in_worker("PreToolUse", tool_name="Write", tool_use_id="w",
                      tool_input={"file_path": "/home/user/acme-notes/workspace/a.md", "content": "y"})
    assert "not granted" in _specific(rig.fire(write))["permissionDecisionReason"]
    pathless = in_worker("PreToolUse", tool_name="Write", tool_use_id="w2", tool_input={"content": "y"})
    assert "fail closed" in _specific(rig.fire(pathless))["permissionDecisionReason"]


def test_h4_runs_the_requested_function_for_the_observed_session(rig: Rig) -> None:
    rig.open_turn()
    request = main_thread("PreToolUse", tool_name="Bash", tool_use_id="r", tool_input={
        "command": f"python3 {HARNESS} resolve-step --workflow-slug strategic-themes",
        "description": "resolve"})
    reason = _specific(rig.fire(request))["permissionDecisionReason"]
    assert reason.startswith(f"{HARNESS_RESULT} (resolve-step)")
    assert json.loads(reason.split("\n\n", 1)[1])["outcome"]["status"] == "no-next-step"
    assert rig.runner.inquiries("resolve-step") == [
        {"workflowSlug": "strategic-themes", "sessionId": TURN_SESSION, "parentSessionId": None}
    ]


def test_i9_denies_a_shell_command_naming_the_workspace(rig: Rig) -> None:
    rig.open_turn()
    shell = main_thread("PreToolUse", tool_name="Bash", tool_use_id="s",
                        tool_input={"command": "echo x > /home/user/acme-notes/workspace/a.md"})
    assert "governed workspace path" in _specific(rig.fire(shell))["permissionDecisionReason"]


def test_h5_blocks_the_result_of_a_reverted_write(rig: Rig) -> None:
    rig.open_turn()
    rig.open_step()
    rig.runner.script["check-step-artifact"] = build_report(
        "check-step-artifact", "reverted", artifactChecks=[{
            "artifactPath": "a.md", "failureMessage": "bad schema",
            "revert": {"action": "deleted"}}])
    landed = in_worker("PostToolUse", tool_name="Write", tool_use_id="w",
                       tool_input={"file_path": "/home/user/acme-notes/workspace/a.md", "content": "y"},
                       tool_response={"type": "create"})
    decision = rig.fire(landed)
    assert decision["decision"] == "block" and "WRITE REJECTED" in decision["reason"]
    assert "a.md deleted" in _specific(decision)["additionalContext"]


def test_h5_reports_an_error_outcome_as_unknown(rig: Rig) -> None:
    rig.open_turn()
    rig.open_step()
    rig.runner.script["check-step-artifact"] = build_error_report("check-step-artifact")
    landed = in_worker("PostToolUse", tool_name="Edit", tool_use_id="e",
                       tool_input={"file_path": "/home/user/acme-notes/workspace/a.md",
                                   "old_string": "a", "new_string": "b"}, tool_response={})
    decision = rig.fire(landed)
    assert decision["decision"] == "block" and "WRITE OUTCOME UNKNOWN" in decision["reason"]


def test_h6_evaluates_the_bound_workers_return_in_the_dispatching_session(rig: Rig) -> None:
    rig.open_turn()
    rig.open_step()
    rig.fire(in_worker("SubagentStop", stop_hook_active=False))
    # A stop can be vetoed by another hook: the worker stays governed until its dispatch returns.
    assert rig.tracker.read(WORKER).stopped
    assert rig.runner.inquiries("end-session") == []
    rig.runner.script["check-step-postconditions"] = build_report(
        "check-step-postconditions", "fail",
        conditionChecks=[build_failing_condition_check("owned", "wrong owner")],
        artifactDelivery={"artifact": "strategic-themes", "artifactPath": "a.md", "outcome": "pass"},
        promotion={"outcome": "withheld", "workspaceCommit": "0" * 40})
    returned = main_thread("PostToolUse", tool_name="Agent", tool_use_id="toolu_d",
                           tool_input={"subagent_type": f"{PLUGIN}:{STEP_ACTOR}", "prompt": "p",
                                       "run_in_background": False},
                           tool_response={"status": "completed", "agentId": WORKER})
    context = _specific(rig.fire(returned))["additionalContext"]
    assert "[owned] fail — wrong owner" in context and "re-resolve" in context
    assert rig.runner.inquiries("check-step-postconditions") == [
        {"sessionId": TURN_SESSION, "parentSessionId": None}
    ]
    # The worker session ended at its dispatch's return, before the step was evaluated.
    functions = rig.runner.functions()
    assert functions.index("end-session") < functions.index("check-step-postconditions")
    assert rig.runner.inquiries("end-session") == [{"sessionId": WORKER}]
    assert rig.tracker.read(WORKER) is None


def test_h6_skips_the_return_of_a_refused_duplicate(rig: Rig) -> None:
    rig.open_turn()
    rig.open_step(WORKER, "toolu_a")
    rig.runner.script["start-session"] = build_error_report(
        "start-session", code="worker-session-bound", message="bound")
    rig.open_step(OTHER_WORKER, "toolu_b")
    assert not rig.tracker.read(OTHER_WORKER).registered
    rig.fire(in_worker("SubagentStop", worker=OTHER_WORKER, stop_hook_active=False))
    returned = main_thread("PostToolUse", tool_name="Agent", tool_use_id="toolu_b",
                           tool_input={"subagent_type": f"{PLUGIN}:{STEP_ACTOR}", "prompt": "p",
                                       "run_in_background": False},
                           tool_response={"status": "completed", "agentId": OTHER_WORKER})
    rig.fire(returned)
    assert "check-step-postconditions" not in rig.runner.functions()


def test_h7_closes_the_turn_and_every_descendant(rig: Rig) -> None:
    rig.open_turn()
    rig.open_step()
    rig.fire(dispatch("toolu_pending"))
    rig.fire(event("SessionEnd", reason="other"))
    assert rig.tracker.read(SESSION) is None and rig.tracker.read(WORKER) is None
    assert {i["sessionId"] for i in rig.runner.inquiries("end-session")} == {WORKER, TURN_SESSION}
    assert rig.tracker.claim_pending_dispatch(SESSION, f"{PLUGIN}:{STEP_ACTOR}") is None


def test_stop_ends_the_turn_and_the_next_prompt_opens_a_new_one(rig: Rig) -> None:
    rig.open_turn()
    rig.fire(main_thread("Stop", stop_hook_active=False))
    assert rig.tracker.read(SESSION).stopped
    assert rig.runner.inquiries("end-session") == []
    rig.fire(main_thread("UserPromptSubmit", prompt_id="second", prompt="go on"))
    assert rig.runner.inquiries("end-session") == [{"sessionId": TURN_SESSION}]
    assert rig.runner.inquiries("start-session")[-1]["sessionId"] == f"{SESSION}-tsecond"
    assert not rig.tracker.read(SESSION).stopped


def test_an_agent_whose_stop_was_vetoed_stays_governed(rig: Rig) -> None:
    """Review of #42: another Stop/SubagentStop hook can veto the stop; the agent keeps
    working and every tool call it makes is still governed."""
    rig.open_turn()
    rig.open_step()
    rig.fire(in_worker("SubagentStop", stop_hook_active=False))
    rig.runner.script["check-step-authorization"] = build_report(
        "check-step-authorization", "denied", authorization={
            "actor": STEP_ACTOR, "artifactPath": "a.md", "action": "create", "resource": "epic",
            "failureMessage": "not granted"})
    write = in_worker("PreToolUse", tool_name="Write", tool_use_id="w2",
                      tool_input={"file_path": "/home/user/acme-notes/workspace/a.md", "content": "y"},
                      stop_hook_active=True)
    assert _denied(rig.fire(write))
    rig.fire(main_thread("Stop", stop_hook_active=False))
    own = main_thread("PreToolUse", tool_name="Write", tool_use_id="w3",
                      tool_input={"file_path": "/home/user/acme-notes/workspace/b.md", "content": "y"})
    assert _denied(rig.fire(own))
    assert rig.runner.inquiries("end-session") == []


def test_a_session_another_harness_version_opened_is_refused(rig: Rig) -> None:
    rig.open_turn()
    record = rig.tracker.read(SESSION)
    from dataclasses import replace

    rig.tracker.write(SESSION, replace(record, harness_version="0.9.0"))
    assert "plugin was updated" in _specific(rig.fire(dispatch()))["permissionDecisionReason"]
    assert rig.fire(event("SubagentStart", agent_id=WORKER, agent_type=f"{PLUGIN}:{STEP_ACTOR}")) is None


def test_h4_names_the_host_model_of_the_resolved_profile(rig: Rig) -> None:
    """Claude Code's dispatch accepts only model aliases: the RESULT names the alias
    `models.yaml` binds the resolved profile to."""
    rig.open_turn()
    rig.runner.script["resolve-step-model"] = build_report(
        "resolve-step-model", "resolved",
        profile={"slug": "claude-opus-5.5", "score": 9, "costRank": 8, "reason": "best"})
    request = main_thread("PreToolUse", tool_name="Bash", tool_use_id="m", tool_input={
        "command": f"python3 {HARNESS} resolve-step-model", "description": "model"})
    reason = _specific(rig.fire(request))["permissionDecisionReason"]
    assert "dispatch the resolved profile 'claude-opus-5.5' with the model 'opus'" in reason


def _return(tool_use_id: str, worker: str | None, status: str = "completed", **extra) -> dict:
    response = {"status": status, **({"agentId": worker} if worker else {})}
    return main_thread("PostToolUse", tool_name="Agent", tool_use_id=tool_use_id,
                       tool_input={"subagent_type": f"{PLUGIN}:{STEP_ACTOR}", "prompt": "p",
                                   "run_in_background": False},
                       tool_response=response, **extra)


def test_h6_never_concludes_the_step_on_an_ambiguous_subagents_return(rig: Rig) -> None:
    """Review of #42: a subagent refused because its dispatcher is ambiguous has no
    ignored-return marker; its return must still leave the step in flight."""
    rig.open_turn()
    rig.open_step()
    nested = in_worker("PreToolUse", tool_name="Agent", tool_use_id="toolu_n",
                       tool_input={"subagent_type": f"{PLUGIN}:{STEP_ACTOR}", "prompt": "p",
                                   "description": "d", "run_in_background": False})
    rig.fire(nested)
    rig.fire(dispatch("toolu_e"))
    rig.fire(event("SubagentStart", agent_id=OTHER_WORKER, agent_type=f"{PLUGIN}:{STEP_ACTOR}"))
    rig.fire(in_worker("SubagentStop", worker=OTHER_WORKER, stop_hook_active=False))
    assert rig.fire(_return("toolu_e", OTHER_WORKER)) is None
    assert "check-step-postconditions" not in rig.runner.functions()
    # The ambiguous start could not claim a dispatch, so its dispatch is still pending at its
    # return: the return is not evaluated either way.
    assert any("cannot be told apart" in line for line in rig.diagnostics)
    assert any("is not evaluated" in line or "stays in flight" in line for line in rig.diagnostics)
    rig.fire(in_worker("SubagentStop", stop_hook_active=False))
    rig.fire(_return("toolu_d", WORKER))
    assert rig.runner.functions().count("check-step-postconditions") == 1


def test_h6_never_concludes_the_step_on_a_non_framework_or_unknown_subagent(rig: Rig) -> None:
    rig.open_turn()
    rig.runner.script["start-session"] = [
        build_report("start-session", "not-applicable"),
    ]
    rig.open_step()
    assert rig.fire(_return("toolu_d", WORKER)) is None
    assert rig.fire(_return("toolu_x", "a0000000000000000")) is None
    assert "check-step-postconditions" not in rig.runner.functions()


def test_h6_never_concludes_the_step_on_a_background_return(rig: Rig) -> None:
    rig.open_turn()
    rig.open_step()
    decision = rig.fire(_return("toolu_d", WORKER, status="async_launched"))
    assert "runs in the background" in _specific(decision)["additionalContext"]
    assert "check-step-postconditions" not in rig.runner.functions()


def test_h6_without_a_returned_identity_attributes_the_return_by_its_dispatch(rig: Rig) -> None:
    """Review of #42: a return naming no subagent is attributed through the dispatch its
    subagent claimed; the worker session ends before the step is evaluated."""
    rig.open_turn()
    rig.open_step()
    rig.fire(in_worker("SubagentStop", stop_hook_active=False))
    assert rig.tracker.read(WORKER) is not None
    rig.fire(_return("toolu_d", None))
    functions = rig.runner.functions()
    assert functions.count("check-step-postconditions") == 1
    assert functions.index("end-session") < functions.index("check-step-postconditions")
    assert rig.tracker.read(WORKER) is None


def test_h6_leaves_the_step_in_flight_when_a_return_cannot_be_attributed(rig: Rig) -> None:
    """Review of #42: with no returned identity and no claimed dispatch, the step is not
    evaluated (its worker session could still be open)."""
    rig.open_turn()
    rig.open_step()
    rig.fire(in_worker("SubagentStop", stop_hook_active=False))
    rig.tracker.take_claimed_dispatch(SESSION, "toolu_d")  # attribution lost
    decision = rig.fire(_return("toolu_d", None))
    assert "step was not evaluated" in _specific(decision)["additionalContext"]
    assert "check-step-postconditions" not in rig.runner.functions()
    assert any("without an attributable subagent" in line for line in rig.diagnostics)


def test_a_failed_dispatch_of_an_ungoverned_subagent_leaves_nothing_pending(rig: Rig) -> None:
    """Review of #42: the pending dispatch of an ungoverned agent is dropped at its return,
    so a later legitimate dispatch of the same actor is not refused as ambiguous."""
    rig.open_turn()
    ungoverned = "u0000000000000001"
    rig.fire(in_worker("PreToolUse", worker=ungoverned, tool_name="Agent", tool_use_id="toolu_u",
                       tool_input={"subagent_type": f"{PLUGIN}:{STEP_ACTOR}", "prompt": "p",
                                   "run_in_background": False}))
    rig.fire(in_worker("PostToolUseFailure", worker=ungoverned, tool_name="Agent",
                       tool_use_id="toolu_u", tool_input={"subagent_type": f"{PLUGIN}:{STEP_ACTOR}"},
                       error="interrupted"))
    rig.open_step()
    assert rig.tracker.read(WORKER).registered


def test_the_end_of_a_turn_drops_its_pending_dispatches(rig: Rig) -> None:
    rig.open_turn()
    rig.fire(dispatch("toolu_never_started"))
    rig.fire(main_thread("Stop", stop_hook_active=False))
    assert rig.tracker.claim_pending_dispatch(SESSION, f"{PLUGIN}:{STEP_ACTOR}") is None


def test_a_dispatch_that_failed_before_its_subagent_started_never_evaluates_the_step(rig: Rig) -> None:
    """Review of #42: a second dispatch failing before SubagentStart carries no agentId; it
    must not evaluate the step the first (still running) worker is bound to."""
    rig.open_turn()
    rig.open_step()
    rig.fire(dispatch("toolu_fails"))
    failed = main_thread("PostToolUseFailure", tool_name="Agent", tool_use_id="toolu_fails",
                         tool_input={"subagent_type": f"{PLUGIN}:{STEP_ACTOR}"}, error="bad type")
    assert rig.fire(failed) is None
    assert "check-step-postconditions" not in rig.runner.functions()
    rig.fire(in_worker("SubagentStop", stop_hook_active=False))
    crashed = main_thread("PostToolUseFailure", tool_name="Agent", tool_use_id="toolu_d",
                          tool_input={"subagent_type": f"{PLUGIN}:{STEP_ACTOR}"}, error="crashed")
    rig.fire(crashed)
    functions = rig.runner.functions()
    assert functions.count("check-step-postconditions") == 1
    assert functions.index("end-session") < functions.index("check-step-postconditions")
    assert rig.tracker.read(WORKER) is None


def test_a_subagent_starting_after_a_plugin_update_is_refused_not_ungoverned(rig: Rig) -> None:
    """Review of #42: the dispatch was allowed, then the plugin changed before SubagentStart."""
    from dataclasses import replace

    rig.open_turn()
    rig.fire(dispatch())
    rig.tracker.write(SESSION, replace(rig.tracker.read(SESSION), harness_version="0.9.0"))
    rig.fire(event("SubagentStart", agent_id=WORKER, agent_type=f"{PLUGIN}:{STEP_ACTOR}"))
    record = rig.tracker.read(WORKER)
    assert record is not None and not record.registered
    assert "plugin was updated" in record.registration_failure
    write = in_worker("PreToolUse", tool_name="Write", tool_use_id="w",
                      tool_input={"file_path": "/home/user/acme-notes/workspace/a.md", "content": "y"})
    assert _denied(rig.fire(write))


def test_an_unreadable_pending_dispatch_refuses_the_started_subagent(rig: Rig, tmp_path: Path) -> None:
    """Review of #42: unreadable correlation state fails closed (refused), never ungoverned."""
    rig.open_turn()
    rig.fire(dispatch())
    (entry,) = (tmp_path / "state" / "dispatches" / SESSION).glob("*.json")
    entry.write_text("{not json", encoding="utf-8")
    rig.fire(event("SubagentStart", agent_id=WORKER, agent_type=f"{PLUGIN}:{STEP_ACTOR}"))
    record = rig.tracker.read(WORKER)
    assert record is not None and not record.registered
    assert "cannot be read" in record.registration_failure


def _start(worker: str) -> dict:
    return event("SubagentStart", agent_id=worker, agent_type=f"{PLUGIN}:{STEP_ACTOR}")


def _failed(tool_use_id: str) -> dict:
    return main_thread("PostToolUseFailure", tool_name="Agent", tool_use_id=tool_use_id,
                       tool_input={"subagent_type": f"{PLUGIN}:{STEP_ACTOR}"}, error="crashed")


def test_concurrent_dispatches_of_one_actor_are_never_attributed_by_start_order(rig: Rig) -> None:
    """Review of #42: two dispatches of one actor whose subagents start in reverse order. An
    identity-less failure must not close the running bound worker nor evaluate its step."""
    rig.open_turn()
    rig.fire(dispatch("toolu_a"))
    rig.fire(dispatch("toolu_b"))
    rig.fire(_start(OTHER_WORKER))  # toolu_b's subagent, claims toolu_a's pending entry
    rig.runner.script["start-session"] = build_error_report(
        "start-session", code="worker-session-bound", message="bound")
    rig.fire(_start(WORKER))  # toolu_a's subagent, refused as a duplicate
    assert rig.tracker.read(OTHER_WORKER).registered
    decision = rig.fire(_failed("toolu_a"))
    assert "could not be told apart" in _specific(decision)["additionalContext"]
    assert "end-session" not in rig.runner.functions()
    assert "check-step-postconditions" not in rig.runner.functions()
    assert rig.tracker.read(OTHER_WORKER).registered
    assert any("without an attributable subagent" in line for line in rig.diagnostics)
    rig.fire(in_worker("SubagentStop", worker=OTHER_WORKER, stop_hook_active=False))
    rig.fire(_return("toolu_b", OTHER_WORKER))
    functions = rig.runner.functions()
    assert functions.count("check-step-postconditions") == 1
    assert functions.index("end-session") < functions.index("check-step-postconditions")
    assert rig.tracker.read(OTHER_WORKER) is None


def test_a_dispatch_after_concurrent_ones_is_attributed_again(rig: Rig) -> None:
    """The overlap of earlier concurrent dispatches does not leak onto a later lone one."""
    rig.open_turn()
    rig.fire(dispatch("toolu_a"))
    rig.fire(dispatch("toolu_b"))
    rig.fire(_start(WORKER))  # overlapping: not attributed
    rig.fire(_failed("toolu_b"))  # never started: dropped, with its overlap mark
    assert rig.tracker.take_claimed_dispatch(SESSION, "toolu_a") is None
    rig.fire(in_worker("SubagentStop", stop_hook_active=False))
    rig.fire(_return("toolu_a", WORKER))
    rig.runner.calls.clear()
    rig.open_step(OTHER_WORKER, "toolu_c")
    rig.fire(in_worker("SubagentStop", worker=OTHER_WORKER, stop_hook_active=False))
    rig.fire(_failed("toolu_c"))
    functions = rig.runner.functions()
    assert functions.count("check-step-postconditions") == 1
    assert functions.index("end-session") < functions.index("check-step-postconditions")


def test_a_concurrent_dispatch_that_never_started_leaves_the_other_attributable(rig: Rig) -> None:
    rig.open_turn()
    rig.fire(dispatch("toolu_a"))
    rig.fire(dispatch("toolu_b"))
    rig.fire(_failed("toolu_b"))  # dropped before any start: toolu_a is alone again
    rig.fire(_start(WORKER))
    assert rig.tracker.take_claimed_dispatch(SESSION, "toolu_a") == WORKER


def test_the_end_of_a_turn_forgets_its_dispatch_attributions(rig: Rig, tmp_path: Path) -> None:
    rig.open_turn()
    rig.fire(dispatch("toolu_a"))
    rig.fire(dispatch("toolu_b"))
    rig.fire(_start(WORKER))
    rig.fire(main_thread("Stop", stop_hook_active=False))
    assert not (tmp_path / "state" / "claimed-dispatches" / SESSION).exists()


@pytest.mark.parametrize("older_fails_first", [True, False])
def test_a_return_naming_its_worker_concludes_the_step_when_an_older_dispatch_never_started(
    rig: Rig, older_fails_first: bool
) -> None:
    """Copilot review of #42: the subagent of the later dispatch claims the older dispatch's
    entry; its own entry is still pending at its return, which names the registered worker
    and must conclude the step, not be taken for a dispatch that never started."""
    rig.open_turn()
    rig.fire(dispatch("toolu_a"))
    rig.fire(dispatch("toolu_b"))
    rig.fire(_start(WORKER))  # toolu_b's subagent, claims toolu_a's (older) entry
    assert rig.tracker.read(WORKER).registered
    if older_fails_first:
        decision = rig.fire(_failed("toolu_a"))  # never started, names no subagent
        assert "step was not evaluated" in _specific(decision)["additionalContext"]
    rig.fire(in_worker("SubagentStop", stop_hook_active=False))
    rig.fire(_return("toolu_b", WORKER))
    if not older_fails_first:
        rig.fire(_failed("toolu_a"))
    functions = rig.runner.functions()
    assert functions.count("check-step-postconditions") == 1
    assert functions.index("end-session") < functions.index("check-step-postconditions")
    assert rig.tracker.read(WORKER) is None


@pytest.fixture
def trusted_programs(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reading programs resolve to executables the user cannot modify."""
    from saf_host_adapter import shell_reads

    monkeypatch.setattr(shell_reads, "_trusted", lambda program, which: True)


def test_a_session_with_no_agent_reads_but_never_writes_the_workspace(
    rig: Rig, trusted_programs: None
) -> None:
    """Issue #52: a conversation with no selected agent holds no record; in a SAF workspace
    it may read, and write elsewhere, but never write the workspace, by tool or by shell,
    nor through a symbolic link into it (Copilot review of #53)."""
    def plain(tool: str, **tool_input: str) -> dict:
        return event("PreToolUse", tool_name=tool, tool_use_id=f"toolu_{tool}", tool_input=tool_input)

    denied = [
        plain("Write", file_path=f"{WORKSPACE}/notes/x.md", content="x"),
        plain("Edit", file_path=f"{WORKSPACE}/notes/x.md", old_string="a", new_string="b"),
        plain("Bash", command=f"echo x > {WORKSPACE}/notes/x.md"),
        plain("Bash", command=f"cp a.md {WORKSPACE}/notes/x.md"),
    ]
    for payload in denied:
        assert "not governed by the harness" in _deny_reason(rig.fire(payload)), payload
    passed = [
        plain("Read", file_path=f"{WORKSPACE}/notes/x.md"),
        plain("Bash", command=f"ls -la {WORKSPACE}/notes && git -C {WORKSPACE} log --oneline -3"),
        plain("Write", file_path="/home/user/scratch/x.md", content="x"),
    ]
    for payload in passed:
        assert rig.fire(payload) is None, payload
    assert rig.runner.functions() == []


def test_a_session_with_no_agent_only_reads_from_within_the_workspace(
    rig: Rig, trusted_programs: None
) -> None:
    """Second Copilot review of #53: run from the workspace, a bare relative name writes it
    (`> brand-new.md`, `touch x`) without naming it; only a provably read-only command
    passes there. The same command run elsewhere writes elsewhere."""
    def bash(command: str, cwd: str) -> dict:
        return {**event("PreToolUse", tool_name="Bash", tool_use_id="toolu_b",
                        tool_input={"command": command}), "cwd": cwd}

    for command in ("echo changed > brand-new.md", "touch brand-new.md", "make"):
        assert "run in the workspace denied" in _deny_reason(rig.fire(bash(command, WORKSPACE)))
        assert rig.fire(bash(command, CWD)) is None, command
    assert rig.fire(bash("ls -la && git log --oneline -3", WORKSPACE)) is None
    assert "run in the workspace denied" in _deny_reason(rig.fire(bash("rm a.md", f"{WORKSPACE}/notes")))


@pytest.mark.skipif(__import__("os").name == "nt", reason="symbolic links need privileges")
def test_a_session_with_no_agent_cannot_write_the_workspace_through_a_link(
    rig: Rig, tmp_path
) -> None:
    """Copilot review of #53: a link outside the workspace that points into it does not
    make a write land outside."""
    workspace = tmp_path / "workspace"
    (workspace / "notes").mkdir(parents=True)
    link = tmp_path / "elsewhere"
    link.symlink_to(workspace, target_is_directory=True)
    rig.adapter._workspace_dir = str(workspace)  # a workspace that exists on disk
    linked = rig
    write = event("PreToolUse", tool_name="Write", tool_use_id="toolu_link",
                  tool_input={"file_path": f"{link}/notes/new.md", "content": "x"})
    outside = event("PreToolUse", tool_name="Write", tool_use_id="toolu_out",
                    tool_input={"file_path": f"{tmp_path}/other/new.md", "content": "x"})

    assert "not governed by the harness" in _deny_reason(linked.fire(write))
    assert linked.fire(outside) is None


def test_a_read_only_shell_command_naming_the_workspace_passes_the_guard(
    rig: Rig, trusted_programs: None
) -> None:
    """Issue #52: the I9 guard lets a provably read-only command through, governed or not;
    a writing one naming the workspace is still denied."""
    rig.open_turn()
    reads = main_thread("PreToolUse", tool_name="Bash", tool_use_id="toolu_ls",
                        tool_input={"command": f"ls -la {WORKSPACE}/notes/ 2>/dev/null"})
    writes = main_thread("PreToolUse", tool_name="Bash", tool_use_id="toolu_echo",
                         tool_input={"command": f"echo x > {WORKSPACE}/notes/x.md"})
    assert rig.fire(reads) is None
    assert "references the governed workspace path" in _deny_reason(rig.fire(writes))


def _shell_from_the_workspace(command: str) -> dict:
    return {**main_thread("PreToolUse", tool_name="Bash", tool_use_id="toolu_redirect",
                          tool_input={"command": command}), "cwd": WORKSPACE}


@pytest.mark.parametrize(
    "command",
    [
        "npm --prefix /home/user/front test -- --watch=false 2>&1 | tail -15",
        "npm --prefix /home/user/front test -- --watch=false --reporters=verbose 2>&1 | tail -40",
        "npm --prefix /home/user/front test 2>/dev/null | tail -15",
        "npm --prefix /home/user/front test -- --watch=false &>/dev/null",
        "node -e 'console.log(1 > 0)'",
        'node -e "console.log(2 >= 1)" 2>&1',
        "npm --prefix /home/user/front test 2>& 1 | tail -15",
        "npm --prefix /home/user/front test 2>&-",
        "git -C /home/user/front log --format='%h>%s' -3",
        "echo a\\>b",
        "npm --prefix /home/user/front test 2>&1>/dev/null",
        "[[ z > a ]] && echo later",
        "if [[ z > a ]]; then echo yes; fi",
        "echo ok > >(cat)",
        "echo ok # not > here.md",
        "cat <<'EOF'\n> a quoted > line\nEOF",
        "[[ z>a ]] && echo later",
        "echo $((2 > 1))",
        "(( 2 > 1 )) && echo later",
        "for ((i=0; i>3; i++)); do :; done",
        'echo ok >&"1"',
        'echo ok >"/dev/null"',
    ],
)
def test_a_discarded_or_merged_output_names_no_workspace_path(rig: Rig, command: str) -> None:
    """Run from the workspace, `2>&1` after `--` and `2>/dev/null` were taken for workspace
    paths, and a command naming none was denied (a test run on a code repository)."""
    rig.open_turn()
    assert rig.fire(_shell_from_the_workspace(command)) is None


@pytest.mark.parametrize(
    "command",
    [
        "npm --prefix /home/user/front test >log.txt",
        "npm --prefix /home/user/front test > log.txt",
        "npm --prefix /home/user/front test 2>>log.txt",
        "npm --prefix /home/user/front test -- --watch=false &>log.txt",
        "npm --prefix /home/user/front test 2>notes/log.txt",
        "npm --prefix /home/user/front test 2>/dev/null/../../workspace/log.txt",
        "echo ok>attached.md",
        "echo ok>>attached.md",
        "npm --prefix /home/user/front test&>log.txt",
        "echo ok > -log.txt",
        "echo ok>-log.txt",
        "echo ok 2>& log.txt",
        "echo ok >& log.txt",
        "echo ok # don't redirect here\necho changed >new.md",
        "echo $'it\\'s' >new.md",
        "cat <<'EOF' >/tmp/x\ndon't\nEOF\necho changed >new.md",
        "printf '%s' \"$(cat <<'EOF'\nDon't stop\nEOF\n)\" && echo changed >new.md",
        'echo "a $(echo b >new.md) c"',
        "echo [[ ok > new.md ]]",
        "x=1 [[ z > new.md ]]",
        "echo then [[ z > new.md ]]",
        "[[ z > a ]]>new.md",
        "[[ z > a ]]&&echo ok > new.md",
        "[[ $(echo ok > new.md) == '' ]]",
        "[[ $(echo ok>new.md) == '' ]]",
        "echo $((1 << 2))\necho ok > new.md",
        "((echo hi) > new.md)",
        'echo "$((echo hi) > new.md)"',
        "echo $(( $(echo 1 > new.md) + 1 ))",
        "cat <<\"E'OF\"\nbody\nE'OF\necho changed >new.md",
        "cat <<$'EOF'\nbody\nEOF\necho changed >new.md",
        'echo ok >&"1>"',
        "echo ok >'2>'",
    ],
)
def test_a_redirection_into_the_workspace_is_denied(rig: Rig, command: str) -> None:
    """The target of an output redirection is always a path: a bare new name, written from
    the workspace, writes the workspace."""
    rig.open_turn()
    reason = _deny_reason(rig.fire(_shell_from_the_workspace(command)))
    assert "references the governed workspace path" in reason


def _rig_over(
    tmp_path: Path, binding, files: tuple[str, ...], harness: str = HARNESS
) -> tuple[Rig, Path]:
    """A rig whose workspace is a real folder holding `files`, its turn open."""
    from claude_rig import PYTHON, Adapter, ContextRenderer, FakeRunner, HarnessInvocation, SessionTracker

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    for name in files:
        (workspace / name).write_text("x", encoding="utf-8")
    tracker, runner = SessionTracker(tmp_path / "state"), FakeRunner()
    adapter = Adapter(
        binding=binding,
        tracker=tracker,
        context_renderer=ContextRenderer(tmp_path, tmp_path),
        runner=runner,
        workspace_dir=str(workspace),
        invocation=HarnessInvocation(
            python=PYTHON, harness=harness, windows=False, framework_dir=str(tmp_path),
            workspace_dir=str(workspace),
        ),
        diagnostic=lambda _: None,
        make_folders=lambda root, parts: None,
        harness_version="1.0.0a3",
    )
    rig = Rig(adapter, runner, tracker, binding, [])
    rig.open_turn()
    return rig, workspace


def test_a_windows_harness_path_still_runs_from_a_posix_shell(tmp_path: Path, binding) -> None:
    """CI on Windows, #71: Claude Code there runs Git Bash, and its harness command names
    `D:\\…\\harness.py`. The guard's own quote removal must not be the one the harness
    command is read with: it dropped the backslashes, and the entry point was refused."""
    harness = "D:\\a\\plugin\\harness.py"
    rig, _ = _rig_over(tmp_path, binding, (), harness=harness)
    request = main_thread("PreToolUse", tool_name="Bash", tool_use_id="r", tool_input={
        "command": f"python3 {harness} resolve-step --workflow-slug strategic-themes",
        "description": "resolve"})
    reason = _specific(rig.fire(request))["permissionDecisionReason"]
    assert reason.startswith(f"{HARNESS_RESULT} (resolve-step)"), reason


def _shell_in(folder: Path, command: str) -> dict:
    return {**main_thread("PreToolUse", tool_name="Bash", tool_use_id="toolu_in",
                          tool_input={"command": command}), "cwd": str(folder)}


def test_a_digit_ending_a_file_name_is_no_descriptor(tmp_path: Path, binding) -> None:
    """`rm report2>/dev/null` deletes `report2`: the `2` is the file's, so the guard checks
    `report2`, which exists in the workspace, not `report`."""
    rig, workspace = _rig_over(tmp_path, binding, ("report2",))
    assert "'report2'" in _deny_reason(rig.fire(_shell_in(workspace, "rm report2>/dev/null")))
    assert rig.fire(_shell_in(workspace, "rm scratch2>/dev/null")) is None


# Windows forbids `>` in a file name: there, a quoted `&` and `;` make the same case.
_QUOTED_NAMES = ["report&1;backup"] + ([] if os.name == "nt" else ["report>&1;backup"])


@pytest.mark.parametrize("name", _QUOTED_NAMES)
def test_a_quoted_name_is_never_cut_by_an_operator_inside_it(
    tmp_path: Path, binding, name: str
) -> None:
    """Second review of #71: `rm 'report>&1;backup'` deletes the file of that name, so the
    `>&1` inside the quotes is text, not merged output to discard; nor is a quoted `&` or
    `;` a control operator."""
    rig, workspace = _rig_over(tmp_path, binding, (name,))
    assert f"'{name}'" in _deny_reason(rig.fire(_shell_in(workspace, f"rm '{name}'")))


@pytest.mark.parametrize(
    "command",
    ["rm 'quarterly report'>/dev/null", "rm 'quarterly report'", "rm quarterly\\ report",
     'rm "quarterly report" 2>&1', 'rm quarterly" "report>/dev/null',
     "rm quarterly\\ re\\\nport>/dev/null"],
)
def test_a_quoted_operand_counts_whole(tmp_path: Path, binding, command: str) -> None:
    """Fourth review of #71: a quoted name with a blank is one operand. Its parts,
    `quarterly` and `report`, name nothing; the file `quarterly report` does."""
    rig, workspace = _rig_over(tmp_path, binding, ("quarterly report",))
    assert "'quarterly report'" in _deny_reason(rig.fire(_shell_in(workspace, command)))
    if "\\" not in command:  # a part ending in `\` reads as a path, as it did on main
        assert rig.fire(_shell_in(workspace, command.replace("quarterly", "yearly"))) is None


@pytest.mark.parametrize("command", ["rm re\\\nport>/dev/null", "rm re\\\nport"])
def test_a_line_continuation_joins_the_word(tmp_path: Path, binding, command: str) -> None:
    """Fifth review of #71: bash joins `re\\<LF>port` into `report`, which main denied.
    The reader had split it into `re` and `port`, two names that do not exist."""
    rig, workspace = _rig_over(tmp_path, binding, ("report",))
    assert "'report'" in _deny_reason(rig.fire(_shell_in(workspace, command)))


def test_a_control_operator_ends_the_operand_before_it(tmp_path: Path, binding) -> None:
    """Third review of #71: `rm report;echo>/dev/null` deletes `report`. Read as one word,
    `report;echo` named no file; main had denied it, its `/` taken for a path."""
    rig, workspace = _rig_over(tmp_path, binding, ("report",))
    reason = _deny_reason(rig.fire(_shell_in(workspace, "rm report;echo>/dev/null")))
    assert "'report'" in reason


@pytest.mark.parametrize("operator", [">", "2>", ">>"])
def test_a_line_continuation_after_an_operator_leaves_the_target_to_come(
    tmp_path: Path, binding, operator: str
) -> None:
    """Seventh review of #71: bash drops `\\<LF>`, so `echo changed >\\<LF> new.md` writes
    new.md, which main denied. The continuation had been taken for the target."""
    rig, workspace = _rig_over(tmp_path, binding, ())
    command = f"echo changed {operator}\\\n new.md"
    assert "'new.md'" in _deny_reason(rig.fire(_shell_in(workspace, command)))


def test_a_hash_inside_a_parameter_expansion_opens_no_comment(
    tmp_path: Path, binding
) -> None:
    """Seventh review of #71: `echo ${UNSET:- #}; rm report` deletes `report`, which main
    denied; the `#` had been read as a comment. After the expansion, `#` opens one."""
    rig, workspace = _rig_over(tmp_path, binding, ("report",))
    command = "echo ${UNSET:- #}; rm report>/dev/null"
    assert "'report'" in _deny_reason(rig.fire(_shell_in(workspace, command)))
    assert rig.fire(_shell_in(workspace, "echo ${x:-'}'} #; rm report")) is None
    assert rig.fire(_shell_in(workspace, "echo ${x:->new.md}")) is None


@pytest.mark.parametrize(
    "command",
    [
        "(rm report)2>/dev/null",
        "echo $(rm report)2>/dev/null",
        "echo `rm report`2>/dev/null",
        "$( (rm report)2>/dev/null )",
    ],
)
def test_a_subshell_or_a_substitution_ends_its_operand_at_the_paren(
    tmp_path: Path, binding, command: str
) -> None:
    """Sixth review of #71: `(rm report)2>/dev/null` deletes `report`, which main denied.
    Read as `report)2`, it named no file, and the `>/dev/null` left was harmless."""
    rig, workspace = _rig_over(tmp_path, binding, ("report",))
    assert "'report'" in _deny_reason(rig.fire(_shell_in(workspace, command)))
    assert rig.fire(_shell_in(workspace, command.replace("rm report", "cat scratch"))) is None


@pytest.mark.parametrize(
    "command",
    [
        'sh -c "rm -rf workspace/portfolio"',
        "python3 - <<'EOF'\npath = 'workspace/portfolio/x.md'\nEOF",
        "python3 - <<EOF\npath = 'workspace/portfolio/x.md'\nEOF",
    ],
)
def test_a_name_inside_a_quoted_string_or_a_script_still_counts(
    tmp_path: Path, binding, command: str
) -> None:
    """Words are read whole now, quotes included: a quoted string or a here-document script
    naming the workspace is still denied, word by word, as before."""
    rig, _ = _rig_over(tmp_path, binding, ())
    assert "'workspace/portfolio" in _deny_reason(rig.fire(_shell_in(tmp_path, command)))
