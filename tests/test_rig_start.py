"""Tests for the start of rig: what a help command loads, and what it prints."""

import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
COMMANDS = (
    "up",
    "doctor",
    "cleanup",
    "check",
    "info",
    "routes",
    "db",
    "call",
    "run",
    "publish",
    "wait-settle",
    "logs",
    "queues",
)
LATE_MODULES = {"rig.run_commands", "rig.drive_commands", "http.client", "ssl"}


class StartTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(tmp.name)
        self.addCleanup(tmp.cleanup)
        self.env = {k: v for k, v in os.environ.items() if k not in ("FORCE_COLOR", "PYTHONPATH")}
        self.env.update(HOME=str(self.tmp), COLUMNS="80", NO_COLOR="1", PYTHON_COLORS="0")

    def run_python(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, *args],
            check=False,
            cwd=self.tmp,
            env={**self.env, "PYTHONPATH": str(SRC)},
            capture_output=True,
            text=True,
        )

    def run_rig(self, *args: str) -> subprocess.CompletedProcess:
        if "RIG_BIN" not in os.environ:
            return self.run_python("-m", "rig", *args)
        return subprocess.run(
            [*shlex.split(os.environ["RIG_BIN"]), *args],
            check=False,
            cwd=self.tmp,
            env=self.env,
            capture_output=True,
            text=True,
        )

    def test_help_does_not_load_the_run_modules(self):
        for words in [(), *((name,) for name in COMMANDS), ("thoughts",), ("mem",)]:
            with self.subTest(words=words):
                r = self.run_python("-X", "importtime", "-m", "rig", *words, "--help")
                self.assertEqual(r.returncode, 0, r.stderr)
                loaded = {line.rsplit("|", 1)[-1].strip() for line in r.stderr.splitlines()}
                self.assertEqual(loaded & LATE_MODULES, set())

    def test_each_command_answers_help_with_an_example(self):
        for name in COMMANDS:
            with self.subTest(command=name):
                r = self.run_rig(name, "--help")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("Example:", r.stdout)

    def test_unknown_mem_word_is_an_error(self):
        r = self.run_rig("mem", "nonsense")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("usage: rig mem", r.stderr)


if __name__ == "__main__":
    unittest.main()
