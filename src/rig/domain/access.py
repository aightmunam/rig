"""The folder list, and which kind of folder sees which notes."""

from __future__ import annotations

from dataclasses import dataclass, fields
from enum import Enum
from pathlib import Path

from rig.domain.notes import Scope
from rig.errors import ConfigError


@dataclass(frozen=True)
class Folders:
    shared: tuple[Path, ...] = ()
    private: tuple[Path, ...] = ()
    scratch: tuple[Path, ...] = ()
    exclude: tuple[Path, ...] = ()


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
