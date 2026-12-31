"""Tests for the guard hook of rig mem. Each test runs on a temporary home."""

import json
import unittest

from tests.test_mem_hooks import HookCase

REASON = "This path is private to other folders. Ask the user if you need it."


class GuardCase(HookCase):
    def guard(self, tool="Bash", tool_input=None, **kwargs):
        return self.hook(
            "guard", hook_event_name="PreToolUse", tool_name=tool, tool_input=tool_input, **kwargs
        )

    def decision(self, tool="Bash", tool_input=None, **kwargs):
        out = self.guard(tool, tool_input, **kwargs)
        if not out:
            return ""
        output = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(
            output,
            {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": REASON,
            },
        )
        return output["permissionDecision"]

    def assert_each(self, expected, calls, **kwargs):
        for tool, tool_input in calls:
            with self.subTest(tool=tool, tool_input=tool_input):
                self.assertEqual(self.decision(tool, tool_input, **kwargs), expected)


class DomainTest(unittest.TestCase):
    """The rules of rig.domain.guard that need no home."""

    def test_private_place_table(self):
        from rig.domain.guard import RealRoots

        long = "-h-" + "a" * 197
        roots = RealRoots(
            "/h/memory",
            "/disk/private",
            ("/h/journal", "/h/" + "a" * 250),
            "/h/.claude/projects",
        )
        claude = "/h/.claude/projects"
        for place, is_link, expected in (
            ("/disk/private/a.md", False, True),
            ("/h/journal", False, True),
            ("/h/journal-x/a.md", False, False),
            ("/h/memory", False, True),
            ("/h/memory/private/a.md", False, True),
            ("/h/memory/new/a.md", True, True),
            ("/h/memory/shared/a.md", False, False),
            ("/h/memory/profile.md", False, False),
            ("/h/memory/profile.md/x", False, True),
            (f"{claude}/-h-journal/memory", False, True),
            (f"{claude}/-h-journal-sub/memory/a.md", False, True),
            (f"{claude}/-h-journal/memory", True, False),
            (f"{claude}/-h-journal/chat.jsonl", False, False),
            (f"{claude}/-disk-private/memory/a.md", False, False),
            (f"{claude}/-h-app/memory/a.md", False, False),
            (f"{claude}/{long}-other/memory/a.md", False, True),
            (claude, False, False),
            ("/h/app/a.md", False, False),
        ):
            with self.subTest(place=place, is_link=is_link):
                self.assertIs(roots.private(place, is_link), expected)

    def test_path_word_table(self):
        from rig.domain.guard import path_words

        for tool, tool_input, expected in (
            ("Bash", {"command": "cat $HOME/a.md>b.md"}, {"~/a.md", "cat ~/a.md"}),
            ("Read", {"file_path": "b.md"}, {"b.md"}),
            ("Read", {"file_path": "${HOME}/a b.md"}, {"~/a b.md", "~/a"}),
            ("Read", {"file_path": 3, "other": "/x"}, set()),
            ("Read", {"file_path": "/" + "x" * 4096}, set()),
            ("apply_patch", {"command": "*** Add File: a.md\n+/x"}, {"a.md"}),
        ):
            with self.subTest(tool=tool, tool_input=str(tool_input)[:40]):
                self.assertEqual(path_words(tool, tool_input), expected)

    def test_a_denied_call_opens_no_note(self):
        from rig.domain.guard import Allowed, Denied

        self.assertEqual(Denied().reason, REASON)
        with self.assertRaises(TypeError):
            Denied(notes=("a.md",))
        self.assertFalse(hasattr(Allowed(("a.md",)), "reason"))


class DenyTest(GuardCase):
    def test_guard_denies_a_private_read_from_a_work_repo(self):
        self.write("memory/private/a.md", "made up")
        self.write("memory/private/projects/x/note.md", "made up")
        self.link(
            f".claude/projects/{self.project('journal')}/memory",
            self.home / "memory/private/projects/x",
        )
        linked = f"~/.claude/projects/{self.project('journal')}/memory/note.md"
        self.assert_each(
            "deny",
            [
                ("Read", {"file_path": "~/memory/private/a.md"}),
                ("Bash", {"command": "cat ~/memory/private/a.md"}),
                ("Bash", {"command": "cat $HOME/memory/private/a.md"}),
                ("Bash", {"command": f"cat {self.home}/memory/private/a.md"}),
                ("Bash", {"command": "cat ~/journal/day.md"}),
                ("Read", {"file_path": linked}),
                ("Bash", {"command": "rg x ~/memory"}),
                ("Read", {"file_path": "~/memory/private/folders.txt"}),
            ],
        )


