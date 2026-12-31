"""Tests for the rig CLI (stdlib unittest only)."""

import argparse
import ast
import contextlib
import dataclasses
import fcntl
import http.server
import io
import itertools
import json
import os
import re
import shlex
import shutil
import signal
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from pathlib import Path
from typing import ClassVar
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
FIXTURES = HERE / "fixtures" / "rig"
DEMO = FIXTURES / "demo"
FAKE_DOCKER = FIXTURES / "fake-docker"
SERVE = FIXTURES / "serve.py"
sys.path.insert(0, str(ROOT / "src"))
from rig import (
    checkout,
    command,
    config,
    context,
    drive_commands,
    errors,
    lanes,
    probes,
    process,
    run_commands,
    validate,
)
from rig.cli import COMMANDS, build_parser, main
from rig.domain import app as app_domain
from rig.domain import run as run_domain
from rig.domain import slots as slots_domain

# A git hook exports GIT_DIR. With it, the git calls of the tests change the repo of the hook.
for name in [name for name in os.environ if name.startswith("GIT_")]:
    del os.environ[name]


class QuickHTTPServer(http.server.HTTPServer):
    """HTTPServer without the reverse DNS lookup that takes 35 s on macOS CI runners."""

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def make_checkout(tmp: Path, name: str) -> Path:
    tree = tmp / name
    tree.mkdir(parents=True)
    git = ["git", "-C", str(tree)]
    subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
    subprocess.run(
        [
            *git,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "init",
        ],
        check=True,
    )
    return tree


def rig_cmd() -> list[str]:
    if "RIG_BIN" in os.environ:
        return shlex.split(os.environ["RIG_BIN"])
    return [sys.executable, "-m", "rig"]


def rig_env(env: dict[str, str]) -> dict[str, str]:
    if "RIG_BIN" in os.environ:
        return env
    return {**env, "PYTHONPATH": str(ROOT / "src")}


def run_rig(*args, cwd, env) -> subprocess.CompletedProcess:
    return subprocess.run(
        [*rig_cmd(), *args], check=False, cwd=cwd, env=rig_env(env), capture_output=True, text=True
    )


def tracked_files() -> list[Path]:
    out = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    return [ROOT / name for name in out.split("\0") if name]


def port_is_free(port: int) -> bool:
    with socket.socket() as sock:
        return sock.connect_ex(("127.0.0.1", port)) != 0


def claim_ports() -> tuple[int, int, io.TextIOWrapper]:
    """Claim the app and db ports of this process, with the same ports in slots 1 and 2.

    The kernel drops the lock when the process ends, so a killed run leaves nothing behind.
    A port that a leaked app still holds is skipped.
    """
    for app in range(18999, 18000, -20):
        path = Path(tempfile.gettempdir()) / f"rig-tests-{app}.lock"
        lock = path.open("a", encoding="utf-8")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.close()
            continue
        if all(port_is_free(p + slot) for p in (app, app - 1) for slot in (0, 1000, 2000)):
            return app, app - 1, lock
        lock.close()
    raise RuntimeError("no free block of test ports between 18000 and 18999")


APP_PORT, DB_PORT, PORT_LOCK = claim_ports()


def use_claimed_ports(rig_toml: str) -> str:
    """Tests write 18999 and 18998 in a rig.toml. Put the ports of this process there."""
    return rig_toml.replace("18999", str(APP_PORT)).replace("18998", str(DB_PORT))


def kill_quietly(pid: int) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, 9)


# A step that hangs sleeps 30 s or more. So a slow machine stays below this limit,
# and a wait that ignores its timeout does not.
HANG_LIMIT = 20


class RigTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        (self.tmp / "verify").mkdir()
        self.env = {k: v for k, v in os.environ.items() if k != "RIG_REPO"}
        self.env.update(
            RIG_VERIFY_DIR=str(self.tmp / "verify"),
            RIG_CACHE_DIR=str(self.tmp / "cache"),
            RIG_DOCKER=str(FAKE_DOCKER),
        )
        self.outside = self.tmp / "outside"
        self.outside.mkdir()

    def test_help_lists_each_command_once(self):
        text = build_parser().format_help()
        starts = [text.find(group.value + ":") for group in command.Group]
        self.assertGreaterEqual(min(starts), 0, text)
        self.assertEqual(starts, sorted(starts), text)
        words = [line.split()[0] for line in text[starts[0] :].splitlines() if line.strip()]
        for name in COMMANDS:
            with self.subTest(name):
                self.assertEqual(words.count(name), 1, text)

    def test_command_help_has_example_and_dry_run(self):
        destructive = {"up", "cleanup", "db", "call", "publish", "run"}
        for name in COMMANDS:
            out = io.StringIO()
            with (
                self.subTest(name),
                contextlib.redirect_stdout(out),
                self.assertRaises(SystemExit),
            ):
                build_parser().parse_args([name, "--help"])
            self.assertIn("Example:", out.getvalue())
            self.assertEqual("--dry-run" in out.getvalue(), name in destructive, name)

    def test_error_outside_checkout_names_the_fix(self):
        r = run_rig("info", cwd=self.outside, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("fix: cd into", r.stderr)

    def test_error_of_git_itself_is_not_a_missing_checkout(self):
        tree = make_checkout(self.tmp, "demo")
        env = {**self.env, "GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"}
        r = run_rig("info", cwd=tree, env=env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("safe.directory", r.stderr)
        self.assertNotIn("is not inside a git checkout", r.stderr)

    def test_json_error_has_fix(self):
        r = run_rig("info", "--json", cwd=self.outside, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(set(json.loads(r.stderr)), {"error", "fix"})

    def test_missing_config_names_verifier(self):
        tree = make_checkout(self.tmp, "demo")
        r = run_rig("info", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("run the verifier skill", r.stderr)

    def demo_checkout(self, extra: str = "", replace: dict[str, str] | None = None) -> Path:
        text = (DEMO / "rig.toml").read_text(encoding="utf-8")
        for old, new in (replace or {}).items():
            text = text.replace(old, new)
        skill = self.tmp / "verify" / "demo"
        skill.mkdir()
        shutil.copy(SERVE, skill / "serve.py")
        (skill / "rig.toml").write_text(use_claimed_ports(text + extra), encoding="utf-8")
        return make_checkout(self.tmp, "demo")

    WORKER = (
        'app = { name = "worker", cmd = ["python3", "-c", '
        "\"import time; print('worker ready', flush=True); time.sleep(600)\"] }\n"
        'ready = { name = "started", log = "app.log", contains = "worker ready", timeout = 10 }\n'
    )

    def worker_checkout(self, text: str = WORKER) -> Path:
        skill = self.tmp / "verify" / "demo"
        skill.mkdir()
        (skill / "rig.toml").write_text(use_claimed_ports(text), encoding="utf-8")
        tree = make_checkout(self.tmp, "demo")
        self.addCleanup(run_rig, "cleanup", cwd=tree, env=self.env)
        return tree

    def worker_up(self, text: str = WORKER) -> tuple[Path, int]:
        tree = self.worker_checkout(text)
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        pid = int(run_rig("info", "pid", cwd=tree, env=self.env).stdout)
        self.addCleanup(kill_quietly, pid)
        return tree, pid

    def test_worker_run_from_up_to_cleanup(self):
        tree = self.worker_checkout(self.WORKER.replace("time;", "time; time.sleep(1);"))
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(r.stdout.startswith("ready pid="), r.stdout)
        self.assertNotIn("base=", r.stdout)
        pid = int(r.stdout.split()[1].removeprefix("pid="))
        self.addCleanup(kill_quietly, pid)
        self.assertIn("worker ready", (self.state_file.parent / "app.log").read_text())

        r = run_rig("doctor", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(r.stdout.startswith(f"doctor ok pid={pid}"), r.stdout)
        self.assertNotIn("port=", r.stdout)
        r = run_rig("doctor", "--json", cwd=tree, env=self.env)
        self.assertIsNone(json.loads(r.stdout)["port"], r.stderr)

        for args in (("call", "p", "GET", "/x"), ("routes",)):
            with self.subTest(args=args):
                r = run_rig(*args, cwd=tree, env=self.env)
                self.assertEqual((r.returncode, r.stderr), (1, self.NO_BASE), r.stdout)

        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"already up in {tree.resolve()} (pid {pid}, mode default)", r.stderr)

        r = run_rig("cleanup", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"stop pid {pid}", r.stdout)
        deadline = time.monotonic() + 10
        while process.alive(pid):
            self.assertLess(time.monotonic(), deadline, f"pid {pid} still runs")
            time.sleep(0.05)

    def test_worker_cleanup_skips_reused_pid(self):
        tree, pid = self.worker_up()
        record_path = self.state_file.parent / "app.pid"
        record = json.loads(record_path.read_text())
        record_path.write_text(
            json.dumps({**record, "started": "Mon Jan  1 00:00:00 2001"}), encoding="utf-8"
        )
        r = run_rig("cleanup", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"skip pid {pid}: another process has this pid now", r.stdout)
        self.assertTrue(process.alive(pid))

    def test_process_start_time_does_not_change_with_the_timezone(self):
        app = subprocess.Popen(["sleep", "300"], start_new_session=True)
        self.addCleanup(app.wait)
        self.addCleanup(app.kill)
        record_path = self.tmp / "app.pid"
        with mock.patch.dict(os.environ, TZ="Asia/Tokyo"):
            process.record_process(record_path, app.pid, "app")
        record = process.recorded_process(record_path)
        with mock.patch.dict(os.environ, TZ="America/New_York"):
            self.assertTrue(process.is_recorded(record))

    def test_start_time_that_rig_0_4_recorded_in_local_time_still_matches(self):
        app = subprocess.Popen(["sleep", "300"], start_new_session=True)
        self.addCleanup(app.wait)
        self.addCleanup(app.kill)
        with mock.patch.dict(os.environ, TZ="Asia/Tokyo", LC_ALL="C"):
            local = subprocess.run(
                ["ps", "-o", "lstart=", "-p", str(app.pid)],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            self.assertTrue(
                process.is_recorded(process.PidRecord(app.pid, "app", " ".join(local.split())))
            )

    def test_worker_exit_after_ready_fails_up(self):
        tree = self.worker_checkout(
            self.WORKER.replace(
                "import time; print('worker ready', flush=True); time.sleep(600)",
                "print('worker ready', flush=True)",
            )
        )
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("app exited 0", r.stderr)

    def test_worker_exit_soon_after_ready_fails_up(self):
        tree = self.worker_checkout(self.WORKER.replace("time.sleep(600)", "time.sleep(0.3)"))
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("app exited 0 after its ready probes passed", r.stderr)

    def test_ready_polls_start_fast_and_slow_down(self):
        self.worker_checkout()
        cfg = config.load_config(self.tmp / "verify" / "demo")
        plan = mock.Mock(subs={"run": str(self.tmp)})
        proc = mock.Mock(**{"poll.return_value": None})
        failing = [{"started": "no"}] * 6 + [{}]
        waits = {
            "wait_probes": lambda: run_commands.wait_probes(cfg, mock.Mock(), plan),
            "wait_ready": lambda: run_commands.wait_ready(
                cfg, mock.Mock(), proc, plan, mock.Mock()
            ),
        }
        for name, wait in waits.items():
            with (
                self.subTest(name),
                mock.patch.object(run_commands, "not_ready", side_effect=failing),
                mock.patch.object(run_commands.time, "sleep") as sleep,
            ):
                wait()
                self.assertEqual(
                    [c.args[0] for c in sleep.call_args_list], [0.1, 0.2, 0.4, 0.8, 1, 1]
                )

    NO_BASE = (
        "error: the run of demo has no base URL\n"
        "fix: add app = <port> to [ports] in rig.toml, "
        "and base_url if the app does not serve http://127.0.0.1:{port.app}\n"
    )

    TOOL = (
        "ports = { db = 18998 }\n"
        """setup = [{ name = "seed", cmd = ["python3", "-c", "print('seeded')"] }]\n"""
    )

    def test_up_treats_an_empty_compose_project_as_no_compose(self):
        tree = self.worker_checkout('compose = { project = "", file = "c.yml" }\n' + self.TOOL)
        (self.tmp / "verify" / "demo" / "c.yml").write_text("services: {}\n", encoding="utf-8")
        for name in ("up", "cleanup"):
            with self.subTest(name=name):
                r = run_rig(name, cwd=tree, env=self.env)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_tool_run_from_up_to_cleanup(self):
        tree = self.worker_checkout(self.TOOL)
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(r.stdout.startswith("ready mode=default"), r.stdout)
        self.assertIn("seeded", (self.state_file.parent / "seed.log").read_text())
        r = run_rig("doctor", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(r.stdout.startswith("doctor ok tree="), r.stdout)
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"already up in {tree.resolve()} (mode default)", r.stderr)
        r = run_rig("cleanup", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("no app pid", r.stdout)

    def test_failed_doctor_probe_of_a_tool_names_no_app_log(self):
        tree = self.worker_checkout(
            self.TOOL + 'doctor = [{ name = "d", host_cmd = ["echo", "no"], contains = "yes" }]\n'
        )
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = run_rig("doctor", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("doctor probes failed: {'d': 'no\\n'}", r.stderr)
        self.assertNotIn("app.log", r.stderr)

    def test_tool_up_dry_run_lists_setup_only(self):
        tree = self.worker_checkout(self.TOOL)
        r = run_rig("up", "--dry-run", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        run_dir = self.state_file.parent
        self.assertRegex(
            r.stdout, rf"\Aseed: cd {re.escape(str(run_dir))} && python3 -c .*seeded.*\n\Z"
        )

    RUN_TOOL = TOOL + 'env = { FOO = "{port.db}" }\n'

    def rig_run_up(self) -> Path:
        tree = self.worker_checkout(self.RUN_TOOL)
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return tree

    def test_rig_run_env_placeholders_cwd_and_errors(self):
        tree = self.rig_run_up()
        run_dir = self.state_file.parent.resolve()
        for args, stdout in (
            (("--", "sh", "-c", "echo $FOO"), f"{DB_PORT}\n"),
            (("--", "echo", "{tree}", '{"a": 1}'), f'{tree.resolve()} {{"a": 1}}\n'),
            (("--cwd", "{run}", "--", "pwd"), f"{run_dir}\n"),
        ):
            with self.subTest(args=args):
                r = run_rig("run", "p", *args, cwd=tree, env=self.env)
                self.assertEqual((r.returncode, r.stdout), (0, stdout), r.stderr)
        for args, error in (
            (("--", "/nonexistent/x"), "error: run: /nonexistent/x could not start"),
            (
                ("--cwd", "/nonexistent/d", "--", "true"),
                "No such file or directory: /nonexistent/d",
            ),
            (("--timeout", "0", "--", "true"), "error: run --timeout must be more than 0"),
        ):
            with self.subTest(args=args):
                r = run_rig("run", "p", *args, cwd=tree, env=self.env)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn(error, r.stderr)

    def test_rig_run_appends_proof_and_returns_exit_code(self):
        tree = self.rig_run_up()
        r = run_rig(
            "run",
            "seed",
            "--",
            "python3",
            "-c",
            "import sys; print('out'); sys.exit(3)",
            cwd=tree,
            env=self.env,
        )
        self.assertEqual((r.returncode, r.stdout), (3, "out\n"), r.stderr)
        proof = (
            Path(run_rig("info", "evidence", cwd=tree, env=self.env).stdout.strip()) / "seed.txt"
        ).read_text()
        self.assertEqual(
            proof.count("""--- run: python3 -c 'import sys; print('"'"'out'"'"'); sys.exit(3)'"""),
            1,
            proof,
        )
        self.assertEqual(proof.count("out\n"), 1, proof)
        self.assertEqual(proof.count("EXIT: 3"), 1, proof)

    def test_rig_run_dry_run_runs_nothing(self):
        tree = self.worker_checkout(self.RUN_TOOL)
        r = run_rig("run", "p", "--dry-run", "--", "touch", "x", cwd=tree, env=self.env)
        self.assertEqual(
            (r.returncode, r.stdout), (0, f"cd {tree.resolve()} && touch x\n"), r.stderr
        )
        self.assertFalse((tree / "x").exists())
        r = run_rig("run", "p", "--dry-run", "--cwd", "/a b", "--", "ls", cwd=tree, env=self.env)
        self.assertEqual((r.returncode, r.stdout), (0, "cd '/a b' && ls\n"), r.stderr)

    def test_rig_run_needs_up(self):
        tree = self.worker_checkout(self.RUN_TOOL)
        r = run_rig("run", "p", "--", "true", cwd=tree, env=self.env)
        self.assertEqual(
            (r.returncode, r.stderr), (1, "error: no run of demo is up\nfix: rig up\n"), r.stdout
        )

    def test_rig_run_replaces_invalid_utf8(self):
        tree = self.rig_run_up()
        r = run_rig(
            "run",
            "b",
            "--",
            "python3",
            "-c",
            "import sys; sys.stdout.buffer.write(b'\\xffok\\n')",
            cwd=tree,
            env=self.env,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout, "\ufffdok\n")
        proof = (
            Path(run_rig("info", "evidence", cwd=tree, env=self.env).stdout.strip()) / "b.txt"
        ).read_text()
        self.assertIn("\ufffdok\nEXIT: 0\n", proof)

    def test_rig_run_proof_puts_the_exit_on_its_own_line(self):
        tree = self.worker_checkout(self.RUN_TOOL)
        self.write_state_file("UP", None)
        r = run_rig("run", "p", "--", "printf", "foo", cwd=tree, env=self.env)
        self.assertEqual((r.returncode, r.stdout), (0, "foo\n"), r.stderr)
        run_rig("run", "p", "--", "true", cwd=tree, env=self.env)
        args = ("run", "p", "--timeout", "1", "--", "sh", "-c", "printf baz; sleep 30")
        run_rig(*args, cwd=tree, env=self.env)
        lines = [line for line in self.proof("p").splitlines() if not line.startswith("---")]
        self.assertEqual(lines, ["foo", "EXIT: 0", "EXIT: 0", "baz", "TIMEOUT after 1 s"])

    def test_rig_run_signal_exit_uses_shell_code(self):
        tree = self.rig_run_up()
        r = run_rig("run", "s", "--", "sh", "-c", "kill -TERM $$", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 143, r.stdout + r.stderr)
        proof = (
            Path(run_rig("info", "evidence", cwd=tree, env=self.env).stdout.strip()) / "s.txt"
        ).read_text()
        self.assertIn("EXIT: 143\n", proof)

    def test_rig_run_timeout_stops_group(self):
        tree = self.rig_run_up()
        run_dir = self.state_file.parent
        r = run_rig(
            "run",
            "t",
            "--timeout",
            "1",
            "--cwd",
            "{run}",
            "--",
            "sh",
            "-c",
            "sleep 30 & echo $! > child.pid; wait",
            cwd=tree,
            env=self.env,
        )
        child = int((run_dir / "child.pid").read_text())
        self.addCleanup(kill_quietly, child)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("error: run timed out after 1 s", r.stderr)
        proof = (
            Path(run_rig("info", "evidence", cwd=tree, env=self.env).stdout.strip()) / "t.txt"
        ).read_text()
        self.assertIn("TIMEOUT after 1 s", proof)
        deadline = time.monotonic() + 12
        while process.alive(child) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertFalse(process.alive(child))

    def test_rig_run_returns_when_command_exits(self):
        tree = self.rig_run_up()
        run_dir = self.state_file.parent
        start = time.monotonic()
        r = run_rig(
            "run",
            "bg",
            "--timeout",
            "30",
            "--cwd",
            "{run}",
            "--",
            "sh",
            "-c",
            "sleep 30 & echo $! > child.pid; echo done",
            cwd=tree,
            env=self.env,
        )
        elapsed = time.monotonic() - start
        child = int((run_dir / "child.pid").read_text())
        self.addCleanup(kill_quietly, child)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout, "done\n")
        self.assertLess(elapsed, HANG_LIMIT)
        proof = (
            Path(run_rig("info", "evidence", cwd=tree, env=self.env).stdout.strip()) / "bg.txt"
        ).read_text()
        self.assertIn("done\nEXIT: 0\n", proof)
        self.assertFalse(process.alive(child))

    def test_rig_run_with_escaped_output_holder(self):
        tree = self.rig_run_up()
        pid_file = self.state_file.parent / "esc.pid"
        escape = (
            'import os,time; os.setsid(); open("esc.pid","w").write(str(os.getpid())); '
            "time.sleep(60)"
        )
        start = time.monotonic()
        r = run_rig(
            "run",
            "t",
            "--timeout",
            "30",
            "--cwd",
            "{run}",
            "--",
            "sh",
            "-c",
            f"python3 -c '{escape}' & sleep 1; exit 0",
            cwd=tree,
            env=self.env,
        )
        elapsed = time.monotonic() - start
        deadline = time.monotonic() + 5
        while not pid_file.is_file() and time.monotonic() < deadline:
            time.sleep(0.1)
        self.addCleanup(kill_quietly, int(pid_file.read_text()))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertLess(elapsed, HANG_LIMIT)
        proof = (
            Path(run_rig("info", "evidence", cwd=tree, env=self.env).stdout.strip()) / "t.txt"
        ).read_text()
        self.assertIn(
            "<output held open by a process outside the run's process group>\nEXIT: 0\n", proof
        )

    def test_rig_run_interrupt_ends_with_an_escaped_output_holder(self):
        tree = self.rig_run_up()
        pid_file = self.state_file.parent / "esc.pid"
        escape = (
            'import os,time; os.setsid(); open("esc.pid","w").write(str(os.getpid())); '
            "time.sleep(60)"
        )
        argv = ["run", "t", "--cwd", "{run}", "--", "sh", "-c", f"python3 -c '{escape}' & sleep 60"]
        # A shell starts a background job with SIGINT ignored, and rig would inherit that.
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous)
        rig = subprocess.Popen(
            [*rig_cmd(), *argv],
            cwd=tree,
            env=rig_env(self.env),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(kill_quietly, rig.pid)
        deadline = time.monotonic() + 10
        while not pid_file.is_file() or not pid_file.read_text():
            self.assertLess(time.monotonic(), deadline, "the escaped child did not start")
            time.sleep(0.1)
        self.addCleanup(kill_quietly, int(pid_file.read_text()))
        rig.send_signal(signal.SIGINT)
        try:
            rig.wait(timeout=HANG_LIMIT)
        except subprocess.TimeoutExpired:
            self.fail("rig run did not end after an interrupt")

    HOST_CMD = (
        TOOL + 'env = { GREETING = "hi-{port.db}" }\n'
        'ready = { name = "env", host_cmd = ["sh", "-c", "echo $GREETING"], '
        'contains = "hi-18998" }\n'
    )

    def test_host_cmd_probe_gets_app_env(self):
        tree = self.worker_checkout(self.HOST_CMD)
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_check_host_cmd_needs_no_compose(self):
        tree = self.worker_checkout(self.HOST_CMD)
        r = run_rig("check", cwd=tree, env=self.env)
        self.assertEqual(r.stdout, "ok demo\n", r.stderr)

    def test_host_cmd_probe_missing_binary_fails_probe(self):
        tree = self.worker_checkout(
            self.TOOL
            + (
                'ready = { name = "bin", host_cmd = ["/nonexistent/x"], contains = "ready", '
                "timeout = 2 }\n"
            )
        )
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("No such file or directory", r.stderr)
        self.assertIn("not ready after 2s, failing: {'bin':", r.stderr)

    def test_host_cmd_probe_timeout_stops_its_group(self):
        tree = self.worker_checkout(
            self.TOOL + 'ready = { name = "h", host_cmd = ["sh", "-c", '
            '"sleep 30 & echo $! > host.pid; wait"], contains = "ok", timeout = 2 }\n'
        )
        r = run_rig("up", cwd=tree, env=self.env)
        child = int((tree / "host.pid").read_text())
        self.addCleanup(kill_quietly, child)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        deadline = time.monotonic() + 12
        while process.alive(child) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertFalse(process.alive(child))

    def test_host_cmd_probe_gets_no_stdin(self):
        tree = self.worker_checkout(
            self.TOOL + 'ready = { name = "h", host_cmd = ["sh", "-c", "read x || echo eof"], '
            'contains = "eof", timeout = 3 }\n'
        )
        self.addCleanup(run_rig, "cleanup", cwd=tree, env=self.env)
        read_end, write_end = os.pipe()
        self.addCleanup(os.close, write_end)
        r = subprocess.run(
            [*rig_cmd(), "up"],
            check=False,
            cwd=tree,
            env=rig_env(self.env),
            stdin=read_end,
            capture_output=True,
            text=True,
        )
        os.close(read_end)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_check_names_bad_ports_type(self):
        tree = self.demo_checkout(replace={"ports = { app = 18999 }": "ports = 5"})
        r = run_rig("check", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("error:", r.stderr)
        self.assertIn("ports", r.stderr)

    REMOTE_DB = 'env = { DATABASE_URL = "postgresql://u:p@db.example.com:5432/x" }\n'

    def check_problems(self, toml: str, compose: str = "") -> list[str]:
        """Run the config checks in this process, on a skill dir and a tree that hold every file."""
        with tempfile.TemporaryDirectory(dir=self.tmp) as d:
            skill, tree = Path(d, "demo"), Path(d, "tree")
            (tree / "venv").mkdir(parents=True)
            skill.mkdir()
            (skill / "rig.toml").write_text(toml, encoding="utf-8")
            (skill / "serve.py").write_text("", encoding="utf-8")
            (skill / "broker.py").write_text("", encoding="utf-8")
            (skill / "compose.yaml").write_text(compose, encoding="utf-8")
            try:
                cfg = config.load_config(skill)
            except errors.ConfigError as e:
                return [e.msg]
            where = checkout.Checkout(tree, "demo", "main", "abc1234")
            return validate.check_config(cfg, where, lanes.Lane("demo", "main"))

    def full(self, old: str = "", new: str = "") -> str:
        text = self.PORTS + self.FULL
        self.assertIn(old, text)
        return text.replace(old, new) if old else text

    def test_check_names_the_one_problem(self):
        demo = (DEMO / "rig.toml").read_text(encoding="utf-8")
        full, ready = self.full, "timeout = 5 }\ndoctor"
        worker, base = self.WORKER, 'doctor = [{ name = "h", url = "%s", contains = "x" }]\n'
        log_probe = 'ready = { name = "s", log = "app.log", contains = "x" }\n'
        no_app = "ready: probe s reads app.log, and no app runs (add app to rig.toml)"
        db_url = 'env = { DATABASE_URL = "postgresql://u:p@%s" }\n'
        driver_url = db_url.replace("postgresql", "postgresql+psycopg2")
        for name, toml, expected in (
            ("unknown key", demo.replace('name = "http"', 'name = "http", cwdd = "x"'), "cwdd"),
            ("unknown top key", demo + 'bogus = "x"\n', "bogus"),
            ("missing key", demo + 'setup = [ { cmd = ["true"] } ]\n', "setup[0].name"),
            ("placeholder", demo.replace("{port.app}", "{port.nope}"), "port.nope"),
            ("remote host", demo + db_url % "db.example.com:5432/x", "db.example.com"),
            ("host list", demo + db_url % "127.0.0.1,db.example.com:5432/x", "db.example.com"),
            ("host query", demo + db_url % "127.0.0.1/x?host=db.example.com", "db.example.com"),
            ("hostaddr", demo + db_url % "localhost/x?hostaddr=10.1.2.3", "10.1.2.3"),
            (
                "host query of a driver URL",
                demo + driver_url % "127.0.0.1/x?host=db.example.com:5432",
                "host db.example.com is not local",
            ),
            (
                "host list of a driver URL",
                demo + driver_url % "127.0.0.1,db.example.com/x",
                "host db.example.com is not local",
            ),
            ("bad url", demo + 'env = { X = "http://[::1" }\n', "env.X: URL http://[::1 does not"),
            ("ipv6 url", demo + 'env = { X = "http://u@[::1]:80/" }\n', "host ::1 is not local"),
            ("url with only a port", demo + 'env = { X = "tcp://:80/x" }\n', "host (none)"),
            ("http url without host", demo + 'env = { X = "http:///x.com" }\n', "host (none)"),
            ("empty setup cmd", demo + 'setup = [{ name = "s", cmd = [] }]\n', "setup[0].cmd must"),
            ("empty deps", demo + 'deps = { check = [], sync = ["x"] }\n', "deps.check must"),
            ("empty header_cmd", demo + "call = { header_cmd = [] }\n", "call.header_cmd must"),
            (
                "empty host_cmd",
                self.TOOL + 'doctor = [{ name = "h", host_cmd = [], contains = "x" }]\n',
                "doctor[0].host_cmd must hold a command",
            ),
            ("negative ready", full(ready, "timeout = -5 }\ndoctor"), "ready.timeout must be"),
            ("negative settle", demo + "settle_timeout = -3\n", "settle_timeout must be"),
            ("no settle time", demo + "settle_timeout = 0\n", "settle_timeout must be"),
            *(
                (
                    f"port {port} with max_runs {runs}",
                    self.TOOL.replace("18998", port) + f"max_runs = {runs}\n",
                    f"ports.db must be an integer from 1 to 65535, got {port}",
                )
                for port, runs in (("-5", 1), ("0", 1), ("0", 4), ("70000", 1))
            ),
            (
                "setup name with a slash",
                demo + 'setup = [{ name = "db/migrate", cmd = ["true"] }]\n',
                "setup[0].name: db/migrate holds a /",
            ),
            (
                "compose probe with an empty project",
                'compose = { project = "", file = "compose.yaml" }\n'
                + 'doctor = [{ name = "h", cmd = ["ps"], contains = "x" }]\n',
                "doctor[0]: probe h has a cmd, which needs compose, and rig.toml has none",
            ),
            (
                "openapi without a slash",
                demo + 'openapi = "openapi.json"\n',
                "openapi: openapi.json must start with /, it is appended to the base URL",
            ),
            ("ready type", demo + "ready = 5\n", "a table or an array of tables"),
            (
                "two probe kinds",
                demo + 'ready = { name = "up", url = "http://x", log = "a", contains = "x" }\n',
                "rig.toml: ready needs exactly one of url, cmd, host_cmd and log",
            ),
            (
                "timeout in ready array",
                full(ready, "timeout = 5 }]\ndoctor").replace("ready = {", "ready = [{"),
                "ready[0].timeout",
            ),
            (
                "timeout in doctor",
                full('contains = "\\"/items/{item_id}\\""', 'contains = "x", timeout = 5'),
                "doctor[0].timeout",
            ),
            ("skill file", full('broker.py", "publish', 'nope.py", "publish'), "nope.py"),
            (
                "skill file in a value",
                demo + 'env = { X = "{tree}:{skill}/no.py:a" }\n',
                "/no.py d",
            ),
            ("compose file", full('file = "compose.yaml"', 'file = "gone.yaml"'), "gone.yaml"),
            (
                "placeholder in compose.file",
                full('file = "compose.yaml"', 'file = "compose-{mode}.yaml"'),
                "/compose-{mode}.yaml does not exist",
            ),
            ("mode", full('default_mode = "real"', 'default_mode = "nope"'), "default_mode"),
            ("same port", full("db = 18998", "db = 18999"), "18999"),
            ("settle", demo + 'settle_queues = ["demo.created"]\n', "settle_queues"),
            ("no runs", demo + "max_runs = 0\n", "max_runs must be an integer of 1 or more"),
            (
                "port overflow",
                demo.replace("18999", "65000") + "max_runs = 2\n",
                "port 66000 of slot 1 is above 65535",
            ),
            (
                "port spread",
                demo.replace("app = 18999", "app = 18999, pg = 20500") + "max_runs = 2\n",
                "ports span 1501, must be under 1000",
            ),
            (
                "worker without ready",
                demo.replace("{ app = 18999 }", "{ api = 18999 }").replace("port.app", "port.api"),
                "ready: an app without ports.app needs a ready probe, for example a log probe",
            ),
            (
                "base without port",
                worker + base % "{base}/h",
                "doctor[0].url: {base} needs ports.app or base_url in rig.toml",
            ),
            ("base and unknown", worker + base % "{base}/{nope}", "nope"),
            (
                "log path",
                worker.replace('log = "app.log"', 'log = "../x.log"'),
                "rig.toml: ready.log must be a file name in the run dir, got '../x.log'",
            ),
            ("log without app", self.TOOL + log_probe, no_app),
            (
                "log without app in the default mode",
                self.TOOL + log_probe + "[modes.default]\n[modes.full]\n"
                """app = { name = "w", cmd = ["python3", "-c", "print('x')"] }\n""",
                no_app,
            ),
        ):
            with self.subTest(name):
                problems = self.check_problems(toml)
                self.assertEqual(len(problems), 1, problems)
                self.assertIn(expected, problems[0])

    def test_check_names_the_compose_problem(self):
        two_runs = "max_runs = 2\n" + self.full()
        port = 'services:\n  db:\n    ports:\n      - "127.0.0.1:%s:5432"\n'
        for compose, expected in (
            (port % "18332", "compose.yaml: host port 18332 is fixed"),
            (
                port % "${VERIFY_PG_PORT:-18998}",
                "VERIFY_PG_PORT is not set by rig (rig sets VERIFY_APP_PORT, VERIFY_DB_PORT)",
            ),
            ("services:\n  db:\n    container_name: db\n", "compose.yaml: container_name"),
        ):
            with self.subTest(expected):
                problems = self.check_problems(two_runs, compose)
                self.assertEqual(len(problems), 1, problems)
                self.assertIn(expected, problems[0])
        self.assertEqual(self.check_problems(two_runs, port % "${VERIFY_DB_PORT:-18332}"), [])
        self.assertEqual(self.check_problems("max_runs = 1\n" + self.full(), port % "18332"), [])

    def test_check_accepts_a_valid_config(self):
        demo = (DEMO / "rig.toml").read_text(encoding="utf-8")
        hosts = "postgresql://u@127.0.0.1,localhost:5432/x?host=/tmp"
        slash = 'base_url = "http://127.0.0.1:{port.app}/"\nopenapi = "openapi.json"\n'
        self.assertEqual(self.check_problems(demo + slash), [])
        every_key = (
            'max_runs = 2\napp = { name = "a", cmd = ["true"] }\n'
            'deps = { check = ["true"], sync = ["true"] }\n' + self.full()
        )
        self.assertEqual(set(tomllib.loads(every_key)), config.TOP_KEYS)
        self.assertEqual(self.check_problems(every_key), [])
        for url in (
            hosts,
            "postgresql+psycopg://u:p@127.0.0.1/x?host=127.0.0.1:5432",
            "postgresql:///x?host=/tmp",
            "sqlite:///{run}/x.db",
            "file:///tmp/a",
        ):
            with self.subTest(url=url):
                toml = demo + f'env = {{ DATABASE_URL = "{url}" }}\n'
                self.assertEqual(self.check_problems(toml), [])
        for value in ("{skill}:{tree}", "--c={skill}/rig.toml", "cat {skill}/serve.py; ls"):
            with self.subTest(value=value):
                self.assertEqual(self.check_problems(demo + f'env = {{ X = "{value}" }}\n'), [])

    def test_load_config_reads_both_ready_shapes(self):
        one = 'ready = { name = "health", url = "{base}/ht", contains = "OK", timeout = 5 }'
        two = (
            'ready = [ { name = "health", url = "{base}/ht", contains = "OK" }, '
            '{ name = "queue", cmd = ["exec", "-T", "db", "true"], contains = "" } ]'
        )
        for toml, names, timeout in (
            (self.full(), ["health"], 5),
            (self.full(one, two), ["health", "queue"], 60),
        ):
            with self.subTest(names=names):
                self.assertEqual(self.check_problems(toml), [])
                (self.tmp / "rig.toml").write_text(toml, encoding="utf-8")
                cfg = config.load_config(self.tmp)
                self.assertEqual([p.name for p in cfg.ready], names)
                self.assertEqual(cfg.ready_timeout, timeout)

    def test_check_rejects_cmd_probe_without_compose(self):
        tree = self.demo_checkout(
            'ready = { name = "proc", cmd = ["echo", "ok"], contains = "ok" }\n'
        )
        r = run_rig("check", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("ready[0]", r.stderr)
        self.assertIn("compose", r.stderr)

    def test_check_json_lists_problems(self):
        tree = self.demo_checkout(self.REMOTE_DB)
        r = run_rig("check", "--json", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn('"problems"', r.stdout)
        data = json.loads(r.stdout)
        self.assertEqual((data["repo"], data["ok"], len(data["problems"])), ("demo", False, 1))
        self.assertIn("DATABASE_URL", data["problems"][0])
        self.assertIn("db.example.com", data["problems"][0])

    def test_up_runs_check_first(self):
        tree = self.demo_checkout(self.REMOTE_DB)
        log = self.tmp / "docker.log"
        r = run_rig("up", cwd=tree, env={**self.env, "FAKE_DOCKER_LOG": str(log)})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("DATABASE_URL", r.stderr)
        self.assertIn("db.example.com", r.stderr)
        self.assertEqual(log.read_text() if log.exists() else "", "")
        self.assertFalse((self.tmp / "cache" / "demo" / "run" / "state.json").exists())

    def test_check_passes_demo(self):
        tree = self.demo_checkout()
        r = run_rig("check", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.strip(), "ok demo")
        r = run_rig("check", "--json", cwd=tree, env=self.env)
        self.assertEqual(json.loads(r.stdout), {"repo": "demo", "ok": True, "problems": []})

    FULL = """venv = "venv"
base_url = "http://127.0.0.1:{port.app}"
openapi = "/openapi.json"
compose = { project = "verify-demo", file = "compose.yaml", services = ["db"] }
env = { PYTHONPATH = "{tree}", DATABASE_URL = "postgresql://u:p@localhost:{port.db}/x" }
setup = [ { name = "migrate", cmd = ["{venv}/bin/python", "-c", "pass"], cwd = "{tree}" } ]
ready = { name = "health", url = "{base}/ht", contains = "OK", timeout = 5 }
doctor = [
  { name = "routes", url = "{base}/openapi.json", contains = "\\"/items/{item_id}\\"" },
  { name = "queue", cmd = ["exec", "-T", "db", "true"], contains = "" },
]
default_mode = "real"
db = { name = "psql", cmd = ["exec", "-T", "db", "psql", "-c"] }
publish = { name = "broker", cmd = ["{venv}/bin/python", "{skill}/broker.py", "publish"] }
queues = { name = "list", cmd = ["exec", "-T", "db", "true"] }
settle_queues = ["demo.created"]
settle_timeout = 5
call = { header_cmd = ["{skill}/broker.py", "{mode}"] }

[modes.real]
env = { AUDIENCES = '["http://127.0.0.1:{port.app}"]' }

[modes.closed]
env = { AUDIENCES = false }

[modes.fake]
app = { name = "fake", cmd = ["{venv}/bin/python", "{skill}/broker.py"] }
"""

    PORTS = "ports = { app = 18999, db = 18998 }\n"

    def full_checkout(self, extra: str = "", replace: dict[str, str] | None = None) -> Path:
        text = self.FULL
        for old, new in (replace or {}).items():
            text = text.replace(old, new)
        tree = self.demo_checkout(
            text + extra, replace={"{ app = 18999 }": "{ app = 18999, db = 18998 }"}
        )
        (tree / "venv").mkdir()
        (self.tmp / "verify" / "demo" / "broker.py").write_text("", encoding="utf-8")
        (self.tmp / "verify" / "demo" / "compose.yaml").write_text("", encoding="utf-8")
        return tree

    def fake_poetry(self, body: str) -> dict[str, str]:
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        poetry = bin_dir / "poetry"
        poetry.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        poetry.chmod(0o755)
        return {**self.env, "PATH": f"{bin_dir}{os.pathsep}{self.env['PATH']}"}

    def test_check_names_venv_when_poetry_has_none(self):
        tree = self.full_checkout(replace={'venv = "venv"': 'venv = "poetry"'})
        env = self.fake_poetry("echo 'no env' >&2; exit 1")
        r = run_rig("check", cwd=tree, env=env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("found no venv: no env", r.stderr)
        self.assertIn("run 'poetry sync'", r.stderr)

    def test_check_names_missing_poetry_venv_dir(self):
        tree = self.full_checkout(replace={'venv = "venv"': 'venv = "poetry"'})
        env = self.fake_poetry(f"echo {self.tmp}/pvenv-gone")
        r = run_rig("check", cwd=tree, env=env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("pvenv-gone", r.stderr)

    def test_check_names_fix_when_poetry_is_missing(self):
        tree = self.full_checkout(replace={'venv = "venv"': 'venv = "poetry"'})
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "python3").symlink_to(sys.executable)
        (bin_dir / "git").symlink_to(shutil.which("git"))
        r = run_rig("check", cwd=tree, env={**self.env, "PATH": str(bin_dir)})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("install poetry", r.stderr)

    def test_a_removed_checkout_is_not_a_missing_poetry(self):
        env = self.fake_poetry("echo /unused")
        with (
            mock.patch.dict(os.environ, env),
            self.assertRaisesRegex(errors.ConfigError, "the checkout .*/wt/gone does not exist"),
        ):
            context.venv_path("poetry", self.tmp / "wt" / "gone", None)

    def test_check_reads_host_port_after_ip_prefix(self):
        problems = validate.compose_problems(
            "compose.yaml", 'services:\n  db:\n    ports:\n      - "10.0.0.12:18332:5432"\n', set()
        )
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("host port 18332 is fixed", problems[0])

    def test_check_reads_ipv6_and_range_host_ports(self):
        compose = (
            'services:\n  db:\n    ports:\n      - "[::1]:18332:5432"\n'
            '      - "18000-18010:8000-8010"\n'
        )
        problems = validate.compose_problems("compose.yaml", compose, set())
        self.assertEqual(
            [p.split(" is fixed")[0] for p in problems],
            ["compose.yaml: host port 18332", "compose.yaml: host port 18000"],
        )

    def test_check_skips_port_var_in_comment(self):
        compose = (
            'services:\n  db:\n    ports:\n      # old: "${VERIFY_PG_PORT:-18332}:5432"\n'
            '      - "127.0.0.1:${VERIFY_DB_PORT:-18332}:5432"\n'
        )
        self.assertEqual(
            validate.compose_problems(
                "compose.yaml", compose, {"VERIFY_APP_PORT", "VERIFY_DB_PORT"}
            ),
            [],
        )

    def test_rig_repo_expands_home(self):
        self.demo_checkout()
        env = {**self.env, "HOME": str(self.tmp), "RIG_REPO": "~/demo"}
        r = run_rig("check", cwd=self.outside, env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.strip(), "ok demo")

    def test_roots_are_absolute(self):
        for root, name, default in (
            (config.verify_root, "RIG_VERIFY_DIR", "~/.agents/verify"),
            (config.cache_root, "RIG_CACHE_DIR", "~/.cache/rig"),
        ):
            for value, expected in (("rel", Path.cwd() / "rel"), ("", Path(default).expanduser())):
                with (
                    self.subTest(name=name, value=value),
                    mock.patch.dict(os.environ, {name: value}),
                ):
                    self.assertEqual(root(), expected)

    def test_load_config_names_a_file_that_is_not_utf8(self):
        (self.tmp / "rig.toml").write_bytes(b'venv = "\xff"\n')
        with self.assertRaises(errors.ConfigError) as caught:
            config.load_config(self.tmp)
        self.assertIn(f"{self.tmp / 'rig.toml'}: 'utf-8' codec", caught.exception.msg)

    def test_expand_unknown_name_raises_config_error(self):
        self.assertEqual(config.expand("{port.app}/x", {"port.app": "18999"}), "18999/x")
        with self.assertRaises(errors.ConfigError):
            config.expand("{nope}", {"port.app": "18999"})

    RUN = (
        'compose = { project = "verify-demo", file = "compose.yaml" }\n'
        'ready = { name = "listing", url = "{base}/", contains = "Directory listing", '
        "timeout = 10 }\n"
        'doctor = [ { name = "listing", url = "{base}/", contains = "Directory listing" } ]\n'
    )

    def run_checkout(self, extra: str = "", replace: dict[str, str] | None = None) -> Path:
        text = self.RUN + extra
        for old, new in (replace or {}).items():
            text = text.replace(old, new)
        tree = self.demo_checkout(text)
        (self.tmp / "verify" / "demo" / "compose.yaml").write_text("", encoding="utf-8")
        self.docker_log = self.tmp / "docker.log"
        self.env["FAKE_DOCKER_LOG"] = str(self.docker_log)
        self.addCleanup(run_rig, "cleanup", cwd=tree, env=self.env)
        return tree

    @property
    def state_file(self) -> Path:
        return self.tmp / "cache" / "demo" / "run" / "state.json"

    def make_worktree(self, tree: Path, name: str) -> Path:
        path = self.tmp / "wt" / name
        subprocess.run(
            ["git", "-C", str(tree), "worktree", "add", "-q", str(path), "-b", f"wt-{name}"],
            check=True,
        )
        self.addCleanup(run_rig, "cleanup", cwd=path, env=self.env)
        return path

    def test_lane_name_comes_from_the_worktree_or_the_flag(self):
        main = self.demo_checkout()
        plus = self.make_worktree(main, "feat+lanes")
        named_main = self.make_worktree(main, "main")
        latest = self.make_worktree(main, "latest")
        cache = self.tmp / "cache" / "demo"
        for tree, flags, lane, run_dir in (
            (main, (), "main", cache / "run"),
            (main, ("--lane", "x"), "x", cache / "lanes" / "x" / "run"),
            (plus, (), "feat+lanes", cache / "lanes" / "feat+lanes" / "run"),
            (latest, (), "latest", cache / "lanes" / "latest" / "run"),
            (main, ("--lane", "lanes"), "lanes", cache / "lanes" / "lanes" / "run"),
            (named_main, ("--lane", "m2"), "m2", cache / "lanes" / "m2" / "run"),
        ):
            with self.subTest(tree=tree.name, flags=flags):
                r = run_rig("info", "--json", *flags, cwd=tree, env=self.env)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                data = json.loads(r.stdout)
                self.assertEqual((data["lane"], data["run"]), (lane, str(run_dir)), r.stderr)
        for tree, flags, code, text in (
            (named_main, (), 1, "pass --lane NAME"),
            (main, ("--lane", "../x"), 2, "must be one dir name"),
        ):
            with self.subTest(text):
                r = run_rig("info", *flags, cwd=tree, env=self.env)
                self.assertEqual(r.returncode, code, r.stdout + r.stderr)
                self.assertIn(text, r.stderr)

    def test_checkout_ignores_the_repo_of_a_git_hook(self):
        tree = make_checkout(self.tmp, "demo")
        other = make_checkout(self.tmp, "other")
        with mock.patch.dict(os.environ, GIT_DIR=str(other / ".git")):
            self.assertEqual(checkout.resolve_checkout(tree, None).repo, "demo")

    def test_lane_name_survives_worktree_move(self):
        tree = self.demo_checkout()
        subprocess.run(
            [
                "git",
                "-C",
                str(tree),
                "worktree",
                "add",
                "-q",
                str(self.tmp / "wt" / "x"),
                "-b",
                "wt-x",
            ],
            check=True,
        )
        moved = self.tmp / "wt" / "moved"
        subprocess.run(
            ["git", "-C", str(tree), "worktree", "move", str(self.tmp / "wt" / "x"), str(moved)],
            check=True,
        )
        r = run_rig("info", "lane", cwd=moved, env=self.env)
        self.assertEqual(r.stdout.strip(), "x", r.stderr)

    def test_evidence_latest_is_per_lane(self):
        lane_a = self.make_worktree(self.run_checkout(), "lane-a")
        r = run_rig("up", "--run", "r1", cwd=lane_a, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        evidence = self.tmp / "cache" / "demo" / "lanes" / "lane-a" / "evidence"
        self.assertEqual((evidence / "latest").resolve(), (evidence / "r1").resolve())
        self.assertFalse((self.tmp / "cache" / "demo" / "evidence" / "latest").exists())

    def test_logs_reads_lane_run_dir(self):
        lane_a = self.make_worktree(
            self.run_checkout('env = { PYTHONUNBUFFERED = "1" }\n'), "lane-a"
        )
        r = run_rig("up", cwd=lane_a, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(
            (self.tmp / "cache" / "demo" / "lanes" / "lane-a" / "run" / "app.log").is_file()
        )
        r = run_rig("logs", cwd=lane_a, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Serving HTTP", r.stdout)

    def test_domain_imports_nothing_that_does_io(self):
        pure = {"__future__", "dataclasses", "enum", "pathlib", "typing", "rig.errors"}
        for path in (ROOT / "src" / "rig" / "domain").glob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    names = {alias.name for alias in node.names}
                elif isinstance(node, ast.ImportFrom):
                    names = {node.module}
                else:
                    continue
                extra = {n for n in names - pure if not n.startswith("rig.domain.")}
                with self.subTest(module=path.name, line=node.lineno):
                    self.assertEqual(extra, set())

    def test_app_shape_table(self):
        step = app_domain.Step("app", ("serve",))
        self.assertIs(app_domain.app_shape(None, {}), app_domain.AppShape.TOOL)
        self.assertIs(app_domain.app_shape(step, {"app": 1}), app_domain.AppShape.SERVER)
        self.assertIs(app_domain.app_shape(step, {"db": 1}), app_domain.AppShape.WORKER)

    def read_changed_state(self, **changes: object) -> run_domain.RunState:
        """Read an old state file (no lane, slot, shape or compose keys) with some keys changed."""
        self.write_state_file("UP", 99999)
        state = json.loads(self.state_file.read_text())
        self.state_file.write_text(json.dumps({**state, **changes}), encoding="utf-8")
        with mock.patch.dict(os.environ, self.env):
            return lanes.read_state(lanes.Lane("demo", "main"))

    def test_read_state_of_an_old_file(self):
        state = self.read_changed_state()
        self.assertEqual((state.lane, state.slot, state.compose_project), ("main", 0, None))
        self.assertIs(state.shape, app_domain.AppShape.SERVER)

    def test_read_state_optional_parts(self):
        state = self.read_changed_state(shape="worker", ports={"db": 18998})
        self.assertIs(state.shape, app_domain.AppShape.WORKER)
        failure = {"step": "compose up", "exit_code": 1, "error": "x", "log": None}
        state = self.read_changed_state(phase="FAILED", pid=None, failure=failure)
        self.assertEqual(state.failure.step, "compose up")

    def test_read_state_names_the_bad_part(self):
        for changes, text in (
            ({"shape": "tool"}, "a run with no app has no pid"),
            ({"ports": {"db": 18998}}, "has no integer app port"),
            ({"shape": "worker", "ports": {"db": "x"}}, "is not a table of integer ports"),
        ):
            with self.subTest(text), self.assertRaisesRegex(errors.StateError, text):
                self.read_changed_state(**changes)

    def test_each_shape_reads_back_what_it_wrote(self):
        lane = lanes.Lane("demo", "main")
        fields = dataclasses.asdict(self.run_state(run_domain.Phase.UP))
        fields = {**fields, "phase": run_domain.Phase.UP}
        del fields["pid"]
        states = [
            run_domain.ServerRun(**fields, pid=7),
            run_domain.WorkerRun(**{**fields, "ports": {}, "base": None}, pid=7),
            run_domain.ToolRun(**{**fields, "ports": {}, "base": None}),
        ]
        self.assertEqual([type(s) for s in states], list(run_domain.RUN_TYPES.values()))
        for state in states:
            with self.subTest(state.shape), mock.patch.dict(os.environ, self.env):
                lanes.write_state(lane, state)
                self.assertEqual(json.loads(lane.state_path.read_text())["pid"], state.pid)
                self.assertEqual(lanes.read_state(lane), state)

    def test_state_that_is_not_an_object_is_a_state_error(self):
        tree = self.demo_checkout()
        self.write_state_file("UP", None)
        self.state_file.write_text("[]", encoding="utf-8")
        r = run_rig("doctor", cwd=tree, env=self.env)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("is not a run state", r.stderr)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)

    def test_cleanup_uses_compose_project_from_state(self):
        tree = self.run_checkout()
        self.env["FAKE_DOCKER_PS"] = "abc123"
        self.write_state_file("FAILED", None)
        state = json.loads(self.state_file.read_text())
        old_file = str(self.tmp / "verify" / "demo" / "compose.yaml")
        self.state_file.write_text(
            json.dumps({**state, "compose_project": "verify-demo-old", "compose_file": old_file}),
            encoding="utf-8",
        )
        r = run_rig("cleanup", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("-p verify-demo-old", self.docker_log.read_text())

    def test_cleanup_reads_state_that_up_wrote_before_the_lock(self):
        tree = self.run_checkout()
        self.write_state_file("FAILED", None)
        state = {
            **json.loads(self.state_file.read_text()),
            "compose_project": "verify-demo-raced",
            "compose_file": str(self.tmp / "verify" / "demo" / "compose.yaml"),
        }
        self.state_file.unlink()
        launcher = (
            "import fcntl, json, runpy, sys\nfrom pathlib import Path\nfrom unittest import mock\n"
            f"sys.path.insert(0, {str(ROOT / 'src')!r})\n"
            'sys.argv[0] = "rig"\n'
            "real = fcntl.flock\n"
            "def flock(f, op):\n"
            "    if op & fcntl.LOCK_EX:\n"
            f"        Path({str(self.state_file)!r}).write_text({json.dumps(state)!r}, "
            'encoding="utf-8")\n'
            "    return real(f, op)\n"
            'with mock.patch.object(fcntl, "flock", flock):\n'
            '    runpy.run_module("rig", run_name="__main__")\n'
        )
        r = subprocess.run(
            [sys.executable, "-c", launcher, "cleanup", "--dry-run"],
            check=False,
            cwd=tree,
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("-p verify-demo-raced", r.stdout)

    def slot_config(self):
        self.demo_checkout(
            'compose = { project = "verify-demo", file = "compose.yaml" }\n',
            replace={"ports = { app = 18999 }": "ports = { app = 18999, pg = 18432 }"},
        )
        return config.load_config(self.tmp / "verify" / "demo")

    def test_slot_ports_adds_stride(self):
        cfg = self.slot_config()
        self.assertEqual(slots_domain.slot_ports(cfg, 2), {"app": APP_PORT + 2000, "pg": 20432})
        self.assertEqual(slots_domain.slot_ports(cfg, 0), {"app": APP_PORT, "pg": 18432})

    def test_slot_project_suffix(self):
        cfg = self.slot_config()
        self.assertEqual(slots_domain.slot_project(cfg, 0), "verify-demo")
        self.assertEqual(slots_domain.slot_project(cfg, 2), "verify-demo-2")

    def test_slot_project_is_none_without_a_project(self):
        base = self.slot_config()
        for project in (None, ""):
            cfg = dataclasses.replace(base, compose_project=project)
            with self.subTest(project=project):
                self.assertIsNone(slots_domain.slot_project(cfg, 0))
                self.assertIsNone(slots_domain.slot_project(cfg, 1))

    def test_lease_slot_picks_lowest_free(self):
        Lease = slots_domain.Lease
        self.assertEqual(
            slots_domain.lease_slot([Lease("a", 0, True, "t1"), Lease("b", 2, True, "t2")], 4),
            (1, None),
        )
        self.assertIsNone(slots_domain.lease_slot([Lease("a", 0, True, "t1")], 1))
        self.assertEqual(
            slots_domain.lease_slot([Lease("a", 0, False, "t1"), Lease("b", 1, False, "t0")], 2),
            (1, Lease("b", 1, False, "t0")),
        )

    def test_max_runs_error_names_only_live_lanes(self):
        self.demo_checkout()
        cfg = config.load_config(self.tmp / "verify" / "demo")
        leases = [slots_domain.Lease("a", 0, True, ""), slots_domain.Lease("c", 2, False, "")]
        self.assertIn("(up lanes: a)", slots_domain.max_runs_reached(cfg, leases).msg)

    def test_lease_slot_counts_live_lanes_above_lowered_max_runs(self):
        Lease = slots_domain.Lease
        self.assertIsNone(
            slots_domain.lease_slot([Lease("c", 2, True, "t1"), Lease("d", 3, True, "t2")], 2)
        )
        self.assertEqual(
            slots_domain.lease_slot([Lease("c", 2, True, "t1"), Lease("x", 0, False, "t0")], 2),
            (1, None),
        )
        self.assertIsNone(
            slots_domain.lease_slot(
                [Lease("c", 0, True, "t1"), Lease("d", 1, True, "t1"), Lease("x", 3, False, "t0")],
                2,
            )
        )

    def test_compose_project_placeholder(self):
        cfg = self.slot_config()
        checkout_ = checkout.Checkout(self.tmp / "demo", "demo", "main", "abc1234")
        with mock.patch.dict(os.environ, self.env):
            ctx = context.placeholders(cfg, checkout_, lanes.Lane("demo", "lane-b"), slot=1)
        self.assertEqual(ctx["compose.project"], "verify-demo-1")

    def two_lanes(self, extra: str = "") -> tuple[Path, Path]:
        tree = self.run_checkout(extra)
        return self.make_worktree(tree, "lane-a"), self.make_worktree(tree, "lane-b")

    def up_ok(self, tree: Path) -> None:
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_other_lanes_leave_a_running_lane_alone(self):
        lane_a, lane_b = self.two_lanes(self.DB)
        self.up_ok(lane_a)
        self.docker_log.unlink()
        r = run_rig("db", "select 1", cwd=lane_b, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("up lanes: lane-a", r.stderr)
        self.assertFalse(self.docker_log.exists())
        r = run_rig("cleanup", cwd=self.tmp / "demo", env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn(f"port {APP_PORT}", r.stdout + r.stderr)
        lines = self.docker_log.read_text().splitlines() if self.docker_log.exists() else []
        self.assertEqual([line for line in lines if " down " in line], [])
        r = run_rig("doctor", cwd=lane_a, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_two_lanes_use_their_own_slot(self):
        lane_a, lane_b = self.two_lanes(self.DB)
        self.up_ok(lane_a)
        env_log = self.tmp / "docker-env.log"
        self.env["FAKE_DOCKER_ENV_LOG"] = str(env_log)
        self.docker_log.unlink()
        self.up_ok(lane_b)
        self.assertIn(f"VERIFY_APP_PORT={APP_PORT + 1000}", env_log.read_text().splitlines())
        self.assertIn("compose -p verify-demo-1 -f", self.docker_log.read_text())

        r = run_rig("info", "--json", "lanes", cwd=self.tmp / "demo", env=self.env)
        self.assertEqual(
            json.loads(r.stdout)["lanes"],
            [
                {"lane": "lane-a", "slot": 0, "phase": "up", "tree": str(lane_a.resolve())},
                {"lane": "lane-b", "slot": 1, "phase": "up", "tree": str(lane_b.resolve())},
            ],
        )
        self.assertFalse(self.state_file.exists())
        for tree, port in ((lane_a, APP_PORT), (lane_b, APP_PORT + 1000)):
            r = run_rig("doctor", "--json", cwd=tree, env=self.env)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(json.loads(r.stdout)["port"], port)

        self.docker_log.unlink()
        r = run_rig("db", "select 1", cwd=lane_b, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        lines = self.docker_log.read_text().splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith("compose -p verify-demo-1 -f"), lines[0])

        run_b = self.tmp / "cache" / "demo" / "lanes" / "lane-b" / "run"
        (run_b / "openapi.json").write_text(
            json.dumps({"openapi": "3.1.0", "paths": {"/b": {"get": {}}}}), encoding="utf-8"
        )
        r = run_rig("routes", cwd=lane_b, env=self.env)
        self.assertEqual((r.returncode, r.stdout), (0, "GET /b\n"), r.stderr)

    def test_two_worktrees_up_concurrently(self):
        lanes = self.two_lanes()
        procs = [
            subprocess.Popen(
                [*rig_cmd(), "up", "--json"],
                cwd=tree,
                env=rig_env(self.env),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for tree in lanes
        ]
        outputs = [p.communicate(timeout=60) for p in procs]
        results = [(p.returncode, out, err) for p, (out, err) in zip(procs, outputs)]
        self.assertEqual([code for code, _, _ in results], [0, 0], results)
        slots = {run_rig("info", "slot", cwd=tree, env=self.env).stdout.strip() for tree in lanes}
        self.assertEqual(slots, {"0", "1"})

    def test_max_runs_refuses_extra_lane(self):
        lane_a, lane_b = self.two_lanes("max_runs = 1\n")
        self.up_ok(lane_a)
        r = run_rig("up", cwd=lane_b, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("max_runs 1 reached for demo (up lanes: lane-a)", r.stderr)

    def test_bad_state_in_other_lane_names_its_cleanup(self):
        _, lane_b = self.two_lanes()
        bad = self.tmp / "cache" / "demo" / "lanes" / "lane-a" / "run" / "state.json"
        bad.parent.mkdir(parents=True)
        bad.write_text("{not json", encoding="utf-8")
        r = run_rig("up", cwd=lane_b, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("rig cleanup --lane lane-a", r.stderr)
        r = run_rig("cleanup", "--lane", "lane-a", cwd=lane_b, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.up_ok(lane_b)

    def test_cleanup_in_one_lane_leaves_other_up(self):
        lane_a, lane_b = self.two_lanes()
        self.up_ok(lane_a)
        self.up_ok(lane_b)
        r = run_rig("cleanup", cwd=lane_a, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = run_rig("doctor", cwd=lane_b, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        lines = self.docker_log.read_text().splitlines()
        self.assertEqual(
            [line for line in lines if "-p verify-demo-1" in line and "down" in line], []
        )

    def test_info_and_require_up_skip_bad_lane_state(self):
        lane_a, lane_b = self.two_lanes()
        self.up_ok(lane_a)
        bad = self.tmp / "cache" / "demo" / "lanes" / "lane-c" / "run" / "state.json"
        bad.parent.mkdir(parents=True)
        bad.write_text("{not json", encoding="utf-8")
        r = run_rig("info", "--json", "lanes", cwd=lane_a, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([entry["lane"] for entry in json.loads(r.stdout)["lanes"]], ["lane-a"])
        r = run_rig("doctor", cwd=lane_b, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("up lanes: lane-a", r.stderr)

    def test_error_fixes_name_a_lane_other_than_main(self):
        tree = self.run_checkout()
        self.addCleanup(run_rig, "cleanup", "--lane", "b", cwd=tree, env=self.env)
        r = run_rig("doctor", "--lane", "b", cwd=tree, env=self.env)
        self.assertIn("fix: rig up --lane b\n", r.stderr)
        r = run_rig("up", "--lane", "b", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = run_rig("up", "--lane", "b", cwd=tree, env=self.env)
        self.assertIn("fix: rig cleanup --lane b\n", r.stderr)
        path = self.tmp / "cache" / "demo" / "lanes" / "b" / "run" / "state.json"
        state = json.loads(path.read_text())
        for args, changes, fix in (
            (("doctor",), {"phase": "FAILED"}, "then rig up --lane b"),
            (("doctor",), {"phase": "STARTING"}, "rig up --lane b (it recovers"),
            (("doctor",), {"pid": 99999}, "rig cleanup --lane b and rig up --lane b"),
            (("run", "p", "--", "true"), {"phase": "FAILED"}, "fix: rig cleanup --lane b, then"),
        ):
            with self.subTest(args=args, changes=changes):
                path.write_text(json.dumps({**state, **changes}), encoding="utf-8")
                name, *rest = args
                r = run_rig(name, "--lane", "b", *rest, cwd=tree, env=self.env)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn(fix, r.stderr)
        path.write_text(json.dumps(state), encoding="utf-8")

    def test_require_up_names_up_lanes(self):
        lane_a, _ = self.two_lanes()
        self.up_ok(lane_a)
        for name in ("doctor", "logs"):
            r = run_rig(name, cwd=self.tmp / "demo", env=self.env)
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertIn("no run of demo is up", r.stderr)
            self.assertIn("up lanes: lane-a", r.stderr)
            self.assertIn("--lane lane-a", r.stderr)

    def test_cleanup_named_lane_without_state_runs_no_down(self):
        lane_x = self.make_worktree(self.run_checkout(), "lane-x")
        r = run_rig("cleanup", cwd=lane_x, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        lines = self.docker_log.read_text().splitlines() if self.docker_log.exists() else []
        self.assertEqual(len(lines), 0, lines)

    def test_worktrees_with_same_dir_name_run_at_once(self):
        tree = self.run_checkout()
        first = self.make_worktree(tree, "x")
        second = self.make_worktree(tree, "review/x")
        self.up_ok(first)
        self.up_ok(second)
        for t, lane in ((first, "x"), (second, "x1")):
            r = run_rig("doctor", "--json", cwd=t, env=self.env)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(Path(json.loads(r.stdout)["tree"]).resolve(), t.resolve())
            self.assertEqual(run_rig("info", "lane", cwd=t, env=self.env).stdout.strip(), lane)

    def test_up_recovers_after_rig_killed_mid_start(self):
        tree = self.run_checkout()
        self.write_state_file("STARTING", None)
        state = json.loads(self.state_file.read_text())
        self.state_file.write_text(json.dumps({**state, "rig_pid": os.getpid()}), encoding="utf-8")
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(r.stdout.startswith("ready pid="), r.stdout)

    def test_up_treats_reused_pid_as_dead(self):
        tree = self.run_checkout()
        self.write_state_file("UP", os.getpid())
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("previous run: recovering app that exited", r.stderr)

    def test_up_after_killed_rig_stops_orphan_app(self):
        tree = self.run_checkout(
            replace={
                'contains = "Directory listing", timeout = 10': 'contains = "never", timeout = 30'
            }
        )
        rig = subprocess.Popen(
            [*rig_cmd(), "up"],
            cwd=tree,
            env=rig_env(self.env),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(kill_quietly, rig.pid)
        deadline = time.monotonic() + 20
        app_pid = None
        while app_pid is None and time.monotonic() < deadline:
            time.sleep(0.1)
            with contextlib.suppress(OSError, ValueError):
                pid = json.loads(self.state_file.read_text())["pid"]
                app_pid = pid if type(pid) is int else None
        self.assertIsNotNone(app_pid)
        self.addCleanup(kill_quietly, app_pid)
        os.kill(rig.pid, 9)
        rig.wait()
        rig_toml = self.tmp / "verify" / "demo" / "rig.toml"
        rig_toml.write_text(
            rig_toml.read_text().replace("timeout = 30", "timeout = 2"), encoding="utf-8"
        )
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertIn("previous run: recovering interrupted startup", r.stderr)
        with self.assertRaises(ProcessLookupError):
            os.kill(app_pid, 0)

    def test_cleanup_after_killed_rig_stops_running_setup_step(self):
        child_file = self.tmp / "setup-child.pid"
        script = f"sleep 300 & echo $! > '{child_file}'; wait"
        tree = self.run_checkout(
            f'setup = [ {{ name = "slow", cmd = ["sh", "-c", "{script}"] }} ]\n'
        )
        rig = subprocess.Popen(
            [*rig_cmd(), "up"],
            cwd=tree,
            env=rig_env(self.env),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(kill_quietly, rig.pid)
        deadline = time.monotonic() + 20
        while not child_file.is_file() or not child_file.read_text().strip():
            self.assertLess(time.monotonic(), deadline, "setup step did not start")
            time.sleep(0.1)
        child = int(child_file.read_text())
        self.addCleanup(kill_quietly, child)
        # rig records the step after it starts, so the child can run first.
        while process.recorded_process(self.state_file.parent / "setup.pid") is None:
            self.assertLess(time.monotonic(), deadline, "rig did not record the setup step")
            time.sleep(0.1)
        os.kill(rig.pid, 9)
        rig.wait()
        r = run_rig("cleanup", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("stop setup step slow", r.stdout + r.stderr)
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)

    def test_cleanup_skips_recorded_pid_that_another_process_reuses(self):
        tree = self.run_checkout()
        other = subprocess.Popen(["sleep", "300"])
        self.addCleanup(kill_quietly, other.pid)
        self.write_state_file("STARTING", other.pid)
        record = {"pid": other.pid, "name": "http", "started": "Thu Jan  1 00:00:00 1970"}
        (self.state_file.parent / "app.pid").write_text(json.dumps(record), encoding="utf-8")
        r = run_rig("cleanup", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"skip pid {other.pid}: another process has this pid now", r.stdout)
        self.assertIsNone(other.poll())

    def test_cleanup_stops_app_process_group(self):
        tree = self.run_checkout()
        child_file = self.tmp / "child.pid"
        app = subprocess.Popen(
            ["sh", "-c", f"sleep 300 & echo $! > '{child_file}'; wait"], start_new_session=True
        )
        self.addCleanup(kill_quietly, app.pid)
        threading.Thread(target=app.wait, daemon=True).start()
        deadline = time.monotonic() + 10
        while not child_file.is_file() or not child_file.read_text().strip():
            self.assertLess(time.monotonic(), deadline, "the app did not start its child")
            time.sleep(0.05)
        child = int(child_file.read_text())
        self.addCleanup(kill_quietly, child)
        self.write_state_file("FAILED", app.pid)
        process.record_process(self.state_file.parent / "app.pid", app.pid, "app")
        r = run_rig("cleanup", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)

    def session_leader(self, script: str) -> subprocess.Popen:
        """Start script as rig starts an app, and reap it as launchd does."""
        app = subprocess.Popen(["sh", "-c", script], start_new_session=True)
        self.addCleanup(kill_quietly, app.pid)
        threading.Thread(target=app.wait, daemon=True).start()
        return app

    def test_cleanup_stops_a_recorded_app_that_left_its_port(self):
        tree = self.run_checkout()
        app = self.session_leader("sleep 300")
        self.write_state_file("UP", app.pid)
        process.record_process(self.state_file.parent / "app.pid", app.pid, "app")
        r = run_rig("cleanup", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"stop pid {app.pid}\n", r.stdout)
        self.assertFalse(process.alive(app.pid))

    def test_cleanup_with_a_bad_state_file_stops_the_recorded_app(self):
        tree = self.run_checkout()
        app = self.session_leader("sleep 300")
        self.write_state_file("UP", app.pid)
        self.state_file.write_text("{not json", encoding="utf-8")
        process.record_process(self.state_file.parent / "app.pid", app.pid, "app")
        r = run_rig("cleanup", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"stop pid {app.pid}\n", r.stdout)
        self.assertFalse(process.alive(app.pid))

    def test_cleanup_reports_a_group_whose_leader_exited(self):
        tree = self.run_checkout()
        for name in ("app.pid", "setup.pid"):
            with self.subTest(name):
                child_file = self.tmp / f"{name}.child"
                leader = self.session_leader(f"sleep 300 & echo $! > '{child_file}'")
                leader.wait()
                child = int(child_file.read_text())
                self.addCleanup(kill_quietly, child)
                self.write_state_file("FAILED", leader.pid if name == "app.pid" else None)
                record = {"pid": leader.pid, "name": "x", "started": "Thu Jan 1 00:00:00 1970"}
                (self.state_file.parent / name).write_text(json.dumps(record), encoding="utf-8")
                r = run_rig("cleanup", cwd=tree, env=self.env)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertRegex(r.stderr, rf"\b{child} .*sleep 300")
                self.assertIn(f"kill -- -{leader.pid}", r.stderr)
                self.assertTrue(process.alive(child))
                r = run_rig("cleanup", cwd=tree, env=self.env)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_cleanup_stops_app_from_pid_record_when_state_has_no_pid(self):
        tree = self.run_checkout()
        pid = self.detached_server(APP_PORT)
        self.write_state_file("FAILED", None)
        process.record_process(self.state_file.parent / "app.pid", pid, "app")
        r = run_rig("cleanup", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        self.fail(f"server pid {pid} still runs after cleanup: {r.stdout}")

    def write_lane_state(self, name: str, phase: str, pid: int | None, slot: int) -> Path:
        path = self.tmp / "cache" / "demo" / "lanes" / name / "run" / "state.json"
        path.parent.mkdir(parents=True)
        port = APP_PORT + slot * 1000
        path.write_text(
            json.dumps(
                {
                    "phase": phase,
                    "repo": "demo",
                    "tree": str(self.tmp / "wt" / name),
                    "branch": f"wt-{name}",
                    "head": "abc1234",
                    "mode": "default",
                    "pid": pid,
                    "ports": {"app": port},
                    "base": f"http://127.0.0.1:{port}",
                    "started": "2026-11-05T10:00:00",
                    "evidence": str(
                        self.tmp / "cache" / "demo" / "lanes" / name / "evidence" / "r1"
                    ),
                    "lane": name,
                    "slot": slot,
                }
            ),
            encoding="utf-8",
        )
        return path

    def test_cleanup_refuses_while_up_is_starting(self):
        lane_a, _ = self.two_lanes()
        state = self.write_lane_state("lane-a", "STARTING", None, 0)
        with (state.parent.parent / "start.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            r = run_rig("cleanup", cwd=lane_a, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("the run of demo is still starting", r.stderr)
        self.assertTrue(state.exists())

    def test_cleanup_refuses_while_up_is_starting_with_bad_state(self):
        lane_a, _ = self.two_lanes()
        state = self.write_lane_state("lane-a", "STARTING", None, 0)
        state.write_text("{not json", encoding="utf-8")
        with (state.parent.parent / "start.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            r = run_rig("cleanup", cwd=lane_a, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("the run of demo is still starting (rig up pid ?)", r.stderr)

    def test_up_refuses_while_cleanup_holds_lane(self):
        tree = self.run_checkout()
        seen = self.tmp / "term-seen"
        app = f"trap 'touch {seen}; sleep 3; exit 0' TERM; while :; do sleep 0.1; done"
        spawn = (
            "import subprocess, sys; print(subprocess.Popen(['sh', '-c', sys.argv[1]], "
            "start_new_session=True, "
            "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).pid)"
        )
        pid = int(
            subprocess.run(
                [sys.executable, "-c", spawn, app], capture_output=True, text=True, check=True
            ).stdout
        )
        self.addCleanup(kill_quietly, pid)
        self.write_state_file("FAILED", pid)
        cleanup = subprocess.Popen(
            [*rig_cmd(), "cleanup"],
            cwd=tree,
            env=rig_env(self.env),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(cleanup.wait)
        deadline = time.monotonic() + 10
        while not seen.exists():
            self.assertLess(time.monotonic(), deadline, "the app did not get TERM")
            time.sleep(0.05)
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("lane main is busy", r.stderr)
        self.assertIn("fix: wait for it to finish, then rig up", r.stderr)
        cleanup.wait(timeout=30)
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_up_does_not_reclaim_starting_lane(self):
        _, lane_b = self.two_lanes("max_runs = 1\n")
        state = self.write_lane_state("lane-a", "STARTING", None, 0)
        with (state.parent.parent / "start.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            r = run_rig("up", cwd=lane_b, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("max_runs 1 reached for demo (up lanes: lane-a)", r.stderr)
        self.assertTrue(state.exists())

    COMPOSE_DOWN = "down -v --remove-orphans"

    def docker_lines(self) -> list[str]:
        return self.docker_log.read_text().splitlines() if self.docker_log.exists() else []

    def test_up_downs_leftover_project_of_an_earlier_up(self):
        tree = self.run_checkout()
        self.up_ok(tree)
        kill_quietly(int(run_rig("info", "pid", cwd=tree, env=self.env).stdout))
        shutil.rmtree(self.state_file.parent)
        self.docker_log.unlink()
        self.env["FAKE_DOCKER_PS"] = "abc123"
        self.up_ok(tree)
        lines = self.docker_lines()
        down = (
            f"compose -p verify-demo -f {self.tmp / 'verify' / 'demo' / 'compose.yaml'} "
            f"{self.COMPOSE_DOWN}"
        )
        self.assertIn(down, lines)
        up = next(i for i, line in enumerate(lines) if " up -d " in f"{line} ")
        self.assertLess(lines.index(down), up, lines)

    def test_up_stops_when_the_down_of_a_leftover_project_fails(self):
        tree = self.run_checkout()
        mark = self.tmp / "cache" / "demo" / "compose" / "verify-demo"
        mark.parent.mkdir(parents=True)
        mark.touch()
        docker = self.tmp / "down-fails"
        docker.write_text(
            '#!/bin/sh\ncase " $* " in *" ps "*) echo abc123;; '
            '*" down "*) echo volume is in use; exit 1;; esac\n',
            encoding="utf-8",
        )
        docker.chmod(0o755)
        self.env["RIG_DOCKER"] = str(docker)
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("compose down exited 1:\nvolume is in use", r.stderr)
        self.assertIn("fix: check docker, then run ", r.stderr)
        self.assertFalse(self.state_file.exists())
        self.assertTrue(mark.exists())

    def test_up_refuses_a_compose_project_that_rig_did_not_start(self):
        tree = self.run_checkout()
        self.env["FAKE_DOCKER_PS"] = "abc123"
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual([line for line in self.docker_lines() if " ps " not in line], [])
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("compose project verify-demo has containers that rig did not start", r.stderr)
        self.assertIn("compose.project", r.stderr)
        self.assertFalse(self.state_file.exists())

    def test_up_skips_down_when_no_leftover(self):
        tree = self.run_checkout()
        self.env.pop("FAKE_DOCKER_PS", None)
        self.up_ok(tree)
        lines = self.docker_log.read_text().splitlines()
        self.assertEqual([line for line in lines if "down -v" in line], [])

    def test_up_reclaims_dead_lane_when_full(self):
        _, lane_b = self.two_lanes("max_runs = 1\n")
        state = self.write_lane_state("lane-a", "UP", 99999, 0)
        self.up_ok(lane_b)
        r = run_rig("info", "slot", cwd=lane_b, env=self.env)
        self.assertEqual(r.stdout.strip(), "0", r.stderr)
        self.assertFalse(state.exists())
        kept = [d for d in (state.parent.parent / "evidence").iterdir() if (d / "run").is_dir()]
        self.assertEqual(len(kept), 1, kept)

    def test_max_runs_lists_only_live_lanes(self):
        lane_a, lane_b = self.two_lanes("max_runs = 1\n")
        self.up_ok(lane_a)
        self.write_lane_state("lane-c", "UP", 99999, 1)
        r = run_rig("up", cwd=lane_b, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("max_runs 1 reached for demo (up lanes: lane-a)", r.stderr)
        rig_toml = self.tmp / "verify" / "demo" / "rig.toml"
        rig_toml.write_text(
            rig_toml.read_text().replace("max_runs = 1", "max_runs = 2"), encoding="utf-8"
        )
        self.up_ok(lane_b)
        r = run_rig("info", "slot", cwd=lane_b, env=self.env)
        self.assertEqual(r.stdout.strip(), "1", r.stderr)

    def test_run_from_up_to_cleanup(self):
        tree = self.run_checkout()
        r = run_rig("up", "--run", "r1", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(r.stdout.startswith("ready pid="), r.stdout)
        pid = int(r.stdout.split()[1].removeprefix("pid="))
        self.assertEqual(stat.S_IMODE((self.tmp / "cache" / "demo").stat().st_mode), 0o700)

        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        for text in ("already up in", "fix: rig cleanup", str(tree), f"port {APP_PORT}"):
            self.assertIn(text, r.stderr)

        r = run_rig("doctor", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(r.stdout.startswith(f"doctor ok pid={pid}"), r.stdout)
        r = run_rig("doctor", "--json", cwd=tree, env=self.env)
        data = json.loads(r.stdout)
        self.assertLessEqual({"pid", "port", "tree", "branch", "head", "mode", "probes"}, set(data))
        self.assertEqual((data["pid"], data["port"]), (pid, APP_PORT))

        r = run_rig("info", "evidence", cwd=tree, env=self.env)
        self.assertEqual(len(r.stdout.splitlines()), 1, r.stdout + r.stderr)
        self.assertTrue(r.stdout.rstrip("\n").endswith("/evidence/r1"), r.stdout)
        proof = self.tmp / "cache" / "demo" / "evidence" / "r1" / "proof.txt"
        proof.write_text("kept")

        r = run_rig("cleanup", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(self.state_file.exists())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        self.assertEqual(proof.read_text(), "kept")

    def test_concurrent_up_starts_one_app(self):
        tree = self.run_checkout()
        fakebin = self.tmp / "slow-lsof"
        fakebin.mkdir()
        lsof = fakebin / "lsof"
        lsof.write_text(
            f'#!/bin/sh\nsleep 0.5\nexec {shutil.which("lsof")} "$@"\n', encoding="utf-8"
        )
        lsof.chmod(0o755)
        env = {**self.env, "PATH": f"{fakebin}{os.pathsep}{self.env['PATH']}"}
        procs = [
            subprocess.Popen(
                [*rig_cmd(), "up", "--json", "--run", f"r{i}"],
                cwd=tree,
                env=rig_env(env),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for i in (1, 2)
        ]
        outputs = [p.communicate(timeout=30) for p in procs]
        results = [(p.returncode, out, err) for p, (out, err) in zip(procs, outputs)]
        for code, out, _ in results:
            if code == 0:
                self.addCleanup(kill_quietly, json.loads(out)["pid"])
        self.assertEqual(sorted(code for code, _, _ in results), [0, 1], results)
        refused = next(err for code, _, err in results if code == 1)
        self.assertRegex(refused, "already up in|lane main is busy")
        started = next(json.loads(out)["pid"] for code, out, _ in results if code == 0)
        self.assertEqual(json.loads(self.state_file.read_text())["pid"], started)

    def test_up_bounds_a_hanging_ready_probe(self):
        docker = self.tmp / "hang-docker"
        docker.write_text(
            '#!/bin/sh\ncase "$*" in *exec*) sleep 30;; esac\nexit 0\n', encoding="utf-8"
        )
        docker.chmod(0o755)
        self.env["RIG_DOCKER"] = str(docker)
        tree = self.run_checkout(
            replace={
                'ready = { name = "listing", url = "{base}/", contains = "Directory listing", '
                "timeout = 10 }": (
                    'ready = { name = "hang", cmd = ["exec", "-T", "db", "probe"], '
                    'contains = "OK", timeout = 1 }'
                ),
            }
        )
        start = time.monotonic()
        r = run_rig("up", cwd=tree, env=self.env)
        elapsed = time.monotonic() - start
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("app not ready after 1", r.stderr)
        self.assertLess(elapsed, HANG_LIMIT, r.stderr)
        self.assertEqual(json.loads(self.state_file.read_text())["phase"], "FAILED")

    def test_up_bounds_a_hanging_header_cmd(self):
        tree = self.run_checkout(
            'call = { header_cmd = ["sleep", "30"] }\n', replace={"timeout = 10": "timeout = 1"}
        )
        start = time.monotonic()
        r = run_rig("up", cwd=tree, env=self.env)
        elapsed = time.monotonic() - start
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("call.header_cmd timed out after 1 s", r.stderr)
        self.assertLess(elapsed, HANG_LIMIT, r.stderr)

    def test_doctor_gives_header_cmd_the_call_timeout(self):
        tree = self.run_checkout(
            'call = { header_cmd = ["sh", "-c", "sleep 2; echo X-Test: 1"] }\n'
        )
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        launcher = (
            "import runpy, sys\nfrom unittest import mock\n"
            f"sys.path.insert(0, {str(ROOT / 'src')!r})\n"
            'sys.argv[0] = "rig"\n'
            "import rig.run_commands\n"
            'with mock.patch.object(rig.run_commands, "PROBE_TIMEOUT", 1):\n'
            '    runpy.run_module("rig", run_name="__main__")\n'
        )
        r = subprocess.run(
            [sys.executable, "-c", launcher, "doctor"],
            check=False,
            cwd=tree,
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(r.stdout.startswith("doctor ok pid="), r.stdout)

    def hanging_docker(self, arg: str) -> dict[str, str]:
        docker = self.tmp / "hang-docker"
        docker.write_text(
            f'#!/bin/sh\ncase " $* " in *" {arg} "*) sleep 30;; esac\nexit 0\n', encoding="utf-8"
        )
        docker.chmod(0o755)
        return {**self.env, "RIG_DOCKER": str(docker)}

    def run_with_compose_timeout(
        self, tree: Path, env: dict[str, str], *args: str
    ) -> subprocess.CompletedProcess:
        launcher = (
            "import runpy, sys\nfrom unittest import mock\n"
            f"sys.path.insert(0, {str(ROOT / 'src')!r})\n"
            'sys.argv[0] = "rig"\n'
            "import rig.teardown, rig.run_commands\n"
            'with mock.patch.object(rig.teardown, "COMPOSE_TIMEOUT", 1), '
            'mock.patch.object(rig.run_commands, "COMPOSE_TIMEOUT", 1):\n'
            '    runpy.run_module("rig", run_name="__main__")\n'
        )
        return subprocess.run(
            [sys.executable, "-c", launcher, *args],
            check=False,
            cwd=tree,
            env=env,
            capture_output=True,
            text=True,
        )

    def test_up_bounds_a_hanging_compose_up(self):
        tree = self.run_checkout(replace={"timeout = 10": "timeout = 3"})
        start = time.monotonic()
        r = self.run_with_compose_timeout(tree, self.hanging_docker("up"), "up")
        elapsed = time.monotonic() - start
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("compose up timed out after 4 s", r.stderr)
        self.assertLess(elapsed, HANG_LIMIT, r.stderr)

    def test_cleanup_bounds_a_hanging_compose_down(self):
        tree = self.run_checkout()
        self.write_state_file("FAILED", None)
        start = time.monotonic()
        r = self.run_with_compose_timeout(tree, self.hanging_docker("down"), "cleanup")
        elapsed = time.monotonic() - start
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("compose down timed out after 1 s", r.stderr)
        self.assertLess(elapsed, HANG_LIMIT, r.stderr)

    def test_doctor_bounds_a_hanging_cmd_probe(self):
        tree = self.run_checkout(
            replace={
                'doctor = [ { name = "listing", url = "{base}/", '
                'contains = "Directory listing" } ]': (
                    'doctor = [ { name = "hang", cmd = ["exec", "-T", "db", "probe"], '
                    'contains = "OK" } ]'
                ),
            }
        )
        self.write_state_file("UP", self.detached_server(APP_PORT))
        start = time.monotonic()
        r = run_rig("doctor", cwd=tree, env=self.hanging_docker("exec"))
        elapsed = time.monotonic() - start
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("doctor probes failed", r.stderr)
        self.assertLess(elapsed, HANG_LIMIT, r.stderr)

    def test_up_doctor_cleanup_accept_a_wrapper_whose_child_owns_the_port(self):
        # "; true" keeps sh from exec-ing the server, so a child in the app's process group
        # owns the port, as with npm run, cargo run and go run.
        tree = self.run_checkout()
        rig_toml = self.tmp / "verify" / "demo" / "rig.toml"
        rig_toml.write_text(
            rig_toml.read_text().replace(
                '["python3", "{skill}/serve.py", "--bind", "127.0.0.1", "{port.app}"]',
                f'["sh", "-c", "python3 {SERVE} --bind 127.0.0.1 {{port.app}}; true"]',
            )
        )
        r = run_rig("up", cwd=tree, env=self.env)
        state = json.loads(self.state_file.read_text())
        self.addCleanup(
            lambda: subprocess.run(
                ["kill", "--", f"-{state['pid']}"], check=False, capture_output=True
            )
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(state["phase"], "UP")
        r = run_rig("doctor", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = run_rig("cleanup", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"stop pid {state['pid']}", r.stdout)
        self.assertTrue(port_is_free(APP_PORT))

    def test_up_refuses_ready_when_the_port_owner_left_the_app_group(self):
        tree = self.run_checkout()
        launcher = self.tmp / "daemonize.py"
        launcher.write_text(
            "import subprocess, sys, time\n"
            f"p = subprocess.Popen([sys.executable, {str(SERVE)!r}, '--bind', '127.0.0.1', "
            "sys.argv[1]], start_new_session=True)\n"
            "print(p.pid, flush=True)\n"
            "time.sleep(60)\n"
        )
        rig_toml = self.tmp / "verify" / "demo" / "rig.toml"
        rig_toml.write_text(
            rig_toml.read_text().replace(
                '["python3", "{skill}/serve.py", "--bind", "127.0.0.1", "{port.app}"]',
                f'["python3", "{launcher}", "{{port.app}}"]',
            )
        )
        r = run_rig("up", cwd=tree, env=self.env)
        state = json.loads(self.state_file.read_text())
        self.addCleanup(
            lambda: subprocess.run(
                ["kill", "--", f"-{state['pid']}"], check=False, capture_output=True
            )
        )
        daemon = int((self.state_file.parent / "app.log").read_text().split()[0])
        self.addCleanup(kill_quietly, daemon)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(state["phase"], "FAILED")

    def test_failed_setup_from_up_to_cleanup(self):
        tree = self.run_checkout(
            'setup = [ { name = "deps", cmd = ["sh", "-c", "echo boom; exit 3"] } ]\n'
        )
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        state = json.loads(self.state_file.read_text())
        self.assertEqual(state["phase"], "FAILED")
        failure = state["failure"]
        self.assertEqual((failure["step"], failure["exit_code"]), ("deps", 3))
        self.assertIn("boom", failure["error"])
        self.assertIn("boom", Path(failure["log"]).read_text())

        r = run_rig("doctor", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        log = str(self.state_file.parent / "deps.log")
        self.assertIn("deps", r.stderr)
        self.assertLess(r.stderr.index("boom"), r.stderr.rindex(log))
        self.assertNotIn("not UP", r.stderr)

        r = run_rig("cleanup", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("down -v --remove-orphans", self.docker_log.read_text())
        self.assertFalse(self.state_file.exists())

    def test_doctor_names_an_interrupted_start(self):
        tree = self.run_checkout()
        self.write_state_file("STARTING", None)
        state = json.loads(self.state_file.read_text())
        self.state_file.write_text(json.dumps({**state, "rig_pid": 99999}))
        r = run_rig("doctor", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("interrupted", r.stderr)
        self.assertIn("99999", r.stderr)

    def test_up_recovers_a_failed_run_and_keeps_its_logs(self):
        tree = self.run_checkout(
            'setup = [ { name = "deps", cmd = ["sh", "-c", "echo boom; exit 3"] } ]\n'
        )
        r = run_rig("up", "--run", "r1", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        rig_toml = self.tmp / "verify" / "demo" / "rig.toml"
        rig_toml.write_text(rig_toml.read_text().replace('"echo boom; exit 3"', '"echo fixed"'))
        r = run_rig("up", "--run", "r2", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(self.state_file.read_text())["phase"], "UP")
        self.assertIn("previous run", r.stderr)
        kept = self.tmp / "cache" / "demo" / "evidence" / "r1" / "run" / "deps.log"
        self.assertIn("boom", kept.read_text())

    def test_up_syncs_dependencies_when_their_check_fails(self):
        tree = self.run_checkout(
            'venv = ".venv"\n'
            'deps = { check = ["test", "-d", ".venv"], sync = ["mkdir", ".venv"] }\n'
        )
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((tree / ".venv").is_dir())
        self.assertEqual(json.loads(self.state_file.read_text())["phase"], "UP")

    def test_failed_dependency_sync_is_the_cause_doctor_reports(self):
        tree = self.run_checkout(
            'deps = { check = ["false"], '
            'sync = ["sh", "-c", "echo no match for $((6 * 7)); exit 2"] }\n'
        )
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        r = run_rig("doctor", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("FAILED at step deps.sync (exit 2):", r.stderr)
        self.assertRegex(r.stderr, r"last lines of .+:\nno match for 42\n")

    def test_check_reports_failing_dependencies_and_never_syncs(self):
        tree = self.run_checkout(
            'deps = { check = ["test", "-f", "ready"], sync = ["touch", "ready"] }\n'
        )
        r = run_rig("check", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("deps.check", r.stderr)
        self.assertIn("fix: rig up", r.stderr)
        self.assertFalse((tree / "ready").exists())
        (tree / "ready").touch()
        r = run_rig("check", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_check_refuses_a_venv_placeholder_in_deps(self):
        tree = self.run_checkout(
            'venv = "."\ndeps = { check = ["sh", "-c", "exit 0", "{venv}"], sync = ["true"] }\n'
        )
        r = run_rig("check", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("deps.check", r.stderr)
        self.assertIn("{venv}", r.stderr)

    def test_check_reads_deps_output_that_is_not_utf8(self):
        tree = self.run_checkout(
            """deps = { check = ["sh", "-c", "printf '\\\\377'"], sync = ["true"] }\n"""
        )
        r = run_rig("check", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_up_recovers_a_run_whose_app_died(self):
        tree = self.run_checkout()
        self.write_state_file("UP", 99999)
        run_dir = self.state_file.parent
        os.mkfifo(run_dir / "app.pipe")
        (run_dir / "dangling").symlink_to("gone")
        (run_dir / "sub").mkdir()
        (run_dir / "sub" / "x.log").write_text("x")
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(self.state_file.read_text())["phase"], "UP")
        kept = self.tmp / "cache" / "demo" / "evidence" / "r1" / "run"
        self.assertEqual([p.name for p in kept.iterdir()], ["sub"])
        self.assertEqual((kept / "sub" / "x.log").read_text(), "x")

    def test_up_without_ready_waits_for_the_app_port(self):
        tree = self.run_checkout(
            replace={
                'ready = { name = "listing", url = "{base}/", contains = "Directory listing", '
                "timeout = 10 }\n": ""
            }
        )
        rig_toml = self.tmp / "verify" / "demo" / "rig.toml"
        rig_toml.write_text(
            rig_toml.read_text().replace(
                '["python3", "{skill}/serve.py", "--bind", "127.0.0.1", "{port.app}"]',
                f'["sh", "-c", "sleep 1; exec python3 {SERVE} --bind 127.0.0.1 {{port.app}}"]',
            )
        )
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(self.state_file.read_text())["phase"], "UP")

    def test_not_ready_error_shows_the_last_probe_body(self):
        tree = self.run_checkout(
            replace={
                'contains = "Directory listing", '
                "timeout = 10": 'contains = "NEVER-THERE", timeout = 2'
            }
        )
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("app not ready after 2", r.stderr)
        self.assertIn("Directory listing", r.stderr)

    def test_cleanup_without_state_exits_0(self):
        tree = self.run_checkout()
        r = run_rig("cleanup", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.docker_lines(), [])
        # rig started this project, so its cleanup stops it.
        mark = self.tmp / "cache" / "demo" / "compose" / "verify-demo"
        mark.parent.mkdir()
        mark.touch()
        r = run_rig("cleanup", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(self.COMPOSE_DOWN, self.docker_log.read_text())
        self.assertFalse(mark.exists())

    def write_state_file(self, phase: str, pid: int | None, port: int = APP_PORT) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(
            json.dumps(
                {
                    "phase": phase,
                    "repo": "demo",
                    "tree": str(self.tmp / "demo"),
                    "branch": "main",
                    "head": "abc1234",
                    "mode": "default",
                    "pid": pid,
                    "ports": {"app": port},
                    "base": f"http://127.0.0.1:{port}",
                    "evidence": str(self.tmp / "cache" / "demo" / "evidence" / "r1"),
                    "started": "2026-11-05T10:00:00",
                }
            ),
            encoding="utf-8",
        )

    def write_other_clone_state(self) -> Path:
        self.write_state_file("UP", None)
        other = self.tmp / "other-clone" / "demo"
        state = json.loads(self.state_file.read_text())
        self.state_file.write_text(json.dumps({**state, "tree": str(other)}), encoding="utf-8")
        return other

    def test_doctor_and_cleanup_refuse_run_of_other_clone(self):
        tree = self.run_checkout()
        other = self.write_other_clone_state()
        for name in ("doctor", "cleanup", "logs"):
            r = run_rig(name, cwd=tree, env=self.env)
            self.assertEqual(r.returncode, 1, name + r.stdout + r.stderr)
            self.assertIn(f"lane main of demo belongs to {other}", r.stderr, name)
            self.assertIn(f"rig {name} --lane main", r.stderr, name)
        self.assertTrue(self.state_file.exists())

    def test_lane_flag_acts_on_run_of_other_clone(self):
        tree = self.run_checkout()
        self.write_other_clone_state()
        r = run_rig("cleanup", "--lane", "main", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(self.state_file.exists())

    def test_cleanup_recovers_from_state_without_app_port(self):
        tree = self.run_checkout()
        self.write_state_file("UP", None)
        state = json.loads(self.state_file.read_text())
        self.state_file.write_text(json.dumps({**state, "ports": {}}), encoding="utf-8")
        r = run_rig("cleanup", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(self.state_file.exists())

    def test_cleanup_recovers_from_bad_state_file(self):
        tree = self.run_checkout()
        self.state_file.parent.mkdir(parents=True)
        self.state_file.write_text("{not json", encoding="utf-8")
        r = run_rig("cleanup", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(self.state_file.exists())

    def test_stop_returns_when_app_already_exited(self):
        gone = subprocess.Popen(["true"])
        gone.wait()
        try:
            process.stop(gone.pid)
        except ProcessLookupError:
            self.fail(f"stop raised ProcessLookupError for exited pid {gone.pid}")

    def test_up_rejects_run_name_outside_evidence(self):
        tree = self.run_checkout()
        r = run_rig("up", "--dry-run", "--run", "../x", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("--run", r.stderr)
        for name in ("latest", "latest.tmp", ".x", "a/b", ""):
            with self.subTest(name=name), self.assertRaises(argparse.ArgumentTypeError):
                checkout.run_name(name)

    def detached_server(self, port: int) -> int:
        out = subprocess.run(
            ["sh", "-c", f"python3 {SERVE} {port} --bind 127.0.0.1 >/dev/null 2>&1 & echo $!"],
            cwd=self.tmp,
            capture_output=True,
            text=True,
            check=True,
        )
        pid = int(out.stdout)
        self.addCleanup(kill_quietly, pid)
        for _ in range(50):
            with (
                contextlib.suppress(OSError),
                socket.create_connection(("127.0.0.1", port), timeout=0.2),
            ):
                return pid
            time.sleep(0.1)
        self.fail(f"http.server on {port} did not listen")

    def test_cleanup_kills_app_on_port_from_state(self):
        tree = self.run_checkout()
        pid = self.detached_server(DB_PORT)
        self.write_state_file("UP", pid, port=DB_PORT)
        r = run_rig("cleanup", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_doctor_reads_app_port_from_state(self):
        tree = self.run_checkout()
        pid = self.detached_server(DB_PORT)
        self.write_state_file("UP", pid, port=DB_PORT)
        r = run_rig("doctor", "--json", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout)["port"], DB_PORT)

    def test_doctor_fails_when_app_pid_is_dead(self):
        tree = self.run_checkout()
        gone = subprocess.Popen(["true"])
        gone.wait()
        self.write_state_file("UP", gone.pid)
        r = run_rig("doctor", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("is not running", r.stderr)

    def test_doctor_fails_when_port_owner_is_not_app_pid(self):
        tree = self.run_checkout()
        sleeper = subprocess.Popen(["sleep", "30"])
        self.addCleanup(sleeper.wait)
        self.addCleanup(sleeper.kill)
        self.detached_server(APP_PORT)
        self.write_state_file("UP", sleeper.pid)
        r = run_rig("doctor", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"port {APP_PORT} is not owned by app pid", r.stderr)

    def test_doctor_fails_when_a_doctor_probe_fails(self):
        tree = self.run_checkout(
            replace={'contains = "Directory listing" } ]': 'contains = "never" } ]'}
        )
        self.write_state_file("UP", self.detached_server(APP_PORT))
        r = run_rig("doctor", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("doctor probes failed", r.stderr)

    def test_doctor_says_that_nothing_listens_on_the_app_port(self):
        tree = self.run_checkout()
        sleeper = subprocess.Popen(["sleep", "30"])
        self.addCleanup(sleeper.wait)
        self.addCleanup(sleeper.kill)
        self.write_state_file("UP", sleeper.pid)
        r = run_rig("doctor", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"app pid {sleeper.pid}:\nno process listens on it\n", r.stderr)

    def test_doctor_reports_bad_status_line_as_failing_probe(self):
        tree = self.run_checkout()
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)

        def answer() -> None:
            with contextlib.suppress(OSError):
                while True:
                    conn, _ = server.accept()
                    with conn:
                        conn.sendall(b"garbage\r\n\r\n")

        threading.Thread(target=answer, daemon=True).start()
        self.write_state_file("UP", os.getpid(), port=server.getsockname()[1])
        r = run_rig("doctor", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("doctor probes failed", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_up_rejects_slot_port_above_65535(self):
        tree = self.run_checkout()
        rig_toml = self.tmp / "verify" / "demo" / "rig.toml"
        rig_toml.write_text(rig_toml.read_text().replace(str(APP_PORT), "65000"), encoding="utf-8")
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("above 65535", r.stderr)
        self.assertFalse(self.state_file.exists())

    def test_info_reports_ports_from_state(self):
        tree = self.run_checkout()
        self.write_state_file("UP", None, port=DB_PORT)
        r = run_rig("info", "--json", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout)["ports"], {"app": DB_PORT})

    def test_cleanup_without_permission_to_stop_pid_still_cleans(self):
        tree = self.run_checkout()
        self.write_state_file("STARTING", 99999)
        with mock.patch.dict(os.environ, self.env):
            ctx = command.Ctx(
                checkout.Checkout(tree, "demo", "main", "abc1234"),
                config.load_config(self.tmp / "verify" / "demo"),
                argparse.Namespace(dry_run=False, json=False),
            )
            with (
                mock.patch.object(os, "kill", side_effect=PermissionError),
                mock.patch.object(os, "killpg", side_effect=PermissionError),
                self.assertRaises(errors.RigError) as raised,
            ):
                run_commands.cleanup(ctx)
        self.assertIn("99999", raised.exception.msg)
        self.assertIn("down -v --remove-orphans", self.docker_log.read_text())
        self.assertFalse(self.state_file.exists())

    def test_routes_json_is_route_list(self):
        tree = self.demo_checkout()
        (self.tmp / "openapi.json").write_text(
            json.dumps(
                {
                    "openapi": "3.1.0",
                    "paths": {
                        "/x": {"parameters": [], "get": {}, "post": {}},
                        "/other": {"delete": {}},
                    },
                }
            ),
            encoding="utf-8",
        )
        self.detached_server(APP_PORT)
        cases = (
            ((), ["GET /x", "POST /x", "DELETE /other"]),
            (("--grep", "/x"), ["GET /x", "POST /x"]),
            (("--grep", "missing"), []),
        )
        for extra, expected in cases:
            with self.subTest(extra=extra):
                r = run_rig("routes", "--json", *extra, cwd=tree, env=self.env)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(json.loads(r.stdout), expected)

    def test_routes_rejects_malformed_path_items(self):
        tree = self.demo_checkout()
        self.detached_server(APP_PORT)
        for item in (None, [], "get", 42):
            (self.tmp / "openapi.json").write_text(
                json.dumps({"openapi": "3.1.0", "paths": {"/x": item}}), encoding="utf-8"
            )
            with self.subTest(item=item):
                r = run_rig("routes", cwd=tree, env=self.env)
                self.assertEqual((r.returncode, r.stdout), (1, ""), r.stderr)
                self.assertIn("answered 200 with invalid OpenAPI paths", r.stderr)

    def test_routes_refused_connection_names_fix(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        tree = self.demo_checkout(replace={"18999": str(port)})
        for extra in ((), ("--json",)):
            with self.subTest(extra=extra):
                r = run_rig("routes", *extra, cwd=tree, env=self.env)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertNotIn("Traceback", r.stderr)
                if extra:
                    error = json.loads(r.stderr)
                    self.assertIn(f"GET http://127.0.0.1:{port}/openapi.json", error["error"])
                    self.assertEqual(error["fix"], "check the app with rig doctor")
                else:
                    self.assertIn(f"error: GET http://127.0.0.1:{port}/openapi.json", r.stderr)
                    self.assertIn("fix: check the app with rig doctor", r.stderr)

    DB = 'db = { name = "psql", cmd = ["exec", "-T", "db", "psql", "-At", "-c"] }\n'

    def db_checkout(self, compose: bool = True) -> Path:
        extra = 'compose = { project = "demo-verify", file = "compose.yaml" }\n' if compose else ""
        tree = self.demo_checkout(extra + self.DB)
        (self.tmp / "verify" / "demo" / "compose.yaml").write_text("", encoding="utf-8")
        self.docker_log = self.tmp / "docker.log"
        self.env["FAKE_DOCKER_LOG"] = str(self.docker_log)
        return tree

    def test_db_runs_in_compose_service(self):
        tree = self.db_checkout()
        r = run_rig("db", "select 1", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        compose = self.tmp / "verify" / "demo" / "compose.yaml"
        self.assertEqual(
            self.docker_lines(),
            [f"compose -p demo-verify -f {compose} exec -T db psql -At -c select 1"],
        )

    def test_db_and_publish_replace_invalid_utf8(self):
        tree = self.db_checkout()
        self.write_state_file("UP", None)
        (self.state_file.parent / "payload").write_text("{}")
        bad = self.tmp / "bad-output"
        bad.write_text("#!/bin/sh\nprintf '\\377ok\\n'\n")
        bad.chmod(0o755)
        rig_toml = self.tmp / "verify" / "demo" / "rig.toml"
        rig_toml.write_text(rig_toml.read_text() + f'publish = {{ name = "b", cmd = ["{bad}"] }}\n')
        env = {**self.env, "RIG_DOCKER": str(bad)}
        for name, arg in (("db", "select 1"), ("publish", str(self.state_file.parent / "payload"))):
            with self.subTest(name=name):
                r = run_rig(name, arg, "--proof", name, cwd=tree, env=env)
                self.assertEqual((r.returncode, r.stdout), (0, "\ufffdok\n"), r.stderr)
                self.assertIn("\ufffdok\n", self.proof(name))

    def test_commands_expand_the_values_of_the_run(self):
        tree = self.db_checkout()
        rig_toml = self.tmp / "verify" / "demo" / "rig.toml"
        header_log = self.tmp / "header-args"
        rig_toml.write_text(
            rig_toml.read_text().replace('"psql", "-At"', '"{mode}", "{evidence}"')
            + 'call = { header_cmd = ["sh", "-c", '
            + f"""'echo "$0 $1" > {header_log}', "{{mode}}", "{{evidence}}"] }}\n"""
            + "[modes.default]\n[modes.real]\n"
        )
        evidence = self.tmp / "cache" / "demo" / "evidence"
        run_args = ("run", "p", "--dry-run", "--", "{mode}", "{evidence}")
        for mode, name in (("default", "check"), ("real", "r1")):
            with self.subTest(mode=mode):
                values = f"{mode} {evidence / name}"
                for args in (("db", "--dry-run", "select 1"), run_args):
                    r = run_rig(*args, cwd=tree, env=self.env)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertIn(f" {values}", r.stdout)
                run_rig("routes", cwd=tree, env=self.env)
                self.assertEqual(header_log.read_text(), f"{values}\n")
            self.write_state_file("UP", None)
            state = json.loads(self.state_file.read_text())
            self.state_file.write_text(json.dumps({**state, "mode": "real"}))

    def test_db_runs_in_its_cwd(self):
        tree = self.db_checkout()
        (tree / "sub").mkdir()
        fake = self.tmp / "pwd-docker"
        fake.write_text("#!/bin/sh\npwd -P\n")
        fake.chmod(0o755)
        env = {**self.env, "RIG_DOCKER": str(fake)}
        rig_toml = self.tmp / "verify" / "demo" / "rig.toml"
        text = rig_toml.read_text()
        for cwd, expected in (("", rig_toml.parent), (', cwd = "{tree}"', tree)):
            with self.subTest(cwd=cwd):
                rig_toml.write_text(text.replace('"-c"] }', f'"-c"]{cwd} }}'))
                r = run_rig("db", "select 1", cwd=tree / "sub", env=env)
                self.assertEqual((r.returncode, r.stdout), (0, f"{expected.resolve()}\n"), r.stderr)

    def test_db_without_compose_names_the_key(self):
        tree = self.db_checkout(compose=False)
        r = run_rig("db", "select 1", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("fix: add compose to rig.toml", r.stderr)
        self.assertFalse(self.docker_log.exists())

    def test_db_dry_run_runs_nothing(self):
        tree = self.db_checkout()
        r = run_rig("db", "--dry-run", "select 1", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("psql", r.stdout)
        self.assertEqual(self.docker_log.read_text() if self.docker_log.exists() else "", "")

    def test_db_proof_appends_sql(self):
        tree = self.db_checkout()
        self.write_state_file("UP", None)
        for sql in ("insert into t values (1)", "select count(*) from t"):
            r = run_rig("db", "--proof", "seed", sql, cwd=tree, env=self.env)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        proof = self.tmp / "cache" / "demo" / "evidence" / "r1" / "seed.txt"
        self.assertEqual(
            [line for line in proof.read_text().splitlines() if line.startswith("--- ")],
            ["--- sql: insert into t values (1)", "--- sql: select count(*) from t"],
        )

    def proof(self, name: str) -> str:
        return (self.tmp / "cache" / "demo" / "evidence" / "r1" / f"{name}.txt").read_text()

    def up_r1(self, tree: Path) -> None:
        r = run_rig("up", "--run", "r1", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_call_dry_run_runs_nothing(self):
        tree = self.demo_checkout('call = { header_cmd = ["python3", "{skill}/headers.py"] }\n')
        marker = self.tmp / "header-ran"
        (self.tmp / "verify" / "demo" / "headers.py").write_text(
            f"from pathlib import Path\nPath({str(marker)!r}).touch()\nprint('X-Test: 1')\n"
        )
        received = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode()
                received.append((self.command, self.path, body))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

            do_DELETE = do_POST

            def log_message(self, *args):
                pass

        server = QuickHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.write_state_file("UP", None, port=server.server_port)
        evidence = self.tmp / "cache" / "demo" / "evidence" / "r1"
        evidence.mkdir(parents=True)
        (evidence / "dry-post.txt").write_text("existing proof\n")
        for method in ("POST", "DELETE"):
            with self.subTest(method=method):
                received.clear()
                marker.unlink(missing_ok=True)
                before = {p.name: p.read_bytes() for p in evidence.iterdir()}
                args = ("call", f"dry-{method.lower()}", method, "/items", '{"name":"a"}')
                r = run_rig(*args, "--dry-run", cwd=tree, env=self.env)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(received, [])
                self.assertFalse(marker.exists())
                self.assertEqual({p.name: p.read_bytes() for p in evidence.iterdir()}, before)
                self.assertIn(f"{method} http://127.0.0.1:{server.server_port}/items", r.stdout)
                r = run_rig(*args, cwd=tree, env=self.env)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(received, [(method, "/items", '{"name":"a"}')])
                self.assertTrue(marker.exists())
                self.assertIn("STATUS: 200", self.proof(f"dry-{method.lower()}"))

    def test_call_incomplete_response_names_fix(self):
        tree = self.demo_checkout()

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(int(self.path[1:]))
                self.send_header("Content-Length", "10")
                self.end_headers()
                self.wfile.write(b"short")

            def log_message(self, *args):
                pass

        server = QuickHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.write_state_file("UP", None, port=server.server_port)
        for status in (200, 401):
            with self.subTest(status=status):
                r = run_rig("call", "broken", "GET", f"/{status}", cwd=tree, env=self.env)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn("fix: check the app with rig doctor", r.stderr)
                self.assertNotIn("Traceback", r.stderr)

    def answering_run(self, answers: dict[str, tuple[int, list[tuple[str, str]]]]) -> Path:
        """A demo checkout whose run is a server that gives one answer for each path."""

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                status, headers = answers[self.path]
                self.send_response(status)
                for header in headers:
                    self.send_header(*header)
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *args):
                pass

        tree = self.demo_checkout()
        server = QuickHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.write_state_file("UP", None, port=server.server_port)
        return tree

    def test_call_follows_only_a_local_redirect(self):
        tree = self.answering_run(
            {
                "/": (200, []),
                "/local": (302, [("Location", "/")]),
                "/remote": (302, [("Location", "http://verify.invalid/x")]),
            }
        )
        r = run_rig("call", "p", "GET", "/local", cwd=tree, env=self.env)
        self.assertEqual((r.returncode, r.stdout), (0, "ok\n"), r.stderr)
        r = run_rig("call", "p", "GET", "/remote", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("redirects to http://verify.invalid/x, which is not local", r.stderr)
        self.assertIn("\nfix: make the app redirect to 127.0.0.1 or localhost", r.stderr)

    def test_call_names_a_request_that_cannot_be_sent(self):
        tree = self.answering_run({})
        for args in (("/é",), ("/", "-H", "X: a€"), ("/", "-H", "X: a\nb")):
            with self.subTest(args=args):
                r = run_rig("call", "p", "GET", *args, cwd=tree, env=self.env)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertRegex(
                    r.stderr, r"\Aerror: GET http://.+ is not a valid request: .+\nfix: "
                )

    def test_call_appends_to_existing_proof(self):
        tree = self.run_checkout()
        self.up_r1(tree)
        for _ in range(2):
            r = run_rig("call", "list", "GET", "/", cwd=tree, env=self.env)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(
            len([line for line in self.proof("list").splitlines() if line.startswith("--- GET /")]),
            2,
        )

    def test_call_json_parses_body(self):
        tree = self.run_checkout()
        self.up_r1(tree)
        r = run_rig("call", "state", "GET", "/state.json", "--json", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(data["status"], 200)
        self.assertIsInstance(data["body"], dict)
        self.assertEqual(data["body"]["phase"], "UP")

    def test_call_explicit_headers_override_defaults(self):
        tree = self.recording_checkout(
            'call = { header_cmd = ["python3", "-c", "print(\'X-Test: helper\')"] }\n'
        )
        self.up_r1(tree)
        received = self.tmp / "cache" / "demo" / "evidence" / "r1" / "headers.txt"
        cases = (
            ((), "application/json", "helper"),
            (
                ("-H", "Content-Type: text/plain", "-H", "X-Test: explicit"),
                "text/plain",
                "explicit",
            ),
        )
        for extra, content_type, caller in cases:
            with self.subTest(content_type=content_type):
                received.write_text("")
                r = run_rig(
                    "call",
                    "header-precedence",
                    "GET",
                    "/",
                    '{"name":"a"}',
                    *extra,
                    cwd=tree,
                    env=self.env,
                )
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                headers = received.read_text()
                self.assertIn(f"Content-Type: {content_type}\n", headers)
                self.assertIn(f"X-Test: {caller}\n", headers)
                self.assertEqual(headers.lower().count("content-type:"), 1)
                self.assertEqual(headers.lower().count("x-test:"), 1)

    def test_call_header_precedence_ignores_case(self):
        tree = self.recording_checkout(
            'call = { header_cmd = ["python3", "-c", '
            "\"print('content-type: helper/first'); print('CONTENT-TYPE: helper/middle'); "
            "print('content-type: helper/final'); print('x-test: helper')\"] }\n"
        )
        self.up_r1(tree)
        received = self.tmp / "cache" / "demo" / "evidence" / "r1" / "headers.txt"
        cases = (
            (
                ("-H", "Content-Type: text/plain", "-H", "X-Test: explicit"),
                "text/plain",
                "explicit",
                ["Content-Type: text/plain", "X-Test: explicit"],
            ),
            ((), "helper/final", "helper", ["content-type: helper/final", "x-test: helper"]),
            (
                (
                    "-H",
                    "Content-Type: text/first",
                    "-H",
                    "content-type: text/middle",
                    "-H",
                    "Content-Type: text/final",
                    "-H",
                    "x-TEST: explicit",
                ),
                "text/final",
                "explicit",
                ["Content-Type: text/final", "x-TEST: explicit"],
            ),
        )
        for index, (extra, content_type, caller, proof_headers) in enumerate(cases):
            with self.subTest(index=index):
                received.write_text("")
                name = f"header-case-{index}"
                r = run_rig(
                    "call", name, "GET", "/", '{"name":"a"}', *extra, cwd=tree, env=self.env
                )
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                headers = received.read_text().splitlines()
                self.assertEqual(
                    [h.split(": ", 1)[1] for h in headers if h.lower().startswith("content-type:")],
                    [content_type],
                )
                self.assertEqual(
                    [h.split(": ", 1)[1] for h in headers if h.lower().startswith("x-test:")],
                    [caller],
                )
                request_headers = (
                    self.proof(name)
                    .split("REQUEST HEADERS:\n", 1)[1]
                    .split("REQUEST BODY:\n", 1)[0]
                )
                self.assertCountEqual(request_headers.splitlines(), proof_headers)

    def test_call_masks_headers_by_name_pattern(self):
        tree = self.recording_checkout("")
        self.up_r1(tree)
        r = run_rig(
            "call",
            "pattern",
            "GET",
            "/",
            "-H",
            "X-Api-Key: k-secret",
            "-H",
            "X-Auth-Token: t-secret",
            cwd=tree,
            env=self.env,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        proof = self.proof("pattern")
        self.assertIn("X-Api-Key: <masked>", proof)
        self.assertIn("X-Auth-Token: <masked>", proof)
        self.assertNotIn("k-secret", proof)
        self.assertNotIn("t-secret", proof)

    def test_call_masks_secret_headers_in_proof(self):
        tree = self.recording_checkout(
            'call = { header_cmd = ["python3", "-c", '
            "\"print('Authorization: Bearer cmd-secret'); print('Proxy-Authorization: "
            "cmd-proxy-secret'); "
            "print('Cookie: cmd-cookie-secret'); print('X-Apigateway-Api-Userinfo: "
            "caller:demo')\"] }\n"
        )
        self.up_r1(tree)
        received = self.tmp / "cache" / "demo" / "evidence" / "r1" / "headers.txt"
        canonical = ("Authorization", "Proxy-Authorization", "Cookie")
        for index, names in enumerate(
            (canonical, ("aUtHoRiZaTiOn", "pRoXy-AuThOrIzAtIoN", "cOoKiE"), ())
        ):
            with self.subTest(names=names):
                received.write_text("")
                values = (
                    ("Bearer s3cret", "proxy-secret", "cookie-secret")
                    if names
                    else ("Bearer cmd-secret", "cmd-proxy-secret", "cmd-cookie-secret")
                )
                extra = [
                    arg for pair in zip(names, values) for arg in ("-H", f"{pair[0]}: {pair[1]}")
                ]
                name = f"secret-{index}"
                r = run_rig("call", name, "GET", "/", *extra, cwd=tree, env=self.env)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                proof = self.proof(name)
                for header in names or canonical:
                    self.assertIn(f"{header}: <masked>", proof)
                for secret in ("s3cret", "proxy-secret", "cookie-secret", "cmd-secret"):
                    self.assertNotIn(secret, proof)
                self.assertIn("X-Apigateway-Api-Userinfo: caller:demo", proof)
                for value in values:
                    self.assertIn(value, received.read_text())
                self.assertNotIn("<masked>", received.read_text())

    def test_call_needs_up(self):
        tree = self.run_checkout()
        r = run_rig("call", "list", "GET", "/", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("fix: rig up", r.stderr)

    def test_call_rejects_path_without_slash(self):
        tree = self.run_checkout()
        r = run_rig("call", "list", "GET", "@example.com/x", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("'@example.com/x' must start with /", r.stderr)

    def test_call_rejects_malformed_header(self):
        tree = self.demo_checkout()
        for header in ("Authorization Bearer s3cret", ": value", "   : value"):
            with self.subTest(header=header):
                r = run_rig("call", "list", "GET", "/", "-H", header, cwd=tree, env=self.env)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn("a header must have the shape 'Name: value'", r.stderr)
                self.assertNotIn("Traceback", r.stderr)

    def test_cleanup_after_partial_up(self):
        tree = self.run_checkout()
        self.write_state_file("STARTING", None)
        r = run_rig("cleanup", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(self.state_file.exists())

    def test_missing_program_other_than_docker_gets_its_own_fix(self):
        error = FileNotFoundError(2, "No such file or directory", "lsof")
        with (
            mock.patch.object(sys.modules["rig.cli"], "resolve_checkout", side_effect=error),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            self.assertEqual(main(["info"]), 1)
        self.assertIn("'lsof'\nfix: check the path and permissions in the error", err.getvalue())
        self.assertIn("install the program", err.getvalue())
        self.assertNotIn("ocker", err.getvalue())

    def test_missing_docker_reports_fix_and_preserves_recovery(self):
        tree = self.recording_checkout(
            'setup = [ { name = "record", cmd = ["python3", "-c", '
            '"from pathlib import Path; '
            "Path('{tree}/setup-started').write_text('started')\"] } ]\n"
        )
        missing = str(self.tmp / "missing-docker")
        broken_env = {**self.env, "RIG_DOCKER": missing}
        setup_marker = tree / "setup-started"
        evidence = self.tmp / "cache" / "demo" / "evidence" / "r1"
        evidence.mkdir(parents=True, exist_ok=True)
        proof = evidence / "proof.txt"
        proof.write_text("keep this evidence", encoding="utf-8")
        for name in ("up", "cleanup"):
            args = ("--run", "r1") if name == "up" else ()
            r = run_rig(name, *args, cwd=tree, env=broken_env)
            with self.subTest(command=name):
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertEqual(r.stdout, "")
                error, _, fix = r.stderr.partition("\nfix: ")
                self.assertTrue(error.startswith("error:"), r.stderr)
                self.assertIn(name, error)
                self.assertIn(missing, error)
                self.assertIn("RIG_DOCKER", fix)
                self.assertIn("rig cleanup", fix)
            state = json.loads(self.state_file.read_text())
            self.assertEqual(state["phase"], "FAILED")
            self.assertIsNone(state["pid"])
            self.assertEqual(state["evidence"], str(evidence))
            self.assertFalse(setup_marker.exists())
            self.assertFalse((evidence / "env.json").exists())
            self.assertFalse((self.state_file.parent / "app.log").exists())
            self.assertFalse(self.docker_log.exists())
            self.assertEqual(proof.read_text(), "keep this evidence")

        r = run_rig("cleanup", "--json", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout)["evidence"], str(evidence))
        self.assertFalse(self.state_file.parent.exists())
        self.assertEqual(proof.read_text(), "keep this evidence")
        self.assertIn("down -v --remove-orphans", self.docker_log.read_text())

        r = run_rig("up", "--run", "recovered", "--json", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(setup_marker.read_text(), "started")
        self.assertTrue((evidence.parent / "recovered" / "env.json").is_file())
        r = run_rig("cleanup", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(proof.read_text(), "keep this evidence")

    def test_setup_gets_the_callers_path(self):
        tree = self.run_checkout(
            'setup = [ { name = "env", cmd = ["/bin/sh", "{tree}/record-env.sh"] } ]\n'
        )
        (tree / "record-env.sh").write_text(
            'printf "%s\\n%s\\n" "$PATH" "${PYTHONNOUSERSITE-unset}" > "$(dirname '
            '"$0")/child-env"\nexit 1\n',
            encoding="utf-8",
        )
        self.env.pop("PYTHONNOUSERSITE", None)
        self.env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual((tree / "child-env").read_text(), "/usr/bin:/bin:/usr/sbin:/sbin\nunset\n")

    def test_up_refuses_busy_port(self):
        tree = self.run_checkout()
        sock = socket.socket()
        self.addCleanup(sock.close)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", APP_PORT))
        sock.listen()
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"port {APP_PORT} is in use", r.stderr)

    def test_up_names_the_checkout_that_holds_the_port(self):
        tree = self.run_checkout()
        other = self.tmp / "other-checkout"
        other.mkdir()
        holder = subprocess.Popen(
            [sys.executable, str(SERVE), str(APP_PORT), "--bind", "127.0.0.1"],
            cwd=other,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        for _ in range(100):
            if not port_is_free(APP_PORT):
                break
            time.sleep(0.05)
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"pid {holder.pid}", r.stderr)
        self.assertIn(str(other.resolve()), r.stderr)

    def test_cleanup_names_port_that_stays_busy(self):
        tree = self.run_checkout()
        sock = socket.socket()
        self.addCleanup(sock.close)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", APP_PORT))
        sock.listen()
        r = run_rig("cleanup", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"port {APP_PORT}", r.stderr)
        self.assertIn(str(os.getpid()), r.stderr)
        self.assertIn("evidence kept at", r.stderr)
        self.assertIn("fix: ", r.stderr)

    def listen(self, port: int) -> None:
        sock = socket.socket()
        self.addCleanup(sock.close)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        sock.listen()

    def test_cleanup_names_busy_port_from_state(self):
        tree = self.run_checkout()
        self.write_state_file("UP", None, port=DB_PORT)
        self.listen(DB_PORT)
        r = run_rig("cleanup", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"port {DB_PORT}", r.stderr)

    def test_cleanup_skips_pid_that_does_not_own_port(self):
        tree = self.run_checkout()
        sleep = subprocess.Popen(["sleep", "30"])
        self.addCleanup(sleep.wait)
        self.addCleanup(sleep.kill)
        self.write_state_file("UP", sleep.pid)
        r = run_rig("cleanup", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIsNone(sleep.poll())

    APP_PY = """import http.server, json, os, socket, sys
socket.getfqdn = lambda name="": name or "localhost"
port, out = int(sys.argv[1]), sys.argv[2]
with open(os.path.join(out, "env.json"), "w") as f:
    json.dump(sorted(os.environ), f)


class Handler(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        with open(os.path.join(out, "headers.txt"), "a") as f:
            f.write(str(self.headers))
        super().do_GET()


http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
"""
    RECORDING_APP: ClassVar[dict[str, str]] = {
        '["python3", "{skill}/serve.py", "--bind", "127.0.0.1", '
        '"{port.app}"]': '["python3", "{skill}/app.py", "{port.app}", "{evidence}"]',
    }

    def recording_checkout(self, extra: str) -> Path:
        tree = self.run_checkout(extra)
        skill = self.tmp / "verify" / "demo"
        rig_toml = skill / "rig.toml"
        text = rig_toml.read_text(encoding="utf-8")
        for old, new in self.RECORDING_APP.items():
            text = text.replace(old, new)
        rig_toml.write_text(text, encoding="utf-8")
        (skill / "app.py").write_text(self.APP_PY, encoding="utf-8")
        return tree

    MACOS_ENV = frozenset({"LC_CTYPE", "__CF_USER_TEXT_ENCODING"})

    def test_app_env_is_clean(self):
        tree = self.recording_checkout('env = { PORT = "{port.app}", DEMO_FLAG = "1" }\n')
        r = run_rig("up", "--run", "r1", cwd=tree, env={**self.env, "SECRET_TOKEN": "x"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        names = json.loads(
            (self.tmp / "cache" / "demo" / "evidence" / "r1" / "env.json").read_text()
        )
        self.assertEqual(
            [n for n in names if n not in self.MACOS_ENV], ["DEMO_FLAG", "HOME", "PATH", "PORT"]
        )

    def test_probes_send_call_headers(self):
        tree = self.recording_checkout(
            'call = { header_cmd = ["python3", "-c", "print(\'X-Test: 1\')"] }\n'
        )
        r = run_rig("up", "--run", "r1", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        headers = self.tmp / "cache" / "demo" / "evidence" / "r1" / "headers.txt"
        self.assertIn("X-Test: 1", headers.read_text())
        headers.write_text("")
        r = run_rig("doctor", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("X-Test: 1", headers.read_text())

    def test_up_needs_every_ready_probe(self):
        tree = self.run_checkout(
            replace={
                'ready = { name = "listing", url = "{base}/", contains = "Directory listing", '
                "timeout = 10 }": 'ready = [\n  { name = "passes", cmd = ["ps"], contains = "" },\n'
                '  { name = "never", cmd = ["ps"], contains = "never" },\n]',
            }
        )
        rig_toml = self.tmp / "verify" / "demo" / "rig.toml"
        rig_toml.write_text(
            rig_toml.read_text().replace(
                '["python3", "{skill}/serve.py", "--bind", "127.0.0.1", "{port.app}"]',
                '["python3", "-c", "import time; time.sleep(2)"]',
            )
        )
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("never", r.stderr)

    def test_dry_run_prints_commands_and_runs_none(self):
        tree = self.run_checkout()
        r = run_rig("up", "--dry-run", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("compose", r.stdout)
        self.assertIn("serve.py", r.stdout)
        self.assertFalse(self.state_file.exists())
        self.assertEqual(self.docker_log.read_text() if self.docker_log.exists() else "", "")

    def test_resolve_checkout_of_a_clone(self):
        tree = make_checkout(self.tmp, "demo")
        head = subprocess.run(
            ["git", "-C", str(tree), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        found = checkout.resolve_checkout(tree, None)
        self.assertEqual(found, checkout.Checkout(tree.resolve(), "demo", "main", head, True, None))

    def test_resolve_checkout_names_the_repo_of_each_layout(self):
        def git(*args: str) -> None:
            subprocess.run(["git", "-c", "protocol.file.allow=always", *args], check=True)

        source = make_checkout(self.tmp, "source")
        for bare in ("src/app.git", "app/.bare"):
            git("clone", "-q", "--bare", str(source), str(self.tmp / bare))
            git("-C", str(self.tmp / bare), "worktree", "add", "-q", str(self.tmp / bare / "../wt"))
        outer = make_checkout(self.tmp, "outer")
        git("-C", str(outer), "submodule", "--quiet", "add", str(source), "vendor/app")
        for tree, is_main in (
            (self.tmp / "src" / "wt", False),
            (self.tmp / "app" / "wt", False),
            (outer / "vendor" / "app", True),
        ):
            with self.subTest(tree=tree):
                found = checkout.resolve_checkout(tree, None)
                self.assertEqual((found.repo, found.main), ("app", is_main))

    def test_resolve_checkout_of_a_repo_without_commits(self):
        tree = self.tmp / "fresh"
        subprocess.run(["git", "init", "-q", str(tree)], check=True)
        self.assertEqual(
            checkout.resolve_checkout(tree, None),
            checkout.Checkout(tree.resolve(), "fresh", "-", "-", True, None),
        )

    def test_resolve_checkout_refuses_a_path_with_a_newline(self):
        tree = make_checkout(self.tmp, "two\nlines")
        with self.assertRaisesRegex(errors.RigError, "unexpected paths"):
            checkout.resolve_checkout(tree, None)

    def test_resolve_checkout_refuses_the_output_of_an_old_git(self):
        # A git older than 2.31, in a repo without commits.
        out = f"--path-format=absolute\n{self.tmp}\n.git\n{self.tmp}/.git\n"
        old = subprocess.CompletedProcess([], 128, out, "")
        with (
            mock.patch.object(checkout.subprocess, "run", return_value=old),
            self.assertRaisesRegex(errors.RigError, "unexpected paths") as caught,
        ):
            checkout.resolve_checkout(self.tmp, None)
        self.assertIn("run git --version", caught.exception.fix)

    def test_deps_and_base_url_get_the_mode_and_evidence_of_the_run(self):
        tree = self.run_checkout(
            'base_url = "http://127.0.0.1:{port.app}/{mode}"\n'
            'default_mode = "a"\n'
            'deps = { check = ["sh", "-c", "mkdir -p $2/b; echo $0 $1", "{mode}", "{evidence}", '
            '"{run}"], '
            'sync = ["true"] }\n'
            "[modes.a]\n[modes.b]\n"
        )
        evidence = self.tmp / "cache" / "demo" / "evidence" / "r1"
        up = ("up", "--mode", "b", "--run", "r1")
        r = run_rig(*up, "--dry-run", cwd=tree, env=self.env)
        self.assertIn(f"echo $0 $1' b {evidence}", r.stdout, r.stderr)
        r = run_rig(*up, "--json", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(json.loads(r.stdout)["base"].endswith("/b"), r.stdout)
        log = self.state_file.parent / "deps.check.log"
        self.assertEqual(log.read_text(), f"b {evidence}\n")

    def test_launch_plan_lines_match_dry_run(self):
        tree = self.run_checkout()
        r = run_rig("up", "--dry-run", "--json", "--run", "r1", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        cfg = config.load_config(self.tmp / "verify" / "demo")
        with mock.patch.dict(os.environ, self.env):
            lane = lanes.Lane("demo", "main")
            state = run_domain.ServerRun(
                phase=run_domain.Phase.STARTING,
                repo="demo",
                tree=str(tree),
                branch="main",
                head="abc1234",
                mode=cfg.default_mode,
                ports=slots_domain.slot_ports(cfg, 0),
                base="",
                evidence=str(lane.evidence_dir / "r1"),
                started="",
            )
            plan = run_commands.launch(cfg, checkout.resolve_checkout(tree, None), lane, state)
        self.assertEqual(plan.lines(), json.loads(r.stdout)["commands"])
        self.assertTrue(plan.lines()[0].startswith("compose:"))

    def test_up_names_step_that_does_not_start(self):
        tree = self.run_checkout('setup = [ { name = "gone", cmd = ["/nonexistent/bin/tool"] } ]\n')
        r = run_rig("up", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("gone", r.stderr)

    def test_app_env_mode_false_removes_key(self):
        self.full_checkout()
        cfg = config.load_config(self.tmp / "verify" / "demo")
        env = context.app_env(
            cfg, cfg.modes["closed"], {"tree": "/t", "port.app": "18999", "port.db": "18998"}
        )
        self.assertNotIn("AUDIENCES", env)
        self.assertEqual(env["PYTHONPATH"], "/t")

    def test_app_env_without_home(self):
        cfg = config.load_config(self.demo_checkout().parent / "verify" / "demo")
        with mock.patch.dict(os.environ):
            del os.environ["HOME"]
            env = context.app_env(cfg, cfg.modes[cfg.default_mode], {})
        self.assertEqual(list(env), ["PATH"])

    def run_state(self, phase, pid: int | None = None):
        return run_domain.ServerRun(
            phase=phase,
            repo="demo",
            tree=str(self.tmp / "demo"),
            branch="main",
            head="abc1234",
            mode="default",
            pid=pid,
            ports={"app": 18999},
            base="http://127.0.0.1:18999",
            evidence=str(self.tmp / "cache" / "demo" / "evidence" / "r1"),
            started="2026-11-05T10:00:00",
        )

    def test_move_rejects_up_to_starting(self):
        with self.assertRaises(errors.StateError):
            run_domain.move(self.run_state(run_domain.Phase.UP), run_domain.Phase.STARTING)

    def test_db_start_failure_has_fix(self):
        tree = self.db_checkout()
        self.env["RIG_DOCKER"] = str(self.tmp / "missing-docker")
        r = run_rig("db", "select 1", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1)
        self.assertRegex(
            r.stderr, r"\Aerror: db step psql could not start: .+\nfix: check db.cwd in rig.toml"
        )

    def test_call_preserves_repeated_response_headers_in_proof(self):
        tree = self.demo_checkout()

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(int(self.path[1:]))
                self.send_header("Set-Cookie", "first=1")
                self.send_header("Set-Cookie", "second=2")
                self.send_header("Link", "<a>; rel=first")
                self.send_header("Link", "<b>; rel=last")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args):
                pass

        server = QuickHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.write_state_file("UP", None, port=server.server_port)
        for status in (200, 401):
            with self.subTest(status=status):
                name = f"cookies-{status}"
                r = run_rig("call", name, "GET", f"/{status}", "--json", cwd=tree, env=self.env)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                cookies = [
                    line for line in self.proof(name).splitlines() if line.startswith("Set-Cookie:")
                ]
                self.assertEqual(cookies, ["Set-Cookie: <masked>", "Set-Cookie: <masked>"])
                headers = json.loads(r.stdout)["headers"]
                self.assertEqual(headers["Set-Cookie"], "<masked>, <masked>")
                self.assertEqual(headers["Link"], "<a>; rel=first, <b>; rel=last")

    def test_run_checked_replaces_invalid_utf8(self):
        r = process.run_checked(["sh", "-c", r"printf '\377ok'"], "demo step", "fix it")
        self.assertEqual(r.stdout, "\ufffdok")

    def test_run_checked_raises_with_output_tail(self):
        with self.assertRaises(errors.RigError) as caught:
            process.run_checked(["sh", "-c", "printf '%3000s' x; exit 3"], "demo step", "fix it")
        self.assertEqual(caught.exception.msg, "demo step exited 3:\n" + " " * 1999 + "x")

    def test_templates_reaches_every_template_field(self):
        self.full_checkout()
        self.assertEqual(
            validate.templates(config.load_config(self.tmp / "verify" / "demo")),
            [
                ("base_url", "http://127.0.0.1:{port.app}"),
                ("env.PYTHONPATH", "{tree}"),
                ("env.DATABASE_URL", "postgresql://u:p@localhost:{port.db}/x"),
                ("setup[0].cwd", "{tree}"),
                ("setup[0].cmd[0]", "{venv}/bin/python"),
                ("setup[0].cmd[1]", "-c"),
                ("setup[0].cmd[2]", "pass"),
                ("app.cwd", "{run}"),
                ("app.cmd[0]", "python3"),
                ("app.cmd[1]", "{skill}/serve.py"),
                ("app.cmd[2]", "--bind"),
                ("app.cmd[3]", "127.0.0.1"),
                ("app.cmd[4]", "{port.app}"),
                ("ready[0].url", "{base}/ht"),
                ("doctor[0].url", "{base}/openapi.json"),
                ("doctor[1].cmd[0]", "exec"),
                ("doctor[1].cmd[1]", "-T"),
                ("doctor[1].cmd[2]", "db"),
                ("doctor[1].cmd[3]", "true"),
                ("modes.real.env.AUDIENCES", '["http://127.0.0.1:{port.app}"]'),
                ("modes.fake.app.cwd", "{run}"),
                ("modes.fake.app.cmd[0]", "{venv}/bin/python"),
                ("modes.fake.app.cmd[1]", "{skill}/broker.py"),
                ("openapi", "/openapi.json"),
                ("db.cwd", "{skill}"),
                ("db.cmd[0]", "exec"),
                ("db.cmd[1]", "-T"),
                ("db.cmd[2]", "db"),
                ("db.cmd[3]", "psql"),
                ("db.cmd[4]", "-c"),
                ("publish.cwd", "{run}"),
                ("publish.cmd[0]", "{venv}/bin/python"),
                ("publish.cmd[1]", "{skill}/broker.py"),
                ("publish.cmd[2]", "publish"),
                ("queues.cwd", "{run}"),
                ("queues.cmd[0]", "exec"),
                ("queues.cmd[1]", "-T"),
                ("queues.cmd[2]", "db"),
                ("queues.cmd[3]", "true"),
                ("call.header_cmd[0]", "{skill}/broker.py"),
                ("call.header_cmd[1]", "{mode}"),
            ],
        )

    def test_every_probe_kind_has_a_body(self):
        self.assertEqual(set(config.PROBE_KINDS.values()), set(probes.BODIES))

    def probe_failures(
        self, doctor: str, docker: str = "exit 0", **state: object
    ) -> dict[str, str]:
        """The failing probes of a doctor list, run in this process with a docker script."""
        skill = self.tmp / "verify" / "demo"
        skill.mkdir(exist_ok=True)
        (skill / "rig.toml").write_text(
            f'compose = {{ project = "p", file = "c.yml" }}\ndoctor = [{doctor}]\n',
            encoding="utf-8",
        )
        fake = self.tmp / "probe-docker"
        fake.write_text(f"#!/bin/sh\n{docker}\n", encoding="utf-8")
        fake.chmod(0o755)
        cfg = config.load_config(skill)
        run = run_domain.ToolRun(
            **{
                "phase": run_domain.Phase.UP,
                "repo": "demo",
                "tree": str(self.tmp),
                "branch": "main",
                "head": "abc1234",
                "mode": "default",
                "ports": {},
                "base": None,
                "evidence": str(self.tmp),
                "started": "2026-11-05T10:00:00",
                **state,
            }
        )
        subs = {"tree": str(self.tmp), "run": str(self.tmp / "no-run")}
        with mock.patch.dict(os.environ, RIG_DOCKER=str(fake)):
            return probes.failing_probes(
                cfg, run, cfg.doctor, subs, {}, time.monotonic() + HANG_LIMIT
            )

    def test_probes_with_one_name_are_each_checked(self):
        doctor = ", ".join(
            f'{{ name = "a", host_cmd = ["echo", "{word}"], contains = "two" }}'
            for word in ("one", "two")
        )
        self.assertEqual(self.probe_failures(doctor), {"a": "one\n"})

    def test_error_text_of_rig_satisfies_no_probe(self):
        for doctor in (
            '{ name = "a", log = "worker.log", contains = "worker" }',
            '{ name = "a", url = "http://127.0.0.1:1/health", contains = "error" }',
            '{ name = "a", host_cmd = ["/nonexistent/x"], contains = "" }',
        ):
            with self.subTest(doctor=doctor):
                failing = self.probe_failures(doctor)
                self.assertEqual(list(failing), ["a"])
                self.assertRegex(failing["a"], r"\A<.+>\Z")

    CMD_PROBE = '{ name = "a", cmd = ["exec"], contains = "ok" }'

    def test_cmd_probe_shows_why_its_command_failed(self):
        failing = self.probe_failures(self.CMD_PROBE, "echo 'db is not running' >&2; exit 1")
        self.assertEqual(failing, {"a": "<exited 1: db is not running>"})
        self.assertEqual(self.probe_failures(self.CMD_PROBE, "echo ok; exit 1"), {})

    def test_cmd_probe_replaces_invalid_utf8(self):
        self.assertEqual(self.probe_failures(self.CMD_PROBE, "printf '\\377ok'"), {})

    def test_host_cmd_probe_names_a_mode_that_is_gone(self):
        doctor = '{ name = "a", host_cmd = ["true"], contains = "" }'
        with self.assertRaisesRegex(errors.RigError, "mode gone is not in rig.toml"):
            self.probe_failures(doctor, mode="gone")

    def test_parse_queues_reads_rows(self):
        QueueRow = drive_commands.QueueRow
        self.assertEqual(drive_commands.parse_queues("a\t0\t1\t1\n"), [QueueRow("a", 0, 1, 1)])
        self.assertEqual(
            drive_commands.parse_queues(
                "name\tmessages_ready\tmessages_unacknowledged\tconsumers\n"
                "a\t0\t1\t1\n\nb\t3\t0\t2\n"
            ),
            [QueueRow("a", 0, 1, 1), QueueRow("b", 3, 0, 2)],
        )

    def test_publish_dry_run_runs_nothing(self):
        tree = self.demo_checkout(
            'publish = { name = "marker", cmd = ["touch", "{tree}/published"] }\n'
        )
        self.write_state_file("UP", None)
        payload = tree / "payload.json"
        payload.write_text('{"a": 1}')
        for flags in ((), ("--json",)):
            with self.subTest(flags=flags):
                r = run_rig(
                    "publish",
                    str(payload),
                    "--proof",
                    "ev",
                    "--dry-run",
                    *flags,
                    cwd=tree,
                    env=self.env,
                )
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn("touch", r.stdout)
                self.assertIn(str(payload), r.stdout)
                if flags:
                    self.assertEqual(len(json.loads(r.stdout)["commands"]), 1)
                self.assertFalse((tree / "published").exists())
                self.assertFalse((self.tmp / "cache/demo/evidence/r1/ev.txt").exists())

    def test_publish_uses_active_run_and_appends_payload(self):
        tree = self.demo_checkout("""publish = { name = "broker", cmd = ["python3", \
"{skill}/publish.py", "{tree}", "{mode}", "{base}", "{port.app}"], cwd = "{tree}" }
env = { REMOVED = "base" }
[modes.selected]
env = { ACTIVE_MODE = "{mode}", REMOVED = false }
""")
        helper = self.tmp / "verify/demo/publish.py"
        helper.write_text(
            "import json, os, sys\nfrom pathlib import Path\n"
            'Path("published.json").write_text(json.dumps(dict(argv=sys.argv[1:], '
            'cwd=os.getcwd(), mode=os.environ.get("ACTIVE_MODE"), '
            'removed=os.environ.get("REMOVED"), secret=os.environ.get("PARENT_SECRET"))))\n'
            'print("published")\n'
        )
        active = (self.tmp / "active").resolve()
        active.mkdir()
        self.write_state_file("UP", None, port=DB_PORT)
        state = json.loads(self.state_file.read_text())
        state.update(tree=str(active), mode="selected")
        self.state_file.write_text(json.dumps(state))
        payload = (tree / "payload with spaces.json").resolve()
        payload.write_text('{"message": "hello"}')
        for _ in range(2):
            r = run_rig(
                "publish",
                payload.name,
                "--proof",
                "ev",
                "--json",
                "--lane",
                "main",
                cwd=tree,
                env={**self.env, "PARENT_SECRET": "not-for-child"},
            )
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(json.loads(r.stdout)["output"], "published\n")
        sent = json.loads((active / "published.json").read_text())
        self.assertEqual(
            sent,
            {
                "argv": [
                    str(active),
                    "selected",
                    f"http://127.0.0.1:{DB_PORT}",
                    str(DB_PORT),
                    str(payload),
                ],
                "cwd": str(active),
                "mode": "selected",
                "removed": None,
                "secret": None,
            },
        )
        self.assertEqual(self.proof("ev").count('{"message": "hello"}'), 2)

    def test_publish_failures_have_fix(self):
        tree = self.demo_checkout()
        self.write_state_file("UP", None)
        config = self.tmp / "verify/demo/rig.toml"
        original = config.read_text()
        payload = tree / "event.json"
        payload.write_text("{}")
        cases = (
            ("file", ["python3", "-c", "print(1)"], tree / "missing.json", "cannot read"),
            ("executable", [str(self.tmp / "missing-helper")], payload, "could not start"),
            ("exit", ["python3", "-c", "import sys; sys.exit(3)"], payload, "exited 3"),
            ("config", None, payload, "has no publish step"),
        )
        for name, cmd, file, error in cases:
            step = 'publish = { name = "broker", cmd = ' + json.dumps(cmd) + " }\n" if cmd else ""
            config.write_text(original + step)
            with self.subTest(case=name):
                r = run_rig("publish", str(file), cwd=tree, env=self.env)
                self.assertEqual(r.returncode, 1)
                self.assertRegex(r.stderr, rf"\Aerror: publish.+{error}.*\n+fix: .+")

    def test_queues_without_config_names_the_key(self):
        tree = self.demo_checkout()
        for flags in ((), ("--json",)):
            with self.subTest(flags=flags):
                r = run_rig("queues", *flags, "--lane", "main", cwd=tree, env=self.env)
                self.assertEqual(r.returncode, 1)
                self.assertIn("queues", r.stderr)
                if flags:
                    self.assertEqual(set(json.loads(r.stderr)), {"error", "fix"})
                else:
                    self.assertIn("fix:", r.stderr)

    def queue_checkout(self, rows: str = "q\t0\t0\t1\n") -> Path:
        tree = self.demo_checkout("""compose = { project = "demo-verify", file = "compose.yaml" }
queues = { name = "list", cmd = ["exec", "-T", "broker", "queues", "{tree}", "{mode}", "{base}", \
"{port.app}"] }
settle_queues = ["q"]
settle_timeout = 1
""")
        (self.tmp / "verify/demo/compose.yaml").write_text("")
        self.queue_docker = self.tmp / "queue-docker"
        self.env["RIG_DOCKER"] = str(self.queue_docker)
        self.write_queue_output(rows)
        self.write_state_file("UP", None)
        return tree

    def write_queue_output(self, rows: str, code: int = 0) -> None:
        self.queue_docker.write_text(
            "#!/usr/bin/env python3\nimport json, os, sys\nfrom pathlib import Path\n"
            f"Path({str(self.tmp / 'queue-argv.json')!r}).write_text(json.dumps(sys.argv[1:]))\n"
            f"Path({str(self.tmp / 'queue-env.json')!r}).write_text(json.dumps(dict(os.environ)))\n"
            f"sys.stdout.write({rows!r})\nsys.exit({code})\n"
        )
        self.queue_docker.chmod(0o755)

    def test_queues_compose_rows_json_and_errors(self):
        tree = self.queue_checkout(
            "name\tmessages_ready\tmessages_unacknowledged\tconsumers\nq\t0\t1\t2\nother\t3\t0\t0\n"
        )
        state = json.loads(self.state_file.read_text())
        state.update(
            tree=str(self.tmp / "active"),
            ports={"app": DB_PORT},
            base=f"http://127.0.0.1:{DB_PORT}",
        )
        (self.tmp / "active").mkdir()
        self.state_file.write_text(json.dumps(state))
        self.env["DOCKER_HOST"] = "tcp://x"
        for flags in ((), ("--json",)):
            r = run_rig("queues", *flags, "--lane", "main", cwd=tree, env=self.env)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            if flags:
                self.assertEqual(
                    json.loads(r.stdout),
                    [
                        {"name": "q", "ready": 0, "unacked": 1, "consumers": 2},
                        {"name": "other", "ready": 3, "unacked": 0, "consumers": 0},
                    ],
                )
            else:
                self.assertEqual(r.stdout, "q\t0\t1\t2\nother\t3\t0\t0\n")
        self.assertEqual(
            json.loads((self.tmp / "queue-argv.json").read_text()),
            [
                "compose",
                "-p",
                "demo-verify",
                "-f",
                str(self.tmp / "verify/demo/compose.yaml"),
                "exec",
                "-T",
                "broker",
                "queues",
                str(self.tmp / "active"),
                "default",
                f"http://127.0.0.1:{DB_PORT}",
                str(DB_PORT),
            ],
        )
        compose_env = json.loads((self.tmp / "queue-env.json").read_text())
        self.assertEqual(
            (compose_env.get("VERIFY_APP_PORT"), compose_env.get("DOCKER_HOST")),
            (str(DB_PORT), "tcp://x"),
        )
        for rows, code, error in (
            ("bad row\n", 0, "invalid row"),
            ("q\tno\t0\t1\n", 0, "invalid row"),
            ("broker down\n", 3, "exited 3"),
            ("", 0, "could not start"),
        ):
            self.write_queue_output(rows, code)
            if not rows:
                self.env["RIG_DOCKER"] = str(self.tmp / "missing-docker")
            with self.subTest(rows=rows):
                r = run_rig("queues", "--lane", "main", cwd=tree, env=self.env)
                self.assertEqual(r.returncode, 1)
                self.assertRegex(r.stderr, rf"\Aerror: queues.+{error}(.|\n)*\nfix: .+")

    def assert_did_not_settle(self, r: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual((r.returncode, r.stdout), (1, ""), r.stderr)
        self.assertRegex(r.stderr, r"\Aerror: queues did not settle after .*\bq\b")
        self.assertIn("\nfix: rig logs --grep error\n", r.stderr)

    def wait_settle_with_clock(
        self, tree: Path, env: dict[str, str], completed: Path, observed_at: float
    ) -> subprocess.CompletedProcess[str]:
        """Run wait-settle --timeout 60 with a clock at 100, then at observed_at after completed."""
        # Load subprocess before replacing the CLI clock. So its timeout clock stays real.
        launcher = (
            "import runpy, subprocess, sys\nfrom pathlib import Path\n"
            "from unittest import mock\n"
            f"sys.path.insert(0, {str(ROOT / 'src')!r})\n"
            'sys.argv[0] = "rig"\n'
            f"completed = Path({str(completed)!r})\n"
            f"clock = lambda: {observed_at!r} if completed.exists() else 100\n"
            'with mock.patch("time.monotonic", side_effect=clock):\n'
            '    runpy.run_module("rig", run_name="__main__")\n'
        )
        return subprocess.run(
            [sys.executable, "-c", launcher, "wait-settle", "--timeout", "60"],
            check=False,
            cwd=tree,
            env=env,
            capture_output=True,
            text=True,
        )

    def test_wait_settle_names_the_unsettled_queues(self):
        def row(name: str, ready: int, unacked: int) -> drive_commands.QueueRow:
            return drive_commands.QueueRow(name, ready, unacked, 1)

        ctx = mock.Mock()
        ctx.args.timeout, ctx.config.settle_timeout = None, 7
        ctx.config.settle_queues = ("q",)
        for rows, details in (
            ([row("q", 3, 0)], "q (ready=3, unacked=0)"),
            ([row("q", 0, 2)], "q (ready=0, unacked=2)"),
            ([row("other", 0, 0)], "q (missing)"),
            ([], "q (missing)"),
        ):
            with (
                self.subTest(rows=rows),
                mock.patch.object(drive_commands, "read_queues", return_value=rows),
                mock.patch.object(drive_commands, "time") as fake_time,
            ):
                fake_time.monotonic.side_effect = itertools.count(100)
                with self.assertRaises(errors.RigError) as caught:
                    drive_commands.wait_settle(ctx)
                self.assertEqual(caught.exception.msg, f"queues did not settle after 7s: {details}")

    def test_wait_settle_without_a_watched_queue_names_the_key(self):
        tree = self.queue_checkout("q\t5\t2\t0\n")
        rig_toml = self.tmp / "verify/demo/rig.toml"
        rig_toml.write_text(rig_toml.read_text().replace('settle_queues = ["q"]\n', ""))
        r = run_rig("wait-settle", cwd=tree, env=self.env)
        self.assertEqual((r.returncode, r.stdout), (1, ""), r.stderr)
        self.assertIn("error: rig.toml has no settle_queues, so rig watches no queue\n", r.stderr)
        self.assertIn('fix: add settle_queues = ["<queue>"] to rig.toml', r.stderr)

    def test_wait_settle_returns_when_empty(self):
        tree = self.queue_checkout("q\t0\t0\t1\nother\t3\t0\t1\n")
        start = time.monotonic()
        r = run_rig("wait-settle", "--timeout", "30", "--json", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertLess(time.monotonic() - start, HANG_LIMIT)
        self.assertTrue(json.loads(r.stdout)["settled"])
        counter = self.tmp / "polls.txt"
        self.queue_docker.write_text(
            "#!/usr/bin/env python3\nfrom pathlib import Path\n"
            f"counter = Path({str(counter)!r})\n"
            "n = int(counter.read_text()) if counter.exists() else 0\n"
            "counter.write_text(str(n + 1))\n"
            'print("q\\t1\\t0\\t1" if n == 0 else "q\\t0\\t0\\t1")\n'
        )
        start = time.monotonic()
        r = run_rig("wait-settle", "--timeout", "30", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertGreaterEqual(time.monotonic() - start, 0.5)
        self.assertEqual(counter.read_text(), "2")

    def test_wait_settle_bounds_slow_poetry(self):
        tree = self.queue_checkout()
        config = self.tmp / "verify/demo/rig.toml"
        config.write_text('venv = "poetry"\n' + config.read_text())
        venv = self.tmp / "poetry-venv"
        venv.mkdir()
        bin_dir = self.tmp / "poetry-bin"
        bin_dir.mkdir()
        poetry = bin_dir / "poetry"
        poetry.write_text(
            f"#!/usr/bin/env python3\nimport time\ntime.sleep(30)\nprint({str(venv)!r})\n"
        )
        poetry.chmod(0o755)
        env = {**self.env, "PATH": str(bin_dir) + os.pathsep + self.env["PATH"]}
        start = time.monotonic()
        r = run_rig("wait-settle", "--timeout", "0.75", cwd=tree, env=env)
        self.assertLess(time.monotonic() - start, HANG_LIMIT, r.stdout + r.stderr)
        self.assert_did_not_settle(r)

    def test_wait_settle_recalculates_budget_after_poetry(self):
        tree = self.queue_checkout()
        config = self.tmp / "verify/demo/rig.toml"
        config.write_text('venv = "poetry"\n' + config.read_text())
        venv = self.tmp / "poetry-venv"
        venv.mkdir()
        completed = self.tmp / "poetry-completed"
        env = self.fake_poetry(f"touch {completed}\necho {venv}")
        # The queue step has 30 s left, then 0.5 s, then no time. A stale budget is 60 s.
        for observed_at, blocked in ((130, False), (159.5, True), (160, True), (160.5, True)):
            with self.subTest(observed_at=observed_at, blocked=blocked):
                completed.unlink(missing_ok=True)
                self.queue_docker.write_text(
                    "#!/usr/bin/env python3\nimport time\n"
                    f"time.sleep({60 if blocked else 0})\n"
                    'print("q\\t0\\t0\\t1")\n'
                )
                start = time.monotonic()
                r = self.wait_settle_with_clock(tree, env, completed, observed_at)
                self.assertLess(time.monotonic() - start, HANG_LIMIT, r.stdout + r.stderr)
                self.assertTrue(completed.exists())
                if blocked:
                    self.assert_did_not_settle(r)
                else:
                    self.assertEqual((r.returncode, r.stdout), (0, "settled q\n"), r.stderr)

    def test_wait_settle_bounds_blocked_queue_polls(self):
        tree = self.queue_checkout()
        for first_busy in (False, True):
            with self.subTest(first_busy=first_busy):
                counter = self.tmp / "blocked-polls.txt"
                counter.unlink(missing_ok=True)
                self.queue_docker.write_text(
                    "#!/usr/bin/env python3\nimport time\nfrom pathlib import Path\n"
                    f"counter = Path({str(counter)!r})\n"
                    "n = int(counter.read_text()) if counter.exists() else 0\n"
                    "counter.write_text(str(n + 1))\n"
                    f"if not ({first_busy!r} and n == 0):\n    time.sleep(30)\n"
                    'print("q\\t1\\t0\\t1")\n'
                )
                start = time.monotonic()
                r = run_rig("wait-settle", "--timeout", "0.75", cwd=tree, env=self.env)
                self.assertLess(time.monotonic() - start, HANG_LIMIT, r.stdout + r.stderr)
                self.assert_did_not_settle(r)

    def test_wait_settle_rejects_empty_result_at_or_after_deadline(self):
        tree = self.queue_checkout()
        completed = self.tmp / "queue-completed"
        self.queue_docker.write_text(
            "#!/usr/bin/env python3\nfrom pathlib import Path\n"
            'print("q\\t0\\t0\\t1")\n'
            f"Path({str(completed)!r}).touch()\n"
        )
        for observed_at in (160, 160.25):
            with self.subTest(observed_at=observed_at):
                completed.unlink(missing_ok=True)
                r = self.wait_settle_with_clock(tree, self.env, completed, observed_at)
                self.assertTrue(completed.exists())
                self.assert_did_not_settle(r)

    def test_wait_settle_times_out_and_names_queue(self):
        tree = self.queue_checkout()
        self.write_queue_output("q\t3\t0\t1\n")
        start = time.monotonic()
        r = run_rig("wait-settle", "--timeout", "1", cwd=tree, env=self.env)
        self.assertGreaterEqual(time.monotonic() - start, 1)
        self.assert_did_not_settle(r)

    def test_logs_reads_app_log_of_a_failed_start(self):
        tree = self.demo_checkout()
        self.write_state_file("STARTING", None)
        (self.state_file.parent / "app.log").write_text("boot\nTraceback: bad port\n")
        r = run_rig("logs", "--grep", "Traceback", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout, "Traceback: bad port\n")

    def test_closed_output_pipe_is_not_a_failure(self):
        tree = self.demo_checkout()
        for name in ("info", "check"):
            with self.subTest(name=name):
                reader, writer = os.pipe()
                os.close(reader)
                r = subprocess.run(
                    [*rig_cmd(), name],
                    check=False,
                    cwd=tree,
                    env=rig_env(self.env),
                    stdout=writer,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                os.close(writer)
                self.assertEqual((r.returncode, r.stderr), (0, ""))

    def test_logs_tails_app_log(self):
        tree = self.demo_checkout()
        self.write_state_file("UP", None)
        lines = [f"line{i}" for i in range(60)]
        lines[1] = "error line1"
        lines[58] = "error line58"
        (self.state_file.parent / "app.log").write_text("\n".join(lines) + "\n")
        r = run_rig("logs", "--lines", "5", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout, "line55\nline56\nline57\nerror line58\nline59\n")
        r = run_rig("logs", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(r.stdout.splitlines()), 50)
        self.assertEqual(r.stdout.splitlines()[0], "line10")
        r = run_rig("logs", "--lines", "5", "--grep", "error", "--json", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout), {"output": "error line58"})

    def test_stream_limits_handle_boundary_values(self):
        tree = self.queue_checkout()
        (self.state_file.parent / "app.log").write_text("one\ntwo\n")
        for name, option, value in (
            ("wait-settle", "--timeout", "-1"),
            ("wait-settle", "--timeout", "0"),
            ("wait-settle", "--timeout", "nan"),
            ("wait-settle", "--timeout", "inf"),
            ("logs", "--lines", "-1"),
        ):
            with self.subTest(command=name, value=value):
                r = run_rig(name, option, value, cwd=tree, env=self.env)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertRegex(r.stderr, r"\Aerror: .+ must be .+\nfix: .+")
        r = run_rig("logs", "--lines", "0", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout, "\n")

    def test_tracked_files_hold_no_host_name(self):
        host = socket.gethostname().split(".")[0]
        if len(host) < 4 or host in ("localhost", "runner", "ubuntu"):
            self.skipTest("host name too short or too common to scan for")
        for path in tracked_files():
            with self.subTest(path=str(path.relative_to(ROOT))):
                lines = path.read_text(encoding="utf-8").splitlines()
                self.assertEqual([n for n, line in enumerate(lines, 1) if host in line], [])

    def test_rig_has_no_repo_names(self):
        verify = Path.home() / ".agents" / "verify"
        if not verify.is_dir():
            self.skipTest("no ~/.agents/verify")
        # rig's own verify skill is named rig, and rig may name itself.
        names = [
            p.name
            for p in verify.iterdir()
            if p.is_dir() and not p.name.startswith(".") and p.name != "rig"
        ]
        for path in tracked_files():
            text = path.read_text(encoding="utf-8")
            for name in names:
                with self.subTest(path=str(path.relative_to(ROOT)), name=name):
                    self.assertNotIn(name, text)


if __name__ == "__main__":
    unittest.main()
