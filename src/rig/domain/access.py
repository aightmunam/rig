"""The folder list, and which kind of folder sees which notes."""

from __future__ import annotations

from dataclasses import dataclass, fields
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from rig.domain.notes import NAME_CHARS, Scope
from rig.errors import ConfigError

if TYPE_CHECKING:
    from collections.abc import Iterable


@dataclass(frozen=True)
class Folders:
    shared: tuple[Path, ...] = ()
    private: tuple[Path, ...] = ()
    scratch: tuple[Path, ...] = ()
    exclude: tuple[Path, ...] = ()


@dataclass(frozen=True)
class ListRead:
    folders: Folders
    state: ClassVar[str] = "ok"


@dataclass(frozen=True)
class ListMissing:
    state: ClassVar[str] = "missing"
    folders: ClassVar[Folders] = Folders()


@dataclass(frozen=True)
class ListBad:
    state: ClassVar[str] = "bad"


ListState = ListRead | ListMissing | ListBad


def expand(path: str, home: Path) -> Path:
    return home / path[2:] if path == "~" or path.startswith("~/") else Path(path)


def list_error(path: Path, problem: str) -> ConfigError:
    return ConfigError(problem, f"correct {path}; docs/mem.md has the format")


def parse_folders(data: bytes, path: Path, home: Path) -> Folders:
    """The folders in the bytes of the folder list. path is the file that an error names."""
    paths: dict[str, list[Path]] = {field.name: [] for field in fields(Folders)}
    for number, raw in enumerate(data.split(b"\n"), 1):
        try:
            entry = raw.decode().split("#", 1)[0].split(maxsplit=1)
        except UnicodeDecodeError:
            raise list_error(path, f"{path}:{number}: not UTF-8") from None
        if not entry:
            continue
        if len(entry) < 2 or entry[0] not in paths:
            words = ", ".join(paths)
            raise list_error(path, f"{path}:{number}: need one of {words}, then a path")
        folder = expand(entry[1].strip(), home)
        if not folder.is_absolute():
            raise list_error(path, f"{path}:{number}: the path must start with / or ~/")
        paths[entry[0]].append(folder)
    return Folders(**{word: tuple(found) for word, found in paths.items()})


def private_roots(home: Path, folders: Folders) -> tuple[Path, ...]:
    return (home / "memory" / "private", *folders.private)


def parts_below(place: str, root: str) -> list[str] | None:
    """The names from a real root down to a place, or None when the place is not below it."""
    if place.startswith("/") != root.startswith("/"):
        raise ValueError("cannot compare an absolute and a relative path")
    names, top = ([n for n in path.split("/") if n not in ("", ".")] for path in (place, root))
    return names[len(top) :] if names[: len(top)] == top else None


def project_below(project: str, names: Iterable[str], cut_alike: bool = False) -> bool:
    """Whether a project is one of the names, or a folder below one of them.

    After a name of NAME_CHARS or more, a cut name can be a folder below it or a sibling. It
    counts only with cut_alike.
    """
    return any(
        project == name
        or (
            project.startswith(name + "-")
            if len(name) < NAME_CHARS
            else cut_alike
            and len(project) > NAME_CHARS
            and project[:NAME_CHARS] == name[:NAME_CHARS]
        )
        for name in names
    )


def strictest(sides: Iterable[Scope]) -> Scope:
    """The side of a path from the sides of its places. It asks for none after a private one."""
    return Scope.PRIVATE if Scope.PRIVATE in sides else Scope.SHARED


class Folder(Enum):
    PRIVATE = "private"
    SCRATCH = "scratch"
    WORK = "work"


@dataclass(frozen=True)
class Access:
    recall: tuple[Scope, ...]
    search: tuple[Scope, ...]
    guard: bool


ACCESS = {
    Folder.PRIVATE: Access((Scope.SHARED, Scope.PRIVATE), (Scope.SHARED, Scope.PRIVATE), False),
    Folder.SCRATCH: Access((Scope.SHARED,), (Scope.SHARED, Scope.PRIVATE), False),
    Folder.WORK: Access((Scope.SHARED,), (Scope.SHARED,), True),
}
