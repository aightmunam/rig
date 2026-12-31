from __future__ import annotations

import os
import re
import stat
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from rig.domain.app import (
    MAX_RUNS_DEFAULT,
    CmdProbe,
    Config,
    Deps,
    HostCmdProbe,
    LogProbe,
    Mode,
    Probe,
    Step,
    UrlProbe,
)
from rig.errors import ConfigError


def _root(name: str, default: str) -> Path:
    # Steps run in other dirs, so a relative path must not reach {run} or {skill}.
    return Path(os.environ.get(name) or default).expanduser().absolute()


def verify_root() -> Path:
    return _root("RIG_VERIFY_DIR", "~/.agents/verify")


def cache_root() -> Path:
    return _root("RIG_CACHE_DIR", "~/.cache/rig")


def private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    st = path.stat()
    if st.st_uid == os.getuid() and stat.S_IMODE(st.st_mode) != 0o700:
        path.chmod(0o700)
    return path


def docker_bin() -> str:
    return os.environ.get("RIG_DOCKER", "docker")


SETTLE_TIMEOUT_DEFAULT = 10
MAX_PORT = 65535


def _need[T](value: object, kind: type[T], key: str, what: str) -> T:
    if not isinstance(value, kind):
        raise ConfigError(
            f"rig.toml: {key} must be {what}, got {value!r}", f"write {key} as {what}"
        )
    return value


def _int(value: object, key: str, low: int, high: int | None = None) -> int:
    if type(value) is not int or value < low or high is not None and value > high:
        what = (
            f"an integer of {low} or more" if high is None else f"an integer from {low} to {high}"
        )
        raise ConfigError(
            f"rig.toml: {key} must be {what}, got {value!r}", f"write {key} as {what}"
        )
    return value


def _get(t: dict[str, Any], k: str, key: str) -> object:
    if k not in t:
        raise ConfigError(f"rig.toml: {key} is missing", f"add {key} to rig.toml")
    return t[k]


def _table(value: object, key: str, keys: set[str]) -> dict[str, Any]:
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


def _argv(value: object, key: str) -> tuple[str, ...]:
    argv = _str_list(value, key)
    if not argv:
        raise ConfigError(
            f"rig.toml: {key} must hold a command, got []", f"write the command in {key}"
        )
    return argv


def _step(value: object, key: str, cwd: str = "{run}") -> Step:
    t = _table(value, key, {"name", "cmd", "cwd"})
    return Step(
        name=_need(_get(t, "name", f"{key}.name"), str, f"{key}.name", "a string"),
        cmd=_argv(_get(t, "cmd", f"{key}.cmd"), f"{key}.cmd"),
        cwd=_need(t.get("cwd", cwd), str, f"{key}.cwd", "a string"),
    )


PROBE_KEYS = {"name", "url", "cmd", "host_cmd", "log", "contains"}


PROBE_KINDS: dict[str, Callable[[str, Any, str], Probe]] = {
    "url": UrlProbe,
    "cmd": CmdProbe,
    "host_cmd": HostCmdProbe,
    "log": LogProbe,
}
LIST_KINDS = {"cmd", "host_cmd"}
LOG_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*$")


def _probe(value: object, where: str, keys: set[str] = PROBE_KEYS) -> Probe:
    t = _table(value, where, keys)
    kinds = [k for k in PROBE_KINDS if k in t]
    if len(kinds) != 1:
        *rest, last = PROBE_KINDS
        names = f"{', '.join(rest)} and {last}"
        raise ConfigError(
            f"rig.toml: {where} needs exactly one of {names}", f"keep one of {names} in {where}"
        )
    name = _need(_get(t, "name", f"{where}.name"), str, f"{where}.name", "a string")
    kind = kinds[0]
    target: str | tuple[str, ...] = (
        _argv(t[kind], f"{where}.{kind}")
        if kind in LIST_KINDS
        else _need(t[kind], str, f"{where}.{kind}", "a string")
    )
    if kind == "log" and not LOG_NAME.fullmatch(str(target)):
        raise ConfigError(
            f"rig.toml: {where}.log must be a file name in the run dir, got {target!r}",
            f"write {where}.log as a file name in the run dir, for example app.log",
        )
    contains = _need(_get(t, "contains", f"{where}.contains"), str, f"{where}.contains", "a string")
    return PROBE_KINDS[kind](name, target, contains)


READY_TIMEOUT = 60


def _ready(value: object) -> tuple[tuple[Probe, ...], int]:
    if isinstance(value, list):
        return tuple(_probe(v, f"ready[{i}]") for i, v in enumerate(value)), READY_TIMEOUT
    t = _need(value, dict, "ready", "a table or an array of tables")
    probe = _probe(t, "ready", PROBE_KEYS | {"timeout"})
    return (probe,), _int(t.get("timeout", READY_TIMEOUT), "ready.timeout", 0)


def _env(value: object, key: str) -> dict[str, str]:
    t = _need(value, dict, key, "a table of NAME = value")
    return {k: _need(v, str, f"{key}.{k}", "a string") for k, v in t.items()}


