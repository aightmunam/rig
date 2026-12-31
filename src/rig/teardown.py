import shlex
import shutil
import sys
from pathlib import Path
from typing import NamedTuple

from rig.context import compose_argv, compose_cmd, compose_env
from rig.domain.app import Config
from rig.domain.run import Phase, RunState, for_lane, move
from rig.domain.slots import slot_project
from rig.errors import RigError
from rig.lanes import Lane, compose_mark, holds_app, running_setup, stateless_slot
from rig.process import (
    APP_PID,
    SETUP_PID,
    PidRecord,
    alive,
    exit_text,
    is_recorded,
    leads_group,
    left_in_group,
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
    shutil.copytree(lane.run_dir, kept, dirs_exist_ok=True, ignore=not_kept)
    tear_down(cfg, lane, state)
    print(f"previous run: logs kept at {kept}", file=sys.stderr)


def not_kept(folder: str, names: list[str]) -> set[str]:
    """The state files, and what copytree cannot copy: a socket, a pipe or a dangling link."""
    paths = [Path(folder, name) for name in names]
    return {
        p.name for p in paths if p.name.startswith("state.json") or not (p.is_file() or p.is_dir())
    }


def evidence_kept(lane: Lane, state: RunState | None) -> Path:
    if state is not None:
        return Path(state.evidence)
    latest = lane.evidence_dir / "latest"
    return latest.resolve() if latest.exists() else latest.parent


class TeardownPlan(NamedTuple):
    setup: tuple[int, str] | None
    kill: int | None
    project: str | None
    compose_down: list[str] | None
    orphans: dict[int, list[str]]
    lines: list[str]


def teardown_plan(cfg: Config, lane: Lane, state: RunState | None) -> TeardownPlan:
    pid, kill, app_line = app_step(cfg, lane, state)
    project, compose_down = compose_down_argv(cfg, lane, state)
    run_dir = lane.run_dir
    setup = running_setup(lane)
    setup_record = recorded_process(run_dir / SETUP_PID)
    leaders = [pid, setup_record.pid if setup_record else None]
    orphans = {p: left for p in leaders if p is not None and (left := left_in_group(p))}
    lines = [f"stop setup step {setup[1]} pid {setup[0]}"] if setup else []
    lines += [app_line]
    lines += [f"skip process group {p}: its first process exited" for p in orphans]
    lines += [f"compose: {shlex.join(compose_down)}"] if compose_down else []
    lines += [f"remove {run_dir}"]
    return TeardownPlan(setup, pid if kill else None, project, compose_down, orphans, lines)


def app_step(cfg: Config, lane: Lane, state: RunState | None) -> tuple[int | None, bool, str]:
    port = (state.ports if state else cfg.ports).get("app")
    record = recorded_process(lane.run_dir / APP_PID)
    pid = state.pid if state else None
    if pid is None and record is not None:
        pid = record.pid
    if record is not None and record.pid != pid:
        record = None
    reused = record is not None and alive(record.pid) and not is_recorded(record)
    # A record without a start time does not show that rig started the process.
    recorded = record is not None and record.started is not None
    kill = (
        pid is not None
        and alive(pid)
        and not reused
        and (
            recorded
            or (state is not None and (state.phase is not Phase.UP or holds_app(lane, state)))
        )
    )
    return pid, kill, pid_line(pid, kill, reused, record, port)


def compose_down_argv(
    cfg: Config, lane: Lane, state: RunState | None
) -> tuple[str | None, list[str] | None]:
    slot = state.slot if state else stateless_slot(lane)
    project = state.compose_project if state else None if slot is None else slot_project(cfg, slot)
    # Without a state, only the mark shows that rig started the project.
    started = state is not None or (project and compose_mark(cfg.repo, project).is_file())
    if state and state.compose_project and state.compose_file:
        compose = compose_cmd(state.compose_project, state.compose_file)
    elif cfg.compose_project and slot is not None and started:
        compose = compose_argv(cfg, "cleanup", slot)
    else:
        compose = None
    compose_down = [*compose, "down", "-v", "--remove-orphans"] if compose else None
    return project, compose_down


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


def run_compose_down(argv: list[str], ports: dict[str, int], cleanup: str) -> None:
    r = run_bounded(
        argv,
        "compose down",
        COMPOSE_TIMEOUT,
        f"check docker, then {cleanup}",
        env=compose_env(ports),
    )
    if r.returncode != 0:
        raise RigError(exit_text("compose down", r), f"fix it, then {cleanup}")


def tear_down(cfg: Config, lane: Lane, state: RunState | None) -> list[str]:
    setup, pid, project, compose_down, orphans, lines = teardown_plan(cfg, lane, state)
    run_dir = lane.run_dir
    cleanup = for_lane("rig cleanup", lane.name)
    denied: list[Denied] = []
    if setup:
        denied += stop_or_denied(f"setup step {setup[1]} pid", setup[0], group=True)
    if pid is not None:
        denied += stop_or_denied("app pid", pid, group=leads_group(pid))
    if compose_down:
        run_compose_down(compose_down, state.ports if state else cfg.ports, cleanup)
    if project:
        compose_mark(cfg.repo, project).unlink(missing_ok=True)
    if state is not None:
        move(state, None)
    shutil.rmtree(run_dir, ignore_errors=True)
    problems, fixes = [], []
    if denied:
        names = " and ".join(f"{d.what} {d.pid}" for d in denied)
        problems.append(f"no permission to stop {names}")
        fixes.append(f"stop it as its owner (sudo kill -- {' '.join(d.kill_arg for d in denied)})")
    for leader, left in orphans.items():
        problems.append(
            f"process group {leader} still runs, but its first process exited, "
            "so rig cannot show that it started these processes:\n" + "\n".join(left)
        )
        fixes.append(f"check them, then run kill -- -{leader}")
    if problems:
        raise RigError(
            f"compose is down and {run_dir} is removed, but {'; '.join(problems)}",
            f"{', '.join(fixes)}, then {cleanup}",
        )
    return lines
