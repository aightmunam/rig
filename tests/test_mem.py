"""Tests for rig mem. Each test runs on a temporary home."""

import importlib
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from enum import Enum
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

FOLDERS = """\
shared ~/Developer
shared ~/dotfiles
scratch ~/.t3/scratch
private ~/journal  # made up
"""


class MemCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        for folder in ("Developer/app", "dotfiles", "journal", ".t3/scratch/x"):
            (self.home / folder).mkdir(parents=True)
        self.folder_list(FOLDERS)
        self.cwd = self.home / "Developer/app"

    def write(self, rel, text):
        path = self.home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def folder_list(self, text):
        return self.write("memory/private/folders.txt", text)

    def project(self, rel):
        return re.sub(r"[^A-Za-z0-9]", "-", str(self.home.resolve() / rel))

    def memory(self, name, text, project="Developer/app"):
        return self.write(f".claude/projects/{self.project(project)}/memory/{name}", text)

    def link(self, rel, target):
        path = self.home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(target)
        return path

    def mem(self, *args, cwd=None, before=None, mem_home=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith("RIG_MEM_")}
        env["HOME"] = str(self.home)
        if mem_home:
            env["RIG_MEM_HOME"] = str(mem_home)
        if "RIG_BIN" in os.environ:
            cmd = shlex.split(os.environ["RIG_BIN"])
        else:
            cmd = [sys.executable, "-m", "rig"]
            env["PYTHONPATH"] = str(ROOT / "src")
        return subprocess.run(
            [*cmd, "mem", *args],
            check=False,
            cwd=cwd or self.cwd,
            env=env,
            capture_output=True,
            text=True,
            preexec_fn=before,
        )


class MovedTest(MemCase):
    def search(self, *args):
        return self.mem("search", *args)

    def check(self):
        return self.mem("check")

    def page_map(self, *rows):
        self.write(
            "thoughts/global/me/page-map.md",
            "".join(
                f"| T | https://x.net/wiki/spaces/A/pages/{page} | {checked} | none |\n"
                for page, checked in rows
            ),
        )

    def fake_atl(self, body):
        self.write(".agents/bin/atl", "#!/bin/sh\n" + body).chmod(0o755)

    def test_search_prints_the_path_of_a_matching_memory(self):
        self.memory("reload.md", "A dashboard reload kills the active runs.")
        self.memory("other.md", "Invoices need a tax number.")
        r = self.search("dashboard reload")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(
            f"~/.claude/projects/{self.project('Developer-app')}/memory/reload.md", r.stdout
        )
        self.assertNotIn("other.md", r.stdout)

    def test_memories_and_thoughts_are_separate_lists(self):
        self.memory("reload.md", "A dashboard reload kills runs.")
        self.write("thoughts/repos/app/shared/plans/plan.md", "dashboard reload " * 50)
        r = self.search("dashboard reload")
        self.assertEqual(r.returncode, 0, r.stderr)
        memories, thoughts = r.stdout.split("## Thoughts")
        self.assertIn("## Memories", memories)
        self.assertIn("memory/reload.md", memories)
        self.assertIn("~/thoughts/repos/app/shared/plans/plan.md", thoughts)
        self.assertNotIn("plan.md", memories)

    def test_query_with_punctuation_is_plain_words(self):
        self.memory("ticket.md", "PLAN-999 needs a backfill.")
        r = self.search('PLAN-999: "backfill')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("memory/ticket.md", r.stdout)

    def test_no_match_exits_1(self):
        self.memory("other.md", "Invoices need a tax number.")
        r = self.search("kubernetes")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertNotIn("other.md", r.stdout)

    def test_result_shows_the_matching_text(self):
        self.memory("reload.md", "Intro words. " * 60 + "A dashboard reload kills the active runs.")
        r = self.search("reload")
        self.assertIn("kills the active runs", r.stdout)

    def test_index_file_is_not_a_result(self):
        self.memory("MEMORY.md", "- [Reload](reload.md) dashboard reload kills runs")
        self.memory("reload.md", "A dashboard reload kills the active runs.")
        r = self.search("dashboard reload")
        self.assertIn("memory/reload.md", r.stdout)
        self.assertNotIn("memory/MEMORY.md", r.stdout)

    def test_words_in_the_file_name_match(self):
        self.memory("flaky_tests.md", "Run them alone first.")
        r = self.search("flaky")
        self.assertIn("memory/flaky_tests.md", r.stdout)

    def test_each_list_stops_at_five_unless_n_is_given(self):
        for i in range(8):
            self.memory(f"note{i}.md", "dashboard reload")
        self.assertEqual(self.search("reload").stdout.count("memory/note"), 5)
        self.assertEqual(self.search("-n", "7", "reload").stdout.count("memory/note"), 7)

    def test_file_with_invalid_utf8_does_not_stop_the_search(self):
        self.memory("bad.md", "").write_bytes(b"caf\xe9 dashboard reload")
        self.memory("good.md", "dashboard reload")
        r = self.search("reload")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("memory/good.md", r.stdout)
        self.assertIn("memory/bad.md", r.stdout)

    def test_query_with_no_words_is_wrong_usage(self):
        self.memory("reload.md", "dashboard reload")
        r = self.search("...")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)

    def test_check_lists_a_memory_that_names_a_missing_path(self):
        self.write("app/run.sh", "")
        self.memory("MEMORY.md", "- [Old](old.md)\n- [Good](good.md)")
        self.memory("old.md", "Start it with `~/app/gone.sh`.")
        self.memory("good.md", "Start it with `~/app/run.sh`.")
        r = self.check()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("memory/old.md: missing path ~/app/gone.sh", r.stdout)
        self.assertNotIn("good.md", r.stdout)

    def test_check_lists_a_memory_that_the_index_does_not_name(self):
        self.memory("MEMORY.md", "- [Good](good.md)")
        self.memory("good.md", "Fact.")
        self.memory("lost.md", "Fact.")
        r = self.check()
        self.assertIn("memory/lost.md: not in MEMORY.md", r.stdout)
        self.assertNotIn("good.md", r.stdout)

    def test_check_lists_a_mapped_page_edited_after_its_check(self):
        self.page_map(("11", "2026-05-01"), ("22", "2026-07-01"))
        self.fake_atl("echo Title; echo url; echo 'Last edit: 2026-06-01'")
        r = self.check()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("pages/11: edited 2026-06-01, checked 2026-05-01", r.stdout)
        self.assertNotIn("pages/22", r.stdout)

    def test_check_names_a_page_that_it_could_not_read(self):
        self.page_map(("11", "2026-05-01"))
        self.fake_atl("echo 'atl: no token' >&2; exit 2")
        r = self.check()
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("pages/11: could not be read", r.stdout)

    def test_check_without_atl_could_not_read_the_page(self):
        self.page_map(("11", "2026-05-01"))
        r = self.check()
        self.assertEqual(
            (r.returncode, r.stdout, r.stderr),
            (2, "https://x.net/wiki/spaces/A/pages/11: could not be read\n", ""),
        )


