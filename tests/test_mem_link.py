"""Tests for rig mem link and unlink. Each test runs on a temporary home."""

import errno
import importlib
import json
import os
import re
import shutil
import stat
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.test_mem import FOLDERS, MemCase
from tests.test_mem_hooks import HookCase
from tests.test_thoughts import git


def files(folder):
    """The text of each file below a folder."""
    return {
        str(p.relative_to(folder)): p.read_text() for p in sorted(folder.rglob("*")) if p.is_file()
    }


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
        self.assertEqual(
            files(target),
            {"MEMORY.md": "- [n](n.md)\n", "data/table.csv": "a,b\n", "n.md": "A note.\n"},
        )
        self.assertEqual(stat.S_IMODE((target / "n.md").stat().st_mode), 0o640)
        self.assertTrue(self.folder().is_symlink())
        self.assertEqual(
            [p.name for p in self.folder().glob("*.md") if p.name != "MEMORY.md"], ["n.md"]
        )

    def test_side_follows_the_scope_of_the_project(self):
        for project, name, side in (
            ("dotfiles", "dotfiles", "shared"),
            ("journal", "journal", "private"),
            (".t3/scratch/x", "-t3-scratch-x", "private"),
            ("Elsewhere/tool", "Elsewhere-tool", "private"),
            ("", "_home", "private"),
        ):
            with self.subTest(project):
                folder = (
                    self.folder(project)
                    if project
                    else self.home / (f".claude/projects/{self.project('x')[:-2]}/memory")
                )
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
                self.assertEqual(
                    [parts for parts in moved if parts[1] != "projects" or len(parts) != 4], []
                )
                self.assertTrue(moved)

    def test_note_with_a_private_line_goes_to_the_private_side(self):
        self.folder_list(
            FOLDERS
            + f"private ~/.claude/projects/{self.project('Developer/app')}/memory/secret.md\n"
        )
        self.memory("open.md", "open\n")
        self.memory("secret.md", "secret\n")
        self.memory("MEMORY.md", "- [o](open.md)\n- [s](secret.md)\n")
        self.run_link("link")
        self.assertEqual(
            files(self.moved("Developer-app")),
            {"MEMORY.md": "- [o](open.md)\n", "open.md": "open\n"},
        )
        self.assertEqual(files(self.moved("Developer-app", "private")), {"secret.md": "secret\n"})

    def test_shared_line_of_one_note_does_not_move_it_to_the_shared_side(self):
        self.folder_list(
            FOLDERS + f"shared ~/.claude/projects/{self.project('journal')}/memory/n.md\n"
        )
        self.memory("n.md", "x\n", "journal")
        self.run_link("link")
        self.assertFalse(self.moved("journal").exists())

    def test_folders_that_are_left_alone(self):
        foreign = self.write("elsewhere/n.md", "x\n").parent
        links = [
            self.link(f".claude/projects/{self.project('Developer/a')}/memory", foreign),
            self.link(f".claude/projects/{self.project('Developer/b')}/memory", self.home / "gone"),
        ]
        excluded = [
            self.memory("n.md", "x\n", "Developer/c").parent,
            self.memory("sub/n.md", "x\n", "Developer/d").parent.parent,
        ]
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
        self.assertEqual(
            [self.folder(f"Developer/{p}").is_symlink() for p in "abc"], [False, False, True]
        )

    def test_link_without_a_folder_list_does_nothing(self):
        self.memory("n.md", "x\n")
        (self.home / "memory/private/folders.txt").unlink()
        self.run_link("link")
        self.assertFalse(self.folder().is_symlink())

    def test_dry_run_counts_and_changes_nothing(self):
        self.folder_list(
            FOLDERS
            + f"private ~/.claude/projects/{self.project('Developer/app')}/memory/secret.md\n"
        )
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
        with (
            mock.patch.object(link.os, "rename", side_effect=OSError(errno.EXDEV, "cross-device")),
            mock.patch("sys.stderr") as stderr,
        ):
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
        self.folder_list(
            FOLDERS + f"private ~/.claude/projects/{self.project('Developer/app')}/memory/n.md\n"
        )
        old = self.write("memory/private/projects/Developer-app/n.md", "old\n")
        new = self.memory("n.md", "new\n")
        self.run_link("link", code=2)
        self.assertEqual((old.read_text(), new.read_text()), ("old\n", "new\n"))
        self.assertFalse(self.moved("Developer-app").exists())

    def test_only_a_shared_move_has_files_apart(self):
        from rig.domain.link import PrivateMove, SharedMove
        from rig.domain.notes import Scope

        self.private_line("secret.md")
        shared, private = self.memory("a.md", "a\n"), self.memory("secret.md", "s\n")
        own = self.memory("b.md", "b\n", "journal")
        link, folders = self.load()
        moves = {move.project: move for move in link.plan(self.home, folders)}
        self.assertEqual(
            moves,
            {
                "Developer-app": SharedMove(
                    shared.parent, "Developer-app", (shared, private), (private,)
                ),
                "journal": PrivateMove(own.parent, "journal", (own,)),
            },
        )
        self.assertEqual([moves[p].side for p in sorted(moves)], [Scope.SHARED, Scope.PRIVATE])
        self.assertEqual(moves["journal"].apart, ())
        with self.assertRaises(TypeError):
            PrivateMove(own.parent, "journal", (own,), apart=(own,))

    def test_two_links_at_once_keep_all_notes(self):
        for project in ("Developer/a", "Developer/b"):
            self.memory("n.md", "x\n", project)
        from rig.domain.link import Linked

        link, folders = self.load()
        real, refused = os.rename, []

        def rename(source, target):
            if not refused:
                refused.append(True)
                with self.assertRaises(link.LinkBusy):
                    link.link_all(self.home, folders)
            real(source, target)

        with mock.patch.object(link.os, "rename", rename):
            first = link.link_all(self.home, folders)
        self.assertEqual((first, refused), (Linked(), [True]))
        for project in ("a", "b"):
            self.assertEqual(files(self.folder(f"Developer/{project}")), {"n.md": "x\n"})

    def private_line(self, name, project="Developer/app"):
        self.folder_list(
            FOLDERS + f"private ~/.claude/projects/{self.project(project)}/memory/{name}\n"
        )

    def test_different_indexes_are_joined(self):
        self.private_line("secret.md")
        self.write(
            "memory/shared/projects/Developer-app/MEMORY.md",
            "- [a](a.md)\n- [s](./secret.md)\n- [o](o.md)",
        )
        self.write("memory/shared/projects/Developer-app/a.md", "a\n")
        self.memory("MEMORY.md", "- [o](o.md)\n- [b](b.md)\n- [s](secret.md#x)\n")
        self.memory("b.md", "b\n")
        self.memory("secret.md", "s\n")
        for _ in range(2):
            self.run_link("link")
            self.assertTrue(self.folder().is_symlink())
            self.assertEqual(
                files(self.moved("Developer-app")),
                {
                    "MEMORY.md": "- [a](a.md)\n- [o](o.md)\n- [b](b.md)\n",
                    "a.md": "a\n",
                    "b.md": "b\n",
                },
            )
        self.assertEqual(files(self.moved("Developer-app", "private")), {"secret.md": "s\n"})

    def test_note_conflict_moves_nothing_and_is_reported_on_each_run(self):
        self.private_line("secret.md")
        target = {"MEMORY.md": "- [n](n.md)\n", "n.md": "old\n"}
        source = {
            "MEMORY.md": "- [a](a.md)\n- [s](secret.md)\n",
            "a.md": "a\n",
            "n.md": "new\n",
            "secret.md": "s\n",
        }
        for name, text in target.items():
            self.write(f"memory/shared/projects/Developer-app/{name}", text)
        for name, text in source.items():
            self.memory(name, text)
        for _ in range(2):
            self.assertIn("n.md", self.run_link("link", code=2).stderr)
            self.assertEqual(
                (files(self.folder()), files(self.moved("Developer-app"))), (source, target)
            )
            self.assertFalse(self.moved("Developer-app", "private").exists())
        (self.folder() / "n.md").unlink()
        self.run_link("link")
        self.assertTrue(self.folder().is_symlink())

    def test_file_in_the_place_of_a_folder_is_a_conflict(self):
        self.write("memory/shared/projects/Developer-app/sub", "a file\n")
        self.memory("a.md", "a\n")
        self.memory("sub/n.md", "n\n")
        self.run_link("link", code=2)
        self.assertEqual(files(self.folder()), {"a.md": "a\n", "sub/n.md": "n\n"})

    def test_real_folder_without_a_note_is_linked_when_its_project_exists(self):
        self.write("memory/shared/projects/Developer-app/n.md", "n\n")
        self.memory("MEMORY.md", "- [n](n.md)\n")
        self.run_link("link")
        self.assertTrue(self.folder().is_symlink())

    def test_stopped_link_is_finished(self):
        for project in ("gone", "empty"):
            self.write(f"memory/shared/projects/Developer-{project}/n.md", "x\n")
            self.folder(f"Developer/{project}").parent.mkdir(parents=True)
        self.write("memory/shared/projects/Developer-elsewhere/n.md", "x\n")
        self.folder("Developer/empty").mkdir()
        self.folder("Developer/other").mkdir(parents=True)
        self.folder("Developer/none").parent.mkdir(parents=True)
        self.run_link("link")
        for project in ("gone", "empty"):
            self.assertEqual(
                (project, files(self.folder(f"Developer/{project}"))), (project, {"n.md": "x\n"})
            )
            self.assertTrue(self.folder(f"Developer/{project}").is_symlink())
        self.assertEqual(
            (self.folder("Developer/other").is_symlink(), self.folder("Developer/other").is_dir()),
            (False, True),
        )
        self.assertFalse(os.path.lexists(self.folder("Developer/none")))
        self.assertFalse(self.folder("Developer/elsewhere").parent.exists())

    def test_folder_below_an_excluded_folder_is_not_linked(self):
        folder = self.memory("n.md", "x\n").parent
        self.folder_list(FOLDERS + f"exclude {folder.parent}\n")
        self.run_link("link")
        self.assertEqual((folder.is_symlink(), files(folder)), (False, {"n.md": "x\n"}))

    def test_file_that_appears_during_the_move_is_never_overwritten(self):
        self.memory("n.md", "new\n")
        link, _ = self.load()
        source, target = self.folder() / "n.md", self.moved("Developer-app") / "n.md"
        real = Path.mkdir

        def mkdir(path, *args, **kwargs):
            real(path, *args, **kwargs)
            if path == target.parent:
                target.write_text("late\n")

        with mock.patch.object(Path, "mkdir", mkdir):
            self.assertEqual(link.move_files([(source, target)]), [(source, target)])
        self.assertEqual((source.read_text(), target.read_text()), ("new\n", "late\n"))

    def test_source_that_changes_during_the_move_is_kept(self):
        self.memory("n.md", "old\n")
        link, _ = self.load()
        source, target = self.folder() / "n.md", self.moved("Developer-app") / "n.md"
        real = os.link

        def slow(one, other, **kwargs):
            real(one, other, **kwargs)
            source.unlink()
            source.write_text("newer\n")

        with mock.patch.object(link.os, "link", slow):
            self.assertEqual(link.move_files([(source, target)]), [(source, target)])
        self.assertEqual((source.read_text(), target.read_text()), ("newer\n", "old\n"))

    def test_scope_waits_for_a_running_link(self):
        link, _ = self.load()
        note = self.write("memory/shared/projects/Developer-app/n.md", "x\n")
        with link.locked(self.home):
            r = self.run_link("scope", str(note), "private", code=2)
        self.assertIn("fix:", r.stderr)
        self.assertTrue(note.exists())
        self.run_link("scope", str(note), "private")
        self.assertFalse(note.exists())

    def test_link_reports_a_folder_that_is_no_longer_shared(self):
        self.memory("n.md", "x\n")
        self.run_link("link")
        self.memory("n.md", "y\n", "dotfiles")
        self.folder_list(FOLDERS + "private ~/Developer/app\n")
        self.assertIn("rig mem unlink", self.run_link("link", "--dry-run", code=2).stderr)
        self.assertFalse(self.folder("dotfiles").is_symlink())
        for _ in range(2):
            r = self.run_link("link", code=2)
            self.assertRegex(
                r.stderr, rf"error: .*{re.escape(str(self.folder()))}.*\nfix: .*rig mem unlink"
            )
            self.assertEqual(r.stderr.count("error:"), 1)
            self.assertTrue(self.folder("dotfiles").is_symlink())
        self.run_link("unlink")
        self.run_link("link")
        self.assertEqual(
            (files(self.moved("Developer-app", "private")), files(self.folder())),
            ({"n.md": "x\n"}, {"n.md": "x\n"}),
        )
        self.assertFalse((self.moved("Developer-app") / "n.md").exists())


