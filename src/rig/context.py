from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path

from rig.checkout import Checkout
from rig.config import docker_bin, expand
from rig.domain.app import Config, Mode
from rig.domain.run import RunState
from rig.domain.slots import slot_ports, slot_project
from rig.errors import ConfigError, RigError
from rig.lanes import Lane

POETRY = "poetry"


def venv_path(venv: str, tree: Path, deadline: float | None = None) -> Path:
    if venv != POETRY:
        return tree / venv
    try:
        r = subprocess.run(
            [POETRY, "env", "info", "-p"],
            check=False,
            cwd=tree,
            capture_output=True,
            text=True,
            timeout=None if deadline is None else deadline - time.monotonic(),
        )
    except FileNotFoundError as e:
        # A missing cwd gives the same error as a missing command.
        if not tree.is_dir():
            raise ConfigError(
                f"venv: the checkout {tree} does not exist",
                "restore it, or stop its run with rig cleanup --lane NAME "
                "(rig info lanes lists the lanes)",
            ) from e
        raise ConfigError(
            "venv: poetry is not on PATH", "install poetry, or set venv to a path"
        ) from e
    if r.returncode != 0 or not r.stdout.strip():
        raise ConfigError(
            f"venv: 'poetry env info -p' in {tree} found no venv: {r.stderr.strip()}",
            f"run 'poetry sync' in {tree}",
        )
    return Path(r.stdout.strip())


VENV_LATER = "{venv}"


def placeholders(
    cfg: Config,
    checkout: Checkout,
    lane: Lane,
    deadline: float | None = None,
    venv: bool = True,
    slot: int = 0,
    mode: str | None = None,
    evidence: str | None = None,
) -> dict[str, str]:
    project = slot_project(cfg, slot)
    ctx = {
        "tree": str(checkout.tree),
        "skill": str(cfg.skill_dir),
        "run": str(lane.run_dir),
        "evidence": evidence or str(lane.evidence_dir / "check"),
        "mode": mode or cfg.default_mode,
        **{f"port.{k}": str(v) for k, v in slot_ports(cfg, slot).items()},
        **({"compose.project": project} if project else {}),
    }
    if cfg.venv is not None and not venv:
        ctx["venv"] = VENV_LATER
    elif cfg.venv is not None:
        path = venv_path(cfg.venv, checkout.tree, deadline=deadline)
        if not path.is_dir():
            fix = (
                "rig up runs deps.sync first"
                if cfg.deps
                else f"create the venv of {checkout.tree} first"
            )
            raise ConfigError(f"venv: {path} is not a directory", fix)
        ctx["venv"] = str(path)
    if cfg.base_url is not None:
        ctx["base"] = expand(cfg.base_url, ctx)
    return ctx


def app_env(cfg: Config, mode: Mode, ctx: dict[str, str]) -> dict[str, str]:
    env = {
        **{k: os.environ[k] for k in ("HOME", "PATH") if k in os.environ},
        **{k: expand(v, ctx) for k, v in cfg.env.items()},
    }
    for k, v in mode.env.items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = expand(v, ctx)
    return env


def port_vars(ports: dict[str, int]) -> dict[str, str]:
    return {
        f"VERIFY_{re.sub(r'[^A-Za-z0-9]', '_', k).upper()}_PORT": str(v) for k, v in ports.items()
    }


def compose_env(ports: dict[str, int]) -> dict[str, str]:
    return {**os.environ, **port_vars(ports)}


def compose_argv(cfg: Config, what: str, slot: int = 0) -> list[str]:
    project, file = slot_project(cfg, slot), compose_path(cfg)
    if project is None or file is None:
        raise RigError(
            f"{what} needs compose, and rig.toml has none",
            "add compose to rig.toml: compose = { project, file }",
        )
    return compose_cmd(project, file)


def compose_path(cfg: Config) -> str | None:
    return None if cfg.compose_file is None else str(cfg.skill_dir / cfg.compose_file)


def compose_cmd(project: str, file: str) -> list[str]:
    return [docker_bin(), "compose", "-p", project, "-f", file]


def run_ctx(cfg: Config, state: RunState, deadline: float | None = None) -> dict[str, str]:
    checkout = Checkout(Path(state.tree), state.repo, state.branch, state.head)
    ports = {f"port.{k}": str(v) for k, v in state.ports.items()}
    base = {} if state.base is None else {"base": state.base}
    return {
        **placeholders(
            cfg,
            checkout,
            Lane(cfg.repo, state.lane),
            deadline=deadline,
            slot=state.slot,
            mode=state.mode,
            evidence=state.evidence,
        ),
        **ports,
        **base,
    }


def pick_mode(cfg: Config, name: str | None) -> Mode:
    name = name or cfg.default_mode
    if name not in cfg.modes:
        raise RigError(f"mode {name} is not in rig.toml", f"use one of: {', '.join(cfg.modes)}")
    return cfg.modes[name]
