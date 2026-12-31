from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from rig.checkout import Checkout
from rig.domain.app import Config
from rig.domain.run import MAIN_LANE, Failure, Phase, RunState, for_lane
from rig.errors import RigError, StateError
from rig.lanes import Lane, is_live, read_state, readable_lane_states, stateless_slot


@dataclass
class Result:
    code: int
    data: dict[str, Any] | list[Any]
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
    owner_check: bool = True


def check_owner(checkout: Checkout, lane: Lane, command: str) -> None:
    """Refuse to act on a run that another checkout started.

    An example is a second clone of the repo that also uses lane main.
    """
    try:
        state = read_state(lane)
    except StateError:
        return
    if state is None or Path(state.tree).resolve() == checkout.tree.resolve():
        return
    raise RigError(
        f"lane {lane.name} of {lane.repo} belongs to {state.tree}, "
        f"not to this checkout {checkout.tree}",
        f"to act on that run: rig {command} --lane {lane.name}. "
        f"To start a separate run here: rig up --lane NAME, then pass --lane NAME to each command",
    )


def require_up(ctx: Ctx) -> RunState:
    lane = ctx.paths
    state, rig_up = read_state(lane), for_lane("rig up", lane.name)
    if state is None:
        names = [
            other.name
            for other, s in readable_lane_states(lane.repo)
            if other != lane and is_live(other, s)
        ]
        if not names:
            raise RigError(f"no run of {lane.repo} is up", rig_up)
        raise RigError(
            f"no run of {lane.repo} is up in lane {lane.name} (up lanes: {', '.join(names)})",
            f"{rig_up}, or " + ", or ".join(f"pass --lane {name}" for name in names),
        )
    if state.phase is not Phase.UP:
        raise RigError(
            f"the run of {lane.repo} is {state.phase.value}, not UP",
            f"{for_lane('rig cleanup', lane.name)}, then {rig_up}",
        )
    return state


def lane_slot(ctx: Ctx) -> int:
    current = read_state(ctx.paths)
    slot = current.slot if current else stateless_slot(ctx.paths)
    return require_up(ctx).slot if slot is None else slot


def failed_start(state: RunState) -> RigError:
    f = state.failure or Failure(None, None, "no cause recorded", None)
    where = f"step {f.step}" if f.step else "startup"
    code = f" (exit {f.exit_code})" if f.exit_code is not None else ""
    log = f"\nlog: {f.log}" if f.log else ""
    return RigError(
        f"the run of {state.repo} FAILED at {where}{code}:\n{f.error}{log}",
        f"fix the cause, then {for_lane('rig up', state.lane)} (it recovers the failed run)",
    )
