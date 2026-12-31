from __future__ import annotations

import argparse
import http.client
import json
import re
import shlex
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import IO

from rig.checkout import run_name
from rig.command import Ctx, Result, lane_slot, require_up
from rig.config import expand, expand_known
from rig.context import app_env, compose_argv, compose_env, pick_mode, placeholders, run_ctx
from rig.domain.app import Config
from rig.domain.run import RunState
from rig.domain.slots import slot_ports
from rig.errors import RigError
from rig.lanes import read_state
from rig.probes import HTTP_TIMEOUT, call_headers, header_dict
from rig.process import exit_code, exit_text, run_checked, tail, wait_group
from rig.validate import LOCAL_HOSTS


def routes_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--grep", help="print only routes that contain this text")


def db_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("sql", help="the SQL, passed as the last argument of the db step")
    parser.add_argument(
        "--proof", type=run_name, help="append the SQL and its output to evidence/<run>/<proof>.txt"
    )


def url_path(path: str) -> str:
    if not path.startswith("/"):
        raise argparse.ArgumentTypeError(
            f"{path!r} must start with /, it is appended to the base URL"
        )
    return path


def header_arg(value: str) -> tuple[str, str]:
    name, colon, content = value.partition(":")
    if not colon or not name.strip():
        raise argparse.ArgumentTypeError("a header must have the shape 'Name: value'")
    return name.strip(), content.strip()


def call_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "proof", type=run_name, help="append the exchange to evidence/<run>/<proof>.txt"
    )
    parser.add_argument("method", help="the HTTP method, for example GET")
    parser.add_argument(
        "path", type=url_path, help="the path after the base URL, for example /items"
    )
    parser.add_argument("body", nargs="?", help="the request body, sent as application/json")
    parser.add_argument(
        "-H",
        "--header",
        type=header_arg,
        action="append",
        default=[],
        help="an extra 'Name: value' header",
    )


RUN_TIMEOUT = 600


def run_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "proof",
        type=run_name,
        help="append the command and its output to evidence/<run>/<proof>.txt",
    )
    parser.add_argument(
        "--cwd", default="{tree}", help="the working dir; placeholders expand (default: {tree})"
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=RUN_TIMEOUT,
        help=f"stop the command after this many seconds (default: {RUN_TIMEOUT})",
    )
    parser.add_argument("argv", nargs="+", help="the command, after --")


def lane_ctx(ctx: Ctx) -> dict[str, str]:
    """The placeholder values of the run of this lane, or the defaults when it has no run."""
    state = read_state(ctx.paths)
    if state is not None:
        return run_ctx(ctx.config, state)
    return placeholders(ctx.config, ctx.checkout, ctx.paths, slot=lane_slot(ctx))


def run(ctx: Ctx) -> Result:
    cfg, args = ctx.config, ctx.args
    if not args.timeout > 0:
        raise RigError(
            "run --timeout must be more than 0",
            f"rig run --timeout {RUN_TIMEOUT} <proof> -- <command>",
        )
    if args.dry_run:
        tctx = lane_ctx(ctx)
        argv = [expand_known(t, tctx) for t in args.argv]
        command = f"cd {shlex.quote(expand(args.cwd, tctx))} && {shlex.join(argv)}"
        return Result(0, {"commands": [command]}, command)
    state = require_up(ctx)
    tctx = run_ctx(cfg, state)
    argv = [expand_known(t, tctx) for t in args.argv]
    cwd = expand(args.cwd, tctx)
    try:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=app_env(cfg, pick_mode(cfg, state.mode), tctx),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            start_new_session=True,
        )
    except OSError as e:
        raise RigError(
            f"run: {argv[0]} could not start: {e.strerror}: {e.filename}",
            "check the command path and --cwd, "
            "or rig run --dry-run <proof> -- <command> to see the command",
        ) from e
    output, timed_out = wait_group(proc, args.timeout)
    record = f"--- run: {shlex.join(argv)} (cwd {cwd})\n{output}"
    if not record.endswith("\n"):
        record += "\n"
    if timed_out:
        append_proof(state, args.proof, f"{record}TIMEOUT after {args.timeout:g} s\n")
        raise RigError(
            f"run timed out after {args.timeout:g} s",
            "raise --timeout, or rig run --dry-run <proof> -- <command> to see the command",
        )
    code = exit_code(proc.returncode)
    append_proof(state, args.proof, f"{record}EXIT: {code}\n")
    return Result(code, {"exit_code": code, "output": output}, output.rstrip("\n"))


