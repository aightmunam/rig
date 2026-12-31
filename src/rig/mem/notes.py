"""The notes of your agents and the scope of each note."""

from __future__ import annotations

import os
import re
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from rig.domain.access import parts_below, private_roots, project_below, strictest
from rig.domain.notes import INDEX_NAMES, Note, Scope, claude_name, note_from, parse
from rig.errors import RigError

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Iterator

    from rig.domain.access import Folders


class NoSuchNote(RigError):
    def __init__(self) -> None:
        super().__init__("no such note", "find the note with rig mem search <words>")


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


def below(real: str, roots: Iterable[Path | str]) -> bool:
    return any(parts_below(real, root) is not None for root in map(os.path.realpath, roots))


def named(project: str, roots: Iterable[Path], cut_alike: bool = False) -> bool:
    names = (claude_name(os.path.realpath(root)) for root in roots)
    return project_below(project, names, cut_alike)


def claude_project(real: str, home: Path) -> str:
    """The project of a path in a Claude note folder, else an empty string."""
    projects = os.path.realpath(home / ".claude" / "projects")
    parts = os.path.relpath(real, projects).split(os.sep)
    return parts[0] if len(parts) > 2 and parts[0] != ".." and parts[1] == "memory" else ""


def shared_project(project: str, folders: Folders) -> bool:
    return named(project, folders.shared) and not named(
        project, (*folders.private, *folders.scratch), cut_alike=True
    )


def location(path: Path | str) -> str:
    """The place of a path itself, also when it is a link: its real folder and its name."""
    folder, name = os.path.split(path)
    return os.path.join(os.path.realpath(folder), name)


def shared_note(place: str, home: Path, folders: Folders) -> bool:
    if below(place, (home / "memory" / "shared",)):
        return True
    project = claude_project(place, home)
    return bool(project) and shared_project(project, folders)


def scope_by(
    path: Path,
    home: Path,
    folders: Folders,
    is_shared: Callable[[str, Path, Folders], bool],
) -> Scope | None:
    places = (location(path), os.path.realpath(path))
    if any(below(place, folders.exclude) for place in places):
        return None
    return strictest(
        Scope.PRIVATE
        if below(place, private_roots(home, folders)) or not is_shared(place, home, folders)
        else Scope.SHARED
        for place in places
    )


def scope_of(path: Path, home: Path, folders: Folders) -> Scope | None:
    """The scope of a note, or None for a note that is never read."""
    return scope_by(path, home, folders, shared_note)


def shared_page(place: str, home: Path, folders: Folders) -> bool:
    """Whether a place has no private folder name of Claude in it."""
    projects = os.path.realpath(home / ".claude" / "projects")
    if place == projects or not below(place, (projects,)):
        return True
    return shared_project(os.path.relpath(place, projects).split(os.sep)[0], folders)


def page_scope(path: Path, home: Path, folders: Folders) -> Scope | None:
    """The scope of any other path, or None below an exclude path."""
    return scope_by(path, home, folders, shared_page)


def repo_of(real: str, home: Path) -> str:
    project = claude_project(real, home)
    if project:
        return project.removeprefix(claude_name(os.path.realpath(home)) + "-")
    for side in ("shared", "private"):
        parts = os.path.relpath(real, os.path.realpath(home / "memory" / side / "projects")).split(
            os.sep
        )
        if len(parts) > 1 and parts[0] != "..":
            return parts[0]
    return ""


def read_text(path: Path) -> str | None:
    """The text of a file, or None when it cannot be read."""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def note_paths(home: Path) -> Iterator[Path]:
    for side in ("shared", "private"):
        yield from (home / "memory" / side).glob("**/*.md")
    for folder in home.glob(".claude/projects/*/memory"):
        if not folder.is_symlink() and not folder.parent.is_symlink():
            yield from folder.glob("*.md")


def best_paths(scoped: Iterable[tuple[Path, Scope]]) -> list[tuple[Path, Scope]]:
    """One (path, scope) for each file.

    A shared path wins over a private one, then a file over a link to it.
    """
    best: dict[str, tuple[tuple[bool, bool], Path, Scope]] = {}
    for path, scope in scoped:
        real = os.path.realpath(path)
        rank = (scope is Scope.PRIVATE, os.path.islink(path))
        if real not in best or rank < best[real][0]:
            best[real] = rank, path, scope
    return [(path, scope) for _, path, scope in best.values()]


