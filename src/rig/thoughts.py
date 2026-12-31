"""Link, sync and check the ~/thoughts notes repo."""

from __future__ import annotations

import argparse
import fcntl
import getpass
import hashlib
import json
import math
import os
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import IO

from rig.checkout import git_env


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
    "-e",
    "on run argv",
    "-e",
    'display notification (item 1 of argv) with title "rig thoughts"',
    "-e",
    "end run",
)


def settings_from_env(env: Mapping[str, str]) -> Settings:
    if not env.get("HOME"):
        raise ValueError("HOME is not set")
    home = Path(env["HOME"])
    wait = env.get("RIG_THOUGHTS_LOCK_WAIT") or "300"
    try:
        lock_wait = float(wait)
    except ValueError:
        lock_wait = math.nan
    if not 0 <= lock_wait < math.inf:
        raise ValueError(f"RIG_THOUGHTS_LOCK_WAIT={wait!r} is not a number of seconds")
    try:
        user = env.get("USER") or getpass.getuser()
    except KeyError, OSError:
        raise ValueError("USER is not set") from None
    repo = Path(env.get("RIG_THOUGHTS_REPO") or home / "thoughts")
    return Settings(
        # The links hold this path, so it must not depend on the current dir.
        repo=repo if repo.is_absolute() else repo.resolve(),
        user=user,
        host=env.get("RIG_THOUGHTS_HOST") or socket.gethostname().split(".")[0],
        log_dir=Path(env.get("RIG_THOUGHTS_LOG_DIR") or home / "Library" / "Logs" / "rig"),
        lock_wait=lock_wait,
        notify=[env["RIG_THOUGHTS_NOTIFY"]]
        if env.get("RIG_THOUGHTS_NOTIFY")
        else list(OSASCRIPT_NOTIFY),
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
    def __init__(self, step: Step, error: str, conflicts: list[str] | None = None):
        super().__init__(f"{step.value}: {error}")
        self.step = step
        self.error = error
        self.conflicts = conflicts or []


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
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="rig thoughts", description=__doc__)
    sub = parser.add_subparsers(dest="command", metavar="<command>", required=True)
    for name, text in SUBCOMMANDS.items():
        p = sub.add_parser(name, help=text, description=text)
        p.add_argument("--json", action="store_true", help="print machine-readable JSON")
        if name == "sync":
            p.add_argument("-m", "--message", help="the commit message")
        if name == "init":
            p.add_argument(
                "--dry-run", action="store_true", help="print the actions, and change nothing"
            )
    return parser


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    try:
        s = settings_from_env(os.environ)
        if args.command == "sync":
            state = sync(s, args.message)
            if args.json:
                print(json.dumps(asdict(state)))
            elif not state.ok:
                print(
                    f"error: rig thoughts sync failed at {state.step}: {state.error}",
                    file=sys.stderr,
                )
            return state.exit_code
        if args.command == "status":
            return print_checks(status(s, Path.cwd()), args.json)
        actions = init(s, Path.cwd(), args.dry_run)
    except (GitError, OSError, ValueError, RuntimeError) as e:
        print(f"error: rig thoughts {args.command}: {e}", file=sys.stderr)
        return 1
    print_actions(actions, args.json)
    return 0


def print_actions(actions: list[Action], as_json: bool) -> None:
    if as_json:
        print(json.dumps([asdict(a) for a in actions]))
        return
    for a in actions:
        print(f"{a.kind} {a.path} {a.detail}")


def print_checks(checks: list[Check], as_json: bool) -> int:
    if as_json:
        print(json.dumps([asdict(c) for c in checks]))
    else:
        for c in checks:
            print(f"{'ok  ' if c.ok else 'FAIL'} {c.name}: {c.detail}")
    return 0 if all(c.ok for c in checks) else 1


def default_message(paths: list[str]) -> str:
    first, *rest = sorted(paths)
    return f"Update {first} and {len(rest)} more" if rest else f"Update {first}"


def conflict_name(path: str, host: str, sha: str) -> str:
    return f"{path}.{host}-{sha}.conflict"


def should_alert(prev: SyncState | None, new: SyncState) -> bool:
    return not new.ok and (prev is None or prev.ok or not prev.alerted)


