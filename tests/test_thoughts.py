"""Tests for rig thoughts."""
import fcntl
import importlib.util
import json
import os
import shlex
import shutil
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

    def test_init_stub_exits_1_not_implemented(self):
        r = run_thoughts("init", cwd=self.tmp, env=self.env)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("not implemented", r.stderr)
        self.assertIn("rig thoughts init", r.stderr)

    def sync(self, clone: Path, host: str = "testhost", **extra: str) -> subprocess.CompletedProcess:
        env = {**self.env, "RIG_THOUGHTS_REPO": str(clone), "RIG_THOUGHTS_HOST": host, **extra}
        return run_thoughts("sync", cwd=self.tmp, env=env)

    def sync_ok(self, clone: Path, host: str = "testhost", **extra: str) -> None:
        r = self.sync(clone, host, **extra)
        self.assertEqual(r.returncode, 0, r.stderr)

    def sync_state(self) -> dict:
        path = self.tmp / "logs" / "thoughts-sync.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def lines(self, path: Path) -> list[str]:
        return path.read_text().splitlines() if path.exists() else []

    def test_same_note_edit_converges_with_conflict_copy(self):
        remote = Remote(self.tmp / "git")
        a, b = remote.clone("a"), remote.clone("b")
        (a / "n.md").write_text("A\n")
        (b / "n.md").write_text("B\n")
        self.sync_ok(a)
        self.sync_ok(b, host="hostB")
        self.sync_ok(a)
        self.assertEqual(git(a, "rev-parse", "HEAD^{tree}"), git(b, "rev-parse", "HEAD^{tree}"))
        b_sha = git(b, "rev-parse", "--short=7", "HEAD^1")
        for clone in (a, b):
            self.assertEqual((clone / "n.md").read_text(), "A\n")
            self.assertEqual((clone / f"n.md.hostB-{b_sha}.conflict").read_text(), "B\n")

    def test_modify_delete_keeps_changed_file(self):
        remote = Remote(self.tmp / "git")
        a, b = remote.clone("a"), remote.clone("b")
        (a / "n.md").write_text("base\n")
        self.sync_ok(a)
        self.sync_ok(b)
        (a / "n.md").unlink()
        (b / "n.md").write_text("B\n")
        self.sync_ok(a)
        self.sync_ok(b)
        self.sync_ok(a)
        for clone in (a, b):
            self.assertEqual((clone / "n.md").read_text() if (clone / "n.md").exists() else None, "B\n")
            self.assertEqual(git(clone, "ls-files", "*.conflict"), "")

    def test_delete_modify_keeps_changed_file(self):
        remote = Remote(self.tmp / "git")
        a, b = remote.clone("a"), remote.clone("b")
        (a / "n.md").write_text("base\n")
        self.sync_ok(a)
        self.sync_ok(b)
        (a / "n.md").write_text("A\n")
        (b / "n.md").unlink()
        self.sync_ok(a)
        self.sync_ok(b)
        self.assertEqual((b / "n.md").read_text() if (b / "n.md").exists() else None, "A\n")
        self.assertEqual(git(b, "ls-files", "*.conflict"), "")

    def test_binary_conflict_gets_copy(self):
        remote = Remote(self.tmp / "git")
        a, b = remote.clone("a"), remote.clone("b")
        (a / "n.bin").write_bytes(b"\x00A")
        (b / "n.bin").write_bytes(b"\x00B")
        self.sync_ok(a)
        self.sync_ok(b, host="hostB")
        b_sha = git(b, "rev-parse", "--short=7", "HEAD^1")
        self.assertEqual((b / "n.bin").read_bytes(), b"\x00A")
        self.assertEqual((b / f"n.bin.hostB-{b_sha}.conflict").read_bytes(), b"\x00B")

    def test_second_sync_without_change_makes_no_commit(self):
        a = Remote(self.tmp / "git").clone("a")
        (a / "a.md").write_text("a\n")
        self.sync_ok(a)
        before = git(a, "rev-list", "--count", "HEAD")
        self.sync_ok(a)
        self.assertEqual(git(a, "rev-list", "--count", "HEAD"), before)

    def test_same_paths_same_message(self):
        remote = Remote(self.tmp / "git")
        subjects = []
        for name in ("a", "b"):
            clone = remote.clone(name)
            (clone / "b.md").write_text(f"{name}\n")
            (clone / "a.md").write_text(f"{name}\n")
            git(clone, "add", "b.md", "a.md")
            r = self.sync(clone)
            subjects.append(git(clone, "log", "-1", "--no-merges", "--format=%s"))
        self.assertEqual(subjects, ["Update a.md and 1 more", "Update a.md and 1 more"], r.stderr)

    def test_state_file_records_success(self):
        a = Remote(self.tmp / "git").clone("a")
        (a / "a.md").write_text("a\n")
        self.sync(a)
        state = self.sync_state()
        self.assertIs(state.get("ok"), True)
        self.assertEqual(state.get("pushed"), git(a, "rev-parse", "HEAD"))
        self.assertEqual(len(self.lines(self.tmp / "logs" / "thoughts-sync.log")), 1)

    def test_unreachable_remote_keeps_commit_and_next_run_pushes(self):
        a = Remote(self.tmp / "git").clone("a")
        url = git(a, "config", "remote.origin.url")
        count = int(git(a, "rev-list", "--count", "HEAD"))
        (a / "a.md").write_text("a\n")
        git(a, "config", "remote.origin.url", str(self.tmp / "missing.git"))
        r = self.sync(a)
        self.assertEqual((r.returncode, self.sync_state().get("step")), (1, "fetch"), r.stderr)
        self.assertEqual(int(git(a, "rev-list", "--count", "HEAD")), count + 1)
        git(a, "config", "remote.origin.url", url)
        self.sync_ok(a)
        self.assertEqual(git(a, "ls-remote", "origin", "master").split()[0], git(a, "rev-parse", "HEAD"))

    def test_rejected_push_merges_once_and_pushes(self):
        remote = Remote(self.tmp / "git")
        a, b = remote.clone("a"), remote.clone("b")
        (b / "b.md").write_text("b\n")
        git(b, "add", "b.md")
        git(b, "commit", "-q", "-m", "b")
        b_sha = git(b, "rev-parse", "HEAD")
        real = shutil.which("git")
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        mark = self.tmp / "pushed-b"
        shim = bin_dir / "git"
        shim.write_text(
            "#!/bin/sh\n"
            f'case " $* " in *" push "*) if [ ! -e {shlex.quote(str(mark))} ]; then '
            f"touch {shlex.quote(str(mark))}; {shlex.quote(real)} -C {shlex.quote(str(b))} push -q origin HEAD:master; fi;; esac\n"
            f'exec {shlex.quote(real)} "$@"\n'
        )
        shim.chmod(0o755)
        (a / "a.md").write_text("a\n")
        r = self.sync(a, PATH=f"{bin_dir}{os.pathsep}{self.env['PATH']}")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(mark.exists())
        self.assertEqual(git(a, "ls-remote", "origin", "master").split()[0], git(a, "rev-parse", "HEAD"))
        subprocess.run(["git", "-C", str(a), "merge-base", "--is-ancestor", b_sha, "HEAD"], check=True)

    def test_push_rejected_by_hook_keeps_git_stderr(self):
        remote = Remote(self.tmp / "git")
        a = remote.clone("a")
        hook = remote.bare / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\necho rig-test-hook-says-no >&2\nexit 1\n")
        hook.chmod(0o755)
        (a / "a.md").write_text("a\n")
        r = self.sync(a)
        state = self.sync_state()
        self.assertEqual((r.returncode, state.get("step")), (1, "push"), r.stderr)
        self.assertIn("rig-test-hook-says-no", state.get("error") or "")

    def test_failed_merge_commit_is_aborted(self):
        remote = Remote(self.tmp / "git")
        a, b = remote.clone("a"), remote.clone("b")
        (a / "n.md").write_text("A\n")
        (b / "n.md").write_text("B\n")
        self.sync_ok(a)
        hook = b / ".git" / "hooks" / "commit-msg"
        hook.write_text('#!/bin/sh\ngrep -q "^Merge" "$1" && exit 1\nexit 0\n')
        hook.chmod(0o755)
        r = self.sync(b)
        self.assertEqual((r.returncode, self.sync_state().get("step")), (1, "merge"), r.stderr)
        self.assertFalse((b / ".git" / "MERGE_HEAD").exists())
        self.assertEqual((b / "n.md").read_text(), "B\n")

    def test_conflict_beside_staged_rename_from_updates_md_syncs(self):
        remote = Remote(self.tmp / "git")
        a, b = remote.clone("a"), remote.clone("b")
        (a / "UPDATES.md").write_text("log\n")
        self.sync_ok(a)
        self.sync_ok(b)
        (a / "UPDATES.md").rename(a / "OLD.md")
        (a / "n.md").write_text("A\n")
        self.sync_ok(a)
        (b / "n.md").write_text("B\n")
        self.sync_ok(b, host="hostB")
        self.assertEqual((b / "OLD.md").read_text(), "log\n")
        self.assertFalse((b / "UPDATES.md").exists())

    def test_two_failures_one_notification_success_none(self):
        a = Remote(self.tmp / "git").clone("a")
        url = git(a, "config", "remote.origin.url")
        git(a, "config", "remote.origin.url", str(self.tmp / "missing.git"))
        first, second = self.sync(a), self.sync(a)
        git(a, "config", "remote.origin.url", url)
        third = self.sync(a)
        self.assertEqual((first.returncode, second.returncode, third.returncode), (1, 1, 0), third.stderr)
        self.assertEqual(len(self.lines(self.tmp / "notify.txt")), 1)

    def test_crash_during_notification_alerts_on_next_run(self):
        a = Remote(self.tmp / "git").clone("a")
        git(a, "config", "remote.origin.url", str(self.tmp / "missing.git"))
        crash = self.tmp / "crash.sh"
        crash.write_text("#!/bin/sh\nkill -9 $PPID\n")
        crash.chmod(0o755)
        killed = self.sync(a, RIG_THOUGHTS_NOTIFY=str(crash))
        self.assertEqual(killed.returncode, -9, killed.stderr)
        self.sync(a)
        self.assertEqual(len(self.lines(self.tmp / "notify.txt")), 1)

    def test_missing_repo_records_lock_failure_and_alerts(self):
        r = self.sync(self.tmp / "missing")
        self.assertEqual((r.returncode, self.sync_state().get("step")), (1, "lock"), r.stderr)
        self.assertEqual(len(self.lines(self.tmp / "notify.txt")), 1)
        self.assertNotIn("Traceback", r.stderr)

    def test_missing_notify_program_still_records_failure(self):
        a = Remote(self.tmp / "git").clone("a")
        git(a, "config", "remote.origin.url", str(self.tmp / "missing.git"))
        r = self.sync(a, RIG_THOUGHTS_NOTIFY=str(self.tmp / "no-such-notify"))
        self.assertEqual((r.returncode, self.sync_state().get("step")), (1, "fetch"), r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_parallel_syncs_both_succeed(self):
        a = Remote(self.tmp / "git").clone("a")
        (a / "a.md").write_text("a\n")
        env = {**self.env, "RIG_THOUGHTS_REPO": str(a)}
        if "RIG_BIN" in os.environ:
            cmd = shlex.split(os.environ["RIG_BIN"])
        else:
            cmd = [sys.executable, "-m", "rig"]
            env["PYTHONPATH"] = str(ROOT / "src")
        procs = [subprocess.Popen([*cmd, "thoughts", "sync"], cwd=self.tmp, env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(2)]
        codes = [p.wait(timeout=120) for p in procs]
        for p in procs:
            p.stdout.close()
            p.stderr.close()
        self.assertEqual(codes, [0, 0])
        self.assertEqual(subprocess.run(["git", "-C", str(a), "fsck", "--no-dangling"], capture_output=True).returncode, 0)

    def test_lock_wait_timeout_exits_75(self):
        a = Remote(self.tmp / "git").clone("a")
        self.sync(a)
        state = self.tmp / "logs" / "thoughts-sync.json"
        before = state.read_bytes() if state.exists() else None
        with open(a / ".git" / "rig-sync.lock", "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            r = self.sync(a, RIG_THOUGHTS_LOCK_WAIT="1")
        self.assertEqual(r.returncode, 75, r.stderr)
        self.assertIsNotNone(before)
        self.assertEqual(state.read_bytes(), before)

    def test_lock_released_after_killed_holder(self):
        a = Remote(self.tmp / "git").clone("a")
        holder = subprocess.Popen(
            [sys.executable, "-c",
             "import fcntl, sys, time\n"
             "f = open(sys.argv[1], 'a')\n"
             "fcntl.flock(f, fcntl.LOCK_EX)\n"
             "print('locked', flush=True)\n"
             "time.sleep(60)\n",
             str(a / ".git" / "rig-sync.lock")],
            stdout=subprocess.PIPE, text=True,
        )
        self.assertEqual(holder.stdout.readline().strip(), "locked")
        holder.kill()
        holder.wait()
        holder.stdout.close()
        self.sync_ok(a, RIG_THOUGHTS_LOCK_WAIT="5")

    def test_leftover_merge_head_is_aborted_then_synced(self):
        remote = Remote(self.tmp / "git")
        a, b = remote.clone("a"), remote.clone("b")
        (a / "n.md").write_text("A\n")
        self.sync_ok(a)
        (b / "n.md").write_text("B\n")
        git(b, "add", "n.md")
        git(b, "commit", "-q", "-m", "b")
        git(b, "fetch", "-q", "origin")
        subprocess.run(["git", "-C", str(b), "merge", "origin/master"], capture_output=True)
        self.assertTrue((b / ".git" / "MERGE_HEAD").exists())
        self.sync_ok(b)
        self.assertFalse((b / ".git" / "MERGE_HEAD").exists())

    def test_rerere_enabled_repo_still_gets_conflict_copy(self):
        remote = Remote(self.tmp / "git")
        a, b = remote.clone("a"), remote.clone("b")
        git(b, "config", "rerere.enabled", "true")
        git(b, "config", "rerere.autoUpdate", "true")
        (a / "n.md").write_text("A\n")
        self.sync_ok(a)
        (b / "n.md").write_text("B\n")
        git(b, "add", "n.md")
        git(b, "commit", "-q", "-m", "b")
        git(b, "fetch", "-q", "origin")
        subprocess.run(["git", "-C", str(b), "merge", "origin/master"], capture_output=True)
        (b / "n.md").write_text("B\n")
        git(b, "rerere")
        git(b, "merge", "--abort")
        self.sync_ok(b, host="hostB")
        b_sha = git(b, "rev-parse", "--short=7", "HEAD^1")
        self.assertEqual((b / f"n.md.hostB-{b_sha}.conflict").read_text(), "B\n")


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

    def test_settings_from_env_empty_override_uses_default(self):
        s = self.t.settings_from_env({
            "HOME": "/h", "USER": "u", "RIG_THOUGHTS_HOST": "testhost",
            "RIG_THOUGHTS_REPO": "", "RIG_THOUGHTS_LOG_DIR": "", "RIG_THOUGHTS_NOTIFY": "",
        })
        self.assertEqual(
            (s.repo, s.log_dir, s.notify[0]),
            (Path("/h/thoughts"), Path("/h/Library/Logs/rig"), "osascript"),
        )

    def test_settings_from_env_empty_lock_wait_uses_default(self):
        s = self.t.settings_from_env({"HOME": "/h", "USER": "u", "RIG_THOUGHTS_HOST": "h", "RIG_THOUGHTS_LOCK_WAIT": ""})
        self.assertEqual(s.lock_wait, 300.0)


if __name__ == "__main__":
    unittest.main()