def append_proof(state: RunState, name: str, text: str) -> None:
    path = Path(state.evidence) / f"{name}.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(text if text.endswith("\n") else text + "\n")


def db(ctx: Ctx) -> Result:
    cfg, sql, proof = ctx.config, ctx.args.sql, ctx.args.proof
    if cfg.db is None:
        raise RigError(
            "rig.toml has no db step",
            "add db = { name, cmd } to rig.toml; cmd is the args after compose",
        )
    slot = lane_slot(ctx)
    tctx = lane_ctx(ctx)
    argv = [*compose_argv(cfg, "db", slot), *(expand(t, tctx) for t in cfg.db.cmd), sql]
    if ctx.args.dry_run:
        return Result(0, {"commands": [shlex.join(argv)]}, shlex.join(argv))
    state = require_up(ctx) if proof else None
    try:
        r = subprocess.run(
            argv,
            check=False,
            capture_output=True,
            text=True,
            errors="replace",
            cwd=expand(cfg.db.cwd, tctx),
            env=compose_env(slot_ports(cfg, slot)),
        )
    except OSError as e:
        raise RigError(
            f"db step {cfg.db.name} could not start: {e}",
            f"check db.cwd in rig.toml and the executable {argv[0]}, "
            "and start the scratch services with rig up",
        ) from e
    if state is not None:
        append_proof(state, proof, f"--- sql: {sql}\n{r.stdout}{r.stderr}")
    if r.returncode != 0:
        raise RigError(
            exit_text(f"db step {cfg.db.name}", r),
            "fix the SQL, or start the scratch services with rig up",
        )
    return Result(0, {"output": r.stdout}, r.stdout.rstrip("\n"))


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


def send(request: urllib.request.Request) -> tuple[int, list[tuple[str, str]], bytes]:
    try:
        try:
            response = OPENER.open(request, timeout=HTTP_TIMEOUT)
        except urllib.error.HTTPError as e:
            response = e
        with response:
            return response.status, list(response.headers.items()), response.read()
    except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
        raise RigError(
            f"{request.get_method()} {request.full_url} failed: {e}",
            "check the app with rig doctor",
        ) from e
    except ValueError as e:
        raise RigError(
            f"{request.get_method()} {request.full_url} is not a valid request: {e}",
            "percent-encode the path, and use only Latin-1 text with no newline in a header",
        ) from e


def parsed(body: str) -> object:
    try:
        return json.loads(body)
    except ValueError:
        return body


SECRET_HEADER = re.compile(r"auth|token|key|secret|cookie", re.IGNORECASE)


def mask_headers(pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    return [(k, "<masked>" if SECRET_HEADER.search(k) else v) for k, v in pairs]


def header_block(headers: list[tuple[str, str]]) -> str:
    return "".join(f"{k}: {v}\n" for k, v in headers)


def joined_headers(pairs: list[tuple[str, str]]) -> dict[str, str]:
    """One value for each name. HTTP lets a client join the values of a repeated header."""
    joined: dict[str, str] = {}
    for name, value in pairs:
        joined[name] = f"{joined[name]}, {value}" if name in joined else value
    return joined


def no_base(cfg: Config) -> RigError:
    return RigError(
        f"the run of {cfg.repo} has no base URL",
        "add app = <port> to [ports] in rig.toml, "
        "and base_url if the app does not serve http://127.0.0.1:{port.app}",
    )


def call(ctx: Ctx) -> Result:
    cfg, args = ctx.config, ctx.args
    state = require_up(ctx)
    if state.base is None:
        raise no_base(cfg)
    if args.dry_run:
        command = f"{args.method.upper()} {state.base}{args.path}"
        return Result(0, {"commands": [command]}, command)
    json_type = {"Content-Type": "application/json"} if args.body is not None else {}
    headers = header_dict(
        [
            *json_type.items(),
            *call_headers(cfg, run_ctx(cfg, state), HTTP_TIMEOUT).items(),
            *args.header,
        ]
    )
    data = args.body.encode() if args.body is not None else None
    request = urllib.request.Request(
        state.base + args.path, data=data, headers=headers, method=args.method.upper()
    )
    status, response_headers, raw = send(request)
    body = raw.decode("utf-8", "replace")
    masked = mask_headers(response_headers)
    append_proof(
        state,
        args.proof,
        f"--- {request.method} {args.path}\nREQUEST HEADERS:\n"
        f"{header_block(mask_headers(list(headers.items())))}"
        f"REQUEST BODY:\n{args.body or ''}\nSTATUS: {status}\n"
        f"RESPONSE HEADERS:\n{header_block(masked)}RESPONSE BODY:\n{body}",
    )
    return Result(
        0, {"status": status, "headers": joined_headers(masked), "body": parsed(body)}, body
    )


OPENAPI_METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}


