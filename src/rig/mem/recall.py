"""The notes that fit a prompt, and the text that shows them."""

from __future__ import annotations

from typing import TYPE_CHECKING

from rig.domain.recall import MIN_HEAD_WORDS, MIN_WORDS, query_words

if TYPE_CHECKING:
    import sqlite3

    from rig.domain.notes import Note

TOKENIZER = "porter unicode61"
WEIGHTS = (4.0, 4.0, 1.0)
REPO_BOOST = 1.3


def one_word_per_stem(db: sqlite3.Connection, words: list[str]) -> list[str]:
    """The words without a second form of the same word.

    The forms are those that the tokenizer of the ranking sees.
    """
    db.execute(f"CREATE VIRTUAL TABLE words USING fts5(word, tokenize='{TOKENIZER}')")
    db.execute("CREATE VIRTUAL TABLE stems USING fts5vocab(words, instance)")
    db.executemany("INSERT INTO words(rowid, word) VALUES (?, ?)", enumerate(words))
    stems: dict[int, list[str]] = {}
    for row, stem in db.execute("SELECT doc, term FROM stems ORDER BY doc, offset"):
        stems.setdefault(row, []).append(stem)
    first: dict[tuple[str, ...], str] = {}
    for row, parts in stems.items():
        first.setdefault(tuple(parts), words[row])
    return list(first.values())


def recall(notes: list[Note], prompt: str, repo: str, limit: int = 3) -> list[Note]:
    """The notes that fit the prompt, best first."""
    words = query_words(prompt)
    if len(words) < MIN_WORDS or not notes:
        return []
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(":memory:")) as db:
        words = one_word_per_stem(db, words)
        if len(words) < MIN_WORDS:
            return []
        db.execute(
            f"CREATE VIRTUAL TABLE docs USING fts5(name, description, body, tokenize='{TOKENIZER}')"
        )
        db.executemany(
            "INSERT INTO docs(rowid, name, description, body) VALUES (?, ?, ?, ?)",
            ((i, f"{n.path.stem} {n.name}", n.description, n.body) for i, n in enumerate(notes)),
        )

        in_head: dict[int, int] = {}
        for word in words:
            for (row,) in db.execute(
                "SELECT rowid FROM docs WHERE docs MATCH ?", (f'{{name description}} : "{word}"',)
            ):
                in_head[row] = in_head.get(row, 0) + 1
        needed = min(MIN_HEAD_WORDS, len(words))
        scores = db.execute(
            "SELECT rowid, -bm25(docs, ?, ?, ?) FROM docs WHERE docs MATCH ?",
            (*WEIGHTS, " OR ".join(f'"{word}"' for word in words)),
        )
        ranked = sorted(
            (
                -score * (REPO_BOOST if repo and notes[row].repo == repo else 1),
                str(notes[row].path),
                row,
            )
            for row, score in scores
            if in_head.get(row, 0) >= needed
        )
        return [notes[row] for _, _, row in ranked[:limit]]
