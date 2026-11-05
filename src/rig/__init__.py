#!/usr/bin/env python3
"""Launch, drive and check one local scratch instance of the app in this checkout.

The config is <verify root>/<repo>/rig.toml, where <repo> is the name of the main checkout.
Add --json to any command for machine-readable output.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable


class RigError(Exception):
    def __init__(self, msg: str, fix: str):
        super().__init__(msg)
        self.msg = msg
        self.fix = fix


class ConfigError(RigError):
    pass


def verify_root() -> Path:
    return Path(os.environ.get("RIG_VERIFY_DIR", "~/.agents/verify")).expanduser()


def cache_root() -> Path:
    return Path(os.environ.get("RIG_CACHE_DIR", "~/.cache/rig")).expanduser()


def docker_bin() -> str:
    return os.environ.get("RIG_DOCKER", "docker")


@dataclass(frozen=True)
class Checkout:
    tree: Path
    repo: str
    branch: str
    head: str


def _git(cwd: Path, *args: str) -> str | None:
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


def resolve_checkout(cwd: Path, override: str | None) -> Checkout:
    start = Path(override) if override else cwd
    tree = _git(start, "rev-parse", "--show-toplevel")
    if tree is None:
        raise RigError(
            f"{start} is not inside a git checkout",
            "cd into a checkout of the repo (main or a worktree), or set RIG_REPO to its path",
        )
    common = _git(start, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Checkout(
        tree=Path(tree),
        repo=Path(common).parent.name,
        branch=_git(start, "rev-parse", "--abbrev-ref", "HEAD") or "-",
        head=_git(start, "rev-parse", "--short", "HEAD") or "-",
    )


@dataclass(frozen=True)
class Step:
    name: str
    cmd: tuple[str, ...]
    cwd: str = "{run}"


@dataclass(frozen=True)
class Config:
    repo: str
    skill_dir: Path
    ports: dict[str, int]
    app: Step


def load_config(skill_dir: Path) -> Config:
    path = skill_dir / "rig.toml"
    if not path.is_file():
        raise ConfigError(f"no rig.toml in {skill_dir}", "run the verifier skill to write it")
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        return Config(
            repo=skill_dir.name,
            skill_dir=skill_dir,
            ports=dict(data["ports"]),
            app=Step(name=data["app"]["name"], cmd=tuple(data["app"]["cmd"])),
        )
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}", "fix the TOML syntax") from e
    except KeyError as e:
        raise ConfigError(f"{path}: missing key {e}", f"add {e} to rig.toml") from e


PLACEHOLDER = re.compile(r"\{([^{}]+)\}")


def expand(template: str, ctx: dict[str, str]) -> str:
    def value(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in ctx:
            known = ", ".join("{" + k + "}" for k in sorted(ctx))
            raise ConfigError(f"unknown placeholder {{{name}}} in {template!r}", f"use one of: {known}")
        return ctx[name]

    return PLACEHOLDER.sub(value, template)


@dataclass
class Result:
    code: int
    data: dict
    text: str


def emit(result: Result, as_json: bool) -> int:
    print(json.dumps(result.data) if as_json else result.text)
    return result.code


class Group(Enum):
    HEALTH = "Health and cleanup"
    INSPECT = "Inspection"
    INTERACT = "Interaction"
    STREAM = "Streaming"


@dataclass(frozen=True)
class Ctx:
    checkout: Checkout
    config: Config
    args: argparse.Namespace


def no_args(parser: argparse.ArgumentParser) -> None:
    pass


@dataclass(frozen=True)
class Command:
    name: str
    group: Group
    help: str
    example: str
    destructive: bool
    run: Callable[[Ctx], Result]
    add_args: Callable[[argparse.ArgumentParser], None] = no_args


def later(phase: str) -> Callable[[Ctx], Result]:
    def run(ctx: Ctx) -> Result:
        raise RigError("not built yet", f"wait for phase {phase}")

    return run


COMMANDS: dict[str, Command] = {
    c.name: c
    for c in (
        Command("up", Group.HEALTH, "Start the scratch services and the app, then wait until it is ready.",
                "rig up", True, later("P3")),
        Command("doctor", Group.HEALTH, "Check that the running app answers its doctor probes.",
                "rig doctor", False, later("P3")),
        Command("cleanup", Group.HEALTH, "Stop the app and the scratch services. Keep the evidence.",
                "rig cleanup", True, later("P3")),
        Command("check", Group.HEALTH, "Validate rig.toml: keys, placeholders and local hosts only.",
                "rig check", False, later("P2")),
        Command("info", Group.INSPECT, "Show the checkout, the run state, the ports and the evidence dir.",
                "rig info --json", False, later("P3")),
        Command("routes", Group.INSPECT, "List the HTTP routes from the OpenAPI document.",
                "rig routes", False, later("P4")),
        Command("db", Group.INSPECT, "Run SQL in the scratch database service. Reads and writes.",
                "rig db 'select 1' --proof seed", True, later("P4")),
        Command("call", Group.INTERACT, "Send an HTTP request to the running app and record it as proof.",
                "rig call GET /openapi.json --proof routes", False, later("P4")),
        Command("publish", Group.INTERACT, "Publish one message to the scratch broker.",
                "rig publish orders.created payload.json", True, later("P5")),
        Command("wait-settle", Group.INTERACT, "Wait until the watched queues are empty.",
                "rig wait-settle", False, later("P5")),
        Command("logs", Group.STREAM, "Print the app log of the current run.",
                "rig logs --grep error", False, later("P5")),
        Command("queues", Group.STREAM, "List the broker queues and their message counts.",
                "rig queues", False, later("P5")),
    )
}


def build_parser() -> argparse.ArgumentParser:
    groups = "\n\n".join(
        f"{g.value}:\n" + "\n".join(f"  {c.name:<13}{c.help}" for c in COMMANDS.values() if c.group is g)
        for g in Group
    )
    parser = argparse.ArgumentParser(
        prog="rig",
        description=__doc__,
        epilog=groups + "\n\nRun 'rig <command> --help' for the options and an example.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="print machine-readable JSON")
    sub = parser.add_subparsers(metavar="<command>", required=True)
    for c in COMMANDS.values():
        p = sub.add_parser(
            c.name,
            parents=[common],
            description=c.help,
            epilog=f"Example:\n  {c.example}",
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        if c.destructive:
            p.add_argument("--dry-run", action="store_true", help="print what would run, and run nothing")
        c.add_args(p)
        p.set_defaults(command=c)
    return parser


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    try:
        checkout = resolve_checkout(Path.cwd(), os.environ.get("RIG_REPO"))
        config = load_config(verify_root() / checkout.repo)
        return emit(args.command.run(Ctx(checkout, config, args)), args.json)
    except RigError as e:
        text = json.dumps({"error": e.msg, "fix": e.fix}) if args.json else f"error: {e.msg}\nfix: {e.fix}"
        print(text, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
