"""The private paths that a tool call of a work session names, and the notes that a call opens."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rig.mem.access import ACCESS, expand, folder_of
from rig.mem.cli import shown
from rig.mem.notes import (
    INDEX_NAMES,
    Scope,
    below,
    claude_project,
    location,
    named,
    private_roots,
    scope_of,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from rig.mem.access import Folders

REASON = "This path is private to other folders. Ask the user if you need it."
FIELDS = ("command", "file_path", "path", "notebook_path", "pattern")
PATH_FIELDS = ("file_path", "path", "notebook_path")
NOT_OPENING = ("Write", "Edit", "NotebookEdit", "apply_patch", "Glob")
PATH_CHARS = 4096
PATCH_FILE = re.compile(r"^\*\*\* (?:(?:Add|Update|Delete) File|Move to): (.+?)\s*$", re.MULTILINE)
HOME_VARIABLE = re.compile(r"\$\{HOME\}|\$HOME")
BETWEEN_WORDS = re.compile(r"""[\s"'=<>();|&`,:@\[\]{}]+""")
SHELL_WORD = re.compile(r"""(?:\\.|"[^"]*"|'[^']*'|[^\s"'\\;|&<>()=`])+""", re.DOTALL)
ESCAPED_WORD = re.compile(r"""(?:\\.|[^\s\\=<>();|&`,:@\[\]{}])+""", re.DOTALL)
QUOTING = re.compile(r"""\\(.)|["']""", re.DOTALL)
BETWEEN_QUOTES = re.compile(r"""["'=<>();|&`\n]+""")


def named_paths(tool: str, tool_input: dict[str, Any]) -> str:
    """The text of a tool call that can name a path, one value on each line."""
    text = "\n".join(
        tool_input[field] for field in FIELDS if isinstance(tool_input.get(field), str)
    )
    return "\n".join(PATCH_FILE.findall(text)) if tool == "apply_patch" else text


def words_of(text: str) -> set[str]:
    """Each part of a free text that can be a path, also one with a space in it."""
    plain = BETWEEN_WORDS.split(text)
    unquoted = (
        QUOTING.sub(r"\1", word)
        for form in (SHELL_WORD, ESCAPED_WORD)
        for word in form.findall(text)
    )
    spaced = (part.strip() for part in BETWEEN_QUOTES.split(text))
    return {word for word in (*plain, *unquoted, *spaced) if "/" in word}


def paths_of(tool: str, tool_input: dict[str, Any], cwd: str, home: Path) -> set[str]:
    text = HOME_VARIABLE.sub("~", named_paths(tool, tool_input))
    fields = {
        field: HOME_VARIABLE.sub("~", value)
        for field, value in tool_input.items()
        if field in PATH_FIELDS and isinstance(value, str)
    }
    whole = text.split("\n") if tool == "apply_patch" else fields.values()
    bases = [cwd, *([os.path.join(cwd, expand(fields["path"], home))] if "path" in fields else [])]
    return {
        os.path.join(base, expand(word, home))
        for word in {*words_of(text), *whole}
        if word and len(word) <= PATH_CHARS
        for base in bases
    }


def private_test(home: Path, folders: Folders) -> Callable[[str], bool]:
    """A function that says whether a path or its target is private.

    It resolves the roots one time.
    """
    roots = tuple(map(os.path.realpath, private_roots(home, folders)))
    memory = os.path.realpath(home / "memory")
    projects = os.path.realpath(home / ".claude" / "projects")

    def private_place(place: str) -> bool:
        if any(os.path.commonpath((place, root)) == root for root in roots):
            return True
        if os.path.commonpath((place, memory)) == memory:
            parts = os.path.relpath(place, memory).split(os.sep)
            return parts[0] != "shared" and parts != ["profile.md"]
        if os.path.commonpath((place, projects)) != projects:
            return False
        parts = os.path.relpath(place, projects).split(os.sep)
        return (
            parts[1:2] == ["memory"]
            and named(parts[0], folders.private)
            and not os.path.islink(place)
        )

    def private(path: str) -> bool:
        try:
            return any(
                map(private_place, {os.path.normpath(location(path)), os.path.realpath(path)})
            )
        except OSError, ValueError:
            return False

    return private


def opened_note(path: str, home: Path, folders: Folders) -> str | None:
    """The name of a note in the log, or None when the path is not a note."""
    try:
        real = os.path.realpath(path)
    except OSError, ValueError:
        return None
    name = os.path.basename(real)
    if not name.endswith(".md") or name in INDEX_NAMES or not os.path.isfile(real):
        return None
    if not (
        below(real, (home / "memory" / "shared", home / "memory" / "private"))
        or claude_project(real, home)
    ):
        return None
    scope = scope_of(Path(path), home, folders)
    if scope is None:
        return None
    return shown(real, os.path.realpath(home)) if scope is Scope.SHARED else "private"


def guard(event: dict[str, Any], home: Path, folders: Folders) -> tuple[str, list[str]]:
    """The reason to deny the call, or an empty string, and the notes that an allowed call opens."""
    tool, tool_input, cwd = event["tool_name"], event.get("tool_input"), event["cwd"]
    if not isinstance(tool_input, dict):
        return "", []
    paths = paths_of(tool, tool_input, cwd, home)
    if ACCESS[folder_of(Path(cwd), home, folders)].guard and any(
        map(private_test(home, folders), paths)
    ):
        return REASON, []
    if tool in NOT_OPENING:
        return "", []
    notes = (opened_note(path, home, folders) for path in sorted(paths) if path.endswith(".md"))
    return "", list(dict.fromkeys(note for note in notes if note))
