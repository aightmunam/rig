"""Link, sync and check the ~/thoughts notes repo."""
from __future__ import annotations

import argparse
import socket
import sys
from dataclasses import dataclass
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
        repo=Path(env.get("RIG_THOUGHTS_REPO", home / "thoughts")),
        user=env["USER"],
        host=env.get("RIG_THOUGHTS_HOST") or socket.gethostname().split(".")[0],
        log_dir=Path(env.get("RIG_THOUGHTS_LOG_DIR", home / "Library" / "Logs" / "rig")),
        lock_wait=float(env.get("RIG_THOUGHTS_LOCK_WAIT", "300")),
        notify=[env["RIG_THOUGHTS_NOTIFY"]] if "RIG_THOUGHTS_NOTIFY" in env else list(OSASCRIPT_NOTIFY),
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
