"""Which session folder sees which notes."""

from __future__ import annotations

import os
from pathlib import Path

from rig.domain.access import Folder, Folders, list_error, parse_folders
from rig.mem.notes import below


def read_folders(home: Path) -> Folders:
    path = home / "memory" / "private" / "folders.txt"
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return Folders()
    except OSError as e:
        raise list_error(path, f"cannot read {path}: {e.strerror}") from None
    return parse_folders(data, path, home)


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
