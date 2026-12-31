"""Move the note folders of Claude to ~/memory and leave links, and put them back."""

from __future__ import annotations

import errno
import fcntl
import os
import sys
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from rig.errors import RigError
from rig.mem.notes import (
    INDEX_NAMES,
    Scope,
    below,
    claude_name,
    drop_notes,
    lost_lines,
    scope_of,
    shared_project,
    write_index,
)
from rig.mem.state import state_dir

if TYPE_CHECKING:
    from collections.abc import Iterator

    from rig.mem.access import Folders

HOME_PROJECT = "_home"

RELINK = (
    "if the folder list is wrong or missing, correct it. Else turn off each schedule of "
    "`rig mem sync`, and run `rig mem unlink`, then `rig mem link`"
)


class Move(NamedTuple):
    folder: Path
    project: str
    side: Scope
    files: list[Path]
    apart: list[Path]


def folder_list(home: Path) -> Path:
    return home / "memory" / "private" / "folders.txt"


def projects_dir(home: Path, side: Scope) -> Path:
    return home / "memory" / side.value / "projects"


def project_name(claude: str, prefix: str) -> str:
    """The folder name in ~/memory of a Claude project. No Claude name has a "_"."""
    if claude == prefix:
        return HOME_PROJECT
    short = claude.removeprefix(prefix + "-")
    return claude if short in ("", ".", "..") else short


def known_projects(home: Path) -> set[str]:
    names = set()
    for side in Scope:
        with suppress(FileNotFoundError):
            names |= {
                entry.name for entry in os.scandir(projects_dir(home, side)) if entry.is_dir()
            }
    return names


def note_folders(home: Path, folders: Folders) -> Iterator[tuple[Path, str]]:
    """Yield (folder, project) of each Claude note folder with a file or with a project in ~/memory.

    The folder is no link and is not excluded. It can be missing when its project is in ~/memory.
    """
    known = known_projects(home)
    prefix = claude_name(os.path.realpath(home))
    for parent in sorted(home.glob(".claude/projects/*")):
        folder, project = parent / "memory", project_name(parent.name, prefix)
        if folder.is_symlink() or parent.is_symlink() or not parent.is_dir():
            continue
        if (project in known or any(next(os.walk(folder), ())[1:])) and not below(
            os.path.realpath(folder), folders.exclude
        ):
            yield folder, project


def files_in(folder: Path) -> list[Path]:
    return [path for path in sorted(folder.rglob("*")) if path.is_symlink() or not path.is_dir()]


def notes_in(files: list[Path]) -> list[Path]:
    return [path for path in files if path.suffix == ".md" and path.name not in INDEX_NAMES]


def loose_notes(home: Path, folders: Folders) -> int:
    """How many notes are outside ~/memory."""
    return sum(
        scope_of(note, home, folders) is not None
        for folder, _ in note_folders(home, folders)
        for note in notes_in(files_in(folder))
    )


def plan(home: Path, folders: Folders) -> list[Move]:
    moves = []
    known = known_projects(home)
    for folder, project in note_folders(home, folders):
        files = files_in(folder)
        if not notes_in(files) and project not in known:
            continue
        if any(below(os.path.realpath(path), (folder,)) for path in folders.exclude):
            continue
        side = Scope.SHARED if shared_project(folder.parent.name, folders) else Scope.PRIVATE
        apart = [
            path
            for path in files
            if side is Scope.SHARED and scope_of(path, home, folders) is not Scope.SHARED
        ]
        moves.append(Move(folder, project, side, files, apart))
    return moves


def same_file(one: Path, other: Path) -> bool:
    if one.is_symlink() or other.is_symlink():
        return one.is_symlink() and other.is_symlink() and os.readlink(one) == os.readlink(other)
    return one.is_file() and other.is_file() and one.read_bytes() == other.read_bytes()


def two_indexes(source: Path, target: Path) -> bool:
    return source.name == "MEMORY.md" and all(
        path.is_file() and not path.is_symlink() for path in (source, target)
    )


def taken(source: Path, target: Path) -> bool:
    if os.path.lexists(target):
        return not same_file(source, target) and not two_indexes(source, target)
    return not next(parent for parent in target.parents if os.path.lexists(parent)).is_dir()


