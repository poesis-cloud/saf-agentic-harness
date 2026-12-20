"""The typed view over the workspace marker: the code repositories the team attaches."""

from __future__ import annotations

import os
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

from config.code_repository import CodeRepository

_GIT_DIR = ".git"


@dataclass(frozen=True)
class WorkspaceMarker:
    """Locate a path in an attached code repository, and say why a write there is refused.

    Spec (Configuration plane; function 8, invariant 9): the marker is the team's, read
    from the workspace's `HEAD`. A workspace whose marker attaches nothing — or that has
    no committed marker, as a framework's own test workspace — holds no code repository.
    """

    workspace_dir: Path
    code_repositories: tuple[CodeRepository, ...] = ()

    def locate(self, path: Path) -> CodeRepository | None:
        """The attached repository an ABSOLUTE `path` lies in, by its text or real path."""
        if not path.is_absolute():
            return None
        return next(
            (repository for repository in self.code_repositories if repository.holds(path)),
            None,
        )

    def find_containment_failure(self, repository: CodeRepository, path: Path) -> str | None:
        """Why a write to `path` may not land in `repository`, or `None` when it may.

        Invariant 9: the clone must exist as the top-level of a Git repository; the
        real path — of the target, or of its nearest existing parent for a new file —
        must stay under the clone's real top-level, out of the workspace (a symbolic link
        on the way, `..`); a `.git` component — in the path as named or in its real path,
        in any case or under an alias Git itself refuses to track — and the clone's Git and
        common directories as Git names them (a gitfile, a separate Git directory, a
        worktree), by path or by file identity, are never written; and an existing file
        must have no other hard link, which a write would change outside the clone.
        """
        clone = Path(os.path.realpath(repository.clone_dir))
        git_dirs = _find_git_dirs(clone) if clone.is_dir() else None
        if git_dirs is None:
            return (
                f"code repository '{repository.slug}': no clone at "
                f"'{repository.clone_dir.as_posix()}', the path its declaration names "
                f"(the top-level of a Git repository is expected there)"
            )
        real = Path(os.path.realpath(path))
        workspace = Path(os.path.realpath(self.workspace_dir))
        if real != clone and clone not in real.parents:
            return (
                f"code repository '{repository.slug}': the real path of "
                f"'{path.as_posix()}' leaves its clone (a symbolic link or '..' on the way)"
            )
        if real == workspace or workspace in real.parents:
            return (
                f"code repository '{repository.slug}': the real path of "
                f"'{path.as_posix()}' lies in the workspace"
            )
        if (
            any(_is_dot_git(part) for part in path.parts)
            or any(_is_dot_git(part) for part in real.relative_to(clone).parts)
            or _is_in_git_dirs(clone, real, git_dirs)
        ):
            return (
                f"code repository '{repository.slug}': '{path.as_posix()}' lies in a "
                f"'{_GIT_DIR}' directory or in its clone's Git directory, which no agent "
                f"writes"
            )
        if _has_other_hard_links(real):
            return (
                f"code repository '{repository.slug}': '{path.as_posix()}' has other hard "
                f"links, so a write there would change a file outside its clone"
            )
        return None


def _is_dot_git(name: str) -> bool:
    """Whether a path component names `.git` as Git reads it: in any case, and with the
    aliases Windows resolves to it (trailing dots or spaces, a `:` stream, the short name
    `git~1`), which Git itself refuses to track (`core.protectNTFS`)."""
    lowered = name.lower()
    return lowered == "git~1" or lowered.split(":", 1)[0].rstrip(". ") == _GIT_DIR


def _find_git_dirs(clone: Path) -> tuple[Path, ...] | None:
    """The real Git and common directories of the clone, as Git names them, or `None` when
    `clone` is not the top-level of a Git working tree or Git cannot say (fail closed)."""
    try:
        completed = subprocess.run(
            ("git", "rev-parse", "--show-toplevel", "--absolute-git-dir", "--git-common-dir"),
            cwd=clone,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            check=False,
        )
    except OSError:
        return None
    lines = completed.stdout.splitlines()
    if (
        completed.returncode != 0
        or len(lines) != 3
        or Path(os.path.realpath(lines[0])) != clone
    ):
        return None
    # `--git-common-dir` may answer relative to the working directory, here the clone.
    return tuple(Path(os.path.realpath(clone / line)) for line in lines[1:])


def _is_in_git_dirs(clone: Path, real: Path, git_dirs: tuple[Path, ...]) -> bool:
    """Whether `real` lies in one of the clone's Git directories: by its path, or — for
    `real` or an existing folder above it in the clone, reached under another name (a case,
    a Windows short name) — by file identity."""
    if any(real == git_dir or git_dir in real.parents for git_dir in git_dirs):
        return True
    existing = tuple(git_dir for git_dir in git_dirs if git_dir.exists())
    for candidate in (real, *real.parents):
        if candidate == clone:
            return False
        if candidate.exists() and any(_is_same(candidate, git_dir) for git_dir in existing):
            return True
    return False


def _is_same(candidate: Path, git_dir: Path) -> bool:
    """Whether two existing paths are the same file; an unreadable one counts as the same."""
    try:
        return os.path.samefile(candidate, git_dir)
    except OSError:
        return True


def _has_other_hard_links(real: Path) -> bool:
    """Whether `real` is an existing file that shares its content with another path."""
    try:
        status = os.stat(real)
    except OSError:  # no file there yet: a new file shares nothing
        return False
    return stat.S_ISREG(status.st_mode) and status.st_nlink > 1


__all__ = ["WorkspaceMarker"]
