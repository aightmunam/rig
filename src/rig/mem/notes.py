"""The notes of your agents and the scope of each note."""
from __future__ import annotations

import os
import re
import time
from collections import namedtuple
from enum import Enum
from pathlib import Path

from rig.errors import RigError

INDEX_NAMES = ("MEMORY.md", "README.md")

Note = namedtuple("Note", "path name description body scope repo edited")


class NoSuchNote(RigError):
    def __init__(self):
        super().__init__("no such note", "find the note with rig mem search <words>")


class Scope(Enum):
    SHARED = "shared"
    PRIVATE = "private"


def claude_name(path) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def below(real: str, roots) -> bool:
    return any(os.path.commonpath((real, root)) == root for root in map(os.path.realpath, roots))


def named(project: str, roots) -> bool:
    names = (claude_name(os.path.realpath(root)) for root in roots)
    return any(project == name or project.startswith(name + "-") for name in names)


def claude_project(real: str, home) -> str:
    """The project of a path in a Claude note folder, else an empty string."""
    projects = os.path.realpath(home / ".claude" / "projects")
    parts = os.path.relpath(real, projects).split(os.sep)
    return parts[0] if len(parts) > 2 and parts[0] != ".." and parts[1] == "memory" else ""


def private_roots(home, folders) -> tuple:
    return (home / "memory" / "private", *folders.private)


def shared_project(project: str, folders) -> bool:
    return named(project, folders.shared) and not named(project, (*folders.private, *folders.scratch))


def scope_of(path, home, folders) -> Scope | None:
    """The scope of a note, or None for a note that is never read."""
    real = os.path.realpath(path)
    if below(real, folders.exclude):
        return None
    if below(real, private_roots(home, folders)):
        return Scope.PRIVATE
    if below(real, (home / "memory" / "shared",)):
        return Scope.SHARED
    project = claude_project(real, home)
    return Scope.SHARED if project and shared_project(project, folders) else Scope.PRIVATE


def private_path(path, home, folders) -> bool:
    """Whether the name of a path must stay out of the output of a work folder."""
    real = os.path.realpath(path)
    if below(real, (*private_roots(home, folders), *folders.exclude)):
        return True
    projects = os.path.realpath(home / ".claude" / "projects")
    if real == projects or not below(real, (projects,)):
        return False
    return not shared_project(os.path.relpath(real, projects).split(os.sep)[0], folders)


def repo_of(real: str, home) -> str:
    project = claude_project(real, home)
    if project:
        return project.removeprefix(claude_name(os.path.realpath(home)) + "-")
    for side in ("shared", "private"):
        parts = os.path.relpath(real, os.path.realpath(home / "memory" / side / "projects")).split(os.sep)
        if len(parts) > 1 and parts[0] != "..":
            return parts[0]
    return ""


def read_text(path) -> str | None:
    """The text of a file, or None when it cannot be read."""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def parse(text: str) -> tuple:
    """The top-level frontmatter fields of a note, and its body."""
    lines = text.split("\n")
    if lines[0] != "---" or "---" not in lines[1:]:
        return {}, text
    end = lines.index("---", 1)
    fields = {}
    for line in lines[1:end]:
        key, colon, value = line.partition(":")
        if colon and not key.startswith((" ", "\t")):
            fields[key] = unquote(value.strip())
    return fields, "\n".join(lines[end + 1:])


def unquote(value: str) -> str:
    if len(value) < 2 or value[0] != value[-1] or value[0] not in "\"'":
        return value
    if value[0] == "'":
        return value[1:-1].replace("''", "'")
    return re.sub(r'\\(["\\])', r"\1", value[1:-1])


def note_paths(home):
    for side in ("shared", "private"):
        yield from (home / "memory" / side).glob("**/*.md")
    for folder in home.glob(".claude/projects/*/memory"):
        if not folder.is_symlink():
            yield from folder.glob("*.md")


def load_notes(home, folders) -> list:
    notes = {}
    for path in note_paths(home):
        if path.name in INDEX_NAMES:
            continue
        real = os.path.realpath(path)
        scope = scope_of(path, home, folders)
        if scope is None:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
            edited = time.strftime("%Y-%m-%d", time.localtime(path.stat().st_mtime))
        except OSError:
            continue
        fields, body = parse(text)
        description = fields.get("description") or next((line.strip() for line in body.split("\n") if line.strip()), "")
        notes[real] = Note(path, fields.get("name") or path.stem, description, body, scope, repo_of(real, home), edited)
    return list(notes.values())


def move_note(real: str, side: Scope, home, folders, visible: tuple) -> bool:
    """Move a note of ~/memory to a side. Return False when it is there already.

    A note whose scope is not in visible is the same as a note that does not exist.
    """
    def seen(path: Path) -> bool:
        return path.is_file() and scope_of(path, home, folders) in visible

    memory = os.path.realpath(home / "memory")
    parts = os.path.relpath(real, memory).split(os.sep)
    source = Path(real)
    if source.is_file() and not seen(source):
        raise NoSuchNote()
    project_note = (parts[0] in ("shared", "private") and parts[1:2] == ["projects"] and len(parts) > 3
                    and source.suffix == ".md" and source.name not in INDEX_NAMES)
    if not project_note:
        if not source.is_file():
            raise NoSuchNote()
        raise RigError(f"not a project note of ~/memory: {real}",
                       "give a note below ~/memory/shared/projects/ or ~/memory/private/projects/")
    target = Path(memory, side.value, *parts[1:])
    if not source.is_file():
        if parts[0] != side.value and seen(target):
            return False
        raise NoSuchNote()
    if parts[0] == side.value:
        return False
    if os.path.lexists(target):
        raise RigError(f"the {side.value} side already has a note with this name",
                       "rename one of the two notes, then run this again")
    target.parent.mkdir(parents=True, exist_ok=True)
    drop_index_line(source)
    os.rename(source, target)
    return True


def drop_index_line(note: Path) -> None:
    index = note.with_name("MEMORY.md")
    if not index.is_file():
        return
    lines = index.read_bytes().splitlines(keepends=True)
    link = f"({note.name})".encode()
    kept = [line for line in lines if link not in line]
    if kept != lines:
        new = index.with_name(".MEMORY.md.new")
        new.write_bytes(b"".join(kept))
        os.replace(new, index)
