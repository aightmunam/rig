"""Tests for tools/mem_eval.py. Each test runs on a temporary home."""

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

from tests.test_mem import ROOT, MemCase

spec = importlib.util.spec_from_file_location("mem_eval", ROOT / "tools" / "mem_eval.py")
mem_eval = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mem_eval)


def row(need, *useful):
    return {"need": need, "useful": list(useful)}


def asked(key, prompt="A question?", time="2026-12-01T10:00:00.000Z", session="s"):
    return {"id": key, "prompt": prompt, "repo": "", "time": time, "session": session}


def listed(*paths):
    return [{"path": path, "name": "", "description": ""} for path in paths]


def file_hash(*paths):
    return hashlib.sha256(b"".join(path.read_bytes() for path in paths)).hexdigest()


def returned(key, *notes, newer=(), edited=()):
    return {
        "id": key,
        "notes": list(notes),
        "newer": [n for n in notes if n in newer],
        "edited": [n for n in notes if n in edited],
        "ranking": file_hash(*(ROOT / f"src/rig/{part}/recall.py" for part in ("domain", "mem"))),
    }


class ScoreTest(unittest.TestCase):
    def test_score_bars(self):
        quiet = [row(False), row(False), row(False), row(False)]
        rows = [row(True, True, True, False), *quiet, row(False, False)]
        self.assertEqual(mem_eval.score(rows), {"useful": 0.5, "quiet": 0.8, "pass": True})
        rows = [row(True, True, False, False), *quiet, row(False, False)]
        self.assertEqual(mem_eval.score(rows)["pass"], False)


class EvalCase(MemCase):
    def session(self, name, *lines, cwd="Developer/app", entrypoint="t3-code"):
        fields = {
            "entrypoint": entrypoint,
            "cwd": str(self.home / cwd),
            "timestamp": "2026-12-01T10:00:00.000Z",
        }
        sources = {"t3-code": "sdk", "cli": "typed", "sdk-cli": "sdk"}
        rows = []
        for line in lines:
            if isinstance(line, str):
                line = {"message": {"content": line}}
            rows.append({"type": "user", "promptSource": sources[entrypoint], **fields, **line})
        return self.write(
            f".claude/projects/{self.project(cwd)}/{name}.jsonl",
            "".join(json.dumps(row) + "\n" for row in rows),
        )

    def prompts(self, count=50, seed=1):
        return [row["prompt"] for row in mem_eval.sample(self.home, count, seed)]


class SampleTest(EvalCase):
    def test_sample_skips_private_and_automated_sessions(self):
        self.session("a", "Why did the reload stop my runs?")
        self.session("b", "Run the nightly review.", entrypoint="sdk-cli")
        self.session("c", "What did I write yesterday?", cwd="journal")
        self.assertEqual(self.prompts(), ["Why did the reload stop my runs?"])

    def test_sample_keeps_only_what_the_user_typed(self):
        result = [
            {"type": "tool_result", "content": "done"},
            {"type": "text", "text": "Tool output."},
        ]
        typed = [
            "Why did the reload stop my runs?",
            "Why did the reload stop my runs?",
            {"message": {"content": [{"type": "text", "text": "Which port does the relay use?"}]}},
            "/usr/local is full, what can go?",
            {"message": {"content": result}},
            {"isMeta": True, "message": {"content": "A meta line."}},
            {"isSidechain": True, "message": {"content": "A task for a subagent."}},
            {"promptSource": None, "message": {"content": "This session is being continued."}},
            {"promptSource": "system", "message": {"content": "A task ended."}},
            {"promptSource": "typed", "message": {"content": "Not from this app."}},
            "[T3 Code message] The other agent is done.",
            "/compact",
            "/review-pr 12",
        ]
        for number, line in enumerate(typed):
            self.session(f"a{number}", line)
        self.session(
            "b",
            "Show the failed runs.",
            {"promptSource": "queued", "message": {"content": "Then stop."}},
            {"promptSource": "sdk", "message": {"content": "Sent by a script."}},
            entrypoint="cli",
        )
        self.assertEqual(
            sorted(self.prompts()),
            [
                "/usr/local is full, what can go?",
                "Show the failed runs.",
                "Then stop.",
                "Which port does the relay use?",
                "Why did the reload stop my runs?",
            ],
        )

    def test_sample_is_stable_and_caps_the_prompts_of_a_session(self):
        cap = mem_eval.PER_SESSION
        for name in "abc":
            self.session(name, *[f"Question {number} of {name}." for number in range(cap + 3)])
        all_of_them = self.prompts(4 * cap)
        self.assertEqual(len(all_of_them), 3 * cap)
        self.assertEqual(self.prompts(4 * cap), all_of_them)
        self.assertEqual(self.prompts(3), all_of_them[:3])
        self.assertNotEqual(self.prompts(4 * cap, seed=2), all_of_them)

    def test_sample_skips_a_scratch_or_excluded_folder_below_a_shared_one(self):
        self.folder_list(
            "shared ~/Developer\nscratch ~/Developer/tmp\nexclude ~/Developer/client\n"
        )
        self.session("a", "From the shared folder?")
        self.session("b", "From the scratch folder?", cwd="Developer/tmp/x")
        self.session("c", "From the excluded folder?", cwd="Developer/client/x")
        self.assertEqual(self.prompts(), ["From the shared folder?"])