class JoinedLineTest(LinkTools, MemCase):
    """link moves a private note that shares an index line with other notes."""

    def setUp(self):
        super().setUp()
        folder = f"private ~/.claude/projects/{self.project('Developer/app')}/memory"
        self.folder_list(FOLDERS + f"{folder}/secret.md\n{folder}/hidden.md\n")
        self.memory("secret.md", "s\n")
        self.memory("elm.md", "e\n")

    def index(self, text):
        self.memory("MEMORY.md", text)

    def target(self, text):
        return self.write("memory/shared/projects/Developer-app/MEMORY.md", text)

    def linked(self, code=0):
        r = self.run_link("link", code=code)
        for word in ("secret", "hidden", "hush", "mum"):
            self.assertNotIn(word, r.stdout + r.stderr)
        text = (self.moved("Developer-app") / "MEMORY.md").read_text()
        for word in ("secret", "hidden", "hush", "mum"):
            self.assertNotIn(word, text)
        return text, r.stdout

    def lost(self, names):
        return (
            f"~/memory/shared/projects/Developer-app/MEMORY.md: removed a line that "
            f"also linked {names}. Add a line for each of them again\n"
        )

    def test_a_new_project_keeps_the_other_notes_of_a_line(self):
        self.memory("hidden.md", "h\n")
        self.index("- Trees: [s](secret.md) hush; [h](hidden.md) mum; [elm](elm.md)\n")
        self.assertEqual(self.linked(), ("- [elm](elm.md)\n", ""))

    def test_an_existing_target_keeps_the_other_notes_of_a_line(self):
        self.target("- [a](a.md); [s](secret.md) hush\n")
        self.index("- [s](secret.md) hush; [b](b.md)\n")
        self.write("memory/shared/projects/Developer-app/a.md", "a\n")
        self.memory("b.md", "b\n")
        self.assertEqual(self.linked(), ("- [a](a.md)\n- [b](b.md)\n", ""))

    def test_an_unclear_line_names_no_private_note(self):
        self.memory("hidden.md", "h\n")
        self.index("- [s](secret.md) hush, [h](hidden.md) mum; [elm](elm.md)\n")
        self.assertEqual(self.linked(), ("", self.lost("elm.md")))

    def test_a_part_that_names_another_private_note_is_unclear(self):
        self.memory("hidden.md", "h\n")
        self.index("- [s](secret.md) hush; [elm](elm.md) near hidden\n")
        self.assertEqual(self.linked(), ("", self.lost("elm.md")))

    def test_a_part_that_links_another_private_note_with_a_title_is_unclear(self):
        self.memory("hidden.md", "h\n")
        self.index('- [s](secret.md) hush; [elm](elm.md) by [h](hidden.md "mum")\n')
        self.assertEqual(self.linked(), ("", self.lost("elm.md")))

    def test_an_encoded_form_of_another_private_note_is_unclear(self):
        self.folder_list(
            FOLDERS + f"private {self.folder()}/secret.md\nprivate {self.folder()}/hidden note.md\n"
        )
        for part in (
            "[h](hidden%20note.md) mum; [elm](elm.md)",
            "[elm](elm.md) by hidden%20note",
            "[elm](elm.md) by [h](Hidden%20Note.md)",
        ):
            with self.subTest(part):
                shutil.rmtree(self.home / "memory/shared", ignore_errors=True)
                shutil.rmtree(self.home / "memory/private/projects", ignore_errors=True)
                self.folder().unlink() if self.folder().is_symlink() else None
                for name in ("secret.md", "hidden note.md", "elm.md"):
                    self.memory(name, "x\n")
                self.index(f"- [s](secret.md) hush; {part}\n")
                self.assertEqual(self.linked(), ("", self.lost("elm.md")))

    def test_no_form_of_a_link_to_another_private_note_is_named(self):
        self.memory("hidden.md", "h\n")
        forms = (
            "~/x/hidden.md",
            "/x/Hidden.md",
            "%68idden.md",
            " hidden.md",
            "<hidden.md>",
            "sub/../hidden.md",
        )
        self.index(
            "".join(f"- [s](secret.md) hush, [h]({form}) mum, [elm](elm.md)\n" for form in forms)
        )
        self.assertEqual(self.linked(), ("", self.lost("elm.md")))

    def test_a_part_that_links_a_readme_that_goes_private_is_unclear(self):
        self.folder_list(FOLDERS + f"private {self.folder()}/sub\n")
        self.memory("sub/secret.md", "s\n")
        self.memory("sub/README.md", "r\n")
        self.index("- [s](sub/secret.md) hush; [d](sub/readme.md) mum; [elm](elm.md)\n")
        self.assertEqual(self.linked(), ("", self.lost("elm.md")))

    def test_a_part_that_links_another_file_that_goes_private_is_unclear(self):
        self.folder_list(FOLDERS + f"private {self.folder()}/sub\n")
        self.memory("sub/secret.md", "s\n")
        self.memory("sub/table.csv", "t\n")
        self.index("- [s](sub/secret.md) hush; [elm](elm.md) by [t](sub/table.csv)\n")
        self.assertEqual(self.linked(), ("", self.lost("elm.md")))

    def test_an_index_that_is_not_shared_is_not_named(self):
        listed = (self.home / "memory/private/folders.txt").read_text()
        for word in ("private", "exclude"):
            with self.subTest(word):
                shutil.rmtree(self.home / "memory/private/projects", ignore_errors=True)
                self.folder().unlink() if self.folder().is_symlink() else None
                self.folder_list(f"{listed}{word} ~/memory/shared/projects/Developer-app/sub\n")
                self.write("memory/shared/projects/Developer-app/sub/MEMORY.md", "- [[secret]]\n")
                self.target("- [[secret]]\n")
                self.memory("secret.md", "s\n")
                self.assertEqual(
                    self.run_link("link").stdout,
                    "~/memory/shared/projects/Developer-app/MEMORY.md: line 1 can still tell about "
                    "a note that went to the private side. Correct it\n",
                )

    def test_an_index_that_is_not_shared_is_not_changed(self):
        text = "- [s](secret.md) hush, [elm](elm.md)\nmum\n"
        listed = (self.home / "memory/private/folders.txt").read_text()
        index = self.home / "memory/shared/projects/Developer-app/sub/MEMORY.md"
        self.memory("sub/secret.md", "s\n")
        self.write("memory/shared/projects/Developer-app/sub/elm.md", "x\n")
        index.symlink_to(self.write("journal/index.md", text))
        self.folder_list(f"{listed}private ~/journal\nprivate {self.folder()}/sub\n")
        self.assertEqual(self.run_link("link").stdout, "")
        self.assertEqual((index.read_text(), index.is_symlink()), (text, True))

    def test_no_message_depends_on_a_target_index_that_is_not_shared(self):
        listed = (self.home / "memory/private/folders.txt").read_text()
        for word in ("private", "exclude"):
            for text in ("- mum\n", "- [elm](elm.md)\n"):
                with self.subTest(word, text=text):
                    shutil.rmtree(self.home / "memory/private/projects", ignore_errors=True)
                    self.folder().unlink() if self.folder().is_symlink() else None
                    self.target(text)
                    self.folder_list(
                        f"{listed}{word} ~/memory/shared/projects/Developer-app/MEMORY.md\n"
                    )
                    self.memory("secret.md", "s\n")
                    self.index("- [s](secret.md) hush, [elm](elm.md)\n")
                    self.assertEqual(self.run_link("link").stdout, "")

    @unittest.skipIf(os.geteuid() == 0, "root writes in each folder")
    def test_no_line_is_named_when_the_note_fails_to_move(self):
        self.target("- [[secret]]\n")
        private = self.moved("Developer-app", "private")
        private.mkdir(parents=True)
        private.chmod(0o500)
        self.addCleanup(private.chmod, 0o700)
        self.assertEqual(self.run_link("link", code=2).stdout, "")
        self.assertTrue((self.folder() / "secret.md").is_file())

    def private_sub(self):
        """A subfolder that is private with its index. Return the text of that index."""
        self.folder_list(FOLDERS + f"private {self.folder()}/sub\n")
        self.memory("sub/secret.md", "s\n")
        text = "- [s](secret.md) hush, [top](../top.md)\n"
        self.memory("sub/MEMORY.md", text)
        return text

    def test_an_index_that_goes_private_keeps_its_lines(self):
        text = self.private_sub()
        self.assertEqual(self.run_link("link").stdout, "")
        self.assertEqual(
            (self.moved("Developer-app", "private") / "sub/MEMORY.md").read_text(), text
        )
        self.assertFalse((self.moved("Developer-app") / "sub/MEMORY.md").exists())

    def test_the_shared_copy_of_an_index_that_goes_private_loses_the_note(self):
        text = self.private_sub()
        shared = self.write(
            "memory/shared/projects/Developer-app/sub/MEMORY.md",
            "- [s](secret.md) hush, [elm](elm.md)\n",
        )
        out = self.run_link("link").stdout
        self.assertEqual(
            (shared.read_text(), out), ("", self.lost("elm.md").replace("/MEMORY", "/sub/MEMORY"))
        )
        self.assertEqual(
            (self.moved("Developer-app", "private") / "sub/MEMORY.md").read_text(), text
        )

    def test_two_copies_that_lose_one_note_name_the_index_once(self):
        self.target("- [s](secret.md) hush, [elm](elm.md)\n")
        self.index("- [s](secret.md) hush and [elm](elm.md)\n")
        self.assertEqual(self.linked(), ("", self.lost("elm.md")))

    def test_a_note_that_the_joined_index_links_is_not_named(self):
        self.target("- [s](secret.md) hush, [elm](elm.md)\n")
        self.index("- [elm](elm.md)\n")
        self.assertEqual(self.linked(), ("- [elm](elm.md)\n", ""))

    def telling(self, numbers):
        word, it = ("lines", "them") if "," in numbers else ("line", "it")
        return (
            f"~/memory/shared/projects/Developer-app/MEMORY.md: {word} {numbers} can still tell "
            f"about a note that went to the private side. Correct {it}\n"
        )

    def test_the_lines_that_can_still_tell_are_named_after_the_other_messages(self):
        self.memory("secret.md", "---\nname: tall tree\n---\ns\n")
        self.index(
            "- [s](secret.md)\n  more of it\n- [[secret]]\n- the tall tree\n"
            "- [s](secret.md), [elm](elm.md)\n"
        )
        r = self.run_link("link")
        self.assertEqual(r.stdout, self.lost("elm.md") + self.telling("1, 2"))

    def test_the_numbers_are_those_of_the_joined_index(self):
        self.target("- [a](a.md)\n- [b](b.md)\n")
        self.index("- [s](secret.md)\n  more of it\n- `secret.md`\n")
        r = self.run_link("link")
        self.assertEqual(r.stdout, self.telling("3, 4"))

    def test_dry_run_names_no_line(self):
        self.index("- [[secret]]\n")
        self.assertNotIn("can still tell", self.run_link("link", "--dry-run").stdout)

    def test_an_index_that_goes_private_is_not_named(self):
        self.folder_list(FOLDERS + f"private {self.folder()}/sub\n")
        self.memory("sub/secret.md", "s\n")
        self.memory("sub/MEMORY.md", "- [[secret]]\n")
        self.assertEqual(self.run_link("link").stdout, "")

    def test_the_lost_line_is_named_when_a_file_then_fails_to_move(self):
        self.target("- [s](secret.md) hush, [elm](elm.md)\n")
        private = self.moved("Developer-app", "private")
        private.mkdir(parents=True)
        private.chmod(0o500)
        self.addCleanup(private.chmod, 0o700)
        r = self.run_link("link", code=2)
        self.assertEqual(r.stdout, self.lost("elm.md"))


