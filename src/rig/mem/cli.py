"""Search and keep the notes of your agents."""

from __future__ import annotations

import os
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import argparse
    from collections.abc import Iterator
    from pathlib import Path

    from rig.domain.access import Access, Folders
    from rig.domain.notes import Note, Scope
    from rig.errors import RigError


def session() -> tuple[Path, Folders, Access]:
    """The home, the folder list and the access of the current folder."""
    from pathlib import Path

    from rig.domain.access import ACCESS, Folder
    from rig.mem.access import folder_of, mem_home, read_folders

    home = mem_home()
    folders = read_folders(home)
    try:
        kind = folder_of(Path.cwd(), home, folders)
    except FileNotFoundError:
        kind = Folder.WORK
    return home, folders, ACCESS[kind]


def label(scope: Scope, access: Access) -> str:
    return "" if scope in access.recall else f" [{scope.value}]"


def thought_pages(home: Path, folders: Folders) -> Iterator[tuple[Path, Scope]]:
    """Yield (path, scope) of each page of ~/thoughts."""
    from rig.mem.notes import page_scope

    for path in (home / "thoughts").rglob("*.md"):
        scope = page_scope(path, home, folders)
        if path.name != "MEMORY.md" and scope:
            yield path, scope


def hidden(path: Path, home: Path, folders: Folders, allowed: tuple[Scope, ...]) -> bool:
    """Whether the path, or a folder on the way to it, has a scope that is not allowed."""
    from rig.mem.notes import page_scope

    return any(page_scope(place, home, folders) not in allowed for place in (path, *path.parents))


def rank(docs: list[tuple[str, str, str]], query: str, limit: int) -> list[tuple[str, str]]:
    """Return (path, snippet) of the best matches in docs, best first."""
    import re
    import sqlite3

    db = sqlite3.connect(":memory:")
    db.execute(
        "CREATE VIRTUAL TABLE docs "
        "USING fts5(path UNINDEXED, name, body, tokenize='porter unicode61')"
    )
    db.executemany("INSERT INTO docs VALUES (?, ?, ?)", docs)
    match = " OR ".join(f'"{word}"' for word in re.findall(r"\w+", query))
    return db.execute(
        "SELECT path, snippet(docs, 2, '', '', '...', 24) FROM docs "
        "WHERE docs MATCH ? ORDER BY rank LIMIT ?",
        (match, limit),
    ).fetchall()


def search(args: argparse.Namespace) -> int:
    import re

    from rig.errors import RigError
    from rig.mem.notes import best_paths, load_notes, read_text, shown
    from rig.mem.state import log_event

    query = " ".join(args.words)
    if not re.search(r"\w", query):
        raise RigError("the query has no words", "rig mem search <words>")
    home, folders, access = session()
    sources = (
        (
            "Memories",
            (
                (n.path, f"{n.path.stem} {n.name} {n.description}", n.body, n.scope)
                for n in load_notes(home, folders)
            ),
        ),
        (
            "Thoughts",
            (
                (path, path.stem, text, scope)
                for path, scope in best_paths(thought_pages(home, folders))
                if (text := read_text(path)) is not None
            ),
        ),
    )
    log_event(home, "search", {"event": "search"})
    found = False
    for title, items in sources:
        docs: list[tuple[str, str, str]] = []
        labels: dict[str, str] = {}
        for path, name, text, scope in items:
            if scope not in access.search:
                continue
            docs.append((str(path), name.replace("_", " "), text))
            labels[str(path)] = label(scope, access)
        print(f"## {title}")
        for file, text in rank(docs, query, args.n):
            found = True
            print(shown(file, home) + labels[file])
            print("    " + " ".join(text.split()))
    return 0 if found else 1


def last_edit(home: Path, link: str) -> str | None:
    """Return the date of the last edit of a Confluence page, or None."""
    import re
    import subprocess

    try:
        run = subprocess.run(
            [home / ".agents/bin/atl", "page", link], check=False, capture_output=True, text=True
        )
    except OSError:
        return None
    found = re.search(r"^Last edit: (\S+)", run.stdout, re.MULTILINE)
    return found[1] if found else None