class ScopeTest(MemCase):
    def scopes(self):
        from rig.mem.access import read_folders
        from rig.mem.notes import load_notes

        notes = load_notes(self.home, read_folders(self.home))
        names = [n.path.name for n in notes]
        self.assertEqual(sorted(names), sorted(set(names)))
        return {n.path.name: n.scope.value for n in notes}

    def test_scope_table(self):
        self.memory("app.md", "Fact.")
        self.memory("dot.md", "Fact.", "dotfiles")
        self.memory("scratch.md", "Fact.", ".t3/scratch/x")
        self.write("memory/shared/projects/x/shared.md", "Fact.")
        self.write("memory/private/projects/x/private.md", "Fact.")
        self.write("memory/private/pages/page.md", "Fact.")
        self.write("memory/shared/projects/y/linked.md", "Fact.")
        link = self.home / ".claude/projects" / self.project("Developer/y") / "memory"
        link.parent.mkdir(parents=True)
        link.symlink_to(self.home / "memory/shared/projects/y")
        self.assertEqual(
            self.scopes(),
            {
                "app.md": "shared",
                "dot.md": "shared",
                "scratch.md": "private",
                "shared.md": "shared",
                "private.md": "private",
                "page.md": "private",
                "linked.md": "shared",
            },
        )
        (self.home / "memory/private/folders.txt").unlink()
        self.assertEqual(
            self.scopes(),
            {
                "app.md": "private",
                "dot.md": "private",
                "scratch.md": "private",
                "shared.md": "shared",
                "private.md": "private",
                "page.md": "private",
                "linked.md": "shared",
            },
        )

    def test_a_note_has_its_repo_and_edit_date(self):
        from rig.mem.access import read_folders
        from rig.mem.notes import load_notes

        noon = 1777636800
        for path in (
            self.memory("claude.md", "Fact."),
            self.write("memory/shared/projects/Developer-app/own.md", "Fact."),
        ):
            os.utime(path, (noon, noon))
        self.write("memory/shared/projects/Developer-app/README.md", "Readme.")
        (self.home / "memory/shared/gone.md").symlink_to(self.home / "nothing.md")
        notes = load_notes(self.home, read_folders(self.home))
        self.assertEqual(
            sorted((n.path.name, n.repo, n.edited) for n in notes),
            [
                ("claude.md", "Developer-app", "2026-05-01"),
                ("own.md", "Developer-app", "2026-05-01"),
            ],
        )

    def test_access_table(self):
        from rig.domain.access import ACCESS
        from rig.mem.access import folder_of, read_folders

        (self.home / "journal/sub").mkdir()
        (self.home / "journal-x").mkdir()
        (self.home / "wt/app/x").mkdir(parents=True)
        (self.home / "link").symlink_to(self.home / "journal/sub")
        expected = {
            self.home: "PRIVATE",
            self.home / "journal/sub": "PRIVATE",
            self.home / "link": "PRIVATE",
            self.home / ".t3/scratch/x": "SCRATCH",
            self.home / "Developer/app": "WORK",
            self.home / "journal-x": "WORK",
            self.home / "journal/gone": "WORK",
            self.home / "wt/app/x": "WORK",
            Path("/tmp"): "WORK",
        }
        folders = read_folders(self.home)
        self.assertEqual(
            {cwd: folder_of(cwd, self.home, folders).name for cwd in expected}, expected
        )
        self.assertEqual(
            {
                kind.name: ([s.value for s in a.recall], [s.value for s in a.search], a.guard)
                for kind, a in ACCESS.items()
            },
            {
                "PRIVATE": (["shared", "private"], ["shared", "private"], False),
                "SCRATCH": (["shared"], ["shared", "private"], False),
                "WORK": (["shared"], ["shared"], True),
            },
        )


class DomainTest(unittest.TestCase):
    """The rules of rig.domain that need no home."""

    def test_each_type_is_a_frozen_dataclass_or_an_enum(self):
        files = [
            f for part in ("domain", "mem") for f in (ROOT / "src/rig" / part).glob("[!_]*.py")
        ]
        for name in sorted(f"{path.parent.name}.{path.stem}" for path in files):
            module = importlib.import_module(f"rig.{name}")
            for kind in vars(module).values():
                if not isinstance(kind, type) or kind.__module__ != module.__name__:
                    continue
                if issubclass(kind, Exception):
                    continue
                with self.subTest(module=name, kind=kind.__name__):
                    frozen = getattr(kind, "__dataclass_params__", None)
                    self.assertTrue(issubclass(kind, Enum) or (frozen and frozen.frozen))

    def test_note_text_table(self):
        from rig.domain.notes import Note, Scope, note_from

        path = Path("/m/elm.md")
        for text, name, description, body in (
            ("---\nname: Elm\ndescription: A tree.\n---\nBody", "Elm", "A tree.", "Body"),
            ("\n  First line. \nSecond", "elm", "First line.", "\n  First line. \nSecond"),
            ("---\nname:\n---\n", "elm", "", ""),
        ):
            with self.subTest(text):
                self.assertEqual(
                    note_from(path, text, Scope.SHARED, "app", "2026-01-02"),
                    Note(path, name, description, body, Scope.SHARED, "app", "2026-01-02"),
                )

    def test_best_notes_table(self):
        from rig.domain.notes import Note, Scope
        from rig.domain.recall import best_notes

        notes = [
            Note(Path(f"/m/{name}.md"), name, "", "", Scope.SHARED, repo, "")
            for name, repo in (("b", ""), ("a", ""), ("app", "app"), ("few", "app"))
        ]
        scores = [(0, 2.0), (1, 2.0), (2, 1.6), (3, 9.0)]
        in_head = {0: 4, 1: 5, 2: 4, 3: 3}
        for words, repo, limit, expected in (
            (6, "", 3, ["a", "b", "app"]),
            (6, "app", 3, ["app", "a", "b"]),
            (6, "app", 1, ["app"]),
            (3, "", 2, ["few", "a"]),
            (4, "other", 9, ["a", "b", "app"]),
        ):
            with self.subTest(words=words, repo=repo, limit=limit):
                found = best_notes(notes, scores, in_head, words, repo, limit)
                self.assertEqual([note.name for note in found], expected)
        found = best_notes(notes, [(0, 2.0), (2, 2.1)], in_head, 6, "", 2)
        self.assertEqual([note.name for note in found], ["app", "b"])

    def test_folder_list_table(self):
        from rig.domain.access import Folders, parse_folders
        from rig.errors import ConfigError

        path, home = Path("/list.txt"), Path("/home/ana")
        self.assertEqual(
            parse_folders(b"shared ~/a b # c\n\nprivate /x\nshared ~\n", path, home),
            Folders(shared=(home / "a b", home), private=(Path("/x"),)),
        )
        self.assertEqual(parse_folders(b"", path, home), Folders())
        for data, problem in {
            b"\nshared\n": "2: need one of shared, private, scratch, exclude, then a path",
            b"public /x": "1: need one of shared, private, scratch, exclude, then a path",
            b"private x": "1: the path must start with / or ~/",
            b"private /\xff": "1: not UTF-8",
        }.items():
            with self.subTest(data=data), self.assertRaises(ConfigError) as caught:
                parse_folders(data, path, home)
            self.assertEqual(caught.exception.msg, f"/list.txt:{problem}")

    def test_folder_list_state_table(self):
        from rig.domain.access import Folders, ListBad, ListMissing, ListRead
        from rig.mem.state import folder_list_state

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        path = home / "memory/private/folders.txt"
        path.parent.mkdir(parents=True)
        read = Folders(private=(home / "journal",))
        for data, expected, word in (
            (None, ListMissing(), "missing"),
            (b"", ListRead(Folders()), "ok"),
            (b"private ~/journal", ListRead(read), "ok"),
            (b"nonsense", ListBad(), "bad"),
        ):
            with self.subTest(data):
                path.unlink(missing_ok=True)
                if data is not None:
                    path.write_bytes(data)
                self.assertEqual(folder_list_state(home), expected)
                self.assertEqual(expected.state, word)
        self.assertEqual(ListMissing().folders, Folders())
        self.assertFalse(hasattr(ListBad(), "folders"))

    def test_place_table(self):
        from rig.domain.access import parts_below

        for place, root, expected in (
            ("/a/b", "/a/b", []),
            ("/a/b/c/d.md", "/a/b", ["c", "d.md"]),
            ("//a/b/", "/a", ["b"]),
            ("/a", "/", ["a"]),
            ("/a/bc", "/a/b", None),
            ("/a", "/a/b", None),
        ):
            with self.subTest(place=place, root=root):
                self.assertEqual(parts_below(place, root), expected)
                self.assertEqual(os.path.commonpath((place, root)) == root, expected is not None)
        with self.assertRaises(ValueError):
            parts_below("a/b", "/a")

    def test_strictest_side_table(self):
        from rig.domain.access import project_below, strictest
        from rig.domain.notes import Scope

        for sides, expected in {
            (Scope.SHARED, Scope.SHARED): Scope.SHARED,
            (Scope.SHARED, Scope.PRIVATE): Scope.PRIVATE,
            (Scope.PRIVATE, Scope.SHARED): Scope.PRIVATE,
        }.items():
            with self.subTest(sides):
                self.assertIs(strictest(sides), expected)
        places = iter((Scope.PRIVATE, Scope.SHARED))
        strictest(places)
        self.assertEqual(list(places), [Scope.SHARED])
        for project, expected in {"-h-app": True, "-h-app-sub": True, "-h-apple": False}.items():
            with self.subTest(project):
                self.assertIs(project_below(project, ("-h-x", "-h-app")), expected)

    def test_claude_name_table(self):
        from rig.domain.notes import claude_name

        for path, expected in {
            "/h/app": "-h-app",
            "/h/a\U0001f600b": "-h-a--b",
            "/h/Zu\u0308ri": "-h-Z-ri",
            "/h/\udcff": "-h--",
            "/h/" + "a" * 197: "-h-" + "a" * 197,
            "/h/" + "a" * 198: "-h-" + "a" * 197 + "-9p3i0a",
            "/h/" + "\U0001f600" * 99 + "x": "-h-" + "-" * 197 + "-bqc19j",
            "/h/Zu\u0308" + "b" * 300: "-h-Z-" + "b" * 195 + "-yjsjko",
            "/h/\udcff" + "c" * 300: "-h--" + "c" * 196 + "-ij0ypj",
        }.items():
            with self.subTest(path=path):
                self.assertEqual(claude_name(path), expected)

    def test_cut_name_table(self):
        from rig.domain.access import project_below

        root = "-h-" + "a" * 197
        for name, project, cut_alike, expected in (
            (root + "-one", root + "-two", True, True),
            (root + "-one", root + "-two", False, False),
            (root + "-one", "-h-" + "b" * 197 + "-two", True, False),
            (root + "-one", root + "-one", False, True),
            (root, root + "-two", True, True),
            (root, root + "-two", False, False),
            (root, root, False, True),
            (root + "-one", root, True, False),
            (root[:-1], root[:-1] + "-" + "-two", False, True),
        ):
            with self.subTest(name=name[-6:], project=project[-6:], cut_alike=cut_alike):
                self.assertIs(project_below(project, (name,), cut_alike), expected)

    def test_index_line_table(self):
        from rig.domain.index import link_to, split_line

        line = b"- by hand [a](a.md) one; [b](sub/b.md#x) two\r\n"
        parted = split_line(line)
        self.assertEqual([part.target for part in parted.parts], [b"a.md", b"sub/b.md"])
        for leaving, rest in {
            (b"a.md",): b"- [b](sub/b.md#x) two\r\n",
            (b"sub/b.md",): b"- [a](a.md) one\r\n",
            (b"b.md",): b"- [a](a.md) one; [b](sub/b.md#x) two\r\n",
        }.items():
            with self.subTest(leaving):
                self.assertEqual(parted.without(leaving).text, rest)
        for unclear in (
            b"no link\n",
            b"- [a](a.md) and [b](b.md)\n",
            b"- [a](a.md); more\n",
            b"- [a](a.md); see [b](b.md)\n",
            b"- x](c.md) [a](a.md)\n",
        ):
            with self.subTest(unclear):
                self.assertIsNone(split_line(unclear))
        for line, found in {b"[a](a+b.md)": True, b"[a](aab.md)": False}.items():
            with self.subTest(line):
                self.assertIs(bool(link_to((b"a+b.md",)).search(line)), found)