def link_targets(s: Settings, repo: str) -> dict[str, Path]:
    return {s.user if name == "<user>" else name: target(s, repo) for name, target in LINKS.items()}


NETWORK_TIMEOUT = 120
NOTIFY_TIMEOUT = 10
LOCK_POLL = 0.5
EX_TEMPFAIL = 75
STALE_INDEX_LOCK = 600


def state_path(s: Settings) -> Path:
    return s.log_dir / "thoughts-sync.json"


def log_path(s: Settings) -> Path:
    return s.log_dir / "thoughts-sync.log"


def read_state(s: Settings) -> SyncState | None:
    try:
        return SyncState(**json.loads(state_path(s).read_text()))
    except OSError, ValueError, TypeError:
        return None


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def git(
    repo: Path,
    *args: str,
    step: Step,
    check: bool = True,
    timeout: float | None = None,
    ssh: str = "ssh",
) -> subprocess.CompletedProcess[bytes]:
    try:
        r = subprocess.run(
            ["git", "-C", str(repo), *args],
            check=False,
            capture_output=True,
            env={
                **git_env(),
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_SSH_COMMAND": f"{ssh} -o BatchMode=yes",
            },
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise SyncFailed(step, f"git {' '.join(args)} timed out after {timeout} s") from None
    except OSError as e:
        raise SyncFailed(step, str(e)) from None
    if check and r.returncode:
        raise SyncFailed(step, stderr_tail(r))
    return r


def stderr_tail(r: subprocess.CompletedProcess[bytes]) -> str:
    return "\n".join(r.stderr.decode(errors="replace").splitlines()[-20:])


def out(r: subprocess.CompletedProcess[bytes]) -> str:
    return r.stdout.decode().strip()


def resolve_conflict(repo: Path, path: str, code: str, host: str, sha: str) -> str | None:
    def run(*args: str) -> None:
        # A note name can hold glob characters, and must not match the other conflicts.
        git(repo, "--literal-pathspecs", *args, step=Step.MERGE)

    resolution = RESOLUTIONS.get(code)
    if resolution is Resolution.COPY:
        file = repo / path
        if file.is_dir() and not file.is_symlink():
            raise SyncFailed(Step.MERGE, f"both sides changed the git repo in {path}")
        copy = conflict_name(path, host, sha)
        run("checkout", "--ours", "--", path)
        file.rename(repo / copy)
        run("checkout", "--theirs", "--", path)
        run("add", "--", path, copy)
        return copy
    if resolution is Resolution.KEEP_OURS:
        run("checkout", "--ours", "--", path)
    elif resolution is Resolution.KEEP_THEIRS:
        run("checkout", "--theirs", "--", path)
    elif resolution is Resolution.DROP:
        run("rm", "-q", "--", path)
        return None
    else:
        raise SyncFailed(Step.MERGE, f"unknown conflict code {code!r} for {path}")
    run("add", "--", path)
    return None


def unmerged(repo: Path) -> list[tuple[str, str]]:
    entries = (
        git(repo, "status", "--porcelain=v1", "--no-renames", "-z", step=Step.MERGE)
        .stdout.decode()
        .split("\0")
    )
    return [(e[:2], e[3:]) for e in entries if e[:2] in RESOLUTIONS or "U" in e[:2]]


def is_ancestor(repo: Path, ref: str) -> bool:
    return (
        git(
            repo, "merge-base", "--is-ancestor", ref, "HEAD", step=Step.MERGE, check=False
        ).returncode
        == 0
    )


def merge(s: Settings, upstream: str) -> list[str]:
    if is_ancestor(s.repo, upstream):
        return []
    sha = out(git(s.repo, "rev-parse", "--short=7", "HEAD", step=Step.MERGE))
    r = git(
        s.repo,
        "-c",
        "rerere.enabled=false",
        "-c",
        "merge.renames=false",
        "merge",
        "--no-edit",
        "-m",
        f"Merge {upstream}",
        upstream,
        step=Step.MERGE,
        check=False,
    )
    if r.returncode == 0:
        return []
    try:
        conflicts = unmerged(s.repo)
        if not conflicts:
            raise SyncFailed(Step.MERGE, stderr_tail(r))
        copies = [resolve_conflict(s.repo, path, code, s.host, sha) for code, path in conflicts]
        git(s.repo, "commit", "-q", "--no-edit", step=Step.MERGE)
    except (SyncFailed, OSError) as e:
        git(s.repo, "merge", "--abort", step=Step.MERGE, check=False)
        raise e if isinstance(e, SyncFailed) else SyncFailed(Step.MERGE, str(e)) from None
    return [copy for copy in copies if copy]


def ssh_command(repo: Path, step: Step) -> str:
    """Return the ssh command that git picks for this repo, in the order of git."""
    return (
        os.environ.get("GIT_SSH_COMMAND")
        or out(git(repo, "config", "--get", "core.sshCommand", step=step, check=False))
        or shlex.quote(os.environ.get("GIT_SSH") or "ssh")
    )


def fetch(repo: Path) -> None:
    git(
        repo,
        "fetch",
        "-q",
        "origin",
        step=Step.FETCH,
        timeout=NETWORK_TIMEOUT,
        ssh=ssh_command(repo, Step.FETCH),
    )


def push(repo: Path, branch: str, check: bool) -> subprocess.CompletedProcess[bytes]:
    return git(
        repo,
        "push",
        "-q",
        "origin",
        f"HEAD:{branch}",
        step=Step.PUSH,
        check=check,
        timeout=NETWORK_TIMEOUT,
        ssh=ssh_command(repo, Step.PUSH),
    )


def acquire(lock: IO[str], wait: float) -> bool:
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
    private_log_dir(s)
    if not (s.repo / ".git").is_dir():
        return record(
            s,
            read_state(s),
            SyncState(
                time=now(),
                ok=False,
                exit_code=1,
                step=Step.LOCK.value,
                error=f"not a git repo: {s.repo / '.git'} is missing",
                head=None,
                pushed=None,
                committed=False,
                conflicts=[],
                alerted=False,
            ),
        )
    with open(s.repo / ".git" / "rig-sync.lock", "a") as lock:
        if not acquire(lock, s.lock_wait):
            state = SyncState(
                time=now(),
                ok=False,
                exit_code=EX_TEMPFAIL,
                step=Step.LOCK.value,
                error=f"lock wait timed out after {s.lock_wait:g} s",
                head=None,
                pushed=None,
                committed=False,
                conflicts=[],
                alerted=False,
            )
            append_log(s, state)
            return state
        prev = read_state(s)
        committed = False
        conflicts: list[str] = []
        try:
            clear_stale_index_lock(s.repo)
            recover_interrupted(s, conflicts)
            branch = out(git(s.repo, "symbolic-ref", "--short", "HEAD", step=Step.RECOVER))
            committed = commit_all(s, message)
            fetch(s.repo)
            conflicts += merge(s, f"origin/{branch}")
            conflicts += push_with_retry(s, branch)
            new = SyncState(
                time=now(),
                ok=True,
                exit_code=0,
                step=None,
                error=None,
                head=out(git(s.repo, "rev-parse", "HEAD", step=Step.PUSH)),
                pushed=out(git(s.repo, "rev-parse", f"origin/{branch}", step=Step.PUSH)),
                committed=committed,
                conflicts=conflicts,
                alerted=False,
            )
        except (SyncFailed, OSError) as e:
            step, error, copies = (
                (e.step, e.error, e.conflicts)
                if isinstance(e, SyncFailed)
                else (Step.RECOVER, str(e), [])
            )
            new = failed(step, error, s, committed, conflicts + copies)
        return record(s, prev, new)


def private_log_dir(s: Settings) -> None:
    s.log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    log_stat = s.log_dir.stat()
    if log_stat.st_uid == os.getuid() and stat.S_IMODE(log_stat.st_mode) != 0o700:
        s.log_dir.chmod(0o700)


def clear_stale_index_lock(repo: Path) -> None:
    index_lock = repo / ".git" / "index.lock"
    try:
        if time.time() - index_lock.stat().st_mtime > STALE_INDEX_LOCK:
            index_lock.unlink()
    except FileNotFoundError:
        pass


def recover_interrupted(s: Settings, conflicts: list[str]) -> None:
    """Save the changes of a stopped merge or rebase into conflicts, then clear it.

    It adds the copies before the reset or abort, so a failed abort still records them.
    """
    git_dir = s.repo / ".git"
    merging = (git_dir / "MERGE_HEAD").exists()
    rebasing = (git_dir / "rebase-merge").exists() or (git_dir / "rebase-apply").exists()
    if merging or rebasing:
        conflicts += save_changes(s)
    if merging:
        git(s.repo, "reset", "-q", "--hard", "HEAD", step=Step.RECOVER)
    if rebasing:
        git(s.repo, "rebase", "--abort", step=Step.RECOVER)


def commit_all(s: Settings, message: str | None) -> bool:
    git(s.repo, "add", "-A", step=Step.COMMIT)
    names = (
        git(s.repo, "diff", "--cached", "--name-only", "-z", step=Step.COMMIT)
        .stdout.decode()
        .split("\0")
    )
    staged = [p for p in names if p]
    if staged:
        git(s.repo, "commit", "-q", "-m", message or default_message(staged), step=Step.COMMIT)
    return bool(staged)


def push_with_retry(s: Settings, branch: str) -> list[str]:
    upstream = f"origin/{branch}"
    ahead = int(out(git(s.repo, "rev-list", "--count", f"{upstream}..HEAD", step=Step.PUSH)))
    first = push(s.repo, branch, check=False) if ahead else None
    if not (first and first.returncode):
        return []
    fetch(s.repo)
    if is_ancestor(s.repo, upstream):
        raise SyncFailed(Step.PUSH, stderr_tail(first))
    copies = merge(s, upstream)
    try:
        push(s.repo, branch, check=True)
    except SyncFailed as e:
        raise SyncFailed(e.step, e.error, copies) from None
    return copies


def failed(step: Step, error: str, s: Settings, committed: bool, conflicts: list[str]) -> SyncState:
    return SyncState(
        time=now(),
        ok=False,
        exit_code=1,
        step=step.value,
        error=error,
        head=head_or_none(s.repo),
        pushed=None,
        committed=committed,
        conflicts=conflicts,
        alerted=False,
    )


def save_changes(s: Settings) -> list[str]:
    names = (
        git(s.repo, "diff", "--name-only", "-z", "HEAD", step=Step.RECOVER)
        .stdout.decode()
        .split("\0")
    )
    refs = ("HEAD", "MERGE_HEAD") if (s.repo / ".git" / "MERGE_HEAD").exists() else ("HEAD",)
    copies = []
    for name in dict.fromkeys(n for n in names if n):
        path = s.repo / name
        if path.is_symlink() or not path.is_file():
            continue
        data = path.read_bytes()
        shown = [
            git(s.repo, "show", f"{ref}:{name}", step=Step.RECOVER, check=False) for ref in refs
        ]
        if any(r.returncode == 0 and r.stdout == data for r in shown):
            continue
        copy = conflict_name(name, s.host, blob_sha(data)[:7])
        if not holds(s.repo / copy, data):
            (s.repo / copy).write_bytes(data)
        copies.append(copy)
    return copies


def head_or_none(repo: Path) -> str | None:
    try:
        r = git(repo, "rev-parse", "--verify", "-q", "HEAD", step=Step.RECOVER, check=False)
    except SyncFailed:
        return None
    return out(r) or None


def write_state(s: Settings, state: SyncState) -> None:
    tmp = state_path(s).with_suffix(".json.tmp")
    tmp.write_text(json.dumps(asdict(state), indent=2) + "\n")
    os.replace(tmp, state_path(s))


def append_log(s: Settings, state: SyncState) -> None:
    line = (
        f"{state.time} ok={state.ok} step={state.step or '-'} head={state.head or '-'} "
        f"pushed={state.pushed or '-'} conflicts={len(state.conflicts)}\n"
    )
    with open(log_path(s), "a") as log:
        log.write(line)


def alert_text(state: SyncState) -> str:
    first = next(
        (line for line in (state.error or "").splitlines() if line.strip()), "no error text"
    )
    return f"sync failed at {state.step}: {first}"


def notify(s: Settings, text: str) -> bool:
    try:
        return (
            subprocess.run(
                [*s.notify, text], check=False, capture_output=True, timeout=NOTIFY_TIMEOUT
            ).returncode
            == 0
        )
    except OSError, subprocess.TimeoutExpired:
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


class GitError(Exception):
    pass


def git_out(cwd: Path, *args: str) -> str:
    try:
        r = subprocess.run(
            ["git", "-C", str(cwd), *args],
            check=False,
            capture_output=True,
            text=True,
            env={**git_env(), "LC_ALL": "C"},
        )
    except OSError as e:
        raise GitError(str(e)) from None
    if r.returncode:
        raise GitError(r.stderr.strip())
    return r.stdout.strip()


def main_checkout(cwd: Path) -> tuple[Path, Path]:
    git_dir, common = git_out(
        cwd, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir"
    ).splitlines()
    if git_dir == common:
        return Path(git_out(cwd, "rev-parse", "--show-toplevel")), Path(common)
    # For a submodule, the first entry is the git dir. git reads the checkout from its config.
    first = git_out(cwd, "worktree", "list", "--porcelain").splitlines()[0]
    try:
        top = git_out(Path(first.removeprefix("worktree ")), "rev-parse", "--show-toplevel")
    except GitError as e:
        raise GitError(f"{common} has no main checkout: {e}") from None
    return Path(top), Path(common)


def lines_of(path: Path) -> list[str]:
    return path.read_text().splitlines() if path.exists() else []


def blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def plan_move(s: Settings, src: Path, dest: Path, planned: dict[Path, bytes]) -> Action:
    if src.is_symlink():
        raise GitError(f"{src} is a symlink; move or delete it, then run init again")
    data = src.read_bytes()
    there = planned[dest] if dest in planned else dest.read_bytes() if dest.is_file() else None
    kind = "absorb"
    if dest.is_symlink() or there is not None and there != data:
        kind, dest = "conflict", Path(conflict_name(str(dest), s.host, blob_sha(data)[:7]))
    planned[dest] = data
    return Action(kind, str(src), str(dest))


def plan_absorb(
    s: Settings, src_dir: Path, dest_dir: Path, planned: dict[Path, bytes]
) -> list[Action]:
    return [
        plan_move(s, src, dest_dir / src.relative_to(src_dir), planned)
        for src in sorted(src_dir.rglob("*"))
        if src.is_symlink() or not src.is_dir()
    ]


def holds(path: Path, data: bytes) -> bool:
    return not path.is_symlink() and path.is_file() and path.read_bytes() == data


def publish(tmp: Path, data: bytes, targets: list[Path]) -> bool:
    for target in targets:
        if holds(target, data):
            return True
        try:
            os.link(tmp, target)
            return True
        except FileExistsError:
            continue
    return False


def move_file(s: Settings, src: Path, dest: Path) -> None:
    data = src.read_bytes()
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="rig-tmp-", dir=s.repo / ".git")
    os.close(fd)
    tmp = Path(name)
    try:
        shutil.copy2(src, tmp)
        placed = publish(
            tmp, data, [dest, Path(conflict_name(str(dest), s.host, blob_sha(data)[:7]))]
        )
    finally:
        tmp.unlink()
    if not placed:
        raise GitError(f"{dest} and its conflict copy hold other bytes; {src} stays")
    src.unlink()


