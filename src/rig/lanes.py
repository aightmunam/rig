from __future__ import annotations

import contextlib
import fcntl
import json
import os
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from pathlib import Path

from rig.config import cache_root
from rig.domain.app import AppShape
from rig.domain.run import (
    MAIN_LANE,
    Failure,
    Phase,
    RunState,
    ServerRun,
    ToolRun,
    WorkerRun,
    for_lane,
)
from rig.errors import RigError, StateError
from rig.process import APP_PID, SETUP_PID, alive, is_recorded, owns_port, recorded_process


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


def compose_mark(repo: str, project: str) -> Path:
    """The file that exists from the first compose up of project by rig to its compose down."""
    return cache_root() / repo / "compose" / project


def read_state(lane: Lane) -> RunState | None:
    path = lane.state_path
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise TypeError(f"{type(data).__name__} is not a JSON object")
        shape = AppShape(data.pop("shape", "server"))
        pid, ports, failure = data.pop("pid"), data["ports"], data.get("failure")
        if not (pid is None or type(pid) is int):
            raise TypeError(f"pid {pid!r} is not an integer")
        if not (isinstance(ports, dict) and all(type(v) is int for v in ports.values())):
            raise TypeError(f"ports {ports!r} is not a table of integer ports")
        fields = {
            **data,
            "phase": Phase(data["phase"]),
            "failure": None if failure is None else Failure(**failure),
        }
        match shape:
            case AppShape.SERVER:
                return ServerRun(**fields, pid=pid)
            case AppShape.WORKER:
                return WorkerRun(**fields, pid=pid)
            case AppShape.TOOL:
                if pid is not None:
                    raise TypeError(f"pid {pid} is set, and a run with no app has no pid")
                return ToolRun(**fields)
    except (ValueError, TypeError, KeyError) as e:
        raise StateError(
            f"{path} is not a run state: {e}", f"run {for_lane('rig cleanup', lane.name)}"
        ) from e


def write_state(lane: Lane, state: RunState) -> None:
    path = lane.state_path
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("state.json.tmp")
    data = {
        **asdict(state),
        "phase": state.phase.value,
        "pid": state.pid,
        "shape": state.shape.value,
    }
    # Lane main at slot 0 drops lane and slot.
    # So a 0.2.1 rig can read a state with no compose project.
    if state.lane == MAIN_LANE:
        del data["lane"]
    if state.slot == 0:
        del data["slot"]
    if isinstance(state, ServerRun):
        del data["shape"]
    for key in ("compose_project", "compose_file"):
        if data[key] is None:
            del data[key]
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


def already_up(state: RunState, tree: Path) -> RigError:
    cleanup = for_lane("rig cleanup", state.lane)
    fix = (
        cleanup
        if Path(state.tree).resolve() == tree.resolve()
        else f"pass --lane NAME, or {cleanup} in {state.tree}"
    )
    pid = [f"pid {state.pid}"] if state.pid is not None else []
    port = [f"port {state.ports['app']}"] if "app" in state.ports else []
    return RigError(
        f"already up in {state.tree} ({', '.join([*pid, *port, f'mode {state.mode}'])})", fix
    )


def repo_lanes(repo: str) -> list[Lane]:
    names = [
        MAIN_LANE,
        *sorted(p.name for p in (cache_root() / repo / "lanes").glob("*") if p.is_dir()),
    ]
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
    if lane.name != MAIN_LANE or any(
        slot_zero_maybe_held(other) for other in repo_lanes(lane.repo) if other != lane
    ):
        return None
    return 0


def slot_zero_maybe_held(lane: Lane) -> bool:
    try:
        state = read_state(lane)
    except StateError:
        return True
    return state is not None and state.slot == 0


def running_setup(lane: Lane) -> tuple[int, str] | None:
    record = recorded_process(lane.run_dir / SETUP_PID)
    if record is None or not alive(record.pid, group=True) or not is_recorded(record):
        return None
    return record.pid, record.name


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
            return RigError(
                f"another rig up of lane {lane.name} is starting", "wait for it to finish"
            )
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
        return holds_app(lane, state)
    return False


def server_holds(state: ServerRun) -> bool:
    return state.pid is not None and alive(state.pid) and owns_port(state.pid, state.app_port)


def worker_holds(lane: Lane, state: WorkerRun) -> bool:
    record = recorded_process(lane.run_dir / APP_PID)
    return (
        state.pid is not None
        and alive(state.pid)
        and record is not None
        and record.pid == state.pid
        and is_recorded(record)
    )


def holds_app(lane: Lane, state: RunState) -> bool:
    match state:
        case ServerRun():
            return server_holds(state)
        case WorkerRun():
            return worker_holds(lane, state)
        case ToolRun():
            return True
