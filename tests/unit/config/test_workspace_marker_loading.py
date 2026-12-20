"""Unit tests for `ConfigLoader.load_workspace_marker` — the Configuration plane.

The marker is read from the workspace's `HEAD`. The validation tests hand the loader the
committed text directly; one test reads it from a real commit.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

import config.config_loader as config_loader_module
from errors import ConfigurationError

_FIXTURE_IDENTITY = ("-c", "user.name=Harness Fixture", "-c", "user.email=fixture@example.test")


def _marker(*repositories: str) -> str:
    text = "framework: poesis-saf-example-agentic-organization\nroot: organization\n"
    if repositories:
        text += "codeRepositories:\n" + "".join(repositories)
    return text


def _repository(slug: str = "frontend", path: str = "../frontend", writers: str = "[software-engineer]") -> str:
    return f"  - slug: {slug}\n    path: {path}\n    governed: false\n    writers: {writers}\n"


@pytest.fixture()
def committed(monkeypatch: pytest.MonkeyPatch, framework_root: Path):
    """Answer a setter of the marker text the workspace's `HEAD` holds."""
    top_level = framework_root.parent / "workspace"

    def commit(text: str | None) -> Path:
        monkeypatch.setattr(
            config_loader_module,
            "_read_committed_marker",
            lambda workspace_dir: None if text is None else (top_level, text),
        )
        return top_level

    return commit


