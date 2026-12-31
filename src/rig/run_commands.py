import argparse
import contextlib
import fcntl
import os
import shlex
import subprocess
import sys
import time
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from rig.checkout import Checkout, run_name
from rig.command import Ctx, Result, failed_start, require_up
from rig.config import cache_root, expand
from rig.context import (
    app_env,
    compose_argv,
    compose_env,
    compose_path,
    pick_mode,
    placeholders,
    run_ctx,
)
from rig.domain.app import Config, Mode, Step, app_shape
from rig.domain.run import (
    RUN_TYPES,
    AppRun,
    Failure,
    Phase,
    RunState,
    ServerRun,
    ToolRun,
    WorkerRun,
    for_lane,
    move,
    phase_name,
)
from rig.domain.slots import Lease, lease_slot, max_runs_reached, slot_ports, slot_project
from rig.errors import RigError, StartFailed
from rig.lanes import (
    Lane,
    already_up,
    compose_mark,
    hold_lane,
    holds_app,
    is_live,
    lane_states,
    read_state,
    readable_lane_states,
    readable_state,
    start_lease,
    stateless_slot,
    write_state,
)
from rig.probes import HTTP_TIMEOUT, PROBE_TIMEOUT, call_headers, failing_probes, not_ready
from rig.process import (
    APP_LOG_TAIL_LINES,
    APP_PID,
    LOG_TAIL_LINES,
    alive,
    exit_text,
    owns_port,
    port_owner,
    record_process,
    run_bounded,
    run_step,
    spawn,
    tail,
)
from rig.teardown import COMPOSE_TIMEOUT, evidence_kept, recover, tear_down, teardown_plan
from rig.validate import check_config, deps_problems, invalid


def check(ctx: Ctx) -> Result:
    problems, deps = check_config(ctx.config, ctx.checkout, ctx.paths), ctx.config.deps
    if (
        not problems
        and deps
        and (problems := deps_problems(ctx.config, deps.check, ctx.checkout, ctx.paths))
        and not ctx.args.json
    ):
        sync = shlex.join(deps.sync.cmd)
        rig_up = for_lane("rig up", ctx.lane)
        raise RigError(
            f"dependencies of {ctx.config.repo} are not ready:\n  " + "\n  ".join(problems),
            f"{rig_up} (it runs deps.sync: {sync}), or run {sync} yourself",
        )
    if problems and not ctx.args.json:
        raise invalid(ctx.config, problems)
    data = {"repo": ctx.config.repo, "ok": not problems, "problems": problems}
    return Result(1 if problems else 0, data, f"ok {ctx.config.repo}")


def up_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--mode", help="the mode from rig.toml (default: default_mode)")
    parser.add_argument("--run", type=run_name, help="the evidence dir name (default: a timestamp)")