class ClaudeNameTest(LinkTools, MemCase):
    """The folder list and the Claude note folders use different names for these folders."""

    def cut(self, rel):
        return self.project(rel)[:200] + "-abc123"

    def check_side(self, listed, name, side):
        self.folder_list(f"shared ~/code\n{listed}\n")
        self.write(f".claude/projects/{name}/memory/n.md", "A zebra fact.\n")
        project = name.removeprefix(self.project("code").removesuffix("code"))
        found = f"projects/{name}/memory/n.md"
        hidden = side == "private"
        self.assertEqual(found not in self.mem("search", "zebra").stdout, hidden)
        self.run_link("link")
        self.assertEqual(files(self.moved(project, side)), {"n.md": "A zebra fact.\n"})
        self.assertEqual(
            f"projects/{project}/n.md" not in self.mem("search", "zebra").stdout, hidden
        )

    def test_a_private_folder_with_an_emoji(self):
        self.check_side("private ~/code/a\U0001f600b", self.project("code") + "-a--b", "private")

    def test_a_private_folder_with_a_decomposed_umlaut(self):
        self.check_side("private ~/code/Zu\u0308ri", self.project("code") + "-Z-ri", "private")

    def test_a_private_folder_with_a_long_path(self):
        rel = "code/" + "x" * 200
        self.check_side(f"private ~/{rel}", self.cut(rel), "private")

    def test_a_folder_below_a_private_folder_with_a_long_path(self):
        rel = "code/" + "y" * 200
        self.check_side(f"private ~/{rel}", self.cut(rel + "/sub"), "private")

    def test_a_long_folder_below_a_private_folder(self):
        self.check_side("private ~/code/p", self.cut("code/p/" + "z" * 200), "private")

    def test_a_shared_folder_with_a_long_path(self):
        rel = "other/" + "s" * 200
        name = importlib.import_module("rig.domain.notes").claude_name(self.home.resolve() / rel)
        self.check_side(f"shared ~/{rel}", name, "shared")

    def test_a_long_folder_below_a_shared_folder_with_a_long_path_is_private(self):
        rel = "other/" + "s" * 200
        self.check_side(f"shared ~/{rel}", self.cut(rel + "/sub"), "private")

    def full(self):
        """A folder whose name has 200 characters, and the cut name of its longer sibling."""
        rel = "other/" + "f" * (199 - len(self.project("other")))
        self.assertEqual(len(self.project(rel)), 200)
        return rel, self.cut(rel + "f")

    def test_a_long_sibling_of_a_shared_folder_with_a_full_name_is_private(self):
        rel, sibling = self.full()
        self.check_side(f"shared ~/{rel}", sibling, "private")

    def test_a_shared_folder_with_a_full_name(self):
        rel, _ = self.full()
        self.check_side(f"shared ~/{rel}", self.project(rel), "shared")

    def test_a_cut_name_after_the_full_name_of_a_private_folder_is_private(self):
        rel, sibling = self.full()
        self.check_side(f"shared ~/other\nprivate ~/{rel}", sibling, "private")


