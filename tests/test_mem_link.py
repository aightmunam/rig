"""Tests for rig mem link and unlink. Each test runs on a temporary home."""
import errno
import importlib
import json
import os
import stat
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.test_mem import FOLDERS, MemCase
from tests.test_mem_hooks import HookCase


def files(folder):
    """The text of each file below a folder."""
    return {str(p.relative_to(folder)): p.read_text() for p in sorted(folder.rglob("*")) if p.is_file()}


class LinkTools:
    def folder(self, project="Developer/app"):
        return self.home / f".claude/projects/{self.project(project)}/memory"

    def moved(self, name, side="shared"):
        return self.home / "memory" / side / "projects" / name

    def run_link(self, *args, code=0):
        r = self.mem(*args, mem_home=self.home)
        self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        return r


class LinkTest(LinkTools, MemCase):
    def load(self):
        link = importlib.import_module("rig.mem.link")
        folders = importlib.import_module("rig.mem.access").read_folders(self.home)
        return link, folders

    def test_link_moves_notes_and_leaves_a_link(self):
        self.memory("n.md", "A note.\n").chmod(0o640)
        self.memory("MEMORY.md", "- [n](n.md)\n")
        self.memory("data/table.csv", "a,b\n")
        self.run_link("link")
        target = self.moved("Developer-app")
        self.assertEqual(files(target), {"MEMORY.md": "- [n](n.md)\n", "data/table.csv": "a,b\n", "n.md": "A note.\n"})
        self.assertEqual(stat.S_IMODE((target / "n.md").stat().st_mode), 0o640)
        self.assertTrue(self.folder().is_symlink())
        self.assertEqual([p.name for p in self.folder().glob("*.md") if p.name != "MEMORY.md"], ["n.md"])

    def test_side_follows_the_scope_of_the_project(self):
        for project, name, side in (("dotfiles", "dotfiles", "shared"), ("journal", "journal", "private"),
                                    (".t3/scratch/x", "-t3-scratch-x", "private"),
                                    ("Elsewhere/tool", "Elsewhere-tool", "private"), ("", "_home", "private")):
            with self.subTest(project):
                folder = self.folder(project) if project else self.home / (
                    f".claude/projects/{self.project('x')[:-2]}/memory")
                self.write(str((folder / "n.md").relative_to(self.home)), "x\n")
                self.run_link("link")
                self.assertEqual(files(self.moved(name, side)), {"n.md": "x\n"})

    def test_folder_name_cannot_leave_the_projects_folder(self):
        prefix = self.project("x")[:-2]
        for name in (f"{prefix}-..", f"{prefix}-.", f"{prefix}-"):
            with self.subTest(name):
                self.write(f".claude/projects/{name}/memory/n.md", "x\n")
                self.run_link("link")
                memory = self.home / "memory"
                moved = [p.relative_to(memory).parts for p in memory.rglob("n.md")]
                self.assertEqual([parts for parts in moved if parts[1] != "projects" or len(parts) != 4], [])
                self.assertTrue(moved)

    def test_note_with_a_private_line_goes_to_the_private_side(self):
        self.folder_list(FOLDERS + f"private ~/.claude/projects/{self.project('Developer/app')}/memory/secret.md\n")
        self.memory("open.md", "open\n")
        self.memory("secret.md", "secret\n")
        self.memory("MEMORY.md", "- [o](open.md)\n- [s](secret.md)\n")
        self.run_link("link")
        self.assertEqual(files(self.moved("Developer-app")), {"MEMORY.md": "- [o](open.md)\n", "open.md": "open\n"})
        self.assertEqual(files(self.moved("Developer-app", "private")), {"secret.md": "secret\n"})

    def test_shared_line_of_one_note_does_not_move_it_to_the_shared_side(self):
        self.folder_list(FOLDERS + f"shared ~/.claude/projects/{self.project('journal')}/memory/n.md\n")
        self.memory("n.md", "x\n", "journal")
        self.run_link("link")
        self.assertFalse(self.moved("journal").exists())

    def test_folders_that_are_left_alone(self):
        foreign = self.write("elsewhere/n.md", "x\n").parent
        links = [self.link(f".claude/projects/{self.project('Developer/a')}/memory", foreign),
                 self.link(f".claude/projects/{self.project('Developer/b')}/memory", self.home / "gone")]
        excluded = [self.memory("n.md", "x\n", "Developer/c").parent,
                    self.memory("sub/n.md", "x\n", "Developer/d").parent.parent]
        self.folder_list(FOLDERS + f"exclude {excluded[0]}\nexclude {excluded[1]}/sub/n.md\n")
        before = [os.readlink(p) for p in links]
        self.run_link("link")
        self.assertEqual([os.readlink(p) for p in links], before)
        self.assertEqual([p.is_symlink() for p in excluded], [False, False])
        self.assertFalse((self.home / "memory/shared").exists())

    def test_empty_folder_is_not_linked(self):
        self.folder("Developer/a").mkdir(parents=True)
        self.memory("MEMORY.md", "x\n", "Developer/b")
        self.memory("n.md", "x\n", "Developer/c")
        self.run_link("link")
        self.assertEqual([self.folder(f"Developer/{p}").is_symlink() for p in "abc"], [False, False, True])

    def test_link_without_a_folder_list_does_nothing(self):
        self.memory("n.md", "x\n")
        (self.home / "memory/private/folders.txt").unlink()
        self.run_link("link")
        self.assertFalse(self.folder().is_symlink())

    def test_dry_run_counts_and_changes_nothing(self):
        self.folder_list(FOLDERS + f"private ~/.claude/projects/{self.project('Developer/app')}/memory/secret.md\n")
        for name in ("a.md", "b.md", "secret.md"):
            self.memory(name, "x\n")
        before = sorted(str(p) for p in self.home.rglob("*"))
        out = self.run_link("link", "--dry-run").stdout
        self.assertEqual(out, "Developer-app: 2 shared, 1 private\n")
        self.assertEqual(sorted(str(p) for p in self.home.rglob("*")), before)

    def test_failed_link_puts_the_folder_back(self):
        self.memory("n.md", "x\n")
        link, folders = self.load()
        for error in (OSError("no"), KeyboardInterrupt()):
            with self.subTest(type(error).__name__):
                with mock.patch.object(link.os, "symlink", side_effect=error):
                    try:
                        link.link(self.home, folders, False)
                    except KeyboardInterrupt:
                        pass
                self.assertFalse(self.folder().is_symlink())
                self.assertEqual(files(self.folder()), {"n.md": "x\n"})
                self.assertFalse(self.moved("Developer-app").exists())

    def test_link_across_file_systems_is_refused(self):
        self.memory("n.md", "x\n")
        link, folders = self.load()
        with mock.patch.object(link.os, "rename", side_effect=OSError(errno.EXDEV, "cross-device")), \
                mock.patch("sys.stderr") as stderr:
            self.assertEqual(link.link(self.home, folders, False), 2)
        self.assertIn("file system", "".join(c.args[0] for c in stderr.write.call_args_list))
        self.assertEqual(files(self.folder()), {"n.md": "x\n"})

    def test_second_link_changes_nothing(self):
        self.memory("n.md", "x\n")
        self.run_link("link")
        self.assertTrue(self.folder().is_symlink())
        before = os.readlink(self.folder())
        self.run_link("link")
        self.assertEqual(os.readlink(self.folder()), before)
        self.assertEqual(files(self.moved("Developer-app")), {"n.md": "x\n"})

    def test_folder_that_claude_made_again_is_merged(self):
        self.write("memory/shared/projects/Developer-app/same.md", "s\n")
        self.memory("same.md", "s\n")
        self.memory("new.md", "n\n")
        self.run_link("link")
        self.assertTrue(self.folder().is_symlink())
        self.assertEqual(files(self.moved("Developer-app")), {"new.md": "n\n", "same.md": "s\n"})

    def test_link_never_overwrites_a_note(self):
        for side in ("shared", "private"):
            with self.subTest(side):
                project = "Developer/app" if side == "shared" else "journal"
                name = "Developer-app" if side == "shared" else "journal"
                old = self.write(f"memory/{side}/projects/{name}/n.md", "old\n")
                new = self.memory("n.md", "new\n", project)
                r = self.run_link("link", code=2)
                self.assertIn(str(new), r.stderr)
                self.assertEqual((old.read_text(), new.read_text()), ("old\n", "new\n"))

    def test_private_note_with_a_taken_name_stays_in_place(self):
        self.folder_list(FOLDERS + f"private ~/.claude/projects/{self.project('Developer/app')}/memory/n.md\n")
        old = self.write("memory/private/projects/Developer-app/n.md", "old\n")
        new = self.memory("n.md", "new\n")
        self.run_link("link", code=2)
        self.assertEqual((old.read_text(), new.read_text()), ("old\n", "new\n"))
        self.assertFalse(self.moved("Developer-app").exists())

    def test_two_links_at_once_keep_all_notes(self):
        for project in ("Developer/a", "Developer/b"):
            self.memory("n.md", "x\n", project)
        link, folders = self.load()
        real, second = os.rename, []

        def rename(source, target):
            if not second:
                second.append(None)
                second[0] = link.link_all(self.home, folders)
            real(source, target)

        with mock.patch.object(link.os, "rename", rename):
            first = link.link_all(self.home, folders)
        self.assertEqual((first, second), (([], []), [None]))
        for project in ("a", "b"):
            self.assertEqual(files(self.folder(f"Developer/{project}")), {"n.md": "x\n"})


