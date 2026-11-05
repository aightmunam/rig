"""Tests for ai/bin/rig (stdlib unittest only)."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType

HERE = Path(__file__).resolve().parent
AI = HERE.parent
SCRIPT = AI / "bin" / "rig"
FIXTURES = HERE / "fixtures" / "rig"
DEMO = FIXTURES / "demo"
FAKE_DOCKER = FIXTURES / "fake-docker"

GROUPS = {
    "Health and cleanup": ["up", "doctor", "cleanup", "check"],
    "Inspection": ["info", "routes", "db"],
    "Interaction": ["call", "publish", "wait-settle"],
    "Streaming": ["logs", "queues"],
}


def make_checkout(tmp: Path, name: str) -> Path:
    tree = tmp / name
    tree.mkdir(parents=True)
    git = ["git", "-C", str(tree)]
    subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
    subprocess.run(
        [*git, "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
         "commit", "-q", "--allow-empty", "-m", "init"],
        check=True,
    )
    return tree


def run_rig(*args, cwd, env) -> subprocess.CompletedProcess:
    assert SCRIPT.exists(), "rig not found"
    return subprocess.run([str(SCRIPT), *args], cwd=cwd, env=env, capture_output=True, text=True)


def load_rig() -> ModuleType:
    assert SCRIPT.exists(), "rig not found"
    loader = importlib.machinery.SourceFileLoader("rig", str(SCRIPT))
    spec = importlib.util.spec_from_file_location("rig", SCRIPT, loader=loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules["rig"] = module
    loader.exec_module(module)
    return module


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

    def test_help_groups_commands(self):
        r = run_rig("--help", cwd=self.outside, env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        headings = list(GROUPS)
        starts = [r.stdout.find(h + ":") for h in headings]
        self.assertTrue(all(s >= 0 for s in starts), r.stdout)
        self.assertEqual(starts, sorted(starts), r.stdout)
        ends = starts[1:] + [len(r.stdout)]
        for heading, start, end in zip(headings, starts, ends):
            listed = {line.split()[0] for line in r.stdout[start:end].splitlines()[1:] if line.strip()}
            for name in GROUPS[heading]:
                with self.subTest(heading=heading, name=name):
                    self.assertIn(name, listed)

    def test_subcommand_help_has_example(self):
        r = run_rig("call", "--help", cwd=self.outside, env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Example:", r.stdout)

    def test_destructive_commands_have_dry_run(self):
        commands = load_rig().COMMANDS
        destructive = {name for name, c in commands.items() if c.destructive}
        self.assertEqual(destructive, {"up", "cleanup", "db", "publish"})
        for name in destructive:
            with self.subTest(name=name):
                r = run_rig(name, "--help", cwd=self.outside, env=self.env)
                self.assertIn("--dry-run", r.stdout)

    def test_error_outside_checkout_names_the_fix(self):
        r = run_rig("info", cwd=self.outside, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("fix: cd into", r.stderr)

    def test_json_error_has_fix(self):
        r = run_rig("info", "--json", cwd=self.outside, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(set(json.loads(r.stderr)), {"error", "fix"})

    def test_missing_config_names_verifier(self):
        tree = make_checkout(self.tmp, "demo")
        r = run_rig("info", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("run the verifier skill", r.stderr)

    def test_load_config_reads_demo(self):
        self.assertEqual(load_rig().load_config(DEMO).ports, {"app": 18999})

    def test_expand_unknown_name_raises_config_error(self):
        rig = load_rig()
        self.assertEqual(rig.expand("{port.app}/x", {"port.app": "18999"}), "18999/x")
        with self.assertRaises(rig.ConfigError):
            rig.expand("{nope}", {"port.app": "18999"})

    def test_emit_json_prints_data(self):
        rig = load_rig()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = rig.emit(rig.Result(code=0, data={"a": 1}, text="a is 1"), True)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue()), {"a": 1})

    def test_rig_has_no_repo_names(self):
        verify = Path.home() / ".agents" / "verify"
        if not verify.is_dir():
            self.skipTest("no ~/.agents/verify")
        names = [p.name for p in verify.iterdir() if p.is_dir() and not p.name.startswith(".")]
        paths = [
            AI / "bin" / "rig",
            AI / "bin" / "rewrite-refs",
            HERE / "test_rig.py",
            HERE / "test_rewrite_refs.py",
            *(p for p in FIXTURES.rglob("*") if p.is_file()),
        ]
        for path in paths:
            if not path.exists():
                continue
            text = path.read_text(encoding="utf-8")
            for name in names:
                with self.subTest(path=path.name, name=name):
                    self.assertNotIn(name, text)


if __name__ == "__main__":
    unittest.main()