class SearchTest(MemCase):
    def plant_private(self):
        self.write("memory/private/projects/journal/note.md", "A zebra fact.")
        self.write("thoughts/repos/journal/page.md", "A zebra plan.")
        self.folder_list(FOLDERS + "private ~/thoughts/repos/journal\n")

    def test_search_from_a_work_repo_hides_private_notes(self):
        self.plant_private()
        note = "~/memory/private/projects/journal/note.md"
        page = "~/thoughts/repos/journal/page.md"
        r = self.mem("search", "zebra")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(r.stdout, "## Memories\n## Thoughts\n")
        r = self.mem("search", "zebra", cwd=self.home / "journal")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(note + "\n", r.stdout)
        self.assertIn(page + "\n", r.stdout)
        r = self.mem("search", "zebra", cwd=self.home / ".t3/scratch/x")
        self.assertIn(note + " [private]\n", r.stdout)
        self.assertIn(page + " [private]\n", r.stdout)

    def test_a_thoughts_link_to_a_private_note_is_private(self):
        note = self.memory("secret.md", "A zebra fact.", "journal")
        (self.home / "thoughts").mkdir()
        (self.home / "thoughts/link.md").symlink_to(note)
        r = self.mem("search", "zebra")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)

    def test_excluded_folder_is_never_read(self):
        self.memory("old.md", "A zebra fact.", "Developer/dead")
        self.write("thoughts/repos/dead/page.md", "A zebra plan.")
        self.folder_list(
            FOLDERS + f"exclude ~/.claude/projects/{self.project('Developer/dead')}\n"
            "exclude ~/thoughts/repos/dead\n"
        )
        for cwd in (self.home, self.home / ".t3/scratch/x", self.cwd):
            with self.subTest(cwd=cwd):
                r = self.mem("search", "zebra", cwd=cwd)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)

    def test_a_link_in_an_excluded_folder_is_never_read(self):
        text = self.write("journal/doc.md", "A zebra fact.")
        self.link(f".claude/projects/{self.project('Developer/dead')}/memory/note.md", text)
        self.link("thoughts/repos/dead/page.md", text)
        self.folder_list(
            FOLDERS + f"exclude ~/.claude/projects/{self.project('Developer/dead')}\n"
            "exclude ~/thoughts/repos/dead\n"
        )
        for cwd in (self.home, self.home / ".t3/scratch/x", self.cwd):
            with self.subTest(cwd=cwd):
                r = self.mem("search", "zebra", cwd=cwd)
                self.assertEqual(
                    (r.returncode, r.stdout), (1, "## Memories\n## Thoughts\n"), r.stderr
                )

    def results(self, cwd):
        r = self.mem("search", "zebra", cwd=cwd)
        return r.returncode, [line for line in r.stdout.splitlines() if line.startswith("~")]

    def test_a_private_link_to_a_shared_note_shows_only_the_shared_path(self):
        for name in ("one", "two"):
            self.write(f"memory/shared/projects/app/{name}.md", "A zebra fact.")
        self.link(
            f".claude/projects/{self.project('journal')}/memory/one.md",
            self.home / "memory/shared/projects/app/one.md",
        )
        self.link(
            "memory/private/projects/secret/two.md", self.home / "memory/shared/projects/app/two.md"
        )
        for cwd in (self.cwd, self.home / "journal", self.home / ".t3/scratch/x"):
            with self.subTest(cwd=cwd):
                code, paths = self.results(cwd)
                self.assertEqual(
                    (code, sorted(paths)),
                    (
                        0,
                        [
                            "~/memory/shared/projects/app/one.md",
                            "~/memory/shared/projects/app/two.md",
                        ],
                    ),
                )

    def test_a_shared_link_to_a_shared_note_shows_the_path_of_the_file(self):
        found_later = self.memory("later.md", "A zebra fact.")
        self.link("memory/shared/first.md", found_later)
        found_earlier = self.write("memory/shared/earlier.md", "A zebra fact.")
        self.link(f".claude/projects/{self.project('Developer/app')}/memory/last.md", found_earlier)
        code, paths = self.results(self.cwd)
        self.assertEqual(
            (code, sorted(paths)),
            (
                0,
                [
                    f"~/.claude/projects/{self.project('Developer/app')}/memory/later.md",
                    "~/memory/shared/earlier.md",
                ],
            ),
        )

    def test_a_private_link_to_a_shared_page_shows_only_the_shared_path(self):
        page = self.write("thoughts/repos/app/page.md", "A zebra plan.")
        self.link("thoughts/repos/journal/page.md", page)
        self.folder_list(FOLDERS + "private ~/thoughts/repos/journal\n")
        for cwd in (self.cwd, self.home / "journal", self.home / ".t3/scratch/x"):
            with self.subTest(cwd=cwd):
                self.assertEqual(self.results(cwd), (0, ["~/thoughts/repos/app/page.md"]))

    def test_a_claude_note_folder_that_is_a_link_is_not_read(self):
        self.write("elsewhere/note.md", "A zebra fact.")
        self.link(
            f".claude/projects/{self.project('Developer/app')}/memory", self.home / "elsewhere"
        )
        for cwd in (self.home, self.home / ".t3/scratch/x", self.cwd):
            with self.subTest(cwd=cwd):
                self.assertEqual(self.results(cwd), (1, []))

    def test_a_claude_project_folder_that_is_a_link_is_not_read(self):
        self.write("elsewhere/memory/note.md", "A zebra fact in `~/gone.md`.")
        self.link(f".claude/projects/{self.project('journal')}", self.home / "elsewhere")
        for cwd in (self.home, self.home / ".t3/scratch/x", self.cwd):
            with self.subTest(cwd=cwd):
                self.assertEqual(self.results(cwd), (1, []))
                r = self.mem("check", cwd=cwd)
                self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)

    def test_a_private_link_to_a_shared_claude_project_shows_only_the_shared_path(self):
        projects = self.home / ".claude/projects"
        shared = self.project("Developer/app")
        for i in range(10):
            self.link(f".claude/projects/-0-before-{i}", projects / shared)
        self.memory("MEMORY.md", "- [Note](note.md)")
        self.memory("note.md", "A zebra fact in `~/gone.md`.")
        for i in range(10):
            self.link(f".claude/projects/-zz-after-{i}", projects / shared)
        note = f"~/.claude/projects/{shared}/memory/note.md"
        for cwd in (self.cwd, self.home / "journal"):
            with self.subTest(cwd=cwd):
                self.assertEqual(self.results(cwd), (0, [note]))
                r = self.mem("check", cwd=cwd)
                self.assertEqual(
                    (r.returncode, r.stdout), (0, f"{note}: missing path ~/gone.md\n"), r.stderr
                )

    def test_rig_mem_home_replaces_the_home(self):
        self.write("memory/shared/projects/app/first.md", "A zebra fact.")
        self.write("second/memory/shared/projects/app/second.md", "A zebra fact.")
        r = self.mem("search", "zebra", mem_home=self.home / "second")
        self.assertEqual(
            (r.returncode, r.stdout),
            (
                0,
                (
                    "## Memories\n~/memory/shared/projects/app/second.md\n"
                    "    A zebra fact.\n## Thoughts\n"
                ),
            ),
            r.stderr,
        )

    def test_description_shapes(self):
        from rig.mem.access import read_folders
        from rig.mem.notes import load_notes

        shapes = {
            "quoted": '---\nname: a\ndescription: "Fact text"\nmetadata:\n'
            "  type: user\n---\nBody.\n",
            "plain": "---\nname: b\ndescription: Fact text\n---\nBody.\n",
            "none": "---\nname: c\nmetadata:\n  description: Nested\n---\n\nFact text\nMore.\n",
            "bare": "\nFact text\nMore.\n",
        }
        for name, text in shapes.items():
            self.write(f"memory/shared/{name}.md", text)
        notes = load_notes(self.home, read_folders(self.home))
        self.assertEqual(
            {n.path.stem: n.description for n in notes}, dict.fromkeys(shapes, "Fact text")
        )

    def test_a_yaml_block_description_is_the_joined_lines(self):
        from rig.mem.access import read_folders
        from rig.mem.notes import load_notes

        styles = {"folded": ">", "literal": "|", "strip": ">-", "keep": "|+"}
        for name, style in styles.items():
            self.write(
                f"memory/shared/{name}.md",
                f"---\ndescription: {style}\n  Fact\n\n  text\nmetadata:\n"
                "  type: user\n---\nBody.\n",
            )
        notes = load_notes(self.home, read_folders(self.home))
        self.assertEqual(
            {n.path.stem: n.description for n in notes}, dict.fromkeys(styles, "Fact text")
        )

    def test_bad_folder_list_stops_the_search(self):
        path = self.home / "memory/private/folders.txt"
        cases = {
            "unknown word": (b"secret ~/x\n", "folders.txt:1"),
            "relative path": (b"# list\nshared Developer\n", "folders.txt:2"),
            "no path": (b"shared\n", "folders.txt:1"),
            "invalid UTF-8": (b"shared ~/a\nprivate ~/caf\xe9\n", "folders.txt:2"),
        }
        for case, (data, where) in cases.items():
            with self.subTest(case=case):
                path.write_bytes(data)
                r = self.mem("search", "zebra")
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn(where, r.stderr)
                self.assertIn("\nfix: ", r.stderr)
                self.assertNotIn("~/x", r.stderr)
        with self.subTest(case="a folder, not a file"):
            path.unlink()
            path.mkdir()
            r = self.mem("search", "zebra")
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("folders.txt", r.stderr)
            self.assertNotIn("Traceback", r.stderr)

    def test_a_name_that_fits_a_private_and_a_shared_path_is_private(self):
        self.folder_list(FOLDERS + "private ~/Developer/secret\n")
        self.memory("tools.md", "A zebra fact.", "Developer/secret-tools")
        self.memory("app.md", "A zebra fact.", "Developer/app")
        self.memory("lookalike.md", "A zebra fact.", "dotfilesx")
        r = self.mem("search", "zebra")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("app.md", r.stdout)
        self.assertNotIn("tools.md", r.stdout)
        self.assertNotIn("lookalike.md", r.stdout)

    def test_listed_paths_and_the_home_are_real_paths(self):
        real = self.home
        self.home = real.with_name("home-link")
        self.home.symlink_to(real)
        self.memory("app.md", "A zebra fact.")
        (self.home / "journal-link").symlink_to(real / "journal")
        self.folder_list("shared ~/Developer\nprivate ~/journal-link\n")
        self.write("memory/private/projects/x/note.md", "A zebra fact.")
        r = self.mem("search", "zebra", cwd=real / "Developer/app")
        self.assertEqual(
            (r.returncode, "app.md" in r.stdout, "note.md" in r.stdout), (0, True, False), r.stderr
        )
        r = self.mem("search", "zebra", cwd=real / "journal")
        self.assertIn("note.md", r.stdout)

    def test_a_deleted_current_folder_is_a_work_folder(self):
        self.write("memory/private/projects/x/note.md", "A zebra fact.")
        gone = self.home / "journal/gone"
        gone.mkdir()
        r = self.mem("search", "zebra", cwd=gone, before=gone.rmdir)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)


