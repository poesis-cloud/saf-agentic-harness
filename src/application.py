"""The composition root: build the object graph, then dispatch argv to one command."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from types import MappingProxyType
from typing import Any, Iterable, Mapping, NoReturn, Sequence

from commands.check_step_artifact_command import CheckStepArtifactCommand
from commands.check_step_authorization_command import CheckStepAuthorizationCommand
from commands.check_step_postconditions_command import CheckStepPostconditionsCommand
from commands.check_step_preconditions_command import CheckStepPreconditionsCommand
from commands.command import Command
from commands.end_session_command import EndSessionCommand
from commands.resolve_step_command import ResolveStepCommand
from commands.resolve_step_instructions_command import ResolveStepInstructionsCommand
from commands.resolve_step_model_command import ResolveStepModelCommand
from commands.resolve_step_skills_command import ResolveStepSkillsCommand
from commands.resolve_workflow_instructions_command import (
    ResolveWorkflowInstructionsCommand,
)
from commands.resolve_workflow_skills_command import ResolveWorkflowSkillsCommand
from commands.start_session_command import StartSessionCommand
from config.access_control_list import AccessControlList
from config.artifact_node import ArtifactNode
from config.config_loader import ConfigLoader
from config.folder_node import FolderNode
from config.framework_layout import FrameworkLayout
from config.harness_requirement import HarnessRequirement
from config.workflow_catalog import WorkflowCatalog
from config.workspace_layout import WorkspaceLayout
from config.workspace_marker import WorkspaceMarker
from errors import ConfigurationError, InquiryError
from harness_version import HARNESS_VERSION
from services.checking.condition_evaluator import ConditionEvaluator
from services.checking.step_artifact_checker import StepArtifactChecker
from services.checking.step_authorization_checker import StepAuthorizationChecker
from services.checking.step_postcondition_checker import StepPostconditionChecker
from services.checking.step_precondition_checker import StepPreconditionChecker
from services.context_resolution.step_instruction_resolver import (
    StepInstructionResolver,
)
from services.context_resolution.step_skill_resolver import StepSkillResolver
from services.context_resolution.workflow_instruction_resolver import (
    WorkflowInstructionResolver,
)
from services.context_resolution.workflow_skill_resolver import WorkflowSkillResolver
from services.model_resolution.step_model_resolver import StepModelResolver
from services.session_lifecycle.session_lifecycle import SessionLifecycle
from services.step_resolution.step_resolver import StepResolver
from stores.artifact_store.artifact_store import ArtifactStore
from stores.session_log_store.session_log_store import SessionLogStore
from utils.clock import Clock
from utils.env_loader import EnvLoader
from utils.named_file import index_unique_stems
from utils.schema_validator import SchemaValidator
from utils.yaml_loader import YamlLoader

_CONTRACTS_DIR = Path(__file__).resolve().parent.parent / "contracts"
_HARNESS_ENTRY = Path(__file__).resolve().parent.parent / "harness.py"
_FRAMEWORK_ANCHOR = "FRAMEWORK_DIR"
_ARTIFACT_SCHEMA_SUFFIX = ".artifact.schema.json"
_SKILL_SUFFIX = ".skill.md"
_INSTRUCTION_SUFFIX = ".instructions.md"
_EXIT_OK = 0
_EXIT_INVALID_INQUIRY = 1
_EXIT_USAGE = 2
_EXIT_CONFIGURATION = 3
_EXIT_SYSTEM = 4

# The function-specific flags each command's `in` object carries, beside the shared
# session attribution pair: (flag spellings, contract property, set-valued).
_FUNCTION_ARGUMENTS: Mapping[str, tuple[tuple[tuple[str, ...], str, bool], ...]] = (
    MappingProxyType(
        {
            "start-session": ((("--agent",), "agent", False),),
            "resolve-step": ((("--workflow-slug",), "workflowSlug", False),),
            "check-step-authorization": (
                (("--artifact-path",), "artifactPath", False),
                (("--action",), "action", False),
            ),
            "check-step-artifact": ((("--artifact-path",), "artifactPaths", True),),
        }
    )
)


class _InquiryArgumentParser(argparse.ArgumentParser):
    """Turn an unparsable invocation into the exit plane's `invalid-inquiry`.

    Spec (Outcomes rule 4): arguments that never reach an inquiry can produce no
    contract-valid report, so they surface exactly like a contract-validation failure
    rather than as argparse's own process exit.
    """

    def error(self, message: str) -> NoReturn:
        """Raise instead of exiting the process."""
        raise InquiryError("invalid-inquiry", f"{self.prog}: {message}", False)


def _parse_inquiry_arguments(function: str, flags: Sequence[str]) -> dict[str, Any]:
    """Read one invocation's flags into the function's JSON `in` object."""
    # No abbreviation: a prefix of a flag is an undeclared second spelling of a
    # contract property, and the contracts declare exactly one name for each.
    parser = _InquiryArgumentParser(
        prog=f"harness.py {function}", add_help=False, allow_abbrev=False
    )
    parser.add_argument("--session-id", dest="sessionId")
    parser.add_argument("--parent-session-id", dest="parentSessionId")
    for spellings, property_name, set_valued in _FUNCTION_ARGUMENTS.get(function, ()):
        parser.add_argument(
            *spellings,
            dest=property_name,
            action="append" if set_valued else "store",
        )
    parsed = vars(parser.parse_args(list(flags)))
    return {name: value for name, value in parsed.items() if value is not None}


def _iter_artifact_slugs(nodes: Iterable[ArtifactNode | FolderNode]) -> Iterable[str]:
    """Walk the workspace blueprint, answering every artifact slug it binds."""
    for node in nodes:
        if isinstance(node, FolderNode):
            yield from _iter_artifact_slugs(node.children)
        else:
            yield node.artifact


def _require_framework_agent(acl: AccessControlList, actor: str, workflow: str) -> None:
    """Enforce that a workflow's declared agent exists in the access control list."""
    if not acl.is_framework_agent(actor):
        raise ConfigurationError(
            "unknown-actor",
            f"Workflow '{workflow}' names agent '{actor}', which the access control "
            "list never declares.",
            False,
        )