def conflicts(pairs: list[tuple[Path, Path]]) -> list[tuple[Path, Path]]:
    return [(source, target) for source, target in pairs if taken(source, target)]


def join_index(text: bytes, target: Path) -> None:
    """Add the lines of text that the target does not have."""
    lines = target.read_bytes().splitlines()
    new = [line for line in text.splitlines() if line not in lines]
    if new:
        write_index(target, [line + b"\n" for line in lines + new])


def transfer(source: Path, target: Path) -> bool:
    """Move a file, and never write over another one.

    Return False when the two files differ and both stay.
    """
    if two_indexes(source, target):
        text = source.read_bytes()
        join_index(text, target)
        moved = source.read_bytes() == text
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        with suppress(FileExistsError):
            if source.is_symlink():
                os.symlink(os.readlink(source), target)
            else:
                os.link(source, target)
        moved = same_file(source, target)
    if moved:
        source.unlink()
    return moved


def move_files(pairs: list[tuple[Path, Path]]) -> list[tuple[Path, Path]]:
    """Move each (source, target) pair. Return the pairs that stay."""
    return [(source, target) for source, target in pairs if not transfer(source, target)]


def remove_empty(folder: Path) -> None:
    for path, _, _ in os.walk(folder, topdown=False):
        with suppress(OSError):
            os.rmdir(path)


def link_folder(
    home: Path, move: Move, lost: dict[Path, dict[str, None]]
) -> list[tuple[Path, Path]]:
    """Link one note folder. Return the (source, target) pairs that stay where they are.

    lost takes the other notes of the index lines that go, as in drop_notes.
    """
    target, private = (
        projects_dir(home, side) / move.project for side in (move.side, Scope.PRIVATE)
    )
    fresh = bool(move.files) and not os.path.lexists(target)
    apart = [(path, private / path.relative_to(move.folder)) for path in move.apart]
    rest = [
        (path, target / path.relative_to(move.folder))
        for path in move.files
        if path not in move.apart
    ]
    kept = conflicts(apart + rest)
    if kept:
        return kept
    leaving = [path.relative_to(move.folder) for path in move.apart]
    for project in (move.folder, target):
        drop_notes(leaving, project, lost, target, skip=move.apart)
    kept = move_files(apart) or ([] if fresh else move_files(rest))
    if kept:
        return kept
    if not fresh:
        remove_empty(move.folder)
        target.mkdir(parents=True, exist_ok=True)
        os.symlink(target, move.folder)
        return []
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.rename(move.folder, target)
        os.symlink(target, move.folder)
    except BaseException:
        if not os.path.lexists(move.folder):
            os.rename(target, move.folder)
        raise
    return []


@contextmanager
def locked(home: Path) -> Iterator[bool]:
    """Yield False when another link, unlink or scope runs."""
    path = state_dir(home) / "link.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def link_all(
    home: Path, folders: Folders, lost: dict[Path, dict[str, None]] | None = None
) -> tuple[list[tuple[Path, Path]], list[tuple[Path, OSError]]] | None:
    """Link each note folder that has a note.

    Return (kept pairs, failures), or None when another link runs.
    """
    lost = {} if lost is None else lost
    if not folder_list(home).is_file():
        return [], []
    with locked(home) as mine:
        if not mine:
            return None
        kept, failures = [], []
        for move in plan(home, folders):
            try:
                kept += link_folder(home, move, lost)
            except OSError as e:
                failures.append((move.folder, e))
    return kept, failures


def busy() -> RigError:
    return RigError("another rig mem link, unlink or scope runs now", "wait, then run this again")


def report(kept: list[tuple[Path, Path]], failures: list[tuple[Path, OSError]]) -> int:
    for source, target in kept:
        print(
            f"error: two different files have one name: {source} and {target}\n"
            "fix: rename or merge one of them, then run this again",
            file=sys.stderr,
        )
    for folder, e in failures:
        reason = "~/memory is on another file system" if e.errno == errno.EXDEV else str(e)
        print(
            f"error: cannot move {folder}: {reason}\nfix: correct this, then run this again",
            file=sys.stderr,
        )
    return 2 if kept or failures else 0


