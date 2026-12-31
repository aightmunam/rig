from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import IO

from rig.domain.app import Step
from rig.errors import RigError


def run_bounded(
    argv: list[str], what: str, timeout: float, fix: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, env=env, check=False
        )
    except subprocess.TimeoutExpired:
        raise RigError(f"{what} timed out after {round(timeout, 1):g} s", fix) from None


OUTPUT_TAIL = 2000
LOG_TAIL_LINES = 20
APP_LOG_TAIL_LINES = 30


def exit_text(what: str, r: subprocess.CompletedProcess[str]) -> str:
    return f"{what} exited {r.returncode}:\n{(r.stdout + r.stderr)[-OUTPUT_TAIL:]}"


def run_checked(
    argv: list[str],
    what: str,
    fix: str,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    r = subprocess.run(
        argv, capture_output=True, text=True, cwd=cwd, env=env, timeout=timeout, check=False
    )
    if r.returncode != 0:
        raise RigError(exit_text(what, r), fix)
    return r


def port_owner(port: int) -> str | None:
    r = subprocess.run(
        ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN"],
        check=False,
        capture_output=True,
        text=True,
    )
    table = r.stdout.strip()
    if not table:
        return None
    pids = sorted({line.split()[1] for line in table.splitlines()[1:] if len(line.split()) > 1})
    return "\n".join([table, *(f"pid {pid} runs in {process_cwd(pid)}" for pid in pids)])


def process_cwd(pid: str) -> str:
    r = subprocess.run(
        ["lsof", "-a", "-p", pid, "-d", "cwd", "-Fn"], check=False, capture_output=True, text=True
    )
    return next(
        (line[1:] for line in r.stdout.splitlines() if line.startswith("n")), "an unknown directory"
    )


def owns_port(pid: int, port: int) -> bool:
    """True when pid, or a process in the group that pid leads, listens on port.

    rig starts each app in a new session, so the app pid leads its group. A wrapper such as npm run,
    cargo run or go run starts the server as a child in that group.
    """
    r = subprocess.run(
        ["lsof", "-nP", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"],
        check=False,
        capture_output=True,
        text=True,
    )
    return any(
        int(listener) == pid or group_of(int(listener)) == pid for listener in r.stdout.split()
    )


def group_of(pid: int) -> int | None:
    try:
        return os.getpgid(pid)
    except ProcessLookupError, PermissionError:
        return None


def alive(pid: int, group: bool = False) -> bool:
    try:
        (os.killpg if group else os.kill)(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def left_in_group(pid: int) -> list[str]:
    """The processes that stay in the group of pid after pid itself exited, as ps prints them."""
    if alive(pid):
        return []
    r = subprocess.run(
        ["ps", "-A", "-o", "pgid=,pid=,command="], check=False, capture_output=True, text=True
    )
    rows = (line.split(None, 1) for line in r.stdout.splitlines())
    return [row[1] for row in rows if row[0] == str(pid)]


KILL_WAIT = 10


def stop(pid: int, group: bool = False) -> None:
    send = os.killpg if group else os.kill
    try:
        send(pid, signal.SIGTERM)
        deadline = time.monotonic() + KILL_WAIT
        while alive(pid, group) and time.monotonic() < deadline:
            time.sleep(0.1)
        if alive(pid, group):
            send(pid, signal.SIGKILL)
    except ProcessLookupError:
        return


DRAIN_WAIT = 2
HELD_OPEN = "<output held open by a process outside the run's process group>\n"


def stop_group(pid: int) -> None:
    with contextlib.suppress(PermissionError):
        stop(pid, group=True)


def stop_reaping(proc: subprocess.Popen[str]) -> None:
    """Stop the group of proc and reap proc. The group is gone only after the reap."""
    stopper = threading.Thread(target=stop_group, args=(proc.pid,))
    stopper.start()
    proc.wait()
    stopper.join()


def wait_group(proc: subprocess.Popen[str], timeout: float) -> tuple[str, bool]:
    """Wait for the leader of a new-session proc, then stop the rest of its group.

    Return the output and whether the timeout expired. A background child that
    keeps stdout open does not hold the run past the exit of the leader.
    """
    chunks: list[str] = []
    reader = threading.Thread(target=chunks.extend, args=(proc.stdout,), daemon=True)
    reader.start()
    timed_out = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        stop_reaping(proc)
    reader.join(DRAIN_WAIT)
    output = "".join(chunks)
    return (output + HELD_OPEN if reader.is_alive() else output), timed_out


def exit_code(returncode: int) -> int:
    return 128 - returncode if returncode < 0 else returncode


def leads_group(pid: int) -> bool:
    try:
        return os.getpgid(pid) == pid
    except ProcessLookupError:
        return False


def tail(path: Path, n: int) -> str:
    lines = (
        path.read_text(encoding="utf-8", errors="replace").splitlines() if path.is_file() else []
    )
    return "\n".join(lines[-n:])


def spawn(
    step: Step, argv: list[str], cwd: str, env: dict[str, str], out: IO[str]
) -> subprocess.Popen[bytes]:
    try:
        return subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as e:
        raise RigError(
            f"step {step.name} did not start: {e}", f"fix the cmd or cwd of {step.name} in rig.toml"
        ) from e


SETUP_PID = "setup.pid"
APP_PID = "app.pid"


def process_started(pid: int, timezone: str | None = "UTC") -> str | None:
    """The start time of pid, as ps prints it, or None.

    With the pid it names one process, also after pid reuse.
    """
    r = subprocess.run(
        ["ps", "-o", "lstart=", "-p", str(pid)],
        check=False,
        capture_output=True,
        text=True,
        env={**os.environ, "LC_ALL": "C", **({"TZ": timezone} if timezone else {})},
    )
    return " ".join(r.stdout.split()) or None if r.returncode == 0 else None


@dataclass(frozen=True)
class PidRecord:
    pid: int
    name: str
    started: str | None


def record_process(path: Path, pid: int, name: str) -> None:
    path.write_text(
        json.dumps(asdict(PidRecord(pid, name, process_started(pid)))), encoding="utf-8"
    )


def recorded_process(path: Path) -> PidRecord | None:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    if not isinstance(record, dict) or type(record.get("pid")) is not int:
        return None
    started = record.get("started")
    return PidRecord(
        record["pid"], str(record.get("name", "?")), None if started is None else str(started)
    )


def is_recorded(record: PidRecord) -> bool:
    """True when the recorded pid still runs the process that rig started.

    A later process with the same pid gives False.
    """
    if record.started is None:
        return True
    started = " ".join(record.started.split())
    # rig 0.4 recorded the start time in the local timezone.
    return started in (process_started(record.pid), process_started(record.pid, timezone=None))


def run_step(step: Step, argv: list[str], cwd: str, env: dict[str, str], log: Path) -> int:
    """Run one step to its end.

    Until then run/setup.pid names its process group, so a teardown after a crash stops it.
    """
    record = log.parent / SETUP_PID
    with log.open("w") as out:
        proc = spawn(step, argv, cwd, env, out)
    record_process(record, proc.pid, step.name)
    code = proc.wait()
    record.unlink(missing_ok=True)
    return code