def up(ctx: Ctx) -> Result:
    cfg, checkout = ctx.config, ctx.checkout
    problems = check_config(cfg, checkout, ctx.paths, prepared=False)
    if problems:
        raise invalid(cfg, problems)
    mode = pick_mode(cfg, ctx.args.mode)
    run = ctx.args.run or datetime.now().strftime("%Y%m%dT%H%M%S")
    lane = ctx.paths
    evidence = lane.evidence_dir / run
    if ctx.args.dry_run:
        state = starting_state(
            cfg, checkout, lane, Lease(lane.name, 0, True, ""), mode.name, evidence, ""
        )
        lines = launch(cfg, checkout, lane, state, prepared=False).lines()
        return Result(0, {"commands": lines}, "\n".join(lines))

    root = cache_root() / cfg.repo
    root.mkdir(parents=True, exist_ok=True)
    with contextlib.ExitStack() as held:
        with (root / "up.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            held.enter_context(start_lease(lane, checkout.tree))
            state, base_ctx = claim(cfg, checkout, lane, mode, evidence)
        try:
            prepare_deps(cfg, base_ctx, lane.name)
            return start(cfg, lane, state, launch(cfg, checkout, lane, state), run)
        except (RigError, OSError) as e:
            record_failure(lane, e)
            raise


def down_leftover(cfg: Config, slot: int) -> None:
    project = slot_project(cfg, slot)
    if project is None:
        return
    compose, env = compose_argv(cfg, "up", slot), compose_env(slot_ports(cfg, slot))
    fix = "check docker and the compose project, then retry rig up"
    r = run_bounded([*compose, "ps", "-a", "-q"], "compose ps", COMPOSE_TIMEOUT, fix, env=env)
    if r.returncode != 0:
        raise RigError(exit_text("compose ps", r), fix)
    if r.stdout.strip():
        if not compose_mark(cfg.repo, project).is_file():
            raise RigError(
                f"compose project {project} has containers that rig did not start",
                "change compose.project in rig.toml, or stop them yourself: "
                f"{shlex.join(compose)} down",
            )
        fix = f"check docker, then run {shlex.join(compose)} down"
        r = run_bounded(
            [*compose, "down", "-v", "--remove-orphans"],
            "compose down",
            COMPOSE_TIMEOUT,
            fix,
            env=env,
        )
        if r.returncode != 0:
            raise RigError(exit_text("compose down", r), fix)


def claim(
    cfg: Config, checkout: Checkout, lane: Lane, mode: Mode, evidence: Path
) -> tuple[RunState, dict[str, str]]:
    recover_own_lane(cfg, checkout, lane)
    others = {other.name: (other, s) for other, s in lane_states(cfg.repo)}
    leases = [Lease(name, s.slot, True, s.started) for name, (_, s) in others.items()]
    leased = lease_slot(leases, cfg.max_runs)
    if leased is None:
        leases = [
            Lease(name, s.slot, is_live(other, s), s.started) for name, (other, s) in others.items()
        ]
        leased = lease_slot(leases, cfg.max_runs)
    if leased is None:
        raise max_runs_reached(cfg, leases)
    slot, dead = leased
    if dead is not None:
        reclaim(cfg, *others[dead.lane])
    down_leftover(cfg, slot)
    base_ctx = placeholders(
        cfg,
        checkout,
        lane,
        venv=cfg.deps is None,
        slot=slot,
        mode=mode.name,
        evidence=str(evidence),
    )
    require_free_ports(slot_ports(cfg, slot))
    move(None, Phase.STARTING)
    lease = Lease(lane.name, slot, True, datetime.now().isoformat(timespec="seconds"))
    state = starting_state(cfg, checkout, lane, lease, mode.name, evidence, base_ctx.get("base"))
    write_state(lane, state)
    return state, base_ctx


def recover_own_lane(cfg: Config, checkout: Checkout, lane: Lane) -> None:
    state = read_state(lane)
    if state is None:
        return
    if state.phase is not Phase.STARTING and is_live(lane, state):
        raise already_up(state, checkout.tree)
    recover(cfg, lane, state)


def require_free_ports(ports: dict[str, int]) -> None:
    for name, port in ports.items():
        owner = port_owner(port)
        if owner:
            raise RigError(
                f"port {port} is in use:\n{owner}",
                f"stop that process or change ports.{name} in rig.toml "
                "(a leftover rig run: rig cleanup)",
            )


def starting_state(
    cfg: Config,
    checkout: Checkout,
    lane: Lane,
    lease: Lease,
    mode: str,
    evidence: Path,
    base: str | None,
) -> RunState:
    shape = app_shape(cfg.modes[mode].app or cfg.app, cfg.ports)
    return RUN_TYPES[shape](
        phase=Phase.STARTING,
        repo=cfg.repo,
        tree=str(checkout.tree),
        branch=checkout.branch,
        head=checkout.head,
        mode=mode,
        ports=slot_ports(cfg, lease.slot),
        base=base,
        evidence=str(evidence),
        started=lease.started,
        rig_pid=os.getpid(),
        lane=lane.name,
        slot=lease.slot,
    )


ResolvedStep = tuple[Step, list[str], str]


@dataclass(frozen=True)
class LaunchPlan:
    subs: dict[str, str]
    env: dict[str, str]
    deps: list[ResolvedStep]
    compose_up: list[str] | None
    setup: list[ResolvedStep]
    app: ResolvedStep | None

    def lines(self) -> list[str]:
        def text(steps: Iterable[ResolvedStep]) -> list[str]:
            return [
                f"{s.name}: cd {shlex.quote(cwd)} && {shlex.join(argv)}" for s, argv, cwd in steps
            ]

        compose = [f"compose: {shlex.join(self.compose_up)}"] if self.compose_up else []
        app = [self.app] if self.app else []
        return [*text(self.deps), *compose, *text([*self.setup, *app])]


def launch(
    cfg: Config, checkout: Checkout, lane: Lane, state: RunState, prepared: bool = True
) -> LaunchPlan:
    mode = cfg.modes[state.mode]
    subs = placeholders(
        cfg,
        checkout,
        lane,
        venv=prepared or cfg.deps is None,
        slot=state.slot,
        mode=state.mode,
        evidence=state.evidence,
    )
    compose_up = (
        [
            *compose_argv(cfg, "up", state.slot),
            "up",
            "-d",
            "--wait",
            "--wait-timeout",
            str(cfg.ready_timeout),
            *cfg.compose_services,
        ]
        if cfg.compose_project
        else None
    )

    def resolved(s: Step) -> ResolvedStep:
        return s, [expand(t, subs) for t in s.cmd], expand(s.cwd, subs)

    app = mode.app or cfg.app
    return LaunchPlan(
        subs,
        app_env(cfg, mode, subs),
        [resolved(s) for s in ((cfg.deps.check, cfg.deps.sync) if cfg.deps else ())],
        compose_up,
        [resolved(s) for s in cfg.setup],
        resolved(app) if app else None,
    )


def run_dep(step: Step, ctx: dict[str, str]) -> tuple[int, Path, list[str], str]:
    argv, cwd = [expand(t, ctx) for t in step.cmd], expand(step.cwd, ctx)
    run_dir = Path(ctx["run"])
    log = run_dir / f"{step.name}.log"
    return run_step(step, argv, cwd, dict(os.environ), log), log, argv, cwd


def prepare_deps(cfg: Config, ctx: dict[str, str], lane: str) -> None:
    if cfg.deps is None:
        return
    code, log, check_argv, cwd = run_dep(cfg.deps.check, ctx)
    if code == 0:
        return
    rig_up = for_lane("rig up", lane)
    sync_argv = [expand(t, ctx) for t in cfg.deps.sync.cmd]
    print(
        f"dependencies: check exited {code}, syncing in {cwd}: {shlex.join(sync_argv)}",
        file=sys.stderr,
    )
    code, log, _, _ = run_dep(cfg.deps.sync, ctx)
    if code != 0:
        raise StartFailed(
            f"dependency sync in {cwd} exited {code}: {shlex.join(sync_argv)}\n"
            f"last lines of {log}:\n{tail(log, LOG_TAIL_LINES)}",
            f"fix the lock file or deps.sync in rig.toml, then {rig_up}",
            "deps.sync",
            code,
            log,
        )
    code, log, _, _ = run_dep(cfg.deps.check, ctx)
    if code != 0:
        raise StartFailed(
            f"dependencies in {cwd} still fail after sync: {shlex.join(check_argv)} exited {code}\n"
            f"last lines of {log}:\n{tail(log, LOG_TAIL_LINES)}",
            f"fix the dependency or deps.check in rig.toml, then {rig_up}",
            "deps.check",
            code,
            log,
        )
    print("dependencies: synced", file=sys.stderr)


def reclaim(cfg: Config, lane: Lane, state: RunState) -> None:
    print(f"reclaiming slot {state.slot} from dead lane {lane.name}", file=sys.stderr)
    recover(cfg, lane, state)


def record_failure(lane: Lane, e: RigError | OSError) -> None:
    state = read_state(lane)
    if state is None or state.phase is not Phase.STARTING:
        return
    step, code, log = (
        (e.step, e.exit_code, e.log) if isinstance(e, StartFailed) else (None, None, None)
    )
    failure = Failure(
        step, code, e.msg if isinstance(e, RigError) else str(e), str(log) if log else None
    )
    move(state, Phase.FAILED)
    write_state(lane, replace(state, phase=Phase.FAILED, failure=failure))


def start(cfg: Config, lane: Lane, state: RunState, plan: LaunchPlan, run: str) -> Result:
    if plan.compose_up:
        state = replace(
            state, compose_project=slot_project(cfg, state.slot), compose_file=compose_path(cfg)
        )
        start_compose(cfg, lane, plan.compose_up, state)
    run_dir = Path(plan.subs["run"])
    link_latest(Path(state.evidence), run)
    run_setup(plan, run_dir, state.lane)
    if plan.app is None or isinstance(state, ToolRun):
        wait_probes(cfg, state, plan)
    else:
        proc, state = spawn_app(plan, plan.app, lane, state)
        wait_ready(cfg, state, proc, plan, plan.app[0])
    state = mark_up(lane, state)
    data = {"pid": state.pid, "base": state.base, "mode": state.mode, "evidence": state.evidence}
    return Result(0, data, "ready " + fields_text(data, data))


def fields_text(data: Mapping[str, object], keys: Iterable[str]) -> str:
    return " ".join(f"{k}={data[k]}" for k in keys if data[k] is not None)


def start_compose(cfg: Config, lane: Lane, argv: list[str], state: RunState) -> None:
    rig_up = for_lane("rig up", state.lane)
    if state.compose_project:
        mark = compose_mark(state.repo, state.compose_project)
        mark.parent.mkdir(parents=True, exist_ok=True)
        mark.touch()
    write_state(lane, state)
    r = run_bounded(
        argv,
        "compose up",
        # Docker itself stops the wait after ready_timeout.
        COMPOSE_TIMEOUT + cfg.ready_timeout,
        f"check docker and the compose services, then {rig_up}",
        env=compose_env(state.ports),
    )
    if r.returncode != 0:
        raise StartFailed(
            exit_text("compose up", r), f"fix it, then {rig_up}", "compose", r.returncode
        )


def link_latest(evidence: Path, run: str) -> None:
    evidence.mkdir(parents=True, exist_ok=True)
    latest = evidence.parent / "latest"
    latest_tmp = evidence.parent / "latest.tmp"
    latest_tmp.unlink(missing_ok=True)
    latest_tmp.symlink_to(run)
    os.replace(latest_tmp, latest)


def run_setup(plan: LaunchPlan, run_dir: Path, lane: str) -> None:
    for step, argv, cwd in plan.setup:
        log = run_dir / f"{step.name}.log"
        code = run_step(step, argv, cwd, plan.env, log)
        if code != 0:
            raise StartFailed(
                f"setup step {step.name} exited {code}, last lines of {log}:\n"
                f"{tail(log, LOG_TAIL_LINES)}",
                f"fix the step, then {for_lane('rig up', lane)}",
                step.name,
                code,
                log,
            )


def spawn_app(
    plan: LaunchPlan, resolved: ResolvedStep, lane: Lane, state: AppRun
) -> tuple[subprocess.Popen[bytes], AppRun]:
    app, argv, cwd = resolved
    run_dir = Path(plan.subs["run"])
    with (run_dir / "app.log").open("w") as out:
        proc = spawn(app, argv, cwd, plan.env, out)
    record_process(run_dir / APP_PID, proc.pid, app.name)
    state = replace(state, pid=proc.pid)
    write_state(lane, state)
    return proc, state


def ready_delays() -> Iterator[float]:
    """The seconds between ready polls.

    Short at first for a fast app, then 1 s to keep the probes of a slow app cheap.
    """
    yield from (0.1, 0.2, 0.4, 0.8)
    while True:
        yield 1


WORKER_GRACE = 0.5


def wait_probes(cfg: Config, state: RunState, plan: LaunchPlan) -> None:
    deadline = time.monotonic() + cfg.ready_timeout
    headers = call_headers(cfg, plan.subs, deadline - time.monotonic())
    delays = ready_delays()
    while failing := not_ready(cfg, state, plan.subs, headers, deadline):
        if time.monotonic() >= deadline:
            raise StartFailed(
                f"not ready after {cfg.ready_timeout}s, failing: {failing}",
                f"read the logs in {plan.subs['run']}, then {for_lane('rig up', state.lane)}",
                "ready",
            )
        time.sleep(next(delays))


def wait_ready(
    cfg: Config, state: RunState, proc: subprocess.Popen[bytes], plan: LaunchPlan, app: Step
) -> None:
    app_log, rig_up = Path(plan.subs["run"]) / "app.log", for_lane("rig up", state.lane)
    deadline = time.monotonic() + cfg.ready_timeout
    headers = call_headers(cfg, plan.subs, deadline - time.monotonic())
    delays = ready_delays()
    while failing := not_ready(cfg, state, plan.subs, headers, deadline):
        if proc.poll() is not None:
            raise StartFailed(
                f"app exited {proc.returncode} during startup, last lines of {app_log}:\n"
                f"{tail(app_log, APP_LOG_TAIL_LINES)}\nready probes failing: {failing}",
                f"fix the app start, then {rig_up}",
                app.name,
                proc.returncode,
                app_log,
            )
        if time.monotonic() >= deadline:
            raise StartFailed(
                f"app not ready after {cfg.ready_timeout}s, failing: {failing}\n"
                f"{tail(app_log, APP_LOG_TAIL_LINES)}",
                f"read the app log, then {rig_up}",
                app.name,
                None,
                app_log,
            )
        time.sleep(next(delays))
    if isinstance(state, WorkerRun):
        # A worker can print its ready text and then exit.
        # Give it time to do so before the check below.
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=WORKER_GRACE)
    if isinstance(state, WorkerRun) and proc.poll() is not None:
        raise StartFailed(
            f"app exited {proc.returncode} after its ready probes passed, "
            f"last lines of {app_log}:\n"
            f"{tail(app_log, APP_LOG_TAIL_LINES)}",
            f"make the app cmd of {app.name} run in the foreground, then {rig_up}",
            app.name,
            proc.returncode,
            app_log,
        )
    if isinstance(state, ServerRun) and not owns_port(proc.pid, port := state.app_port):
        raise StartFailed(
            f"port {port} is ready, but neither app pid {proc.pid} nor its process group owns it:\n"
            f"{port_owner(port) or 'no process listens on it'}",
            f"make the app cmd of {app.name} run the server in the foreground "
            "(no daemon, no setsid), then stop the process above and "
            f"{for_lane('rig cleanup', state.lane)}",
            app.name,
            None,
            app_log,
        )