class StartHookTest(LinkTools, HookCase):
    def test_start_hook_says_nothing_about_a_lost_line(self):
        self.folder_list(
            FOLDERS
            + f"private ~/.claude/projects/{self.project('Developer/app')}/memory/secret.md\n"
        )
        self.memory("secret.md", "s\n")
        self.memory("MEMORY.md", "- [s](secret.md), [elm](elm.md)\n- [[secret]]\n")
        self.assertEqual(self.start(env={"RIG_MEM_HOME": str(self.home)}), "")
        self.assertEqual(
            (self.folder().is_symlink(), files(self.folder())),
            (True, {"MEMORY.md": "- [[secret]]\n"}),
        )
        self.assertEqual(self.errors(), [])

    def test_start_hook_says_nothing_while_another_link_runs(self):
        self.write("memory/profile.md", "I like short answers.\n")
        self.memory("n.md", "x\n")
        link = importlib.import_module("rig.mem.link")
        with link.locked(self.home):
            out = self.start(env={"RIG_MEM_HOME": str(self.home)})
        self.assertEqual(
            json.loads(out)["hookSpecificOutput"]["additionalContext"], "I like short answers."
        )
        self.assertEqual((self.folder().is_symlink(), self.errors()), (False, []))

    def test_start_hook_works_with_a_link_of_a_folder_that_is_no_longer_shared(self):
        self.write("memory/profile.md", "I like short answers.\n")
        self.memory("n.md", "x\n")
        self.start()
        self.assertTrue(self.folder().is_symlink())
        self.memory("n.md", "y\n", "dotfiles")
        self.folder_list(FOLDERS + "private ~/Developer/app\n")
        out = self.start(env={"RIG_MEM_HOME": str(self.home)})
        self.assertEqual(
            json.loads(out)["hookSpecificOutput"]["additionalContext"], "I like short answers."
        )
        self.assertTrue(self.folder("dotfiles").is_symlink())
        self.assertEqual(self.errors(), [])

    def test_start_hook_without_a_folder_list_moves_nothing(self):
        self.memory("n.md", "x\n")
        (self.home / "memory/private/folders.txt").unlink()
        self.start()
        self.assertEqual(
            (self.folder().is_symlink(), files(self.folder())), (False, {"n.md": "x\n"})
        )
        self.assertEqual(list((self.home / "memory").rglob("*.md")), [])

    def test_start_hook_links_a_new_project(self):
        self.write("memory/profile.md", "I like short answers.\n")
        self.memory("n.md", "x\n")
        for cli in ("codex", "gemini"):
            self.start(cli=cli)
        self.assertFalse(self.folder().is_symlink())
        out = self.start(env={"RIG_MEM_HOME": str(self.home)})
        self.assertEqual(
            json.loads(out)["hookSpecificOutput"]["additionalContext"], "I like short answers."
        )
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
        payload = {
            "session_id": "s",
            "cwd": str(self.cwd),
            "hook_event_name": "SessionStart",
            "source": "startup",
        }
        stdin = mock.Mock(**{"buffer.read.return_value": json.dumps(payload).encode()})
        done = []

        def slow(home, folders):
            time.sleep(1)
            done.append(home)

        with (
            mock.patch.dict(os.environ, {"RIG_MEM_HOME": str(self.home)}),
            mock.patch("sys.stdin", stdin),
            mock.patch("sys.stdout"),
            mock.patch.object(hooks, "TIME_LIMIT", 0.3),
            mock.patch.object(link, "link_all", slow),
        ):
            self.assertEqual(hooks.hook(["start", "--cli", "claude"]), 0)
        self.assertEqual((done, self.errors()), ([], ["HookTimeout"]))


