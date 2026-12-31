"""A note, its scope and the names of its project."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from itertools import takewhile
from pathlib import Path

INDEX_NAMES = ("MEMORY.md", "README.md")
HOME_PROJECT = "_home"
NAME_CHARS = 200
DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"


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
    """The name of the Claude note folder of a path, by the rule of Claude."""
    text = str(path)
    if not text.isascii():
        import unicodedata  # half a millisecond that a hook on a plain path does not need

        text = unicodedata.normalize("NFC", text)
    # Claude counts UTF-16 units, so a character above U+FFFF is two.
    name = re.sub(r"[^A-Za-z0-9]", lambda found: "-" * (1 + (found[0] > "\uffff")), text)
    return name if len(name) <= NAME_CHARS else f"{name[:NAME_CHARS]}-{name_hash(text)}"


def name_hash(text: str) -> str:
    """The hash that Claude puts after a name that it cuts."""
    units = text.encode("utf-16-le", "surrogatepass")
    value = 0
    for low, high in zip(units[::2], units[1::2]):
        value = (value * 31 + low + (high << 8)) % 2**32
    value = min(value, 2**32 - value)
    digits = DIGITS[value % 36]
    while value := value // 36:
        digits = DIGITS[value % 36] + digits
    return digits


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
