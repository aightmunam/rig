"""The private paths that a tool call of a work session names, and the notes that a call opens."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rig.domain.access import ACCESS, expand, private_roots
from rig.domain.guard import Allowed, Denied, RealRoots, path_words, with_tilde
from rig.domain.notes import INDEX_NAMES, Scope
from rig.mem.access import folder_of
from rig.mem.cli import shown
from rig.mem.notes import below, claude_project, location, scope_of

if TYPE_CHECKING:
    from rig.domain.access import Folders

NOT_OPENING = ("Write", "Edit", "NotebookEdit", "apply_patch", "Glob")


def paths_of(tool: str, tool_input: dict[str, Any], cwd: str, home: Path) -> set[str]:
    bases, folder = [cwd], tool_input.get("path")
    if isinstance(folder, str):
        bases.append(os.path.join(cwd, expand(with_tilde(folder), home)))
    return {
        os.path.join(base, expand(word, home))
        for word in path_words(tool, tool_input)
        for base in bases
    }


def real_roots(home: Path, folders: Folders) -> RealRoots:
    private_notes, *private_folders = map(os.path.realpath, private_roots(home, folders))
    return RealRoots(
        os.path.realpath(home / "memory"),
        private_notes,
        tuple(private_folders),
        os.path.realpath(home / ".claude" / "projects"),
    )


def private(path: str, roots: RealRoots) -> bool:
    """Whether a path or its target is private."""
    try:
        places = {os.path.normpath(location(path)), os.path.realpath(path)}
        return any(roots.private(place, os.path.islink(place)) for place in places)
    except OSError, ValueError:
        return False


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


def guard(event: dict[str, Any], home: Path, folders: Folders) -> Denied | Allowed:
    tool, tool_input, cwd = event["tool_name"], event.get("tool_input"), event["cwd"]
    if not isinstance(tool_input, dict):
        return Allowed()
    paths = paths_of(tool, tool_input, cwd, home)
    if ACCESS[folder_of(Path(cwd), home, folders)].guard:
        roots = real_roots(home, folders)
        if any(private(path, roots) for path in paths):
            return Denied()
    if tool in NOT_OPENING:
        return Allowed()
    notes = (opened_note(path, home, folders) for path in sorted(paths) if path.endswith(".md"))
    return Allowed(tuple(dict.fromkeys(note for note in notes if note)))