def mark_up(lane: Lane, state: RunState) -> RunState:
    move(state, Phase.UP)
    state = replace(state, phase=Phase.UP)
    write_state(lane, state)
    return state


def check_startup(lane: Lane, rig_up: str) -> None:
    current = read_state(lane)
    if current is not None and current.phase is Phase.FAILED:
        raise failed_start(current)
    if current is not None and current.phase is Phase.STARTING:
        if not is_live(lane, current):
            raise RigError(
                f"the start of {current.repo} was interrupted: "
                f"rig up pid {current.rig_pid} no longer holds {lane.start_lock}\n"
                f"log: {lane.run_dir}",
                f"{rig_up} (it recovers the interrupted run)",
            )
        raise RigError(
            f"the run of {current.repo} is still starting (rig up pid {current.rig_pid})",
            "wait for rig up to finish",
        )


def doctor(ctx: Ctx) -> Result:
    cfg, lane = ctx.config, ctx.paths
    rig_up, rig_cleanup = (for_lane(c, lane.name) for c in ("rig up", "rig cleanup"))
    check_startup(lane, rig_up)
    state = require_up(ctx)
    port = state.ports.get("app")
    if not isinstance(state, ToolRun) and (state.pid is None or not alive(state.pid)):
        raise RigError(
            f"app pid {state.pid} is not running",
            f"read run/app.log, then {rig_cleanup} and {rig_up}",
        )
    if (
        isinstance(state, ServerRun)
        and state.pid is not None
        and not owns_port(state.pid, app_port := state.app_port)
    ):
        raise RigError(
            f"port {app_port} is not owned by app pid {state.pid}:\n"
            f"{port_owner(app_port) or 'no process listens on it'}",
            f"{rig_cleanup}, then {rig_up}",
        )
    if isinstance(state, WorkerRun) and not holds_app(lane, state):
        raise RigError(
            f"app pid {state.pid} is not the process rig started", f"{rig_cleanup}, then {rig_up}"
        )
    dctx = run_ctx(cfg, state)
    failing = failing_probes(
        cfg,
        state,
        cfg.doctor,
        dctx,
        call_headers(cfg, dctx, HTTP_TIMEOUT),
        time.monotonic() + PROBE_TIMEOUT,
    )
    if failing:
        fix = (
            "fix the cause that the probe output shows, then rig doctor"
            if isinstance(state, ToolRun)
            else "read run/app.log"
        )
        raise RigError(f"doctor probes failed: {failing}", fix)
    data = {
        "pid": state.pid,
        "port": port,
        "tree": state.tree,
        "branch": state.branch,
        "head": state.head,
        "mode": state.mode,
        "probes": {p.name: "ok" for p in cfg.doctor},
    }
    fields = fields_text(data, ("pid", "port", "tree", "branch", "head", "mode"))
    return Result(0, data, f"doctor ok {fields}" + "".join(f" {p.name}=ok" for p in cfg.doctor))


