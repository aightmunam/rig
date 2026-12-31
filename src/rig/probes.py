import http.client
import shlex
import subprocess
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import IO, Any

from rig.config import expand
from rig.context import app_env, compose_argv, compose_env, pick_mode
from rig.domain.app import CmdProbe, Config, HostCmdProbe, LogProbe, Probe, UrlProbe
from rig.domain.run import RunState, ServerRun
from rig.errors import RigError
from rig.process import port_owner, run_bounded, stop_reaping
from rig.validate import LOCAL_HOSTS

PROBE_TIMEOUT = 5
HTTP_TIMEOUT = 30


class NoBody(Exception):
    """The probe got no body to test for contains."""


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


class LocalRedirect(urllib.request.HTTPRedirectHandler):
    """Follow only a redirect to this computer, because the request can hold a secret header."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        if urllib.parse.urlsplit(newurl).hostname not in LOCAL_HOSTS:
            raise RigError(
                f"{req.get_method()} {req.full_url} redirects to {newurl}, which is not local",
                "make the app redirect to 127.0.0.1 or localhost",
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


OPENER = urllib.request.build_opener(LocalRedirect)


def url_body(
    probe: UrlProbe,
    subs: dict[str, str],
    cfg: Config,
    deadline: float,
    state: RunState,
    headers: dict[str, str],
) -> str:
    try:
        request = urllib.request.Request(expand(probe.url, subs), headers=headers)
        with OPENER.open(request, timeout=PROBE_TIMEOUT) as response:
            body: bytes = response.read()
            return body.decode("utf-8", "replace")
    except (OSError, http.client.HTTPException, ValueError, RigError) as e:
        raise NoBody(str(e)) from e


def cmd_body(
    probe: CmdProbe,
    subs: dict[str, str],
    cfg: Config,
    deadline: float,
    state: RunState,
    headers: dict[str, str],
) -> str:
    argv = [
        *compose_argv(cfg, f"probe {probe.name}", state.slot),
        *(expand(t, subs) for t in probe.cmd),
    ]
    # At least 1 s, so the last probe before the deadline still reports a real body.
    timeout = max(1.0, deadline - time.monotonic())
    try:
        r = subprocess.run(
            argv,
            check=False,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            env=compose_env(state.ports),
        )
    except subprocess.TimeoutExpired as e:
        raise NoBody(f"probe timed out after {timeout:.0f}s") from e
    if r.returncode != 0 and probe.contains not in r.stdout:
        raise NoBody(f"exited {r.returncode}: {(r.stdout + r.stderr).strip()}")
    return r.stdout


def host_cmd_body(
    probe: HostCmdProbe,
    subs: dict[str, str],
    cfg: Config,
    deadline: float,
    state: RunState,
    headers: dict[str, str],
) -> str:
    argv = [expand(t, subs) for t in probe.cmd]
    timeout = max(1.0, deadline - time.monotonic())
    try:
        proc = subprocess.Popen(
            argv,
            cwd=subs["tree"],
            env=app_env(cfg, pick_mode(cfg, state.mode), subs),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            errors="replace",
            start_new_session=True,
        )
    except OSError as e:
        raise NoBody(str(e)) from e
    try:
        return proc.communicate(timeout=timeout)[0]
    except subprocess.TimeoutExpired as e:
        stop_reaping(proc)
        raise NoBody(f"probe timed out after {timeout:.0f}s") from e


def log_body(
    probe: LogProbe,
    subs: dict[str, str],
    cfg: Config,
    deadline: float,
    state: RunState,
    headers: dict[str, str],
) -> str:
    path = Path(subs["run"]) / probe.log
    if not path.is_file():
        raise NoBody(f"no file {path}")
    return path.read_text(encoding="utf-8", errors="replace")


Body = Callable[[Any, dict[str, str], Config, float, RunState, dict[str, str]], str]
BODIES: dict[type[Probe], Body] = {
    UrlProbe: url_body,
    CmdProbe: cmd_body,
    HostCmdProbe: host_cmd_body,
    LogProbe: log_body,
}


def failing_probes(
    cfg: Config,
    state: RunState,
    probes: tuple[Probe, ...],
    ctx: dict[str, str],
    headers: dict[str, str],
    deadline: float,
) -> dict[str, str]:
    failing = {}
    for p in probes:
        try:
            body = BODIES[type(p)](p, ctx, cfg, deadline, state, headers)
        except NoBody as e:
            failing[p.name] = f"<{e}>"[:200]
            continue
        if p.contains not in body:
            failing[p.name] = body[:200]
    return failing


def not_ready(
    cfg: Config, state: RunState, ctx: dict[str, str], headers: dict[str, str], deadline: float
) -> dict[str, str]:
    failing = failing_probes(cfg, state, cfg.ready, ctx, headers, deadline)
    if isinstance(state, ServerRun) and port_owner(state.app_port) is None:
        failing[f"port {state.app_port}"] = "nothing listens"
    return failing
