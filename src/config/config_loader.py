"""Parse, contract-validate, and semantically check every configuration source."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import MappingProxyType
from typing import Any, Iterator, Mapping, Sequence

import celpy

from config.access_control_list import AccessControlList
from config.condition_type_checker import ConditionTypeChecker
from config.artifact_node import ArtifactNode
from config.code_repository import CodeRepository
from config.folder_node import FolderNode
from config.framework_layout import FrameworkLayout
from config.harness_requirement import HarnessRequirement
from config.model_profile import ModelProfile
from config.model_profiles import ModelProfiles
from config.privilege import Privilege
from config.state_condition import StateCondition
from config.step import Step
from config.step_condition import StepCondition
from config.workflow import Workflow
from config.workflow_catalog import WorkflowCatalog
from config.workspace_layout import WorkspaceLayout, paths_can_collide
from config.workspace_marker import WorkspaceMarker
from errors import ConfigurationError
from utils.env_loader import EnvLoader
from utils.named_file import index_unique_stems
from utils.schema_validator import SchemaValidator
from utils.yaml_loader import YamlLoader

_ENV_FILENAME = ".env"
_CONF_DIR_NAME = "conf"
_ACCESS_CONTROL_LIST_FILENAME = "access-control-list.conf.yaml"
_MODEL_PROFILES_FILENAME = "model-profiles.conf.yaml"
_WORKSPACE_FILENAME = "workspace.conf.yaml"
_HARNESS_FILENAME = "harness.conf.yaml"
_WORKFLOW_FILENAME_SUFFIX = ".workflow.conf.yaml"

_ACCESS_CONTROL_LIST_CONTRACT = "gsmarc://saf/contracts/conf/framework/access-control-list.conf/v1"
_MODEL_PROFILES_CONTRACT = "gsmarc://saf/contracts/conf/framework/model-profiles.conf/v1"
_WORKSPACE_CONTRACT = "gsmarc://saf/contracts/conf/framework/workspace.conf/v1"
_WORKFLOW_CONTRACT = "gsmarc://saf/contracts/conf/framework/workflow.conf/v1"
_HARNESS_CONTRACT = "gsmarc://saf/contracts/conf/framework/harness.conf/v1"
_WORKSPACE_MARKER_CONTRACT = "gsmarc://saf/contracts/conf/workspace-marker/v1"
_WORKSPACE_MARKER_PATH = ".saf/workspace.yaml"
_RESERVED_REPOSITORY_SLUGS = frozenset({"logs"})
_CODE_REPOSITORIES_KEY = "codeRepositories"

_FRAMEWORK_DIR_KEY = "FRAMEWORK_DIR"
_REQUIRED_LAYOUT_KEYS = (
    "FRAMEWORK_AGENTS_DIR",
    "FRAMEWORK_ARTIFACTS_DIR",
    "FRAMEWORK_INSTRUCTIONS_DIR",
    "FRAMEWORK_SKILLS_DIR",
    "FRAMEWORK_TEMPLATES_DIR",
    "FRAMEWORK_WORKFLOWS_DIR",
    "FRAMEWORK_WORKSPACE_DIR",
)
_PRECONDITION_KIND = "precondition"
_ARTIFACT_SCHEMA_SUFFIX = ".artifact.schema.json"
_BASE_ARTIFACT_CONTRACT = Path(__file__).resolve().parents[2] / "contracts" / "artifact.schema.json"
_BASE_ARTIFACT_PROPERTIES = tuple(
    json.loads(_BASE_ARTIFACT_CONTRACT.read_text(encoding="utf-8")).get("properties", {})
)


def _to_plain_data(value: Any) -> Any:
    """Thaw loader data into containers jsonschema accepts.

    `YamlLoader` hands out `MappingProxyType`/`tuple`, and jsonschema type-checks with
    `isinstance(value, dict)` / `isinstance(value, list)` — a frozen mapping is neither,
    so every instance is thawed before validation.
    """
    if isinstance(value, Mapping):
        return {str(key): _to_plain_data(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_to_plain_data(item) for item in value]
    return value


def _normalize_slug_refs(value: Any) -> tuple[str, ...]:
    """Normalize a contract's scalar-or-array slug reference into a tuple."""
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    return tuple(str(item) for item in value)


