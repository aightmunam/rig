"""A note, its scope and the names of its project."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from itertools import takewhile
from pathlib import Path

INDEX_NAMES = ("MEMORY.md", "README.md")
HOME_PROJECT = "_home"


@dataclass(frozen=True)
class Note:
    path: Path
    name: str
    description: str
    body: str
    scope: Scope
    repo: str
    edited: str


class Scope(Enum):
    SHARED = "shared"
    PRIVATE = "private"


def claude_name(path: Path | str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def project_name(claude: str, prefix: str) -> str:
    """The folder name in ~/memory of a Claude project. No Claude name has a "_"."""
    if claude == prefix:
        return HOME_PROJECT
    short = claude.removeprefix(prefix + "-")
    return claude if short in ("", ".", "..") else short


def note_from(path: Path, text: str, scope: Scope, repo: str, edited: str) -> Note:
    """The note in a text. Its first line with words is the description when it names none."""
    fields, body = parse(text)
    description = fields.get("description") or next(
        (line.strip() for line in body.split("\n") if line.strip()), ""
    )
    return Note(path, fields.get("name") or path.stem, description, body, scope, repo, edited)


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
