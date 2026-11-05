"""Tests for ai/bin/rig (stdlib unittest only)."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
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
        self.env = {k: v for k, v in os.environ.items() if k != "RIG_REPO" and not k.startswith("GIT_")}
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

    def demo_checkout(self, extra: str = "", replace: dict[str, str] | None = None) -> Path:
        text = (DEMO / "rig.toml").read_text(encoding="utf-8")
        for old, new in (replace or {}).items():
            text = text.replace(old, new)
        skill = self.tmp / "verify" / "demo"
        skill.mkdir()
        (skill / "rig.toml").write_text(text + extra, encoding="utf-8")
        return make_checkout(self.tmp, "demo")

    def test_check_names_bad_ports_type(self):
        tree = self.demo_checkout(replace={"ports = { app = 18999 }": "ports = 5"})
        r = run_rig("check", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("error:", r.stderr)
        self.assertIn("ports", r.stderr)

    def test_check_rejects_unknown_placeholder(self):
        tree = self.demo_checkout(replace={"{port.app}": "{port.nope}"})
        r = run_rig("check", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("port.nope", r.stderr)

    def test_check_rejects_probe_with_url_and_cmd(self):
        tree = self.demo_checkout(
            'ready = { name = "up", url = "http://127.0.0.1:{port.app}/", cmd = ["true"], contains = "x" }\n'
        )
        r = run_rig("check", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("ready", r.stderr)

    REMOTE_DB = 'env = { DATABASE_URL = "postgresql://u:p@db.example.com:5432/x" }\n'

    def test_check_rejects_remote_host(self):
        tree = self.demo_checkout(self.REMOTE_DB)
        r = run_rig("check", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("DATABASE_URL", r.stderr)
        self.assertIn("db.example.com", r.stderr)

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

    def test_check_rejects_unknown_key(self):
        tree = self.demo_checkout(replace={'name = "http"': 'name = "http", cwdd = "{tree}"'})
        r = run_rig("check", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("cwdd", r.stderr)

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

    def full_checkout(self, extra: str = "", replace: dict[str, str] | None = None) -> Path:
        text = self.FULL
        for old, new in (replace or {}).items():
            text = text.replace(old, new)
        tree = self.demo_checkout(text + extra, replace={"{ app = 18999 }": "{ app = 18999, db = 18998 }"})
        (tree / "venv").mkdir()
        (self.tmp / "verify" / "demo" / "broker.py").write_text("", encoding="utf-8")
        (self.tmp / "verify" / "demo" / "compose.yaml").write_text("", encoding="utf-8")
        return tree

    def test_check_passes_every_key(self):
        tree = self.full_checkout()
        r = run_rig("check", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.strip(), "ok demo")

    def test_check_accepts_array_of_ready_probes(self):
        tree = self.full_checkout(replace={
            'ready = { name = "health", url = "{base}/ht", contains = "OK", timeout = 5 }':
            'ready = [\n  { name = "health", url = "{base}/ht", contains = "OK" },\n'
            '  { name = "queue", cmd = ["exec", "-T", "db", "true"], contains = "" },\n]',
        })
        r = run_rig("check", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        cfg = load_rig().load_config(self.tmp / "verify" / "demo")
        self.assertEqual([p.name for p in cfg.ready], ["health", "queue"])
        self.assertEqual(cfg.ready_timeout, 60)

    def test_check_rejects_timeout_in_ready_array(self):
        tree = self.full_checkout(replace={
            'ready = { name = "health", url = "{base}/ht", contains = "OK", timeout = 5 }':
            'ready = [ { name = "health", url = "{base}/ht", contains = "OK", timeout = 5 } ]',
        })
        r = run_rig("check", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("ready[0].timeout", r.stderr)

    def test_check_names_both_ready_shapes(self):
        tree = self.demo_checkout("ready = 5\n")
        r = run_rig("check", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("a table or an array of tables", r.stderr)

    def test_load_config_reads_one_ready_table_as_tuple_of_one(self):
        self.full_checkout()
        cfg = load_rig().load_config(self.tmp / "verify" / "demo")
        self.assertEqual([p.name for p in cfg.ready], ["health"])
        self.assertEqual(cfg.ready_timeout, 5)

    def test_check_rejects_missing_skill_file(self):
        tree = self.full_checkout(replace={"{skill}/broker.py\", \"publish": "{skill}/nope.py\", \"publish"})
        r = run_rig("check", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("publish.cmd[1]", r.stderr)
        self.assertIn("nope.py", r.stderr)

    def test_check_rejects_missing_compose_file(self):
        tree = self.full_checkout(replace={'file = "compose.yaml"': 'file = "gone.yaml"'})
        r = run_rig("check", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("compose.file", r.stderr)
        self.assertIn("gone.yaml", r.stderr)

    def test_check_rejects_unknown_default_mode(self):
        tree = self.full_checkout(replace={'default_mode = "real"': 'default_mode = "nope"'})
        r = run_rig("check", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("default_mode", r.stderr)

    def test_check_rejects_duplicate_port(self):
        tree = self.demo_checkout(replace={"{ app = 18999 }": "{ app = 18999, db = 18999 }"})
        r = run_rig("check", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("18999", r.stderr)

    def test_check_rejects_settle_queues_without_queues(self):
        tree = self.demo_checkout('settle_queues = ["demo.created"]\n')
        r = run_rig("check", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("settle_queues", r.stderr)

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
        self.assertIn("venv", r.stderr)
        self.assertIn("poetry", r.stderr)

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

    def test_check_rejects_unknown_top_key(self):
        tree = self.demo_checkout('bogus = "x"\n')
        r = run_rig("check", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("bogus", r.stderr)

    def test_check_names_table_of_missing_key(self):
        tree = self.demo_checkout('setup = [ { cmd = ["true"] } ]\n')
        r = run_rig("check", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("setup[0].name", r.stderr)

    def test_check_rejects_timeout_in_doctor(self):
        tree = self.full_checkout(replace={'contains = "\\"/items/{item_id}\\""': 'contains = "x", timeout = 5'})
        r = run_rig("check", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("doctor[0].timeout", r.stderr)

    def test_check_names_key_of_unparsable_url(self):
        tree = self.demo_checkout('env = { X = "http://[::1]:8000" }\n')
        r = run_rig("check", cwd=tree, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("env.X", r.stderr)

    def test_rig_repo_expands_home(self):
        self.demo_checkout()
        env = {**self.env, "HOME": str(self.tmp), "RIG_REPO": "~/demo"}
        r = run_rig("check", cwd=self.outside, env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.strip(), "ok demo")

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