def links_to(local: Path, target: Path) -> bool:
    return local.is_symlink() and Path(os.readlink(local)) == target


def inside(path: Path, folder: Path) -> bool:
    p = path.resolve()
    while not p.exists():
        p = p.parent
    return folder.exists() and any(a.samefile(folder) for a in (p, *p.parents))


REMOVED = ("searchable", "CLAUDE.md")


def plan_init(s: Settings, checkout: Path, common: Path) -> list[Action]:
    folder = checkout / "thoughts"
    targets = link_targets(s, checkout.name)
    entries = sorted(folder.iterdir()) if folder.is_dir() else []
    planned: dict[Path, bytes] = {}
    actions = [Action("remove", str(p), "not a link") for p in entries if p.name in REMOVED]
    actions += [
        plan_move(s, p, targets["shared"] / p.name, planned)
        for p in entries
        if p.name not in REMOVED and (p.is_symlink() and p.name not in targets or p.is_file())
    ]
    for name, target in targets.items():
        local = folder / name
        if local.is_dir() and not local.is_symlink():
            actions += plan_absorb(s, local, target, planned)
        if local.is_symlink() and not links_to(local, target):
            actions.append(Action("relink", str(local), str(target)))
        elif not (local.is_symlink() and target.is_dir()):
            actions.append(Action("link", str(local), str(target)))
    moves = [Path(a.detail) for a in actions if a.kind in ("absorb", "conflict")]
    for path in [*targets.values(), *moves]:
        if inside(path, folder):
            raise GitError(
                f"{path} is inside {folder}; fix the links in {s.repo}, then run init again"
            )
    exclude = common / "info" / "exclude"
    if "/thoughts" not in lines_of(exclude):
        actions.append(Action("exclude", str(exclude), "/thoughts"))
    return actions


