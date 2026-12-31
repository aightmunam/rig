"""Move the note folders of Claude to ~/memory and leave links, and put them back."""
from __future__ import annotations

import errno
import fcntl
import os
import sys
from collections import namedtuple
from contextlib import contextmanager, suppress
from pathlib import Path

from rig.errors import RigError
from rig.mem.notes import INDEX_NAMES, Scope, below, claude_name, scope_of, shared_project
from rig.mem.state import state_dir

HOME_PROJECT = "_home"

Move = namedtuple("Move", "folder project side apart")


def folder_list(home: Path) -> Path:
    return home / "memory" / "private" / "folders.txt"


def projects_dir(home: Path, side: Scope) -> Path:
    return home / "memory" / side.value / "projects"


def project_name(claude: str, home: Path) -> str:
    """The folder name in ~/memory of a Claude project. No Claude name has a "_"."""
    prefix = claude_name(os.path.realpath(home))
    if claude == prefix:
        return HOME_PROJECT
    short = claude.removeprefix(prefix + "-")
    return claude if short in ("", ".", "..") else short


def note_folders(home: Path, folders):
    """Yield each note folder of Claude that is no link and is not excluded."""
    for folder in sorted(home.glob(".claude/projects/*/memory")):
        linked = folder.is_symlink() or folder.parent.is_symlink()
        if not linked and any(next(os.walk(folder), ())[1:]) and not below(os.path.realpath(folder), folders.exclude):
            yield folder


def files_in(folder: Path) -> list:
    return [path for path in sorted(folder.rglob("*")) if path.is_symlink() or not path.is_dir()]


def notes_in(files: list) -> list:
    return [path for path in files if path.suffix == ".md" and path.name not in INDEX_NAMES]


def loose_notes(home: Path, folders) -> int:
    """How many notes are outside ~/memory."""
    return sum(scope_of(note, home, folders) is not None
               for folder in note_folders(home, folders) for note in notes_in(files_in(folder)))


def plan(home: Path, folders) -> list:
    moves = []
    for folder in note_folders(home, folders):
        files = files_in(folder)
        if not notes_in(files) or any(below(os.path.realpath(path), (folder,)) for path in folders.exclude):
            continue
        claude = folder.parent.name
        side = Scope.SHARED if shared_project(claude, folders) else Scope.PRIVATE
        apart = [path for path in files if side is Scope.SHARED and scope_of(path, home, folders) is not Scope.SHARED]
        moves.append(Move(folder, project_name(claude, home), side, apart))
    return moves


def same_file(one: Path, other: Path) -> bool:
    return (not one.is_symlink() and not other.is_symlink() and one.is_file() and other.is_file()
            and one.read_bytes() == other.read_bytes())


def taken(source: Path, target: Path) -> bool:
    return os.path.lexists(target) and not same_file(source, target)


def transfer(source: Path, target: Path) -> None:
    """Move a file to a target that is free or that holds the same bytes."""
    if os.path.lexists(target):
        source.unlink()
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    os.rename(source, target)


def remove_empty(folder: Path) -> None:
    for path, _, _ in os.walk(folder, topdown=False):
        with suppress(OSError):
            os.rmdir(path)


def merge_into(source: Path, target: Path) -> list:
    """Move each file whose name is free or holds the same bytes. Return the (source, target) pairs that stay."""
    kept = []
    for path in files_in(source):
        place = target / path.relative_to(source)
        if taken(path, place):
            kept.append((path, place))
        else:
            transfer(path, place)
    remove_empty(source)
    return kept


def drop_index_lines(note: Path, folder: Path) -> None:
    for parent in note.parents:
        index = parent / "MEMORY.md"
        if index.is_file():
            lines = index.read_bytes().splitlines(keepends=True)
            link = f"({note.relative_to(parent)})".encode()
            kept = [line for line in lines if link not in line]
            if kept != lines:
                new = index.with_name(".MEMORY.md.new")
                new.write_bytes(b"".join(kept))
                os.replace(new, index)
        if parent == folder:
            return


