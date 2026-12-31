"""Tests for rig mem sync. Each test runs on a temporary home and a local bare repo."""

import importlib
import os
import re
import shutil
import subprocess
import unittest
from unittest import mock

from tests.test_mem import FOLDERS, ROOT, MemCase
from tests.test_mem_link import LinkTools
from tests.test_thoughts import Remote, git

SHARED = [".gitignore", "profile.md", "shared/projects/a/n.md"]


class DomainTest(unittest.TestCase):
    def test_path_to_push_table(self):
        from rig.domain.notes import Scope
        from rig.domain.sync import may_leave

        note, index = "shared/projects/a/n.md", "shared/projects/a/MEMORY.md"
        for path, side, has_twin, expected in (
            ("profile.md", None, False, True),
            ("other.md", None, False, False),
            ("other.md", Scope.SHARED, False, False),
            ("sub/profile.md", None, False, False),
            ("private/projects/a/n.md", None, False, False),
            (note, Scope.SHARED, False, True),
            (note, Scope.SHARED, True, False),
            (note, Scope.PRIVATE, False, False),
            (note, None, False, False),
            (index, Scope.SHARED, True, True),
            (index, Scope.PRIVATE, True, False),
        ):
            with self.subTest(path=path, side=side, has_twin=has_twin):
                self.assertIs(may_leave(path, side, has_twin), expected)


