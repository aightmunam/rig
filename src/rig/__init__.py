#!/usr/bin/env python3
"""Personal dev toolbox: app verify runs and the thoughts notes repo.

The config is <verify root>/<repo>/rig.toml, where <repo> is the name of the main checkout.
Add --json to any command for machine-readable output.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import http.client
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Callable, Iterator, NamedTuple


class RigError(Exception):
    def __init__(self, msg: str, fix: str):
        super().__init__(msg)
        self.msg = msg
        self.fix = fix


class ConfigError(RigError):
    pass


class StartFailed(RigError):
    def __init__(self, msg: str, fix: str, step: str, exit_code: int | None = None, log: Path | None = None):
        super().__init__(msg, fix)
        self.step = step
        self.exit_code = exit_code
        self.log = log


def verify_root() -> Path:
    return Path(os.environ.get("RIG_VERIFY_DIR", "~/.agents/verify")).expanduser()


def cache_root() -> Path:
    return Path(os.environ.get("RIG_CACHE_DIR", "~/.cache/rig")).expanduser()


MAIN_LANE = "main"


def private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    st = path.stat()
    if st.st_uid == os.getuid() and stat.S_IMODE(st.st_mode) != 0o700:
        path.chmod(0o700)
    return path


COMPOSE_TIMEOUT = 600
PROBE_TIMEOUT = 5


def docker_bin() -> str:
    return os.environ.get("RIG_DOCKER", "docker")


@dataclass(frozen=True)
class Checkout:
    tree: Path
    repo: str
    branch: str
    head: str
    main: bool = True
    worktree_id: str | None = None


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
    git_dir = Path(_git(start, "rev-parse", "--absolute-git-dir") or tree)
    return Checkout(
        tree=Path(tree),
        repo=Path(common).parent.name,
        branch=_git(start, "rev-parse", "--abbrev-ref", "HEAD") or "-",
        head=_git(start, "rev-parse", "--short", "HEAD") or "-",
        main=Path(tree).resolve() == Path(common).parent.resolve(),
        worktree_id=git_dir.name if git_dir.parent.name == "worktrees" else None,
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
class Deps:
    check: Step
    sync: Step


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
    deps: Deps | None = None
    max_runs: int = 4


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


READY_TIMEOUT = 60


def _ready(value: object) -> tuple[tuple[Probe, ...], int]:
    if isinstance(_need(value, (dict, list), "ready", "a table or an array of tables"), list):
        return tuple(_probe(v, f"ready[{i}]") for i, v in enumerate(value)), READY_TIMEOUT
    probe = _probe(value, "ready", PROBE_KEYS | {"timeout"})
    return (probe,), _need(value.get("timeout", READY_TIMEOUT), int, "ready.timeout", "an integer")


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


def _deps(value: object) -> Deps:
    t = _table(value, "deps", {"check", "sync", "cwd"})
    cwd = _need(t.get("cwd", "{tree}"), str, "deps.cwd", "a string")
    return Deps(*(Step(f"deps.{k}", _str_list(_get(t, k, f"deps.{k}"), f"deps.{k}"), cwd) for k in ("check", "sync")))


def _ports(value: object) -> dict[str, int]:
    t = _need(value, dict, "ports", "a table of name = port")
    if "app" not in t:
        raise ConfigError("rig.toml: ports.app is missing", "add app = <port> to [ports]")
    return {k: _need(v, int, f"ports.{k}", "an integer") for k, v in t.items()}


def _max_runs(value: object) -> int:
    if type(value) is not int or value < 1:
        raise ConfigError(f"rig.toml: max_runs must be at least 1, got {value!r}", "write max_runs as an integer of 1 or more")
    return value


def _list(value: object, key: str) -> list:
    return _need(value, list, key, "a list of tables")


TOP_KEYS = {
    "venv", "ports", "base_url", "compose", "env", "setup", "app", "ready", "doctor", "modes",
    "default_mode", "openapi", "db", "publish", "queues", "settle_queues", "settle_timeout", "call", "deps",
    "max_runs",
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
        deps=_deps(t["deps"]) if "deps" in t else None,
        max_runs=_max_runs(t.get("max_runs", 4)),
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


def venv_path(venv: str, tree: Path, deadline: float | None = None) -> Path:
    if venv != POETRY:
        return tree / venv
    try:
        r = subprocess.run([POETRY, "env", "info", "-p"], cwd=tree, capture_output=True, text=True,
                           timeout=None if deadline is None else deadline - time.monotonic())
    except FileNotFoundError as e:
        raise ConfigError("venv: poetry is not on PATH", "install poetry, or set venv to a path") from e
    if r.returncode != 0 or not r.stdout.strip():
        raise ConfigError(
            f"venv: 'poetry env info -p' in {tree} found no venv: {r.stderr.strip()}",
            f"run 'poetry sync' in {tree}",
        )
    return Path(r.stdout.strip())


VENV_LATER = "{venv}"


def placeholders(cfg: Config, checkout: Checkout, lane: Lane, deadline: float | None = None,
                 venv: bool = True, slot: int = 0) -> dict[str, str]:
    ctx = {
        "tree": str(checkout.tree),
        "skill": str(cfg.skill_dir),
        "run": str(lane.run_dir),
        "evidence": str(lane.evidence_dir / "check"),
        "mode": cfg.default_mode,
        **{f"port.{k}": str(v) for k, v in slot_ports(cfg, slot).items()},
        **({"compose.project": slot_project(cfg, slot)} if cfg.compose_project else {}),
    }
    if cfg.venv is not None and not venv:
        ctx["venv"] = VENV_LATER
    elif cfg.venv is not None:
        path = venv_path(cfg.venv, checkout.tree, deadline=deadline)
        if not path.is_dir():
            fix = "rig up runs deps.sync first" if cfg.deps else f"create the venv of {checkout.tree} first"
            raise ConfigError(f"venv: {path} is not a directory", fix)
        ctx["venv"] = str(path)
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
    for host in libpq_extra_hosts(text):
        if host not in LOCAL_HOSTS and not host.startswith("/"):
            problems.append(f"host {host} is not local, use 127.0.0.1 or localhost")
    return problems


PG_URL = re.compile(r"postgres(?:ql)?://[^\s\"']+", re.IGNORECASE)


def libpq_extra_hosts(text: str) -> list[str]:
    """The hosts that libpq also tries: the 2nd and later hosts of the list, and host= or hostaddr= in the query."""
    hosts = []
    for url in PG_URL.findall(text):
        rest = url.split("://", 1)[1]
        authority = re.split(r"[/?#]", rest, maxsplit=1)[0].rsplit("@", 1)[-1]
        for item in authority.split(",")[1:]:
            hosts.append(item[1:item.find("]")] if item.startswith("[") else item.rsplit(":", 1)[0])
        query = rest.split("?", 1)[1].split("#", 1)[0] if "?" in rest else ""
        for key, value in urllib.parse.parse_qsl(query):
            if key in ("host", "hostaddr"):
                hosts += value.split(",")
    return [h for h in hosts if h]


def check_config(cfg: Config, checkout: Checkout, lane: Lane, prepared: bool = True) -> list[str]:
    try:
        ctx = placeholders(cfg, checkout, lane, venv=prepared or cfg.deps is None)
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
    if cfg.compose_project is None:
        problems += [f"{kind}[{i}]: probe {p.name} has a cmd, which needs compose, and rig.toml has none"
                     for kind, probes in (("ready", cfg.ready), ("doctor", cfg.doctor))
                     for i, p in enumerate(probes) if p.cmd is not None]
    deps_ctx = {k: v for k, v in ctx.items() if k != "venv"}
    for step in (cfg.deps.check, cfg.deps.sync) if cfg.deps else ():
        for template in (*step.cmd, step.cwd):
            try:
                expand(template, deps_ctx)
            except ConfigError as e:
                problems.append(f"{step.name}: {e.msg} (deps run before the venv exists)")
    for key, template in templates(cfg):
        try:
            text = expand(template, ctx)
        except ConfigError as e:
            problems.append(f"{key}: {e.msg}")
            continue
        problems += [f"{key}: {p}" for p in url_problems(text)]
        if "{skill}" in template and not Path(text).exists():
            problems.append(f"{key}: {text} does not exist in the skill dir")
    return problems + slot_problems(cfg)


@dataclass
class Result:
    code: int
    data: dict | list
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
    lane: str = MAIN_LANE

    @property
    def paths(self) -> Lane:
        return Lane(self.config.repo, self.lane)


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


def deps_problems(cfg: Config, checkout: Checkout, lane: Lane) -> list[str]:
    if cfg.deps is None:
        return []
    ctx = placeholders(cfg, checkout, lane, venv=False)
    step = cfg.deps.check
    argv, cwd = [expand(t, ctx) for t in step.cmd], expand(step.cwd, ctx)
    try:
        r = subprocess.run(argv, cwd=cwd, capture_output=True, text=True)
    except OSError as e:
        return [f"deps.check: {shlex.join(argv)} did not start: {e}"]
    if r.returncode == 0:
        return []
    out = (r.stdout + r.stderr).strip()[-1000:]
    return [f"deps.check: {shlex.join(argv)} exited {r.returncode} in {cwd}" + (f"\n{out}" if out else "")]


def check(ctx: Ctx) -> Result:
    problems = check_config(ctx.config, ctx.checkout, ctx.paths)
    if not problems and (problems := deps_problems(ctx.config, ctx.checkout, ctx.paths)) and not ctx.args.json:
        sync = shlex.join(ctx.config.deps.sync.cmd)
        raise RigError(f"dependencies of {ctx.config.repo} are not ready:\n  " + "\n  ".join(problems),
                       f"rig up (it runs deps.sync: {sync}), or run {sync} yourself")
    if problems and not ctx.args.json:
        raise invalid(ctx.config, problems)
    data = {"repo": ctx.config.repo, "ok": not problems, "problems": problems}
    return Result(1, data, "\n".join(problems)) if problems else Result(0, data, f"ok {ctx.config.repo}")


class StateError(RigError):
    pass


class Phase(Enum):
    STARTING = "STARTING"
    UP = "UP"
    FAILED = "FAILED"


MOVES: dict[Phase | None, set[Phase | None]] = {
    None: {Phase.STARTING},
    Phase.STARTING: {Phase.UP, Phase.FAILED, None},
    Phase.FAILED: {None},
    Phase.UP: {None},
}


@dataclass(frozen=True)
class RunState:
    phase: Phase
    repo: str
    tree: str
    branch: str
    head: str
    mode: str
    pid: int | None
    ports: dict[str, int]
    base: str
    evidence: str
    started: str
    failure: dict | None = None
    rig_pid: int | None = None
    lane: str = MAIN_LANE
    slot: int = 0
    compose_project: str | None = None
    compose_file: str | None = None


def phase_name(phase: Phase | None) -> str:
    return phase.value if phase else "DOWN"


def move(state: RunState | None, to: Phase | None) -> None:
    start = state.phase if state else None
    if to not in MOVES[start]:
        raise StateError(f"the run cannot move from {phase_name(start)} to {phase_name(to)}", "run rig cleanup")


@dataclass(frozen=True)
class Lane:
    repo: str
    name: str

    @property
    def root(self) -> Path:
        repo = cache_root() / self.repo
        return repo if self.name == MAIN_LANE else repo / "lanes" / self.name

    @property
    def run_dir(self) -> Path:
        return self.root / "run"

    @property
    def state_path(self) -> Path:
        return self.run_dir / "state.json"

    @property
    def evidence_dir(self) -> Path:
        return self.root / "evidence"

    @property
    def start_lock(self) -> Path:
        return self.root / "start.lock"


def read_state(lane: Lane) -> RunState | None:
    path = lane.state_path
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        state = RunState(**{**data, "phase": Phase(data["phase"])})
        if not (state.pid is None or type(state.pid) is int):
            raise TypeError(f"pid {state.pid!r} is not an integer")
        if not (isinstance(state.ports, dict) and type(state.ports.get("app")) is int):
            raise TypeError(f"ports {state.ports!r} has no integer app port")
        return state
    except (ValueError, TypeError, KeyError) as e:
        fix = "run rig cleanup" if lane.name == MAIN_LANE else f"run rig cleanup --lane {lane.name}"
        raise StateError(f"{path} is not a run state: {e}", fix) from e


def write_state(lane: Lane, state: RunState) -> None:
    path = lane.state_path
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("state.json.tmp")
    data = {**asdict(state), "phase": state.phase.value}
    # Lane main at slot 0 drops lane and slot, so a 0.2.1 rig can read a state with no compose project.
    if state.lane == MAIN_LANE:
        del data["lane"]
    if state.slot == 0:
        del data["slot"]
    for key in ("compose_project", "compose_file"):
        if data[key] is None:
            del data[key]
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


def app_env(cfg: Config, mode: Mode, ctx: dict[str, str]) -> dict[str, str]:
    env = {"HOME": os.environ["HOME"], "PATH": os.environ["PATH"], **{k: expand(v, ctx) for k, v in cfg.env.items()}}
    for k, v in mode.env.items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = expand(v, ctx)
    return env


SLOT_STRIDE = 1000


def slot_ports(cfg: Config, slot: int) -> dict[str, int]:
    return {k: v + slot * SLOT_STRIDE for k, v in cfg.ports.items()}


def slot_problems(cfg: Config) -> list[str]:
    if cfg.max_runs == 1:
        return []
    top = cfg.max_runs - 1
    problems = [f"ports.{k}: port {p} of slot {top} is above 65535 (lower it, or lower max_runs)"
                for k, p in slot_ports(cfg, top).items() if p > 65535]
    span = max(cfg.ports.values(), default=0) - min(cfg.ports.values(), default=0)
    if span >= SLOT_STRIDE:
        problems.append(f"ports span {span}, must be under {SLOT_STRIDE} (slot ports step by {SLOT_STRIDE})")
    compose = cfg.skill_dir / cfg.compose_file if cfg.compose_file else None
    if compose and compose.is_file():
        problems += compose_problems(cfg.compose_file, compose.read_text(encoding="utf-8"), set(port_vars(cfg.ports)))
    return problems


HOST_PORT = re.compile(r"(?<![\d.:\]-])(?:\d{1,3}(?:\.\d{1,3}){3}:|\[[0-9A-Fa-f:.]*\]:)?(\d{2,5})(?:-\d{2,5})?:\d+")
PUBLISHED_PORT = re.compile(r"^\s*-?\s*published\s*:\s*[\"']?(\d+)")
PORT_VAR = re.compile(r"\$\{(VERIFY_\w+_PORT)\b")


def compose_problems(name: str, text: str, rig_vars: set[str]) -> list[str]:
    uncommented = "\n".join(line.split("#", 1)[0] for line in text.splitlines())
    problems = [f"{name}: {var} is not set by rig (rig sets {', '.join(sorted(rig_vars))})"
                for var in dict.fromkeys(PORT_VAR.findall(uncommented)) if var not in rig_vars]
    ports_indent = None
    for line in text.splitlines():
        body = line.split("#", 1)[0]
        if not body.strip():
            continue
        indent = len(body) - len(body.lstrip())
        if ports_indent is not None and (indent < ports_indent or
                                         indent == ports_indent and not body.lstrip().startswith("-")):
            ports_indent = None
        if m := re.match(r"\s*ports\s*:(.*)", body):
            ports_indent, body = indent, m.group(1)
        hosts = (HOST_PORT.findall(body) if ports_indent is not None else []) + PUBLISHED_PORT.findall(body)
        problems += [f"{name}: host port {p} is fixed, so a second run clashes (use ${{VERIFY_<KEY>_PORT:-{p}}})"
                     for p in hosts]
        if re.match(r"\s*container_name\s*:", body):
            problems.append(f"{name}: container_name is fixed, so a second run clashes (remove it)")
    return problems


def slot_project(cfg: Config, slot: int) -> str:
    return cfg.compose_project if slot == 0 else f"{cfg.compose_project}-{slot}"


@dataclass(frozen=True)
class Lease:
    lane: str
    slot: int
    live: bool
    started: str


def lease_slot(leases: list[Lease], max_runs: int) -> tuple[int, Lease | None] | None:
    if sum(lease.live for lease in leases) >= max_runs:
        return None
    held = {lease.slot for lease in leases}
    free = next((slot for slot in range(max_runs) if slot not in held), None)
    if free is not None:
        return free, None
    dead = sorted((lease for lease in leases if not lease.live and lease.slot < max_runs), key=lambda lease: lease.started)
    return (dead[0].slot, dead[0]) if dead else None


def port_vars(ports: dict[str, int]) -> dict[str, str]:
    return {f"VERIFY_{re.sub(r'[^A-Za-z0-9]', '_', k).upper()}_PORT": str(v) for k, v in ports.items()}


def compose_env(ports: dict[str, int]) -> dict[str, str]:
    return {**os.environ, **port_vars(ports)}


def compose_argv(cfg: Config, what: str, slot: int = 0) -> list[str]:
    if cfg.compose_project is None:
        raise RigError(f"{what} needs compose, and rig.toml has none", "add compose to rig.toml: compose = { project, file }")
    return compose_cmd(slot_project(cfg, slot), compose_path(cfg))


def compose_path(cfg: Config) -> str:
    return str(cfg.skill_dir / cfg.compose_file)


def compose_cmd(project: str, file: str) -> list[str]:
    return [docker_bin(), "compose", "-p", project, "-f", file]


def run_bounded(argv: list[str], what: str, timeout: float, fix: str, **kwargs) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, **kwargs)
    except subprocess.TimeoutExpired:
        raise RigError(f"{what} timed out after {round(timeout, 1):g} s", fix) from None


def call_headers(cfg: Config, ctx: dict[str, str], timeout: float) -> dict[str, str]:
    if cfg.call_header_cmd is None:
        return {}
    argv = [expand(t, ctx) for t in cfg.call_header_cmd]
    r = run_bounded(argv, "call.header_cmd", timeout, f"run {shlex.join(argv)} and fix it")
    if r.returncode != 0:
        raise RigError(f"call.header_cmd exited {r.returncode}: {r.stderr.strip()}", f"run {shlex.join(argv)} and fix it")
    return header_lines(r.stdout.splitlines())


def header_dict(pairs: list[tuple[str, str]]) -> dict[str, str]:
    latest = {name.lower(): (name, value) for name, value in pairs}
    return dict(latest.values())


def header_lines(lines: list[str]) -> dict[str, str]:
    pairs = (line.split(":", 1) for line in lines if ":" in line)
    return header_dict([(k.strip(), v.strip()) for k, v in pairs])


def probe_body(cfg: Config, state: RunState, probe: Probe, ctx: dict[str, str], headers: dict[str, str],
               deadline: float | None = None) -> str:
    if probe.url is not None:
        request = urllib.request.Request(expand(probe.url, ctx), headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=PROBE_TIMEOUT) as response:
                return response.read().decode("utf-8", "replace")
        except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
            return f"<{e}>"
    argv = [*compose_argv(cfg, f"probe {probe.name}", state.slot), *(expand(t, ctx) for t in probe.cmd)]
    # At least 1 s, so the last probe before the deadline still reports a real body.
    timeout = None if deadline is None else max(1.0, deadline - time.monotonic())
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=compose_env(state.ports)).stdout
    except subprocess.TimeoutExpired:
        return f"<probe timed out after {timeout:.0f}s>"


def failing_probes(cfg: Config, state: RunState, probes: tuple[Probe, ...], ctx: dict[str, str],
                   headers: dict[str, str], deadline: float | None = None) -> dict[str, str]:
    bodies = {p.name: probe_body(cfg, state, p, ctx, headers, deadline) for p in probes}
    return {p.name: bodies[p.name][:200] for p in probes if p.contains not in bodies[p.name]}


def not_ready(cfg: Config, state: RunState, ctx: dict[str, str], headers: dict[str, str],
              deadline: float) -> dict[str, str]:
    failing = failing_probes(cfg, state, cfg.ready, ctx, headers, deadline)
    port = state.ports["app"]
    if port_owner(port) is None:
        failing[f"port {port}"] = "nothing listens"
    return failing


def port_owner(port: int) -> str | None:
    r = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN"], capture_output=True, text=True)
    table = r.stdout.strip()
    if not table:
        return None
    pids = sorted({line.split()[1] for line in table.splitlines()[1:] if len(line.split()) > 1})
    return "\n".join([table, *(f"pid {pid} runs in {process_cwd(pid)}" for pid in pids)])


def process_cwd(pid: str) -> str:
    r = subprocess.run(["lsof", "-a", "-p", pid, "-d", "cwd", "-Fn"], capture_output=True, text=True)
    return next((line[1:] for line in r.stdout.splitlines() if line.startswith("n")), "an unknown directory")


def owns_port(pid: int, port: int) -> bool:
    r = subprocess.run(["lsof", "-nP", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"], capture_output=True, text=True)
    return str(pid) in r.stdout.split()


def alive(pid: int, group: bool = False) -> bool:
    try:
        (os.killpg if group else os.kill)(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


KILL_WAIT = 10


def stop(pid: int, group: bool = False) -> None:
    send = os.killpg if group else os.kill
    try:
        send(pid, signal.SIGTERM)
        deadline = time.monotonic() + KILL_WAIT
        while alive(pid, group) and time.monotonic() < deadline:
            time.sleep(0.1)
        if alive(pid, group):
            send(pid, signal.SIGKILL)
    except ProcessLookupError:
        return


def leads_group(pid: int) -> bool:
    try:
        return os.getpgid(pid) == pid
    except ProcessLookupError:
        return False


def tail(path: Path, n: int) -> str:
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines() if path.is_file() else []
    return "\n".join(lines[-n:])


def run_ctx(cfg: Config, state: RunState, deadline: float | None = None) -> dict[str, str]:
    checkout = Checkout(Path(state.tree), state.repo, state.branch, state.head)
    ports = {f"port.{k}": str(v) for k, v in state.ports.items()}
    return {**placeholders(cfg, checkout, Lane(cfg.repo, state.lane), deadline=deadline, slot=state.slot), **ports,
            "base": state.base, "mode": state.mode, "evidence": state.evidence}


def pick_mode(cfg: Config, name: str | None) -> Mode:
    name = name or cfg.default_mode
    if name not in cfg.modes:
        raise RigError(f"mode {name} is not in rig.toml", f"use one of: {', '.join(cfg.modes)}")
    return cfg.modes[name]


def already_up(state: RunState, tree: Path) -> RigError:
    fix = "rig cleanup" if Path(state.tree).resolve() == tree.resolve() else f"pass --lane NAME, or rig cleanup in {state.tree}"
    return RigError(f"already up in {state.tree} "
                    f"(pid {state.pid}, port {state.ports['app']}, mode {state.mode})", fix)


def repo_lanes(repo: str) -> list[Lane]:
    names = [MAIN_LANE, *sorted(p.name for p in (cache_root() / repo / "lanes").glob("*") if p.is_dir())]
    return [Lane(repo, name) for name in names]


def lane_states(repo: str) -> list[tuple[Lane, RunState]]:
    return [(lane, state) for lane in repo_lanes(repo) if (state := read_state(lane)) is not None]


def readable_lane_states(repo: str) -> list[tuple[Lane, RunState]]:
    found = []
    for lane in repo_lanes(repo):
        with contextlib.suppress(StateError):
            if (state := read_state(lane)) is not None:
                found.append((lane, state))
    return found


def stateless_slot(lane: Lane) -> int | None:
    if lane.name != MAIN_LANE or any(slot_zero_maybe_held(other) for other in repo_lanes(lane.repo) if other != lane):
        return None
    return 0


def slot_zero_maybe_held(lane: Lane) -> bool:
    try:
        state = read_state(lane)
    except StateError:
        return True
    return state is not None and state.slot == 0


def max_runs_reached(cfg: Config, leases: list[Lease]) -> RigError:
    names = ", ".join(sorted(lease.lane for lease in leases))
    return RigError(f"max_runs {cfg.max_runs} reached for {cfg.repo} (up lanes: {names})",
                    "rig cleanup --lane <name>, or raise max_runs in rig.toml")


def spawn(step: Step, argv: list[str], cwd: str, env: dict[str, str], out) -> subprocess.Popen:
    try:
        return subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                stderr=subprocess.STDOUT, start_new_session=True)
    except OSError as e:
        raise RigError(f"step {step.name} did not start: {e}", f"fix the cmd or cwd of {step.name} in rig.toml") from e


SETUP_PID = "setup.pid"
APP_PID = "app.pid"


def process_started(pid: int) -> str | None:
    """The start time of pid, as ps prints it, or None. With the pid it names one process, also after pid reuse."""
    r = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, env={**os.environ, "LC_ALL": "C"})
    return " ".join(r.stdout.split()) or None if r.returncode == 0 else None


def record_process(path: Path, pid: int, name: str) -> None:
    path.write_text(json.dumps({"pid": pid, "name": name, "started": process_started(pid)}), encoding="utf-8")


def recorded_process(path: Path) -> dict | None:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) and type(record.get("pid")) is int else None


def is_recorded(record: dict) -> bool:
    """True when the recorded pid still runs the process that rig started, not a later process with the same pid."""
    return record.get("started") is None or process_started(record["pid"]) == " ".join(str(record["started"]).split())


def run_step(step: Step, argv: list[str], cwd: str, env: dict[str, str], log: Path) -> int:
    """Run one step to its end. Until then run/setup.pid names its process group, so a teardown after a crash stops it."""
    record = log.parent / SETUP_PID
    with log.open("w") as out:
        proc = spawn(step, argv, cwd, env, out)
    record_process(record, proc.pid, step.name)
    code = proc.wait()
    record.unlink(missing_ok=True)
    return code


def running_setup(lane: Lane) -> tuple[int, str] | None:
    record = recorded_process(lane.run_dir / SETUP_PID)
    if record is None or not alive(record["pid"], group=True) or not is_recorded(record):
        return None
    return record["pid"], str(record.get("name", "?"))


def run_name(name: str) -> str:
    if not name or "/" in name or name.startswith(".") or name in ("latest", "latest.tmp"):
        raise argparse.ArgumentTypeError(f"{name!r} must be one dir name, not latest, and not start with a dot")
    return name


def lane_name(name: str) -> str:
    if name == "lanes":
        raise argparse.ArgumentTypeError(f"{name!r} must be one dir name, not lanes")
    return run_name(name)


def current_lane(checkout: Checkout, flag: str | None) -> str:
    if flag is not None:
        return flag
    if checkout.main:
        return MAIN_LANE
    source = checkout.worktree_id or checkout.tree.name
    try:
        name = lane_name(source)
    except argparse.ArgumentTypeError as e:
        raise RigError(f"worktree {checkout.tree} (git id {source}): {e}", "pass --lane NAME") from e
    if name == MAIN_LANE:
        raise RigError(f"worktree {checkout.tree} has git id {MAIN_LANE}, the name of the main checkout's lane",
                       "pass --lane NAME")
    return name


def check_owner(checkout: Checkout, lane: Lane, command: str) -> None:
    """Refuse to act on a run that another checkout started, e.g. a second clone of the repo that also uses lane main."""
    try:
        state = read_state(lane)
    except StateError:
        return
    if state is None or Path(state.tree).resolve() == checkout.tree.resolve():
        return
    raise RigError(f"lane {lane.name} of {lane.repo} belongs to {state.tree}, not to this checkout {checkout.tree}",
                   f"to act on that run: rig {command} --lane {lane.name}. "
                   f"To start a separate run here: rig up --lane NAME, then pass --lane NAME to each command")


def up_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--mode", help="the mode from rig.toml (default: default_mode)")
    parser.add_argument("--run", type=run_name, help="the evidence dir name (default: a timestamp)")


def up(ctx: Ctx) -> Result:
    cfg, checkout = ctx.config, ctx.checkout
    problems = check_config(cfg, checkout, ctx.paths, prepared=False)
    if problems:
        raise invalid(cfg, problems)
    mode = pick_mode(cfg, ctx.args.mode)
    run = ctx.args.run or datetime.now().strftime("%Y%m%dT%H%M%S")
    lane = ctx.paths
    evidence = lane.evidence_dir / run
    if ctx.args.dry_run:
        base_ctx = placeholders(cfg, checkout, lane, venv=cfg.deps is None)
        tctx, env, compose_up, steps = launch(cfg, checkout, mode, evidence, base_ctx, lane, 0)
        lines = [f"{s.name}: cd {shlex.quote(expand(s.cwd, base_ctx))} && {shlex.join(expand(t, base_ctx) for t in s.cmd)}"
                 for s in ((cfg.deps.check, cfg.deps.sync) if cfg.deps else ())]
        lines += ([f"compose: {shlex.join(compose_up)}"] if compose_up else []) + [
            f"{s.name}: cd {shlex.quote(cwd)} && {shlex.join(argv)}" for s, argv, cwd in steps
        ]
        return Result(0, {"commands": lines}, "\n".join(lines))

    root = cache_root() / cfg.repo
    root.mkdir(parents=True, exist_ok=True)
    with contextlib.ExitStack() as held:
        with (root / "up.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            held.enter_context(start_lease(lane, checkout.tree))
            state, base_ctx = claim(cfg, checkout, lane, mode, evidence)
        try:
            prepare_deps(cfg, base_ctx)
            tctx, env, compose_up, steps = launch(cfg, checkout, mode, evidence, None, lane, state.slot)
            return start(cfg, lane, state, tctx, env, compose_up, steps, evidence, run)
        except (RigError, OSError) as e:
            record_failure(lane, e)
            raise


def readable_state(lane: Lane) -> RunState | None:
    try:
        return read_state(lane)
    except StateError:
        return None


@contextlib.contextmanager
def hold_lane(lane: Lane, busy: Callable[[RunState | None], RigError]) -> Iterator[None]:
    lane.root.mkdir(parents=True, exist_ok=True)
    with lane.start_lock.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise busy(readable_state(lane)) from None
        yield


def start_lease(lane: Lane, tree: Path) -> contextlib.AbstractContextManager[None]:
    def busy(state: RunState | None) -> RigError:
        if state is None:
            return RigError(f"another rig up of lane {lane.name} is starting", "wait for it to finish")
        return already_up(state, tree)

    return hold_lane(lane, busy)


def starting_elsewhere(lane: Lane) -> bool:
    if not lane.start_lock.is_file():
        return False
    with lane.start_lock.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def is_live(lane: Lane, state: RunState) -> bool:
    if state.phase is Phase.STARTING:
        return starting_elsewhere(lane)
    if state.phase is Phase.UP:
        return state.pid is not None and alive(state.pid) and owns_port(state.pid, state.ports["app"])
    return False


def down_leftover(cfg: Config, slot: int) -> None:
    if cfg.compose_project is None:
        return
    compose, env = compose_argv(cfg, "up", slot), compose_env(slot_ports(cfg, slot))
    fix = f"check docker, then run {shlex.join(compose)} down"
    try:
        r = run_bounded([*compose, "ps", "-a", "-q"], "compose ps", COMPOSE_TIMEOUT, fix, env=env)
    except OSError:
        return
    if r.stdout.strip():
        run_bounded([*compose, "down", "-v", "--remove-orphans"], "compose down", COMPOSE_TIMEOUT, fix, env=env)


def claim(cfg: Config, checkout: Checkout, lane: Lane, mode: Mode, evidence: Path) -> tuple[RunState, dict[str, str]]:
    state = read_state(lane)
    if state is not None:
        if state.phase is not Phase.STARTING and is_live(lane, state):
            raise already_up(state, checkout.tree)
        recover(cfg, lane, state)
    others = {other.name: (other, s) for other, s in lane_states(cfg.repo)}
    leases = [Lease(name, s.slot, True, s.started) for name, (_, s) in others.items()]
    leased = lease_slot(leases, cfg.max_runs)
    if leased is None:
        leases = [Lease(name, s.slot, is_live(other, s), s.started) for name, (other, s) in others.items()]
        leased = lease_slot(leases, cfg.max_runs)
    if leased is None:
        raise max_runs_reached(cfg, leases)
    slot, dead = leased
    if dead is not None:
        reclaim(cfg, *others[dead.lane])
    ports = slot_ports(cfg, slot)
    down_leftover(cfg, slot)
    base_ctx = placeholders(cfg, checkout, lane, venv=cfg.deps is None, slot=slot)
    for name, port in ports.items():
        owner = port_owner(port)
        if owner:
            raise RigError(
                f"port {port} is in use:\n{owner}",
                f"stop that process or change ports.{name} in rig.toml (a leftover rig run: rig cleanup)",
            )
    move(None, Phase.STARTING)
    state = RunState(
        phase=Phase.STARTING, repo=cfg.repo, tree=str(checkout.tree), branch=checkout.branch, head=checkout.head,
        mode=mode.name, pid=None, ports=ports, base=base_ctx["base"], evidence=str(evidence),
        started=datetime.now().isoformat(timespec="seconds"), rig_pid=os.getpid(), lane=lane.name, slot=slot,
        compose_project=slot_project(cfg, slot) if cfg.compose_project else None,
        compose_file=compose_path(cfg) if cfg.compose_project else None,
    )
    write_state(lane, state)
    return state, base_ctx


def launch(cfg: Config, checkout: Checkout, mode: Mode, evidence: Path, ctx: dict[str, str] | None,
           lane: Lane, slot: int) -> tuple:
    tctx = {**(ctx or placeholders(cfg, checkout, lane, slot=slot)), "mode": mode.name, "evidence": str(evidence)}
    env = app_env(cfg, mode, tctx)
    compose_up = [*compose_argv(cfg, "up", slot), "up", "-d", "--wait", "--wait-timeout", str(cfg.ready_timeout),
                  *cfg.compose_services] if cfg.compose_project else None
    steps = [(s, [expand(t, tctx) for t in s.cmd], expand(s.cwd, tctx)) for s in (*cfg.setup, mode.app or cfg.app)]
    return tctx, env, compose_up, steps


def run_dep(step: Step, ctx: dict[str, str]) -> tuple[int, Path, list[str], str]:
    argv, cwd = [expand(t, ctx) for t in step.cmd], expand(step.cwd, ctx)
    run_dir = Path(ctx["run"])
    run_dir.mkdir(parents=True, exist_ok=True)
    log = run_dir / f"{step.name}.log"
    return run_step(step, argv, cwd, dict(os.environ), log), log, argv, cwd


def prepare_deps(cfg: Config, ctx: dict[str, str]) -> None:
    if cfg.deps is None:
        return
    code, log, check_argv, cwd = run_dep(cfg.deps.check, ctx)
    if code == 0:
        return
    sync_argv = [expand(t, ctx) for t in cfg.deps.sync.cmd]
    print(f"dependencies: check exited {code}, syncing in {cwd}: {shlex.join(sync_argv)}", file=sys.stderr)
    code, log, _, _ = run_dep(cfg.deps.sync, ctx)
    if code != 0:
        raise StartFailed(f"dependency sync in {cwd} exited {code}: {shlex.join(sync_argv)}\n"
                          f"last lines of {log}:\n{tail(log, 20)}",
                          "fix the lock file or deps.sync in rig.toml, then rig up", "deps.sync", code, log)
    code, log, _, _ = run_dep(cfg.deps.check, ctx)
    if code != 0:
        raise StartFailed(f"dependencies in {cwd} still fail after sync: {shlex.join(check_argv)} exited {code}\n"
                          f"last lines of {log}:\n{tail(log, 20)}",
                          "fix the dependency or deps.check in rig.toml, then rig up", "deps.check", code, log)
    print("dependencies: synced", file=sys.stderr)


def recover(cfg: Config, lane: Lane, state: RunState) -> None:
    why = {Phase.FAILED: "failed startup", Phase.STARTING: "interrupted startup", Phase.UP: "app that exited"}
    print(f"previous run: recovering {why[state.phase]}", file=sys.stderr)
    kept = Path(state.evidence) / "run"
    shutil.copytree(lane.run_dir, kept, dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("state.json*"))
    tear_down(cfg, lane, state)
    print(f"previous run: logs kept at {kept}", file=sys.stderr)


def reclaim(cfg: Config, lane: Lane, state: RunState) -> None:
    print(f"reclaiming slot {state.slot} from dead lane {lane.name}", file=sys.stderr)
    recover(cfg, lane, state)


def record_failure(lane: Lane, e: RigError | OSError) -> None:
    state = read_state(lane)
    if state is None or state.phase is not Phase.STARTING:
        return
    step, code, log = (e.step, e.exit_code, e.log) if isinstance(e, StartFailed) else (None, None, None)
    failure = {"step": step, "exit_code": code, "error": e.msg if isinstance(e, RigError) else str(e),
               "log": str(log) if log else None}
    move(state, Phase.FAILED)
    write_state(lane, replace(state, phase=Phase.FAILED, failure=failure))


def start(cfg: Config, lane: Lane, state: RunState, tctx: dict[str, str], env: dict[str, str], compose_up: list[str] | None,
          steps: list, evidence: Path, run: str) -> Result:
    if compose_up:
        r = run_bounded(compose_up, "compose up", COMPOSE_TIMEOUT, "check docker and the compose services, then rig up",
                        env=compose_env(state.ports))
        if r.returncode != 0:
            raise StartFailed(f"compose up exited {r.returncode}:\n{(r.stdout + r.stderr)[-2000:]}", "fix it, then rig up",
                              "compose", r.returncode)
    run_dir = Path(tctx["run"])
    run_dir.mkdir(parents=True, exist_ok=True)
    evidence.mkdir(parents=True, exist_ok=True)
    latest = evidence.parent / "latest"
    latest_tmp = evidence.parent / "latest.tmp"
    latest_tmp.unlink(missing_ok=True)
    latest_tmp.symlink_to(run)
    os.replace(latest_tmp, latest)
    *setup, (app, app_argv, app_cwd) = steps
    for step, argv, cwd in setup:
        log = run_dir / f"{step.name}.log"
        code = run_step(step, argv, cwd, env, log)
        if code != 0:
            raise StartFailed(f"setup step {step.name} exited {code}, last lines of {log}:\n{tail(log, 20)}",
                              "fix the step, then rig up", step.name, code, log)
    app_log = run_dir / "app.log"
    with app_log.open("w") as out:
        proc = spawn(app, app_argv, app_cwd, env, out)
    record_process(run_dir / APP_PID, proc.pid, app.name)
    state = replace(state, pid=proc.pid)
    write_state(lane, state)
    deadline = time.monotonic() + cfg.ready_timeout
    headers = call_headers(cfg, tctx, deadline - time.monotonic())
    while failing := not_ready(cfg, state, tctx, headers, deadline):
        if proc.poll() is not None:
            raise StartFailed(f"app exited {proc.returncode} during startup, last lines of {app_log}:\n"
                              f"{tail(app_log, 30)}\nready probes failing: {failing}",
                              "fix the app start, then rig up", app.name, proc.returncode, app_log)
        if time.monotonic() >= deadline:
            raise StartFailed(f"app not ready after {cfg.ready_timeout}s, failing: {failing}\n{tail(app_log, 30)}",
                              "read the app log, then rig up", app.name, None, app_log)
        time.sleep(1)
    port = state.ports["app"]
    if not owns_port(proc.pid, port):
        raise StartFailed(f"port {port} is ready, but app pid {proc.pid} does not own it:\n{port_owner(port)}",
                          f"make the app cmd of {app.name} run the server itself (no wrapper, or exec), "
                          "then stop the process above and rig cleanup", app.name, None, app_log)
    move(state, Phase.UP)
    state = replace(state, phase=Phase.UP)
    write_state(lane, state)
    data = {"pid": proc.pid, "base": state.base, "mode": state.mode, "evidence": str(evidence)}
    return Result(0, data, "ready " + " ".join(f"{k}={v}" for k, v in data.items()))


def require_up(ctx: Ctx) -> RunState:
    lane = ctx.paths
    state = read_state(lane)
    if state is None:
        names = [other.name for other, s in readable_lane_states(lane.repo) if other != lane and is_live(other, s)]
        if not names:
            raise RigError(f"no run of {lane.repo} is up", "rig up")
        raise RigError(f"no run of {lane.repo} is up in lane {lane.name} (up lanes: {', '.join(names)})",
                       "rig up, or " + ", or ".join(f"pass --lane {name}" for name in names))
    if state.phase is not Phase.UP:
        raise RigError(f"the run of {lane.repo} is {state.phase.value}, not UP", "rig cleanup, then rig up")
    return state


def lane_slot(ctx: Ctx) -> int:
    current = read_state(ctx.paths)
    slot = current.slot if current else stateless_slot(ctx.paths)
    return require_up(ctx).slot if slot is None else slot


def failed_start(state: RunState) -> RigError:
    f = state.failure or {}
    where = f"step {f['step']}" if f.get("step") else "startup"
    code = f" (exit {f['exit_code']})" if f.get("exit_code") is not None else ""
    log = f"\nlog: {f['log']}" if f.get("log") else ""
    return RigError(f"the run of {state.repo} FAILED at {where}{code}:\n{f.get('error', 'no cause recorded')}{log}",
                    "fix the cause, then rig up (it recovers the failed run)")


def doctor(ctx: Ctx) -> Result:
    cfg, lane = ctx.config, ctx.paths
    current = read_state(lane)
    if current is not None and current.phase is Phase.FAILED:
        raise failed_start(current)
    if current is not None and current.phase is Phase.STARTING:
        if not is_live(lane, current):
            raise RigError(f"the start of {current.repo} was interrupted: rig up pid {current.rig_pid} no longer holds {lane.start_lock}\n"
                           f"log: {lane.run_dir}", "rig up (it recovers the interrupted run)")
        raise RigError(f"the run of {current.repo} is still starting (rig up pid {current.rig_pid})",
                       "wait for rig up to finish")
    state = require_up(ctx)
    port = state.ports["app"]
    if state.pid is None or not alive(state.pid):
        raise RigError(f"app pid {state.pid} is not running", "read run/app.log, then rig cleanup and rig up")
    if not owns_port(state.pid, port):
        raise RigError(f"port {port} is not owned by app pid {state.pid}:\n{port_owner(port)}", "rig cleanup, then rig up")
    dctx = run_ctx(cfg, state)
    failing = failing_probes(cfg, state, cfg.doctor, dctx, call_headers(cfg, dctx, PROBE_TIMEOUT),
                             time.monotonic() + PROBE_TIMEOUT)
    if failing:
        raise RigError(f"doctor probes failed: {failing}", "read run/app.log")
    data = {"pid": state.pid, "port": port, "tree": state.tree, "branch": state.branch, "head": state.head,
            "mode": state.mode, "probes": {p.name: "ok" for p in cfg.doctor}}
    fields = " ".join(f"{k}={data[k]}" for k in ("pid", "port", "tree", "branch", "head", "mode"))
    return Result(0, data, f"doctor ok {fields}" + "".join(f" {p.name}=ok" for p in cfg.doctor))


def evidence_kept(lane: Lane, state: RunState | None) -> Path:
    if state is not None:
        return Path(state.evidence)
    latest = lane.evidence_dir / "latest"
    return latest.resolve() if latest.exists() else latest.parent


class TeardownPlan(NamedTuple):
    setup: tuple[int, str] | None
    kill: int | None
    compose_down: list[str] | None
    lines: list[str]


def teardown_plan(cfg: Config, lane: Lane, state: RunState | None) -> TeardownPlan:
    pid = state.pid if state else None
    port = (state.ports if state else cfg.ports)["app"]
    record = recorded_process(lane.run_dir / APP_PID)
    if state is not None and pid is None and record is not None and is_recorded(record):
        pid = record["pid"]
    reused = pid is not None and record is not None and record["pid"] == pid and alive(pid) and not is_recorded(record)
    kill = pid is not None and alive(pid) and not reused and (state.phase is not Phase.UP or owns_port(pid, port))
    slot = state.slot if state else stateless_slot(lane)
    if state and state.compose_project and state.compose_file:
        compose = compose_cmd(state.compose_project, state.compose_file)
    elif cfg.compose_project and slot is not None:
        compose = compose_argv(cfg, "cleanup", slot)
    else:
        compose = None
    compose_down = [*compose, "down", "-v", "--remove-orphans"] if compose else None
    run_dir = lane.run_dir
    setup = running_setup(lane)
    lines = [f"stop setup step {setup[1]} pid {setup[0]}"] if setup else []
    lines += [f"stop pid {pid}" if kill else "no app pid" if pid is None else
              f"skip pid {pid}: another process has this pid now (rig started its app at {record['started']})" if reused else
             f"skip pid {pid}: it is not running, or it does not own port {port}"]
    lines += [f"compose: {shlex.join(compose_down)}"] if compose_down else []
    lines += [f"remove {run_dir}"]
    return TeardownPlan(setup, pid if kill else None, compose_down, lines)


def tear_down(cfg: Config, lane: Lane, state: RunState | None) -> list[str]:
    setup, pid, compose_down, lines = teardown_plan(cfg, lane, state)
    run_dir = lane.run_dir
    denied = []
    if setup:
        try:
            stop(setup[0], group=True)
        except PermissionError:
            denied.append((f"setup step {setup[1]} pid", f"-{setup[0]}", setup[0]))
    if pid is not None:
        group = leads_group(pid)
        try:
            stop(pid, group=group)
        except PermissionError:
            denied.append(("app pid", f"-{pid}" if group else str(pid), pid))
    if compose_down:
        r = run_bounded(compose_down, "compose down", COMPOSE_TIMEOUT, "check docker, then rig cleanup",
                        env=compose_env(state.ports if state else cfg.ports))
        if r.returncode != 0:
            raise RigError(f"compose down exited {r.returncode}:\n{(r.stdout + r.stderr)[-2000:]}", "fix it, then rig cleanup")
    if state is not None:
        move(state, None)
    shutil.rmtree(run_dir, ignore_errors=True)
    if denied:
        raise RigError(f"no permission to stop {' and '.join(f'{what} {n}' for what, _, n in denied)}; "
                       f"compose is down and {run_dir} is removed",
                       f"stop it as its owner (sudo kill -- {' '.join(arg for _, arg, _ in denied)}), then rig cleanup")
    return lines


def cleanup(ctx: Ctx) -> Result:
    cfg, lane = ctx.config, ctx.paths

    def busy(state: RunState | None) -> RigError:
        return RigError(f"the run of {cfg.repo} is still starting (rig up pid {state.rig_pid if state else '?'})",
                        "wait for rig up to finish, or stop that pid, then rig cleanup")

    with hold_lane(lane, busy):
        return clean_lane(ctx, readable_state(lane))


def clean_lane(ctx: Ctx, state: RunState | None) -> Result:
    cfg, lane = ctx.config, ctx.paths
    if ctx.args.dry_run:
        lines = teardown_plan(cfg, lane, state).lines
        return Result(0, {"commands": lines}, "\n".join(lines))
    lines = tear_down(cfg, lane, state)
    ports = state.ports if state else cfg.ports if stateless_slot(lane) == 0 else {}
    busy = [f"port {p} is still in use:\n{owner}" for p in ports.values() if (owner := port_owner(p))]
    kept = evidence_kept(lane, state)
    text = [*lines, *busy, f"evidence kept at {kept}"]
    if busy:
        raise RigError("\n".join(text), "stop each process that lsof names above, then rig cleanup")
    return Result(0, {"steps": lines, "evidence": str(kept)}, "\n".join(text))


def info_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("field", nargs="?", help="print only this field, for example evidence")


def info(ctx: Ctx) -> Result:
    cfg, checkout, lane = ctx.config, ctx.checkout, ctx.paths
    state = read_state(lane)
    data = {
        "repo": cfg.repo, "lane": lane.name, "tree": str(checkout.tree), "branch": checkout.branch, "head": checkout.head,
        "config": str(cfg.skill_dir / "rig.toml"), "phase": phase_name(state.phase if state else None),
        "run_tree": state.tree if state else None, "pid": state.pid if state else None,
        "mode": state.mode if state else None, "base": state.base if state else None,
        "ports": state.ports if state else cfg.ports, "slot": state.slot if state else None,
        "run": str(lane.run_dir), "evidence": str(evidence_kept(lane, state)),
        "lanes": [{"lane": other.name, "slot": s.slot, "phase": s.phase.value.lower(), "tree": s.tree}
                  for other, s in readable_lane_states(cfg.repo)],
    }
    field = ctx.args.field
    if field is None:
        return Result(0, data, "\n".join(f"{k}={v}" for k, v in data.items()))
    if field not in data:
        raise RigError(f"info has no field {field}", f"use one of: {', '.join(data)}")
    return Result(0, {field: data[field]}, str(data[field]))


def routes_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--grep", help="print only routes that contain this text")


def db_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("sql", help="the SQL, passed as the last argument of the db step")
    parser.add_argument("--proof", type=run_name, help="append the SQL and its output to evidence/<run>/<proof>.txt")


def url_path(path: str) -> str:
    if not path.startswith("/"):
        raise argparse.ArgumentTypeError(f"{path!r} must start with /, it is appended to the base URL")
    return path


def header_arg(value: str) -> tuple[str, str]:
    name, colon, content = value.partition(":")
    if not colon or not name.strip():
        raise argparse.ArgumentTypeError("a header must have the shape 'Name: value'")
    return name.strip(), content.strip()


def call_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("proof", type=run_name, help="append the exchange to evidence/<run>/<proof>.txt")
    parser.add_argument("method", help="the HTTP method, for example GET")
    parser.add_argument("path", type=url_path, help="the path after the base URL, for example /items")
    parser.add_argument("body", nargs="?", help="the request body, sent as application/json")
    parser.add_argument("-H", "--header", type=header_arg, action="append", default=[], help="an extra 'Name: value' header")


def append_proof(state: RunState, name: str, text: str) -> None:
    path = Path(state.evidence) / f"{name}.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(text if text.endswith("\n") else text + "\n")


def db(ctx: Ctx) -> Result:
    cfg, sql, proof = ctx.config, ctx.args.sql, ctx.args.proof
    if cfg.db is None:
        raise RigError("rig.toml has no db step", "add db = { name, cmd } to rig.toml; cmd is the args after compose")
    slot = lane_slot(ctx)
    tctx = placeholders(cfg, ctx.checkout, ctx.paths, slot=slot)
    argv = [*compose_argv(cfg, "db", slot), *(expand(t, tctx) for t in cfg.db.cmd), sql]
    if ctx.args.dry_run:
        return Result(0, {"commands": [shlex.join(argv)]}, shlex.join(argv))
    state = require_up(ctx) if proof else None
    try:
        r = subprocess.run(argv, capture_output=True, text=True, env=compose_env(slot_ports(cfg, slot)))
    except OSError as e:
        raise RigError(f"db step {cfg.db.name} could not start: {e}",
                       f"check the executable {argv[0]} and start the scratch services with rig up") from e
    if state is not None:
        append_proof(state, proof, f"--- sql: {sql}\n{r.stdout}{r.stderr}")
    if r.returncode != 0:
        raise RigError(f"db step {cfg.db.name} exited {r.returncode}:\n{(r.stdout + r.stderr)[-2000:]}",
                       "fix the SQL, or start the scratch services with rig up")
    return Result(0, {"output": r.stdout}, r.stdout.rstrip("\n"))


HTTP_TIMEOUT = 30


def send(request: urllib.request.Request) -> tuple[int, list[tuple[str, str]], bytes]:
    try:
        try:
            response = urllib.request.urlopen(request, timeout=HTTP_TIMEOUT)
        except urllib.error.HTTPError as e:
            response = e
        with response:
            return response.status, list(response.headers.items()), response.read()
    except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
        raise RigError(f"{request.get_method()} {request.full_url} failed: {e}", "check the app with rig doctor") from e


def parsed(body: str) -> object:
    try:
        return json.loads(body)
    except ValueError:
        return body


SECRET_HEADER = re.compile(r"auth|token|key|secret|cookie", re.I)


def mask_headers(pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    return [(k, "<masked>" if SECRET_HEADER.search(k) else v) for k, v in pairs]


def header_block(headers: list[tuple[str, str]]) -> str:
    return "".join(f"{k}: {v}\n" for k, v in headers)


def call(ctx: Ctx) -> Result:
    cfg, args = ctx.config, ctx.args
    state = require_up(ctx)
    if args.dry_run:
        command = f"{args.method.upper()} {state.base}{args.path}"
        return Result(0, {"commands": [command]}, command)
    json_type = {"Content-Type": "application/json"} if args.body is not None else {}
    headers = header_dict([*json_type.items(), *call_headers(cfg, run_ctx(cfg, state), HTTP_TIMEOUT).items(), *args.header])
    data = args.body.encode() if args.body is not None else None
    request = urllib.request.Request(state.base + args.path, data=data, headers=headers, method=args.method.upper())
    status, response_headers, raw = send(request)
    body = raw.decode("utf-8", "replace")
    masked = mask_headers(response_headers)
    append_proof(state, args.proof, f"--- {request.method} {args.path}\nREQUEST HEADERS:\n{header_block(mask_headers(list(headers.items())))}"
                 f"REQUEST BODY:\n{args.body or ''}\nSTATUS: {status}\n"
                 f"RESPONSE HEADERS:\n{header_block(masked)}RESPONSE BODY:\n{body}")
    return Result(0, {"status": status, "headers": dict(masked), "body": parsed(body)}, body)


OPENAPI_METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}


def routes(ctx: Ctx) -> Result:
    cfg = ctx.config
    tctx = placeholders(cfg, ctx.checkout, ctx.paths, slot=lane_slot(ctx))
    url = tctx["base"] + expand(cfg.openapi, tctx)
    status, _, body = send(urllib.request.Request(url, headers=call_headers(cfg, tctx, HTTP_TIMEOUT)))
    try:
        paths = json.loads(body)["paths"] if status == 200 else None
    except (ValueError, KeyError, TypeError):
        paths = None
    if not isinstance(paths, dict) or any(not isinstance(item, dict) for item in paths.values()):
        raise RigError(f"{url} answered {status} with invalid OpenAPI paths", "check openapi in rig.toml, and that the app is up")
    lines = [f"{m.upper()} {path}" for path, item in paths.items() for m in item if m in OPENAPI_METHODS]
    if ctx.args.grep:
        lines = [line for line in lines if ctx.args.grep in line]
    return Result(0, lines, "\n".join(lines))


def logs_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--lines", type=int, default=50, help="number of tail lines (default: 50)")
    parser.add_argument("--grep", help="print only tail lines that contain this text")


def wait_settle_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--timeout", type=float, help="seconds to wait (default: settle_timeout in rig.toml)")


def publish_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("file", help="the message payload file")
    parser.add_argument("--proof", type=run_name, help="append the payload to the proof file")


def publish(ctx: Ctx) -> Result:
    cfg, args = ctx.config, ctx.args
    if cfg.publish is None:
        raise RigError("publish: rig.toml has no publish step", "add publish = { name, cmd } to rig.toml")
    state = require_up(ctx)
    tctx = run_ctx(cfg, state)
    payload = Path(args.file).expanduser().resolve()
    argv = [*(expand(t, tctx) for t in cfg.publish.cmd), str(payload)]
    command = f"cd {shlex.quote(expand(cfg.publish.cwd, tctx))} && {shlex.join(argv)}"
    if args.dry_run:
        return Result(0, {"commands": [command]}, command)
    try:
        body = payload.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as e:
        raise RigError(f"publish cannot read {payload}: {e}", "use a readable UTF-8 payload file") from e
    try:
        r = subprocess.run(argv, cwd=expand(cfg.publish.cwd, tctx),
                           env=app_env(cfg, pick_mode(cfg, state.mode), tctx), capture_output=True, text=True)
    except OSError as e:
        raise RigError(f"publish step {cfg.publish.name} could not start: {e}",
                       "fix publish.cmd or publish.cwd in rig.toml") from e
    if args.proof:
        append_proof(state, args.proof, f"--- publish: {payload}\n{body}\n{r.stdout}{r.stderr}")
    if r.returncode != 0:
        raise RigError(f"publish step {cfg.publish.name} exited {r.returncode}:\n{(r.stdout + r.stderr)[-2000:]}",
                       "check publish in rig.toml and the scratch broker with rig doctor")
    return Result(0, {"output": r.stdout}, r.stdout.rstrip("\n"))


def parse_queues(out: str) -> list[dict]:
    rows = []
    for line in out.splitlines():
        if not line.strip() or line == "name\tmessages_ready\tmessages_unacknowledged\tconsumers":
            continue
        try:
            name, ready, unacked, consumers = line.split("\t")
            rows.append({"name": name, "ready": int(ready), "unacked": int(unacked), "consumers": int(consumers)})
        except ValueError as e:
            raise RigError(f"queues output has an invalid row: {line!r}",
                           "check queues.cmd returns name, messages_ready, messages_unacknowledged, consumers as tab-separated fields") from e
    return rows


def read_queues(ctx: Ctx, deadline: float | None = None) -> list[dict]:
    cfg = ctx.config
    if cfg.queues is None:
        raise RigError("rig.toml has no queues step", "add queues = { name, cmd } to rig.toml; cmd is the args after compose")
    state = require_up(ctx)
    tctx = run_ctx(cfg, state, deadline=deadline)
    argv = [*compose_argv(cfg, "queues", state.slot), *(expand(t, tctx) for t in cfg.queues.cmd)]
    timeout = None if deadline is None else deadline - time.monotonic()
    if timeout is not None and timeout <= 0:
        raise subprocess.TimeoutExpired(argv, timeout)
    try:
        r = subprocess.run(argv, cwd=expand(cfg.queues.cwd, tctx),
                           env=app_env(cfg, pick_mode(cfg, state.mode), tctx), capture_output=True, text=True,
                           timeout=timeout)
    except OSError as e:
        raise RigError(f"queues step {cfg.queues.name} could not start: {e}",
                       "fix queues.cmd or queues.cwd in rig.toml and check docker is installed") from e
    if r.returncode != 0:
        raise RigError(f"queues step {cfg.queues.name} exited {r.returncode}:\n{(r.stdout + r.stderr)[-2000:]}",
                       "check queues in rig.toml and start the scratch services with rig up")
    return parse_queues(r.stdout)


def queues(ctx: Ctx) -> Result:
    rows = read_queues(ctx)
    text = "\n".join(f"{q['name']}\t{q['ready']}\t{q['unacked']}\t{q['consumers']}" for q in rows)
    return Result(0, rows, text)


def wait_settle(ctx: Ctx) -> Result:
    cfg = ctx.config
    timeout = cfg.settle_timeout if ctx.args.timeout is None else ctx.args.timeout
    if not 0 <= timeout < float("inf"):
        raise RigError("wait-settle timeout must be finite and nonnegative", "use rig wait-settle --timeout 10")
    deadline = time.monotonic() + timeout
    by_name = {}
    unsettled = list(cfg.settle_queues)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            rows = read_queues(ctx, deadline=deadline)
        except subprocess.TimeoutExpired as e:
            raise RigError(f"queues did not settle after {timeout}s: {', '.join(cfg.settle_queues)} (queue poll timed out)",
                           "rig logs --grep error") from e
        by_name = {q["name"]: q for q in rows}
        unsettled = [name for name in cfg.settle_queues
                     if name not in by_name or by_name[name]["ready"] != 0 or by_name[name]["unacked"] != 0]
        if time.monotonic() >= deadline:
            break
        if not unsettled:
            return Result(0, {"settled": True, "queues": rows}, "settled " + ", ".join(cfg.settle_queues))
        time.sleep(min(0.5, max(0, deadline - time.monotonic())))
    details = ", ".join(
        f"{name} (ready={by_name[name]['ready']}, unacked={by_name[name]['unacked']})"
        if name in by_name else f"{name} (missing)" for name in (unsettled or cfg.settle_queues)
    )
    raise RigError(f"queues did not settle after {timeout}s: {details}", "rig logs --grep error")


def logs(ctx: Ctx) -> Result:
    if ctx.args.lines < 0:
        raise RigError("logs --lines must be nonnegative", "use rig logs --lines 50")
    lane = ctx.paths
    if read_state(lane) is None:
        raise RigError(f"no run of {ctx.config.repo} is up", "rig up")
    lines = tail(lane.run_dir / "app.log", ctx.args.lines).splitlines() if ctx.args.lines else []
    if ctx.args.grep:
        lines = [line for line in lines if ctx.args.grep in line]
    text = "\n".join(lines)
    return Result(0, {"output": text}, text)


COMMANDS: dict[str, Command] = {
    c.name: c
    for c in (
        Command("up", Group.HEALTH, "Start the scratch services and the app, then wait until it is ready.",
                "rig up --mode real --run login", True, up, up_args),
        Command("doctor", Group.HEALTH, "Check that the running app answers its doctor probes.",
                "rig doctor", False, doctor),
        Command("cleanup", Group.HEALTH, "Stop the app and the scratch services. Keep the evidence.",
                "rig cleanup", True, cleanup),
        Command("check", Group.HEALTH, "Validate rig.toml: keys, placeholders and local hosts only.",
                "rig check", False, check),
        Command("info", Group.INSPECT, "Show the checkout, the run state, the ports and the evidence dir.",
                "rig info evidence", False, info, info_args),
        Command("routes", Group.INSPECT, "List the HTTP routes from the OpenAPI document.",
                "rig routes --grep items", False, routes, routes_args),
        Command("db", Group.INSPECT, "Run SQL in the scratch database service. Reads and writes.",
                "rig db 'select 1' --proof seed", True, db, db_args),
        Command("call", Group.INTERACT, "Send an HTTP request to the running app and record it as proof. "
                "Secret-named headers are masked; bodies are stored in clear.",
                "rig call items POST /items '{\"name\": \"a\"}' -H 'X-Trace: 1'", True, call, call_args),
        Command("publish", Group.INTERACT, "Publish one message to the scratch broker.",
                "rig publish payload.json --proof ev", True, publish, publish_args),
        Command("wait-settle", Group.INTERACT, "Wait until the watched queues are empty.",
                "rig wait-settle", False, wait_settle, wait_settle_args),
        Command("logs", Group.STREAM, "Print the app log of the current run.",
                "rig logs --grep error", False, logs, logs_args),
        Command("queues", Group.STREAM, "List the broker queues and their message counts.",
                "rig queues", False, queues),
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
        epilog=groups
        + "\n\nNotes:\n  thoughts     Link, sync and check the ~/thoughts notes repo."
        + "\n\nRun 'rig <command> --help' for the options and an example.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="print machine-readable JSON")
    common.add_argument("--lane", type=lane_name, help="the run identity (default: main in the main checkout, else git's worktree id, which is "
                             "the worktree dir name with a number added when two worktrees share a dir name; "
                             "rig info lane prints it)")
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


def run_thoughts(argv: list[str]) -> int:
    from rig import thoughts

    return thoughts.main(argv)


def main(argv: list[str]) -> int:
    if argv[:1] == ["thoughts"]:
        return run_thoughts(argv[1:])
    args = build_parser().parse_args(argv)
    try:
        checkout = resolve_checkout(Path.cwd(), os.environ.get("RIG_REPO"))
        config = load_config(verify_root() / checkout.repo)
        lane = current_lane(checkout, args.lane)
        if args.command.name not in ("check", "info"):
            private_dir(cache_root() / checkout.repo)
        if args.lane is None and args.command.name not in ("up", "check", "info"):
            check_owner(checkout, Lane(config.repo, lane), args.command.name)
        return emit(args.command.run(Ctx(checkout, config, args, lane)), args.json)
    except (RigError, OSError) as e:
        if isinstance(e, OSError):
            e = RigError(
                f"{args.command.name} failed: {e}",
                "check the path and permissions in the error (for Docker, install it or fix RIG_DOCKER); "
                "then rig cleanup and retry",
            )
        text = json.dumps({"error": e.msg, "fix": e.fix}) if args.json else f"error: {e.msg}\nfix: {e.fix}"
        print(text, file=sys.stderr)
        return 1


def cli() -> None:
    sys.exit(main(sys.argv[1:]))
