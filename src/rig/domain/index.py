"""The links of an index file such as MEMORY.md, the parts of a line that stay, and the lines
that can still tell about a note that left.
"""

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
    from unicodedata import normalize

    return normalize("NFC", normalize("NFC", text).casefold())


def written_forms(line: bytes) -> list[str]:
    """A line as written, without its percent codes, and both without Markdown escapes."""
    from urllib.parse import unquote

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


def with_decoded(text: bytes) -> bytes:
    """The text as written, and once more without its percent codes."""
    from urllib.parse import unquote_to_bytes  # slow to import, and each hook loads this module

    return text + b"\n" + unquote_to_bytes(text)


def holds(text: bytes, names: list[str]) -> bool:
    """Whether the text has one of the names as a whole word."""
    both = with_decoded(text).decode(errors="surrogateescape")
    return any(
        re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", both, re.IGNORECASE) for name in names
    )


def without_notes(
    line: bytes, own: list[bytes], names: list[str], there: Collection[bytes]
) -> bytes | None:
    """The line without the parts that leave, or None when rig is not sure which text is about
    which note.

    own has the paths of the notes that leave. A part that stays links a file of there and holds
    none of the names.
    """
    parted = split_line(line)
    if parted is None:
        return None
    stay = parted.without(own)
    if holds(stay.body, names) or any(p.target not in there for p in stay.parts):
        return None
    return stay.text


def below_links(lines: list[bytes], paths: list[bytes]) -> set[bytes]:
    """The lines that are indented below a line that links one of the paths."""
    if not paths:
        return set()
    link = link_to(paths)
    taken = {n for n, line in enumerate(lines) if link.search(with_decoded(line))}
    return indented_below(lines, taken)


def rest_of(
    line: bytes, own: list[bytes], names: list[str], there: Collection[bytes]
) -> tuple[bytes, list[bytes]]:
    """What stays of a line that links a note that leaves, and the other notes that go with it.

    The line goes as a whole when it links no other note, or when without_notes is not sure.
    """
    others = [path for path in link_targets(line) if not holds(path, names)]
    rest = without_notes(line, own, names, there) if others else b""
    return (b"", others) if rest is None else (rest, [])


def take_out(
    lines: list[bytes],
    own: list[bytes],
    names: list[str],
    there: Collection[bytes],
    below: set[bytes],
) -> tuple[list[bytes], list[bytes]]:
    """Take the links to the paths of own out of the lines of an index.

    Return the lines that stay, and the other notes of the lines that go as a whole. names has
    the name of each note that leaves, and there the paths that a part that stays may link. A
    line of below that changes is in below in its new form too.
    """
    link = link_to(own)
    kept, gone = [], []
    for line in lines:
        if not link.search(with_decoded(line)):
            kept.append(line)
            continue
        rest, lost = rest_of(line, own, names, there)
        gone += lost
        if rest:
            kept.append(rest)
            if line.rstrip(b"\r\n") in below:
                below.add(rest.rstrip(b"\r\n"))
    return kept, gone
