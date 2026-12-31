"""Move the note folders of Claude to ~/memory and leave links, and put them back."""

from __future__ import annotations

import errno
import fcntl
import os
import sys
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING

from rig.domain.link import LinkBusy, Linked, Move, PrivateMove, SharedMove
from rig.domain.notes import INDEX_NAMES, Scope, claude_name, project_name
from rig.errors import RigError
from rig.mem.notes import (
    Dropped,
    below,
    drop_notes,
    lost_lines,
    scope_of,
    shared_project,
    telling_messages,
    write_index,
)
from rig.mem.state import state_dir

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from rig.domain.access import Folders

RELINK = (
    "if the folder list is wrong or missing, correct it. Else turn off each schedule of "
    "`rig mem sync`, and run `rig mem unlink`, then `rig mem link`"
)


def folder_list(home: Path) -> Path:
    return home / "memory" / "private" / "folders.txt"


def projects_dir(home: Path, side: Scope) -> Path:
    return home / "memory" / side.value / "projects"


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


def notes_in(files: Iterable[Path]) -> list[Path]:
    return [path for path in files if path.suffix == ".md" and path.name not in INDEX_NAMES]


def loose_notes(home: Path, folders: Folders) -> int:
    """How many notes are outside ~/memory."""
    return sum(
        scope_of(note, home, folders) is not None
        for folder, _ in note_folders(home, folders)
        for note in notes_in(files_in(folder))
    )


def plan(home: Path, folders: Folders) -> list[Move]:
    moves: list[Move] = []
    known = known_projects(home)
    for folder, project in note_folders(home, folders):
        files = files_in(folder)
        if not notes_in(files) and project not in known:
            continue
        if any(below(os.path.realpath(path), (folder,)) for path in folders.exclude):
            continue
        if not shared_project(folder.parent.name, folders):
            moves.append(PrivateMove(folder, project, tuple(files)))
            continue
        apart = tuple(p for p in files if scope_of(p, home, folders) is not Scope.SHARED)
        moves.append(SharedMove(folder, project, tuple(files), apart))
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
    home: Path, folders: Folders, move: Move, dropped: Dropped
) -> list[tuple[Path, Path]]:
    """Link one note folder. Return the (source, target) pairs that stay where they are.

    dropped takes what drop_notes took, and the names of the notes that go to the private side.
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
    went = [(private / path.relative_to(move.folder), path.stem) for path in notes_in(move.apart)]
    if went:
        dropped.went.setdefault(target, []).extend(went)
    for project in (move.folder, target):
        drop_notes(leaving, project, dropped, target, (Scope.SHARED,), home, folders)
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


def link_all(home: Path, folders: Folders, dropped: Dropped | None = None) -> Linked | LinkBusy:
    """Link each note folder that has a note."""
    dropped = Dropped() if dropped is None else dropped
    if not folder_list(home).is_file():
        return Linked()
    with locked(home) as mine:
        if not mine:
            return LinkBusy()
        kept, failures = [], []
        for move in plan(home, folders):
            try:
                kept += link_folder(home, folders, move, dropped)
            except OSError as e:
                failures.append((move.folder, e))
    return Linked(tuple(kept), tuple(failures))


def busy() -> RigError:
    return RigError("another rig mem link, unlink or scope runs now", "wait, then run this again")


def report(result: Linked) -> int:
    for source, target in result.kept:
        print(
            f"error: two different files have one name: {source} and {target}\n"
            "fix: rename or merge one of them, then run this again",
            file=sys.stderr,
        )
    for folder, e in result.failures:
        reason = "~/memory is on another file system" if e.errno == errno.EXDEV else str(e)
        print(
            f"error: cannot move {folder}: {reason}\nfix: correct this, then run this again",
            file=sys.stderr,
        )
    return 2 if result.kept or result.failures else 0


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
    dropped = Dropped()
    result = link_all(home, folders, dropped)
    if isinstance(result, LinkBusy):
        raise busy()
    for line in lost_lines(dropped, home):
        print(line)
    code = max(report(result), report_unshared(home, folders))
    for line in telling_messages(dropped, home, folders):
        print(line)
    return code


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
    return report(Linked(tuple(kept), tuple(failures)))