def _require_known_writers(acl: AccessControlList, marker: WorkspaceMarker) -> None:
    """Enforce that every writer the marker names is an agent of the framework.

    Spec (Configuration plane): the marker's `writers` are framework agents; a name the
    access control list never declares would grant nobody, silently.
    """
    for repository in marker.code_repositories:
        unknown = sorted(name for name in repository.writers if not acl.is_framework_agent(name))
        if unknown:
            raise ConfigurationError(
                "unknown-actor",
                f"Workspace marker: code repository '{repository.slug}' names writers the "
                f"access control list never declares: {', '.join(unknown)}.",
                False,
            )


def _require_refs_resolve(
    workflow: str,
    skills: Sequence[str],
    instructions: Sequence[str],
    skill_files: Mapping[str, Path],
    instruction_files: Mapping[str, Path],
) -> None:
    """Enforce that every instruction and skill ref resolves to a framework file."""
    for slug in skills:
        if slug not in skill_files:
            raise ConfigurationError(
                "unresolved-context-ref",
                f"Workflow '{workflow}' references '{slug}', which resolves to no "
                f"skill file '{slug}{_SKILL_SUFFIX}'.",
                False,
            )
    for slug in instructions:
        if slug not in instruction_files:
            raise ConfigurationError(
                "unresolved-context-ref",
                f"Workflow '{workflow}' references '{slug}', which resolves to no "
                f"instruction file '{slug}{_INSTRUCTION_SUFFIX}'.",
                False,
            )


def _resolve_artifact_schemas(
    layout: FrameworkLayout,
    workspace_layout: WorkspaceLayout,
    catalog: WorkflowCatalog,
) -> Mapping[str, Path]:
    """Resolve every declared artifact slug to its schema file, fail-fast."""
    slugs = set(_iter_artifact_slugs(workspace_layout.nodes))
    slugs.update(
        step.artifact for workflow in catalog.workflows.values() for step in workflow.steps
    )
    schema_files = index_unique_stems(layout.schemas_dir, _ARTIFACT_SCHEMA_SUFFIX)
    schemas: dict[str, Path] = {}
    for slug in sorted(slugs):
        path = schema_files.get(slug)
        if path is None:
            raise ConfigurationError(
                "unresolved-artifact-schema",
                f"Artifact slug '{slug}' resolves to no artifact schema "
                f"'{slug}{_ARTIFACT_SCHEMA_SUFFIX}'.",
                False,
            )
        schemas[slug] = path
    return MappingProxyType(schemas)


def _require_compatible_harness(requirement: HarnessRequirement) -> None:
    """Refuse a framework whose `require` excludes the installed harness version.

    Spec (core, Harness compatibility): configuration validity, so it fails the load
    before any function runs (exit 3).
    """
    if not requirement.admits(HARNESS_VERSION):
        raise ConfigurationError(
            "incompatible-harness",
            f"requires harness {requirement.require}; installed {HARNESS_VERSION}",
            False,
        )