class NoteScopeCommandTest(MemCase):
    def project_notes(self):
        self.write("memory/shared/projects/app/note.md", "A zebra fact.")
        self.write("memory/shared/projects/app/other.md", "Other.")
        self.write(
            "memory/shared/projects/app/MEMORY.md", "- [Note](note.md) zebra\n- [Other](other.md)\n"
        )

    def count(self, side):
        return len(list((self.home / "memory" / side).rglob("note.md")))

    def test_scope_command_is_safe_to_repeat(self):
        self.project_notes()
        args = ("scope", "~/memory/shared/projects/app/note.md", "private")
        for _ in range(2):
            r = self.mem(*args, cwd=self.home)
            self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.count("private/projects/app"), self.count("shared")), (1, 0))
        index = self.home / "memory/shared/projects/app/MEMORY.md"
        self.assertEqual(index.read_text(), "- [Other](other.md)\n")
        r = self.mem("scope", "~/memory/private/projects/app/note.md", "shared", cwd=self.home)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.count("private"), self.count("shared/projects/app")), (0, 1))

    def test_scope_command_drops_a_nested_note_from_each_index_of_its_project(self):
        self.write("memory/shared/projects/app/sub/note.md", "A zebra fact.")
        own = self.write(
            "memory/shared/projects/app/sub/MEMORY.md",
            "- [Note](note.md) zebra\n- [Other](other.md)\n",
        )
        top = self.write(
            "memory/shared/projects/app/MEMORY.md",
            "- [Note](sub/note.md) zebra\n- [Top](note.md)\n",
        )
        outside = self.write("memory/shared/projects/MEMORY.md", "- [Note](app/sub/note.md)\n")
        r = self.mem("scope", "~/memory/shared/projects/app/sub/note.md", "private", cwd=self.home)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(
            [index.read_text() for index in (own, top, outside)],
            ["- [Other](other.md)\n", "- [Top](note.md)\n", "- [Note](app/sub/note.md)\n"],
        )
        self.assertEqual((self.count("private/projects/app/sub"), self.count("shared")), (1, 0))

    def test_scope_command_keeps_the_mode_of_the_index(self):
        for mode in (0o600, 0o640, 0o400, 0o664):
            with self.subTest(oct(mode)):
                shutil.rmtree(self.home / "memory", ignore_errors=True)
                self.project_notes()
                index = self.home / "memory/shared/projects/app/MEMORY.md"
                index.chmod(mode)
                r = self.mem(
                    "scope", "~/memory/shared/projects/app/note.md", "private", cwd=self.home
                )
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(index.read_text(), "- [Other](other.md)\n")
                self.assertEqual(oct(stat.S_IMODE(index.stat().st_mode)), oct(mode))

    def test_new_index_is_never_more_open_than_the_old_one(self):
        notes = importlib.import_module("rig.mem.notes")
        index = self.write("memory/private/projects/app/MEMORY.md", "old\n")
        index.chmod(0o600)
        left = self.write("memory/private/projects/app/.MEMORY.md.new", "")
        left.chmod(0o644)
        seen = []
        real = os.fchmod

        def fchmod(fd, mode):
            seen.append(oct(stat.S_IMODE(os.fstat(fd).st_mode)))
            real(fd, mode)

        self.addCleanup(os.umask, os.umask(0))
        with open(left) as reader, mock.patch.object(os, "fchmod", fchmod):
            notes.write_index(index, [b"secret\n"])
            self.assertEqual((reader.read(), seen), ("", [oct(0o600)]))
        self.assertEqual(index.read_text(), "secret\n")

    def test_scope_command_drops_each_form_of_a_line(self):
        note = self.write("memory/shared/projects/app/n.md", "x")
        index = self.write(
            "memory/shared/projects/app/MEMORY.md",
            "- [N](n.md)\n- [N](./n.md)\n- [N](n.md#x)\n- [Other](an.md)\n- [Other](n.mdx)\n",
        )
        self.assertEqual(self.mem("scope", str(note), "private", cwd=self.home).returncode, 0)
        self.assertEqual(index.read_text(), "- [Other](an.md)\n- [Other](n.mdx)\n")

    def test_scope_command_never_overwrites_a_note(self):
        self.project_notes()
        target = self.write("memory/private/projects/app/note.md", "Other text.")
        r = self.mem("scope", "~/memory/shared/projects/app/note.md", "private", cwd=self.home)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(target.read_text(), "Other text.")
        self.assertEqual((self.count("shared"), self.count("private")), (1, 1))
        self.assertIn("note.md", (self.home / "memory/shared/projects/app/MEMORY.md").read_text())

    def test_scope_error_in_a_work_folder_names_no_private_path(self):
        self.project_notes()
        self.write("memory/private/projects/app/note.md", "Other text.")
        r = self.mem("scope", "~/memory/shared/projects/app/note.md", "private")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertNotIn("memory/private", r.stdout + r.stderr)

    def test_scope_command_refuses_a_note_outside_memory(self):
        note = self.memory("note.md", "Fact.")
        r = self.mem("scope", str(note), "private")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("error: ", r.stderr)
        self.assertIn("\nfix: ", r.stderr)
        self.assertTrue(note.is_file())

    def test_work_session_cannot_change_a_private_note(self):
        note = self.write("memory/private/projects/app/note.md", "Private fact.")
        claude = self.memory("claude.md", "Private fact.", "journal")
        dead = self.write("memory/shared/projects/dead/dead.md", "Fact.")
        self.folder_list(FOLDERS + "exclude ~/memory/shared/projects/dead\n")
        (self.cwd / "link.md").symlink_to(note)
        missing = self.mem("scope", "~/memory/private/projects/app/gone.md", "shared")
        self.assertEqual((missing.returncode, missing.stdout), (1, ""), missing.stderr)
        self.assertIn("error: no such note\n", missing.stderr)
        forms = {
            "tilde": "~/memory/private/projects/app/note.md",
            "absolute": str(note),
            "relative": os.path.relpath(note.resolve(), self.cwd.resolve()),
            "link": "link.md",
            "old shared path": "~/memory/shared/projects/app/note.md",
            "claude folder": str(claude),
            "excluded": str(dead),
        }
        for form, path in forms.items():
            for side in ("shared", "private"):
                with self.subTest(form=form, side=side):
                    r = self.mem("scope", path, side)
                    self.assertEqual((r.returncode, r.stdout, r.stderr), (1, "", missing.stderr))
        self.assertEqual((self.count("private"), self.count("shared")), (1, 0))

    def test_work_session_cannot_use_a_private_link_to_a_shared_note(self):
        self.project_notes()
        note = self.home / "memory/shared/projects/app/note.md"
        self.link("memory/private/projects/secret/note.md", note)
        missing = self.mem("scope", "~/memory/private/projects/secret/gone.md", "private")
        r = self.mem("scope", "~/memory/private/projects/secret/note.md", "private")
        self.assertEqual((r.returncode, r.stdout, r.stderr), (1, "", missing.stderr))
        self.assertTrue(note.is_file())
        self.link("Developer/app/link.md", note)
        r = self.mem("scope", "link.md", "private")
        self.assertEqual((r.returncode, r.stdout), (0, "moved to private\n"), r.stderr)

    def test_work_session_cannot_reach_a_note_through_a_private_folder_link(self):
        self.project_notes()
        self.link("memory/private/projects/secret", self.home / "memory/shared/projects/app")
        missing = self.mem("scope", "~/memory/private/projects/secret/gone.md", "private")
        forms = (
            "~/memory/private/projects/secret/note.md",
            os.path.relpath(
                self.home.resolve() / "memory/private/projects/secret/note.md", self.cwd.resolve()
            ),
        )
        for path in forms:
            with self.subTest(path=path):
                r = self.mem("scope", path, "private")
                self.assertEqual((r.returncode, r.stdout, r.stderr), (1, "", missing.stderr))
        self.assertEqual(
            (
                self.count("shared/projects/app"),
                (self.home / "memory/shared/projects/app/note.md").is_file(),
            ),
            (1, True),
        )


