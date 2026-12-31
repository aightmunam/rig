"""The notes of your agents and the scope of each note."""

from __future__ import annotations

import os
import re
import stat
import time
from enum import Enum
from itertools import takewhile
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from rig.errors import RigError

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Iterator, Mapping

    from rig.mem.access import Folders

INDEX_NAMES = ("MEMORY.md", "README.md")
LINK_TEXT = rb"\[(?:[^\[\]]|\[[^\[\]]*\])*"
NOTE_PATH = rb"((?!\s|\./)(?:(?!://|\]\()[^)#])*?\.md)"
BEFORE_PATH = rb"\(\s*<?(?:\./)*"
AFTER_PATH = rb"[\s>]*(?:[#\"'(][^)]*)?\)"
LINK_TARGET = re.compile(rb"\]" + BEFORE_PATH + NOTE_PATH + AFTER_PATH)
NOTE_LINK = re.compile(LINK_TEXT + LINK_TARGET.pattern)


class Note(NamedTuple):
    path: Path
    name: str
    description: str
    body: str
    scope: Scope
    repo: str
    edited: str


class NoSuchNote(RigError):
    def __init__(self) -> None:
        super().__init__("no such note", "find the note with rig mem search <words>")


class Scope(Enum):
    SHARED = "shared"
    PRIVATE = "private"


