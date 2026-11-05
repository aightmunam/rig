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
import urllib.parse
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
    start = Path(override).expanduser() if override else cwd
    tree = _git(start, "rev-parse", "--show-toplevel")
    if tree is None:
        raise RigError(
            f"{start} is not inside a git checkout",
            "cd into a checkout of the repo (main or a worktree), or set RIG_REPO to its path",
        )
    common = _git(start, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common is None:
        raise RigError(f"git found no common dir for {tree}", "run 'git rev-parse --git-common-dir' there and fix the checkout")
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
class Probe:
    name: str
    url: str | None
    cmd: tuple[str, ...] | None
    contains: str


@dataclass(frozen=True)
class Mode:
    name: str
    env: dict[str, str | None]
    app: Step | None


@dataclass(frozen=True)
class Config:
    repo: str
    skill_dir: Path
    venv: str | None
    ports: dict[str, int]
    base_url: str
    compose_project: str | None
    compose_file: str | None
    compose_services: tuple[str, ...]
    env: dict[str, str]
    setup: tuple[Step, ...]
    app: Step
    ready: tuple[Probe, ...]
    ready_timeout: int
    doctor: tuple[Probe, ...]
    modes: dict[str, Mode]
    default_mode: str
    openapi: str
    db: Step | None
    publish: Step | None
    queues: Step | None
    settle_queues: tuple[str, ...]
    settle_timeout: int
    call_header_cmd: tuple[str, ...] | None


def _need(value: object, kind: type | tuple[type, ...], key: str, what: str) -> object:
    if not isinstance(value, kind) or isinstance(value, bool) and kind is int:
        raise ConfigError(f"rig.toml: {key} must be {what}, got {value!r}", f"write {key} as {what}")
    return value


def _get(t: dict, k: str, key: str) -> object:
    if k not in t:
        raise ConfigError(f"rig.toml: {key} is missing", f"add {key} to rig.toml")
    return t[k]


def _table(value: object, key: str, keys: set[str]) -> dict:
    t = _need(value, dict, key, "a table")
    unknown = sorted(set(t) - keys)
    if unknown:
        raise ConfigError(
            f"rig.toml: unknown key {', '.join(f'{key}.{k}' for k in unknown)}",
            f"use only these keys in {key}: {', '.join(sorted(keys))}",
        )
    return t


def _str_list(value: object, key: str) -> tuple[str, ...]:
    items = _need(value, list, key, "a list of strings")
    return tuple(_need(v, str, key, "a list of strings") for v in items)


def _step(value: object, key: str) -> Step:
    t = _table(value, key, {"name", "cmd", "cwd"})
    return Step(
        name=_need(_get(t, "name", f"{key}.name"), str, f"{key}.name", "a string"),
        cmd=_str_list(_get(t, "cmd", f"{key}.cmd"), f"{key}.cmd"),
        cwd=_need(t.get("cwd", "{run}"), str, f"{key}.cwd", "a string"),
    )


PROBE_KEYS = {"name", "url", "cmd", "contains"}


def _probe(value: object, key: str, keys: set[str] = PROBE_KEYS) -> Probe:
    t = _table(value, key, keys)
    if ("url" in t) == ("cmd" in t):
        raise ConfigError(f"rig.toml: {key} needs exactly one of url and cmd", f"keep url or cmd in {key}, not both")
    return Probe(
        name=_need(_get(t, "name", f"{key}.name"), str, f"{key}.name", "a string"),
        url=_need(t["url"], str, f"{key}.url", "a string") if "url" in t else None,
        cmd=_str_list(t["cmd"], f"{key}.cmd") if "cmd" in t else None,
        contains=_need(_get(t, "contains", f"{key}.contains"), str, f"{key}.contains", "a string"),
    )


def _ready(value: object) -> tuple[tuple[Probe, ...], int]:
    if isinstance(_need(value, (dict, list), "ready", "a table or an array of tables"), list):
        return tuple(_probe(v, f"ready[{i}]") for i, v in enumerate(value)), 60
    probe = _probe(value, "ready", PROBE_KEYS | {"timeout"})
    return (probe,), _need(value.get("timeout", 60), int, "ready.timeout", "an integer")


def _env(value: object, key: str) -> dict[str, str]:
    t = _need(value, dict, key, "a table of NAME = value")
    return {k: _need(v, str, f"{key}.{k}", "a string") for k, v in t.items()}


def _mode_env(value: object, key: str) -> dict[str, str | None]:
    t = _need(value, dict, key, "a table of NAME = value, or NAME = false to remove NAME")
    return {k: None if v is False else _need(v, str, f"{key}.{k}", "a string or false") for k, v in t.items()}


def _mode(name: str, value: object) -> Mode:
    key = f"modes.{name}"
    t = _table(value, key, {"env", "app"})
    return Mode(
        name=name,
        env=_mode_env(t.get("env", {}), f"{key}.env"),
        app=_step(t["app"], f"{key}.app") if "app" in t else None,
    )


def _ports(value: object) -> dict[str, int]:
    t = _need(value, dict, "ports", "a table of name = port")
    return {k: _need(v, int, f"ports.{k}", "an integer") for k, v in t.items()}


def _list(value: object, key: str) -> list:
    return _need(value, list, key, "a list of tables")


TOP_KEYS = {
    "venv", "ports", "base_url", "compose", "env", "setup", "app", "ready", "doctor", "modes",
    "default_mode", "openapi", "db", "publish", "queues", "settle_queues", "settle_timeout", "call",
}
DEFAULT_MODE = "default"


def _config(skill_dir: Path, data: dict) -> Config:
    t = _table(data, "rig.toml", TOP_KEYS)
    compose = _table(t.get("compose", {}), "compose", {"project", "file", "services"})
    if compose and not {"project", "file"} <= set(compose):
        raise ConfigError("rig.toml: compose needs project and file", "add compose.project and compose.file")
    modes = {k: _mode(k, v) for k, v in _need(t.get("modes", {}), dict, "modes", "a table of mode tables").items()}
    call = _table(t.get("call", {}), "call", {"header_cmd"})
    optional_step = {k: _step(t[k], k) if k in t else None for k in ("db", "publish", "queues")}
    ready, ready_timeout = _ready(t.get("ready", []))
    return Config(
        repo=skill_dir.name,
        skill_dir=skill_dir,
        venv=_need(t["venv"], str, "venv", "a string") if "venv" in t else None,
        ports=_ports(_get(t, "ports", "ports")),
        base_url=_need(t.get("base_url", "http://127.0.0.1:{port.app}"), str, "base_url", "a string"),
        compose_project=_need(compose["project"], str, "compose.project", "a string") if compose else None,
        compose_file=_need(compose["file"], str, "compose.file", "a string") if compose else None,
        compose_services=_str_list(compose.get("services", []), "compose.services"),
        env=_env(t.get("env", {}), "env"),
        setup=tuple(_step(v, f"setup[{i}]") for i, v in enumerate(_list(t.get("setup", []), "setup"))),
        app=_step(_get(t, "app", "app"), "app"),
        ready=ready,
        ready_timeout=ready_timeout,
        doctor=tuple(_probe(v, f"doctor[{i}]") for i, v in enumerate(_list(t.get("doctor", []), "doctor"))),
        modes=modes or {DEFAULT_MODE: Mode(DEFAULT_MODE, {}, None)},
        default_mode=_need(t.get("default_mode", DEFAULT_MODE), str, "default_mode", "a string"),
        openapi=_need(t.get("openapi", "/openapi.json"), str, "openapi", "a string"),
        db=optional_step["db"],
        publish=optional_step["publish"],
        queues=optional_step["queues"],
        settle_queues=_str_list(t.get("settle_queues", []), "settle_queues"),
        settle_timeout=_need(t.get("settle_timeout", 10), int, "settle_timeout", "an integer"),
        call_header_cmd=_str_list(call["header_cmd"], "call.header_cmd") if "header_cmd" in call else None,
    )


def load_config(skill_dir: Path) -> Config:
    path = skill_dir / "rig.toml"
    if not path.is_file():
        raise ConfigError(f"no rig.toml in {skill_dir}", "run the verifier skill to write it")
    try:
        return _config(skill_dir, tomllib.loads(path.read_text(encoding="utf-8")))
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}", "fix the TOML syntax") from e