def routes(ctx: Ctx) -> Result:
    cfg = ctx.config
    tctx = lane_ctx(ctx)
    if "base" not in tctx:
        raise no_base(cfg)
    url = tctx["base"] + expand(cfg.openapi, tctx)
    status, _, body = send(
        urllib.request.Request(url, headers=call_headers(cfg, tctx, HTTP_TIMEOUT))
    )
    try:
        paths = json.loads(body)["paths"] if status == 200 else None
    except ValueError, KeyError, TypeError:
        paths = None
    if not isinstance(paths, dict) or any(not isinstance(item, dict) for item in paths.values()):
        raise RigError(
            f"{url} answered {status} with invalid OpenAPI paths",
            "check openapi in rig.toml, and that the app is up",
        )
    lines = [
        f"{m.upper()} {path}" for path, item in paths.items() for m in item if m in OPENAPI_METHODS
    ]
    if ctx.args.grep:
        lines = [line for line in lines if ctx.args.grep in line]
    return Result(0, lines, "\n".join(lines))


def logs_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--lines", type=int, default=50, help="number of tail lines (default: 50)")
    parser.add_argument("--grep", help="print only tail lines that contain this text")


def wait_settle_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--timeout", type=float, help="seconds to wait (default: settle_timeout in rig.toml)"
    )


def publish_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("file", help="the message payload file")
    parser.add_argument("--proof", type=run_name, help="append the payload to the proof file")


def publish(ctx: Ctx) -> Result:
    cfg, args = ctx.config, ctx.args
    if cfg.publish is None:
        raise RigError(
            "publish: rig.toml has no publish step", "add publish = { name, cmd } to rig.toml"
        )
    state = require_up(ctx)
    tctx = run_ctx(cfg, state)
    payload = Path(args.file).expanduser().resolve()
    argv = [*(expand(t, tctx) for t in cfg.publish.cmd), str(payload)]
    command = f"cd {shlex.quote(expand(cfg.publish.cwd, tctx))} && {shlex.join(argv)}"
    if args.dry_run:
        return Result(0, {"commands": [command]}, command)
    try:
        body = payload.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as e:
        raise RigError(
            f"publish cannot read {payload}: {e}", "use a readable UTF-8 payload file"
        ) from e
    try:
        r = subprocess.run(
            argv,
            check=False,
            cwd=expand(cfg.publish.cwd, tctx),
            env=app_env(cfg, pick_mode(cfg, state.mode), tctx),
            capture_output=True,
            text=True,
            errors="replace",
        )
    except OSError as e:
        raise RigError(
            f"publish step {cfg.publish.name} could not start: {e}",
            "fix publish.cmd or publish.cwd in rig.toml",
        ) from e
    if args.proof:
        append_proof(state, args.proof, f"--- publish: {payload}\n{body}\n{r.stdout}{r.stderr}")
    if r.returncode != 0:
        raise RigError(
            exit_text(f"publish step {cfg.publish.name}", r),
            "check publish in rig.toml and the scratch broker with rig doctor",
        )
    return Result(0, {"output": r.stdout}, r.stdout.rstrip("\n"))


@dataclass(frozen=True)
class QueueRow:
    name: str
    ready: int
    unacked: int
    consumers: int


