"""The links of an index file such as MEMORY.md, and the parts of a line that stay."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

LINK_TEXT = rb"\[(?:[^\[\]]|\[[^\[\]]*\])*"
NOTE_PATH = rb"((?!\s|\./)(?:(?!://|\]\()[^)#])*?\.md)"
BEFORE_PATH = rb"\(\s*<?(?:\./)*"
AFTER_PATH = rb"[\s>]*(?:[#\"'(][^)]*)?\)"
LINK_TARGET = re.compile(rb"\]" + BEFORE_PATH + NOTE_PATH + AFTER_PATH)
NOTE_LINK = re.compile(LINK_TEXT + LINK_TARGET.pattern)
MARKDOWN_ESCAPE = re.compile(r"\\([!-/:-@\[-`{-~])")


@dataclass(frozen=True)
class IndexPart:
    """A text with exactly one link to a note."""

    text: bytes

    @property
    def target(self) -> bytes:
        return link_targets(self.text)[0]


@dataclass(frozen=True)
class IndexLine:
    """A line whose parts each link one note."""

    marker: bytes
    parts: tuple[IndexPart, ...]
    end: bytes

    def without(self, targets: Collection[bytes]) -> IndexLine:
        return replace(self, parts=tuple(p for p in self.parts if p.target not in targets))

    @property
    def body(self) -> bytes:
        return b"; ".join(part.text for part in self.parts)

    @property
    def text(self) -> bytes:
        return self.marker + self.body + self.end


def link_targets(text: bytes) -> list[bytes]:
    """The path of each note that the text links."""
    # Without the cut, each link with a title or an anchor and no ")" reads the rest of the text.
    return LINK_TARGET.findall(text[: text.rfind(b")") + 1])


def link_to(paths: Iterable[bytes]) -> re.Pattern[bytes]:
    """The pattern of a link to one of the paths."""
    return re.compile(BEFORE_PATH + rb"(?:" + b"|".join(map(re.escape, paths)) + rb")" + AFTER_PATH)


def split_line(line: bytes) -> IndexLine | None:
    """The parts of a line, or None when rig is not sure which text is about which note.

    A part ends at "; " and links one note. The text before the first link goes: it can be
    about any of them.
    """
    body = line.rstrip(b"\r\n")
    start = re.match(rb"[ \t]*(?:(?:[-*+]|\d+\.)[ \t]+)?", body)
    marker = start[0] if start else b""
    texts = body[len(marker) :].split(b"; ")
    first = NOTE_LINK.search(texts[0])
    if (
        not first
        or any(len(link_targets(text)) != 1 for text in texts)
        or not all(map(NOTE_LINK.match, texts[1:]))
    ):
        return None
    texts[0] = texts[0][first.start() :]
    return IndexLine(marker, tuple(map(IndexPart, texts)), line[len(body) :])


def indented_below(lines: list[bytes], taken: Collection[int]) -> set[bytes]:
    """The lines that are indented below one of the taken lines, without their line ends.

    taken has the places of the lines in the list. A blank line does not end what is below.
    """
    found, depth = set(), None
    for place, line in enumerate(lines):
        if not line.strip():
            continue
        wide = line.expandtabs(4)
        indent = len(wide) - len(wide.lstrip())
        if depth is not None and indent > depth:
            found.add(line.rstrip(b"\r\n"))
        else:
            depth = indent if place in taken else None
    return found


def comparable(text: str) -> str:
    """A text in one Unicode form and one case."""
    from unicodedata import normalize  # a hook that reads no index does not need it

    return normalize("NFC", normalize("NFC", text).casefold())


def written_forms(line: bytes) -> list[str]:
    """A line as written, without its percent codes, and both without Markdown escapes."""
    from urllib.parse import unquote  # slow to import, and each hook loads this module

    text = line.decode(errors="surrogateescape")
    return [
        comparable(form)
        for plain in (text, unquote(text))
        for form in (plain, MARKDOWN_ESCAPE.sub(r"\1", plain))
    ]


def telling_lines(lines: list[bytes], names: Iterable[str], below: Collection[bytes]) -> list[int]:
    """The numbers of the lines that can still tell about a note that left.

    Such a line holds one of the names as a whole word, or is one of the lines below a link that
    was taken.
    """
    words = "|".join(re.escape(comparable(name)) for name in names)
    name = re.compile(rf"(?<![\w-])(?:{words})(?![\w-])")
    return [
        number
        for number, line in enumerate(lines, 1)
        if line.rstrip(b"\r\n") in below or any(map(name.search, written_forms(line)))
    ]