PLACEHOLDER = re.compile(r"\{([^{}]+)\}")


def expand(template: str, ctx: dict[str, str]) -> str:
    def value(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in ctx:
            known = ", ".join("{" + k + "}" for k in sorted(ctx))
            raise ConfigError(f"unknown placeholder {{{name}}} in {template!r}", f"use one of: {known}")
        return ctx[name]

    return PLACEHOLDER.sub(value, template)


POETRY = "poetry"


def venv_path(venv: str, tree: Path) -> Path:
    if venv != POETRY:
        return tree / venv
    try:
        r = subprocess.run([POETRY, "env", "info", "-p"], cwd=tree, capture_output=True, text=True)
    except FileNotFoundError as e:
        raise ConfigError("venv: poetry is not on PATH", "install poetry, or set venv to a path") from e
    if r.returncode != 0 or not r.stdout.strip():
        raise ConfigError(
            f"venv: 'poetry env info -p' in {tree} found no venv: {r.stderr.strip()}",
            f"run 'poetry sync' in {tree}",
        )
    return Path(r.stdout.strip())


def placeholders(cfg: Config, checkout: Checkout) -> dict[str, str]:
    state = cache_root() / cfg.repo
    ctx = {
        "tree": str(checkout.tree),
        "skill": str(cfg.skill_dir),
        "run": str(state / "run"),
        "evidence": str(state / "evidence" / "check"),
        "mode": cfg.default_mode,
        **{f"port.{k}": str(v) for k, v in cfg.ports.items()},
    }
    if cfg.venv is not None:
        venv = venv_path(cfg.venv, checkout.tree)
        if not venv.is_dir():
            raise ConfigError(f"venv: {venv} is not a directory", f"create the venv of {checkout.tree} first")
        ctx["venv"] = str(venv)
    ctx["base"] = expand(cfg.base_url, ctx)
    return ctx


def _step_templates(step: Step, key: str) -> list[tuple[str, str]]:
    return [(f"{key}.cwd", step.cwd), *((f"{key}.cmd[{i}]", t) for i, t in enumerate(step.cmd))]


def _probe_templates(probe: Probe, key: str) -> list[tuple[str, str]]:
    url = [(f"{key}.url", probe.url)] if probe.url is not None else []
    return url + [(f"{key}.cmd[{i}]", t) for i, t in enumerate(probe.cmd or ())]


def templates(cfg: Config) -> list[tuple[str, str]]:
    steps = [
        *((f"setup[{i}]", s) for i, s in enumerate(cfg.setup)),
        ("app", cfg.app),
        *((f"modes.{m.name}.app", m.app) for m in cfg.modes.values() if m.app),
        *((k, s) for k, s in (("db", cfg.db), ("publish", cfg.publish), ("queues", cfg.queues)) if s),
    ]
    probes = [*((f"ready[{i}]", p) for i, p in enumerate(cfg.ready)), *((f"doctor[{i}]", p) for i, p in enumerate(cfg.doctor))]
    return [
        ("base_url", cfg.base_url),
        ("openapi", cfg.openapi),
        *([("compose.file", "{skill}/" + cfg.compose_file)] if cfg.compose_file else []),
        *((f"env.{k}", v) for k, v in cfg.env.items()),
        *((f"modes.{m.name}.env.{k}", v) for m in cfg.modes.values() for k, v in m.env.items() if v is not None),
        *(t for k, s in steps for t in _step_templates(s, k)),
        *(t for k, p in probes for t in _probe_templates(p, k)),
        *((f"call.header_cmd[{i}]", t) for i, t in enumerate(cfg.call_header_cmd or ())),
    ]


LOCAL_HOSTS = {"127.0.0.1", "localhost"}
URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s\"',\]]+")


