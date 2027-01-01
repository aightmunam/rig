"""Answer the hooks of the agent CLIs. A hook prints its JSON or nothing, and never fails."""

from __future__ import annotations

import os
import signal
import sys
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rig.domain.access import ACCESS
from rig.domain.notes import claude_name
from rig.mem.access import folder_of, mem_home, read_folders
from rig.mem.notes import load_notes, prompt_roots, read_text
from rig.mem.notes import shown as short_path
from rig.mem.state import (
    CLIS,
    PROFILE_CHARS,
    forget,
    log_event,
    mark_shown,
    note_key,
    profile_path,
    remove_old_sessions,
    shown,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import FrameType

    from rig.domain.access import Folder, Folders

TIME_LIMIT = 0.9


@dataclass(frozen=True)
class Call:
    home: Path
    folders: Folders
    kind: Folder
    cwd: Path
    session: str
    payload: dict[str, Any]
    log: dict[str, Any]
    later: list[Callable[[], None]]


class HookTimeout(Exception):
    pass


class UnknownHook(Exception):
    pass


class ProfileTooLong(Exception):
    pass


def mem_off() -> bool:
    return bool(os.environ.get("RIG_MEM_OFF"))


def checkout_of(folder: Path, gitdir: str) -> Path:
    """The main checkout of a folder whose .git file names gitdir."""
    path = Path(os.path.realpath(folder / gitdir))
    if path.parent.name != "worktrees":
        return folder
    common = path.parent.parent
    return common.parent if common.name == ".git" else common


def main_checkout(cwd: Path) -> Path | None:
    """The main checkout of a folder, also from a worktree."""
    for folder in (cwd, *cwd.parents):
        dot_git = folder / ".git"
        if dot_git.is_dir():
            return folder
        text = read_text(dot_git) if dot_git.is_file() else None
        if text and text.startswith("gitdir:"):
            return checkout_of(folder, text.removeprefix("gitdir:").strip())
    return None


def repo_name(cwd: Path, home: Path) -> str:
    checkout = main_checkout(cwd)
    if checkout is None:
        return ""
    return claude_name(os.path.realpath(checkout)).removeprefix(
        claude_name(os.path.realpath(home)) + "-"
    )


def profile_text(home: Path) -> str:
    text = (read_text(profile_path(home)) or "").strip()
    if len(text) > PROFILE_CHARS:
        raise ProfileTooLong
    return text


def start(call: Call) -> str:
    remove_old_sessions(call.home)
    source = call.payload.get("source")
    if source == "compact":
        forget(call.home, call.session)
    if mem_off() or source not in ("startup", "clear", "compact"):
        return ""
    return profile_text(call.home)


def prompt(call: Call) -> str:
    from rig.domain.recall import recall_text
    from rig.mem.recall import recall

    seen = shown(call.home, call.session)
    notes = [
        n
        for n in load_notes(call.home, call.folders)
        if n.scope in ACCESS[call.kind].recall and note_key(n.path) not in seen
    ]
    found = recall(notes, call.payload["prompt"], repo_name(call.cwd, call.home))
    text, used = recall_text(found, lambda path: short_path(path, call.home))
    call.log["notes"] = [
        short_path(n.path, call.home) if n.scope.value == "shared" else "private" for n in used
    ]
    call.later.append(lambda: mark_shown(call.home, call.session, [n.path for n in used]))
    return text


def compact(call: Call) -> str:
    forget(call.home, call.session)
    return ""


def check_call(call: Call) -> dict[str, str]:
    from rig.domain.guard import Denied
    from rig.mem.guard import guard

    answer = guard(call.payload, call.home, call.folders)
    if isinstance(answer, Denied):
        return {"permissionDecision": "deny", "permissionDecisionReason": answer.reason}
    if answer.notes:
        call.log.update(event="opened", notes=answer.notes)
    return {}


def link_new_notes(home: Path, folders: Folders) -> None:
    from rig.mem.link import LinkBusy, link_all

    with suppress(LinkBusy):
        link_all(home, folders)


def adds_context(handler: Callable[[Call], str]) -> Callable[[Call], dict[str, str]]:
    return lambda call: {"additionalContext": text} if (text := handler(call)) else {}


HANDLERS = {
    "start": adds_context(start),
    "prompt": adds_context(prompt),
    "compact": adds_context(compact),
    "guard": check_call,
}


def access_changed(home: Path, folders: Folders, roots: dict[Path | str, str] | None) -> bool:
    if roots is None:
        return False
    return read_folders(home) != folders or any(
        os.path.realpath(root) != real for root, real in roots.items()
    )


def run_hook(word: str, cli: str, stdin: str, later: list[Callable[[], None]]) -> str:
    """The output of a hook. What must happen after the output is printed goes into later."""
    import json

    began = time.monotonic()
    if word not in HANDLERS or cli not in CLIS:
        raise UnknownHook
    if word == "prompt" and mem_off():
        return ""
    home = mem_home()
    payload = json.loads(stdin)
    cwd, session, event = (
        Path(payload["cwd"]),
        str(payload["session_id"]),
        payload["hook_event_name"],
    )
    folders = read_folders(home)
    roots: dict[Path | str, str] | None = {} if word == "prompt" else None
    pending: list[Callable[[], None]] = []
    with prompt_roots.set(roots):
        kind = folder_of(cwd, home, folders)
        log: dict[str, Any] = {"event": word, "session": session[:80], "folder": kind.value}
        answer = HANDLERS[word](Call(home, folders, kind, cwd, session, payload, log, pending))
    if access_changed(home, folders, roots):
        return ""
    later.extend(pending)
    log["ms"] = round((time.monotonic() - began) * 1000)
    if log["event"] != "guard":
        later.append(lambda: log_event(home, cli, log))
    if word == "start" and cli == "claude":
        later.append(lambda: link_new_notes(home, folders))
    return json.dumps({"hookSpecificOutput": {"hookEventName": event, **answer}}) if answer else ""


def time_out(signum: int, frame: FrameType | None) -> None:
    raise HookTimeout


def print_now(output: str) -> None:
    """Print the output, or raise with nothing left in the buffer for the exit to flush."""
    try:
        print(output, flush=True)
    except OSError:
        with suppress(OSError):
            sys.stdout.close()
        raise


def hook(argv: list[str]) -> int:
    word = argv[0] if argv else ""
    cli = argv[2] if argv[1:2] == ["--cli"] and len(argv) == 3 else ""
    later: list[Callable[[], None]] = []
    deadline = time.monotonic() + TIME_LIMIT
    try:
        signal.signal(signal.SIGALRM, time_out)
        signal.setitimer(signal.ITIMER_REAL, TIME_LIMIT)
        try:
            output = run_hook(word, cli, sys.stdin.buffer.read().decode("utf-8", "replace"), later)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
        if output:
            print_now(output)
        signal.setitimer(signal.ITIMER_REAL, max(deadline - time.monotonic(), 0.001))
        try:
            for act in later:
                act()
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
    except Exception as e:  # noqa: BLE001 - a hook never fails, so it logs each error
        log_event(
            mem_home(),
            cli,
            {"event": word if word in HANDLERS else "unknown", "error": type(e).__name__},
        )
    return 0
