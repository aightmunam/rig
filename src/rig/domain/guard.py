"""The words of a tool call that can name a path."""

from __future__ import annotations

import re
from typing import Any

FIELDS = ("command", "file_path", "path", "notebook_path", "pattern")
PATH_FIELDS = ("file_path", "path", "notebook_path")
PATCH_FILE = re.compile(r"^\*\*\* (?:(?:Add|Update|Delete) File|Move to): (.+?)\s*$", re.MULTILINE)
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