class TestWorkspaceMarkerLoading:
    def test_a_workspace_without_a_committed_marker_attaches_nothing(
        self, config_loader, framework_root: Path, committed
    ) -> None:
        committed(None)

        marker = config_loader.load_workspace_marker(framework_root)

        assert marker.code_repositories == ()

    def test_a_marker_without_code_repositories_attaches_nothing(
        self, config_loader, framework_root: Path, committed
    ) -> None:
        committed(_marker())

        assert config_loader.load_workspace_marker(framework_root).code_repositories == ()

    @pytest.mark.parametrize(
        "text",
        [
            "framework: on\nroot: 2024\n",
            "framework:\tpoesis-saf\nroot: organization\n",
            "framework: on\n# codeRepositories planned\nroot: 2024 # codeRepositories: later\n",
        ],
        ids=["values-yaml-types", "a-tab", "comments-naming-it"],
    )
    def test_a_marker_that_never_names_code_repositories_is_not_read_further(
        self, config_loader, framework_root: Path, committed, text: str
    ) -> None:
        """The launcher reads its slugs as before; the core does not parse it again."""
        committed(text)

        assert config_loader.load_workspace_marker(framework_root).code_repositories == ()

    def test_loads_each_attached_repository_beside_the_workspace(
        self, config_loader, framework_root: Path, committed
    ) -> None:
        """Its clone path is relative to the workspace's Git top-level; the clone itself
        need not exist at load (function 8, invariant 9 checks it at write time)."""
        top_level = committed(
            _marker(_repository(), _repository("backend", "../services/backend", "[software-engineer, quality-engineer]"))
        )

        frontend, backend = config_loader.load_workspace_marker(framework_root).code_repositories

        assert (frontend.slug, frontend.clone_dir, frontend.writers, frontend.governed) == (
            "frontend",
            top_level.parent / "frontend",
            frozenset({"software-engineer"}),
            False,
        )
        assert backend.clone_dir == top_level.parent / "services" / "backend"
        assert backend.writers == frozenset({"software-engineer", "quality-engineer"})

    @pytest.mark.parametrize(
        "entry",
        [
            _repository(writers="[]"),
            _repository().replace("governed: false", "governed: true"),
            _repository(slug="Front End"),
            _repository() + "    branch: main\n",
        ],
        ids=["no-writer", "governed", "slug-pattern", "unknown-property"],
    )
    def test_refuses_an_entry_the_contract_refuses(
        self, config_loader, framework_root: Path, committed, entry: str
    ) -> None:
        committed(_marker(entry))

        with pytest.raises(ConfigurationError, match="schema validation failed"):
            config_loader.load_workspace_marker(framework_root)

    @pytest.mark.parametrize("slug", ["organization", "logs"])
    def test_refuses_a_reserved_slug(self, config_loader, framework_root: Path, committed, slug: str) -> None:
        committed(_marker(_repository(slug=slug)))

        with pytest.raises(ConfigurationError, match="reserved") as raised:
            config_loader.load_workspace_marker(framework_root)
        assert raised.value.code == "invalid-workspace-marker"

    def test_refuses_a_repository_attached_twice(
        self, config_loader, framework_root: Path, committed
    ) -> None:
        committed(_marker(_repository(), _repository(path="../frontend-2")))

        with pytest.raises(ConfigurationError, match="more than once"):
            config_loader.load_workspace_marker(framework_root)

    @pytest.mark.parametrize(
        "path",
        [
            ".",
            "code/frontend",
            "..",
            "../workspace/code",
            "/srv/frontend",
            "..\\\\frontend",
            "C:/srv/frontend",
            "C:frontend",
            "//server/share/frontend",
        ],
        ids=[
            "the-workspace",
            "inside",
            "around",
            "inside-by-dots",
            "absolute",
            "backslash",
            "a-drive",
            "a-drive-relative",
            "a-share",
        ],
    )
    def test_refuses_a_clone_path_in_or_around_the_workspace(
        self, config_loader, framework_root: Path, committed, path: str
    ) -> None:
        committed(_marker(_repository(path=f'"{path}"')))

        with pytest.raises(ConfigurationError, match="outside the workspace"):
            config_loader.load_workspace_marker(framework_root)

    def test_refuses_a_rooted_path_before_any_file_system_access(
        self, config_loader, framework_root: Path, committed, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """On Windows, resolving `//server/share` would reach that server first."""
        resolved: list[str] = []
        realpath = config_loader_module.os.path.realpath
        monkeypatch.setattr(
            config_loader_module.os.path,
            "realpath",
            lambda path, *args, **kwargs: resolved.append(str(path)) or realpath(path, *args, **kwargs),
        )
        committed(_marker(_repository(path='"//server/share/frontend"')))

        with pytest.raises(ConfigurationError, match="outside the workspace"):
            config_loader.load_workspace_marker(framework_root)
        assert not [path for path in resolved if "server" in path]

    def test_resolves_a_dot_dot_after_a_link_as_the_file_system_does(
        self, config_loader, framework_root: Path, committed
    ) -> None:
        """`../link/../frontend` with `link` -> `deep/inner`: the folder a write there
        reaches. POSIX follows the link before `..` (`deep/frontend`); Windows resolves `..`
        on the text before any link (`frontend`)."""
        top_level = committed(_marker(_repository(path="../link/../frontend")))
        inner = top_level.parent / "deep" / "inner"
        inner.mkdir(parents=True)
        (top_level.parent / "link").symlink_to(inner, target_is_directory=True)

        (frontend,) = config_loader.load_workspace_marker(framework_root).code_repositories

        reached = ("frontend",) if os.name == "nt" else ("deep", "frontend")
        assert frontend.clone_dir == top_level.parent.joinpath(*reached)

    def test_reads_git_answers_as_utf_8_on_every_os(
        self, framework_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A non-UTF-8 locale (Windows) must not garble a clone path or fail the load."""
        encodings: list[object] = []
        run = config_loader_module.subprocess.run
        monkeypatch.setattr(
            config_loader_module.subprocess,
            "run",
            lambda *args, **kwargs: encodings.append(kwargs.get("encoding")) or run(*args, **kwargs),
        )

        config_loader_module._read_committed_marker(framework_root.parent / "workspace")

        assert encodings and set(encodings) == {"utf-8"}

    @pytest.mark.parametrize(
        "second", ["../frontend", "../frontend/packages/ui", "../frontend/./"],
        ids=["the-same", "nested", "the-same-by-dots"],
    )
    def test_refuses_two_clones_that_overlap(
        self, config_loader, framework_root: Path, committed, second: str
    ) -> None:
        """A path there would belong to both repositories, under two lists of writers."""
        committed(_marker(_repository(), _repository("frontend-ui", second)))

        with pytest.raises(ConfigurationError, match="same folder, or one lies inside"):
            config_loader.load_workspace_marker(framework_root)

    def test_reads_the_marker_committed_in_head_not_the_working_tree(
        self, config_loader, framework_root: Path
    ) -> None:
        """Spec (Configuration plane): the marker is the team's committed source."""
        workspace = framework_root.parent / "workspace"
        git = lambda *args: subprocess.run(("git", *args), cwd=workspace, check=True, capture_output=True)
        git("init", "-q")
        (workspace / ".saf").mkdir()
        marker = workspace / ".saf" / "workspace.yaml"
        marker.write_text(_marker(_repository()), encoding="utf-8")
        git("add", "--", ".saf/workspace.yaml")
        git(*_FIXTURE_IDENTITY, "commit", "-q", "-m", "chore: attach the frontend")
        marker.write_text(_marker(), encoding="utf-8")

        (frontend,) = config_loader.load_workspace_marker(framework_root).code_repositories

        assert frontend.clone_dir == workspace.resolve().parent / "frontend"