def cleanup(ctx: Ctx) -> Result:
    cfg, lane = ctx.config, ctx.paths
    rig_cleanup = for_lane("rig cleanup", lane.name)

    def busy(state: RunState | None) -> RigError:
        return RigError(
            f"the run of {cfg.repo} is still starting "
            f"(rig up pid {state.rig_pid if state else '?'})",
            f"wait for rig up to finish, or stop that pid, then {rig_cleanup}",
        )

    with hold_lane(lane, busy):
        return clean_lane(ctx, readable_state(lane))


def clean_lane(ctx: Ctx, state: RunState | None) -> Result:
    cfg, lane = ctx.config, ctx.paths
    if ctx.args.dry_run:
        lines = teardown_plan(cfg, lane, state).lines
        return Result(0, {"commands": lines}, "\n".join(lines))
    lines = tear_down(cfg, lane, state)
    ports = state.ports if state else cfg.ports if stateless_slot(lane) == 0 else {}
    busy = [
        f"port {p} is still in use:\n{owner}" for p in ports.values() if (owner := port_owner(p))
    ]
    kept = evidence_kept(lane, state)
    text = [*lines, *busy, f"evidence kept at {kept}"]
    if busy:
        raise RigError(
            "\n".join(text),
            f"stop each process that lsof names above, then {for_lane('rig cleanup', lane.name)}",
        )
    return Result(0, {"steps": lines, "evidence": str(kept)}, "\n".join(text))