class UnlinkTest(LinkTools, MemCase):
    def test_unlink_restores_real_folders(self):
        self.folder_list(
            FOLDERS
            + f"private ~/.claude/projects/{self.project('Developer/app')}/memory/secret.md\n"
        )
        self.memory("open.md", "open\n")
        self.memory("secret.md", "secret\n")
        self.memory("data/t.csv", "t\n")
        self.memory("n.md", "j\n", "journal")
        self.run_link("link")
        foreign = self.link(
            f".claude/projects/{self.project('Developer/z')}/memory", self.home / "dotfiles"
        )
        self.run_link("unlink")
        self.assertEqual(
            [self.folder().is_symlink(), self.folder("journal").is_symlink()], [False, False]
        )
        self.assertEqual(
            files(self.folder()),
            {"data/t.csv": "t\n", "open.md": "open\n", "secret.md": "secret\n"},
        )
        self.assertEqual(files(self.folder("journal")), {"n.md": "j\n"})
        self.assertEqual(files(self.home / "memory/shared"), {})
        self.assertTrue(foreign.is_symlink())

    def test_unlink_keeps_both_notes_of_one_name(self):
        self.memory("n.md", "shared\n")
        self.run_link("link")
        other = self.write("memory/private/projects/Developer-app/n.md", "private\n")
        r = self.run_link("unlink", code=2)
        self.assertIn(str(other), r.stderr)
        self.assertEqual(
            ((self.folder() / "n.md").read_text(), other.read_text()), ("shared\n", "private\n")
        )

    def test_note_that_scope_made_private_stays_private(self):
        private = self.moved("Developer-app", "private") / "n.md"
        self.memory("n.md", "secret\n")
        self.memory("open.md", "open\n")
        self.memory("MEMORY.md", "- [n](n.md)\n- [o](open.md)\n")
        self.run_link("link")
        self.run_link("scope", str(self.moved("Developer-app") / "n.md"), "private")
        opened = {"MEMORY.md": "- [o](open.md)\n", "open.md": "open\n"}
        for _ in range(2):
            r = self.run_link("unlink")
            self.assertIn("notes that stay private: 1, in ~/memory/private/projects", r.stdout)
            self.assertFalse(self.folder().is_symlink())
            self.assertEqual((files(self.folder()), private.read_text()), (opened, "secret\n"))
        self.run_link("link")
        self.assertTrue(self.folder().is_symlink())
        self.assertEqual(
            (files(self.moved("Developer-app")), private.read_text()), (opened, "secret\n")
        )

    def test_only_note_that_scope_made_private_stays_private(self):
        private = self.moved("Developer-app", "private") / "n.md"
        self.memory("n.md", "secret\n")
        self.run_link("link")
        self.run_link("scope", str(self.moved("Developer-app") / "n.md"), "private")
        for command in ("unlink", "link", "unlink", "link"):
            self.run_link(command)
            self.assertEqual(private.read_text(), "secret\n")
        self.assertEqual(files(self.home / "memory/shared"), {})
        self.assertTrue(self.folder().is_symlink())

    def test_note_stays_private_when_its_project_becomes_shared(self):
        self.memory("n.md", "secret\n", "journal")
        self.run_link("link")
        self.folder_list(FOLDERS.replace("private ~/journal", "shared ~/journal"))
        for command in ("unlink", "link"):
            self.run_link(command)
            self.assertEqual(files(self.moved("journal", "private")), {"n.md": "secret\n"})

    def test_unlink_without_a_folder_list_moves_no_private_note(self):
        self.memory("n.md", "secret\n")
        self.memory("open.md", "open\n")
        self.run_link("link")
        self.run_link("scope", str(self.moved("Developer-app") / "n.md"), "private")
        list_file = self.home / "memory/private/folders.txt"
        list_file.unlink()
        self.assertRegex(self.run_link("unlink", code=2).stderr, r"\Aerror: .*\nfix: restore ")
        self.assertTrue(self.folder().is_symlink())
        self.assertEqual(
            [files(self.moved("Developer-app", side)) for side in ("shared", "private")],
            [{"open.md": "open\n"}, {"n.md": "secret\n"}],
        )
        (self.moved("Developer-app", "private") / "n.md").unlink()
        self.run_link("unlink")
        self.assertEqual(files(self.folder()), {"open.md": "open\n"})

    def test_documented_steps_share_a_project_that_was_linked_as_private(self):
        def scope(name, side):
            source = self.moved("journal", "private" if side == "shared" else "shared") / name
            r = self.mem("scope", str(source), side, cwd=self.home, mem_home=self.home)
            self.assertEqual(r.returncode, 0, r.stderr)

        self.memory("n.md", "x\n", "journal")
        self.memory("stays.md", "x\n", "journal")
        self.memory("MEMORY.md", "- [n](n.md)\n- [s](stays.md)\n", "journal")
        self.run_link("link")
        self.folder_list(FOLDERS.replace("private ~/journal", "shared ~/journal"))
        self.assertIn("notes that stay private: 3", self.run_link("unlink").stdout)
        self.run_link("link")
        scope("n.md", "shared")
        self.assertEqual(files(self.folder("journal")), {"n.md": "x\n"})
        self.assertEqual(
            files(self.moved("journal", "private")),
            {"MEMORY.md": "- [s](stays.md)\n", "stays.md": "x\n"},
        )

    def test_note_that_scope_shared_is_private_again_after_a_relink(self):
        self.memory("n.md", "x\n", "journal")
        self.run_link("link")
        note = self.moved("journal", "private") / "n.md"
        r = self.mem("scope", str(note), "shared", cwd=self.home, mem_home=self.home)
        self.assertEqual((r.returncode, note.exists()), (0, False), r.stderr)
        self.run_link("unlink")
        self.run_link("link")
        self.assertEqual(
            (files(self.moved("journal")), files(self.moved("journal", "private"))),
            ({}, {"n.md": "x\n"}),
        )

    def test_unlink_without_a_private_note_says_nothing_about_one(self):
        self.memory("n.md", "x\n")
        self.run_link("link")
        self.assertEqual(self.run_link("unlink").stdout, "")

    def test_stopped_unlink_is_finished(self):
        def missing(folder):
            folder.unlink()

        def empty(folder):
            missing(folder)
            folder.mkdir()

        def half(folder):
            empty(folder)
            os.rename(self.moved("Developer-app") / "a.md", folder / "a.md")

        def written_since(folder):
            half(folder)
            (folder / "MEMORY.md").write_text("- [c](c.md)\n")

        for stop in (missing, empty, half, written_since):
            with self.subTest(stop.__name__):
                self.private_note()
                stop(self.folder())
                self.run_link("unlink")
                index = "- [c](c.md)\n- [a](a.md)\n" if stop is written_since else "- [a](a.md)\n"
                self.assertEqual(
                    files(self.folder()), {"MEMORY.md": index, "a.md": "a\n", "secret.md": "s\n"}
                )
                self.assertEqual([p for p in (self.home / "memory").rglob("*.md")], [])
                shutil.rmtree(self.folder())

    def private_note(self):
        self.folder_list(
            FOLDERS
            + f"private ~/.claude/projects/{self.project('Developer/app')}/memory/secret.md\n"
        )
        for name, text in (("a.md", "a\n"), ("secret.md", "s\n"), ("MEMORY.md", "- [a](a.md)\n")):
            self.memory(name, text)
        self.run_link("link")

    def test_unlink_of_a_real_folder_reports_a_conflict_until_it_is_solved(self):
        self.memory("n.md", "here\n")
        self.write("memory/shared/projects/Developer-app/a.md", "a\n")
        other = self.write("memory/shared/projects/Developer-app/n.md", "there\n")
        for _ in range(2):
            self.assertIn(str(other), self.run_link("unlink", code=2).stderr)
            self.assertEqual(
                (files(self.folder()), files(other.parent)),
                ({"n.md": "here\n"}, {"a.md": "a\n", "n.md": "there\n"}),
            )
        (self.folder() / "n.md").unlink()
        self.run_link("unlink")
        self.assertEqual(files(self.folder()), {"a.md": "a\n", "n.md": "there\n"})

    def test_unlink_leaves_an_excluded_folder_alone(self):
        folder = self.memory("a.md", "a\n").parent
        self.folder_list(FOLDERS + f"exclude {folder}\n")
        note = self.write("memory/shared/projects/Developer-app/n.md", "x\n")
        self.run_link("unlink")
        self.assertEqual((files(folder), note.read_text()), ({"a.md": "a\n"}, "x\n"))

    def test_failed_unlink_puts_the_link_back(self):
        self.memory("n.md", "x\n")
        self.run_link("link")
        link = importlib.import_module("rig.mem.link")
        folders = importlib.import_module("rig.mem.access").read_folders(self.home)
        with (
            mock.patch.object(link.os, "link", side_effect=OSError("no")),
            mock.patch("sys.stderr"),
        ):
            self.assertEqual(link.unlink(self.home, folders), 2)
        self.assertTrue(self.folder().is_symlink())
        self.assertEqual(files(self.folder()), {"n.md": "x\n"})

    def test_unlink_warns_about_the_next_sync(self):
        self.memory("n.md", "x\n")
        self.run_link("link")
        memory = self.home / "memory"
        git(memory, "init", "-q")
        self.assertNotIn("sync", self.run_link("unlink").stdout)
        git(memory, "remote", "add", "origin", "/nowhere")
        self.run_link("link")
        self.assertIn("the next rig mem sync deletes", self.run_link("unlink").stdout)

    def test_unlink_of_a_link_without_notes_leaves_a_folder(self):
        self.link(
            f".claude/projects/{self.project('Developer/app')}/memory",
            self.home / "memory/shared/projects/Developer-app",
        )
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
