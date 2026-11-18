"""Link, sync and check the ~/thoughts notes repo."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import socket
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Callable, Mapping


@dataclass(frozen=True)
class Settings:
    repo: Path
    user: str
    host: str
    log_dir: Path
    lock_wait: float
    notify: list[str]


OSASCRIPT_NOTIFY = (
    "osascript",
    "-e", "on run argv",
    "-e", 'display notification (item 1 of argv) with title "rig thoughts"',
    "-e", "end run",
)


def settings_from_env(env: Mapping[str, str]) -> Settings:
    home = Path(env["HOME"])
    return Settings(
        repo=Path(env.get("RIG_THOUGHTS_REPO") or home / "thoughts"),
        user=env["USER"],
        host=env.get("RIG_THOUGHTS_HOST") or socket.gethostname().split(".")[0],
        log_dir=Path(env.get("RIG_THOUGHTS_LOG_DIR") or home / "Library" / "Logs" / "rig"),
        lock_wait=float(env.get("RIG_THOUGHTS_LOCK_WAIT") or "300"),
        notify=[env["RIG_THOUGHTS_NOTIFY"]] if env.get("RIG_THOUGHTS_NOTIFY") else list(OSASCRIPT_NOTIFY),
    )


LINKS: dict[str, Callable[[Settings, str], Path]] = {
    "shared": lambda s, repo: s.repo / "repos" / repo / "shared",
    "global": lambda s, repo: s.repo / "global",
    "<user>": lambda s, repo: s.repo / "repos" / repo / s.user,
}


class Step(Enum):
    LOCK = "lock"
    RECOVER = "recover"
    COMMIT = "commit"
    FETCH = "fetch"
    MERGE = "merge"
    PUSH = "push"


class Resolution(Enum):
    COPY = "copy"
    KEEP_OURS = "keep_ours"
    KEEP_THEIRS = "keep_theirs"
    DROP = "drop"


RESOLUTIONS: dict[str, Resolution] = {
    "UU": Resolution.COPY,
    "AA": Resolution.COPY,
    "UD": Resolution.KEEP_OURS,
    "AU": Resolution.KEEP_OURS,
    "DU": Resolution.KEEP_THEIRS,
    "UA": Resolution.KEEP_THEIRS,
    "DD": Resolution.DROP,
}


@dataclass(frozen=True)
class SyncState:
    time: str
    ok: bool
    exit_code: int
    step: str | None
    error: str | None
    head: str | None
    pushed: str | None
    committed: bool
    conflicts: list[str]
    alerted: bool


class SyncFailed(Exception):
    def __init__(self, step: Step, error: str):
        super().__init__(f"{step.value}: {error}")
        self.step = step
        self.error = error


@dataclass(frozen=True)
class Action:
    kind: str
    path: str
    detail: str


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str


SUBCOMMANDS = {
    "sync": "Commit, merge and push the ~/thoughts repo.",
    "init": "Link the thoughts/ folder of this checkout to ~/thoughts.",
    "status": "Check the links of this checkout and the last sync.",
    "unhook": "Remove the old thoughts git hooks from this checkout.",
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="rig thoughts", description=__doc__)
    sub = parser.add_subparsers(dest="command", metavar="<command>", required=True)
    for name, text in SUBCOMMANDS.items():
        p = sub.add_parser(name, help=text, description=text)
        p.add_argument("--json", action="store_true", help="print machine-readable JSON")
        if name == "sync":
            p.add_argument("-m", "--message", help="the commit message")
        if name in ("init", "unhook"):
            p.add_argument("--dry-run", action="store_true", help="print the actions, and change nothing")
    return parser


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "sync":
        state = sync(settings_from_env(os.environ), args.message)
        if args.json:
            print(json.dumps(asdict(state)))
        elif not state.ok:
            print(f"error: rig thoughts sync failed at {state.step}: {state.error}", file=sys.stderr)
        return state.exit_code
    print(f"error: rig thoughts {args.command} is not implemented", file=sys.stderr)
    return 1


def default_message(paths: list[str]) -> str:
    first, *rest = sorted(paths)
    return f"Update {first} and {len(rest)} more" if rest else f"Update {first}"


def conflict_name(path: str, host: str, sha: str) -> str:
    return f"{path}.{host}-{sha}.conflict"


def should_alert(prev: SyncState | None, new: SyncState) -> bool:
    return not new.ok and (prev is None or prev.ok or not prev.alerted)


def link_targets(s: Settings, repo: str) -> dict[str, Path]:
    return {s.user if name == "<user>" else name: target(s, repo) for name, target in LINKS.items()}


GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_SSH_COMMAND": "ssh -o BatchMode=yes"}
NETWORK_TIMEOUT = 120
NOTIFY_TIMEOUT = 10
LOCK_POLL = 0.5
EX_TEMPFAIL = 75


def state_path(s: Settings) -> Path:
    return s.log_dir / "thoughts-sync.json"


def log_path(s: Settings) -> Path:
    return s.log_dir / "thoughts-sync.log"


def read_state(s: Settings) -> SyncState | None:
    try:
        return SyncState(**json.loads(state_path(s).read_text()))
    except (OSError, ValueError, TypeError):
        return None


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def git(repo: Path, *args: str, step: Step, check: bool = True, timeout: float | None = None) -> subprocess.CompletedProcess:
    try:
        r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                           env={**os.environ, **GIT_ENV}, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise SyncFailed(step, f"git {' '.join(args)} timed out after {timeout} s") from None
    if check and r.returncode:
        raise SyncFailed(step, stderr_tail(r))
    return r


def stderr_tail(r: subprocess.CompletedProcess) -> str:
    return "\n".join(r.stderr.decode(errors="replace").splitlines()[-20:])


def out(r: subprocess.CompletedProcess) -> str:
    return r.stdout.decode().strip()


def resolve_conflict(repo: Path, path: str, code: str, host: str, sha: str) -> str | None:
    resolution = RESOLUTIONS.get(code)
    if resolution is Resolution.COPY:
        copy = conflict_name(path, host, sha)
        (repo / path).write_bytes(git(repo, "show", f":3:{path}", step=Step.MERGE).stdout)
        (repo / copy).write_bytes(git(repo, "show", f":2:{path}", step=Step.MERGE).stdout)
        git(repo, "add", "--", path, copy, step=Step.MERGE)
        return copy
    if resolution is Resolution.KEEP_OURS:
        git(repo, "checkout", "--ours", "--", path, step=Step.MERGE)
    elif resolution is Resolution.KEEP_THEIRS:
        git(repo, "checkout", "--theirs", "--", path, step=Step.MERGE)
    elif resolution is Resolution.DROP:
        git(repo, "rm", "-q", "--", path, step=Step.MERGE)
        return None
    else:
        raise SyncFailed(Step.MERGE, f"unknown conflict code {code!r} for {path}")
    git(repo, "add", "--", path, step=Step.MERGE)
    return None


def unmerged(repo: Path) -> list[tuple[str, str]]:
    entries = git(repo, "status", "--porcelain=v1", "--no-renames", "-z", step=Step.MERGE).stdout.decode().split("\0")
    return [(e[:2], e[3:]) for e in entries if e[:2] in RESOLUTIONS or "U" in e[:2]]


def is_ancestor(repo: Path, ref: str) -> bool:
    return git(repo, "merge-base", "--is-ancestor", ref, "HEAD", step=Step.MERGE, check=False).returncode == 0


def merge(s: Settings, upstream: str) -> list[str]:
    if is_ancestor(s.repo, upstream):
        return []
    sha = out(git(s.repo, "rev-parse", "--short=7", "HEAD", step=Step.MERGE))
    r = git(s.repo, "-c", "rerere.enabled=false", "-c", "merge.renames=false",
            "merge", "--no-edit", "-m", f"Merge {upstream}", upstream, step=Step.MERGE, check=False)
    if r.returncode == 0:
        return []
    try:
        conflicts = unmerged(s.repo)
        if not conflicts:
            raise SyncFailed(Step.MERGE, stderr_tail(r))
        copies = [resolve_conflict(s.repo, path, code, s.host, sha) for code, path in conflicts]
        git(s.repo, "commit", "-q", "--no-edit", step=Step.MERGE)
    except SyncFailed:
        git(s.repo, "merge", "--abort", step=Step.MERGE, check=False)
        raise
    return [copy for copy in copies if copy]


def fetch(repo: Path) -> None:
    git(repo, "fetch", "-q", "origin", step=Step.FETCH, timeout=NETWORK_TIMEOUT)


def push(repo: Path, branch: str, check: bool) -> subprocess.CompletedProcess:
    return git(repo, "push", "-q", "origin", f"HEAD:{branch}", step=Step.PUSH,
               check=check, timeout=NETWORK_TIMEOUT)


def acquire(lock, wait: float) -> bool:
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(LOCK_POLL)


def sync(s: Settings, message: str | None) -> SyncState:
    s.log_dir.mkdir(parents=True, exist_ok=True)
    if not (s.repo / ".git").is_dir():
        return record(s, read_state(s), SyncState(
            time=now(), ok=False, exit_code=1, step=Step.LOCK.value,
            error=f"not a git repo: {s.repo / '.git'} is missing", head=None, pushed=None,
            committed=False, conflicts=[], alerted=False))
    with open(s.repo / ".git" / "rig-sync.lock", "a") as lock:
        if not acquire(lock, s.lock_wait):
            state = SyncState(time=now(), ok=False, exit_code=EX_TEMPFAIL, step=Step.LOCK.value,
                              error=f"lock wait timed out after {s.lock_wait:g} s", head=None, pushed=None,
                              committed=False, conflicts=[], alerted=False)
            append_log(s, state)
            return state
        prev = read_state(s)
        committed, conflicts = False, []
        try:
            repo = s.repo
            git_dir = repo / ".git"
            if (git_dir / "MERGE_HEAD").exists():
                git(repo, "merge", "--abort", step=Step.RECOVER)
            if (git_dir / "rebase-merge").exists() or (git_dir / "rebase-apply").exists():
                git(repo, "rebase", "--abort", step=Step.RECOVER)
            branch = out(git(repo, "symbolic-ref", "--short", "HEAD", step=Step.RECOVER))
            upstream = f"origin/{branch}"
            git(repo, "add", "-A", step=Step.COMMIT)
            staged = [p for p in git(repo, "diff", "--cached", "--name-only", "-z", step=Step.COMMIT).stdout.decode().split("\0") if p]
            if staged:
                git(repo, "commit", "-q", "-m", message or default_message(staged), step=Step.COMMIT)
                committed = True
            fetch(repo)
            conflicts += merge(s, upstream)
            ahead = int(out(git(repo, "rev-list", "--count", f"{upstream}..HEAD", step=Step.PUSH)))
            first = push(repo, branch, check=False) if ahead else None
            if first and first.returncode:
                fetch(repo)
                if is_ancestor(repo, upstream):
                    raise SyncFailed(Step.PUSH, stderr_tail(first))
                conflicts += merge(s, upstream)
                push(repo, branch, check=True)
            new = SyncState(time=now(), ok=True, exit_code=0, step=None, error=None,
                            head=out(git(repo, "rev-parse", "HEAD", step=Step.PUSH)),
                            pushed=out(git(repo, "rev-parse", upstream, step=Step.PUSH)),
                            committed=committed, conflicts=conflicts, alerted=False)
        except SyncFailed as e:
            head = git(s.repo, "rev-parse", "HEAD", step=e.step, check=False)
            new = SyncState(time=now(), ok=False, exit_code=1, step=e.step.value, error=e.error,
                            head=out(head) or None, pushed=None,
                            committed=committed, conflicts=conflicts, alerted=False)
        return record(s, prev, new)


def write_state(s: Settings, state: SyncState) -> None:
    tmp = state_path(s).with_suffix(".json.tmp")
    tmp.write_text(json.dumps(asdict(state), indent=2) + "\n")
    os.replace(tmp, state_path(s))


def append_log(s: Settings, state: SyncState) -> None:
    line = (f"{state.time} ok={state.ok} step={state.step or '-'} head={state.head or '-'} "
            f"pushed={state.pushed or '-'} conflicts={len(state.conflicts)}\n")
    with open(log_path(s), "a") as log:
        log.write(line)


def alert_text(state: SyncState) -> str:
    first = next((line for line in (state.error or "").splitlines() if line.strip()), "no error text")
    return f"sync failed at {state.step}: {first}"


def notify(s: Settings, text: str) -> bool:
    try:
        return subprocess.run([*s.notify, text], capture_output=True, timeout=NOTIFY_TIMEOUT).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def record(s: Settings, prev: SyncState | None, new: SyncState) -> SyncState:
    alert = should_alert(prev, new)
    new = replace(new, alerted=not new.ok and not alert)
    write_state(s, new)
    append_log(s, new)
    if alert:
        new = replace(new, alerted=notify(s, alert_text(new)))
        write_state(s, new)
    return new
