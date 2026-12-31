"""One run of an app: its phase, its state and the allowed moves."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import ClassVar

from rig.domain.app import AppShape
from rig.errors import StateError

MAIN_LANE = "main"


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


@dataclass(frozen=True, kw_only=True)
class _Run:
    phase: Phase
    repo: str
    tree: str
    branch: str
    head: str
    mode: str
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


@dataclass(frozen=True, kw_only=True)
class ServerRun(_Run):
    """A run whose app listens on ports.app. The pid is None until rig starts the app."""

    shape: ClassVar[AppShape] = AppShape.SERVER
    pid: int | None = None

    def __post_init__(self) -> None:
        if "app" not in self.ports:
            raise ValueError(f"ports {self.ports!r} has no integer app port")

    @property
    def app_port(self) -> int:
        return self.ports["app"]


@dataclass(frozen=True, kw_only=True)
class WorkerRun(_Run):
    """A run whose app has no port. The pid is None until rig starts the app."""

    shape: ClassVar[AppShape] = AppShape.WORKER
    pid: int | None = None


@dataclass(frozen=True, kw_only=True)
class ToolRun(_Run):
    """A run with no app, so it never has a pid."""

    shape: ClassVar[AppShape] = AppShape.TOOL
    pid: ClassVar[None] = None


AppRun = ServerRun | WorkerRun
RunState = AppRun | ToolRun

RUN_TYPES: dict[AppShape, type[ServerRun | WorkerRun | ToolRun]] = {
    AppShape.SERVER: ServerRun,
    AppShape.WORKER: WorkerRun,
    AppShape.TOOL: ToolRun,
}


def for_lane(command: str, lane: str) -> str:
    """The rig command as a fix prints it. Without --lane it can act on another lane."""
    return command if lane == MAIN_LANE else f"{command} --lane {lane}"


def phase_name(phase: Phase | None) -> str:
    return phase.value if phase else "DOWN"


def move(state: RunState | None, to: Phase | None) -> None:
    start = state.phase if state else None
    if to not in MOVES[start]:
        raise StateError(
            f"the run cannot move from {phase_name(start)} to {phase_name(to)}", "run rig cleanup"
        )
