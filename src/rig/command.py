import argparse
import importlib
from collections.abc import Callable
from enum import Enum
from typing import TYPE_CHECKING, Any, NamedTuple

from rig.domain.lane import MAIN_LANE

if TYPE_CHECKING:
    from rig.checkout import Checkout
    from rig.domain.app import Config
    from rig.domain.run import RunState
    from rig.errors import RigError
    from rig.lanes import Lane


class Result(NamedTuple):
    code: int
    data: dict[str, Any] | list[Any]
    text: str


def emit(result: Result, as_json: bool) -> int:
    import json

    print(json.dumps(result.data) if as_json else result.text)
    return result.code


class Group(Enum):
    HEALTH = "Health and cleanup"
    INSPECT = "Inspection"
    INTERACT = "Interaction"
    STREAM = "Streaming"


class Ctx(NamedTuple):
    checkout: Checkout
    config: Config
    args: argparse.Namespace
    lane: str = MAIN_LANE

    @property
    def paths(self) -> Lane:
        from rig.lanes import Lane

        return Lane(self.config.repo, self.lane)


def no_args(parser: argparse.ArgumentParser) -> None:
    pass


class Command(NamedTuple):
    name: str
    group: Group
    help: str
    example: str
    destructive: bool
    run: str
    add_args: Callable[[argparse.ArgumentParser], None] = no_args
    owner_check: bool = True


def load(target: str) -> Callable[[Ctx], Result]:
    module, _, name = target.partition(":")
    command: Callable[[Ctx], Result] = getattr(importlib.import_module(module), name)
    return command


def check_owner(checkout: Checkout, lane: Lane, command: str) -> None:
    """Refuse to act on a run that another checkout started.

    An example is a second clone of the repo that also uses lane main.
    """
    from pathlib import Path

    from rig.errors import RigError
    from rig.lanes import readable_state

    state = readable_state(lane)
    if state is None or Path(state.tree).resolve() == checkout.tree.resolve():
        return
    raise RigError(
        f"lane {lane.name} of {lane.repo} belongs to {state.tree}, "
        f"not to this checkout {checkout.tree}",
        f"to act on that run: rig {command} --lane {lane.name}. "
        f"To start a separate run here: rig up --lane NAME, then pass --lane NAME to each command",
    )


def require_run(ctx: Ctx) -> RunState:
    from rig.domain.run import for_lane
    from rig.errors import RigError
    from rig.lanes import is_live, read_state, readable_lane_states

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
    return state


def require_up(ctx: Ctx) -> RunState:
    from rig.domain.run import Phase, for_lane
    from rig.errors import RigError

    state = require_run(ctx)
    if state.phase is not Phase.UP:
        lane = ctx.paths
        rig_up = for_lane("rig up", lane.name)
        raise RigError(
            f"the run of {lane.repo} is {state.phase.value}, not UP",
            f"{for_lane('rig cleanup', lane.name)}, then {rig_up}",
        )
    return state


def lane_slot(ctx: Ctx) -> int:
    from rig.lanes import read_state, stateless_slot

    current = read_state(ctx.paths)
    slot = current.slot if current else stateless_slot(ctx.paths)
    return require_up(ctx).slot if slot is None else slot


def failed_start(state: RunState) -> RigError:
    from rig.domain.run import Failure, for_lane
    from rig.errors import RigError

    f = state.failure or Failure(None, None, "no cause recorded", None)
    where = f"step {f.step}" if f.step else "startup"
    code = f" (exit {f.exit_code})" if f.exit_code is not None else ""
    log = f"\nlog: {f.log}" if f.log else ""
    return RigError(
        f"the run of {state.repo} FAILED at {where}{code}:\n{f.error}{log}",
        f"fix the cause, then {for_lane('rig up', state.lane)} (it recovers the failed run)",
    )
