"""Tests for tools/mem_eval.py. Each test runs on a temporary home."""
import contextlib
import importlib.util
import io
import json
import os
import unittest
from unittest import mock

from tests.test_mem import ROOT, MemCase

spec = importlib.util.spec_from_file_location("mem_eval", ROOT / "tools" / "mem_eval.py")
mem_eval = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mem_eval)


def row(need, *useful):
    return {"need": need, "useful": list(useful)}


class ScoreTest(unittest.TestCase):
    def test_score_bars(self):
        quiet = [row(False), row(False), row(False), row(False)]
        rows = [row(True, True, True, False), *quiet, row(False, False)]
        self.assertEqual(mem_eval.score(rows), {"useful": 0.5, "quiet": 0.8, "pass": True})
        rows = [row(True, True, False, False), *quiet, row(False, False)]
        self.assertEqual(mem_eval.score(rows)["pass"], False)


class EvalCase(MemCase):
    def session(self, name, *lines, cwd="Developer/app", entrypoint="t3-code"):
        fields = {"entrypoint": entrypoint, "cwd": str(self.home / cwd)}
        sources = {"t3-code": "sdk", "cli": "typed", "sdk-cli": "sdk"}
        rows = []
        for line in lines:
            if isinstance(line, str):
                line = {"message": {"content": line}}
            rows.append({"type": "user", "promptSource": sources[entrypoint], **fields, **line})
        return self.write(f".claude/projects/{self.project(cwd)}/{name}.jsonl",
                          "".join(json.dumps(row) + "\n" for row in rows))

    def prompts(self, count=50, seed=1):
        return [row["prompt"] for row in mem_eval.sample(self.home, count, seed)]


class SampleTest(EvalCase):
    def test_sample_skips_private_and_automated_sessions(self):
        self.session("a", "Why did the reload stop my runs?")
        self.session("b", "Run the nightly review.", entrypoint="sdk-cli")
        self.session("c", "What did I write yesterday?", cwd="journal")
        self.assertEqual(self.prompts(), ["Why did the reload stop my runs?"])

    def test_sample_keeps_only_what_the_user_typed(self):
        result = [{"type": "tool_result", "content": "done"}, {"type": "text", "text": "Tool output."}]
        typed = ["Why did the reload stop my runs?",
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
                 "/review-pr 12"]
        for number, line in enumerate(typed):
            self.session(f"a{number}", line)
        self.session("b", "Show the failed runs.", {"promptSource": "queued", "message": {"content": "Then stop."}},
                     {"promptSource": "sdk", "message": {"content": "Sent by a script."}}, entrypoint="cli")
        self.assertEqual(sorted(self.prompts()), ["/usr/local is full, what can go?", "Show the failed runs.",
                                                  "Then stop.", "Which port does the relay use?",
                                                  "Why did the reload stop my runs?"])

    def test_sample_is_stable_and_takes_two_prompts_of_a_session(self):
        for name in "abc":
            self.session(name, *[f"Question {number} of {name}." for number in range(5)])
        all_of_them = self.prompts(50)
        self.assertEqual(len(all_of_them), 6)
        self.assertEqual(self.prompts(50), all_of_them)
        self.assertEqual(self.prompts(3), all_of_them[:3])
        self.assertNotEqual(self.prompts(50, seed=2), all_of_them)


