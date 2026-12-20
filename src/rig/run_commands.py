from __future__ import annotations

import argparse
import contextlib
import fcntl
import os
import shlex
import sys
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from rig.checkout import Checkout, run_name
from rig.command import Ctx, Result, failed_start, require_up
from rig.config import Config, Mode, Step, cache_root, expand
from rig.context import app_env, compose_argv, compose_env, compose_path, pick_mode, placeholders, run_ctx
from rig.errors import RigError, StartFailed
from rig.lanes import (
    Failure,
    Lane,
    Lease,
    Phase,
    RunState,
    already_up,
    hold_lane,
    is_live,
    lane_states,
    lease_slot,
    max_runs_reached,
    move,
    phase_name,
    read_state,
    readable_lane_states,
    readable_state,
    slot_ports,
    slot_project,
    start_lease,
    stateless_slot,
    write_state,
)
from rig.probes import PROBE_TIMEOUT, call_headers, failing_probes, not_ready
from rig.process import APP_LOG_TAIL_LINES, APP_PID, LOG_TAIL_LINES, alive, exit_text, owns_port, port_owner, record_process, run_bounded, run_step, spawn, tail
from rig.teardown import COMPOSE_TIMEOUT, evidence_kept, recover, tear_down, teardown_plan
from rig.validate import check_config, deps_problems, invalid


