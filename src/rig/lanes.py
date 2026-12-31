from __future__ import annotations

import contextlib
import fcntl
import json
import os
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path

from rig.checkout import MAIN_LANE
from rig.config import AppShape, Config, cache_root
from rig.errors import RigError, StateError
from rig.process import APP_PID, SETUP_PID, alive, is_recorded, owns_port, recorded_process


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
class Failure:
    step: str | None
    exit_code: int | None
    error: str
    log: str | None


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
    base: str | None
    evidence: str
    started: str
    failure: Failure | None = None
    rig_pid: int | None = None
    lane: str = MAIN_LANE
    slot: int = 0
    compose_project: str | None = None
    compose_file: str | None = None
    shape: AppShape = AppShape.SERVER


def phase_name(phase: Phase | None) -> str:
    return phase.value if phase else "DOWN"


def move(state: RunState | None, to: Phase | None) -> None:
    start = state.phase if state else None
    if to not in MOVES[start]:
        raise StateError(
            f"the run cannot move from {phase_name(start)} to {phase_name(to)}", "run rig cleanup"
        )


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
        if not isinstance(data, dict):
            raise TypeError(f"{type(data).__name__} is not a JSON object")
        failure = data.get("failure")
        state = RunState(
            **{
                **data,
                "phase": Phase(data["phase"]),
                "shape": AppShape(data.get("shape", "server")),
                "failure": None if failure is None else Failure(**failure),
            }
        )
        if not (state.pid is None or type(state.pid) is int):
            raise TypeError(f"pid {state.pid!r} is not an integer")
        if not (
            isinstance(state.ports, dict) and all(type(v) is int for v in state.ports.values())
        ):
            raise TypeError(f"ports {state.ports!r} is not a table of integer ports")
        if state.shape is AppShape.SERVER and "app" not in state.ports:
            raise TypeError(f"ports {state.ports!r} has no integer app port")
        return state
    except (ValueError, TypeError, KeyError) as e:
        fix = "run rig cleanup" if lane.name == MAIN_LANE else f"run rig cleanup --lane {lane.name}"
        raise StateError(f"{path} is not a run state: {e}", fix) from e


def write_state(lane: Lane, state: RunState) -> None:
    path = lane.state_path
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("state.json.tmp")
    data = {**asdict(state), "phase": state.phase.value, "shape": state.shape.value}
    # Lane main at slot 0 drops lane and slot.
    # So a 0.2.1 rig can read a state with no compose project.
    if state.lane == MAIN_LANE:
        del data["lane"]
    if state.slot == 0:
        del data["slot"]
    if state.shape is AppShape.SERVER:
        del data["shape"]
    for key in ("compose_project", "compose_file"):
        if data[key] is None:
            del data[key]
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


SLOT_STRIDE = 1000


def slot_ports(cfg: Config, slot: int) -> dict[str, int]:
    return {k: v + slot * SLOT_STRIDE for k, v in cfg.ports.items()}


def slot_project(cfg: Config, slot: int) -> str | None:
    return (
        cfg.compose_project
        if slot == 0 or cfg.compose_project is None
        else f"{cfg.compose_project}-{slot}"
    )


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
    dead = sorted(
        (lease for lease in leases if not lease.live and lease.slot < max_runs),
        key=lambda lease: lease.started,
    )
    return (dead[0].slot, dead[0]) if dead else None


def already_up(state: RunState, tree: Path) -> RigError:
    fix = (
        "rig cleanup"
        if Path(state.tree).resolve() == tree.resolve()
        else f"pass --lane NAME, or rig cleanup in {state.tree}"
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


def max_runs_reached(cfg: Config, leases: list[Lease]) -> RigError:
    names = ", ".join(sorted(lease.lane for lease in leases))
    return RigError(
        f"max_runs {cfg.max_runs} reached for {cfg.repo} (up lanes: {names})",
        "rig cleanup --lane <name>, or raise max_runs in rig.toml",
    )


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


def server_holds(lane: Lane, state: RunState) -> bool:
    return state.pid is not None and alive(state.pid) and owns_port(state.pid, state.ports["app"])


def worker_holds(lane: Lane, state: RunState) -> bool:
    record = recorded_process(lane.run_dir / APP_PID)
    return (
        state.pid is not None
        and alive(state.pid)
        and record is not None
        and record.pid == state.pid
        and is_recorded(record)
    )


HOLDS: dict[AppShape, Callable[[Lane, RunState], bool]] = {
    AppShape.SERVER: server_holds,
    AppShape.WORKER: worker_holds,
    AppShape.TOOL: lambda lane, state: True,
}


def holds_app(lane: Lane, state: RunState) -> bool:
    return HOLDS[state.shape](lane, state)
