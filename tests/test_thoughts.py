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
import unittest.mock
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


def case_insensitive_tmp() -> bool:
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "a").touch()
        return (Path(d) / "A").exists()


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
        self.assertEqual(subprocess.run(["git", "-C", str(a), "merge-base", "--is-ancestor", b_sha, "HEAD"]).returncode, 0)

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

    def test_missing_git_binary_records_failure(self):
        a = Remote(self.tmp / "git").clone("a")
        empty = self.tmp / "empty-bin"
        empty.mkdir()
        r = self.sync(a, PATH=str(empty))
        self.assertEqual((r.returncode, self.sync_state().get("ok")), (1, False), r.stderr)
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

    def stopped_merge(self) -> tuple[Remote, Path]:
        remote = Remote(self.tmp / "git")
        a, b = remote.clone("a"), remote.clone("b")
        for clone, n, m in ((a, "base", "base"), (b, "B", "B-m"), (a, "A", "base")):
            if clone == b:
                git(b, "pull", "-q")
            (clone / "n.md").write_text(n + "\n")
            (clone / "m.md").write_text(m + "\n")
            git(clone, "add", "-A")
            git(clone, "commit", "-q", "-m", n)
            if n != "A":
                git(clone, "push", "-q", "origin", "master")
        git(a, "fetch", "-q")
        subprocess.run(["git", "-C", str(a), "merge", "origin/master"], capture_output=True)
        self.assertTrue((a / ".git" / "MERGE_HEAD").exists())
        return remote, a

    def holds_text(self, clone: Path, text: str) -> bool:
        return any(p.is_file() and text in p.read_text() for p in clone.rglob("*") if ".git" not in p.parts)

    def test_recover_keeps_note_saved_into_stopped_merge(self):
        remote, a = self.stopped_merge()
        (a / "n.md").write_text("USER-EDIT-n\n")
        r = self.sync(a)
        in_remote = subprocess.run(["git", "-C", str(remote.bare), "grep", "-q", "USER-EDIT-n", "HEAD"]).returncode == 0
        self.assertEqual((r.returncode, self.holds_text(a, "USER-EDIT-n"), in_remote), (0, True, True), r.stderr)

    def test_recover_clears_stopped_merge_with_edit_to_clean_path(self):
        _, a = self.stopped_merge()
        (a / "n.md").write_text("USER-EDIT-n\n")
        (a / "m.md").write_text("USER-EDIT-m\n")
        r = self.sync(a)
        self.assertEqual(
            (r.returncode, (a / ".git" / "MERGE_HEAD").exists(),
             self.holds_text(a, "USER-EDIT-n"), self.holds_text(a, "USER-EDIT-m")),
            (0, False, True, True), r.stderr,
        )

    def test_recover_makes_no_copy_of_clean_merged_remote_file(self):
        _, a = self.stopped_merge()
        self.sync_ok(a)
        self.assertEqual([p.name for p in a.glob("m.md.*.conflict")], [])

    def test_recover_write_error_records_failed_state(self):
        _, a = self.stopped_merge()
        a.chmod(0o555)
        self.addCleanup(a.chmod, 0o755)
        r = self.sync(a)
        state = self.sync_state()
        self.assertEqual((r.returncode, state.get("ok"), state.get("step"), len(self.lines(self.tmp / "notify.txt"))),
                         (1, False, "recover", 1), r.stderr)

    def test_stale_index_lock_is_removed(self):
        results = []
        for age in (3600, 0):
            a = Remote(self.tmp / f"git{age}").clone("a")
            (a / "n.md").write_text("n\n")
            lock = a / ".git" / "index.lock"
            lock.write_text("")
            os.utime(lock, (lock.stat().st_mtime - age,) * 2)
            results.append((self.sync(a).returncode, self.sync_state().get("step")))
        self.assertEqual(results, [(0, None), (1, "commit")])

    def test_bad_env_gives_one_line_error(self):
        a = Remote(self.tmp / "git").clone("a")
        logfile = self.tmp / "logfile"
        logfile.write_text("")
        bad_wait = self.sync(a, RIG_THOUGHTS_LOCK_WAIT="5m")
        bad_log = self.sync(a, RIG_THOUGHTS_LOG_DIR=str(logfile))
        self.env.pop("USER", None)
        no_user = self.sync(a)
        self.assertEqual(
            [(r.returncode, "Traceback" in r.stderr) for r in (bad_wait, bad_log, no_user)]
            + [bad_wait.stderr.startswith("error:") and "RIG_THOUGHTS_LOCK_WAIT" in bad_wait.stderr],
            [(1, False), (1, False), (0, False), True], no_user.stderr,
        )

    def test_bad_lock_wait_or_missing_home_gives_one_line_error(self):
        a = Remote(self.tmp / "git").clone("a")
        results = [self.sync(a, RIG_THOUGHTS_LOCK_WAIT=wait) for wait in ("nan", "-1")]
        self.env.pop("HOME")
        no_home = self.sync(a)
        self.assertEqual(
            [(r.returncode, len([l for l in r.stderr.splitlines() if l.startswith("error:")])) for r in results]
            + [(no_home.returncode, "Traceback" in no_home.stderr)],
            [(1, 1), (1, 1), (1, False)], no_home.stderr,
        )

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

    def checkout(self, name: str = "code") -> Path:
        path = self.tmp / name
        path.mkdir()
        git(path, "init", "-q", "-b", "main")
        git(path, "config", "user.name", "t")
        git(path, "config", "user.email", "t@t")
        git(path, "config", "commit.gpgsign", "false")
        git(path, "commit", "-q", "--allow-empty", "-m", "init")
        return path

    def thoughts(self, *args: str, cwd: Path, repo: Path | None = None) -> subprocess.CompletedProcess:
        if repo is None:
            repo = self.tmp / "thoughts"
            repo.mkdir(exist_ok=True)
            git(repo, "init", "-q")
        env = {**self.env, "RIG_THOUGHTS_REPO": str(repo), "USER": "tester"}
        return run_thoughts(*args, cwd=cwd, env=env)

    def init(self, cwd: Path, *args: str) -> list[dict]:
        r = self.thoughts("init", "--json", *args, cwd=cwd)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_init_makes_three_links_and_exclude(self):
        code = self.checkout()
        self.init(code)
        central = self.tmp / "thoughts"
        self.assertEqual(
            {name: os.readlink(code / "thoughts" / name) for name in ("shared", "global", "tester")},
            {
                "shared": str(central / "repos/code/shared"),
                "global": str(central / "global"),
                "tester": str(central / "repos/code/tester"),
            },
        )
        self.assertIn("/thoughts", (code / ".git" / "info" / "exclude").read_text().splitlines())

    def tree(self, *roots: Path) -> list[tuple[str, str]]:
        found = []
        for root in roots:
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d != ".git"]
                for name in sorted(dirnames + filenames):
                    path = Path(dirpath) / name
                    found.append((str(path), os.readlink(path) if path.is_symlink() else
                                  path.read_text() if path.is_file() else "dir"))
        return sorted(found)

    def test_init_twice_same_tree(self):
        code = self.checkout()
        self.init(code)
        roots = (code / "thoughts", self.tmp / "thoughts", code / ".git" / "info")
        before = self.tree(*roots)
        self.assertEqual(self.init(code), [])
        self.assertEqual(self.tree(*roots), before)

    def test_init_completes_partial_link_set(self):
        code = self.checkout()
        (code / "thoughts").mkdir()
        (code / "thoughts" / "shared").symlink_to(self.tmp / "thoughts/repos/code/shared")
        self.init(code)
        self.assertEqual(
            {name: (p.is_symlink(), p.is_dir()) for name in ("shared", "global", "tester")
             for p in [code / "thoughts" / name]},
            {"shared": (True, True), "global": (True, True), "tester": (True, True)},
        )

    def test_init_relinks_wrong_target(self):
        code = self.checkout()
        self.init(code)
        wrong = self.tmp / "elsewhere"
        wrong.mkdir()
        (code / "thoughts" / "shared").unlink()
        (code / "thoughts" / "shared").symlink_to(wrong)
        kinds = [a["kind"] for a in self.init(code)]
        self.assertEqual(kinds, ["relink"])
        self.assertEqual(os.readlink(code / "thoughts" / "shared"), str(self.tmp / "thoughts/repos/code/shared"))

    def write(self, path: Path, text: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def test_init_absorbs_real_shared_dir(self):
        code = self.checkout()
        central = self.tmp / "thoughts/repos/code/shared"
        self.write(code / "thoughts/shared/decisions/d.md", "local d\n")
        local_plan = self.write(code / "thoughts/shared/plan.md", "local plan\n")
        sha = git(code, "hash-object", str(local_plan))[:7]
        self.write(central / "plan.md", "central plan\n")
        self.init(code)
        self.assertEqual(
            [(central / "decisions/d.md").read_text(), (central / "plan.md").read_text(),
             (central / f"plan.md.testhost-{sha}.conflict").read_text()],
            ["local d\n", "central plan\n", "local plan\n"],
        )
        self.assertEqual(os.readlink(code / "thoughts/shared"), str(central))

    def test_init_moves_loose_file_to_shared(self):
        code = self.checkout()
        self.write(code / "thoughts/spec.md", "spec\n")
        self.init(code)
        moved = self.tmp / "thoughts/repos/code/shared/spec.md"
        self.assertEqual(
            (moved.read_text() if moved.exists() else None, (code / "thoughts/spec.md").exists()),
            ("spec\n", False),
        )

    def test_init_resumes_after_partial_absorb(self):
        code = self.checkout()
        central = self.tmp / "thoughts/repos/code/shared"
        self.write(code / "thoughts/shared/a.md", "a\n")
        self.write(code / "thoughts/shared/b.md", "b\n")
        self.write(central / "a.md", "a\n")
        self.init(code)
        self.assertEqual(
            sorted((p.name, p.read_text()) for p in central.iterdir()),
            [("a.md", "a\n"), ("b.md", "b\n")],
        )
        self.assertEqual(os.readlink(code / "thoughts/shared"), str(central))

    def test_init_keeps_loose_and_shared_file_of_same_name(self):
        code = self.checkout()
        central = self.tmp / "thoughts/repos/code/shared"
        loose = self.write(code / "thoughts/x.md", "loose\n")
        shared = self.write(code / "thoughts/shared/x.md", "shared\n")
        sha = {"loose": git(code, "hash-object", str(loose))[:7], "shared": git(code, "hash-object", str(shared))[:7]}
        self.assertEqual(
            sorted(a["kind"] for a in self.init(code, "--dry-run") if a["kind"] in ("absorb", "conflict")),
            ["absorb", "conflict"],
        )
        self.init(code)
        found = {p.name: p.read_text() for p in central.iterdir()}
        self.assertIn(found, [
            {"x.md": "loose\n", f"x.md.testhost-{sha['shared']}.conflict": "shared\n"},
            {"x.md": "shared\n", f"x.md.testhost-{sha['loose']}.conflict": "loose\n"},
        ])
        self.assertEqual((loose.exists(), (code / "thoughts/shared").is_symlink()), (False, True))

    def test_init_leaves_no_temp_file(self):
        central = Remote(self.tmp / "git").clone("central")
        code = self.checkout()
        self.write(code / "thoughts/x.md", "x\n")
        self.assertEqual(self.thoughts("init", cwd=code, repo=central).returncode, 0)
        self.assertEqual(
            ([line for line in git(central, "status", "--porcelain", "-uall").splitlines() if "rig-tmp" in line],
             [p.name for p in (central / ".git").iterdir() if "rig-tmp" in p.name]),
            ([], []),
        )

    def test_init_keeps_note_when_destination_is_dangling_link(self):
        code = self.checkout()
        central = self.tmp / "thoughts"
        self.write(code / "thoughts/x.md", "x\n")
        (central / "repos/code/shared").mkdir(parents=True)
        (central / "repos/code/shared/x.md").symlink_to(self.tmp / "gone")
        r = self.thoughts("init", cwd=code)
        notes = [p.read_text() for root in (code / "thoughts", central) for p in root.rglob("*")
                 if p.is_file() and ".git" not in p.parts]
        self.assertEqual(
            (r.returncode in (0, 1), "Traceback" in r.stderr, notes.count("x\n"),
             [p.name for p in (central / ".git").iterdir() if "rig-tmp" in p.name]),
            (True, False, 1, []),
        )

    def test_init_never_deletes_source_when_dest_is_symlink_to_it(self):
        code = self.checkout()
        central = self.tmp / "thoughts"
        source = self.write(code / "thoughts/note.md", "only copy of this note\n")
        (central / "repos/code/shared").mkdir(parents=True)
        (central / "repos/code/shared/note.md").symlink_to(source)
        r = self.thoughts("init", cwd=code)
        kept = [p for root in (code / "thoughts", central) for p in root.rglob("*")
                if ".git" not in p.parts and p.is_file() and not p.is_symlink()
                and p.read_text() == "only copy of this note\n"]
        self.assertEqual((r.returncode, len(kept)), (0, 1), r.stderr)

    def test_init_refuses_dest_folder_that_links_back(self):
        code = self.checkout()
        central = self.tmp / "thoughts"
        note = self.write(code / "thoughts/shared/x.md", "x\n")
        (central / "repos/code").mkdir(parents=True)
        (central / "repos/code/shared").symlink_to(code / "thoughts/shared")
        results = []
        for args in (("--dry-run",), ()):
            r = self.thoughts("init", *args, cwd=code)
            results.append((r.returncode, len([l for l in r.stderr.splitlines() if l.startswith("error:")]),
                            note.is_file() and note.read_text() == "x\n"))
        self.assertEqual(results, [(1, 1, True)] * 2)

    def test_init_refuses_central_link_into_checkout_subfolder(self):
        code = self.checkout()
        central = self.tmp / "thoughts"
        note = self.write(code / "thoughts/shared/x.md", "NOTE\n")
        (code / "thoughts/shared/sub").mkdir()
        (central / "repos/code").mkdir(parents=True)
        (central / "repos/code/shared").symlink_to(code / "thoughts/shared/sub")
        results = []
        for args in (("--dry-run",), ()):
            r = self.thoughts("init", *args, cwd=code)
            results.append((r.returncode, len([l for l in r.stderr.splitlines() if l.startswith("error:")]),
                            note.is_file() and note.read_text() == "NOTE\n"))
        self.assertEqual(results, [(1, 1, True)] * 2)

    @unittest.skipUnless(case_insensitive_tmp(), "temp dir file system is case-sensitive")
    def test_init_refuses_central_link_into_checkout_with_other_case(self):
        code = self.checkout()
        central = self.tmp / "thoughts"
        note = self.write(code / "thoughts/shared/x.md", "NOTE\n")
        (code / "thoughts/shared/sub").mkdir()
        (central / "repos/code").mkdir(parents=True)
        (central / "repos/code/shared").symlink_to(self.tmp / "CODE/thoughts/shared/sub")
        results = []
        for args in (("--dry-run",), ()):
            r = self.thoughts("init", *args, cwd=code)
            results.append((r.returncode, len([l for l in r.stderr.splitlines() if l.startswith("error:")]),
                            note.is_file() and note.read_text() == "NOTE\n"))
        self.assertEqual(results, [(1, 1, True)] * 2)

    def test_init_refuses_nested_central_folder_that_links_back(self):
        code = self.checkout()
        central = self.tmp / "thoughts"
        note = self.write(code / "thoughts/shared/a/x.md", "NOTE\n")
        (code / "thoughts/shared/b").mkdir()
        (central / "repos/code/shared").mkdir(parents=True)
        (central / "repos/code/shared/a").symlink_to(code / "thoughts/shared/b")
        results = []
        for args in (("--dry-run",), ()):
            r = self.thoughts("init", *args, cwd=code)
            results.append((r.returncode, len([l for l in r.stderr.splitlines() if l.startswith("error:")]),
                            note.is_file() and note.read_text() == "NOTE\n"))
        self.assertEqual(results, [(1, 1, True)] * 2)

    def test_init_refuses_symlink_in_thoughts(self):
        code = self.checkout()
        self.write(code / "thoughts/shared/x.md", "x\n")
        (code / "thoughts/shared/old-link.md").symlink_to(self.tmp / "gone")
        roots = (code / "thoughts", self.tmp / "thoughts", code / ".git" / "info")
        results = []
        for args in (("--dry-run",), ()):
            before = self.tree(*roots)
            r = self.thoughts("init", *args, cwd=code)
            results.append((r.returncode, "Traceback" in r.stderr,
                            [line for line in r.stderr.splitlines() if line.startswith("error:")] != [],
                            len(r.stderr.splitlines()), self.tree(*roots) == before))
        self.assertEqual(results, [(1, False, True, 1, True)] * 2)

    def test_init_refuses_top_level_link_and_link_to_folder(self):
        other = self.write(self.tmp / "other/o.md", "o\n").parent
        results = []
        for name, link in (("a", "thoughts/x.md"), ("b", "thoughts/shared/sub")):
            code = self.checkout(name)
            self.write(code / "thoughts/shared/y.md", "y\n")
            (code / link).symlink_to(other if link.endswith("sub") else other / "o.md")
            roots = (code / "thoughts", self.tmp / "thoughts", code / ".git" / "info", other)
            before = self.tree(*roots)
            r = self.thoughts("init", cwd=code)
            results.append((r.returncode, len([l for l in r.stderr.splitlines() if l.startswith("error:")]),
                            self.tree(*roots) == before))
        self.assertEqual(results, [(1, 1, True)] * 2)

    def test_init_refuses_repo_without_git(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        code = self.checkout()
        self.write(code / "thoughts/searchable/x.md", "x\n")
        self.write(code / "thoughts/spec.md", "spec\n")
        before = self.tree(code / "thoughts", code / ".git" / "info")
        r = self.thoughts("init", cwd=code, repo=plain)
        self.assertEqual(
            (r.returncode, "Traceback" in r.stderr, self.tree(code / "thoughts", code / ".git" / "info") == before),
            (1, False, True),
        )

    def test_init_removes_searchable_and_claude_md(self):
        code = self.checkout()
        self.write(code / "thoughts/searchable/shared/x.md", "x\n")
        self.write(code / "thoughts/CLAUDE.md", "notes\n")
        self.init(code)
        self.assertEqual(
            (sorted(os.listdir(code / "thoughts")), (self.tmp / "thoughts/repos/code/shared/CLAUDE.md").exists()),
            (sorted(["global", "shared", "tester"]), False),
        )

    def test_init_from_worktree_targets_main_checkout(self):
        code = self.checkout()
        tree = self.tmp / "wt"
        git(code, "worktree", "add", "-q", str(tree), "-b", "feature")
        self.init(tree)
        self.assertEqual(
            (os.readlink(code / "thoughts/shared") if (code / "thoughts/shared").is_symlink() else None,
             (tree / "thoughts").exists(),
             "/thoughts" in (code / ".git/info/exclude").read_text().splitlines()),
            (str(self.tmp / "thoughts/repos/code/shared"), False, True),
        )

    def test_init_dry_run_writes_nothing(self):
        code = self.checkout()
        central = self.tmp / "thoughts"
        self.write(code / "thoughts/shared/plan.md", "local\n")
        self.write(code / "thoughts/shared/new.md", "new\n")
        self.write(central / "repos/code/shared/plan.md", "central\n")
        self.write(code / "thoughts/searchable/x.md", "x\n")
        roots = (code / "thoughts", central, code / ".git" / "info")
        before = self.tree(*roots)
        kinds = {a["kind"] for a in self.init(code, "--dry-run")}
        self.assertEqual(self.tree(*roots), before)
        self.assertEqual(kinds, {"absorb", "conflict", "remove", "link", "exclude"})

    def status(self, cwd: Path, repo: Path) -> tuple[int, dict[str, bool]]:
        r = self.thoughts("status", "--json", cwd=cwd, repo=repo)
        checks = json.loads(r.stdout) if r.stdout else []
        return r.returncode, {c["name"]: c["ok"] for c in checks}

    def synced_checkout(self) -> tuple[Path, Path]:
        central = Remote(self.tmp / "git").clone("central")
        code = self.checkout()
        self.assertEqual(self.thoughts("init", cwd=code, repo=central).returncode, 0)
        self.assertEqual(self.thoughts("sync", cwd=code, repo=central).returncode, 0)
        return code, central

    def test_status_reports_all_checks(self):
        code, central = self.synced_checkout()
        exit_code, checks = self.status(code, central)
        self.assertEqual(
            (exit_code, list(checks), all(checks.values())),
            (0, ["links", "exclude", "tracked", "last_sync", "unsynced", "conflicts"], True),
        )

    def test_status_flags_tracked_thoughts(self):
        code, central = self.synced_checkout()
        git(code, "add", "-f", "thoughts")
        git(code, "commit", "-q", "-m", "track thoughts")
        exit_code, checks = self.status(code, central)
        self.assertEqual((exit_code, checks.get("tracked")), (1, False))

    def test_status_outside_a_checkout(self):
        _, central = self.synced_checkout()
        plain = self.tmp / "plain"
        plain.mkdir()
        exit_code, checks = self.status(plain, central)
        self.assertEqual((exit_code, list(checks)), (0, ["last_sync", "unsynced", "conflicts"]))

    HL = "#!/bin/sh\nhumanlayer thoughts sync\n"
    PCF = "#!/usr/bin/env bash\n# File generated by pre-commit: https://pre-commit.com\n"
    HL_PRE = (
        "#!/bin/bash\n"
        "# HumanLayer thoughts protection - prevent committing thoughts directory\n"
        "# Version: 3\n"
        "\n"
        'if git diff --cached --name-only | grep -q "^thoughts/"; then\n'
        '    echo "\u274c Cannot commit thoughts/ to code repository"\n'
        '    echo "The thoughts directory should only exist in your separate thoughts repository."\n'
        "    git reset HEAD -- thoughts/\n"
        "    exit 1\n"
        "fi\n"
        "\n"
        "# Call any existing pre-commit hook\n"
        'if [ -f "/x/.git/hooks/pre-commit.old" ]; then\n'
        '    "/x/.git/hooks/pre-commit.old" "$@"\n'
        "fi\n"
    )

    def hooks(self, code: Path, **files: str) -> Path:
        hooks = code / ".git" / "hooks"
        for name, text in files.items():
            self.write(hooks / name.replace("_", "-"), text)
        return hooks

    def unhook(self, cwd: Path) -> list[dict]:
        r = self.thoughts("unhook", "--json", cwd=cwd)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_unhook_restores_old_pre_commit(self):
        code = self.checkout()
        hooks = self.hooks(code, pre_commit=self.HL, **{"pre_commit.old": self.PCF})
        self.unhook(code)
        self.assertEqual(
            ((hooks / "pre-commit").read_text(), (hooks / "pre-commit.old").exists()),
            (self.PCF, False),
        )

    def test_unhook_restores_old_under_capitalized_hl_pre_commit(self):
        code = self.checkout()
        hooks = self.hooks(code, pre_commit=self.HL_PRE, **{"pre_commit.old": self.PCF})
        self.unhook(code)
        self.assertEqual(
            ((hooks / "pre-commit").read_text(), (hooks / "pre-commit.old").exists()),
            (self.PCF, False),
        )

    def test_unhook_deletes_lone_hl_hooks(self):
        code = self.checkout()
        hooks = self.hooks(code, pre_commit=self.HL, post_commit=self.HL)
        self.unhook(code)
        self.assertEqual(((hooks / "pre-commit").exists(), (hooks / "post-commit").exists()), (False, False))

    def test_unhook_deletes_hl_old_without_restore(self):
        code = self.checkout()
        hooks = self.hooks(code, pre_commit=self.HL, **{"pre_commit.old": self.HL})
        self.unhook(code)
        self.assertEqual(((hooks / "pre-commit").exists(), (hooks / "pre-commit.old").exists()), (False, False))

    def test_unhook_deletes_legacy_next_to_pcf(self):
        code = self.checkout()
        hooks = self.hooks(code, pre_commit=self.PCF, **{"pre_commit.legacy": self.HL})
        self.unhook(code)
        self.assertEqual(
            ((hooks / "pre-commit").read_text(), (hooks / "pre-commit.legacy").exists()),
            (self.PCF, False),
        )

    def test_unhook_deletes_capitalized_hl_legacy_next_to_pcf(self):
        code = self.checkout()
        hooks = self.hooks(code, pre_commit=self.PCF, **{"pre_commit.legacy": self.HL_PRE})
        self.unhook(code)
        self.assertEqual(
            ((hooks / "pre-commit").read_text(), (hooks / "pre-commit.legacy").exists()),
            (self.PCF, False),
        )

    def test_unhook_leaves_pcf_hooks(self):
        code = self.checkout()
        self.hooks(code, pre_commit=self.PCF + "# hook: humanlayer-lint\n", post_commit=self.PCF,
                   **{"pre_commit.legacy": "#!/bin/sh\nmake lint\n"})
        self.assertEqual(self.unhook(code), [])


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

    def test_settings_from_env_without_user_lookup_raises_value_error(self):
        got = []
        for error in (KeyError("uid"), OSError("no passwd")):
            with unittest.mock.patch.object(self.t.getpass, "getuser", side_effect=error):
                try:
                    self.t.settings_from_env({"HOME": "/h", "RIG_THOUGHTS_HOST": "h"})
                    got.append(None)
                except Exception as e:
                    got.append(type(e).__name__)
        self.assertEqual(got, ["ValueError", "ValueError"])


if __name__ == "__main__":
    unittest.main()
