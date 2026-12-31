"""The move of a note folder of Claude to ~/memory, and the result of a link or unlink."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, ClassVar

from rig.domain.notes import Scope

if TYPE_CHECKING:
    from pathlib import Path


@dataclass(frozen=True)
class SharedMove:
    """apart has the files that go to the private side."""

    folder: Path
    project: str
    files: tuple[Path, ...]
    apart: tuple[Path, ...]
    side: ClassVar[Scope] = Scope.SHARED


@dataclass(frozen=True)
class PrivateMove:
    folder: Path
    project: str
    files: tuple[Path, ...]
    apart: ClassVar[tuple[Path, ...]] = ()
    side: ClassVar[Scope] = Scope.PRIVATE


Move = SharedMove | PrivateMove


@dataclass(frozen=True)
class Dropped:
    """What one run took out of the index files, to tell the user about it.

    lost has the other notes of the lines that go, by index. below has the indented lines below a
    link that was taken, by index. went has (private path, name) of each note that leaves, by its
    shared project folder.
    """

    lost: dict[Path, dict[str, None]] = field(default_factory=dict)
    below: dict[Path, set[bytes]] = field(default_factory=dict)
    went: dict[Path, list[tuple[Path, str]]] = field(default_factory=dict)


@dataclass(frozen=True)
class Linked:
    """kept has the (source, target) pairs that stay, failures the folders that did not move."""

    kept: tuple[tuple[Path, Path], ...] = ()
    failures: tuple[tuple[Path, OSError], ...] = ()
    dropped: Dropped = field(default_factory=Dropped)