class StartHookTest(LinkTools, HookCase):
    def test_start_hook_links_a_new_project(self):
        self.write("memory/profile.md", "I like short answers.\n")
        self.memory("n.md", "x\n")
        for cli in ("codex", "gemini"):
            self.start(cli=cli)
        self.assertFalse(self.folder().is_symlink())
        out = self.start(env={"RIG_MEM_HOME": str(self.home)})
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["additionalContext"], "I like short answers.")
        self.assertTrue(self.folder().is_symlink())
        self.assertEqual(self.errors(), [])

    def test_start_hook_prints_nothing_about_a_conflict(self):
        self.write("memory/shared/projects/Developer-app/n.md", "old\n")
        self.memory("n.md", "new\n")
        self.assertEqual(self.start(), "")

    def test_start_hook_stops_a_slow_link_at_its_time_limit(self):
        self.write("memory/profile.md", "I like short answers.\n")
        hooks = importlib.import_module("rig.mem.hooks")
        link = importlib.import_module("rig.mem.link")
        payload = {"session_id": "s", "cwd": str(self.cwd), "hook_event_name": "SessionStart", "source": "startup"}
        stdin = mock.Mock(**{"buffer.read.return_value": json.dumps(payload).encode()})
        done = []

        def slow(home, folders):
            time.sleep(1)
            done.append(home)

        with mock.patch.dict(os.environ, {"RIG_MEM_HOME": str(self.home)}), mock.patch("sys.stdin", stdin), \
                mock.patch("sys.stdout"), mock.patch.object(hooks, "TIME_LIMIT", 0.3), \
                mock.patch.object(link, "link_all", slow):
            self.assertEqual(hooks.hook(["start", "--cli", "claude"]), 0)
        self.assertEqual((done, self.errors()), ([], ["HookTimeout"]))


