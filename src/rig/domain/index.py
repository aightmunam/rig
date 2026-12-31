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
    # Without the cut, each open link reads the rest of the text.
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
