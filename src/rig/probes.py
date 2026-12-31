from __future__ import annotations

import http.client
import shlex
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from rig.config import expand
from rig.context import app_env, compose_argv, compose_env
from rig.domain.app import AppShape, CmdProbe, Config, HostCmdProbe, LogProbe, Probe, UrlProbe
from rig.domain.run import RunState
from rig.errors import RigError
from rig.process import port_owner, run_bounded, stop_reaping

PROBE_TIMEOUT = 5
HTTP_TIMEOUT = 30


def call_headers(cfg: Config, ctx: dict[str, str], timeout: float) -> dict[str, str]:
    if cfg.call_header_cmd is None:
        return {}
    argv = [expand(t, ctx) for t in cfg.call_header_cmd]
    r = run_bounded(argv, "call.header_cmd", timeout, f"run {shlex.join(argv)} and fix it")
    if r.returncode != 0:
        raise RigError(
            f"call.header_cmd exited {r.returncode}: {r.stderr.strip()}",
            f"run {shlex.join(argv)} and fix it",
        )
    return header_lines(r.stdout.splitlines())


def header_dict(pairs: list[tuple[str, str]]) -> dict[str, str]:
    latest = {name.lower(): (name, value) for name, value in pairs}
    return dict(latest.values())


def header_lines(lines: list[str]) -> dict[str, str]:
    pairs = (line.split(":", 1) for line in lines if ":" in line)
    return header_dict([(k.strip(), v.strip()) for k, v in pairs])


def url_body(
    probe: UrlProbe,
    subs: dict[str, str],
    cfg: Config,
    deadline: float | None,
    state: RunState,
    headers: dict[str, str],
) -> str:
    request = urllib.request.Request(expand(probe.url, subs), headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=PROBE_TIMEOUT) as response:
            body: bytes = response.read()
            return body.decode("utf-8", "replace")
    except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
        return f"<{e}>"


def cmd_body(
    probe: CmdProbe,
    subs: dict[str, str],
    cfg: Config,
    deadline: float | None,
    state: RunState,
    headers: dict[str, str],
) -> str:
    argv = [
        *compose_argv(cfg, f"probe {probe.name}", state.slot),
        *(expand(t, subs) for t in probe.cmd),
    ]
    # At least 1 s, so the last probe before the deadline still reports a real body.
    timeout = None if deadline is None else max(1.0, deadline - time.monotonic())
    try:
        return subprocess.run(
            argv,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=compose_env(state.ports),
        ).stdout
    except subprocess.TimeoutExpired:
        return f"<probe timed out after {timeout:.0f}s>"


def host_cmd_body(
    probe: HostCmdProbe,
    subs: dict[str, str],
    cfg: Config,
    deadline: float | None,
    state: RunState,
    headers: dict[str, str],
) -> str:
    argv = [expand(t, subs) for t in probe.cmd]
    timeout = None if deadline is None else max(1.0, deadline - time.monotonic())
    try:
        proc = subprocess.Popen(
            argv,
            cwd=subs["tree"],
            env=app_env(cfg, cfg.modes[state.mode], subs),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            errors="replace",
            start_new_session=True,
        )
    except OSError as e:
        return f"<{e}>"
    try:
        return proc.communicate(timeout=timeout)[0]
    except subprocess.TimeoutExpired:
        stop_reaping(proc)
        return f"<probe timed out after {timeout:.0f}s>"


def log_body(
    probe: LogProbe,
    subs: dict[str, str],
    cfg: Config,
    deadline: float | None,
    state: RunState,
    headers: dict[str, str],
) -> str:
    path = Path(subs["run"]) / probe.log
    return (
        path.read_text(encoding="utf-8", errors="replace")
        if path.is_file()
        else f"<no file {path}>"
    )


Body = Callable[[Any, dict[str, str], Config, float | None, RunState, dict[str, str]], str]
BODIES: dict[type[Probe], Body] = {
    UrlProbe: url_body,
    CmdProbe: cmd_body,
    HostCmdProbe: host_cmd_body,
    LogProbe: log_body,
}


def probe_body(
    probe: Probe,
    subs: dict[str, str],
    cfg: Config,
    deadline: float | None,
    state: RunState,
    headers: dict[str, str],
) -> str:
    return BODIES[type(probe)](probe, subs, cfg, deadline, state, headers)


def failing_probes(
    cfg: Config,
    state: RunState,
    probes: tuple[Probe, ...],
    ctx: dict[str, str],
    headers: dict[str, str],
    deadline: float | None = None,
) -> dict[str, str]:
    bodies = {p.name: probe_body(p, ctx, cfg, deadline, state, headers) for p in probes}
    return {p.name: bodies[p.name][:200] for p in probes if p.contains not in bodies[p.name]}


def not_ready(
    cfg: Config, state: RunState, ctx: dict[str, str], headers: dict[str, str], deadline: float
) -> dict[str, str]:
    failing = failing_probes(cfg, state, cfg.ready, ctx, headers, deadline)
    if state.shape is AppShape.SERVER and port_owner(port := state.ports["app"]) is None:
        failing[f"port {port}"] = "nothing listens"
    return failing
