"""Sync the shared side of ~/memory with its remote."""
from __future__ import annotations

import os
import socket
import subprocess
import sys
from pathlib import Path

from rig import thoughts
from rig.errors import RigError
from rig.mem.state import state_dir

ALLOWED_FILES = (".gitignore", "profile.md")
SHARED_PREFIX = "shared/"
LINK_MODES = ("120000", "160000")
NOTIFY = [arg.replace('"rig thoughts"', '"rig mem"') for arg in thoughts.OSASCRIPT_NOTIFY]


def git(repo: Path, *args: str, data: bytes | None = None) -> bytes:
    r = subprocess.run(["git", "-C", str(repo), *args], input=data, capture_output=True)
    if r.returncode:
        raise thoughts.SyncFailed(thoughts.Step.COMMIT, thoughts.stderr_tail(r))
    return r.stdout


def records(output: bytes) -> list[str]:
    return [os.fsdecode(part) for part in output.split(b"\0") if part]


def has_ref(repo: Path, ref: str) -> bool:
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "-q", "--verify", ref],
                          capture_output=True).returncode == 0


def tracked(repo: Path):
    for record in records(git(repo, "ls-files", "-s", "-z")):
        meta, path = record.split("\t", 1)
        yield path, meta.split()[0] in LINK_MODES


def changed(repo: Path):
    for record in records(git(repo, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all")):
        path = record[3:]
        yield path, path.endswith("/") or os.path.islink(repo / path)


def unpushed(repo: Path):
    if not has_ref(repo, "HEAD"):
        return
    upstream = "origin/" + git(repo, "symbolic-ref", "--short", "HEAD").decode().strip()
    commits = git(repo, "rev-list", f"{upstream}..HEAD" if has_ref(repo, upstream) else "HEAD")
    parts = records(git(repo, "diff-tree", "--stdin", "--root", "-m", "-r", "--no-renames",
                        "--no-commit-id", "--raw", "-z", data=commits))
    for meta, path in zip(parts[::2], parts[1::2]):
        yield path, meta.split()[1] in LINK_MODES


def outside_paths(repo: Path) -> list[str]:
    """The paths that a push of this repo must not carry."""
    found = (*tracked(repo), *changed(repo), *unpushed(repo))
    return sorted({path for path, is_link in found
                   if is_link or not (path in ALLOWED_FILES or path.startswith(SHARED_PREFIX))})


def settings(home: Path, check=None) -> thoughts.Settings:
    return thoughts.Settings(repo=home / "memory", user="", host=socket.gethostname().split(".")[0],
                             log_dir=state_dir(home) / "sync", lock_wait=300, notify=NOTIFY, check=check)


def sync_shared(home: Path, message: str | None) -> int:
    repo = home / "memory"
    if not (repo / ".git").is_dir():
        raise RigError("~/memory is not a git repo", "run `git init ~/memory`, add a remote and push once")
    if "origin" not in git(repo, "remote").decode().split():
        print("no remote")
        return 0
    refused = []

    def check() -> str | None:
        bad = outside_paths(repo)
        if not bad:
            return None
        refused.append(len(bad))
        return f"paths outside the shared side: {len(bad)}"

    state = thoughts.sync(settings(home, check), message)
    if state.ok:
        return 0
    print(f"error: rig mem sync failed at {state.step}: {state.error}", file=sys.stderr)
    if not refused:
        return state.exit_code
    print("fix: `git -C ~/memory status` and `git -C ~/memory log --stat @{upstream}..` show them. Move each "
          "one out of the repo. If a commit that is not pushed holds one, run "
          "`git -C ~/memory reset --soft @{upstream}`", file=sys.stderr)
    return 2


def last_sync(home: Path) -> str:
    state = thoughts.read_state(settings(home))
    if state is None:
        return "never"
    return f"{state.time} {'ok' if state.ok else f'failed at {state.step}'}"