def note_problems(note: Note, home: Path, folders: Folders, access: Access) -> Iterator[str]:
    """Yield why a note needs a second look."""
    import re
    from pathlib import Path

    from rig.domain.notes import Scope
    from rig.mem.notes import index_links, location, read_text, scope_of

    text = read_text(note.path) or ""
    for path in sorted(set(re.findall(r"~/[\w./+@-]*\w", text.replace(str(home), "~")))):
        target = home / path[2:]
        secret = Scope.PRIVATE not in access.search and hidden(target, home, folders, access.search)
        if "..." not in path and not os.path.exists(target) and not secret:
            yield f"missing path {path}"
    if note.repo and not any(
        link in (read_text(index) or "")
        for index, link in index_links(Path(location(note.path)), home)
        if scope_of(index, home, folders) in access.search
    ):
        yield "not in MEMORY.md"


def checked_pages(home: Path, folders: Folders, access: Access) -> list[tuple[str, str]]:
    """(link, date of the check) of each Confluence page that a page map of the thoughts names."""
    import re

    from rig.mem.notes import read_text

    return [
        row
        for page_map, scope in thought_pages(home, folders)
        if scope in access.search
        and page_map.name == "page-map.md"
        and page_map.parent.parent == home / "thoughts" / "global"
        for row in re.findall(
            r"\| (https://\S+) \| (\d{4}-\d\d-\d\d) \|", read_text(page_map) or ""
        )
    ]


def page_problems(rows: list[tuple[str, str]], edits: list[str | None]) -> Iterator[str]:
    """Yield the pages that were edited after their check, or could not be read."""
    for (link, checked), edited in zip(rows, edits):
        if edited is None:
            yield f"{link}: could not be read"
        elif edited > checked:
            yield f"{link}: edited {edited}, checked {checked}"


def check(args: argparse.Namespace) -> int:
    """Print each note that needs a second look. Return the exit code."""
    from concurrent.futures import ThreadPoolExecutor

    from rig.mem.notes import load_notes, shown

    home, folders, access = session()
    for note in sorted(load_notes(home, folders), key=lambda n: n.path):
        if note.scope not in access.search:
            continue
        name = shown(note.path, home) + label(note.scope, access)
        for problem in note_problems(note, home, folders, access):
            print(f"{name}: {problem}")
    rows = checked_pages(home, folders, access)
    with ThreadPoolExecutor(6) as pool:
        edits = list(pool.map(lambda row: last_edit(home, row[0]), rows))
    for line in page_problems(rows, edits):
        print(line)
    return 2 if None in edits else 0


def scope(args: argparse.Namespace) -> int:
    from rig.domain.access import expand
    from rig.domain.link import Dropped
    from rig.domain.notes import Scope
    from rig.errors import RigError
    from rig.mem.link import locked
    from rig.mem.notes import NoSuchNote, lost_lines, move_note, telling_messages

    home, folders, access = session()
    side = Scope(args.side)
    path = expand(args.note, home)
    try:
        real = os.path.realpath(path)
        if hidden(path.absolute(), home, folders, access.search):
            raise NoSuchNote()
    except OSError:
        raise NoSuchNote() from None
    dropped = Dropped()
    try:
        with locked(home):
            moved = move_note(real, side, home, folders, access.search, dropped)
    except OSError as e:
        for line in lost_lines(dropped, home):
            print(line)
        raise RigError(
            f"cannot move the note: {e.strerror}", "check the permissions of ~/memory"
        ) from None
    print(f"moved to {side.value}" if moved else f"already {side.value}")
    for line in lost_lines(dropped, home):
        print(line)
    if moved and side is Scope.PRIVATE and (home / "memory" / ".git").is_dir():
        print("if a sync pushed the note, it stays in the git history of the remote")
    for line in telling_messages(dropped, home, folders):
        print(line)
    return 0


def link(args: argparse.Namespace) -> int:
    from rig.mem.link import link

    home, folders, _ = session()
    return link(home, folders, args.dry_run)


def unlink(args: argparse.Namespace) -> int:
    from rig.mem.link import unlink

    home, folders, _ = session()
    return unlink(home, folders)


def sync(args: argparse.Namespace) -> int:
    from rig.mem.access import mem_home
    from rig.mem.sync import sync_shared

    return sync_shared(mem_home(), args.message)


