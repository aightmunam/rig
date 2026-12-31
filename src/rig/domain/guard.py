"""The words of a tool call that can name a path, and the private places it must not open."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, ClassVar

from rig.domain.access import parts_below, project_below
from rig.domain.notes import claude_name

FIELDS = ("command", "file_path", "path", "notebook_path", "pattern")
PATH_FIELDS = ("file_path", "path", "notebook_path")
PATH_CHARS = 4096
HOME_VARIABLE = re.compile(r"\$\{HOME\}|\$HOME")
PATCH_FILE = re.compile(r"^\*\*\* (?:(?:Add|Update|Delete) File|Move to): (.+?)\s*$", re.MULTILINE)
BETWEEN_WORDS = re.compile(r"""[\s"'=<>();|&`,:@\[\]{}]+""")
SHELL_WORD = re.compile(r"""(?:\\.|"[^"]*"|'[^']*'|[^\s"'\\;|&<>()=`])+""", re.DOTALL)
ESCAPED_WORD = re.compile(r"""(?:\\.|[^\s\\=<>();|&`,:@\[\]{}])+""", re.DOTALL)
QUOTING = re.compile(r"""\\(.)|["']""", re.DOTALL)
BETWEEN_QUOTES = re.compile(r"""["'=<>();|&`\n]+""")


@dataclass(frozen=True)
class Denied:
    """A call that names a private path."""

    reason: ClassVar[str] = "This path is private to other folders. Ask the user if you need it."


@dataclass(frozen=True)
class Allowed:
    """A call that can run, and the names of the notes that it opens."""

    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class RealRoots:
    """The real paths that say which places are private."""

    memory: str
    private_notes: str
    private_folders: tuple[str, ...]
    projects: str

    def private(self, place: str, is_link: bool) -> bool:
        """Whether a normal absolute path is private. is_link is for the path itself."""
        if any(
            parts_below(place, root) is not None
            for root in (self.private_notes, *self.private_folders)
        ):
            return True
        parts = parts_below(place, self.memory)
        if parts is not None:
            return parts[:1] != ["shared"] and parts != ["profile.md"]
        parts = parts_below(place, self.projects) or []
        return (
            parts[1:2] == ["memory"]
            and project_below(parts[0], map(claude_name, self.private_folders), cut_alike=True)
            and not (is_link and len(parts) == 2)
        )


def with_tilde(text: str) -> str:
    return HOME_VARIABLE.sub("~", text)


def path_words(tool: str, tool_input: dict[str, Any]) -> set[str]:
    """Each word of a call that can be a path, with ~ for the home."""
    text = with_tilde(named_paths(tool, tool_input))
    fields = (tool_input.get(field) for field in PATH_FIELDS)
    whole = (
        text.split("\n")
        if tool == "apply_patch"
        else [with_tilde(value) for value in fields if isinstance(value, str)]
    )
    return {word for word in {*words_of(text), *whole} if word and len(word) <= PATH_CHARS}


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