class UnlinkTest(LinkTools, MemCase):
    def test_unlink_restores_real_folders(self):
        self.folder_list(FOLDERS + f"private ~/.claude/projects/{self.project('Developer/app')}/memory/secret.md\n")
        self.memory("open.md", "open\n")
        self.memory("secret.md", "secret\n")
        self.memory("data/t.csv", "t\n")
        self.memory("n.md", "j\n", "journal")
        self.run_link("link")
        foreign = self.link(f".claude/projects/{self.project('Developer/z')}/memory", self.home / "dotfiles")
        self.run_link("unlink")
        self.assertEqual([self.folder().is_symlink(), self.folder("journal").is_symlink()], [False, False])
        self.assertEqual(files(self.folder()), {"data/t.csv": "t\n", "open.md": "open\n", "secret.md": "secret\n"})
        self.assertEqual(files(self.folder("journal")), {"n.md": "j\n"})
        self.assertEqual(files(self.home / "memory/shared"), {})
        self.assertTrue(foreign.is_symlink())

    def test_unlink_keeps_both_notes_of_one_name(self):
        self.memory("n.md", "shared\n")
        self.run_link("link")
        other = self.write("memory/private/projects/Developer-app/n.md", "private\n")
        r = self.run_link("unlink", code=2)
        self.assertIn(str(other), r.stderr)
        self.assertEqual(((self.folder() / "n.md").read_text(), other.read_text()), ("shared\n", "private\n"))

    def test_unlink_of_a_link_without_notes_leaves_a_folder(self):
        self.link(f".claude/projects/{self.project('Developer/app')}/memory",
                  self.home / "memory/shared/projects/Developer-app")
        self.run_link("unlink")
        self.assertEqual((self.folder().is_symlink(), self.folder().is_dir()), (False, True))


class StatusTest(LinkTools, MemCase):
    def test_status_counts_the_notes_outside_memory(self):
        self.memory("a.md", "x\n")
        self.memory("sub/b.md", "x\n")
        self.memory("MEMORY.md", "x\n")
        excluded = self.memory("n.md", "x\n", "Developer/c").parent
        self.folder_list(FOLDERS + f"exclude {excluded}\n")
        self.assertIn("notes outside ~/memory: 2\n", self.run_link("status").stdout)
        self.run_link("link")
        self.assertIn("notes outside ~/memory: 0\n", self.run_link("status").stdout)


if __name__ == "__main__":
    unittest.main()
