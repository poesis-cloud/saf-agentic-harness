"""Unit tests for `CodeRepository` and `WorkspaceMarker` — function 8, invariant 9."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from config import CodeRepository, WorkspaceMarker
from config.workspace_marker import _is_in_git_dirs


def _git_init(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    subprocess.run(("git", "init", "-q", str(folder)), check=True)
    return folder


@pytest.fixture()
def clone(tmp_path: Path) -> Path:
    """An attached repository's clone: a Git top-level beside the workspace."""
    return _git_init(tmp_path / "frontend")


@pytest.fixture()
def workspace(tmp_path: Path) -> Path:
    return _git_init(tmp_path / "workspace")


def _repository(clone: Path, *writers: str) -> CodeRepository:
    return CodeRepository(
        slug="frontend", clone_dir=clone, writers=frozenset(writers or ("software-engineer",))
    )


class TestCodeRepository:
    def test_holds_a_path_by_its_text_or_by_its_real_path(self, tmp_path, clone) -> None:
        linked = tmp_path / "linked-frontend"
        os.symlink(clone, linked, target_is_directory=True)
        repository = _repository(clone)

        assert repository.holds(clone / "src" / "map.ts")
        assert repository.holds(tmp_path / "workspace" / ".." / "frontend" / "a.ts")
        assert _repository(linked).holds(clone / "a.ts")
        assert not repository.holds(tmp_path / "frontend-old" / "a.ts")
        assert not repository.holds(tmp_path / "workspace" / "a.ts")

    def test_is_ungoverned_by_default(self, clone) -> None:
        assert _repository(clone).governed is False


