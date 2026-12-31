from __future__ import annotations

import shlex
import shutil
import sys
from pathlib import Path
from typing import NamedTuple

from rig.context import compose_argv, compose_cmd, compose_env
from rig.domain.app import Config
from rig.domain.run import Phase, RunState, move
from rig.errors import RigError
from rig.lanes import Lane, holds_app, running_setup, stateless_slot
from rig.process import (
    APP_PID,
    PidRecord,
    alive,
    exit_text,
    is_recorded,
    leads_group,
    recorded_process,
    run_bounded,
    stop,
)

COMPOSE_TIMEOUT = 600


def recover(cfg: Config, lane: Lane, state: RunState) -> None:
    why = {
        Phase.FAILED: "failed startup",
        Phase.STARTING: "interrupted startup",
        Phase.UP: "app that exited",
    }
    print(f"previous run: recovering {why[state.phase]}", file=sys.stderr)
    kept = Path(state.evidence) / "run"
    shutil.copytree(
        lane.run_dir, kept, dirs_exist_ok=True, ignore=shutil.ignore_patterns("state.json*")
    )
    tear_down(cfg, lane, state)
    print(f"previous run: logs kept at {kept}", file=sys.stderr)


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
    kill, app_line = app_step(cfg, lane, state)
    compose_down = compose_down_argv(cfg, lane, state)
    setup = running_setup(lane)
    lines = [f"stop setup step {setup[1]} pid {setup[0]}"] if setup else []
    lines += [app_line]
    lines += [f"compose: {shlex.join(compose_down)}"] if compose_down else []
    lines += [f"remove {lane.run_dir}"]
    return TeardownPlan(setup, kill, compose_down, lines)


def app_step(cfg: Config, lane: Lane, state: RunState | None) -> tuple[int | None, str]:
    """Return the app pid to stop, or None, and the plan line that says why."""
    pid = state.pid if state else None
    port = (state.ports if state else cfg.ports).get("app")
    record = recorded_process(lane.run_dir / APP_PID)
    if state is not None and pid is None and record is not None and is_recorded(record):
        pid = record.pid
    reused = (
        pid is not None
        and record is not None
        and record.pid == pid
        and alive(pid)
        and not is_recorded(record)
    )
    kill = (
        state is not None
        and pid is not None
        and alive(pid)
        and not reused
        and (state.phase is not Phase.UP or holds_app(lane, state))
    )
    return pid if kill else None, pid_line(pid, kill, reused, record, port)


def compose_down_argv(cfg: Config, lane: Lane, state: RunState | None) -> list[str] | None:
    slot = state.slot if state else stateless_slot(lane)
    if state and state.compose_project and state.compose_file:
        compose = compose_cmd(state.compose_project, state.compose_file)
    elif cfg.compose_project and slot is not None:
        compose = compose_argv(cfg, "cleanup", slot)
    else:
        return None
    return [*compose, "down", "-v", "--remove-orphans"]


def pid_line(
    pid: int | None, kill: bool, reused: bool, record: PidRecord | None, port: int | None
) -> str:
    if kill:
        return f"stop pid {pid}"
    if pid is None:
        return "no app pid"
    if reused and record is not None:
        return (
            f"skip pid {pid}: another process has this pid now "
            f"(rig started its app at {record.started})"
        )
    if port is None:
        return f"skip pid {pid}: it is not running, or it is not the process rig started"
    return f"skip pid {pid}: it is not running, or it does not own port {port}"


class Denied(NamedTuple):
    what: str
    pid: int
    kill_arg: str


def stop_or_denied(what: str, pid: int, group: bool) -> list[Denied]:
    try:
        stop(pid, group=group)
    except PermissionError:
        return [Denied(what, pid, f"-{pid}" if group else str(pid))]
    return []


def run_compose_down(argv: list[str], ports: dict[str, int]) -> None:
    r = run_bounded(
        argv,
        "compose down",
        COMPOSE_TIMEOUT,
        "check docker, then rig cleanup",
        env=compose_env(ports),
    )
    if r.returncode != 0:
        raise RigError(exit_text("compose down", r), "fix it, then rig cleanup")


def tear_down(cfg: Config, lane: Lane, state: RunState | None) -> list[str]:
    setup, pid, compose_down, lines = teardown_plan(cfg, lane, state)
    denied: list[Denied] = []
    if setup:
        denied += stop_or_denied(f"setup step {setup[1]} pid", setup[0], group=True)
    if pid is not None:
        denied += stop_or_denied("app pid", pid, group=leads_group(pid))
    if compose_down:
        run_compose_down(compose_down, state.ports if state else cfg.ports)
    if state is not None:
        move(state, None)
    shutil.rmtree(lane.run_dir, ignore_errors=True)
    if denied:
        raise RigError(
            f"no permission to stop {' and '.join(f'{d.what} {d.pid}' for d in denied)}; "
            f"compose is down and {lane.run_dir} is removed",
            f"stop it as its owner (sudo kill -- {' '.join(d.kill_arg for d in denied)}), "
            "then rig cleanup",
        )
    return lines