def link_folder(home: Path, move: Move) -> list:
    """Link one note folder. Return the (source, target) pairs that stay where they are."""
    private = projects_dir(home, Scope.PRIVATE) / move.project
    places = [(path, private / path.relative_to(move.folder)) for path in move.apart]
    kept = [(path, place) for path, place in places if taken(path, place)]
    if kept:
        return kept
    for path, place in places:
        drop_index_lines(path, move.folder)
        transfer(path, place)
    target = projects_dir(home, move.side) / move.project
    if os.path.lexists(target):
        kept = merge_into(move.folder, target)
        if not kept:
            os.symlink(target, move.folder)
        return kept
    target.parent.mkdir(parents=True, exist_ok=True)
    os.rename(move.folder, target)
    try:
        os.symlink(target, move.folder)
    except BaseException:
        if not os.path.lexists(move.folder):
            os.rename(target, move.folder)
        raise
    return []


@contextmanager
def locked(home: Path):
    """Yield False when another link or unlink runs."""
    path = state_dir(home) / "link.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def link_all(home: Path, folders) -> tuple | None:
    """Link each note folder that has a note. Return (kept pairs, failures), or None when another link runs."""
    if not folder_list(home).is_file():
        return [], []
    with locked(home) as mine:
        if not mine:
            return None
        kept, failures = [], []
        for move in plan(home, folders):
            try:
                kept += link_folder(home, move)
            except OSError as e:
                failures.append((move.folder, e))
    return kept, failures


def busy() -> RigError:
    return RigError("another rig mem link or unlink runs now", "wait, then run this again")


def report(kept: list, failures: list) -> int:
    for source, target in kept:
        print(f"error: two different files have one name: {source} and {target}\n"
              "fix: rename or merge one of them, then run this again", file=sys.stderr)
    for folder, e in failures:
        reason = "~/memory is on another file system" if e.errno == errno.EXDEV else str(e)
        print(f"error: cannot move {folder}: {reason}\nfix: correct this, then run this again", file=sys.stderr)
    return 2 if kept or failures else 0


def link(home: Path, folders, dry_run: bool) -> int:
    if not folder_list(home).is_file():
        print("no folder list: nothing to link")
        return 0
    if dry_run:
        for move in plan(home, folders):
            count = len(notes_in(files_in(move.folder)))
            private = count if move.side is Scope.PRIVATE else len(notes_in(move.apart))
            print(f"{move.project}: {count - private} shared, {private} private")
        return 0
    result = link_all(home, folders)
    if result is None:
        raise busy()
    return report(*result)


def unlink_folder(folder: Path, sources: list, target: str) -> list:
    """Put a real folder in place of a link, with the files of each source."""
    kept = [(path, other / path.relative_to(sources[0])) for other in sources[1:]
            for path in files_in(sources[0]) if taken(path, other / path.relative_to(sources[0]))]
    if kept:
        return kept
    folder.unlink()
    try:
        if sources:
            os.rename(sources[0], folder)
        else:
            folder.mkdir()
    except BaseException:
        if not os.path.lexists(folder):
            os.symlink(target, folder)
        raise
    for other in sources[1:]:
        merge_into(other, folder)
    return []


def unlink(home: Path) -> int:
    sides = [os.path.realpath(projects_dir(home, side)) for side in Scope]
    kept, failures = [], []
    with locked(home) as mine:
        if not mine:
            raise busy()
        for folder in sorted(home.glob(".claude/projects/*/memory")):
            if not folder.is_symlink():
                continue
            real = Path(os.path.realpath(folder))
            if str(real.parent) not in sides:
                continue
            sources = [path for path in (Path(side, real.name) for side in sides) if path.is_dir()]
            try:
                kept += unlink_folder(folder, sources, os.readlink(folder))
            except OSError as e:
                failures.append((folder, e))
    return report(kept, failures)
