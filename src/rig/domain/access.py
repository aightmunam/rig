"""The folder list, and which kind of folder sees which notes."""

from __future__ import annotations

from enum import Enum
from pathlib import Path
from typing import NamedTuple

from rig.domain.notes import Scope


class Folders(NamedTuple):
    shared: tuple[Path, ...] = ()
    private: tuple[Path, ...] = ()
    scratch: tuple[Path, ...] = ()
    exclude: tuple[Path, ...] = ()


def expand(path: str, home: Path) -> Path:
    return home / path[2:] if path == "~" or path.startswith("~/") else Path(path)


def private_roots(home: Path, folders: Folders) -> tuple[Path, ...]:
    return (home / "memory" / "private", *folders.private)


class Folder(Enum):
    PRIVATE = "private"
    SCRATCH = "scratch"
    WORK = "work"


class Access(NamedTuple):
    recall: tuple[Scope, ...]
    search: tuple[Scope, ...]
    guard: bool


ACCESS = {
    Folder.PRIVATE: Access((Scope.SHARED, Scope.PRIVATE), (Scope.SHARED, Scope.PRIVATE), False),
    Folder.SCRATCH: Access((Scope.SHARED,), (Scope.SHARED, Scope.PRIVATE), False),
    Folder.WORK: Access((Scope.SHARED,), (Scope.SHARED,), True),
}
