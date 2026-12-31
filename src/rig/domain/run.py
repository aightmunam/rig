"""One run of an app: its phase, its state and the allowed moves."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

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