def check(ctx: Ctx) -> Result:
    problems = check_config(ctx.config, ctx.checkout, ctx.paths)
    if not problems and (problems := deps_problems(ctx.config, ctx.checkout, ctx.paths)) and not ctx.args.json:
        sync = shlex.join(ctx.config.deps.sync.cmd)
        raise RigError(f"dependencies of {ctx.config.repo} are not ready:\n  " + "\n  ".join(problems),
                       f"rig up (it runs deps.sync: {sync}), or run {sync} yourself")
    if problems and not ctx.args.json:
        raise invalid(ctx.config, problems)
    data = {"repo": ctx.config.repo, "ok": not problems, "problems": problems}
    return Result(1, data, "\n".join(problems)) if problems else Result(0, data, f"ok {ctx.config.repo}")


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
        base_ctx = placeholders(cfg, checkout, lane, venv=cfg.deps is None)
        tctx, env, compose_up, steps = launch(cfg, checkout, mode, evidence, base_ctx, lane, 0)
        lines = [f"{s.name}: cd {shlex.quote(expand(s.cwd, base_ctx))} && {shlex.join(expand(t, base_ctx) for t in s.cmd)}"
                 for s in ((cfg.deps.check, cfg.deps.sync) if cfg.deps else ())]
        lines += ([f"compose: {shlex.join(compose_up)}"] if compose_up else []) + [
            f"{s.name}: cd {shlex.quote(cwd)} && {shlex.join(argv)}" for s, argv, cwd in steps
        ]
        return Result(0, {"commands": lines}, "\n".join(lines))

    root = cache_root() / cfg.repo
    root.mkdir(parents=True, exist_ok=True)
    with contextlib.ExitStack() as held:
        with (root / "up.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            held.enter_context(start_lease(lane, checkout.tree))
            state, base_ctx = claim(cfg, checkout, lane, mode, evidence)
        try:
            prepare_deps(cfg, base_ctx)
            tctx, env, compose_up, steps = launch(cfg, checkout, mode, evidence, None, lane, state.slot)
            return start(cfg, lane, state, tctx, env, compose_up, steps, evidence, run)
        except (RigError, OSError) as e:
            record_failure(lane, e)
            raise


def down_leftover(cfg: Config, slot: int) -> None:
    if cfg.compose_project is None:
        return
    compose, env = compose_argv(cfg, "up", slot), compose_env(slot_ports(cfg, slot))
    fix = f"check docker, then run {shlex.join(compose)} down"
    try:
        r = run_bounded([*compose, "ps", "-a", "-q"], "compose ps", COMPOSE_TIMEOUT, fix, env=env)
    except OSError:
        return
    if r.stdout.strip():
        run_bounded([*compose, "down", "-v", "--remove-orphans"], "compose down", COMPOSE_TIMEOUT, fix, env=env)


def claim(cfg: Config, checkout: Checkout, lane: Lane, mode: Mode, evidence: Path) -> tuple[RunState, dict[str, str]]:
    state = read_state(lane)
    if state is not None:
        if state.phase is not Phase.STARTING and is_live(lane, state):
            raise already_up(state, checkout.tree)
        recover(cfg, lane, state)
    others = {other.name: (other, s) for other, s in lane_states(cfg.repo)}
    leases = [Lease(name, s.slot, True, s.started) for name, (_, s) in others.items()]
    leased = lease_slot(leases, cfg.max_runs)
    if leased is None:
        leases = [Lease(name, s.slot, is_live(other, s), s.started) for name, (other, s) in others.items()]
        leased = lease_slot(leases, cfg.max_runs)
    if leased is None:
        raise max_runs_reached(cfg, leases)
    slot, dead = leased
    if dead is not None:
        reclaim(cfg, *others[dead.lane])
    ports = slot_ports(cfg, slot)
    down_leftover(cfg, slot)
    base_ctx = placeholders(cfg, checkout, lane, venv=cfg.deps is None, slot=slot)
    for name, port in ports.items():
        owner = port_owner(port)
        if owner:
            raise RigError(
                f"port {port} is in use:\n{owner}",
                f"stop that process or change ports.{name} in rig.toml (a leftover rig run: rig cleanup)",
            )
    move(None, Phase.STARTING)
    state = RunState(
        phase=Phase.STARTING, repo=cfg.repo, tree=str(checkout.tree), branch=checkout.branch, head=checkout.head,
        mode=mode.name, pid=None, ports=ports, base=base_ctx["base"], evidence=str(evidence),
        started=datetime.now().isoformat(timespec="seconds"), rig_pid=os.getpid(), lane=lane.name, slot=slot,
        compose_project=slot_project(cfg, slot) if cfg.compose_project else None,
        compose_file=compose_path(cfg) if cfg.compose_project else None,
    )
    write_state(lane, state)
    return state, base_ctx


def launch(cfg: Config, checkout: Checkout, mode: Mode, evidence: Path, ctx: dict[str, str] | None,
           lane: Lane, slot: int) -> tuple:
    tctx = {**(ctx or placeholders(cfg, checkout, lane, slot=slot)), "mode": mode.name, "evidence": str(evidence)}
    env = app_env(cfg, mode, tctx)
    compose_up = [*compose_argv(cfg, "up", slot), "up", "-d", "--wait", "--wait-timeout", str(cfg.ready_timeout),
                  *cfg.compose_services] if cfg.compose_project else None
    steps = [(s, [expand(t, tctx) for t in s.cmd], expand(s.cwd, tctx)) for s in (*cfg.setup, mode.app or cfg.app)]
    return tctx, env, compose_up, steps


def run_dep(step: Step, ctx: dict[str, str]) -> tuple[int, Path, list[str], str]:
    argv, cwd = [expand(t, ctx) for t in step.cmd], expand(step.cwd, ctx)
    run_dir = Path(ctx["run"])
    run_dir.mkdir(parents=True, exist_ok=True)
    log = run_dir / f"{step.name}.log"
    return run_step(step, argv, cwd, dict(os.environ), log), log, argv, cwd


def prepare_deps(cfg: Config, ctx: dict[str, str]) -> None:
    if cfg.deps is None:
        return
    code, log, check_argv, cwd = run_dep(cfg.deps.check, ctx)
    if code == 0:
        return
    sync_argv = [expand(t, ctx) for t in cfg.deps.sync.cmd]
    print(f"dependencies: check exited {code}, syncing in {cwd}: {shlex.join(sync_argv)}", file=sys.stderr)
    code, log, _, _ = run_dep(cfg.deps.sync, ctx)
    if code != 0:
        raise StartFailed(f"dependency sync in {cwd} exited {code}: {shlex.join(sync_argv)}\n"
                          f"last lines of {log}:\n{tail(log, LOG_TAIL_LINES)}",
                          "fix the lock file or deps.sync in rig.toml, then rig up", "deps.sync", code, log)
    code, log, _, _ = run_dep(cfg.deps.check, ctx)
    if code != 0:
        raise StartFailed(f"dependencies in {cwd} still fail after sync: {shlex.join(check_argv)} exited {code}\n"
                          f"last lines of {log}:\n{tail(log, LOG_TAIL_LINES)}",
                          "fix the dependency or deps.check in rig.toml, then rig up", "deps.check", code, log)
    print("dependencies: synced", file=sys.stderr)


def reclaim(cfg: Config, lane: Lane, state: RunState) -> None:
    print(f"reclaiming slot {state.slot} from dead lane {lane.name}", file=sys.stderr)
    recover(cfg, lane, state)


def record_failure(lane: Lane, e: RigError | OSError) -> None:
    state = read_state(lane)
    if state is None or state.phase is not Phase.STARTING:
        return
    step, code, log = (e.step, e.exit_code, e.log) if isinstance(e, StartFailed) else (None, None, None)
    failure = Failure(step, code, e.msg if isinstance(e, RigError) else str(e), str(log) if log else None)
    move(state, Phase.FAILED)
    write_state(lane, replace(state, phase=Phase.FAILED, failure=failure))


def start(cfg: Config, lane: Lane, state: RunState, tctx: dict[str, str], env: dict[str, str], compose_up: list[str] | None,
          steps: list, evidence: Path, run: str) -> Result:
    if compose_up:
        r = run_bounded(compose_up, "compose up", COMPOSE_TIMEOUT, "check docker and the compose services, then rig up",
                        env=compose_env(state.ports))
        if r.returncode != 0:
            raise StartFailed(exit_text("compose up", r), "fix it, then rig up", "compose", r.returncode)
    run_dir = Path(tctx["run"])
    run_dir.mkdir(parents=True, exist_ok=True)
    evidence.mkdir(parents=True, exist_ok=True)
    latest = evidence.parent / "latest"
    latest_tmp = evidence.parent / "latest.tmp"
    latest_tmp.unlink(missing_ok=True)
    latest_tmp.symlink_to(run)
    os.replace(latest_tmp, latest)
    *setup, (app, app_argv, app_cwd) = steps
    for step, argv, cwd in setup:
        log = run_dir / f"{step.name}.log"
        code = run_step(step, argv, cwd, env, log)
        if code != 0:
            raise StartFailed(f"setup step {step.name} exited {code}, last lines of {log}:\n{tail(log, LOG_TAIL_LINES)}",
                              "fix the step, then rig up", step.name, code, log)
    app_log = run_dir / "app.log"
    with app_log.open("w") as out:
        proc = spawn(app, app_argv, app_cwd, env, out)
    record_process(run_dir / APP_PID, proc.pid, app.name)
    state = replace(state, pid=proc.pid)
    write_state(lane, state)
    deadline = time.monotonic() + cfg.ready_timeout
    headers = call_headers(cfg, tctx, deadline - time.monotonic())
    while failing := not_ready(cfg, state, tctx, headers, deadline):
        if proc.poll() is not None:
            raise StartFailed(f"app exited {proc.returncode} during startup, last lines of {app_log}:\n"
                              f"{tail(app_log, APP_LOG_TAIL_LINES)}\nready probes failing: {failing}",
                              "fix the app start, then rig up", app.name, proc.returncode, app_log)
        if time.monotonic() >= deadline:
            raise StartFailed(f"app not ready after {cfg.ready_timeout}s, failing: {failing}\n{tail(app_log, APP_LOG_TAIL_LINES)}",
                              "read the app log, then rig up", app.name, None, app_log)
        time.sleep(1)
    port = state.ports["app"]
    if not owns_port(proc.pid, port):
        raise StartFailed(f"port {port} is ready, but app pid {proc.pid} does not own it:\n{port_owner(port)}",
                          f"make the app cmd of {app.name} run the server itself (no wrapper, or exec), "
                          "then stop the process above and rig cleanup", app.name, None, app_log)
    move(state, Phase.UP)
    state = replace(state, phase=Phase.UP)
    write_state(lane, state)
    data = {"pid": proc.pid, "base": state.base, "mode": state.mode, "evidence": str(evidence)}
    return Result(0, data, "ready " + " ".join(f"{k}={v}" for k, v in data.items()))


def doctor(ctx: Ctx) -> Result:
    cfg, lane = ctx.config, ctx.paths
    current = read_state(lane)
    if current is not None and current.phase is Phase.FAILED:
        raise failed_start(current)
    if current is not None and current.phase is Phase.STARTING:
        if not is_live(lane, current):
            raise RigError(f"the start of {current.repo} was interrupted: rig up pid {current.rig_pid} no longer holds {lane.start_lock}\n"
                           f"log: {lane.run_dir}", "rig up (it recovers the interrupted run)")
        raise RigError(f"the run of {current.repo} is still starting (rig up pid {current.rig_pid})",
                       "wait for rig up to finish")
    state = require_up(ctx)
    port = state.ports["app"]
    if state.pid is None or not alive(state.pid):
        raise RigError(f"app pid {state.pid} is not running", "read run/app.log, then rig cleanup and rig up")
    if not owns_port(state.pid, port):
        raise RigError(f"port {port} is not owned by app pid {state.pid}:\n{port_owner(port)}", "rig cleanup, then rig up")
    dctx = run_ctx(cfg, state)
    failing = failing_probes(cfg, state, cfg.doctor, dctx, call_headers(cfg, dctx, PROBE_TIMEOUT),
                             time.monotonic() + PROBE_TIMEOUT)
    if failing:
        raise RigError(f"doctor probes failed: {failing}", "read run/app.log")
    data = {"pid": state.pid, "port": port, "tree": state.tree, "branch": state.branch, "head": state.head,
            "mode": state.mode, "probes": {p.name: "ok" for p in cfg.doctor}}
    fields = " ".join(f"{k}={data[k]}" for k in ("pid", "port", "tree", "branch", "head", "mode"))
    return Result(0, data, f"doctor ok {fields}" + "".join(f" {p.name}=ok" for p in cfg.doctor))


def cleanup(ctx: Ctx) -> Result:
    cfg, lane = ctx.config, ctx.paths

    def busy(state: RunState | None) -> RigError:
        return RigError(f"the run of {cfg.repo} is still starting (rig up pid {state.rig_pid if state else '?'})",
                        "wait for rig up to finish, or stop that pid, then rig cleanup")

    with hold_lane(lane, busy):
        return clean_lane(ctx, readable_state(lane))


def clean_lane(ctx: Ctx, state: RunState | None) -> Result:
    cfg, lane = ctx.config, ctx.paths
    if ctx.args.dry_run:
        lines = teardown_plan(cfg, lane, state).lines
        return Result(0, {"commands": lines}, "\n".join(lines))
    lines = tear_down(cfg, lane, state)
    ports = state.ports if state else cfg.ports if stateless_slot(lane) == 0 else {}
    busy = [f"port {p} is still in use:\n{owner}" for p in ports.values() if (owner := port_owner(p))]
    kept = evidence_kept(lane, state)
    text = [*lines, *busy, f"evidence kept at {kept}"]
    if busy:
        raise RigError("\n".join(text), "stop each process that lsof names above, then rig cleanup")
    return Result(0, {"steps": lines, "evidence": str(kept)}, "\n".join(text))


def info_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("field", nargs="?", help="print only this field, for example evidence")


def info(ctx: Ctx) -> Result:
    cfg, checkout, lane = ctx.config, ctx.checkout, ctx.paths
    state = read_state(lane)
    data = {
        "repo": cfg.repo, "lane": lane.name, "tree": str(checkout.tree), "branch": checkout.branch, "head": checkout.head,
        "config": str(cfg.skill_dir / "rig.toml"), "phase": phase_name(state.phase if state else None),
        "run_tree": state.tree if state else None, "pid": state.pid if state else None,
        "mode": state.mode if state else None, "base": state.base if state else None,
        "ports": state.ports if state else cfg.ports, "slot": state.slot if state else None,
        "run": str(lane.run_dir), "evidence": str(evidence_kept(lane, state)),
        "lanes": [{"lane": other.name, "slot": s.slot, "phase": s.phase.value.lower(), "tree": s.tree}
                  for other, s in readable_lane_states(cfg.repo)],
    }
    field = ctx.args.field
    if field is None:
        return Result(0, data, "\n".join(f"{k}={v}" for k, v in data.items()))
    if field not in data:
        raise RigError(f"info has no field {field}", f"use one of: {', '.join(data)}")
    return Result(0, {field: data[field]}, str(data[field]))
