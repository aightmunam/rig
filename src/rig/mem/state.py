"""What the hooks keep in ~/.local/state/rig/mem.

The notes that a session saw, and one log line for each event.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from rig.domain.access import Folders, ListState

CLIS = ("claude", "codex", "gemini")
LOGS = (*CLIS, "search", "unknown")
LINE_BYTES = 4096
SESSION_DAYS = 30
STATUS_DAYS = 30
PROFILE_CHARS = 2000


def state_dir(home: Path) -> Path:
    return home / ".local" / "state" / "rig" / "mem"


def profile_path(home: Path) -> Path:
    return home / "memory" / "profile.md"


def digest(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def note_key(path: Path) -> str:
    return digest(str(path))


def session_dir(home: Path, session: str) -> Path:
    return state_dir(home) / "sessions" / digest(session)


def shown(home: Path, session: str) -> set[str]:
    """The keys of the notes that the session saw."""
    try:
        return set(os.listdir(session_dir(home, session)))
    except OSError:
        return set()


def mark_shown(home: Path, session: str, paths: list[Path]) -> None:
    folder = session_dir(home, session)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        for path in paths:
            (folder / note_key(path)).touch()
    except OSError:
        pass


def forget(home: Path, session: str) -> None:
    import shutil

    shutil.rmtree(session_dir(home, session), ignore_errors=True)


def remove_old_sessions(home: Path) -> None:
    limit = time.time() - SESSION_DAYS * 86400
    try:
        folders = list(os.scandir(state_dir(home) / "sessions"))
    except OSError:
        return
    for folder in folders:
        try:
            if folder.stat().st_mtime < limit:
                import shutil

                shutil.rmtree(folder.path, ignore_errors=True)
        except OSError:
            continue


def log_event(home: Path, cli: str, event: dict[str, Any]) -> None:
    """Add one line to the log of a CLI. Notes that make the line too long are left out."""
    import json

    record = {"time": int(time.time()), **event}
    while len(line := json.dumps(record) + "\n") >= LINE_BYTES and record.get("notes"):
        record["notes"] = record["notes"][:-1]
    if len(line) >= LINE_BYTES:
        return
    path = state_dir(home) / "log" / f"{cli if cli in LOGS else 'unknown'}.jsonl"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode())
        finally:
            os.close(fd)
    except OSError:
        pass


def read_log(home: Path, cli: str) -> list[dict[str, Any]]:
    import json

    try:
        lines = (state_dir(home) / "log" / f"{cli}.jsonl").read_bytes().splitlines()
    except OSError:
        return []
    events = []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def folder_list_state(home: Path) -> ListState:
    from rig.domain.access import ListBad, ListMissing, ListRead
    from rig.errors import ConfigError
    from rig.mem.access import read_folders

    try:
        folders = read_folders(home)
    except ConfigError:
        return ListBad()
    exists = (home / "memory" / "private" / "folders.txt").exists()
    return ListRead(folders) if exists else ListMissing()


def profile_state(home: Path) -> str:
    from rig.mem.notes import read_text

    text = read_text(profile_path(home))
    if text is None:
        return "cannot be read" if profile_path(home).exists() else "missing"
    size = len(text.strip())
    return f"{'too long' if size > PROFILE_CHARS else 'present'} ({size} characters)"


def use_counts(home: Path, folders: Folders, events: list[dict[str, Any]]) -> str:
    """How many shared notes the log shows as used. The log holds no path of a private note."""
    from rig.domain.access import expand
    from rig.domain.notes import Scope
    from rig.mem.notes import load_notes

    notes = {os.path.realpath(n.path) for n in load_notes(home, folders) if n.scope is Scope.SHARED}

    def logged(kind: str) -> set[str]:
        return {
            os.path.realpath(expand(path, home))
            for event in events
            if event.get("event") == kind
            for path in event.get("notes", ())
        } & notes

    seen = logged("prompt")
    searches = sum(event.get("event") == "search" for event in events)
    return (
        f"{len(seen)} of {len(notes)} notes shown, {len(seen & logged('opened'))} opened, "
        f"{searches} search{'' if searches == 1 else 'es'}, {len(notes - seen)} never shown"
    )


def when(event: dict[str, Any]) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(event.get("time", 0)))


def cli_line(cli: str, events: list[dict[str, Any]]) -> str:
    recalls = [e for e in events if e.get("event") == "prompt" and "error" not in e]
    errors = [e for e in events if "error" in e]
    last = "never"
    if recalls:
        count = len(recalls[-1].get("notes", ()))
        last = f"{when(recalls[-1])}, {count} note{'' if count == 1 else 's'}"
    error = f"{when(errors[-1])}, {errors[-1]['error']}" if errors else "none"
    return f"{cli}: last recall {last}; last error {error}"


def status(home: Path) -> int:
    from rig.domain.access import ListBad

    logs = {cli: read_log(home, cli) for cli in LOGS}
    since = time.time() - STATUS_DAYS * 86400
    recent = [
        event for events in logs.values() for event in events if event.get("time", 0) >= since
    ]
    folder_list = folder_list_state(home)
    print(f"folder list: {folder_list.state}")
    print(f"profile: {profile_state(home)}")
    counts = (
        "no counts without a folder list that can be read"
        if isinstance(folder_list, ListBad)
        else use_counts(home, folder_list.folders, recent)
    )
    print(f"{STATUS_DAYS} days: {counts}")
    print("gemini: opened notes are not counted, it has no guard")
    for cli in (*CLIS, *(["unknown"] if logs["unknown"] else [])):
        print(cli_line(cli, logs[cli]))
    return 0