def apply(a: Action) -> None:
    path = Path(a.path)
    if a.kind in ("link", "relink"):
        Path(a.detail).mkdir(parents=True, exist_ok=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink():
            path.unlink()
        elif path.is_dir():
            # rmdir fails on a note that was saved after the plan, and init can run again.
            for folder, _, _ in path.walk(top_down=False):
                folder.rmdir()
        path.symlink_to(a.detail)
    elif a.kind == "remove":
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    elif a.kind == "exclude":
        path.parent.mkdir(parents=True, exist_ok=True)
        text = path.read_text() if path.exists() else ""
        path.write_text(text + ("" if text.endswith("\n") or not text else "\n") + a.detail + "\n")


def run_actions(actions: list[Action], dry_run: bool, do: Callable[[Action], None]) -> list[Action]:
    if not dry_run:
        for a in actions:
            do(a)
    return actions


def apply_init(s: Settings, a: Action) -> None:
    if a.kind in ("absorb", "conflict"):
        move_file(s, Path(a.path), Path(a.detail))
    else:
        apply(a)


def require_work_tree(repo: Path) -> None:
    top = Path(git_out(repo, "rev-parse", "--show-toplevel"))
    if top.resolve() != repo.resolve() or not (repo / ".git").is_dir():
        raise GitError(f"{repo} is not the top of a git clone")


def init(s: Settings, cwd: Path, dry_run: bool) -> list[Action]:
    require_work_tree(s.repo)
    checkout, common = main_checkout(cwd)
    return run_actions(plan_init(s, checkout, common), dry_run, lambda a: apply_init(s, a))


def checkout_checks(s: Settings, cwd: Path) -> list[Check]:
    try:
        checkout, common = main_checkout(cwd)
        tracked = git_out(checkout, "ls-files", "thoughts").splitlines()
    except GitError as e:
        # A broken link to the git dir gives the same words, but names that dir.
        if "not a git repository (or any" in str(e):
            return []
        return [Check(name, False, str(e)) for name in ("links", "exclude", "tracked")]
    bad = [
        name
        for name, target in link_targets(s, checkout.name).items()
        if not links_to(checkout / "thoughts" / name, target)
    ]
    exclude = common / "info" / "exclude"
    return [
        Check(
            "links",
            not bad,
            f"wrong or missing: {', '.join(bad)}" if bad else "all 3 links point to ~/thoughts",
        ),
        Check("exclude", "/thoughts" in lines_of(exclude), str(exclude)),
        Check(
            "tracked",
            not tracked,
            f"git tracks {', '.join(tracked)}" if tracked else "git tracks nothing in thoughts/",
        ),
    ]


def repo_checks(s: Settings) -> list[Check]:
    state = read_state(s)
    last = Check(
        "last_sync",
        bool(state and state.ok),
        "no sync recorded"
        if state is None
        else f"{state.time} ok"
        if state.ok
        else f"{state.time} {alert_text(state)}",
    )
    try:
        changed = len(git_out(s.repo, "status", "--porcelain").splitlines())
        branch = git_out(s.repo, "symbolic-ref", "--short", "HEAD")
        ahead = git_out(s.repo, "rev-list", "--count", f"origin/{branch}..HEAD")
        unsynced = Check("unsynced", True, f"{changed} changed, {ahead} ahead")
    except GitError as e:
        unsynced = Check("unsynced", False, str(e))
    try:
        copies = git_out(s.repo, "ls-files", "*.conflict").splitlines()
        conflicts = Check("conflicts", True, ", ".join(copies) or "none")
    except GitError as e:
        conflicts = Check("conflicts", False, str(e))
    return [last, unsynced, conflicts]


def status(s: Settings, cwd: Path) -> list[Check]:
    return checkout_checks(s, cwd) + repo_checks(s)