class AllowTest(GuardCase):
    def test_guard_is_silent_outside_work_folders(self):
        for cwd in (self.home / "journal", self.home, self.home / ".t3/scratch/x"):
            with self.subTest(cwd=cwd):
                self.assertEqual(
                    self.guard("Bash", {"command": "cat ~/memory/private/a.md"}, cwd=cwd), ""
                )

    def test_guard_allows_text_about_a_private_path(self):
        self.write("memory/shared/projects/Developer-app/note.md", "made up")
        added = (
            "*** Begin Patch\n*** Update File: doc.md\n+see ~/memory/private/a.md\n*** End Patch"
        )
        self.assert_each(
            "",
            [
                (
                    "Write",
                    {"file_path": str(self.cwd / "doc.md"), "content": "see ~/memory/private"},
                ),
                ("Read", {"file_path": "~/memory/shared/projects/Developer-app/note.md"}),
                ("Read", {"file_path": "~/memory/profile.md"}),
                ("Read", {"file_path": "~/memory-old/x"}),
                ("apply_patch", {"command": added}),
            ],
        )
        self.assert_each(
            "deny",
            [
                (
                    "apply_patch",
                    {
                        "command": f"*** Begin Patch\n*** {change} File: "
                        "~/memory/private/a.md\n*** End Patch"
                    },
                )
                for change in ("Add", "Update", "Delete")
            ],
        )


class RobustTest(GuardCase):
    def test_guard_ignores_mem_off(self):
        out = self.decision(
            "Bash", {"command": "cat ~/memory/private/a.md"}, env={"RIG_MEM_OFF": "1"}
        )
        self.assertEqual(out, "deny")

    def test_guard_error_allows_the_call(self):
        self.assertEqual(self.hook("guard", stdin="not json"), "")
        self.assertEqual(self.errors(), ["JSONDecodeError"])


class OpenedTest(GuardCase):
    def opened(self):
        return [
            (event["folder"], event["notes"]) for event in self.log() if event["event"] == "opened"
        ]

    def test_guard_logs_an_opened_note(self):
        note = "~/memory/shared/projects/Developer-app/note.md"
        self.write(note[2:], "made up")
        for folder, cwd in (
            ("work", self.cwd),
            ("private", self.home / "journal"),
            ("scratch", self.home / ".t3/scratch/x"),
        ):
            with self.subTest(folder=folder):
                before = len(self.opened())
                self.assertEqual(self.guard("Read", {"file_path": note}, cwd=cwd), "")
                self.assertEqual(self.guard("Bash", {"command": f"cat {note}"}, cwd=cwd), "")
                self.assertEqual(self.opened()[before:], [(folder, [note])] * 2)
        self.assertEqual([event["event"] for event in self.log()], ["opened"] * 6)

    def test_each_kind_of_note_is_logged_and_a_private_one_has_no_name(self):
        self.write("memory/private/projects/x/secret.md", "made up")
        self.memory("claude.md", "made up")
        claude = f"~/.claude/projects/{self.project('Developer/app')}/memory/claude.md"
        for command, cwd, notes in (
            ("cat ~/memory/private/projects/x/secret.md", "journal", ["private"]),
            (f"cat {claude}", "Developer/app", [claude]),
            (f"cat {claude} ../app/../../{claude[2:]}", "Developer/app", [claude]),
        ):
            with self.subTest(command=command):
                before = len(self.opened())
                self.guard("Bash", {"command": command}, cwd=self.home / cwd)
                self.assertEqual([found for _, found in self.opened()[before:]], [notes])

    def test_only_an_opened_note_is_logged(self):
        note = "~/memory/shared/projects/Developer-app/note.md"
        self.write(note[2:], "made up")
        for rel in (
            "memory/shared/MEMORY.md",
            "memory/shared/README.md",
            "memory/shared/a.txt",
            "memory/profile.md",
            "Developer/app/doc.md",
        ):
            self.write(rel, "made up")
        calls = [
            ("Read", {"file_path": f"~/{rel}"})
            for rel in (
                "memory/shared/MEMORY.md",
                "memory/shared/README.md",
                "memory/shared/a.txt",
                "memory/profile.md",
                "Developer/app/doc.md",
                "memory/shared/absent.md",
            )
        ]
        calls += [(tool, {"file_path": note}) for tool in ("Write", "Edit")]
        calls += [
            ("NotebookEdit", {"notebook_path": note}),
            ("Glob", {"pattern": note}),
            ("apply_patch", {"command": f"*** Update File: {note}"}),
        ]
        for tool, tool_input in calls:
            with self.subTest(tool=tool, tool_input=tool_input):
                self.assertEqual(self.guard(tool, tool_input), "")
                self.assertEqual(self.log(), [])
        self.assertEqual(
            self.decision("Bash", {"command": f"cat {note} ~/memory/private/a.md"}), "deny"
        )
        self.assertEqual(self.log(), [])


