"""One code repository the team attaches to its workspace, as the marker declares it."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class CodeRepository:
    """Name an attached code repository, where its clone lies, and who may write it.

    Spec (Terminology, attached code repository; function 8, invariant 9): the team
    declares it in the workspace marker; the organization knows none of them. In this
    version every attached repository is ungoverned. `clone_dir` is the real path the
    marker's relative `path` names from the workspace's Git top-level, a `..` after a
    symbolic link resolved as the file system does; the clone may be missing on a
    member's machine, which denies the writes there, never the load.
    """

    slug: str
    clone_dir: Path
    writers: frozenset[str]
    governed: bool = False

    def holds(self, path: Path) -> bool:
        """Tell whether `path` lies in this clone, by its text or by its real path."""
        lexical = Path(os.path.normpath(path))
        real = Path(os.path.realpath(path))
        return any(
            candidate == clone or clone in candidate.parents
            for candidate in (lexical, real)
            for clone in (self.clone_dir, Path(os.path.realpath(self.clone_dir)))
        )


__all__ = ["CodeRepository"]
