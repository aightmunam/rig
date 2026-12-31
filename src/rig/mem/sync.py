"""Sync the shared side of ~/memory with its remote."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from rig import thoughts
from rig.domain.notes import INDEX_NAMES, Scope
from rig.errors import ConfigError, RigError
from rig.mem.access import read_folders
from rig.mem.link import RELINK, unshared_links
from rig.mem.notes import scope_of
from rig.mem.state import state_dir

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from rig.domain.access import Folders

ALLOWED_FILES = (".gitignore", "profile.md")
SHARED_PREFIX = "shared/"
LINK_MODES = ("120000", "160000")
DELETED_MODE = "000000"
RESET = '`git -C ~/memory reset --soft "$(git -C ~/memory merge-base HEAD @{upstream})"`'
REPAIR = (
    "`git -C ~/memory status` and `git -C ~/memory log --stat @{upstream}..` show them, and also "
    "look for notes below ~/memory/shared that your folder list makes private or that "
    "~/memory/private has too. Move each one out of the repo, such a note with "
    "`rig mem scope <note> private` from ~. If the private side already has a note with this name, "
    "merge the two, delete the shared one and delete its line in the shared MEMORY.md. If a commit "
    "that is not pushed holds one, also one that you deleted since then, run " + RESET
)
NOTIFY = [arg.replace('"rig thoughts"', '"rig mem"') for arg in thoughts.OSASCRIPT_NOTIFY]


def git(repo: Path, *args: str, data: bytes | None = None) -> bytes:
    r = subprocess.run(
        ["git", "-C", str(repo), *args], check=False, input=data, capture_output=True
    )
    if r.returncode:
        raise thoughts.SyncFailed(thoughts.Step.COMMIT, thoughts.stderr_tail(r))
    return r.stdout


def records(output: bytes) -> list[str]:
    return [os.fsdecode(part) for part in output.split(b"\0") if part]


def has_ref(repo: Path, ref: str) -> bool:
    return (
        subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "-q", "--verify", ref],
            check=False,
            capture_output=True,
        ).returncode
        == 0
    )


def remotes(repo: Path) -> list[str]:
    try:
        return git(repo, "remote").decode().split()
    except (thoughts.SyncFailed, OSError) as e:
        raise RigError(
            f"git cannot read ~/memory: {e}",
            "run `git -C ~/memory status` and correct what it says",
        ) from None


def tracked(repo: Path) -> Iterator[tuple[str, bool]]:
    """Each path of the index that is not deleted, and whether it is a link."""
    deleted = set(records(git(repo, "ls-files", "-d", "-z")))
    for record in records(git(repo, "ls-files", "-s", "-z")):
        meta, path = record.split("\t", 1)
        if path not in deleted:
            yield path, meta.split()[0] in LINK_MODES


def changed(repo: Path) -> Iterator[tuple[str, bool]]:
    for record in records(
        git(repo, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all")
    ):
        path = record[3:]
        if os.path.lexists(repo / path):
            yield path, path.endswith("/") or os.path.islink(repo / path)


def unpushed(repo: Path) -> Iterator[tuple[str, bool]]:
    """Each path that a commit to push holds the text of, and whether it is a link.

    A merge commit counts only for the text that none of its parents has.
    """
    if not has_ref(repo, "HEAD"):
        return
    upstream = "origin/" + git(repo, "symbolic-ref", "--short", "HEAD").decode().strip()
    commits = git(repo, "rev-list", f"{upstream}..HEAD" if has_ref(repo, upstream) else "HEAD")
    parts = records(
        git(
            repo,
            "diff-tree",
            "--stdin",
            "--root",
            "-c",
            "-r",
            "--no-renames",
            "--no-commit-id",
            "--raw",
            "-z",
            data=commits,
        )
    )
    for meta, path in zip(parts[::2], parts[1::2]):
        parents = len(meta) - len(meta.lstrip(":"))
        mode = meta.split()[parents]
        if mode != DELETED_MODE:
            yield path, mode in LINK_MODES


def may_leave(path: str, home: Path, folders: Folders) -> bool:
    repo = home / "memory"
    if not os.path.lexists(repo / path):
        return False
    if path in ALLOWED_FILES:
        return True
    if (
        not path.startswith(SHARED_PREFIX)
        or scope_of(repo / path, home, folders) is not Scope.SHARED
    ):
        return False
    private = repo / "private" / path.removeprefix(SHARED_PREFIX)
    return private.name in INDEX_NAMES or not os.path.lexists(private)


def outside_paths(home: Path, folders: Folders) -> list[str]:
    """The paths that a push of ~/memory must not carry."""
    repo = home / "memory"
    found = (*tracked(repo), *changed(repo), *unpushed(repo))
    return sorted(
        {path for path, is_link in found if is_link or not may_leave(path, home, folders)}
    )


def settings(home: Path, check: Callable[[], str | None] | None = None) -> thoughts.Settings:
    return thoughts.Settings(
        repo=home / "memory",
        user="",
        host=socket.gethostname().split(".")[0],
        log_dir=state_dir(home) / "sync",
        lock_wait=300,
        notify=NOTIFY,
        check=check,
    )


def sync_shared(home: Path, message: str | None) -> int:
    repo = home / "memory"
    if not (repo / ".git").is_dir():
        raise RigError(
            "~/memory is not a git repo", "run `git init ~/memory`, add a remote and push once"
        )
    if "origin" not in remotes(repo):
        print("no remote")
        return 0
    fixes = []

    def check() -> str | None:
        try:
            folders = read_folders(home)
            if links := unshared_links(home, folders):
                fixes.append(
                    f"{RELINK}. If a commit that is not pushed holds a note of these folders, "
                    f"also run {RESET}"
                )
                return f"folders that link to the shared side and are not shared: {len(links)}"
            bad = outside_paths(home, folders)
        except ConfigError as e:
            fixes.append(e.fix)
            return e.msg
        if not bad:
            return None
        fixes.append(REPAIR)
        return f"paths outside the shared side: {len(bad)}"

    state = thoughts.sync(settings(home, check), message)
    if state.ok:
        return 0
    print(f"error: rig mem sync failed at {state.step}: {state.error}", file=sys.stderr)
    if not fixes:
        return state.exit_code
    print(f"fix: {fixes[0]}", file=sys.stderr)
    return 2


def last_sync(home: Path) -> str:
    state = thoughts.read_state(settings(home))
    if state is None:
        return "never"
    return f"{state.time} {'ok' if state.ok else f'failed at {state.step}'}"