class TestWorkspaceMarker:
    def test_locates_only_an_absolute_path_in_an_attached_repository(
        self, workspace, clone
    ) -> None:
        """A workspace-relative path is an artifact path, never a code path."""
        marker = WorkspaceMarker(workspace, (_repository(clone),))

        assert marker.locate(clone / "src" / "map.ts") == _repository(clone)
        assert marker.locate(Path("src/map.ts")) is None
        assert marker.locate(workspace / "portfolio" / "vision.md") is None
        assert WorkspaceMarker(workspace).locate(clone / "a.ts") is None

    def test_admits_a_new_file_in_a_new_folder_of_the_clone(self, workspace, clone) -> None:
        """The nearest existing folder's real path is the one checked."""
        marker = WorkspaceMarker(workspace, (_repository(clone),))

        assert marker.find_containment_failure(
            _repository(clone), clone / "src" / "maps" / "map.spec.ts"
        ) is None

    def test_refuses_a_write_while_no_clone_lies_at_its_path(self, tmp_path, workspace) -> None:
        """Checked at write time: the marker loads while a member lacks the clone."""
        missing = _repository(tmp_path / "backend")
        marker = WorkspaceMarker(workspace, (missing,))

        failure = marker.find_containment_failure(missing, tmp_path / "backend" / "a.py")

        assert failure is not None and "no clone" in failure

    def test_refuses_a_folder_that_is_not_the_top_level_of_a_git_repository(
        self, tmp_path, workspace, clone
    ) -> None:
        for folder in (tmp_path / "plain", clone / "packages"):
            folder.mkdir()
            repository = _repository(folder)
            marker = WorkspaceMarker(workspace, (repository,))

            failure = marker.find_containment_failure(repository, folder / "a.ts")

            assert failure is not None and "no clone" in failure

    def test_refuses_a_link_that_leaves_the_clone(self, tmp_path, workspace, clone) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        os.symlink(outside, clone / "escape", target_is_directory=True)
        os.symlink(workspace, clone / "into-workspace", target_is_directory=True)
        repository = _repository(clone)
        marker = WorkspaceMarker(workspace, (repository,))

        for target in (clone / "escape" / "a.ts", clone / "into-workspace" / "a.md"):
            failure = marker.find_containment_failure(repository, target)
            assert failure is not None and "leaves its clone" in failure

    def test_refuses_the_workspace_even_inside_the_clone(self, clone) -> None:
        """A workspace nested in the clone is refused at load; checked here too."""
        workspace = clone / "workspace"
        workspace.mkdir()
        repository = _repository(clone)
        marker = WorkspaceMarker(workspace, (repository,))

        failure = marker.find_containment_failure(repository, workspace / "vision.md")

        assert failure is not None and "lies in the workspace" in failure

    @pytest.mark.parametrize("parts", [(".git", "config"), (".git", "hooks", "pre-commit")])
    def test_refuses_the_git_directory(self, workspace, clone, parts) -> None:
        repository = _repository(clone)
        marker = WorkspaceMarker(workspace, (repository,))

        failure = marker.find_containment_failure(repository, clone.joinpath(*parts))

        assert failure is not None and "'.git' directory" in failure

    @pytest.mark.parametrize(
        "parts",
        [(".GIT", "config"), ("vendor", "lib", ".git", "hooks", "pre-commit"), ("src", ".Git")],
        ids=["another-case", "nested-repository", "a-git-file"],
    )
    def test_refuses_a_git_component_in_any_case_at_any_depth(
        self, workspace, clone, parts
    ) -> None:
        """Git itself never tracks a `.git` component, at any depth, in any case."""
        repository = _repository(clone)
        marker = WorkspaceMarker(workspace, (repository,))

        failure = marker.find_containment_failure(repository, clone.joinpath(*parts))

        assert failure is not None and "'.git' directory" in failure

    @pytest.mark.parametrize(
        "parts",
        [(".git.", "config"), ("vendor", ".git ", "config"), (".git::$DATA",), ("GIT~1", "x")],
        ids=["trailing-dot", "trailing-space", "stream", "short-name"],
    )
    def test_refuses_the_names_windows_reads_as_git(self, workspace, clone, parts) -> None:
        """The aliases Git itself refuses to track: on Windows they name `.git`."""
        repository = _repository(clone)
        marker = WorkspaceMarker(workspace, (repository,))

        failure = marker.find_containment_failure(repository, clone.joinpath(*parts))

        assert failure is not None and "'.git' directory" in failure

    def test_refuses_a_git_component_a_link_resolves_away(self, workspace, clone) -> None:
        """`vendor/.git` linked to a folder of the clone: the path as named holds `.git`."""
        (clone / "meta").mkdir()
        (clone / "vendor").mkdir()
        os.symlink(clone / "meta", clone / "vendor" / ".git", target_is_directory=True)
        repository = _repository(clone)
        marker = WorkspaceMarker(workspace, (repository,))

        failure = marker.find_containment_failure(repository, clone / "vendor" / ".git" / "config")

        assert failure is not None and "'.git' directory" in failure
        assert marker.find_containment_failure(repository, clone / "meta" / "notes.md") is None

    @pytest.mark.parametrize("parts", [("metadata", "config"), ("metadata", "hooks", "pre-commit")])
    def test_refuses_the_git_directory_a_gitfile_names(self, tmp_path, workspace, parts) -> None:
        """`.git` is a file naming `metadata`: Git, not the name, says where its directory is."""
        clone = tmp_path / "frontend"
        clone.mkdir()
        subprocess.run(
            ("git", "init", "-q", "--separate-git-dir", str(clone / "metadata"), str(clone)),
            check=True,
        )
        repository = _repository(clone)
        marker = WorkspaceMarker(workspace, (repository,))

        failure = marker.find_containment_failure(repository, clone.joinpath(*parts))

        assert failure is not None and "Git directory" in failure
        assert marker.find_containment_failure(repository, clone / "src" / "a.ts") is None

    @pytest.mark.skipif(
        os.path.normcase("A") == "A" and os.uname().sysname != "Darwin",
        reason="needs a case-insensitive file system to name `.git` otherwise",
    )
    def test_finds_the_git_directory_under_another_name_by_file_identity(self, clone) -> None:
        """Not by its name: the same folder reached as `.GIT` on a case-insensitive system."""
        real_clone = Path(os.path.realpath(clone))
        git_dirs = (real_clone / ".git",)
        alias = real_clone / ".GIT" / "hooks" / "pre-commit"

        assert _is_in_git_dirs(real_clone, alias, git_dirs)
        assert not _is_in_git_dirs(real_clone, real_clone / "src" / "a.ts", git_dirs)

    def test_reads_git_answers_as_utf_8_on_every_os(
        self, workspace, clone, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A non-UTF-8 locale (Windows) must not garble the clone's path and deny it."""
        import config.workspace_marker as workspace_marker_module

        encodings: list[object] = []
        run = workspace_marker_module.subprocess.run
        monkeypatch.setattr(
            workspace_marker_module.subprocess,
            "run",
            lambda *args, **kwargs: encodings.append(kwargs.get("encoding")) or run(*args, **kwargs),
        )
        repository = _repository(clone)

        WorkspaceMarker(workspace, (repository,)).find_containment_failure(repository, clone / "a.ts")

        assert encodings and set(encodings) == {"utf-8"}

    def test_refuses_a_file_with_another_hard_link(self, tmp_path, workspace, clone) -> None:
        """A write there would change the linked file outside the clone."""
        outside = tmp_path / "outside.txt"
        outside.write_text("x", encoding="utf-8")
        os.link(outside, clone / "shared.txt")
        (clone / "own.txt").write_text("x", encoding="utf-8")
        repository = _repository(clone)
        marker = WorkspaceMarker(workspace, (repository,))

        failure = marker.find_containment_failure(repository, clone / "shared.txt")

        assert failure is not None and "other hard links" in failure
        assert marker.find_containment_failure(repository, clone / "own.txt") is None
