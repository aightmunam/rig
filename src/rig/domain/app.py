"""What a rig.toml describes: the app, its steps, modes and probes."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path

MAX_RUNS_DEFAULT = 4


@dataclass(frozen=True)
class Step:
    name: str
    cmd: tuple[str, ...]
    cwd: str = "{run}"


class AppShape(Enum):
    SERVER = "server"
    WORKER = "worker"
    TOOL = "tool"


def app_shape(app: Step | None, ports: dict[str, int]) -> AppShape:
    if app is None:
        return AppShape.TOOL
    return AppShape.SERVER if "app" in ports else AppShape.WORKER


@dataclass(frozen=True)
class Deps:
    check: Step
    sync: Step


@dataclass(frozen=True)
class Mode:
    name: str
    env: dict[str, str | None]
    app: Step | None


@dataclass(frozen=True)
class Config:
    repo: str
    skill_dir: Path
    venv: str | None
    ports: dict[str, int]
    base_url: str | None
    compose_project: str | None
    compose_file: str | None
    compose_services: tuple[str, ...]
    env: dict[str, str]
    setup: tuple[Step, ...]
    app: Step | None
    ready: tuple[Probe, ...]
    ready_timeout: int
    doctor: tuple[Probe, ...]
    modes: dict[str, Mode]
    default_mode: str
    openapi: str
    db: Step | None
    publish: Step | None
    queues: Step | None
    settle_queues: tuple[str, ...]
    settle_timeout: int
    call_header_cmd: tuple[str, ...] | None
    deps: Deps | None = None
    max_runs: int = MAX_RUNS_DEFAULT


@dataclass(frozen=True)
class UrlProbe:
    name: str
    url: str
    contains: str

    def templates(self) -> list[tuple[str, str]]:
        return [("url", self.url)]

    def problems(self, cfg: Config) -> list[str]:
        return []


@dataclass(frozen=True)
class CmdProbe:
    name: str
    cmd: tuple[str, ...]
    contains: str

    def templates(self) -> list[tuple[str, str]]:
        return [(f"cmd[{i}]", t) for i, t in enumerate(self.cmd)]

    def problems(self, cfg: Config) -> list[str]:
        if cfg.compose_project is None:
            return [f"probe {self.name} has a cmd, which needs compose, and rig.toml has none"]
        return []


@dataclass(frozen=True)
class HostCmdProbe:
    name: str
    cmd: tuple[str, ...]
    contains: str

    def templates(self) -> list[tuple[str, str]]:
        return [(f"host_cmd[{i}]", t) for i, t in enumerate(self.cmd)]

    def problems(self, cfg: Config) -> list[str]:
        return []


@dataclass(frozen=True)
class LogProbe:
    name: str
    log: str
    contains: str

    def templates(self) -> list[tuple[str, str]]:
        return []

    def problems(self, cfg: Config) -> list[str]:
        return []


Probe = UrlProbe | CmdProbe | HostCmdProbe | LogProbe
