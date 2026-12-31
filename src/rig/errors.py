from __future__ import annotations

from pathlib import Path


class RigError(Exception):
    def __init__(self, msg: str, fix: str):
        super().__init__(msg)
        self.msg = msg
        self.fix = fix


class ConfigError(RigError):
    pass


class StartFailed(RigError):
    def __init__(
        self, msg: str, fix: str, step: str, exit_code: int | None = None, log: Path | None = None
    ):
        super().__init__(msg, fix)
        self.step = step
        self.exit_code = exit_code
        self.log = log


class StateError(RigError):
    pass