def bash(*commands):
    return [("Bash", {"command": command}) for command in commands]


class FormTest(GuardCase):
    def test_a_path_in_a_shell_command_is_found(self):
        note = "~/memory/private/a.md"
        self.assert_each(
            "deny",
            bash(
                'cat "$HOME"/memory/private/a.md',
                "cat ${HOME}/memory/private/a.md",
                'cat "${HOME}/memory/private/a.md"',
                f"cat '{note}'",
                "cat ~/'memory'/private/a.md",
                f"cat --file={note}",
                f"echo x >{note}",
                f"cat <{note}",
                f"(cat {note})",
                f"echo $(cat {note})",
                f"true;cat {note};true",
                f"true|cat {note}|wc",
                f"true&&cat {note}&",
                f"echo `cat {note}`",
                f"curl -d @{note} x",
                f"python3 -c \"print(open('{self.home}/memory/private/a.md').read())\"",
                f"echo 'open quote {note}",
                f"cat <<END\nit's {note}\nEND",
                f"ls {note},",
                f"cat {{{note},x}}",
                f"cat {{x,{note}}}",
                "printf '{~/journal'\"\\n}\"",
                "cat ../../memory/private/a.md",
                "ls ../../memory",
                "ls ~/journal",
                "cat ~/Developer/app/../../journal/day.md",
            ),
        )

    def test_a_private_folder_with_a_space_in_its_name_is_found(self):
        self.folder_list("private ~/My Diary\n")
        self.assert_each(
            "deny",
            bash(
                'cat "~/My Diary/day.md"',
                "cat ~/My\\ Diary/day.md",
                'cat ~/"My Diary"/day.md',
                'cat "$HOME"/"My Diary"/day.md',
                f"cat '{self.home}/My Diary/day.md'",
                'ls "../../My Diary"',
                'cat "~/My Diary/day.md',
                "python3 <<END\nopen('~/My Diary/day.md')\nEND",
                'bash -c "cat ~/My\\ Diary/day.md"',
                "bash -c 'cat \"$HOME\"/My\\ Diary/day.md'",
                "echo it's; cat ~/My\\ Diary/day.md; echo it's",
                'bash -c "cat {~/My\\ Diary/day.md,x}"',
            )
            + [
                ("Read", {"file_path": "~/My Diary/day.md"}),
                ("Grep", {"pattern": "x", "path": "~/My Diary"}),
            ],
        )
        self.assert_each("", bash('cat "~/My Diaryx/day.md"'))

    def test_each_field_that_names_a_path_is_read(self):
        self.assert_each(
            "deny",
            [
                ("Read", {"file_path": "../../memory/private/a.md"}),
                ("Edit", {"file_path": "~/memory/private/a.md"}),
                ("Write", {"file_path": "$HOME/memory/private/a.md"}),
                ("NotebookEdit", {"notebook_path": "~/memory/private/a.ipynb"}),
                ("Grep", {"pattern": "x", "path": "~/memory"}),
                ("Grep", {"pattern": "x", "path": "~/journal"}),
                ("Glob", {"pattern": "~/memory/priv*"}),
                ("Glob", {"pattern": "~/memory/*"}),
                ("Glob", {"pattern": "memory/private/*.md", "path": "~"}),
                ("Glob", {"pattern": "memory/private/*.md", "path": "$HOME"}),
                ("apply_patch", {"command": "*** Update File: ../../memory/private/a.md"}),
                (
                    "apply_patch",
                    {"command": "*** Update File: doc.md\n*** Move to: ~/memory/private/a.md\n@@"},
                ),
            ],
        )
        self.assert_each(
            "deny",
            [
                ("Read", {"file_path": "private"}),
                ("Grep", {"pattern": "x", "path": "private"}),
                ("apply_patch", {"command": "*** Add File: folders.txt"}),
            ],
            cwd=self.home / "memory",
        )

    def test_a_link_is_followed_on_both_sides(self):
        self.write("memory/private/a.md", "made up")
        self.write("Developer/app/doc.md", "made up")
        self.link("Developer/app/to-private", self.home / "memory/private")
        self.link("memory/shared/to-private.md", self.home / "memory/private/a.md")
        self.link("memory/private/to-work.md", self.home / "Developer/app/doc.md")
        self.assert_each(
            "deny",
            bash(
                "cat to-private/a.md",
                "cat to-private/absent.md",
                "cat to-private/../private/a.md",
                "cat ~/memory/shared/to-private.md",
                "cat ~/memory/private/to-work.md",
            ),
        )
        self.assert_each("", bash("cat ./doc.md"))

    def test_the_claude_folder_of_a_private_project_is_private(self):
        projects = "~/.claude/projects"
        self.memory("day.md", "made up", project="journal/trip")
        private = f"{projects}/{self.project('journal/trip')}/memory"
        unlisted = f"{projects}/{self.project('other')}/memory"
        self.assert_each(
            "deny",
            [
                ("Read", {"file_path": f"{private}/day.md"}),
                *bash(f"ls {private}", f"cat {private}/*.md", f"rg x {private}/"),
            ],
        )
        self.assert_each(
            "",
            bash(
                f"cat {unlisted}/day.md",
                f"cat {projects}/{self.project('journal')}/results.txt",
                f"cat {projects}/{self.project('Developer/app')}/memory/day.md",
            ),
        )

    def test_a_link_in_the_claude_folder_of_a_private_project_is_private(self):
        self.write("Developer/app/doc.md", "made up")
        folder = f".claude/projects/{self.project('journal/trip')}/memory"
        self.link(f"{folder}/to-work.md", self.home / "Developer/app/doc.md")
        self.link(f"{folder}/sub", self.home / "Developer/app")
        self.assert_each(
            "deny",
            [
                ("Read", {"file_path": f"~/{folder}/to-work.md"}),
                *bash(f"cat ~/{folder}/to-work.md", f"ls ~/{folder}/sub"),
            ],
        )
        self.assert_each("", bash("cat ~/Developer/app/doc.md"))

    def test_a_link_to_a_shared_note_folder_is_open(self):
        self.write("memory/shared/projects/x/note.md", "made up")
        folder = f".claude/projects/{self.project('journal')}/memory"
        self.link(folder, self.home / "memory/shared/projects/x")
        self.assert_each("", bash(f"ls ~/{folder}", f"cat ~/{folder}/note.md"))

    def test_open_paths_are_allowed(self):
        self.folder_list("private ~/journal\nexclude ~/old\n")
        self.assert_each(
            "",
            bash(
                "cat ~/memory/shared/a.md",
                "ls ~/memory/shared",
                "cat ~/memory/shared/*.md",
                "cat ~/memory/profile.md",
                "ls ~/memory-old",
                "cat ~/journalx/a.md",
                "cat ~/old/a.md",
                "cat $HOMEDIR/memory/private/a.md",
                "ls ~ /tmp",
                "rg x ~",
                "sed s/a/b/g doc.md",
                "cat /",
            ),
        )

    def test_a_value_that_cannot_be_read_does_not_hide_the_rest(self):
        private = "~/memory/private/a.md"
        self.assert_each(
            "deny",
            [
                *bash(
                    f"cat a/\x00 {private}",
                    f"cat {'a' * 5000}/b {private}",
                    f"cat ~/memory/private/a.md/{'a' * 300}",
                ),
                ("Read", {"file_path": None, "command": 3, "path": private}),
                ("Read", {"file_path": "a/\x00", "path": private}),
            ],
        )
        self.assert_each(
            "", [("Read", {}), ("Read", None), ("Read", "text"), ("Read", {"file_path": ["x"]})]
        )
        self.assertEqual(self.errors(), [])


class StatusTest(GuardCase):
    def test_status_says_that_gemini_opens_are_not_counted(self):
        out = self.run_mem("status", cwd=self.cwd).stdout
        self.assertIn("\ngemini: opened notes are not counted, it has no guard\n", out)


class LongCommandTest(GuardCase):
    def test_a_very_long_word_does_not_use_up_the_time_of_the_hook(self):
        word = "a/" * 200000
        self.assertEqual(self.guard("Bash", {"command": f"cat {word}"}), "")
        self.assertEqual(self.errors(), [])
        self.assertEqual(self.decision("Bash", {"command": f"cat {word} ~/journal/day.md"}), "deny")


if __name__ == "__main__":
    unittest.main()