def load_notes(home: Path, folders: Folders) -> list[Note]:
    scoped = (
        (path, scope_of(path, home, folders))
        for path in note_paths(home)
        if path.name not in INDEX_NAMES
    )
    notes = []
    for path, scope in best_paths((path, scope) for path, scope in scoped if scope):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
            edited = time.strftime("%Y-%m-%d", time.localtime(path.stat().st_mtime))
        except OSError:
            continue
        repo = repo_of(os.path.realpath(path), home)
        notes.append(note_from(path, text, scope, repo, edited))
    return notes


def move_note(
    real: str,
    side: Scope,
    home: Path,
    folders: Folders,
    visible: tuple[Scope, ...],
    dropped: Dropped,
) -> bool:
    """Move a note of ~/memory to a side. Return False when it is there already.

    A note whose scope is not in visible is the same as a note that does not exist.
    dropped takes what drop_notes took, and the names of a note that leaves the shared side.
    """

    def seen(path: Path) -> bool:
        return path.is_file() and scope_of(path, home, folders) in visible

    memory = os.path.realpath(home / "memory")
    parts = os.path.relpath(real, memory).split(os.sep)
    source = Path(real)
    if source.is_file() and not seen(source):
        raise NoSuchNote()
    project_note = (
        parts[0] in ("shared", "private")
        and parts[1:2] == ["projects"]
        and len(parts) > 3
        and source.suffix == ".md"
        and source.name not in INDEX_NAMES
    )
    if not project_note:
        if not source.is_file():
            raise NoSuchNote()
        raise RigError(
            f"not a project note of ~/memory: {real}",
            "give a note below ~/memory/shared/projects/ or ~/memory/private/projects/",
        )
    target = Path(memory, side.value, *parts[1:])
    if not source.is_file():
        if parts[0] != side.value and seen(target):
            return False
        raise NoSuchNote()
    if parts[0] == side.value:
        return False
    if os.path.lexists(target):
        raise RigError(
            f"the {side.value} side already has a note with this name",
            "rename one of the two notes, then run this again",
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    project = home.joinpath("memory", *parts[:3])
    if side is Scope.PRIVATE:
        given = parse(read_text(source) or "")[0].get("name")
        names = filter(None, (source.stem, given))
        dropped.went[project] = [(target, name) for name in names]
    drop_notes(
        [Path(*parts[3:])], Path(memory, *parts[:3]), dropped, project, visible, home, folders
    )
    os.rename(source, target)
    return True


def index_links(note: Path, home: Path) -> Iterator[tuple[Path, str]]:
    """Yield each MEMORY.md from the folder of a note up to its project folder.

    Each comes with the link to the note in it.
    """
    projects = [home / "memory" / side.value / "projects" for side in Scope]
    for folder in note.parents:
        if folder == note.parent or below(str(folder.parent), projects):
            yield folder / "MEMORY.md", f"({note.relative_to(folder)})"


def write_index(index: Path, lines: list[bytes]) -> None:
    new = index.with_name(".MEMORY.md.new")
    mode = stat.S_IMODE(index.stat().st_mode)
    new.unlink(missing_ok=True)
    with open(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "wb") as out:
        os.fchmod(out.fileno(), mode)
        out.write(b"".join(lines))
    os.replace(new, index)


def note_links(text: bytes) -> list[str]:
    """The path of each note that the text links."""
    from rig.domain.index import link_targets

    return list(map(os.fsdecode, link_targets(text)))


def with_decoded(text: bytes) -> bytes:
    """The text as written, and once more without its percent codes."""
    from urllib.parse import unquote_to_bytes  # slow to import, and each hook loads this module

    return text + b"\n" + unquote_to_bytes(text)


def holds(text: bytes, names: list[str]) -> bool:
    """Whether the text has one of the names as a whole word."""
    both = os.fsdecode(with_decoded(text))
    return any(
        re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", both, re.IGNORECASE) for name in names
    )


def without_notes(
    line: bytes, own: list[str], names: list[str], there: Collection[str]
) -> bytes | None:
    """The line without the parts that leave, or None when rig is not sure which text is about
    which note.

    own has the paths of the notes that leave. A part that stays links a file of there and holds
    none of the names.
    """
    from rig.domain.index import split_line

    parted = split_line(line)
    if parted is None:
        return None
    stay = parted.without([os.fsencode(path) for path in own])
    if holds(stay.body, names) or any(os.fsdecode(p.target) not in there for p in stay.parts):
        return None
    return stay.text


def may_change(index: Path, visible: tuple[Scope, ...], home: Path, folders: Folders) -> bool:
    """Whether a run that sees these scopes may read an index and write it again.

    A new index takes the place of a link, so the text of a private file would become shared.
    """
    scope = scope_of(index, home, folders)
    return scope in visible and (scope is Scope.SHARED or not index.is_symlink())


def drop_notes(
    leaving: list[Path],
    project: Path,
    dropped: Dropped,
    place: Path,
    visible: tuple[Scope, ...],
    home: Path,
    folders: Folders,
) -> None:
    """Take notes out of each MEMORY.md of their folders and the folders above, up to project.

    leaving has the paths of the notes from project. An index that may_change refuses stays as it
    is, and no message can depend on it.
    A line that also links another note keeps that one, or goes as a whole. For a line that goes,
    dropped.lost gets the other notes that no line links now, by the path of the index below place,
    but no name of a note that leaves.
    """
    from rig.domain.index import indented_below, link_to

    names = [path.stem for path in leaving]
    notes = [p for p in leaving if p.suffix == ".md" and p.name not in INDEX_NAMES]
    for folder in dict.fromkeys(parent for path in leaving for parent in path.parents):
        index = project / folder / "MEMORY.md"
        if not index.is_file() or not may_change(index, visible, home, folders):
            continue
        own = [str(path.relative_to(folder)) for path in leaving if path.is_relative_to(folder)]
        link = link_to(map(os.fsencode, own))
        of_notes = [str(p.relative_to(folder)) for p in notes if p.is_relative_to(folder)]
        lines = index.read_bytes().splitlines(keepends=True)
        named_index = place / folder / "MEMORY.md"
        under = dropped.below.setdefault(named_index, set())
        if of_notes:
            to_note = link_to(map(os.fsencode, of_notes))
            taken = {n for n, line in enumerate(lines) if to_note.search(with_decoded(line))}
            under.update(indented_below(lines, taken))
        there = {
            str(path.relative_to(project / folder))
            for path in (project / folder).rglob("*.md")
            if path.is_file() and scope_of(path, home, folders) in visible
        }
        kept, gone = [], []
        for line in lines:
            if not link.search(with_decoded(line)):
                kept.append(line)
                continue
            others = [name for name in note_links(line) if not holds(os.fsencode(name), names)]
            rest = without_notes(line, own, names, there) if others else b""
            if rest is None:
                gone += others
            elif rest:
                kept.append(rest)
                if line.rstrip(b"\r\n") in under:
                    under.add(rest.rstrip(b"\r\n"))
        if kept != lines:
            write_index(index, kept)
        if may_change(named_index, visible, home, folders) and (gone := unlisted(index, gone)):
            dropped.lost.setdefault(named_index, {}).update(dict.fromkeys(gone))


def unlisted(index: Path, names: Iterable[str]) -> list[str]:
    """The names that no line of the index links. All of them when there is no index to read."""
    linked = note_links(index.read_bytes()) if index.is_file() else []
    return [name for name in names if name not in linked]


def printable(index: Path, home: Path) -> str:
    return str(index).replace(str(home), "~", 1).encode(errors="replace").decode()


def lost_lines(dropped: Dropped, home: Path) -> Iterator[str]:
    """Yield what to tell the user about each index that lost the line of a note that stays."""
    for index, others in dropped.lost.items():
        if names := unlisted(index, others):
            listed = ", ".join(names).encode(errors="replace").decode()
            yield (
                f"{printable(index, home)}: removed a line that also linked "
                f"{listed}. Add a line for each of them again"
            )


def telling_messages(dropped: Dropped, home: Path, folders: Folders) -> Iterator[str]:
    """Yield what to tell the user about each shared index that can still tell about a note."""
    from rig.domain.index import telling_lines

    for project, went in dropped.went.items():
        names = [name for target, name in went if os.path.lexists(target)]
        if not names:
            continue
        for index in sorted(project.rglob("MEMORY.md")):
            if scope_of(index, home, folders) is not Scope.SHARED:
                continue
            if not index.is_file() or not os.access(index, os.R_OK):
                continue
            lines = index.read_bytes().splitlines(keepends=True)
            numbers = telling_lines(lines, names, dropped.below.get(index, set()))
            if numbers:
                word, them = ("line", "it") if len(numbers) == 1 else ("lines", "them")
                yield (
                    f"{printable(index, home)}: {word} {', '.join(map(str, numbers))} can still "
                    f"tell about a note that went to the private side. Correct {them}"
                )