def lost(names, index="~/memory/shared/projects/app/MEMORY.md"):
    return f"{index}: removed a line that also linked {names}. Add a line for each of them again\n"


class IndexLineTest(MemCase):
    """One line of an index can link several notes."""

    def scope(self, text, note="oak.md", source="shared", side="private"):
        shutil.rmtree(self.home / "memory/shared", ignore_errors=True)
        shutil.rmtree(self.home / "memory/private/projects", ignore_errors=True)
        for name in ("oak.md", "elm.md", "fir.md", "top.md", note):
            self.write(f"memory/{source}/projects/app/{name}", "x\n")
        index = self.home / f"memory/{source}/projects/app/MEMORY.md"
        index.write_bytes(text)
        r = self.mem("scope", f"~/memory/{source}/projects/app/{note}", side, cwd=self.home)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return index.read_bytes(), r.stdout

    def test_a_line_keeps_the_other_notes(self):
        oak, elm, fir = b"[oak](oak.md) needs `sun`", b"[elm](elm.md) dry", b"[fir](fir.md) tall"
        line = b"- Trees: " + b"; ".join((oak, elm, fir)) + b"\n"
        for name, text, note, expected in (
            ("first", line, "oak.md", b"- " + elm + b"; " + fir + b"\n"),
            ("middle", line, "elm.md", b"- " + oak + b"; " + fir + b"\n"),
            ("last", line, "fir.md", b"- " + oak + b"; " + elm + b"\n"),
            (
                "twice",
                b"  * [elm](elm.md); [oak](./oak.md#top) sun; [more](oak.md) shade\n",
                "oak.md",
                b"  * [elm](elm.md)\n",
            ),
            (
                "crlf",
                b"1. [oak](oak.md) sun; [elm](elm.md)\r\nkeep\r\n",
                "oak.md",
                b"1. [elm](elm.md)\r\nkeep\r\n",
            ),
            ("no newline", b"+ [oak](oak.md) sun; [elm](elm.md)", "oak.md", b"+ [elm](elm.md)"),
            (
                "not utf-8",
                b"- [oak](oak.md) sun\xff; [elm](elm.md) \xfe\n",
                "oak.md",
                b"- [elm](elm.md) \xfe\n",
            ),
            (
                "longer word",
                b"- [oak](oak.md) sun; [elm](elm.md) oak-like\n",
                "oak.md",
                b"- [elm](elm.md) oak-like\n",
            ),
            (
                "title",
                b"- [oak](oak.md 'Oak') sun; [elm](elm.md \"Elm (old)\") dry\n",
                "oak.md",
                b'- [elm](elm.md "Elm (old)") dry\n',
            ),
        ):
            with self.subTest(name):
                self.assertEqual(self.scope(text, note), (expected, "moved to private\n"))

    def test_a_line_keeps_the_other_notes_on_the_way_to_the_shared_side(self):
        out = self.scope(b"- [oak](oak.md) sun; [elm](elm.md)\n", source="private", side="shared")
        self.assertEqual(out, (b"- [elm](elm.md)\n", "moved to shared\n"))
        out = self.scope(b"- [oak](oak.md) sun, [elm](elm.md)\n", source="private", side="shared")
        self.assertEqual(
            out,
            (b"", "moved to shared\n" + lost("elm.md", "~/memory/private/projects/app/MEMORY.md")),
        )

    def test_an_unclear_line_is_removed_and_named(self):
        for name, text, names in (
            ("text segment", b"- [oak](oak.md) sun; and more; [elm](elm.md)\n", "elm.md"),
            (
                "two links",
                b"- [oak](oak.md) sun, [elm](./elm.md#a); [fir](fir.md)\n",
                "elm.md, fir.md",
            ),
            ("text before a link", b"- [oak](oak.md) sun; by the [elm](elm.md)\n", "elm.md"),
            ("backticks", b"- [oak](oak.md) `sun; shade`; [elm](elm.md)\n", "elm.md"),
            (
                "external link first",
                b"- [oak](oak.md) sun; [site](https://x.net/a.md) sun [elm](elm.md)\n",
                "elm.md",
            ),
            ("title", b'- [oak](oak.md) sun, [elm](elm.md "Elm")\n', "elm.md"),
            ("title of the note", b'- [elm](elm.md) by [oak](oak.md "sun")\n', "elm.md"),
            ("space after", b"- [oak](oak.md) sun, [elm](elm.md )\n", "elm.md"),
            ("space before", b"- [oak](oak.md) sun, [elm]( elm.md)\n", "elm.md"),
            ("angle brackets", b"- [oak](oak.md) sun, [elm](<elm.md>)\n", "elm.md"),
            ("missing file", b"- [oak](oak.md) sun; [yew](yew.md)\n", "yew.md"),
            ("home path", b"- [oak](oak.md) sun; [elm](~/elm.md)\n", "~/elm.md"),
            ("other case", b"- [oak](oak.md) sun; [elm](Elm.md)\n", "Elm.md"),
            ("named", b"- [oak](oak.md) sun; [elm](elm.md) near the Oak\n", "elm.md"),
        ):
            with self.subTest(name):
                self.assertEqual(
                    self.scope(b"keep\n" + text), (b"keep\n", "moved to private\n" + lost(names))
                )

    def test_each_form_of_the_link_takes_the_note_out(self):
        for target in (b"oak.md ", b" oak.md", b"<oak.md>", b"<./oak.md#top>", b"<oak.md> 'Oak'"):
            with self.subTest(target):
                out = self.scope(
                    b"- [o](" + target + b") sun\n- [o](" + target + b") sun; [elm](<elm.md>) dry\n"
                )
                self.assertEqual(out, (b"- [elm](<elm.md>) dry\n", "moved to private\n"))

    def test_an_encoded_link_takes_its_line(self):
        out = self.scope(
            b"- [o](old%20oak.md) sun\n- [o](old%20oak.md) sun; [elm](elm.md)\n", "old oak.md"
        )
        self.assertEqual(out, (b"", "moved to private\n" + lost("elm.md")))

    def test_a_line_goes_when_the_note_is_the_second_link_of_a_part(self):
        out = self.scope(b"- [oak](oak.md) sun; [elm](elm.md), [fir](fir.md) tall\n", "fir.md")
        self.assertEqual(out, (b"", "moved to private\n" + lost("oak.md, elm.md")))

    def test_a_line_without_another_note_is_removed_without_a_message(self):
        out = self.scope(b"- [oak](oak.md) sun, see [site](https://x.net/a.md)\n")
        self.assertEqual(out, (b"", "moved to private\n"))

    def test_a_note_that_another_line_links_is_not_named(self):
        out = self.scope(b"- [oak](oak.md) sun, [elm](elm.md), [fir](fir.md)\n- [elm](elm.md)\n")
        self.assertEqual(out, (b"- [elm](elm.md)\n", "moved to private\n" + lost("fir.md")))

    def test_the_index_in_the_folder_above_keeps_the_other_notes(self):
        out = self.scope(b"- [top](top.md); [n](sub/oak.md) sun\n", "sub/oak.md")
        self.assertEqual(out, (b"- [top](top.md)\n", "moved to private\n"))
        out = self.scope(b"- [top](top.md) [n](sub/oak.md) sun\n", "sub/oak.md")
        self.assertEqual(out, (b"", "moved to private\n" + lost("top.md")))

    def test_the_lost_line_is_named_when_the_note_then_fails_to_move(self):
        self.write("memory/shared/projects/app/oak.md", "x\n")
        self.write("memory/shared/projects/app/MEMORY.md", "- [oak](oak.md) sun, [elm](elm.md)\n")
        target = self.home / "memory/private/projects/app"
        target.mkdir(parents=True)
        target.chmod(0o500)
        self.addCleanup(target.chmod, 0o700)
        r = self.mem("scope", "~/memory/shared/projects/app/oak.md", "private", cwd=self.home)
        self.assertEqual((r.returncode, r.stdout), (2, lost("elm.md")), r.stderr)


