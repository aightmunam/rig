"""Search and keep the notes of your agents."""
from __future__ import annotations

import argparse
import os
import sys


def session():
    """The home, the folder list and the access of the current folder."""
    from pathlib import Path

    from rig.mem.access import ACCESS, Folder, folder_of, mem_home, read_folders

    home = mem_home()
    folders = read_folders(home)
    try:
        kind = folder_of(Path.cwd(), home, folders)
    except FileNotFoundError:
        kind = Folder.WORK
    return home, folders, ACCESS[kind]


def shown(path, home) -> str:
    return str(path).replace(str(home), "~", 1)


def label(scope, access) -> str:
    return "" if scope in access.recall else f" [{scope.value}]"


def thought_pages(home, folders):
    """Yield (path, text, scope) of each page of ~/thoughts."""
    from rig.mem.notes import Scope, below, private_path, read_text

    for path in (home / "thoughts").rglob("*.md"):
        if path.name == "MEMORY.md":
            continue
        if below(os.path.realpath(path), folders.exclude):
            continue
        private = private_path(path, home, folders)
        text = read_text(path)
        if text is not None:
            yield path, text, Scope.PRIVATE if private else Scope.SHARED


def rank(docs, query: str, limit: int) -> list:
    """Return (path, snippet) of the best matches in docs, best first."""
    import re
    import sqlite3

    db = sqlite3.connect(":memory:")
    db.execute("CREATE VIRTUAL TABLE docs USING fts5(path UNINDEXED, name, body, tokenize='porter unicode61')")
    db.executemany("INSERT INTO docs VALUES (?, ?, ?)", docs)
    match = " OR ".join(f'"{word}"' for word in re.findall(r"\w+", query))
    return db.execute(
        "SELECT path, snippet(docs, 2, '', '', '...', 24) FROM docs WHERE docs MATCH ? ORDER BY rank LIMIT ?",
        (match, limit),
    ).fetchall()


def search(args) -> int:
    import re

    from rig.errors import RigError
    from rig.mem.notes import Scope, load_notes

    query = " ".join(args.words)
    if not re.search(r"\w", query):
        raise RigError("the query has no words", "rig mem search <words>")
    home, folders, access = session()
    sources = (
        ("Memories", ((n.path, f"{n.path.stem} {n.name} {n.description}", n.body, n.scope)
                      for n in load_notes(home, folders))),
        ("Thoughts", ((path, path.stem, text, scope) for path, text, scope in thought_pages(home, folders))),
    )
    found = False
    for title, items in sources:
        docs, labels = [], {}
        for path, name, text, scope in items:
            if scope not in access.search:
                continue
            docs.append((str(path), name.replace("_", " "), text))
            labels[str(path)] = label(scope, access)
        print(f"## {title}")
        for path, text in rank(docs, query, args.n):
            found = True
            print(shown(path, home) + labels[path])
            print("    " + " ".join(text.split()))
    return 0 if found else 1


def last_edit(home, link: str):
    """Return the date of the last edit of a Confluence page, or None."""
    import re
    import subprocess

    run = subprocess.run([home / ".agents/bin/atl", "page", link], capture_output=True, text=True)
    found = re.search(r"^Last edit: (\S+)", run.stdout, re.M)
    return found and found[1]


def check(args) -> int:
    """Print each note that needs a second look. Return the exit code."""
    import re
    from concurrent.futures import ThreadPoolExecutor

    from rig.mem.notes import Scope, load_notes, private_path, read_text

    home, folders, access = session()
    for note in sorted(load_notes(home, folders), key=lambda n: n.path):
        if note.scope not in access.search:
            continue
        text = read_text(note.path) or ""
        name = shown(note.path, home) + label(note.scope, access)
        for path in sorted(set(re.findall(r"~/[\w./+@-]*\w", text.replace(str(home), "~")))):
            target = home / path[2:]
            hidden = Scope.PRIVATE not in access.search and private_path(target, home, folders)
            if "..." not in path and not os.path.exists(target) and not hidden:
                print(f"{name}: missing path {path}")
        index = note.path.with_name("MEMORY.md")
        if note.repo and f"({note.path.name})" not in (read_text(index) or ""):
            print(f"{name}: not in MEMORY.md")

    rows = [row for page_map, text, scope in thought_pages(home, folders)
            if scope in access.search
            and page_map.name == "page-map.md" and page_map.parent.parent == home / "thoughts" / "global"
            for row in re.findall(r"\| (https://\S+) \| (\d{4}-\d\d-\d\d) \|", text)]
    with ThreadPoolExecutor(6) as pool:
        edits = list(pool.map(lambda row: last_edit(home, row[0]), rows))
    for (link, checked), edited in zip(rows, edits):
        if edited is None:
            print(f"{link}: could not be read")
        elif edited > checked:
            print(f"{link}: edited {edited}, checked {checked}")
    return 2 if None in edits else 0


def scope(args) -> int:
    from rig.errors import RigError
    from rig.mem.access import expand
    from rig.mem.notes import NoSuchNote, Scope, move_note

    home, folders, access = session()
    side = Scope(args.side)
    try:
        real = os.path.realpath(expand(args.note, home))
    except OSError:
        raise NoSuchNote() from None
    try:
        moved = move_note(real, side, home, folders, access.search)
    except OSError as e:
        raise RigError(f"cannot move the note: {e.strerror}", "check the permissions of ~/memory") from None
    print(f"moved to {side.value}" if moved else f"already {side.value}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="rig mem", description=__doc__)
    commands = parser.add_subparsers(metavar="<command>")
    p = commands.add_parser("search", help="Find notes and ~/thoughts pages that hold any of the words.")
    p.add_argument("-n", type=int, default=5, help="results in each list (default: 5)")
    p.add_argument("words", nargs="+")
    p.set_defaults(run=search)
    p = commands.add_parser("check", help="List the notes that need a second look. It changes nothing.")
    p.set_defaults(run=check)
    p = commands.add_parser("scope", help="Move a note of ~/memory to the shared or the private side.")
    p.add_argument("note", help="the path of the note")
    p.add_argument("side", choices=("shared", "private"))
    p.set_defaults(run=scope)
    return parser


def main(argv: list) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not hasattr(args, "run"):
        parser.print_help(sys.stderr)
        return 2
    from rig.errors import RigError
    from rig.mem.notes import NoSuchNote

    try:
        return args.run(args)
    except RigError as e:
        print(f"error: {e.msg}\nfix: {e.fix}", file=sys.stderr)
        return 1 if isinstance(e, NoSuchNote) else 2