def _mode_env(value: object, key: str) -> dict[str, str | None]:
    t = _need(value, dict, key, "a table of NAME = value, or NAME = false to remove NAME")
    return {
        k: None if v is False else _need(v, str, f"{key}.{k}", "a string or false")
        for k, v in t.items()
    }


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
    return Deps(
        *(
            Step(f"deps.{k}", _argv(_get(t, k, f"deps.{k}"), f"deps.{k}"), cwd)
            for k in ("check", "sync")
        )
    )


def _ports(value: object) -> dict[str, int]:
    t = _need(value, dict, "ports", "a table of name = port")
    return {k: _int(v, f"ports.{k}", 1, MAX_PORT) for k, v in t.items()}


def _list(value: object, key: str) -> list[Any]:
    return _need(value, list, key, "a list of tables")


TOP_KEYS = {
    "venv",
    "ports",
    "base_url",
    "compose",
    "env",
    "setup",
    "app",
    "ready",
    "doctor",
    "modes",
    "default_mode",
    "openapi",
    "db",
    "publish",
    "queues",
    "settle_queues",
    "settle_timeout",
    "call",
    "deps",
    "max_runs",
}
DEFAULT_MODE = "default"


def _compose(t: dict[str, Any]) -> tuple[str | None, str | None, tuple[str, ...]]:
    compose = _table(t.get("compose", {}), "compose", {"project", "file", "services"})
    if compose and not {"project", "file"} <= set(compose):
        raise ConfigError(
            "rig.toml: compose needs project and file", "add compose.project and compose.file"
        )
    return (
        _need(compose["project"], str, "compose.project", "a string") if compose else None,
        _need(compose["file"], str, "compose.file", "a string") if compose else None,
        _str_list(compose.get("services", []), "compose.services"),
    )


def _config(skill_dir: Path, data: dict[str, Any]) -> Config:
    t = _table(data, "rig.toml", TOP_KEYS)
    compose_project, compose_file, compose_services = _compose(t)
    modes = {
        k: _mode(k, v)
        for k, v in _need(t.get("modes", {}), dict, "modes", "a table of mode tables").items()
    }
    call = _table(t.get("call", {}), "call", {"header_cmd"})
    # rig db can run with no run up, and then {run} does not exist.
    db = _step(t["db"], "db", cwd="{skill}") if "db" in t else None
    optional_step = {k: _step(t[k], k) if k in t else None for k in ("publish", "queues")}
    ready, ready_timeout = _ready(t.get("ready", []))
    ports = _ports(t.get("ports", {}))
    default_base = "http://127.0.0.1:{port.app}" if "app" in ports else None
    return Config(
        repo=skill_dir.name,
        skill_dir=skill_dir,
        venv=_need(t["venv"], str, "venv", "a string") if "venv" in t else None,
        ports=ports,
        base_url=_need(t["base_url"], str, "base_url", "a string")
        if "base_url" in t
        else default_base,
        compose_project=compose_project,
        compose_file=compose_file,
        compose_services=compose_services,
        env=_env(t.get("env", {}), "env"),
        setup=tuple(
            _step(v, f"setup[{i}]") for i, v in enumerate(_list(t.get("setup", []), "setup"))
        ),
        app=_step(t["app"], "app") if "app" in t else None,
        ready=ready,
        ready_timeout=ready_timeout,
        doctor=tuple(
            _probe(v, f"doctor[{i}]") for i, v in enumerate(_list(t.get("doctor", []), "doctor"))
        ),
        modes=modes or {DEFAULT_MODE: Mode(DEFAULT_MODE, {}, None)},
        default_mode=_need(t.get("default_mode", DEFAULT_MODE), str, "default_mode", "a string"),
        openapi=_need(t.get("openapi", "/openapi.json"), str, "openapi", "a string"),
        db=db,
        publish=optional_step["publish"],
        queues=optional_step["queues"],
        settle_queues=_str_list(t.get("settle_queues", []), "settle_queues"),
        settle_timeout=_int(t.get("settle_timeout", SETTLE_TIMEOUT_DEFAULT), "settle_timeout", 0),
        call_header_cmd=_argv(call["header_cmd"], "call.header_cmd")
        if "header_cmd" in call
        else None,
        deps=_deps(t["deps"]) if "deps" in t else None,
        max_runs=_int(t.get("max_runs", MAX_RUNS_DEFAULT), "max_runs", 1),
    )


def load_config(skill_dir: Path) -> Config:
    path = skill_dir / "rig.toml"
    if not path.is_file():
        raise ConfigError(f"no rig.toml in {skill_dir}", "run the verifier skill to write it")
    try:
        return _config(skill_dir, tomllib.loads(path.read_text(encoding="utf-8")))
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}", "fix the TOML syntax") from e
    except UnicodeDecodeError as e:
        raise ConfigError(f"{path}: {e}", "save the file as UTF-8") from e


PLACEHOLDER = re.compile(r"\{([^{}]+)\}")


def expand(template: str, ctx: dict[str, str]) -> str:
    def value(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in ctx:
            known = ", ".join("{" + k + "}" for k in sorted(ctx))
            raise ConfigError(
                f"unknown placeholder {{{name}}} in {template!r}", f"use one of: {known}"
            )
        return ctx[name]

    return PLACEHOLDER.sub(value, template)


def expand_known(template: str, ctx: dict[str, str]) -> str:
    return PLACEHOLDER.sub(lambda m: ctx.get(m.group(1), m.group(0)), template)