def telling(numbers, index="MEMORY.md"):
    word, it = ("lines", "them") if "," in numbers else ("line", "it")
    return (
        f"~/memory/shared/projects/app/{index}: {word} {numbers} can still tell about a note "
        f"that went to the private side. Correct {it}\n"
    )


class TellingLineTest(MemCase):
    """scope names the index lines that can still tell about the note that went."""

    PROJECT = "memory/shared/projects/app"

    def scope(self, text, note="oak.md", body="x\n", code=0, side="private"):
        shutil.rmtree(self.home / "memory/shared", ignore_errors=True)
        shutil.rmtree(self.home / "memory/private/projects", ignore_errors=True)
        self.write(f"{self.PROJECT}/elm.md", "x\n")
        self.write(f"{self.PROJECT}/{note}", body)
        index = self.write(f"{self.PROJECT}/MEMORY.md", text)
        r = self.mem("scope", f"~/{self.PROJECT}/{note}", side, cwd=self.home)
        self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        return index.read_text(), r.stdout

    def test_each_form_of_the_file_name_is_found(self):
        for note, line in (
            ("oak.md", "- [[oak]] is tall"),
            ("oak.md", "- `oak.md` is tall"),
            ("oak.md", "- [o](/srv/oak.md) tall"),
            ("oak.md", "- [o](~/oak.md) tall"),
            ("oak.md", "- [o](../oak.md) tall"),
            ("oak.md", "- [o](oak.md?x) tall"),
            ("oak.md", "- the OAK is tall"),
            ("oak.md", "- [o](o%61k.md?x) tall"),
            ("my_oak.md", "- see my\\_oak"),
            ("Zu\u0308ri.md", "- see Z\u00fcri"),
        ):
            with self.subTest(line=line):
                text = f"- cloak, oak-like and my_oaks\n{line}\n"
                self.assertEqual(
                    self.scope(text, note), (text, "moved to private\n" + telling("2"))
                )

    def test_the_name_in_the_frontmatter_is_found(self):
        text = "- the Tall Tree\n- a tree\n"
        out = self.scope(text, body="---\nname: tall tree\n---\nx\n")
        self.assertEqual(out, (text, "moved to private\n" + telling("1")))

    def test_the_indented_lines_below_a_taken_link_are_named(self):
        out = self.scope(
            "- [oak](oak.md) sun\n  more of it\n\n    deeper\n"
            "  - [elm](elm.md) dry\n- next\n  under next\n"
        )
        self.assertEqual(
            out,
            (
                "  more of it\n\n    deeper\n  - [elm](elm.md) dry\n- next\n  under next\n",
                "moved to private\n" + telling("1, 3, 4"),
            ),
        )
        out = self.scope("- [oak](oak.md) a; [elm](elm.md) b\n\tdetail\n")
        self.assertEqual(
            out, ("- [elm](elm.md) b\n\tdetail\n", "moved to private\n" + telling("2"))
        )
        out = self.scope("  - [oak](oak.md)\n  level\n    below level\n")
        self.assertEqual(out, ("  level\n    below level\n", "moved to private\n"))

    @unittest.skipIf(os.geteuid() == 0, "root reads each file")
    def test_an_index_that_cannot_be_read_does_not_stop_the_command(self):
        closed = self.write(f"{self.PROJECT}/other/MEMORY.md", "- [[oak]]\n")
        closed.chmod(0)
        self.addCleanup(closed.chmod, 0o600)
        self.write(f"{self.PROJECT}/oak.md", "x\n")
        self.write(f"{self.PROJECT}/MEMORY.md", "- [[oak]]\n")
        r = self.mem("scope", f"~/{self.PROJECT}/oak.md", "private", cwd=self.home)
        self.assertEqual((r.returncode, r.stdout), (0, "moved to private\n" + telling("1")))

    def test_an_indented_line_that_lost_a_part_is_named(self):
        out = self.scope("- [oak](oak.md) sun\n  - [oak](oak.md) a; [elm](elm.md) b\n")
        self.assertEqual(out, ("  - [elm](elm.md) b\n", "moved to private\n" + telling("1")))

    def test_each_index_of_the_project_is_named(self):
        self.write(f"{self.PROJECT}/other/MEMORY.md", "keep\n- [[oak]]\n")
        index = self.home / self.PROJECT / "other/MEMORY.md"
        self.write(f"{self.PROJECT}/oak.md", "x\n")
        self.write(f"{self.PROJECT}/MEMORY.md", "- [[oak]]\n")
        (self.home / "memory/.git").mkdir()
        r = self.mem("scope", f"~/{self.PROJECT}/oak.md", "private", cwd=self.home)
        self.assertEqual(index.read_text(), "keep\n- [[oak]]\n")
        self.assertEqual(
            r.stdout,
            "moved to private\n"
            "if a sync pushed the note, it stays in the git history of the remote\n"
            + telling("1")
            + telling("2", "other/MEMORY.md"),
        )

    def test_a_folder_that_sees_private_notes_changes_a_private_index(self):
        text = "- [oak](oak.md), [elm](elm.md) hush\nmum\n"
        for listed in (self.PROJECT, f"{self.PROJECT}/MEMORY.md"):
            with self.subTest(listed):
                shutil.rmtree(self.home / "memory/private/projects", ignore_errors=True)
                self.folder_list(f"{FOLDERS}private ~/{listed}\n")
                self.write(f"{self.PROJECT}/oak.md", "x\n")
                index = self.write(f"{self.PROJECT}/MEMORY.md", text)
                r = self.mem("scope", f"~/{self.PROJECT}/oak.md", "private", cwd=self.home)
                self.assertEqual(
                    (r.returncode, r.stdout), (0, "moved to private\n" + lost("elm.md")), r.stderr
                )
                self.assertEqual(index.read_text(), "mum\n")

    def test_no_folder_changes_a_link_to_a_private_index(self):
        text = "- [oak](oak.md) hush\nmum\n"
        self.folder_list(f"{FOLDERS}private ~/journal\nprivate ~/{self.PROJECT}/oak.md\n")
        self.write(f"{self.PROJECT}/oak.md", "x\n")
        index = self.home / self.PROJECT / "MEMORY.md"
        index.symlink_to(self.write("journal/index.md", text))
        r = self.mem("scope", f"~/{self.PROJECT}/oak.md", "private", cwd=self.home)
        self.assertEqual((r.returncode, r.stdout), (0, "moved to private\n"), r.stderr)
        self.assertEqual((index.read_text(), index.is_symlink()), (text, True))

    def test_no_message_depends_on_a_private_file_that_a_line_links(self):
        self.folder_list(f"{FOLDERS}private ~/{self.PROJECT}/sub\n")
        self.write(f"{self.PROJECT}/sub/elm.md", "x\n")
        self.write(f"{self.PROJECT}/oak.md", "x\n")
        index = self.write(f"{self.PROJECT}/MEMORY.md", "- [o](oak.md); [e](sub/elm.md)\n")
        r = self.mem("scope", f"~/{self.PROJECT}/oak.md", "private")
        self.assertEqual(
            (r.stdout, index.read_text()), ("moved to private\n" + lost("sub/elm.md"), "")
        )

    def test_check_does_not_depend_on_an_index_that_is_not_shared(self):
        self.write(f"{self.PROJECT}/oak.md", "x\n")
        for word in ("private", "exclude"):
            self.folder_list(f"{FOLDERS}{word} ~/{self.PROJECT}/MEMORY.md\n")
            for text in ("mum\n", "- [oak](oak.md)\n"):
                with self.subTest(word, text=text):
                    self.write(f"{self.PROJECT}/MEMORY.md", text)
                    self.assertIn("oak.md: not in MEMORY.md\n", self.mem("check").stdout)

    def test_an_index_that_links_a_shared_file_is_named(self):
        self.write(f"{self.PROJECT}/oak.md", "x\n")
        self.write(f"{self.PROJECT}/list.md", "- [[oak]]\n")
        (self.home / self.PROJECT / "MEMORY.md").symlink_to("list.md")
        r = self.mem("scope", f"~/{self.PROJECT}/oak.md", "private", cwd=self.home)
        self.assertEqual((r.returncode, r.stdout), (0, "moved to private\n" + telling("1")))

    def test_an_index_that_is_not_shared_is_not_named(self):
        for word in ("private", "exclude"):
            with self.subTest(word):
                shutil.rmtree(self.home / "memory/private/projects", ignore_errors=True)
                self.folder_list(FOLDERS + f"{word} ~/{self.PROJECT}/sub\n")
                self.write(f"{self.PROJECT}/sub/MEMORY.md", "- the tall tree\n- [[oak]]\n")
                self.write(f"{self.PROJECT}/oak.md", "---\nname: tall tree\n---\nx\n")
                self.write(f"{self.PROJECT}/MEMORY.md", "- [[oak]]\n")
                r = self.mem("scope", f"~/{self.PROJECT}/oak.md", "private")
                self.assertEqual(
                    (r.returncode, r.stdout), (0, "moved to private\n" + telling("1")), r.stderr
                )

    def test_an_index_that_is_not_shared_is_not_changed_or_named(self):
        text = "- [oak](oak.md), [elm](elm.md) hush\nmum\n"
        index = self.home / self.PROJECT / "MEMORY.md"
        for line in (
            f"private ~/{self.PROJECT}/MEMORY.md",
            f"exclude ~/{self.PROJECT}/MEMORY.md",
            "",
        ):
            with self.subTest(line):
                shutil.rmtree(self.home / "memory/private/projects", ignore_errors=True)
                self.write(f"{self.PROJECT}/oak.md", "x\n")
                if line:
                    self.write(f"{self.PROJECT}/MEMORY.md", text)
                else:
                    index.unlink()
                    index.symlink_to(self.write("journal/index.md", text))
                self.folder_list(f"{FOLDERS}private ~/journal\n{line}\n")
                r = self.mem("scope", f"~/{self.PROJECT}/oak.md", "private")
                self.assertEqual((r.returncode, r.stdout), (0, "moved to private\n"), r.stderr)
                self.assertEqual((index.read_text(), index.is_symlink()), (text, not line))

    def test_nothing_is_named_when_no_note_went_to_the_private_side(self):
        text = "- [[oak]]\n"
        out = self.scope(text, side="shared")
        self.assertEqual(out, (text, "already shared\n"))
        target = self.home / "memory/private/projects/app"
        target.mkdir(parents=True)
        target.chmod(0o500)
        self.addCleanup(target.chmod, 0o700)
        self.write(f"{self.PROJECT}/oak.md", "x\n")
        self.write(f"{self.PROJECT}/MEMORY.md", text)
        r = self.mem("scope", f"~/{self.PROJECT}/oak.md", "private", cwd=self.home)
        self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
        self.write("memory/private/projects/b/oak.md", "x\n")
        self.write("memory/private/projects/b/MEMORY.md", text)
        r = self.mem("scope", "~/memory/private/projects/b/oak.md", "shared", cwd=self.home)
        self.assertEqual(r.stdout, "moved to shared\n")