def parse_queues(text: str) -> list[QueueRow]:
    rows = []
    for line in text.splitlines():
        if not line.strip() or line == "name\tmessages_ready\tmessages_unacknowledged\tconsumers":
            continue
        try:
            name, ready, unacked, consumers = line.split("\t")
            rows.append(QueueRow(name, int(ready), int(unacked), int(consumers)))
        except ValueError as e:
            raise RigError(
                f"queues output has an invalid row: {line!r}",
                "check queues.cmd returns name, messages_ready, messages_unacknowledged, "
                "consumers as tab-separated fields",
            ) from e
    return rows


def read_queues(ctx: Ctx, deadline: float | None = None) -> list[QueueRow]:
    cfg = ctx.config
    if cfg.queues is None:
        raise RigError(
            "rig.toml has no queues step",
            "add queues = { name, cmd } to rig.toml; cmd is the args after compose",
        )
    state = require_up(ctx)
    tctx = run_ctx(cfg, state, deadline=deadline)
    argv = [*compose_argv(cfg, "queues", state.slot), *(expand(t, tctx) for t in cfg.queues.cmd)]
    timeout = None if deadline is None else deadline - time.monotonic()
    if timeout is not None and timeout <= 0:
        raise subprocess.TimeoutExpired(argv, timeout)
    try:
        r = run_checked(
            argv,
            f"queues step {cfg.queues.name}",
            "check queues in rig.toml and start the scratch services with rig up",
            cwd=expand(cfg.queues.cwd, tctx),
            env=compose_env(state.ports),
            timeout=timeout,
        )
    except OSError as e:
        raise RigError(
            f"queues step {cfg.queues.name} could not start: {e}",
            "fix queues.cmd or queues.cwd in rig.toml and check docker is installed",
        ) from e
    return parse_queues(r.stdout)


def queues(ctx: Ctx) -> Result:
    rows = read_queues(ctx)
    text = "\n".join(f"{q.name}\t{q.ready}\t{q.unacked}\t{q.consumers}" for q in rows)
    return Result(0, [asdict(q) for q in rows], text)


def wait_settle(ctx: Ctx) -> Result:
    cfg = ctx.config
    if not cfg.settle_queues:
        raise RigError(
            "rig.toml has no settle_queues, so rig watches no queue",
            'add settle_queues = ["<queue>"] to rig.toml',
        )
    timeout = cfg.settle_timeout if ctx.args.timeout is None else ctx.args.timeout
    if not 0 <= timeout < float("inf"):
        raise RigError(
            "wait-settle timeout must be finite and nonnegative", "use rig wait-settle --timeout 10"
        )
    deadline = time.monotonic() + timeout
    by_name = {}
    unsettled = list(cfg.settle_queues)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            rows = read_queues(ctx, deadline=deadline)
        except subprocess.TimeoutExpired as e:
            raise RigError(
                f"queues did not settle after {timeout}s: "
                f"{', '.join(cfg.settle_queues)} (queue poll timed out)",
                "rig logs --grep error",
            ) from e
        by_name = {q.name: q for q in rows}
        unsettled = [
            name
            for name in cfg.settle_queues
            if name not in by_name or by_name[name].ready != 0 or by_name[name].unacked != 0
        ]
        if time.monotonic() >= deadline:
            break
        if not unsettled:
            return Result(
                0,
                {"settled": True, "queues": [asdict(q) for q in rows]},
                "settled " + ", ".join(cfg.settle_queues),
            )
        time.sleep(min(0.5, max(0, deadline - time.monotonic())))
    details = ", ".join(
        f"{name} (ready={by_name[name].ready}, unacked={by_name[name].unacked})"
        if name in by_name
        else f"{name} (missing)"
        for name in (unsettled or cfg.settle_queues)
    )
    raise RigError(f"queues did not settle after {timeout}s: {details}", "rig logs --grep error")


def logs(ctx: Ctx) -> Result:
    if ctx.args.lines < 0:
        raise RigError("logs --lines must be nonnegative", "use rig logs --lines 50")
    lane = ctx.paths
    if read_state(lane) is None:
        require_up(ctx)
    lines = tail(lane.run_dir / "app.log", ctx.args.lines).splitlines() if ctx.args.lines else []
    if ctx.args.grep:
        lines = [line for line in lines if ctx.args.grep in line]
    text = "\n".join(lines)
    return Result(0, {"output": text}, text)