def unshared_links(home: Path, folders: Folders) -> list[Path]:
    """The Claude note folders that link to the shared side although the folder list does not
    share them.
    """
    return [
        folder
        for folder in sorted(home.glob(".claude/projects/*/memory"))
        if folder.is_symlink()
        and below(os.path.realpath(folder), (home / "memory" / "shared",))
        and not shared_project(folder.parent.name, folders)
    ]


def report_unshared(home: Path, folders: Folders) -> int:
    links = unshared_links(home, folders)
    for folder in links:
        print(
            f"error: {folder} links to the shared side, but the folder list does not share it\n"
            f"fix: {RELINK}",
            file=sys.stderr,
        )
    return 2 if links else 0


def link(home: Path, folders: Folders, dry_run: bool) -> int:
    if not folder_list(home).is_file():
        print("no folder list: nothing to link")
        return 0
    if dry_run:
        for move in plan(home, folders):
            count = len(notes_in(files_in(move.folder)))
            private = count if move.side is Scope.PRIVATE else len(notes_in(move.apart))
            print(f"{move.project}: {count - private} shared, {private} private")
        return report_unshared(home, folders)
    lost: dict[Path, dict[str, None]] = {}
    result = link_all(home, folders, lost)
    if result is None:
        raise busy()
    for line in lost_lines(lost, home):
        print(line)
    return max(report(*result), report_unshared(home, folders))


def linked_project(folder: Path, home: Path) -> str:
    """The project in ~/memory that a link leads to, else an empty string."""
    real = Path(os.path.realpath(folder))
    sides = [os.path.realpath(projects_dir(home, side)) for side in Scope]
    return real.name if folder.is_symlink() and str(real.parent) in sides else ""


def unlink_folder(
    home: Path, folders: Folders, folder: Path, project: str
) -> tuple[list[tuple[Path, Path]], int]:
    """Put the files of both sides in a real folder.

    Return the pairs that stay, and the count of private files that stay because the rules would
    make them shared there.
    """
    shared, private = (projects_dir(home, side) / project for side in (Scope.SHARED, Scope.PRIVATE))
    kept = conflicts([(path, private / path.relative_to(shared)) for path in files_in(shared)])
    if kept:
        return kept, 0
    target = os.readlink(folder) if folder.is_symlink() else None
    if target:
        folder.unlink()
    try:
        pairs = [
            (path, folder / path.relative_to(side))
            for side in (shared, private)
            for path in files_in(side)
        ]
        stay = [
            (path, place)
            for path, place in pairs
            if path.is_relative_to(private) and scope_of(place, home, folders) is Scope.SHARED
        ]
        folder.mkdir(exist_ok=True)
        back = [pair for pair in pairs if pair not in stay]
        kept = conflicts(back) or move_files(back)
    except BaseException:
        if target:
            remove_empty(folder)
            with suppress(OSError):
                os.symlink(target, folder)
        raise
    for side in (shared, private):
        remove_empty(side)
    return kept, len(stay)


def has_remote(home: Path) -> bool:
    from rig.mem.sync import remotes

    try:
        return (home / "memory" / ".git").exists() and bool(remotes(home / "memory"))
    except RigError:
        return True


def unlink(home: Path, folders: Folders) -> int:
    if not folder_list(home).is_file() and files_in(projects_dir(home, Scope.PRIVATE)):
        raise RigError(
            "no folder list, and ~/memory/private/projects has notes",
            "restore ~/memory/private/folders.txt, then run this again",
        )
    kept, failures, stayed = [], [], 0
    with locked(home) as mine:
        if not mine:
            raise busy()
        known = known_projects(home)
        found = [
            (folder, project)
            for folder in sorted(home.glob(".claude/projects/*/memory"))
            if (project := linked_project(folder, home))
        ]
        found += [
            (folder, project) for folder, project in note_folders(home, folders) if project in known
        ]
        for folder, project in found:
            try:
                pairs, count = unlink_folder(home, folders, folder, project)
            except OSError as e:
                failures.append((folder, e))
            else:
                kept += pairs
                stayed += count
    if stayed:
        print(f"notes that stay private: {stayed}, in ~/memory/private/projects")
    if has_remote(home):
        print(
            "warning: the next rig mem sync deletes the shared notes that went back from the "
            "remote. Turn off each schedule of rig mem sync first, or run rig mem link before it"
        )
    return report(kept, failures)