class SyncCase(MemCase):
    def setUp(self):
        super().setUp()
        root = self.home.parent
        calls = root / "notify.txt"
        fake = root / "bin" / "osascript"
        fake.parent.mkdir()
        fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" >> "{calls}"\n')
        fake.chmod(0o755)
        config = root / "gitconfig"
        config.write_text("[user]\nname = t\nemail = t@t\n[commit]\ngpgsign = false\n")
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "RIG_"))}
        clean.update(
            HOME=str(self.home),
            RIG_MEM_HOME=str(self.home),
            GIT_CONFIG_GLOBAL=str(config),
            GIT_CONFIG_NOSYSTEM="1",
            PATH=f"{fake.parent}{os.pathsep}{clean['PATH']}",
        )
        if "RIG_BIN" in os.environ:
            clean["RIG_BIN"] = os.environ["RIG_BIN"]
        patch = mock.patch.dict(os.environ, clean, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.notified = calls
        self.memory_repo = self.home / "memory"

    def repo(self, ignore="private/\n"):
        """Make ~/memory a clone of a new bare repo, with one note on the shared side."""
        remote = Remote(self.home.parent / f"git{len(list(self.home.parent.glob('git*')))}")
        git(self.memory_repo, "init", "-q", "-b", "master")
        git(self.memory_repo, "remote", "add", "origin", str(remote.bare))
        git(self.memory_repo, "fetch", "-q", "origin")
        git(self.memory_repo, "reset", "-q", "origin/master")
        self.write("memory/.gitignore", ignore)
        self.write("memory/profile.md", "I like short answers.\n")
        self.write("memory/shared/projects/a/n.md", "A note.\n")
        return remote.bare

    def run_sync(self, *args, code=0):
        r = self.mem("sync", *args, mem_home=self.home)
        self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        return r

    def pushed(self, bare):
        return git(bare, "ls-tree", "-r", "--name-only", "master").splitlines()

    def commit(self, message="by hand"):
        git(self.memory_repo, "add", "-A")
        git(self.memory_repo, "commit", "-q", "-m", message)

    def refused(self, bare, name, reason="paths outside the shared side"):
        remote, local = (
            git(bare, "rev-parse", "master"),
            git(self.memory_repo, "rev-list", "--all", "--count"),
        )
        r = self.run_sync(code=2)
        self.assertEqual(git(bare, "rev-parse", "master"), remote)
        self.assertEqual(git(self.memory_repo, "rev-list", "--all", "--count"), local)
        self.assertNotIn(name, r.stdout + r.stderr + self.notified.read_text())
        self.assertRegex(r.stderr, rf"{reason}: [1-9]")
        return r

    def reset(self):
        for name in (".git", "shared"):
            shutil.rmtree(self.memory_repo / name, ignore_errors=True)
        for path in self.memory_repo.glob("*secretname*"):
            shutil.rmtree(path) if path.is_dir() else path.unlink()


class SyncTest(SyncCase):
    def test_sync_pushes_the_shared_side(self):
        bare = self.repo()
        self.run_sync("-m", "My notes")
        self.assertEqual(self.pushed(bare), SHARED)
        self.assertEqual(git(bare, "log", "-1", "--format=%s", "master"), "My notes")

    def test_sync_refuses_a_path_outside_the_shared_side(self):
        bare = self.repo(ignore="")
        self.refused(bare, "folders.txt")

    def test_sync_refuses_each_form_of_a_private_path(self):
        def untracked(repo):
            self.write("memory/secretname.md", "x\n")

        def odd_name(repo):
            self.write('memory/secretname\n"shared/x.md', "x\n")

        def staged(repo):
            untracked(repo)
            git(repo, "add", "-A")

        def beside_shared(repo):
            self.write("memory/shared-secretname.md", "x\n")

        def link(repo):
            self.link("memory/shared/secretname", self.home / "memory/private/folders.txt")

        def committed_link(repo):
            link(repo)
            self.commit()

        def removed_link(repo):
            committed_link(repo)
            (repo / "shared/secretname").unlink()
            self.commit()

        def nested_repo(repo):
            self.write("memory/shared/secretname/x.md", "x\n")
            git(repo / "shared/secretname", "init", "-q")
            git(repo / "shared/secretname", "add", "-A")
            git(repo / "shared/secretname", "commit", "-q", "-m", "x")

        def committed_nested_repo(repo):
            nested_repo(repo)
            self.commit()

        def unpushed_commit(repo):
            untracked(repo)
            self.commit()

        def removed_again(repo):
            unpushed_commit(repo)
            (repo / "secretname.md").unlink()
            self.commit()

        def in_a_merge(repo):
            git(repo, "checkout", "-q", "-b", "side")
            self.commit()
            git(repo, "checkout", "-q", "-b", "other", "origin/master")
            git(repo, "merge", "-q", "--no-ff", "--no-commit", "side")
            untracked(repo)
            self.commit("merge")
            (repo / "secretname.md").unlink()
            self.commit()
            git(repo, "branch", "-q", "-M", "master")

        for form in (
            untracked,
            odd_name,
            staged,
            beside_shared,
            link,
            committed_link,
            removed_link,
            nested_repo,
            committed_nested_repo,
            unpushed_commit,
            removed_again,
            in_a_merge,
        ):
            with self.subTest(form.__name__):
                bare = self.repo()
                form(self.memory_repo)
                self.refused(bare, "secretname")
            self.reset()

    def private_line(self, path="~/memory/shared/projects/a/secretname.md", word="private"):
        self.folder_list(FOLDERS + f"{word} {path}\n")

    def test_sync_refuses_a_note_that_claude_wrote_again_after_link(self):
        bare = self.repo()
        folder = self.memory("secretname.md", "x\n").parent
        self.memory("open.md", "x\n")
        self.private_line(folder / "secretname.md")
        self.assertEqual(self.mem("link", mem_home=self.home).returncode, 0)
        self.run_sync()
        self.assertNotIn("secretname", "".join(self.pushed(bare)))
        (folder / "secretname.md").write_text("again\n")
        self.refused(bare, "secretname")

    def test_sync_pushes_no_note_of_a_private_folder_with_an_emoji(self):
        bare = self.repo()
        self.folder_list("shared ~/code\nprivate ~/code/a\U0001f600b\n")
        name = self.project("code") + "-a--b"
        self.write(f".claude/projects/{name}/memory/secretname.md", "x\n")
        self.assertEqual(self.mem("link", mem_home=self.home).returncode, 0)
        self.run_sync()
        self.assertEqual([p for p in self.pushed(bare) if "secretname" in p], [])

    def test_sync_refuses_a_shared_path_that_the_folder_list_hides(self):
        def changed(repo):
            self.write("memory/shared/projects/a/secretname.md", "x\n")

        def committed(repo):
            changed(repo)
            self.commit()

        def pushed(repo):
            committed(repo)
            git(repo, "push", "-q", "origin", "HEAD:master")

        def removed_again(repo):
            committed(repo)
            (repo / "shared/projects/a/secretname.md").unlink()
            self.commit()

        for word in ("private", "exclude"):
            for form in (changed, committed, pushed, removed_again):
                with self.subTest(f"{word} {form.__name__}"):
                    self.private_line(word=word)
                    bare = self.repo()
                    form(self.memory_repo)
                    self.refused(bare, "secretname")
                self.reset()

    def test_sync_refuses_an_unpushed_note_that_scope_made_private(self):
        bare = self.repo()
        note = self.write("memory/shared/projects/a/secretname.md", "x\n")
        self.commit()
        self.assertEqual(self.mem("scope", str(note), "private", mem_home=self.home).returncode, 0)
        self.refused(bare, "secretname")

    def test_sync_pushes_the_deletion_of_a_note_that_became_private(self):
        def by_scope(note):
            r = self.mem("scope", str(note), "private", cwd=self.home, mem_home=self.home)
            self.assertEqual(r.returncode, 0, r.stderr)

        def committed(note):
            by_scope(note)
            self.commit()

        for line in (False, True):
            for form in (by_scope, committed):
                with self.subTest(f"{form.__name__} line={line}"):
                    self.folder_list(FOLDERS)
                    bare = self.repo()
                    note = self.write("memory/shared/projects/a/secretname.md", "x\n")
                    self.run_sync()
                    self.assertIn("shared/projects/a/secretname.md", self.pushed(bare))
                    if line:
                        self.private_line()
                    form(note)
                    self.run_sync()
                    self.assertEqual(self.pushed(bare), SHARED)
                self.reset()
                shutil.rmtree(self.memory_repo / "private/projects")

    def test_sync_refuses_a_shared_note_that_the_private_side_has_too(self):
        def changed(repo):
            self.write("memory/shared/projects/a/secretname.md", "again\n")

        def committed(repo):
            changed(repo)
            self.commit()

        def pushed(repo):
            committed(repo)
            git(repo, "push", "-q", "origin", "HEAD:master")

        for form in (changed, committed, pushed):
            with self.subTest(form.__name__):
                self.write("memory/private/projects/a/secretname.md", "x\n")
                bare = self.repo()
                form(self.memory_repo)
                self.assertIn("merge the two", self.refused(bare, "secretname").stderr)
            self.reset()

    def test_sync_pushes_an_index_that_the_private_side_has_too(self):
        bare = self.repo()
        names = [f"projects/a/{name}" for name in ("MEMORY.md", "README.md", "sub/MEMORY.md")]
        for name in names:
            self.write(f"memory/private/{name}", "private\n")
            self.write(f"memory/shared/{name}", "shared\n")
        self.run_sync()
        self.assertEqual(
            self.pushed(bare), sorted([*SHARED, *(f"shared/{name}" for name in names)])
        )

    def test_sync_refuses_an_unpushed_path_that_is_no_longer_on_disk(self):
        def deleted(note):
            note.unlink()

        def moved(note):
            note.rename(self.home / "elsewhere.md")

        def deletion_committed(note):
            note.unlink()
            self.commit()

        for name in ("shared/projects/a/secretname.md", "profile.md"):
            for form in (deleted, moved, deletion_committed):
                with self.subTest(f"{name} {form.__name__}"):
                    bare = self.repo()
                    note = self.write(f"memory/{name}", "x\n")
                    self.commit()
                    form(note)
                    self.refused(bare, "secretname")
                self.reset()

    def test_sync_pushes_the_deletion_of_a_pushed_note(self):
        def deletion_committed(note):
            note.unlink()
            self.commit()

        for form in (type(self.home).unlink, deletion_committed):
            with self.subTest(form.__name__):
                bare = self.repo()
                note = self.write("memory/shared/projects/a/old.md", "x\n")
                self.run_sync()
                form(note)
                self.run_sync()
                self.assertEqual(self.pushed(bare), SHARED)
            self.reset()

    def other_machine(self, bare, name):
        """Push a note from another clone, and fetch it."""
        other = self.home.parent / "other"
        git(self.home.parent, "clone", "-q", str(bare), str(other))
        note = other / name
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text("remote\n")
        git(other, "add", "-A")
        git(other, "commit", "-q", "-m", "remote")
        git(other, "push", "-q")
        git(self.memory_repo, "fetch", "-q", "origin")

    def test_sync_pushes_the_deletion_of_a_note_that_an_unpushed_merge_brought_in(self):
        bare = self.repo()
        self.commit()
        self.other_machine(bare, "shared/projects/a/remote.md")
        git(self.memory_repo, "merge", "-q", "--no-edit", "origin/master")
        (self.memory_repo / "shared/projects/a/remote.md").unlink()
        self.run_sync()
        self.assertEqual(self.pushed(bare), SHARED)

    def test_documented_reset_keeps_a_note_of_another_machine(self):
        bare = self.repo()
        self.run_sync()
        git(self.memory_repo, "branch", "-q", "-u", "origin/master")
        secret = self.write("memory/secretname.md", "x\n")
        self.commit()
        secret.unlink()
        self.other_machine(bare, "shared/projects/a/remote.md")
        fix = self.refused(bare, "secretname").stderr
        command = re.search(r"`([^`]* reset [^`]*)`", fix)[1]
        resets = re.findall(r"`([^`]* reset [^`]*)`", (ROOT / "docs/mem.md").read_text())
        self.assertEqual(set(resets), {command})
        subprocess.run(["sh", "-c", command], check=True)
        self.run_sync()
        self.assertEqual(self.pushed(bare), [*SHARED, "shared/projects/a/remote.md"])
        self.assertEqual(git(bare, "log", "--all", "--format=%h", "--", "secretname.md"), "")

    def test_sync_pushes_the_deletion_of_a_path_outside_the_shared_side(self):
        bare = self.repo()
        self.write("memory/secretname.md", "x\n")
        self.commit()
        git(self.memory_repo, "push", "-q", "origin", "HEAD:master")
        (self.memory_repo / "secretname.md").unlink()
        self.run_sync()
        self.assertEqual(self.pushed(bare), SHARED)

    def test_sync_refuses_a_folder_list_that_cannot_be_read(self):
        bare = self.repo()
        head = git(bare, "rev-parse", "master")
        self.folder_list("nonsense\n")
        self.assertIn("folders.txt", self.run_sync(code=2).stderr)
        self.assertEqual(
            (git(bare, "rev-parse", "master"), git(self.memory_repo, "rev-parse", "HEAD")),
            (head, head),
        )

    def test_sync_finds_a_private_path_that_only_a_merge_commit_brings_in(self):
        bare = self.repo()
        self.run_sync()
        repo = self.memory_repo
        git(repo, "checkout", "-q", "-b", "side")
        self.write("memory/shared/projects/a/side.md", "x\n")
        self.commit()
        git(repo, "checkout", "-q", "master")
        git(repo, "merge", "-q", "--no-ff", "--no-commit", "side")
        self.write("memory/secretname.md", "x\n")
        self.commit("merge")
        (repo / "secretname.md").unlink()
        self.commit()
        self.refused(bare, "secretname")

    def test_sync_finds_a_private_path_that_only_the_first_commit_has(self):
        self.write("memory/.gitignore", "private/\n")
        self.write("memory/secretname.md", "x\n")
        empty = self.home.parent / "empty.git"
        git(self.home.parent, "init", "-q", "--bare", str(empty))
        git(self.memory_repo, "init", "-q", "-b", "master")
        git(self.memory_repo, "remote", "add", "origin", str(empty))
        self.commit()
        (self.memory_repo / "secretname.md").unlink()
        self.commit()
        self.assertRegex(self.run_sync(code=2).stderr, r"paths outside the shared side: 1\b")
        self.assertEqual(git(empty, "for-each-ref"), "")

    def test_git_failure_has_a_fix(self):
        self.repo()
        self.write("memory/.git/config", "[broken\n")
        r = self.run_sync(code=2)
        self.assertRegex(r.stderr, r"\Aerror: .*\n(.*\n)*fix: ")
        self.assertNotIn("Traceback", r.stderr)

    def test_sync_refuses_an_unpushed_commit_with_a_private_path(self):
        bare = self.repo()
        self.write("memory/secretname.md", "x\n")
        self.commit()
        self.refused(bare, "secretname")

    def test_sync_refuses_a_tracked_path_that_is_already_pushed(self):
        bare = self.repo()
        self.write("memory/secretname.md", "x\n")
        self.commit()
        git(self.memory_repo, "push", "-q", "origin", "HEAD:master")
        self.refused(bare, "secretname")

    def test_sync_checks_all_commits_without_a_remote_branch(self):
        self.repo()
        empty = self.home.parent / "empty.git"
        git(self.home.parent, "init", "-q", "--bare", str(empty))
        git(self.memory_repo, "remote", "set-url", "origin", str(empty))
        git(self.memory_repo, "update-ref", "-d", "refs/remotes/origin/master")
        self.write("memory/secretname.md", "x\n")
        self.commit()
        (self.memory_repo / "secretname.md").unlink()
        self.commit()
        self.run_sync(code=2)
        self.assertEqual(git(empty, "for-each-ref"), "")

    def test_sync_checks_again_after_its_commit(self):
        bare = self.repo()
        thoughts = importlib.import_module("rig.thoughts")
        sync = importlib.import_module("rig.mem.sync")
        real = thoughts.commit_all
        head = git(bare, "rev-parse", "master")

        def commit_all(s, message):
            self.write("memory/secretname.md", "x\n")
            return real(s, message)

        with mock.patch.object(thoughts, "commit_all", commit_all), mock.patch("sys.stderr"):
            self.assertEqual(sync.sync_shared(self.home, None), 2)
        self.assertEqual(git(bare, "rev-parse", "master"), head)

    def test_sync_keeps_its_own_state(self):
        self.repo()
        self.run_sync()
        self.assertEqual(
            list(self.home.rglob("thoughts-sync.json")),
            [self.home / ".local/state/rig/mem/sync/thoughts-sync.json"],
        )

    def test_failed_sync_notifies_as_rig_mem(self):
        self.repo()
        git(self.memory_repo, "remote", "set-url", "origin", str(self.home / "gone.git"))
        self.run_sync(code=1)
        self.assertIn('with title "rig mem"', self.notified.read_text())

    def test_sync_notifies_again_when_a_git_error_becomes_a_refusal(self):
        bare = self.repo()
        note = self.write("memory/shared/projects/a/secretname.md", "x\n")
        offline = bare.rename(bare.with_name("offline.git"))
        self.run_sync(code=1)
        offline.rename(bare)
        note.unlink()
        self.refused(bare, "secretname")
        self.refused(bare, "secretname")
        alerts = re.findall(r"^sync failed at .*", self.notified.read_text(), re.MULTILINE)
        self.assertEqual(
            [alert.partition(":")[0] for alert in alerts],
            ["sync failed at fetch", "sync failed at commit"],
            alerts,
        )

    def test_sync_notifies_once_when_the_check_before_a_second_push_refuses(self):
        bare = self.repo()
        thoughts = importlib.import_module("rig.thoughts")
        sync = importlib.import_module("rig.mem.sync")
        real = thoughts.push

        def push(s, branch, check):
            if check:
                self.write("memory/secretname.md", "x\n")
                return real(s, branch, check)
            self.other_machine(bare, "shared/projects/a/remote.md")
            return subprocess.CompletedProcess([], 1, b"", b"rejected")

        with mock.patch.object(thoughts, "push", push), mock.patch("sys.stderr"):
            self.assertEqual(sync.sync_shared(self.home, None), 2)
        self.refused(bare, "secretname")
        self.assertEqual(
            len(re.findall("^sync failed at ", self.notified.read_text(), re.MULTILINE)), 1
        )

    def test_sync_without_a_remote_does_nothing(self):
        git(self.memory_repo, "init", "-q", "-b", "master")
        self.write("memory/secretname.md", "x\n")
        self.assertEqual(self.run_sync().stdout, "no remote\n")
        self.assertEqual(git(self.memory_repo, "rev-list", "--all", "--count"), "0")

    def test_sync_without_a_git_repo_is_refused(self):
        self.assertIn("fix:", self.run_sync(code=2).stderr)

    def test_status_shows_the_last_sync(self):
        def last():
            lines = self.mem("status", mem_home=self.home).stdout.splitlines()
            return [line for line in lines if line.startswith("last sync:")]

        self.assertEqual(last(), ["last sync: never"])
        self.repo()
        self.run_sync()
        self.assertRegex(last()[0], r"^last sync: \d{4}-.* ok$")
        self.write("memory/secretname.md", "x\n")
        self.run_sync(code=2)
        self.assertRegex(last()[0], r"^last sync: \d{4}-.* failed at commit$")


class RelinkTest(LinkTools, SyncCase):
    LINKS = "folders that link to the shared side and are not shared"

    def linked(self):
        """Link a shared project, and return the bare repo that has no note of it yet."""
        bare = self.repo()
        self.memory("secretname.md", "x\n")
        self.memory("n.md", "x\n", "dotfiles")
        self.run_link("link")
        return bare

    def test_sync_refuses_a_link_of_a_folder_that_is_no_longer_shared(self):
        for word in ("private", "scratch"):
            with self.subTest(word):
                bare = self.linked()
                self.folder_list(FOLDERS + f"{word} ~/Developer/app\n")
                self.refused(bare, "Developer", self.LINKS)
                for command in ("unlink", "link"):
                    self.run_link(command)
                self.run_sync()
                self.assertEqual(self.pushed(bare), [*SHARED, "shared/projects/dotfiles/n.md"])
            self.folder_list(FOLDERS)
            self.run_link("unlink")
            shutil.rmtree(self.home / ".claude")
            self.reset()

    def test_sync_refuses_a_shared_link_without_a_folder_list(self):
        bare = self.linked()
        (self.home / "memory/private/folders.txt").unlink()
        self.refused(bare, "Developer", self.LINKS)

    def test_repair_of_a_link_after_an_offline_commit(self):
        bare = self.linked()
        git(self.memory_repo, "branch", "-q", "-u", "origin/master")
        self.commit()
        self.folder_list(FOLDERS + "private ~/Developer/app\n")
        self.refused(bare, "Developer", self.LINKS)
        for command in ("unlink", "link"):
            self.run_link(command)
        fix = self.refused(bare, "secretname").stderr
        subprocess.run(["sh", "-c", re.search(r"`([^`]* reset [^`]*)`", fix)[1]], check=True)
        self.run_sync()
        self.assertEqual(self.pushed(bare), [*SHARED, "shared/projects/dotfiles/n.md"])
        self.assertEqual(git(bare, "log", "--all", "--format=%h", "--", "*secretname.md"), "")

    def test_sync_pushes_a_note_of_a_private_project_that_scope_shared(self):
        bare = self.repo()
        self.memory("n.md", "x\n", "journal")
        self.memory("secretname.md", "x\n", "journal")
        self.run_link("link")
        r = self.mem(
            "scope",
            str(self.moved("journal", "private") / "n.md"),
            "shared",
            cwd=self.home,
            mem_home=self.home,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.run_link("link")
        self.run_sync()
        self.assertEqual(self.pushed(bare), [*SHARED, "shared/projects/journal/n.md"])


class ScopeTest(SyncCase):
    def test_scope_to_private_warns_about_history(self):
        self.repo()
        note = self.write("memory/shared/projects/a/n.md", "A note.\n")
        self.run_sync()
        out = self.mem("scope", str(note), "private", mem_home=self.home).stdout
        self.assertIn("git history", out)
        moved = self.home / "memory/private/projects/a/n.md"
        self.assertNotIn(
            "git history", self.mem("scope", str(moved), "shared", mem_home=self.home).stdout
        )


if __name__ == "__main__":
    unittest.main()
