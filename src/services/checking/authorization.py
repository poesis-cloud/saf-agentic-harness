"""Function 8's decision detail: who wrote what, and why it was refused."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Authorization:
    """Carry one write's authorization decision over its resolved resource.

    Spec (function 8, Classes): the `Authorization` carries `actor`,
    `artifactPath`, `action`, `resource`, and the failure message — the actor
    derived from the registered session (invariant 1) and the resource from the
    write path (invariant 2), never either from the inquiry.
    """

    actor: str
    artifact_path: str
    action: str
    resource: str | None = None
    failure_message: str | None = None
    repository: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Render the contract `authorization` object with its camelCase keys.

        The `allowed` branch forbids `failureMessage` and requires `resource`, or
        `repository` for a path in an attached code repository (invariant 9), which
        resolves to no resource; a deny whose cause is that no resource resolves
        renders none.
        """
        rendered: dict[str, Any] = {
            "actor": self.actor,
            "artifactPath": self.artifact_path,
            "action": self.action,
        }
        if self.resource is not None:
            rendered["resource"] = self.resource
        if self.failure_message is not None:
            rendered["failureMessage"] = self.failure_message
        if self.repository is not None:
            rendered["repository"] = self.repository
        return rendered


__all__ = ["Authorization"]