def _map_transitive_predecessors(
    steps: Sequence[Mapping[str, Any]],
) -> dict[str, frozenset[str]]:
    """Map each step to its declared predecessors, directly or through theirs.

    The predecessors are a step's `kind: precondition` `stepCondition`s; the step
    graph is acyclic by the time this runs.
    """
    direct = {
        step["slug"]: tuple(
            condition["step"]
            for condition in step.get("conditions", ())
            if "step" in condition and condition["kind"] == _PRECONDITION_KIND
        )
        for step in steps
    }
    closure: dict[str, frozenset[str]] = {}

    def collect(slug: str) -> frozenset[str]:
        if slug not in closure:
            found: set[str] = set()
            for predecessor in direct.get(slug, ()):
                found.add(predecessor)
                found.update(collect(predecessor))
            closure[slug] = frozenset(found)
        return closure[slug]

    for slug in direct:
        collect(slug)
    return closure


def _read_committed_marker(workspace_dir: Path) -> tuple[Path, str] | None:
    """The workspace's Git top-level and its marker as committed in `HEAD`, if any."""

    def git(*args: str, cwd: Path) -> str | None:
        try:
            completed = subprocess.run(
                ("git", *args),
                cwd=cwd,
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                check=False,
            )
        except OSError:
            return None
        return completed.stdout if completed.returncode == 0 else None

    if not workspace_dir.is_dir():
        return None
    # `HEAD:<path>` names a path from the top-level: one Git call answers most workspaces.
    text = git("show", f"HEAD:{_WORKSPACE_MARKER_PATH}", cwd=workspace_dir)
    if text is None:
        return None
    top = git("rev-parse", "--show-toplevel", cwd=workspace_dir)
    return None if not top or not top.strip() else (Path(top.strip()), text)


def _declares_code_repositories(text: str) -> bool:
    """Whether a line of the marker is the `codeRepositories` key, by the launcher's key
    rules (`parse_marker`): neither blank nor a comment, its key the text before `:`."""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, _ = line.split(" #", 1)[0].partition(":")
        if separator and key.strip() == _CODE_REPOSITORIES_KEY:
            return True
    return False


def _require_separate_clones(repositories: Sequence[CodeRepository], source: str) -> None:
    """Refuse two attached repositories whose clones are one folder, or one inside the other:
    a path there would belong to both, under two lists of writers."""
    reals = [
        (repository.slug, Path(os.path.realpath(repository.clone_dir)))
        for repository in repositories
    ]
    for index, (slug, real) in enumerate(reals):
        for other_slug, other in reals[index + 1 :]:
            if real == other or real in other.parents or other in real.parents:
                raise ConfigurationError(
                    "invalid-workspace-marker",
                    f"Workspace marker '{source}': the clones of code repositories '{slug}' "
                    f"and '{other_slug}' are the same folder, or one lies inside the other.",
                    False,
                )


def _has_cycle(edges: Mapping[str, tuple[str, ...]]) -> bool:
    """Tell whether a directed graph given as node -> successors holds a cycle."""
    visiting: set[str] = set()
    visited: set[str] = set()

    def walk(node: str) -> bool:
        if node in visiting:
            return True
        if node in visited:
            return False
        visiting.add(node)
        for successor in edges.get(node, ()):
            if walk(successor):
                return True
        visiting.discard(node)
        visited.add(node)
        return False

    return any(walk(node) for node in edges)


