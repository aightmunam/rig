"""Which session folder sees which notes."""

from __future__ import annotations

import os
from enum import Enum
from pathlib import Path
from typing import NamedTuple

from rig.errors import ConfigError
from rig.mem.notes import Scope, below


class Folders(NamedTuple):
    shared: tuple[Path, ...] = ()
    private: tuple[Path, ...] = ()
    scratch: tuple[Path, ...] = ()
    exclude: tuple[Path, ...] = ()


def read_folders(home: Path) -> Folders:
    path = home / "memory" / "private" / "folders.txt"
    fix = f"correct {path}; docs/mem.md has the format"
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return Folders()
    except OSError as e:
        raise ConfigError(f"cannot read {path}: {e.strerror}", fix) from None
    paths: dict[str, list[Path]] = {word: [] for word in Folders._fields}
    for number, raw in enumerate(data.split(b"\n"), 1):
        try:
            entry = raw.decode().split("#", 1)[0].split(maxsplit=1)
        except UnicodeDecodeError:
            raise ConfigError(f"{path}:{number}: not UTF-8", fix) from None
        if not entry:
            continue
        if len(entry) < 2 or entry[0] not in paths:
            raise ConfigError(f"{path}:{number}: need one of {', '.join(paths)}, then a path", fix)
        folder = expand(entry[1].strip(), home)
        if not folder.is_absolute():
            raise ConfigError(f"{path}:{number}: the path must start with / or ~/", fix)
        paths[entry[0]].append(folder)
    return Folders(**{word: tuple(found) for word, found in paths.items()})


def expand(path: str, home: Path) -> Path:
    return home / path[2:] if path == "~" or path.startswith("~/") else Path(path)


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


def folder_of(cwd: Path, home: Path, folders: Folders) -> Folder:
    if not os.path.isdir(cwd):
        return Folder.WORK
    real = os.path.realpath(cwd)
    if real == os.path.realpath(home) or below(real, folders.private):
        return Folder.PRIVATE
    if below(real, folders.scratch):
        return Folder.SCRATCH
    return Folder.WORK


def mem_home() -> Path:
    return Path(os.environ.get("RIG_MEM_HOME") or Path.home())