def info_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("field", nargs="?", help="print only this field, for example evidence")


def info(ctx: Ctx) -> Result:
    cfg, checkout, lane = ctx.config, ctx.checkout, ctx.paths
    state = read_state(lane)
    data = {
        "repo": cfg.repo,
        "lane": lane.name,
        "tree": str(checkout.tree),
        "branch": checkout.branch,
        "head": checkout.head,
        "config": str(cfg.skill_dir / "rig.toml"),
        "phase": phase_name(state.phase if state else None),
        "run_tree": state.tree if state else None,
        "pid": state.pid if state else None,
        "mode": state.mode if state else None,
        "base": state.base if state else None,
        "ports": state.ports if state else cfg.ports,
        "slot": state.slot if state else None,
        "run": str(lane.run_dir),
        "evidence": str(evidence_kept(lane, state)),
        "lanes": [
            {"lane": other.name, "slot": s.slot, "phase": s.phase.value.lower(), "tree": s.tree}
            for other, s in readable_lane_states(cfg.repo)
        ],
    }
    field = ctx.args.field
    if field is None:
        return Result(0, data, "\n".join(f"{k}={v}" for k, v in data.items()))
    if field not in data:
        raise RigError(f"info has no field {field}", f"use one of: {', '.join(data)}")
    return Result(0, {field: data[field]}, str(data[field]))