def url_problems(text: str) -> list[str]:
    problems = []
    for url in URL.findall(text):
        try:
            host = urllib.parse.urlsplit(url).hostname
        except ValueError as e:
            problems.append(f"URL {url} does not parse ({e}), use 127.0.0.1 or localhost")
            continue
        if host not in LOCAL_HOSTS:
            problems.append(f"host {host or '(none)'} is not local, use 127.0.0.1 or localhost")
    return problems


def check_config(cfg: Config, checkout: Checkout) -> list[str]:
    try:
        ctx = placeholders(cfg, checkout)
    except ConfigError as e:
        return [f"{e.msg} ({e.fix})"]
    problems = []
    problems += [
        f"ports: {port} is used by {', '.join(k for k, v in cfg.ports.items() if v == port)}"
        for port in sorted({v for v in cfg.ports.values() if list(cfg.ports.values()).count(v) > 1})
    ]
    if cfg.settle_queues and cfg.queues is None:
        problems.append(f"settle_queues: {', '.join(cfg.settle_queues)} needs a queues step to read them")
    if cfg.default_mode not in cfg.modes:
        problems.append(f"default_mode: {cfg.default_mode} is not in modes ({', '.join(cfg.modes)})")
    for key, template in templates(cfg):
        try:
            text = expand(template, ctx)
        except ConfigError as e:
            problems.append(f"{key}: {e.msg}")
            continue
        problems += [f"{key}: {p}" for p in url_problems(text)]
        if "{skill}" in template and not Path(text).exists():
            problems.append(f"{key}: {text} does not exist in the skill dir")
    return problems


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


def invalid(config: Config, problems: list[str]) -> RigError:
    return RigError(
        f"rig.toml for {config.repo} has {len(problems)} problem(s):\n  " + "\n  ".join(problems),
        f"edit {config.skill_dir / 'rig.toml'}, then run rig check again",
    )


def require_valid(ctx: Ctx) -> None:
    problems = check_config(ctx.config, ctx.checkout)
    if problems:
        raise invalid(ctx.config, problems)


def check(ctx: Ctx) -> Result:
    problems = check_config(ctx.config, ctx.checkout)
    if problems and not ctx.args.json:
        raise invalid(ctx.config, problems)
    return Result(1 if problems else 0, {"repo": ctx.config.repo, "ok": not problems, "problems": problems},
                  f"ok {ctx.config.repo}")


def later(phase: str) -> Callable[[Ctx], Result]:
    def run(ctx: Ctx) -> Result:
        raise RigError("not built yet", f"wait for phase {phase}")

    return run


def up(ctx: Ctx) -> Result:
    require_valid(ctx)
    return later("P3")(ctx)


COMMANDS: dict[str, Command] = {
    c.name: c
    for c in (
        Command("up", Group.HEALTH, "Start the scratch services and the app, then wait until it is ready.",
                "rig up", True, up),
        Command("doctor", Group.HEALTH, "Check that the running app answers its doctor probes.",
                "rig doctor", False, later("P3")),
        Command("cleanup", Group.HEALTH, "Stop the app and the scratch services. Keep the evidence.",
                "rig cleanup", True, later("P3")),
        Command("check", Group.HEALTH, "Validate rig.toml: keys, placeholders and local hosts only.",
                "rig check", False, check),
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