class ConfigLoader:
    """Build every configuration view fail-fast from its source.

    Spec (Internal validation): `ConfigLoader` parses and contract-validates every source as
    ONE act — an unvalidated parse never escapes — and applies the semantic rules JSON Schema
    cannot express, so no view is constructed from a source that has not passed all of them.
    Cross-configuration coherence (workflow actors exist in the ACL, instruction/skill refs
    resolve to framework files) spans several sources and belongs to the composition root.
    """

    def __init__(
        self,
        env_loader: EnvLoader,
        yaml_loader: YamlLoader,
        schema_validator: SchemaValidator,
    ) -> None:
        """Create the loader over its injected format loaders and contract validator."""
        self._env_loader = env_loader
        self._yaml_loader = yaml_loader
        self._schema_validator = schema_validator

    def load_framework_layout(self, framework_root: str | Path) -> FrameworkLayout:
        """Load the layout environment: every variable present, every path existing."""
        env_path = Path(framework_root) / _ENV_FILENAME
        declared_in_file: Mapping[str, str] = (
            self._env_loader.load_environment(env_path) if env_path.is_file() else {}
        )
        declared = {
            key: value
            for key in (_FRAMEWORK_DIR_KEY, *_REQUIRED_LAYOUT_KEYS)
            if (value := os.environ.get(key, declared_in_file.get(key)))
        }

        missing = tuple(sorted(key for key in _REQUIRED_LAYOUT_KEYS if key not in declared))
        if missing:
            raise ConfigurationError(
                "missing-layout-variable",
                f"Framework layout environment declares no {', '.join(missing)}.",
                False,
            )

        framework_dir = Path(declared.get(_FRAMEWORK_DIR_KEY, env_path.parent)).resolve()
        resolved = {
            key: (framework_dir / declared[key]).resolve() for key in _REQUIRED_LAYOUT_KEYS
        }
        absent = tuple(sorted(key for key, path in resolved.items() if not path.is_dir()))
        if absent:
            raise ConfigurationError(
                "missing-layout-path",
                f"Framework layout points at directories that do not exist: {', '.join(absent)}.",
                False,
            )

        return FrameworkLayout(
            framework_dir=framework_dir,
            agents_dir=resolved["FRAMEWORK_AGENTS_DIR"],
            artifacts_dir=resolved["FRAMEWORK_ARTIFACTS_DIR"],
            schemas_dir=resolved["FRAMEWORK_ARTIFACTS_DIR"],
            skills_dir=resolved["FRAMEWORK_SKILLS_DIR"],
            templates_dir=resolved["FRAMEWORK_TEMPLATES_DIR"],
            workflows_dir=resolved["FRAMEWORK_WORKFLOWS_DIR"],
            instructions_dir=resolved["FRAMEWORK_INSTRUCTIONS_DIR"],
            workspace_dir=resolved["FRAMEWORK_WORKSPACE_DIR"],
        )

    def load_access_control_list(self, framework_root: str | Path) -> AccessControlList:
        """Load the ACL, resolving every actor's roles into one privilege set."""
        conf_dir = self._resolve_conf_dir(framework_root)
        data = self._load_source(
            conf_dir / _ACCESS_CONTROL_LIST_FILENAME, _ACCESS_CONTROL_LIST_CONTRACT
        )

        privileges_by_role = {
            role["slug"]: frozenset(
                Privilege(artifact=privilege["artifact"], action=privilege["action"])
                for privilege in role["privileges"]
            )
            for role in data["roles"]
        }

        grants: dict[str, frozenset[Privilege]] = {}
        for actor in data["actors"]:
            unknown = tuple(sorted(set(actor["roles"]) - set(privileges_by_role)))
            if unknown:
                raise ConfigurationError(
                    "unknown-acl-role",
                    f"ACL actor '{actor['slug']}' references roles no role declares: "
                    f"{', '.join(unknown)}.",
                    False,
                )
            granted: frozenset[Privilege] = frozenset()
            for role_slug in actor["roles"]:
                granted |= privileges_by_role[role_slug]
            grants[actor["slug"]] = granted

        return AccessControlList(grants=MappingProxyType(grants))

    def load_model_profiles(self, framework_root: str | Path) -> ModelProfiles:
        """Load the model catalog, rejecting duplicate profile slugs."""
        conf_dir = self._resolve_conf_dir(framework_root)
        data = self._load_source(conf_dir / _MODEL_PROFILES_FILENAME, _MODEL_PROFILES_CONTRACT)

        seen: set[str] = set()
        for profile in data["modelProfiles"]:
            slug = profile["slug"]
            if slug in seen:
                raise ConfigurationError(
                    "duplicate-model-profile-slug",
                    f"Model catalog declares a duplicate model profile slug '{slug}'.",
                    False,
                )
            seen.add(slug)

        profiles = {
            profile["slug"]: ModelProfile(
                slug=profile["slug"],
                cost_rank=profile["costRank"],
                capabilities=MappingProxyType(
                    {tag: float(score) for tag, score in profile["capabilities"].items()}
                ),
                description=profile.get("description"),
                note=profile.get("note"),
            )
            for profile in data["modelProfiles"]
        }
        return ModelProfiles(profiles=MappingProxyType(profiles))

    def load_workspace_layout(self, framework_root: str | Path) -> WorkspaceLayout:
        """Load the workspace blueprint as a tree of artifact and folder nodes."""
        conf_dir = self._resolve_conf_dir(framework_root)
        data = self._load_source(conf_dir / _WORKSPACE_FILENAME, _WORKSPACE_CONTRACT)
        nodes = tuple(self._build_node(node) for node in data["nodes"])
        self._require_unambiguous_artifact_paths(nodes)
        return WorkspaceLayout(nodes=nodes)

    def load_workspace_marker(self, framework_root: str | Path) -> WorkspaceMarker:
        """Load the code repositories the workspace marker, committed in `HEAD`, attaches.

        Spec (Configuration plane): the marker is the team's source, read from the
        workspace's `HEAD` and validated fail fast — each repository's slug unique,
        neither the marker's `root` nor `logs`, its clone path relative and outside the
        workspace, no clone the same as another's or nested in it. A workspace with no
        committed marker, or whose marker never names `codeRepositories`, attaches
        nothing, and its marker stays the launcher's alone, as before. Whether a clone
        exists is the write's question (function 8, invariant 9), never the load's: a
        member without it still runs every other function.
        """
        workspace_dir = self.load_framework_layout(framework_root).workspace_dir
        located = _read_committed_marker(workspace_dir)
        if located is None or not _declares_code_repositories(located[1]):
            return WorkspaceMarker(workspace_dir=workspace_dir)
        top_level, text = located
        source = f"{top_level / _WORKSPACE_MARKER_PATH} (HEAD)"
        try:
            data = _to_plain_data(self._yaml_loader.parse_json_data(text))
        except Exception as failure:  # the marker's YAML itself does not parse
            raise ConfigurationError(
                "invalid-configuration-source",
                f"Configuration source '{source}' does not parse: {failure}.",
                False,
            ) from failure
        errors = self._schema_validator.validate_instance(_WORKSPACE_MARKER_CONTRACT, data)
        if errors:
            reports = "; ".join(f"{error.path or '/'}: {error.message}" for error in errors)
            raise ConfigurationError(
                "invalid-configuration-source",
                f"Contract schema validation failed for '{source}': {reports}",
                False,
            )
        repositories = tuple(
            self._build_code_repository(entry, data["root"], top_level, source)
            for entry in data.get(_CODE_REPOSITORIES_KEY, ())
        )
        slugs = [repository.slug for repository in repositories]
        duplicated = sorted({slug for slug in slugs if slugs.count(slug) > 1})
        if duplicated:
            raise ConfigurationError(
                "invalid-workspace-marker",
                f"Workspace marker '{source}' attaches the code repository "
                f"'{duplicated[0]}' more than once.",
                False,
            )
        _require_separate_clones(repositories, source)
        return WorkspaceMarker(workspace_dir=workspace_dir, code_repositories=repositories)

    def _build_code_repository(
        self, entry: Mapping[str, Any], root: str, top_level: Path, source: str
    ) -> CodeRepository:
        """Build one attached repository, refusing a reserved slug or a clone in the workspace."""
        slug = entry["slug"]
        if slug == root or slug in _RESERVED_REPOSITORY_SLUGS:
            raise ConfigurationError(
                "invalid-workspace-marker",
                f"Workspace marker '{source}': code repository slug '{slug}' is reserved "
                f"(the workspace root '{root}', or 'logs').",
                False,
            )
        declared: str = entry["path"]
        refusal = ConfigurationError(
            "invalid-workspace-marker",
            f"Workspace marker '{source}': code repository '{slug}' must lie outside "
            f"the workspace, at a path relative to its Git top-level with forward "
            f"slashes, not '{declared}'.",
            False,
        )
        # A root or a drive on any OS (`/x`, `C:x`, `//server/share`) is no relative path:
        # refused by its text, before any file system access could reach a server.
        if (
            PurePosixPath(declared).is_absolute()
            or PureWindowsPath(declared).anchor
            or "\\" in declared
        ):
            raise refusal
        workspace = Path(os.path.realpath(top_level))
        clone_dir = Path(os.path.realpath(top_level / declared))
        if (
            clone_dir == workspace
            or workspace in clone_dir.parents
            or clone_dir in workspace.parents
        ):
            raise refusal
        return CodeRepository(
            slug=slug,
            clone_dir=clone_dir,
            writers=frozenset(entry["writers"]),
            governed=bool(entry["governed"]),
        )

    def load_harness_requirement(self, framework_root: str | Path) -> HarnessRequirement:
        """Load the harness versions the framework supports (`require`, PEP 440)."""
        path = self._resolve_conf_dir(framework_root) / _HARNESS_FILENAME
        data = self._load_source(path, _HARNESS_CONTRACT)
        try:
            return HarnessRequirement(require=data["require"])
        except ValueError as failure:
            raise ConfigurationError(
                "invalid-configuration-source",
                f"Configuration source '{path}': {failure}.",
                False,
            ) from failure

    def load_workflow_catalog(self, framework_root: str | Path) -> WorkflowCatalog:
        """Load every workflow configuration and validate the catalog's advisory graph."""
        layout = self.load_framework_layout(framework_root)
        paths = sorted(layout.workflows_dir.rglob(f"*{_WORKFLOW_FILENAME_SUFFIX}"))
        if not paths:
            raise ConfigurationError(
                "empty-workflow-catalog",
                f"Workflow directory '{layout.workflows_dir}' holds no workflow "
                f"configuration file.",
                False,
            )

        artifact_schemas = self._index_artifact_schemas(layout.artifacts_dir)
        sources: dict[str, Mapping[str, Any]] = {}
        for path in paths:
            data = self._load_source(path, _WORKFLOW_CONTRACT)
            self._require_workflow_rules(
                data, path.name[: -len(_WORKFLOW_FILENAME_SUFFIX)], artifact_schemas
            )
            slug = data["slug"]
            if slug in sources:
                raise ConfigurationError(
                    "duplicate-workflow-slug",
                    f"Workflow slug '{slug}' is declared more than once.",
                    False,
                )
            sources[slug] = data
        self._require_catalog_rules(sources)
        self._require_orchestrators_are_framework_agents(sources, framework_root)
        workspace_kinds = self._require_typed_conditions(sources, artifact_schemas)

        workflows = {
            slug: self._build_workflow(data, workspace_kinds)
            for slug, data in sources.items()
        }
        return WorkflowCatalog(workflows=MappingProxyType(workflows))

    def _resolve_conf_dir(self, framework_root: str | Path) -> Path:
        """Anchor the `conf/` sources on the validated layout's `FRAMEWORK_DIR`."""
        return self.load_framework_layout(framework_root).framework_dir / _CONF_DIR_NAME

    def _load_source(self, path: Path, contract_id: str) -> Mapping[str, Any]:
        """Parse one YAML source and validate it against its contract as one act."""
        if not path.is_file():
            raise ConfigurationError(
                "missing-configuration-source",
                f"Configuration source '{path}' does not exist.",
                False,
            )

        data = _to_plain_data(self._yaml_loader.load_yaml(path))
        errors = self._schema_validator.validate_instance(contract_id, data)
        if errors:
            reports = "; ".join(f"{error.path or '/'}: {error.message}" for error in errors)
            raise ConfigurationError(
                "invalid-configuration-source",
                f"Contract schema validation failed for '{path}': {reports}",
                False,
            )
        return data

    def _require_workflow_rules(
        self,
        data: Mapping[str, Any],
        filename_slug: str,
        artifact_schemas: Mapping[str, Mapping[str, Any]],
    ) -> None:
        """Apply one workflow file's semantic rules, in dependency order."""
        slug = data["slug"]
        if slug != filename_slug:
            raise ConfigurationError(
                "workflow-slug-filename-mismatch",
                f"Workflow '{slug}' contradicts its configuration filename stem "
                f"'{filename_slug}'.",
                False,
            )

        steps = data["steps"]
        self._require_unique_step_slugs(slug, steps)
        self._require_unique_condition_slugs(slug, steps)
        self._require_resolvable_step_references(slug, steps)
        self._require_acyclic_step_graph(slug, steps)
        self._require_positive_capability_weight(slug, steps)
        self._require_static_condition_expressions(slug, steps, artifact_schemas)

    def _require_unique_step_slugs(self, slug: str, steps: Sequence[Mapping[str, Any]]) -> None:
        """Spec: step slugs are unique within a workflow."""
        seen: set[str] = set()
        for step in steps:
            if step["slug"] in seen:
                raise ConfigurationError(
                    "duplicate-step-slug",
                    f"Workflow '{slug}' declares a duplicate step slug '{step['slug']}'.",
                    False,
                )
            seen.add(step["slug"])

    def _require_unique_condition_slugs(
        self, slug: str, steps: Sequence[Mapping[str, Any]]
    ) -> None:
        """Spec (function 6, invariant 3): condition slugs are unique within a step."""
        for step in steps:
            seen: set[str] = set()
            for condition in step.get("conditions", ()):
                if condition["slug"] in seen:
                    raise ConfigurationError(
                        "duplicate-condition-slug",
                        f"Workflow '{slug}' step '{step['slug']}' declares a duplicate "
                        f"condition slug '{condition['slug']}'.",
                        False,
                    )
                seen.add(condition["slug"])

    def _require_resolvable_step_references(
        self, slug: str, steps: Sequence[Mapping[str, Any]]
    ) -> None:
        """Spec: every `stepCondition.step` reference resolves within the workflow."""
        known = {step["slug"] for step in steps}
        for step in steps:
            for condition in step.get("conditions", ()):
                referenced = condition.get("step")
                if referenced is not None and referenced not in known:
                    raise ConfigurationError(
                        "unresolvable-step-reference",
                        f"Workflow '{slug}' step '{step['slug']}' condition "
                        f"'{condition['slug']}' references the unknown step '{referenced}'.",
                        False,
                    )

    def _require_acyclic_step_graph(self, slug: str, steps: Sequence[Mapping[str, Any]]) -> None:
        """Spec: the step DAG is acyclic.

        Only `kind: precondition` contributes an edge: a postcondition's `step` is the
        advisory mirror of the successor's own precondition, and the harness enforces the
        DAG edge once, from the successor's side.
        """
        edges = {
            step["slug"]: tuple(
                condition["step"]
                for condition in step.get("conditions", ())
                if condition.get("step") is not None
                and condition["kind"] == _PRECONDITION_KIND
            )
            for step in steps
        }
        if _has_cycle(edges):
            raise ConfigurationError(
                "cyclic-step-graph",
                f"Workflow '{slug}' declares a cyclic step graph across "
                f"{', '.join(sorted(edges))}.",
                False,
            )

    def _require_positive_capability_weight(
        self, slug: str, steps: Sequence[Mapping[str, Any]]
    ) -> None:
        """Spec: every step declares at least one positive capability weight."""
        for step in steps:
            if not any(weight > 0 for weight in step["capabilities"].values()):
                raise ConfigurationError(
                    "missing-capability-weight",
                    f"Workflow '{slug}' step '{step['slug']}' declares no positive "
                    f"capability weight.",
                    False,
                )

    def _index_artifact_schemas(self, artifacts_dir: Path) -> Mapping[str, Mapping[str, Any]]:
        """Index the framework's artifact schemas by the slug a condition may name."""
        schemas: dict[str, Mapping[str, Any]] = {}
        for slug, path in index_unique_stems(artifacts_dir, _ARTIFACT_SCHEMA_SUFFIX).items():
            try:
                schemas[slug] = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as error:
                raise ConfigurationError(
                    "unreadable-artifact-schema",
                    f"Artifact schema '{path}' could not be read: {error}",
                    False,
                ) from error
        return schemas

    def _require_static_condition_expressions(
        self,
        slug: str,
        steps: Sequence[Mapping[str, Any]],
        artifact_schemas: Mapping[str, Mapping[str, Any]],
    ) -> None:
        """Spec (function 5, invariant 2): an expression that does not compile never runs.

        The typing check (`_require_typed_conditions`) runs once the whole catalog
        is loaded, since a guard may name another workflow's step.
        """
        environment = celpy.Environment()
        for step in steps:
            for condition in step.get("conditions", ()):
                selector = condition.get("setSelector")
                if selector is None:
                    continue
                for expression in (selector["setQuery"], condition["setPredicate"]):
                    self._require_compilable_expression(
                        environment, slug, step["slug"], condition["slug"], expression
                    )

    def _require_compilable_expression(
        self,
        environment: celpy.Environment,
        slug: str,
        step_slug: str,
        condition_slug: str,
        expression: str,
    ) -> None:
        """Compile one CEL expression, so no unparseable expression is ever evaluated."""
        try:
            environment.program(environment.compile(expression))
        except celpy.CELParseError as error:
            raise ConfigurationError(
                "uncompilable-condition-expression",
                f"Workflow '{slug}' step '{step_slug}' condition '{condition_slug}' "
                f"declares an expression that does not compile: '{expression}' ({error}).",
                False,
            ) from error

    def _require_typed_conditions(
        self,
        sources: Mapping[str, Mapping[str, Any]],
        artifact_schemas: Mapping[str, Mapping[str, Any]],
    ) -> dict[tuple[str, str, str], frozenset[str] | None]:
        """Spec (function 5, invariant 2, Typing): check every condition at load.

        Runs over the whole catalog — a guard may name another workflow's step —
        and answers, per `(workflow, step, condition)`, the only artifact kinds
        the condition can read from `workspace` (`None`: every kind).
        """
        checker = ConditionTypeChecker(
            artifact_schemas,
            {
                slug: {step["slug"]: step["artifact"] for step in data["steps"]}
                for slug, data in sources.items()
            },
            _BASE_ARTIFACT_PROPERTIES,
        )
        kinds: dict[tuple[str, str, str], frozenset[str] | None] = {}
        for slug, data in sources.items():
            predecessors = _map_transitive_predecessors(data["steps"])
            for step in data["steps"]:
                for condition in step.get("conditions", ()):
                    if "setSelector" not in condition:
                        continue
                    kinds[(slug, step["slug"], condition["slug"])] = (
                        checker.check_condition(
                            slug, step["slug"], condition, predecessors[step["slug"]]
                        )
                    )
        return kinds

    def _require_orchestrators_are_framework_agents(
        self,
        sources: Mapping[str, Mapping[str, Any]],
        framework_root: str | Path,
    ) -> None:
        """Spec (function 1, precondition C): the session's agent is a framework orchestrator.

        Function 0's registration gate admits the framework agents the ACL declares. An
        orchestrator the ACL never declares can never open a session, so its workflows are
        unreachable and function 1 would hand back an empty instruction set. The
        complementary half — an orchestrator facilitating zero workflows — cannot arise:
        the contract makes `orchestrator` required and singular per workflow file.
        """
        access_control_list = self.load_access_control_list(framework_root)
        for slug, data in sources.items():
            orchestrator = data["orchestrator"]
            if not access_control_list.is_framework_agent(orchestrator):
                raise ConfigurationError(
                    "unknown-orchestrator-agent",
                    f"Workflow '{slug}' declares the orchestrator '{orchestrator}', which "
                    f"the access control list declares no framework agent for.",
                    False,
                )

    def _require_catalog_rules(self, sources: Mapping[str, Mapping[str, Any]]) -> None:
        """Spec: the advisory workflow graph resolves and is acyclic."""
        edges: dict[str, tuple[str, ...]] = {}
        for slug, data in sources.items():
            predecessors = _normalize_slug_refs(data.get("predecessors"))
            unknown = tuple(sorted(set(predecessors) - set(sources)))
            if unknown:
                raise ConfigurationError(
                    "unknown-workflow-predecessor",
                    f"Workflow '{slug}' declares an unknown predecessor: {', '.join(unknown)}.",
                    False,
                )
            edges[slug] = predecessors

        if _has_cycle(edges):
            raise ConfigurationError(
                "cyclic-workflow-graph",
                f"Workflow catalog declares a cyclic workflow graph across "
                f"{', '.join(sorted(edges))}.",
                False,
            )

    def _require_unambiguous_artifact_paths(
        self, nodes: Sequence[ArtifactNode | FolderNode]
    ) -> None:
        """Spec: no workspace path may resolve to two artifact kinds.

        Decidable statically: a slug's language is literals plus `[^/]+` placeholders and
        `/` occurs in neither, so two root-to-leaf paths collide exactly when they hold the
        same number of segments and every segment pair accepts a common string.
        """
        leaves = tuple(self._walk_artifact_paths(nodes, ()))
        for index, (path, artifact) in enumerate(leaves):
            for other_path, other_artifact in leaves[index + 1 :]:
                if artifact == other_artifact or not paths_can_collide(path, other_path):
                    continue
                raise ConfigurationError(
                    "ambiguous-workspace-path",
                    f"Workspace layout resolves one path to both '{artifact}' "
                    f"('{'/'.join(path)}') and '{other_artifact}' "
                    f"('{'/'.join(other_path)}').",
                    False,
                )

    def _walk_artifact_paths(
        self,
        nodes: Sequence[ArtifactNode | FolderNode],
        prefix: tuple[str, ...],
    ) -> Iterator[tuple[tuple[str, ...], str]]:
        """Yield every root-to-leaf slug path with the artifact kind it binds."""
        for node in nodes:
            path = (*prefix, node.slug)
            if isinstance(node, FolderNode):
                yield from self._walk_artifact_paths(node.children, path)
            else:
                yield path, node.artifact

    def _build_node(self, data: Mapping[str, Any]) -> ArtifactNode | FolderNode:
        """Build one workspace node: a container of children, or an artifact binding."""
        if "children" in data:
            return FolderNode(
                slug=data["slug"],
                description=data["description"],
                children=tuple(self._build_node(child) for child in data["children"]),
                cardinality=data.get("cardinality"),
            )
        return ArtifactNode(
            slug=data["slug"],
            description=data["description"],
            cardinality=data["cardinality"],
            artifact=data["artifact"],
            template=data["template"],
        )

    def _build_workflow(
        self,
        data: Mapping[str, Any],
        workspace_kinds: Mapping[tuple[str, str, str], frozenset[str] | None],
    ) -> Workflow:
        """Build one workflow view, mapping the schema's names to the prescribed ones."""
        return Workflow(
            slug=data["slug"],
            facilitator=data["orchestrator"],
            steps=tuple(
                self._build_step(step, data["slug"], workspace_kinds)
                for step in data["steps"]
            ),
            after=_normalize_slug_refs(data.get("predecessors")),
            skills=_normalize_slug_refs(data.get("skills")),
            instructions=_normalize_slug_refs(data.get("instructions")),
            description=data.get("description"),
        )

    def _build_step(
        self,
        data: Mapping[str, Any],
        workflow_slug: str,
        workspace_kinds: Mapping[tuple[str, str, str], frozenset[str] | None],
    ) -> Step:
        """Build one step view with read-only capability weights."""
        return Step(
            slug=data["slug"],
            actor=data["actor"],
            artifact=data["artifact"],
            instructions=_normalize_slug_refs(data["instructions"]),
            capabilities=MappingProxyType(
                {tag: float(weight) for tag, weight in data["capabilities"].items()}
            ),
            skills=_normalize_slug_refs(data.get("skills")),
            conditions=tuple(
                self._build_condition(
                    condition,
                    workspace_kinds.get((workflow_slug, data["slug"], condition["slug"])),
                )
                for condition in data.get("conditions", ())
            ),
            description=data.get("description"),
        )

    def _build_condition(
        self, data: Mapping[str, Any], workspace_kinds: frozenset[str] | None
    ) -> StepCondition | StateCondition:
        """Build one condition: a step binding, or a state assertion."""
        if "step" in data:
            return StepCondition(kind=data["kind"], slug=data["slug"], step=data["step"])
        return StateCondition(
            kind=data["kind"],
            slug=data["slug"],
            set_selector=MappingProxyType(dict(data["setSelector"])),
            set_predicate=data["setPredicate"],
            workspace_kinds=workspace_kinds,
        )


__all__ = ["ConfigLoader"]