class CommandTest(EvalCase):
    def setUp(self):
        super().setUp()
        self.eval = self.home / "eval"
        for patch in (
            mock.patch.object(mem_eval, "EVAL", self.eval),
            mock.patch.dict(os.environ, {"RIG_MEM_HOME": str(self.home)}),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def run_eval(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = mem_eval.main(list(argv))
        return code, (err if code == 2 else out).getvalue()

    def first_line(self, *argv):
        code, output = self.run_eval(*argv)
        return code, output.partition("\n")[0]

    def read(self, name):
        path = self.eval / f"{name}.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def texts(self, name):
        return [row["prompt"] for row in self.read(name)]

    def plant(self, first, last):
        for number in range(first, last):
            self.session(f"s{number}", f"Question number {number}?")

    def test_the_two_sets_stay_apart_and_keep_their_rows(self):
        self.plant(0, 10)
        self.run_eval("sample", "tune", "4")
        self.run_eval("sample", "final", "4")
        tune, final = self.read("tune"), self.read("final")
        self.assertEqual((len(tune), len(final)), (4, 4))
        self.plant(10, 30)
        self.run_eval("sample", "final", "20")
        self.run_eval("sample", "tune", "6")
        self.assertEqual((self.read("tune")[:4], self.read("final")[:4]), (tune, final))
        self.assertEqual((len(self.read("tune")), len(self.read("final"))), (6, 20))
        self.assertEqual(set(self.texts("tune")) & set(self.texts("final")), set())

    def test_each_file_has_mode_600_from_its_creation(self):
        self.plant(0, 3)
        self.note("reload", "A dashboard reload kills the active runs.")
        self.addCleanup(os.umask, os.umask(0))
        for case, patches in {"no later chmod": ("chmod", "fchmod"), "at the end": ()}.items():
            with self.subTest(case), contextlib.ExitStack() as stack:
                for name in patches:
                    stack.enter_context(mock.patch.object(os, name))
                self.run_eval("sample", "tune", "2")
                self.label("tune")
                self.run_eval("run", "tune")
                (self.eval / "tune-labels.jsonl").unlink()
                modes = {path.name: path.stat().st_mode & 0o777 for path in self.eval.iterdir()}
                self.assertEqual(
                    modes, {"tune.jsonl": 0o600, "notes.jsonl": 0o600, "tune-run.jsonl": 0o600}
                )

    def test_sample_lists_the_shared_notes_for_the_labels(self):
        self.plant(0, 1)
        shared = self.write(
            "memory/shared/projects/Developer-app/reload.md", "---\ndescription: A reload.\n---\n"
        )
        self.write(
            "memory/private/projects/Developer-app/diary.md", "---\ndescription: A diary.\n---\n"
        )
        self.run_eval("sample", "tune", "1")
        self.assertEqual(
            self.read("notes"),
            [{"path": str(shared), "name": "reload", "description": "A reload."}],
        )

    def test_a_row_has_the_repo_of_its_folder_also_after_the_folder_is_gone(self):
        (self.home / "Developer/app/.git").mkdir()
        self.folder_list("shared ~/Developer\nshared ~/wt\n")
        self.session("a", "From the checkout?")
        self.session("b", "From a deleted worktree?", cwd="wt/app/gone")
        self.session("c", "From a folder with no repo?", cwd="wt/unknown/gone")
        self.run_eval("sample", "tune", "3")
        self.assertEqual(
            {row["prompt"]: row.get("repo") for row in self.read("tune")},
            {
                "From the checkout?": "Developer-app",
                "From a deleted worktree?": "Developer-app",
                "From a folder with no repo?": "",
            },
        )

    def note(self, name, description):
        return str(
            self.write(
                f"memory/shared/projects/Developer-app/{name}.md",
                f"---\ndescription: {description}\n---\n",
            )
        )

    def put(self, name, *rows):
        """Write a file of the evaluation. The rows of a run get the hash of the present labels."""
        self.eval.mkdir(exist_ok=True)
        labels = self.eval / f"{name.removesuffix('-run')}-labels.jsonl"
        if name.endswith("-run") and labels.exists():
            rows = [{"labels": file_hash(labels), **row} for row in rows]
        (self.eval / f"{name}.jsonl").write_text(
            "".join((row if isinstance(row, str) else json.dumps(row)) + "\n" for row in rows)
        )

    def label(self, name, *notes):
        self.put(
            f"{name}-labels", *[{"id": row["id"], "notes": list(notes)} for row in self.read(name)]
        )

    def test_run_writes_the_notes_of_the_prompt_hook_and_runs_final_one_time(self):
        reload = self.note("reload", "A dashboard reload kills the active runs.")
        self.put("notes", *listed(reload))
        self.put(
            "final",
            asked("p0", "Why did the dashboard reload kill my active runs?"),
            asked("p1", "Say hello in French."),
            *[asked(f"p{number}") for number in range(2, 50)],
        )
        self.put(
            "final-labels",
            *[
                {"id": f"p{number}", "notes": [] if number % 2 else [reload]}
                for number in range(50)
            ],
        )
        self.assertEqual(self.run_eval("run", "final")[0], 0)
        self.assertEqual(
            [(row["id"], row["notes"]) for row in self.read("final-run")][:2],
            [("p0", [reload]), ("p1", [])],
        )
        self.note("relay", "The relay port.")
        code, output = self.run_eval("run", "final")
        self.assertEqual(code, 2)
        self.assertIn("not for tuning", output)
        self.assertEqual(len(self.read("final-run")), 50)

    def scored(self, name, *prompts, newer=(), edited=(), asked_in=None):
        """Write the files of a set from one (label, returned notes) pair for each prompt.

        asked_in gives the session and the hour of a prompt by its number.
        The others are from a session of tune.
        """
        ids = [f"p{number}" for number in range(len(prompts))]
        self.put("notes", *listed("a.md", "b.md", "c.md"))
        self.put("tune", asked("t0"))
        places = [(asked_in or {}).get(number, ("s", 10)) for number in range(len(prompts))]
        self.put(
            name,
            *[
                asked(i, session=session, time=f"2026-12-01T{hour:02}:00:00.000Z")
                for i, (session, hour) in zip(ids, places)
            ],
        )
        self.put(
            f"{name}-labels",
            *[
                {"id": i, "notes": label}
                if label is not None
                else {"id": i, "notes": [], "skip": True}
                for i, (label, _) in zip(ids, prompts)
            ],
        )
        self.put(
            f"{name}-run",
            *[
                returned(i, *notes, newer=newer, edited=edited)
                for i, (_, notes) in zip(ids, prompts)
            ],
        )

    def test_score_tune_counts_a_note_that_the_label_names(self):
        self.scored("tune", (["a.md"], ["a.md", "b.md"]), ([], []), (None, ["c.md"]))
        self.assertEqual(
            self.first_line("score", "tune"),
            (0, "tune: useful 0.50 (bar 0.50), quiet 1.00 (bar 0.80): pass"),
        )
        self.scored("tune", (["a.md"], ["b.md"]), ([], []))
        self.assertEqual(
            self.first_line("score", "tune"),
            (1, "tune: useful 0.00 (bar 0.50), quiet 1.00 (bar 0.80): FAIL"),
        )
        self.scored("tune", (["a.md"], []), ([], []))
        self.assertEqual(
            self.first_line("score", "tune"),
            (1, "tune: useful 0.00 (bar 0.50), quiet 1.00 (bar 0.80): FAIL"),
        )

    def test_score_final_takes_the_marks_of_the_first_25_prompts_of_each_kind(self):
        need, none = (["a.md"], ["a.md"]), ([], [])
        late = ([], ["b.md"])
        self.scored("final", *[need] * 25, *[none] * 25, *[late] * 25)
        self.put(
            "final-marks",
            *[{"id": f"p{number}", "note": "a.md", "useful": number < 13} for number in range(25)],
        )
        self.assertEqual(
            self.first_line("score", "final"),
            (0, "final: useful 0.52 (bar 0.50), quiet 1.00 (bar 0.80): pass"),
        )
        self.scored("final", *[need] * 24, *[none] * 25)
        code, output = self.run_eval("score", "final")
        self.assertEqual(code, 2)
        self.assertIn("24 prompts that need a note", output)

    def assert_setup_error(self, command, name, files, place):
        self.eval.mkdir(exist_ok=True)
        for path in self.eval.iterdir():
            path.unlink()
        for file, rows in files.items():
            if rows is not None:
                self.put(file, *rows)
        code, output = self.run_eval(command, name)
        self.assertEqual(code, 2)
        self.assertIn(place, output)
        self.assertNotIn("secret", output)

    def test_a_bad_file_is_a_setup_error_that_names_the_file_and_no_text(self):
        prompt = asked("p0", "A secret prompt.")
        label = {"id": "p0", "notes": ["a.md"]}
        run = returned("p0", "a.md")
        good = {
            "notes": listed("a.md"),
            "tune": [prompt],
            "tune-labels": [label],
            "tune-run": [run],
        }
        cases = {
            "no label file": ("score", "tune", {"tune-labels": None}, "tune-labels.jsonl"),
            "empty label file": (
                "score",
                "tune",
                {"tune-labels": []},
                "tune-labels.jsonl is empty",
            ),
            "no run file": ("score", "tune", {"tune-run": None}, "tune-run.jsonl"),
            "no label file at the run": (
                "run",
                "tune",
                {"tune-labels": None},
                "tune-labels.jsonl is missing",
            ),
            "no set file": ("run", "tune", {"tune": None}, "tune.jsonl"),
            "unknown id in the labels": (
                "score",
                "tune",
                {"tune-labels": [label, {"id": "zz", "notes": []}]},
                "tune-labels.jsonl:2",
            ),
            "unknown id in the run": (
                "score",
                "tune",
                {"tune-run": [run, {"id": "zz", "notes": []}]},
                "tune-run.jsonl:2",
            ),
            "no label": (
                "score",
                "tune",
                {"tune": [prompt, {**prompt, "id": "p1"}]},
                "tune.jsonl:2",
            ),
            "no run row": (
                "score",
                "tune",
                {
                    "tune": [prompt, {**prompt, "id": "p1"}],
                    "tune-labels": [label, {**label, "id": "p1"}],
                },
                "tune.jsonl:2",
            ),
            "not JSON": (
                "score",
                "tune",
                {"tune-labels": ['{"id": "p0", "notes": ["A secret']},
                "tune-labels.jsonl:1",
            ),
            "wrong shape": (
                "score",
                "tune",
                {"tune-labels": [{"id": "p0", "notes": "none"}]},
                "tune-labels.jsonl:1",
            ),
        }
        for case, (command, name, change, place) in cases.items():
            with self.subTest(case):
                self.assert_setup_error(command, name, {**good, **change}, place)

    def test_a_returned_note_of_final_with_no_mark_is_a_setup_error(self):
        self.scored("final", *[(["a.md"], ["a.md"])] * 25, *[([], [])] * 25)
        self.put(
            "final-marks",
            *[{"id": f"p{number}", "note": "a.md", "useful": True} for number in range(24)],
        )
        code, output = self.run_eval("score", "final")
        self.assertEqual(code, 2)
        self.assertIn("final-marks.jsonl", output)

    def test_an_evaluation_home_gives_the_repo_names_of_the_user_home(self):
        eval_home = self.home / "eval-home"
        self.write(
            "eval-home/memory/private/folders.txt",
            f"shared {self.home}/Developer\nshared {self.home}/dotfiles\n",
        )
        self.link("eval-home/.claude", self.home / ".claude")
        (self.home / "dotfiles/.git").mkdir()
        self.session("a", "Why did the dashboard reload kill my active runs?", cwd="dotfiles")
        text = "---\ndescription: A dashboard reload kills the active runs.\n---\n"
        same, other = (
            eval_home / self.memory("reload.md", text, project=project).relative_to(self.home)
            for project in ("dotfiles", "Developer/app")
        )
        self.assertLess(str(other), str(same))
        with mock.patch.dict(
            os.environ, {"RIG_MEM_HOME": str(eval_home), "HOME": str(self.home.resolve())}
        ):
            self.run_eval("sample", "tune", "1")
            self.label("tune")
            self.run_eval("run", "tune")
        self.assertEqual([row["repo"] for row in self.read("tune")], ["dotfiles"])
        self.assertEqual([row["notes"] for row in self.read("tune-run")], [[str(same), str(other)]])

    def test_sample_skips_a_hidden_run_folder_that_is_gone(self):
        (self.home / "Developer/.kept").mkdir()
        self.session("a", "From a hidden folder that a test tool removed?", cwd="Developer/.run-x1")
        self.session("b", "From a hidden folder of the user?", cwd="Developer/.kept")
        self.session("c", "From a folder that is gone?", cwd="Developer/old")
        self.run_eval("sample", "tune", "3")
        self.assertEqual(
            sorted(self.texts("tune")),
            ["From a folder that is gone?", "From a hidden folder of the user?"],
        )

    def test_a_row_keeps_the_time_and_the_session_of_its_prompt(self):
        self.session(
            "a",
            {
                "timestamp": "2026-11-02T08:30:00.000Z",
                "message": {"content": "Which port is free?"},
            },
            {"timestamp": "yesterday", "message": {"content": "From a line with no time?"}},
        )
        self.run_eval("sample", "tune", "2")
        self.assertEqual(
            [(row.get("time"), row.get("session")) for row in self.read("tune")],
            [("2026-11-02T08:30:00.000Z", "a")],
        )

    def test_score_prints_where_the_two_shares_can_flatter(self):
        self.scored(
            "tune",
            (["a.md", "b.md"], ["a.md", "b.md", "c.md"]),
            (["a.md"], ["c.md"]),
            (["a.md"], []),
            ([], ["a.md"]),
            (None, ["a.md"]),
            newer=("b.md", "c.md"),
            edited=("a.md", "b.md", "c.md"),
        )
        code, output = self.run_eval("score", "tune")
        self.assertEqual(code, 1)
        self.assertEqual(
            output.split("\n")[1:],
            [
                "tune: 5 notes returned, 1 of 3 prompts that need a note got a useful one",
                (
                    "tune: 0 of 2 useful notes are repeats in their session, "
                    "which the prompt hook does not show"
                ),
                (
                    "tune: 1 of 2 useful notes are newer than their prompt, "
                    "so they can come from its session"
                ),
                "tune: 2 of 2 useful notes were edited after their prompt",
                "tune: skipped prompts: 1",
                "",
            ],
        )

    def test_run_names_the_notes_that_are_newer_than_their_prompt(self):
        reload = self.note("reload", "A dashboard reload kills the active runs.")
        self.put("notes", *listed(reload))
        self.put(
            "tune",
            asked(
                "p0",
                "Why did the dashboard reload kill my active runs?",
                time="2001-01-01T00:00:00.000Z",
            ),
            asked(
                "p1",
                "Why did the dashboard reload kill my active runs?",
                time="2091-01-01T00:00:00.000Z",
            ),
        )
        self.label("tune")
        self.run_eval("run", "tune")
        self.assertEqual([row.get("newer") for row in self.read("tune-run")], [[reload], []])

    def test_a_label_path_that_is_not_in_the_note_list_is_a_setup_error(self):
        self.assert_setup_error(
            "score",
            "tune",
            {
                "notes": listed("a.md"),
                "tune": [asked("p0"), asked("p1")],
                "tune-labels": [
                    {"id": "p0", "notes": ["a.md"]},
                    {"id": "p1", "notes": ["secret.md"]},
                ],
                "tune-run": [returned("p0", "a.md"), returned("p1")],
            },
            "tune-labels.jsonl:2",
        )

    def test_run_leaves_out_a_note_that_came_after_the_note_list(self):
        reload = self.note("reload", "A dashboard reload kills the active runs.")
        self.session("a", "Why did the dashboard reload kill my active runs?")
        self.run_eval("sample", "tune", "1")
        self.label("tune")
        self.note("later", "The dashboard reload does not kill the active runs now.")
        self.run_eval("run", "tune")
        self.assertEqual([row["notes"] for row in self.read("tune-run")], [[reload]])

    def test_a_second_sample_keeps_the_note_list_of_the_first_labels(self):
        self.plant(0, 4)
        reload = self.note("reload", "A dashboard reload kills the active runs.")
        self.run_eval("sample", "tune", "2")
        self.note("later", "A note of a later session.")
        self.run_eval("sample", "final", "2")
        self.assertEqual([row["path"] for row in self.read("notes")], [reload])

    def test_a_repeated_row_is_a_setup_error(self):
        label, run = {"id": "p0", "notes": ["a.md"]}, returned("p0", "a.md")
        mark = {"id": "p0", "note": "a.md", "useful": True}
        tune = {
            "notes": listed("a.md"),
            "tune": [asked("p0")],
            "tune-labels": [label],
            "tune-run": [run],
        }
        ids = [f"p{number}" for number in range(50)]
        final = {
            "notes": listed("a.md"),
            "tune": [asked("p0")],
            "final": [asked(i) for i in ids],
            "final-labels": [
                {"id": i, "notes": ["a.md"] if number < 25 else []} for number, i in enumerate(ids)
            ],
            "final-run": [returned(i) for i in ids],
        }
        for file, files in {
            "tune": {**tune, "tune": [asked("p0")] * 2},
            "tune-labels": {**tune, "tune-labels": [label] * 2},
            "tune-run": {**tune, "tune-run": [run] * 2},
            "final-marks": {**final, "final-marks": [mark, {**mark, "useful": False}]},
        }.items():
            with self.subTest(file):
                self.assert_setup_error("score", file.partition("-")[0], files, f"{file}.jsonl:2: ")
        self.put("final-marks", mark, {**mark, "note": "b.md"})
        self.assertEqual(self.run_eval("score", "final")[0], 1)

    def test_a_result_of_another_ranking_is_a_setup_error(self):
        note = self.note("reload", "A dashboard reload kills the active runs.")
        code = self.write("recall.py", "MIN_WORDS = 2\n")
        with mock.patch.object(mem_eval, "RANKING", (ROOT / "src/rig/mem/recall.py", code)):
            for name, advice in {"tune": "run tune again", "final": "for another ranking"}.items():
                with self.subTest(name):
                    self.put("notes", *listed(note))
                    self.put(name, *[asked(f"p{number}") for number in range(50)])
                    self.put(
                        f"{name}-labels",
                        *[
                            {"id": f"p{number}", "notes": [note] * (number % 2)}
                            for number in range(50)
                        ],
                    )
                    self.put("final-marks")
                    code.write_text("MIN_WORDS = 2\n")
                    self.run_eval("run", name)
                    self.assertEqual(self.run_eval("score", name)[0], 1)
                    code.write_text("MIN_WORDS = 3\n")
                    status, output = self.run_eval("score", name)
                    self.assertEqual(status, 2)
                    self.assertIn(f"{name}-run.jsonl:1: ", output)
                    self.assertIn(advice, output)

    def test_run_final_first_needs_all_labels_and_25_prompts_of_each_kind(self):
        labels = [{"id": f"p{number}", "notes": ["a.md"] * (number % 2)} for number in range(50)]
        for case, (rows, place) in {
            "no label": (labels[:-1], "final.jsonl:50: no label"),
            "24 that need none": (
                [{**labels[0], "notes": ["a.md"]}, *labels[1:]],
                "24 prompts that need none",
            ),
            "24 that need a note": (
                [labels[0], {**labels[1], "notes": []}, *labels[2:]],
                "24 prompts that need a note",
            ),
        }.items():
            with self.subTest(case):
                self.assert_setup_error(
                    "run",
                    "final",
                    {
                        "notes": listed("a.md"),
                        "final": [asked(f"p{number}") for number in range(50)],
                        "final-labels": rows,
                    },
                    place,
                )
                self.assertFalse((self.eval / "final-run.jsonl").exists())

    def test_sample_skips_a_session_line_with_an_odd_shape(self):
        odd = {
            "message is text": {"message": "Hello."},
            "message is null": {"message": None},
            "part is text": {
                "message": {"content": ["Hello.", {"type": "text", "text": "Hello."}]}
            },
            "text is a number": {"message": {"content": [{"type": "text", "text": 5}]}},
            "cwd is a list": {"cwd": ["/x"], "message": {"content": "Hello."}},
            "entrypoint is a list": {"entrypoint": ["cli"], "message": {"content": "Hello."}},
        }
        for case, line in odd.items():
            with self.subTest(case):
                self.session("a", line, "Which port is free?")
                try:
                    found = self.prompts()
                except Exception as e:  # noqa: BLE001 - each error is a finding of the test
                    found = type(e).__name__
                self.assertEqual(found, ["Which port is free?"])

    def test_an_unexpected_error_does_not_exit_like_a_score_below_a_bar(self):
        with mock.patch.object(mem_eval, "score_set", side_effect=KeyError("a secret note")):
            code, output = self.run_eval("score", "tune")
        self.assertEqual(code, 2)
        self.assertIn("KeyError", output)
        self.assertNotIn("secret", output)

    def test_a_set_that_grows_keeps_the_cap_of_a_session(self):
        cap = mem_eval.PER_SESSION
        self.session("a", *[f"Question {number}?" for number in range(3 * cap)])
        self.run_eval("sample", "tune", str(cap - 1))
        self.run_eval("sample", "tune", str(3 * cap))
        self.assertEqual(len(self.read("tune")), cap)

    @unittest.skipUnless(hasattr(os.stat(ROOT), "st_birthtime"), "the system has no birth time")
    def test_a_later_edit_does_not_make_a_note_newer(self):
        reload = self.note("reload", "A dashboard reload kills the active runs.")
        os.utime(reload, (3944678400, 3944678400))
        self.put("notes", *listed(reload))
        self.put(
            "tune",
            asked(
                "p0",
                "Why did the dashboard reload kill my active runs?",
                time="2091-01-01T00:00:00.000Z",
            ),
        )
        self.label("tune")
        self.run_eval("run", "tune")
        self.assertEqual(
            [(row["newer"], row["edited"]) for row in self.read("tune-run")], [([], [reload])]
        )

    def test_score_final_gives_the_useful_share_at_the_real_mix(self):
        need = [(["a.md"], ["a.md", "b.md"])] * 5 + [(["a.md"], ["a.md"])] * 20
        none = [([], ["b.md"])] * 5 + [([], [])] * 95
        self.scored("final", *need, *none, *[(None, ["b.md"])] * 7)
        self.put(
            "final-marks",
            *[
                {"id": f"p{number}", "note": note, "useful": note == "a.md" and number < 18}
                for number, (_, notes) in enumerate([*need, *none])
                for note in notes
            ],
        )
        code, output = self.run_eval("score", "final")
        self.assertEqual(
            (code, output.split("\n")[:2]),
            (
                0,
                [
                    "final: useful 0.51 (bar 0.50), quiet 0.80 (bar 0.80): pass",
                    "final: useful 0.36 at the real mix, 25 of 125 prompts need a note",
                ],
            ),
        )
        self.scored("final", *[(["a.md"], [])] * 25, *[([], [])] * 25)
        self.assertIn(
            "\nfinal: useful 0.00 at the real mix, 25 of 50 prompts need a note\n",
            self.run_eval("score", "final")[1],
        )

    def test_score_counts_the_useful_notes_that_their_session_saw_before(self):
        useful, wrong = (["a.md"], ["a.md"]), ([], ["a.md"])
        self.scored(
            "tune",
            useful,
            wrong,
            useful,
            useful,
            (None, ["a.md"]),
            asked_in={0: ("x", 12), 1: ("x", 9), 2: ("y", 12), 3: ("z", 12), 4: ("z", 9)},
        )
        self.assertIn(
            "\ntune: 1 of 3 useful notes are repeats in their session, ",
            self.run_eval("score", "tune")[1],
        )

    def test_run_names_the_notes_that_were_edited_after_their_prompt(self):
        reload = self.note("reload", "A dashboard reload kills the active runs.")
        os.utime(reload, (1790000000, 1790000000))
        self.put("notes", *listed(reload))
        self.put(
            "tune",
            asked(
                "p0",
                "Why did the dashboard reload kill my active runs?",
                time="2026-09-21T14:13:19+00:00",
            ),
            asked(
                "p1",
                "Why did the dashboard reload kill my active runs?",
                time="2026-09-21T14:13:21+00:00",
            ),
        )
        self.label("tune")
        self.run_eval("run", "tune")
        self.assertEqual([row.get("edited") for row in self.read("tune-run")], [[reload], []])

    def test_a_result_of_other_labels_is_a_setup_error(self):
        note = self.note("reload", "A dashboard reload kills the active runs.")
        self.put("tune", asked("t0"))
        for name, advice in {
            "tune": "run tune again",
            "final": "the labels changed after the only run",
        }.items():
            with self.subTest(name):
                self.put("notes", *listed(note))
                self.put(name, *[asked(f"p{number}") for number in range(51)])
                labels = [
                    {"id": f"p{number}", "notes": [note] * (number % 2)} for number in range(51)
                ]
                self.put(f"{name}-labels", *labels)
                self.put("final-marks")
                self.run_eval("run", name)
                self.assertEqual(self.run_eval("score", name)[0], 1)
                self.put(f"{name}-labels", *labels[:-1], {**labels[-1], "skip": True})
                code, output = self.run_eval("score", name)
                self.assertEqual(code, 2)
                self.assertIn(f"{name}-run.jsonl:1: ", output)
                self.assertIn(advice, output)

    def test_score_final_gives_the_shares_of_the_sessions_that_tune_does_not_have(self):
        need, none = (["a.md"], ["a.md"]), ([], [])
        prompts = [*[need] * 25, ([], ["a.md"]), *[none] * 24]
        marks = [
            {"id": f"p{number}", "note": "a.md", "useful": number not in (1, 25)}
            for number in range(26)
        ]
        self.scored(
            "final", *prompts, asked_in={number: ("new", 10) for number in (0, 1, 2, 25, 26)}
        )
        self.put("final-marks", *marks)
        self.assertIn(
            "\nfinal: 5 prompts (3 need a note) are from no session of tune: "
            "useful 0.50, quiet 0.50\n",
            self.run_eval("score", "final")[1],
        )
        self.scored("final", *prompts)
        self.assertIn(
            "\nfinal: 0 prompts are from no session of tune\n", self.run_eval("score", "final")[1]
        )

    def test_a_prompt_of_two_sessions_keeps_the_row_with_the_earliest_time(self):
        def ask(name, time):
            self.session(name, {"timestamp": time, "message": {"content": "Which port is free?"}})

        self.plant(0, 5)
        ask("a", "2026-11-03T08:00:00+00:00")
        self.run_eval("sample", "tune", "6")
        before = self.read("tune")
        ask("b", "2026-11-03T09:00:00+02:00")
        ask("c", "2026-11-03T08:30:00+00:00")
        self.run_eval("sample", "tune", "9")
        self.assertEqual(self.read("tune"), before)
        now = mem_eval.sample(self.home, 9, mem_eval.SEED)
        self.assertEqual([row["prompt"] for row in now], [row["prompt"] for row in before])
        self.assertEqual(
            [row["session"] for row in now if row["prompt"] == "Which port is free?"], ["b"]
        )

    def test_a_listed_note_that_is_gone_is_a_setup_error_with_the_count(self):
        reload = self.note("reload", "A dashboard reload kills the active runs.")
        self.assert_setup_error(
            "run",
            "tune",
            {
                "notes": listed(reload, "/x/secret-1.md", "/x/secret-2.md"),
                "tune": [asked("p0")],
                "tune-labels": [{"id": "p0", "notes": []}],
            },
            "notes.jsonl: 2 of 3 notes are not among the shared notes",
        )
        self.assertFalse((self.eval / "tune-run.jsonl").exists())


class ImportTest(MemCase):
    def test_a_broken_rig_module_does_not_exit_like_a_score_below_a_bar(self):
        tool = self.write("tools/mem_eval.py", (ROOT / "tools/mem_eval.py").read_text())
        self.write("src/rig/__init__.py", "")
        self.write("src/rig/domain/access.py", "def broken(\n")
        result = subprocess.run(
            [sys.executable, str(tool), "score", "tune"],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("SyntaxError", result.stderr)
