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
        on the way, `..`) and out of any `.git` (a component of that name in any case, or
        the clone's Git directory reached under another name, by file identity); and an
        existing file must have no other hard link, which a write would change outside the
        clone.
        """
        clone = Path(os.path.realpath(repository.clone_dir))
        if not clone.is_dir() or not _is_git_top_level(clone):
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
        if any(part.lower() == _GIT_DIR for part in real.relative_to(clone).parts) or (
            _is_in_git_dir(clone, real)
        ):
            return (
                f"code repository '{repository.slug}': '{path.as_posix()}' lies in a "
                f"'{_GIT_DIR}' directory, which no agent writes"
            )
        if _has_other_hard_links(real):
            return (
                f"code repository '{repository.slug}': '{path.as_posix()}' has other hard "
                f"links, so a write there would change a file outside its clone"
            )
        return None


def _is_in_git_dir(clone: Path, real: Path) -> bool:
    """Whether `real`, or an existing folder above it in the clone, IS the clone's `.git`
    under another name (a case, a Windows short name or stream suffix): by file identity."""
    git_dir = clone / _GIT_DIR
    if not git_dir.exists():
        return False
    for candidate in (real, *real.parents):
        if candidate == clone:
            return False
        if candidate.exists() and os.path.samefile(candidate, git_dir):
            return True
    return False


def _has_other_hard_links(real: Path) -> bool:
    """Whether `real` is an existing file that shares its content with another path."""
    try:
        status = os.stat(real)
    except OSError:  # no file there yet: a new file shares nothing
        return False
    return stat.S_ISREG(status.st_mode) and status.st_nlink > 1


def _is_git_top_level(folder: Path) -> bool:
    """Whether `folder` is the top-level of a Git working tree."""
    try:
        completed = subprocess.run(
            ("git", "rev-parse", "--show-toplevel"),
            cwd=folder,
            text=True,
            capture_output=True,
            check=False,
        )
    except OSError:
        return False
    top = completed.stdout.strip()
    return completed.returncode == 0 and bool(top) and Path(os.path.realpath(top)) == folder


__all__ = ["WorkspaceMarker"]
