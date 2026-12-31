"""How lanes share the ports and the compose project of one repo."""

from __future__ import annotations

from dataclasses import dataclass

from rig.domain.app import Config
from rig.errors import RigError

SLOT_STRIDE = 1000


def slot_ports(cfg: Config, slot: int) -> dict[str, int]:
    return {k: v + slot * SLOT_STRIDE for k, v in cfg.ports.items()}


def slot_project(cfg: Config, slot: int) -> str | None:
    if not cfg.compose_project:
        return None
    return cfg.compose_project if slot == 0 else f"{cfg.compose_project}-{slot}"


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


def max_runs_reached(cfg: Config, leases: list[Lease]) -> RigError:
    names = ", ".join(sorted(lease.lane for lease in leases if lease.live))
    return RigError(
        f"max_runs {cfg.max_runs} reached for {cfg.repo} (up lanes: {names})",
        "rig cleanup --lane <name>, or raise max_runs in rig.toml",
    )