def claude_name(path: Path | str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def below(real: str, roots: Iterable[Path | str]) -> bool:
    return any(os.path.commonpath((real, root)) == root for root in map(os.path.realpath, roots))


def named(project: str, roots: Iterable[Path]) -> bool:
    names = (claude_name(os.path.realpath(root)) for root in roots)
    return any(project == name or project.startswith(name + "-") for name in names)


def claude_project(real: str, home: Path) -> str:
    """The project of a path in a Claude note folder, else an empty string."""
    projects = os.path.realpath(home / ".claude" / "projects")
    parts = os.path.relpath(real, projects).split(os.sep)
    return parts[0] if len(parts) > 2 and parts[0] != ".." and parts[1] == "memory" else ""


def private_roots(home: Path, folders: Folders) -> tuple[Path, ...]:
    return (home / "memory" / "private", *folders.private)


def shared_project(project: str, folders: Folders) -> bool:
    return named(project, folders.shared) and not named(
        project, (*folders.private, *folders.scratch)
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


def strictest(
    path: Path,
    home: Path,
    folders: Folders,
    is_shared: Callable[[str, Path, Folders], bool],
) -> Scope | None:
    places = (location(path), os.path.realpath(path))
    if any(below(place, folders.exclude) for place in places):
        return None
    if any(
        below(place, private_roots(home, folders)) or not is_shared(place, home, folders)
        for place in places
    ):
        return Scope.PRIVATE
    return Scope.SHARED


def scope_of(path: Path, home: Path, folders: Folders) -> Scope | None:
    """The scope of a note, or None for a note that is never read."""
    return strictest(path, home, folders, shared_note)


def shared_page(place: str, home: Path, folders: Folders) -> bool:
    """Whether a place has no private folder name of Claude in it."""
    projects = os.path.realpath(home / ".claude" / "projects")
    if place == projects or not below(place, (projects,)):
        return True
    return shared_project(os.path.relpath(place, projects).split(os.sep)[0], folders)


def page_scope(path: Path, home: Path, folders: Folders) -> Scope | None:
    """The scope of any other path, or None below an exclude path."""
    return strictest(path, home, folders, shared_page)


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


def parse(text: str) -> tuple[dict[str, str], str]:
    """The top-level frontmatter fields of a note, and its body."""
    lines = text.split("\n")
    if lines[0] != "---" or "---" not in lines[1:]:
        return {}, text
    end = lines.index("---", 1)
    fields = {}
    for number in range(1, end):
        key, colon, value = lines[number].partition(":")
        if colon and not key.startswith((" ", "\t")):
            value = value.strip()
            fields[key] = (
                block(lines[number + 1 : end])
                if re.fullmatch(r"[>|][-+]?", value)
                else unquote(value)
            )
    return fields, "\n".join(lines[end + 1 :])


def block(lines: list[str]) -> str:
    """The indented lines of a YAML block value, joined."""
    held = takewhile(lambda line: not line.strip() or line.startswith((" ", "\t")), lines)
    return " ".join(filter(None, map(str.strip, held)))


def unquote(value: str) -> str:
    if len(value) < 2 or value[0] != value[-1] or value[0] not in "\"'":
        return value
    if value[0] == "'":
        return value[1:-1].replace("''", "'")
    return re.sub(r'\\(["\\])', r"\1", value[1:-1])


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
        fields, body = parse(text)
        description = fields.get("description") or next(
            (line.strip() for line in body.split("\n") if line.strip()), ""
        )
        repo = repo_of(os.path.realpath(path), home)
        notes.append(
            Note(path, fields.get("name") or path.stem, description, body, scope, repo, edited)
        )
    return notes


def move_note(
    real: str,
    side: Scope,
    home: Path,
    folders: Folders,
    visible: tuple[Scope, ...],
    lost: dict[Path, dict[str, None]],
) -> bool:
    """Move a note of ~/memory to a side. Return False when it is there already.

    A note whose scope is not in visible is the same as a note that does not exist.
    lost takes the other notes of the index lines that go, as in drop_notes.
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
    drop_notes(
        [Path(*parts[3:])], Path(memory, *parts[:3]), lost, home.joinpath("memory", *parts[:3])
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
    # Without the cut, each open link reads the rest of the text.
    return [os.fsdecode(target) for target in LINK_TARGET.findall(text[: text.rfind(b")") + 1])]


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


def without_notes(line: bytes, own: list[str], names: list[str], folder: Path) -> bytes | None:
    """The line without the parts that leave, or None when rig is not sure which text is about
    which note.

    A part ends at "; " and links one note. The text before the first link goes too: it can be
    about any of them. own has the paths of the notes that leave. A part that stays links a file
    of the folder and holds none of the names.
    """
    body = line.rstrip(b"\r\n")
    start = re.match(rb"[ \t]*(?:(?:[-*+]|\d+\.)[ \t]+)?", body)
    marker = start[0] if start else b""
    parts = body[len(marker) :].split(b"; ")
    first = NOTE_LINK.search(parts[0])
    if (
        not first
        or any(len(note_links(part)) != 1 for part in parts)
        or not all(map(NOTE_LINK.match, parts[1:]))
    ):
        return None
    parts[0] = parts[0][first.start() :]
    stay = [part for part in parts if note_links(part)[0] not in own]
    there = {str(path.relative_to(folder)) for path in folder.rglob("*.md") if path.is_file()}
    if holds(b"; ".join(stay), names) or any(note_links(part)[0] not in there for part in stay):
        return None
    return marker + b"; ".join(stay) + line[len(body) :]


def drop_notes(
    leaving: list[Path],
    project: Path,
    lost: dict[Path, dict[str, None]],
    place: Path,
    skip: Collection[Path] = (),
) -> None:
    """Take notes out of each MEMORY.md of their folders and the folders above, up to project.

    leaving has the paths of the notes from project. An index in skip stays as it is.
    A line that also links another note keeps that one, or goes as a whole. For a line that goes,
    lost gets the other notes that no line links now, by the path of the index below place, but no
    name of a note that leaves.
    """
    names = [path.stem for path in leaving]
    for folder in dict.fromkeys(parent for path in leaving for parent in path.parents):
        index = project / folder / "MEMORY.md"
        if index in skip or not index.is_file():
            continue
        own = [str(path.relative_to(folder)) for path in leaving if path.is_relative_to(folder)]
        paths = b"|".join(re.escape(os.fsencode(path)) for path in own)
        link = re.compile(BEFORE_PATH + rb"(?:" + paths + rb")" + AFTER_PATH)
        lines = index.read_bytes().splitlines(keepends=True)
        kept, gone = [], []
        for line in lines:
            if not link.search(with_decoded(line)):
                kept.append(line)
                continue
            others = [name for name in note_links(line) if not holds(os.fsencode(name), names)]
            rest = without_notes(line, own, names, project / folder) if others else b""
            if rest is None:
                gone += others
            elif rest:
                kept.append(rest)
        if kept != lines:
            write_index(index, kept)
        if gone := unlisted(index, gone):
            lost.setdefault(place / folder / "MEMORY.md", {}).update(dict.fromkeys(gone))


def unlisted(index: Path, names: Iterable[str]) -> list[str]:
    """The names that no line of the index links. All of them when there is no index to read."""
    linked = note_links(index.read_bytes()) if index.is_file() else []
    return [name for name in names if name not in linked]


def lost_lines(lost: Mapping[Path, Iterable[str]], home: Path) -> Iterator[str]:
    """Yield what to tell the user about each index that lost the line of a note that stays."""
    for index, names in lost.items():
        if names := unlisted(index, names):
            listed = ", ".join(names).encode(errors="replace").decode()
            yield (
                f"{str(index).replace(str(home), '~', 1)}: removed a line that also linked "
                f"{listed}. Add a line for each of them again"
            )
