"""The move of a note folder of Claude to ~/memory, and the result of a link or unlink."""

from __future__ import annotations

from dataclasses import dataclass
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
class Linked:
    """kept has the (source, target) pairs that stay, failures the folders that did not move."""

    kept: tuple[tuple[Path, Path], ...] = ()
    failures: tuple[tuple[Path, OSError], ...] = ()


@dataclass(frozen=True)
class LinkBusy:
    """Another link, unlink or scope runs."""