class CheckScopeTest(MemCase):
    def test_check_leaves_private_notes_out_of_a_work_folder(self):
        self.write("memory/private/projects/journal/secret.md", "Start `~/gone.sh`.")
        self.memory("claude.md", "Start `~/gone.sh`.", "journal")
        r = self.mem("check")
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
        r = self.mem("check", cwd=self.home / "journal")
        self.assertIn(
            "~/memory/private/projects/journal/secret.md: missing path ~/gone.sh\n", r.stdout
        )
        self.assertIn("claude.md: missing path ~/gone.sh\n", r.stdout)
        r = self.mem("check", cwd=self.home / ".t3/scratch/x")
        self.assertIn(
            "~/memory/private/projects/journal/secret.md [private]: missing path ~/gone.sh\n",
            r.stdout,
        )

    def test_check_names_no_private_path_in_a_work_folder(self):
        self.folder_list(FOLDERS + "private ~/thoughts/global/hidden\n")
        named = [
            "~/journal/gone.md",
            "~/memory/private/projects/x/gone.md",
            f"~/.claude/projects/{self.project('journal')}/memory/gone.md",
        ]
        self.write("memory/shared/projects/app/note.md", " ".join([*named, "~/Developer/gone.md"]))
        self.write("memory/shared/projects/app/MEMORY.md", "- [Note](note.md)\n")
        self.write(
            "thoughts/global/hidden/page-map.md",
            "| T | https://x.net/wiki/spaces/A/pages/33 | 2026-05-01 | none |\n",
        )
        r = self.mem("check")
        self.assertEqual(
            (r.returncode, r.stdout),
            (0, "~/memory/shared/projects/app/note.md: missing path ~/Developer/gone.md\n"),
            r.stderr,
        )

    def test_check_leaves_out_a_missing_private_root_in_a_work_folder(self):
        self.folder_list(FOLDERS + "private ~/Developer/hidden\n")
        self.write(
            "memory/shared/projects/app/note.md", "`~/Developer/hidden` and `~/Developer/gone.md`."
        )
        self.write("memory/shared/projects/app/MEMORY.md", "- [Note](note.md)\n")
        r = self.mem("check")
        self.assertEqual(
            (r.returncode, r.stdout),
            (0, "~/memory/shared/projects/app/note.md: missing path ~/Developer/gone.md\n"),
            r.stderr,
        )

    def test_check_names_no_private_link_in_a_work_folder(self):
        note = self.write(
            "memory/shared/projects/app/note.md",
            "Start `~/journal/link.md` and `~/Developer/gone.md`.",
        )
        self.write("memory/shared/projects/app/MEMORY.md", "- [Note](note.md)\n")
        self.link("memory/private/projects/secret/note.md", note)
        self.link("journal/link.md", self.home / "Developer/gone.md")
        shown = "~/memory/shared/projects/app/note.md: missing path "
        r = self.mem("check")
        self.assertEqual((r.returncode, r.stdout), (0, f"{shown}~/Developer/gone.md\n"), r.stderr)
        r = self.mem("check", cwd=self.home / "journal")
        self.assertEqual(
            (r.returncode, r.stdout),
            (0, f"{shown}~/Developer/gone.md\n{shown}~/journal/link.md\n"),
            r.stderr,
        )

    def test_check_names_no_path_through_a_private_link_in_a_work_folder(self):
        private = f"~/.claude/projects/{self.project('journal')}"
        named = [
            f"{private}/memory/gone.md",
            "~/journal/link/gone.md",
            "~/memory/private/projects/secret/gone.md",
        ]
        self.link(private[2:], self.home / f".claude/projects/{self.project('Developer/app')}")
        self.memory("MEMORY.md", "")
        self.link("journal/link", self.home / "Developer/app")
        self.link("memory/private/projects/secret", self.home / "memory/shared/projects/app")
        self.write("memory/shared/projects/app/note.md", " ".join([*named, "~/Developer/gone.md"]))
        self.write("memory/shared/projects/app/MEMORY.md", "- [Note](note.md)\n")
        shown = "~/memory/shared/projects/app/note.md: missing path "
        r = self.mem("check")
        self.assertEqual((r.returncode, r.stdout), (0, f"{shown}~/Developer/gone.md\n"), r.stderr)
        r = self.mem("check", cwd=self.home / "journal")
        self.assertEqual(
            (r.returncode, sorted(r.stdout.splitlines())),
            (0, sorted(shown + path for path in [*named, "~/Developer/gone.md"])),
            r.stderr,
        )

    def test_check_finds_a_nested_note_in_each_index_of_its_project(self):
        for name in ("top", "own", "lost"):
            self.write(f"memory/shared/projects/app/sub/{name}.md", "Fact.")
        self.write(
            "memory/shared/projects/app/MEMORY.md", "- [Top](sub/top.md)\n- [Lost](lost.md)\n"
        )
        self.write("memory/shared/projects/app/sub/MEMORY.md", "- [Own](own.md)\n")
        r = self.mem("check")
        self.assertEqual(
            (r.returncode, r.stdout),
            (0, "~/memory/shared/projects/app/sub/lost.md: not in MEMORY.md\n"),
            r.stderr,
        )


if __name__ == "__main__":
    unittest.main()
