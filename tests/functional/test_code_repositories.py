"""Functional tests for attached code repositories (core spec, function 8 invariant 9,
function 9 invariant 6, Configuration plane).

The team attaches a code repository in the workspace marker it commits. Each test drives
the assembled harness through the real command entry point: an agent the marker names
writes there during an in-flight step, journaled; the harness neither locks, validates,
commits nor reverts that file; every other write there is denied.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Callable

import pytest

from errors import ConfigurationError
from functional_fixtures import (
    FunctionalHarness,
    assert_contract_round_trip,
    assert_journal_contract,
    run_git,
)
from write_boundary_rig import (
    EPIC_REF,
    build_write_boundary_harness,
    commit_write,
    epic_markdown,
    open_session,
    stage_write,
)

AUTHORIZE = "check-step-authorization"
SETTLE = "check-step-artifact"
MARKER_REF = ".saf/workspace.yaml"

HarnessBuilder = Callable[..., FunctionalHarness]


def _attach(harness: FunctionalHarness, writers: str = "[builder]") -> Path:
    """Clone a code repository beside the workspace and attach it in the marker."""
    clone = harness.workspace_dir.parent / "frontend"
    subprocess.run(("git", "init", "-q", str(clone)), check=True)
    commit_write(
        harness,
        MARKER_REF,
        "framework: poesis-saf-fixture-agentic-organization\n"
        "root: portfolio\n"
        "codeRepositories:\n"
        "  - slug: frontend\n"
        "    path: ../frontend\n"
        "    governed: false\n"
        f"    writers: {writers}\n",
    )
    return clone


@pytest.fixture()
def harness(build_harness: HarnessBuilder) -> FunctionalHarness:
    return build_write_boundary_harness(build_harness)


class TestAttachedCodeRepositories:
    def test_a_writer_in_a_step_writes_the_clone_and_the_harness_commits_nothing_there(
        self, harness: FunctionalHarness
    ) -> None:
        """Invariant 9: allowed naming the repository, journaled, no lock. Function 9,
        invariant 6: the code file is left out of the set — `valid`, nothing committed,
        the file untouched."""
        clone = _attach(harness)
        session = open_session(harness, "builder-session", "builder")
        target = clone / "src" / "maps" / "map.spec.ts"

        run = harness.invoke(AUTHORIZE, sessionId=session, artifactPath=str(target), action="create")

        report = assert_contract_round_trip(harness, run)
        assert report["outcome"] == {"status": "allowed"}
        assert report["authorization"] == {
            "actor": "builder",
            "artifactPath": target.as_posix(),
            "action": "create",
            "repository": "frontend",
        }
        assert assert_journal_contract(harness, session)[-1]["report"] == report
        assert run_git(harness.workspace_dir, "for-each-ref", "refs/harness/locks") == ""

        target.parent.mkdir(parents=True)
        target.write_text("it('shows the map', () => {});\n", encoding="utf-8")
        settled = harness.invoke(SETTLE, sessionId=session, artifactPaths=[str(target)])

        settled_report = assert_contract_round_trip(harness, settled)
        assert settled_report["outcome"] == {"status": "valid"}
        assert (settled_report["commitId"], settled_report["committedPaths"]) == (None, [])
        assert target.read_text(encoding="utf-8") == "it('shows the map', () => {});\n"

    def test_an_artifact_and_a_code_file_in_one_set_commit_only_the_artifact(
        self, harness: FunctionalHarness
    ) -> None:
        clone = _attach(harness)
        session = open_session(harness, "builder-session", "builder")
        code = clone / "map.ts"
        for path in (EPIC_REF, str(code)):
            run = harness.invoke(AUTHORIZE, sessionId=session, artifactPath=path, action="create")
            assert run.status == "allowed", run.stdout
        stage_write(harness, EPIC_REF, epic_markdown("checkout", "draft"))
        code.write_text("export {};\n", encoding="utf-8")

        settled = harness.invoke(SETTLE, sessionId=session, artifactPaths=[EPIC_REF, str(code)])

        report = assert_contract_round_trip(harness, settled)
        assert report["outcome"] == {"status": "valid"}
        assert report["committedPaths"] == [EPIC_REF]

    def test_an_agent_the_marker_does_not_name_is_denied_there(
        self, harness: FunctionalHarness
    ) -> None:
        clone = _attach(harness)
        session = open_session(harness, "reviewer-session", "reviewer")

        run = harness.invoke(
            AUTHORIZE, sessionId=session, artifactPath=str(clone / "map.ts"), action="update"
        )

        report = assert_contract_round_trip(harness, run)
        assert report["outcome"] == {"status": "denied"}
        assert report["authorization"]["repository"] == "frontend"
        assert "not one of its writers (builder)" in report["authorization"]["failureMessage"]

    def test_a_writer_outside_an_in_flight_step_is_denied_there(
        self, harness: FunctionalHarness
    ) -> None:
        clone = _attach(harness, writers="[builder, orchestrator]")
        harness.invoke("start-session", sessionId="turn-session", agent="orchestrator")

        run = harness.invoke(
            AUTHORIZE, sessionId="turn-session", artifactPath=str(clone / "map.ts"), action="create"
        )

        assert run.status == "denied"
        assert "no step in flight" in run.report["authorization"]["failureMessage"]

    def test_a_path_outside_the_workspace_and_the_clone_stays_denied(
        self, harness: FunctionalHarness
    ) -> None:
        clone = _attach(harness)
        session = open_session(harness, "builder-session", "builder")

        run = harness.invoke(
            AUTHORIZE,
            sessionId=session,
            artifactPath=str(clone.parent / "elsewhere" / "notes.md"),
            action="create",
        )

        assert run.status == "denied"
        assert "unresolvable resource" in run.report["authorization"]["failureMessage"]

    def test_a_writer_the_access_control_list_never_declares_fails_every_call(
        self, harness: FunctionalHarness
    ) -> None:
        """Configuration plane: fail fast at initialization, like any other source."""
        _attach(harness, writers="[builder, ghost-writer]")

        with pytest.raises(ConfigurationError) as refused:
            harness.invoke("start-session", sessionId="builder-session", agent="builder")

        assert refused.value.code == "unknown-actor"
        assert "ghost-writer" in refused.value.message