def _require_coherent_configuration(
    layout: FrameworkLayout,
    acl: AccessControlList,
    catalog: WorkflowCatalog,
) -> None:
    """Enforce the coherence rules that span several configuration sources.

    Spec (Internal validation): the cross-configuration coherence rules — workflow
    actors exist in the ACL, instruction/skill refs resolve to files in the framework
    layout — are enforced at the fail-fast load, before any function runs. The rule
    that capability tags belong to the model catalog's vocabulary needs no check here:
    steps and profiles reference ONE shared `capabilities` definition, so the config
    boundary's own contract validation already enforces it.
    """
    skill_files = index_unique_stems(layout.skills_dir, _SKILL_SUFFIX)
    instruction_files = index_unique_stems(layout.instructions_dir, _INSTRUCTION_SUFFIX)
    for workflow in catalog.workflows.values():
        _require_framework_agent(acl, workflow.facilitator, workflow.slug)
        _require_refs_resolve(
            workflow.slug,
            workflow.skills,
            workflow.instructions,
            skill_files,
            instruction_files,
        )
        for step in workflow.steps:
            _require_framework_agent(acl, step.actor, workflow.slug)
            _require_refs_resolve(
                workflow.slug,
                step.skills,
                step.instructions,
                skill_files,
                instruction_files,
            )


class Application:
    """Build the harness object graph once, then dispatch one invocation.

    Spec (`application`): the single composition root, above every package — it builds
    every configuration dataclass through `ConfigLoader` (fail-fast) and wires the
    object graph, then dispatches `argv` to one command. Only `ConfigurationError`
    escapes: no function exists yet to report through.
    """

    def __init__(
        self,
        framework_root: str | Path,
        config_loader: ConfigLoader | None = None,
        schema_validator: SchemaValidator | None = None,
    ) -> None:
        """Load every configuration view fail-fast and wire the twelve commands."""
        validator = schema_validator or SchemaValidator.compile_contracts(
            sorted(_CONTRACTS_DIR.rglob("*.schema.json"))
        )
        loader = config_loader or ConfigLoader(EnvLoader(), YamlLoader(), validator)

        layout = loader.load_framework_layout(framework_root)
        _require_compatible_harness(loader.load_harness_requirement(framework_root))
        acl = loader.load_access_control_list(framework_root)
        profiles = loader.load_model_profiles(framework_root)
        workspace_layout = loader.load_workspace_layout(framework_root)
        workspace_marker = loader.load_workspace_marker(framework_root)
        catalog = loader.load_workflow_catalog(framework_root)
        _require_coherent_configuration(layout, acl, catalog)
        _require_known_writers(acl, workspace_marker)
        artifact_schemas = _resolve_artifact_schemas(layout, workspace_layout, catalog)

        session_log_store = SessionLogStore(
            layout.workspace_dir, schema_validator=validator
        )
        artifact_store = ArtifactStore(
            layout.workspace_dir, artifact_schemas, workspace_layout
        )
        clock = Clock()
        lifecycle = SessionLifecycle(session_log_store, acl, artifact_store, clock)
        evaluator = ConditionEvaluator(artifact_store)

        commands: tuple[Command, ...] = (
            StartSessionCommand(lifecycle, validator),
            EndSessionCommand(lifecycle, validator),
            ResolveWorkflowInstructionsCommand(
                WorkflowInstructionResolver(catalog, session_log_store, clock), validator
            ),
            ResolveWorkflowSkillsCommand(
                WorkflowSkillResolver(catalog, session_log_store, clock), validator
            ),
            ResolveStepCommand(
                StepResolver(
                    session_log_store,
                    catalog,
                    clock,
                    harness_invocation=_find_harness_invocation(),
                    recovery_environment=_render_layout_environment(layout),
                ),
                validator,
            ),
            ResolveStepModelCommand(
                StepModelResolver(session_log_store, catalog, profiles, clock), validator
            ),
            CheckStepPreconditionsCommand(
                StepPreconditionChecker(
                    evaluator, session_log_store, catalog, artifact_store, clock
                ),
                validator,
            ),
            CheckStepAuthorizationCommand(
                StepAuthorizationChecker(
                    session_log_store,
                    acl,
                    workspace_layout,
                    artifact_store,
                    clock,
                    workspace_marker=workspace_marker,
                ),
                validator,
            ),
            CheckStepArtifactCommand(
                StepArtifactChecker(
                    session_log_store, artifact_store, clock, workspace_marker=workspace_marker
                ),
                validator,
            ),
            ResolveStepInstructionsCommand(
                StepInstructionResolver(catalog, session_log_store, clock), validator
            ),
            ResolveStepSkillsCommand(
                StepSkillResolver(catalog, session_log_store, clock), validator
            ),
            CheckStepPostconditionsCommand(
                StepPostconditionChecker(
                    evaluator, session_log_store, catalog, artifact_store, clock
                ),
                validator,
            ),
        )
        self._commands: Mapping[str, Command] = MappingProxyType(
            {command.FUNCTION: command for command in commands}
        )

    def list_functions(self) -> tuple[str, ...]:
        """Answer the harness functions this application exposes as commands."""
        return tuple(sorted(self._commands))

    def dispatch_command(self, argv: Sequence[str]) -> int:
        """Dispatch one invocation to its command, rendering the report it answers.

        Spec (Outcomes rule 4): an inquiry its own contract rejects produces no report
        — it surfaces here, at the command exit plane, with stderr and a nonzero exit.
        No exception crosses this boundary: a failure no service classified is the
        environment failing — it surfaces on the same plane as `system-error`.
        """
        arguments = list(argv)
        if not arguments:
            return _refuse("harness: no function named; expected one of "
                           f"{', '.join(self.list_functions())}", _EXIT_USAGE)
        function, flags = arguments[0], arguments[1:]
        command = self._commands.get(function)
        if command is None:
            return _refuse(
                f"harness: '{function}' is no harness function; expected one of "
                f"{', '.join(self.list_functions())}",
                _EXIT_USAGE,
            )
        try:
            inquiry = command.parse_inquiry(_parse_inquiry_arguments(function, flags))
        except InquiryError as failure:
            return _refuse(f"harness: {failure.code}: {failure.message}", _EXIT_INVALID_INQUIRY)
        try:
            rendered = _render_report(command.execute_function(inquiry).to_dict())
        except Exception as failure:  # noqa: BLE001 — the command boundary backstop
            return _refuse(
                f"harness: system-error: {function} failed unexpectedly: "
                f"{type(failure).__name__}: {failure}",
                _EXIT_SYSTEM,
            )
        sys.stdout.write(rendered + "\n")
        return _EXIT_OK


