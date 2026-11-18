"""Tests for rig thoughts (stdlib unittest only)."""
import importlib.util
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
THOUGHTS = ROOT / "src" / "rig" / "thoughts.py"


def run_thoughts(*args: str, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    if "RIG_BIN" in os.environ:
        cmd = shlex.split(os.environ["RIG_BIN"])
    else:
        cmd = [sys.executable, "-m", "rig"]
        env = {**env, "PYTHONPATH": str(ROOT / "src")}
    return subprocess.run([*cmd, "thoughts", *args], cwd=cwd, env=env, capture_output=True, text=True)


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


class Remote:
    def __init__(self, root: Path):
        self.root = root
        seed = root / "seed"
        seed.mkdir(parents=True)
        git(seed, "init", "-q", "-b", "master")
        git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
            "commit", "-q", "--allow-empty", "-m", "init")
        self.bare = root / "remote.git"
        git(root, "clone", "-q", "--bare", str(seed), str(self.bare))

    def clone(self, name: str) -> Path:
        path = self.root / name
        git(self.root, "clone", "-q", str(self.bare), str(path))
        git(path, "config", "user.name", name)
        git(path, "config", "user.email", f"{name}@test")
        git(path, "config", "commit.gpgsign", "false")
        return path


def load_thoughts() -> ModuleType:
    spec = importlib.util.spec_from_file_location("rig_thoughts", THOUGHTS)
    module = importlib.util.module_from_spec(spec)
    sys.modules["rig_thoughts"] = module
    spec.loader.exec_module(module)
    return module


class ThoughtsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        home = self.tmp / "home"
        home.mkdir()
        notify = self.tmp / "notify.sh"
        notify.write_text(f'#!/bin/sh\nprintf "%s\\n" "$1" >> {shlex.quote(str(self.tmp / "notify.txt"))}\n')
        notify.chmod(0o755)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "RIG_THOUGHTS_"))}
        self.env.update(
            HOME=str(home),
            RIG_THOUGHTS_LOG_DIR=str(self.tmp / "logs"),
            RIG_THOUGHTS_HOST="testhost",
            RIG_THOUGHTS_NOTIFY=str(notify),
        )

    def test_harness_clone_has_master(self):
        clone = Remote(self.tmp / "git").clone("a")
        self.assertEqual(git(clone, "rev-parse", "--abbrev-ref", "HEAD"), "master")

    def test_thoughts_help_runs_from_root_without_rig_toml(self):
        r = run_thoughts("--help", cwd=Path("/"), env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        commands = {line.split()[0] for line in r.stdout.splitlines() if line.startswith("    ")}
        self.assertLessEqual({"sync", "init", "status", "unhook"}, commands)

    def test_sync_stub_exits_1_not_implemented(self):
        r = run_thoughts("sync", cwd=self.tmp, env=self.env)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("not implemented", r.stderr)
        self.assertIn("rig thoughts sync", r.stderr)


class PureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.t = load_thoughts()

    def test_default_message_one_path(self):
        self.assertEqual(self.t.default_message(["b.md"]), "Update b.md")

    def test_default_message_many_paths(self):
        self.assertEqual(self.t.default_message(["z.md", "a.md", "m.md"]), "Update a.md and 2 more")

    def test_conflict_name(self):
        self.assertEqual(
            self.t.conflict_name("repos/x/shared/plan.md", "MONDO-1078", "abc1234"),
            "repos/x/shared/plan.md.MONDO-1078-abc1234.conflict",
        )

    def state(self, ok: bool, alerted: bool):
        return self.t.SyncState(
            time="2026-11-18T10:00:00+00:00", ok=ok, exit_code=0 if ok else 1,
            step=None if ok else "push", error=None if ok else "rejected",
            head="abc1234", pushed="abc1234" if ok else None,
            committed=False, conflicts=[], alerted=alerted,
        )

    def test_should_alert_on_first_failure_only(self):
        failed = self.state(ok=False, alerted=False)
        failed_alerted = self.state(ok=False, alerted=True)
        ok = self.state(ok=True, alerted=False)
        self.assertIs(self.t.should_alert(None, failed), True)
        self.assertIs(self.t.should_alert(failed, failed), True)
        self.assertIs(self.t.should_alert(failed_alerted, failed), False)
        self.assertIs(self.t.should_alert(failed, ok), False)

    def test_link_targets_are_absolute(self):
        s = self.t.Settings(
            repo=Path("/h/thoughts"), user="munam", host="testhost",
            log_dir=Path("/h/logs"), lock_wait=300.0, notify=["notify"],
        )
        self.assertEqual(
            self.t.link_targets(s, "rig"),
            {
                "shared": Path("/h/thoughts/repos/rig/shared"),
                "global": Path("/h/thoughts/global"),
                "munam": Path("/h/thoughts/repos/rig/munam"),
            },
        )

    def test_settings_from_env_defaults(self):
        s = self.t.settings_from_env({"HOME": "/h", "USER": "munam", "RIG_THOUGHTS_HOST": "testhost"})
        self.assertEqual(
            (s.repo, s.user, s.host, s.log_dir, s.lock_wait),
            (Path("/h/thoughts"), "munam", "testhost", Path("/h/Library/Logs/rig"), 300.0),
        )


if __name__ == "__main__":
    unittest.main()