def status(args: argparse.Namespace) -> int:
    from rig.errors import ConfigError
    from rig.mem.access import mem_home, read_folders
    from rig.mem.install import state_of
    from rig.mem.link import loose_notes
    from rig.mem.state import CLIS, status
    from rig.mem.sync import last_sync

    home = mem_home()
    try:
        folders = read_folders(home)
    except ConfigError:
        folders = None
    status(home, folders)
    outside = (
        "unknown without a folder list that can be read"
        if folders is None
        else loose_notes(home, folders)
    )
    print(f"notes outside ~/memory: {outside}")
    print(f"last sync: {last_sync(home)}")
    for cli in CLIS:
        print(f"{cli} hooks: {state_of(home, cli)}")
    return 0


def report(errors: list[RigError]) -> int:
    for e in errors:
        print(f"error: {e.msg}\nfix: {e.fix}", file=sys.stderr)
    return 2 if errors else 0


def install(args: argparse.Namespace) -> int:
    from rig.mem.access import mem_home
    from rig.mem.install import check_binary, chosen, each, install_one, problems

    home, clis = mem_home(), chosen(args.cli)
    if not args.check:
        check_binary()
        return report(each(home, clis, install_one))
    lines: list[str] = []
    errors = each(
        home,
        clis,
        lambda home, cli: lines.extend(f"{cli} {e}: {state}" for e, state in problems(home, cli)),
    )
    print("".join(f"{line}\n" for line in lines), end="")
    return report(errors) or (1 if lines else 0)


def uninstall(args: argparse.Namespace) -> int:
    from rig.mem.access import mem_home
    from rig.mem.install import chosen, each, uninstall_one

    return report(each(mem_home(), chosen([]), uninstall_one))


def build_parser() -> argparse.ArgumentParser:
    import argparse

    parser = argparse.ArgumentParser(prog="rig mem", description=__doc__)
    commands = parser.add_subparsers(metavar="<command>")
    p = commands.add_parser(
        "search", help="Find notes and ~/thoughts pages that hold any of the words."
    )
    p.add_argument("-n", type=int, default=5, help="results in each list (default: 5)")
    p.add_argument("words", nargs="+")
    p.set_defaults(run=search)
    p = commands.add_parser(
        "check", help="List the notes that need a second look. It changes nothing."
    )
    p.set_defaults(run=check)
    p = commands.add_parser(
        "scope", help="Move a note of ~/memory to the shared or the private side."
    )
    p.add_argument("note", help="the path of the note")
    p.add_argument("side", choices=("shared", "private"))
    p.set_defaults(run=scope)
    commands.add_parser(
        "hook",
        help="Answer a hook of an agent CLI: start, prompt, compact or guard, with JSON on stdin.",
    )
    p = commands.add_parser("install", help="Add the hooks to the config of the agent CLIs.")
    p.add_argument(
        "--check", action="store_true", help="change nothing, and list what is missing or changed"
    )
    p.add_argument("cli", nargs="*", help="claude, codex or gemini (default: all)")
    p.set_defaults(run=install)
    p = commands.add_parser("uninstall", help="Remove the hooks from the config of the agent CLIs.")
    p.set_defaults(run=uninstall)
    p = commands.add_parser(
        "link", help="Move the note folders of Claude to ~/memory and leave links."
    )
    p.add_argument(
        "--dry-run", action="store_true", help="change nothing, and count what would move"
    )
    p.set_defaults(run=link)
    p = commands.add_parser("unlink", help="Put the note folders of Claude back.")
    p.set_defaults(run=unlink)
    p = commands.add_parser("sync", help="Push and pull the shared side of ~/memory.")
    p.add_argument("-m", "--message", help="the commit message")
    p.set_defaults(run=sync)
    p = commands.add_parser("status", help="Show what the hooks did.")
    p.set_defaults(run=status)
    return parser


def main(argv: list[str]) -> int:
    if argv[:1] == ["hook"]:
        from rig.mem.hooks import hook

        return hook(argv[1:])
    parser = build_parser()
    args = parser.parse_args(argv)
    if not hasattr(args, "run"):
        parser.print_help(sys.stderr)
        return 2
    from rig.errors import RigError
    from rig.mem.notes import NoSuchNote

    try:
        code: int = args.run(args)
        return code
    except RigError as e:
        print(f"error: {e.msg}\nfix: {e.fix}", file=sys.stderr)
        return 1 if isinstance(e, NoSuchNote) else 2
