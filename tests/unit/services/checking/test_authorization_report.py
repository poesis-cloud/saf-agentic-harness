"""Unit tests for `AuthorizationReport` — function 8's result type."""

from __future__ import annotations

from services.checking import Authorization, AuthorizationReport
from stores.session_log_store import Context, Error, Outcome
from write_boundary_fixtures import list_contract_violations

CONTEXT = Context(
    function="check-step-authorization",
    session_id="01j9xqr7t3",
    parent_session_id="01j9xq0f2m",
    workflow_instance_id="verification-01J9XQ",
)
AUTHORIZATION = Authorization(
    actor="qa-engineer",
    artifact_path="portfolio/epics/epic-payments.md",
    action="update",
    resource="epic",
)


class TestAuthorizationReport:
    def test_renders_the_worked_examples_denied_report(self) -> None:
        """Spec (function 8, worked example): the `denied` report carries the
        envelope plus the `authorization` object whose `failureMessage` names the
        missing privilege."""
        report = AuthorizationReport(
            context=CONTEXT,
            outcome=Outcome(status="denied"),
            authorization=Authorization(
                actor=AUTHORIZATION.actor,
                artifact_path=AUTHORIZATION.artifact_path,
                action=AUTHORIZATION.action,
                resource=AUTHORIZATION.resource,
                failure_message="missing privilege: update epic",
            ),
        )

        rendered = report.to_dict()

        assert rendered["outcome"] == {"status": "denied"}
        assert rendered["authorization"]["resource"] == "epic"
        assert list_contract_violations(report) == ()

    def test_renders_an_allowed_report_under_its_own_contract(self) -> None:
        """Spec (Report identity rule): the rendered report IS the contract object —
        the `allowed` branch requires `authorization` without a failure message."""
        report = AuthorizationReport(
            context=CONTEXT,
            outcome=Outcome(status="allowed"),
            authorization=AUTHORIZATION,
        )

        assert list_contract_violations(report) == ()

    def test_an_allow_in_a_code_repository_names_it_under_the_contract(self) -> None:
        """Spec (function 8, invariant 9): the `allowed` branch takes `repository` in
        place of `resource`, and a deny there names the repository too."""
        for status, failure in (("allowed", None), ("denied", "not one of its writers")):
            report = AuthorizationReport(
                context=CONTEXT,
                outcome=Outcome(status=status),
                authorization=Authorization(
                    actor="software-engineer",
                    artifact_path="/work/frontend/src/map.ts",
                    action="update",
                    repository="frontend",
                    failure_message=failure,
                ),
            )

            assert list_contract_violations(report) == ()

    def test_an_allow_naming_neither_a_resource_nor_a_repository_breaks_the_contract(
        self,
    ) -> None:
        """Spec (function 8, invariants 2 and 9): every allow is about a resolved
        resource or an attached code repository."""
        report = AuthorizationReport(
            context=CONTEXT,
            outcome=Outcome(status="allowed"),
            authorization=Authorization(
                actor="software-engineer", artifact_path="/elsewhere/x.ts", action="create"
            ),
        )

        assert list_contract_violations(report) != ()

    def test_omits_the_authorization_property_on_an_error_outcome(self) -> None:
        """Spec (Outcomes rule 1): an error outcome carries the error detail and no
        function payload — the output contract's error branch never evaluates
        `authorization`, and `unevaluatedProperties: false` forbids it."""
        report = AuthorizationReport(
            context=CONTEXT,
            outcome=Outcome(
                status="state-error",
                error=Error(
                    code="session-unregistered",
                    message="Session 's1' carries no registration naming its agent.",
                    retryable=False,
                ),
            ),
        )

        assert "authorization" not in report.to_dict()
        assert list_contract_violations(report) == ()