def _render_layout_environment(layout: FrameworkLayout) -> Mapping[str, str]:
    """Answer the effective `FRAMEWORK_*` layout as absolute paths.

    The advisory recovery command of `workflow-instance-busy` sets them, so an
    `end-session` run from another terminal targets the same configuration and session
    logs as the hooks did — process overrides (e.g. an installer's workspace) included.
    """
    return {
        "FRAMEWORK_DIR": str(layout.framework_dir),
        "FRAMEWORK_AGENTS_DIR": str(layout.agents_dir),
        "FRAMEWORK_ARTIFACTS_DIR": str(layout.artifacts_dir),
        "FRAMEWORK_SKILLS_DIR": str(layout.skills_dir),
        "FRAMEWORK_TEMPLATES_DIR": str(layout.templates_dir),
        "FRAMEWORK_WORKFLOWS_DIR": str(layout.workflows_dir),
        "FRAMEWORK_INSTRUCTIONS_DIR": str(layout.instructions_dir),
        "FRAMEWORK_WORKSPACE_DIR": str(layout.workspace_dir),
    }


def _find_harness_invocation() -> tuple[str, str] | None:
    """Answer the installed interpreter and `harness.py`, when this install has one.

    Only the advisory recovery command of `workflow-instance-busy` uses it.
    """
    entry = _HARNESS_ENTRY
    if not sys.executable or not entry.is_file():
        return None
    return sys.executable, str(entry)


def _render_report(report: Mapping[str, Any]) -> str:
    """Render one report exactly as the journal persists it, byte for byte."""
    return json.dumps(report, ensure_ascii=False, separators=(",", ":"))


def _refuse(message: str, exit_code: int) -> int:
    """Surface a refusal at the command exit plane: stderr, nonzero, no report."""
    print(message, file=sys.stderr)
    return exit_code


def main(argv: Sequence[str] | None = None) -> int:
    """Run one harness command against the framework the environment anchors."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    framework_root = os.environ.get(_FRAMEWORK_ANCHOR)
    if not framework_root:
        return _refuse(
            f"harness: {_FRAMEWORK_ANCHOR} is unset; it anchors the framework layout.",
            _EXIT_USAGE,
        )
    try:
        application = Application(framework_root)
    except ConfigurationError as failure:
        return _refuse(
            f"harness: {failure.status}: {failure.code}: {failure.message}",
            _EXIT_CONFIGURATION,
        )
    return application.dispatch_command(arguments)


__all__ = ["Application", "main"]