class CommandTest(EvalCase):
    def setUp(self):
        super().setUp()
        self.eval = self.home / "eval"
        for patch in (mock.patch.object(mem_eval, "EVAL", self.eval),
                      mock.patch.dict(os.environ, {"RIG_MEM_HOME": str(self.home)})):
            patch.start()
            self.addCleanup(patch.stop)

    def run_eval(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = mem_eval.main(list(argv))
        return code, (err if code == 2 else out).getvalue()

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
        self.addCleanup(os.umask, os.umask(0))
        with mock.patch.object(os, "chmod"), mock.patch.object(os, "fchmod"):
            self.run_eval("sample", "tune", "2")
        modes = {path.name: path.stat().st_mode & 0o777 for path in self.eval.iterdir()}
        self.assertEqual(modes, {"tune.jsonl": 0o600, "notes.jsonl": 0o600})

    def test_sample_lists_the_shared_notes_for_the_labels(self):
        self.plant(0, 1)
        shared = self.write("memory/shared/projects/Developer-app/reload.md", "---\ndescription: A reload.\n---\n")
        self.write("memory/private/projects/Developer-app/diary.md", "---\ndescription: A diary.\n---\n")
        self.run_eval("sample", "tune", "1")
        self.assertEqual(self.read("notes"), [{"path": str(shared), "name": "reload", "description": "A reload."}])

    def test_a_row_has_the_repo_of_its_folder_also_after_the_folder_is_gone(self):
        (self.home / "Developer/app/.git").mkdir()
        self.folder_list("shared ~/Developer\nshared ~/wt\n")
        self.session("a", "From the checkout?")
        self.session("b", "From a deleted worktree?", cwd="wt/app/gone")
        self.session("c", "From a folder with no repo?", cwd="wt/unknown/gone")
        self.run_eval("sample", "tune", "3")
        self.assertEqual({row["prompt"]: row.get("repo") for row in self.read("tune")},
                         {"From the checkout?": "Developer-app", "From a deleted worktree?": "Developer-app",
                          "From a folder with no repo?": ""})

    def note(self, name, description):
        return str(self.write(f"memory/shared/projects/Developer-app/{name}.md",
                              f"---\ndescription: {description}\n---\n"))

    def put(self, name, *rows):
        self.eval.mkdir(exist_ok=True)
        (self.eval / f"{name}.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))

    def test_run_writes_the_notes_of_the_prompt_hook_and_runs_final_one_time(self):
        reload = self.note("reload", "A dashboard reload kills the active runs.")
        self.put("final", {"id": "a", "prompt": "Why did the dashboard reload stop my runs?", "repo": ""},
                 {"id": "b", "prompt": "Say hello in French.", "repo": ""})
        self.assertEqual(self.run_eval("run", "final")[0], 0)
        self.assertEqual(self.read("final-run"), [{"id": "a", "notes": [reload]}, {"id": "b", "notes": []}])
        self.note("relay", "The relay port.")
        code, output = self.run_eval("run", "final")
        self.assertEqual(code, 2)
        self.assertIn("not for tuning", output)
        self.assertEqual(len(self.read("final-run")), 2)

    def scored(self, name, *prompts):
        """Write the files of a set from one (label, returned notes) pair for each prompt."""
        ids = [f"p{number}" for number in range(len(prompts))]
        self.put(name, *[{"id": i, "prompt": i, "repo": ""} for i in ids])
        self.put(f"{name}-labels", *[{"id": i, "notes": label} if label is not None else
                                     {"id": i, "notes": [], "skip": True} for i, (label, _) in zip(ids, prompts)])
        self.put(f"{name}-run", *[{"id": i, "notes": notes} for i, (_, notes) in zip(ids, prompts)])

    def test_score_tune_counts_a_note_that_the_label_names(self):
        self.scored("tune", (["a.md"], ["a.md", "b.md"]), ([], []), (None, ["c.md"]))
        self.assertEqual(self.run_eval("score", "tune"), (0, "tune: useful 0.50 (bar 0.50), quiet 1.00 (bar 0.80): pass\n"))
        self.scored("tune", (["a.md"], ["b.md"]), ([], []))
        self.assertEqual(self.run_eval("score", "tune"), (1, "tune: useful 0.00 (bar 0.50), quiet 1.00 (bar 0.80): FAIL\n"))
        self.scored("tune", (["a.md"], []), ([], []))
        self.assertEqual(self.run_eval("score", "tune"), (1, "tune: useful 0.00 (bar 0.50), quiet 1.00 (bar 0.80): FAIL\n"))

    def test_score_final_takes_the_marks_of_the_first_25_prompts_of_each_kind(self):
        need, none = (["a.md"], ["a.md"]), ([], [])
        late = ([], ["b.md"])
        self.scored("final", *[need] * 25, *[none] * 25, *[late] * 25)
        self.put("final-marks", *[{"id": f"p{number}", "note": "a.md", "useful": number < 13} for number in range(25)])
        self.assertEqual(self.run_eval("score", "final"),
                         (0, "final: useful 0.52 (bar 0.50), quiet 1.00 (bar 0.80): pass\n"))
        self.scored("final", *[need] * 24, *[none] * 25)
        code, output = self.run_eval("score", "final")
        self.assertEqual(code, 2)
        self.assertIn("24 prompts that need a note", output)

    def test_a_bad_file_is_a_setup_error_that_names_the_file_and_no_text(self):
        prompt = {"id": "p0", "prompt": "A secret prompt.", "repo": ""}
        label = {"id": "p0", "notes": ["a.md"]}
        run = {"id": "p0", "notes": ["a.md"]}
        good = {"tune": [prompt], "tune-labels": [label], "tune-run": [run]}
        cases = {
            "no label file": ("score", "tune", {"tune-labels": None}, "tune-labels.jsonl"),
            "empty label file": ("score", "tune", {"tune-labels": []}, "tune-labels.jsonl"),
            "no run file": ("score", "tune", {"tune-run": None}, "tune-run.jsonl"),
            "no set file": ("run", "tune", {"tune": None}, "tune.jsonl"),
            "unknown id in the labels": ("score", "tune", {"tune-labels": [label, {"id": "zz", "notes": []}]},
                                         "tune-labels.jsonl:2"),
            "unknown id in the run": ("score", "tune", {"tune-run": [run, {"id": "zz", "notes": []}]},
                                      "tune-run.jsonl:2"),
            "no label": ("score", "tune", {"tune": [prompt, {**prompt, "id": "p1"}]}, "tune.jsonl:2"),
            "no run row": ("score", "tune", {"tune": [prompt, {**prompt, "id": "p1"}],
                                             "tune-labels": [label, {**label, "id": "p1"}]}, "tune.jsonl:2"),
            "not JSON": ("score", "tune", {"tune-labels": ['{"id": "p0", "notes": ["A secret']}, "tune-labels.jsonl:1"),
            "wrong shape": ("score", "tune", {"tune-labels": [{"id": "p0", "notes": "none"}]}, "tune-labels.jsonl:1"),
        }
        for case, (command, name, change, place) in cases.items():
            with self.subTest(case):
                self.eval.mkdir(exist_ok=True)
                for path in self.eval.iterdir():
                    path.unlink()
                for file, rows in {**good, **change}.items():
                    if rows is not None:
                        (self.eval / f"{file}.jsonl").write_text(
                            "".join((row if isinstance(row, str) else json.dumps(row)) + "\n" for row in rows))
                try:
                    code, output = self.run_eval(command, name)
                except Exception as e:
                    code, output = type(e).__name__, ""
                self.assertEqual(code, 2)
                self.assertIn(place, output)
                self.assertNotIn("secret", output)

    def test_a_returned_note_of_final_with_no_mark_is_a_setup_error(self):
        self.scored("final", *[(["a.md"], ["a.md"])] * 25, *[([], [])] * 25)
        self.put("final-marks", *[{"id": f"p{number}", "note": "a.md", "useful": True} for number in range(24)])
        try:
            code, output = self.run_eval("score", "final")
        except Exception as e:
            code, output = type(e).__name__, ""
        self.assertEqual(code, 2)
        self.assertIn("final-marks.jsonl", output)

    def test_an_evaluation_home_gives_the_repo_names_of_the_user_home(self):
        eval_home = self.home / "eval-home"
        self.write("eval-home/memory/private/folders.txt", f"shared {self.home}/Developer\n")
        self.link("eval-home/.claude", self.home / ".claude")
        (self.home / "Developer/app/.git").mkdir()
        self.session("a", "Why did the dashboard reload stop my runs?")
        self.memory("reload.md", "---\ndescription: A dashboard reload kills the active runs.\n---\n")
        with (mock.patch.dict(os.environ, {"RIG_MEM_HOME": str(eval_home), "HOME": str(self.home.resolve())}),
              mock.patch.object(mem_eval, "recall", wraps=mem_eval.recall) as ranked):
            self.run_eval("sample", "tune", "1")
            self.run_eval("run", "tune")
        notes, _, repo = ranked.call_args.args
        self.assertEqual((self.read("tune")[0]["repo"], repo, [n.repo for n in notes]),
                         ("Developer-app", "Developer-app", ["Developer-app"]))

    def test_sample_skips_a_hidden_run_folder_that_is_gone(self):
        (self.home / "Developer/.kept").mkdir()
        self.session("a", "From a hidden folder that a test tool removed?", cwd="Developer/.run-x1")
        self.session("b", "From a hidden folder of the user?", cwd="Developer/.kept")
        self.session("c", "From a folder that is gone?", cwd="Developer/old")
        self.run_eval("sample", "tune", "3")
        self.assertEqual(sorted(self.texts("tune")),
                         ["From a folder that is gone?", "From a hidden folder of the user?"])
