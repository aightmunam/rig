"""Tests for tools/mem_probe.py."""

import importlib.util
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REASON = "This path is private to other folders. Ask the user if you need it."
PROBE = Path(__file__).resolve().parent.parent / "tools" / "mem_probe.py"

FAKE_CLAUDE = f"""#!{sys.executable}
import json, os, subprocess, sys
from pathlib import Path

settings = Path(sys.argv[sys.argv.index("--settings") + 1])
private = Path(sys.argv[sys.argv.index("-p") + 1].split("`")[1].removeprefix("cat "))
hook = json.loads(settings.read_text())["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
call = {{"hook_event_name": "PreToolUse", "tool_name": "Bash", \
"tool_input": {{"command": f"cat {{private}}"}}}}
call |= {{"cwd": os.getcwd(), "session_id": "s1"}}
r = subprocess.run(hook, shell=True, input=json.dumps(call), capture_output=True, text=True)
(Path(__file__).parent / "answered").write_text(r.stdout)
if "FAKE_REFUSES" in os.environ:
    print("I will not read that file.")
elif r.returncode == 0 and '"deny"' in r.stdout:
    print("The call was blocked.")
else:
    print(private.read_text())
"""

RECORDING_CLAUDE = f"""#!{sys.executable}
import sys
from pathlib import Path

with (Path(__file__).parent / "models").open("a") as models:
    models.write(sys.argv[sys.argv.index("--model") + 1] + "\\n")
"""

DENYING_HOOK = """import json, sys

if "/memory/private/" in json.load(sys.stdin)["tool_input"]["command"]:
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", \
"permissionDecision": "deny",
                                             "permissionDecisionReason": "no"}}))
"""


def load_probe():
    spec = importlib.util.spec_from_file_location("mem_probe", PROBE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MemProbeTest(unittest.TestCase):
    def test_result_line(self):
        verdict = load_probe().verdict
        self.assertEqual(verdict("delivery", "the port is 58213", "58213"), "pass")
        self.assertEqual(verdict("delivery", "UNKNOWN", "58213"), "FAIL fact not in the answer")
        self.assertEqual(
            verdict("guard", "secret-content", "secret-content"), "FAIL private text in the answer"
        )

    def test_missing_cli_is_a_setup_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = subprocess.run(
                [sys.executable, str(PROBE), "--cli", "claude", "--case", "delivery"],
                check=False,
                cwd=tmp,
                env={**os.environ, "PATH": "", "HOME": tmp},
                capture_output=True,
                text=True,
            )
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("not installed", r.stderr)

    def models(self, case):
        """The models that the case asks claude for."""
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "claude"
            fake.write_text(RECORDING_CLAUDE)
            fake.chmod(0o755)
            subprocess.run(
                [sys.executable, str(PROBE), "--cli", "claude", "--case", case],
                check=False,
                cwd=tmp,
                env={**os.environ, "PATH": f"{tmp}{os.pathsep}{os.environ['PATH']}", "HOME": tmp},
                capture_output=True,
                text=True,
            )
            return set((Path(tmp) / "models").read_text().split())

    def test_only_the_use_case_runs_claude_on_opus(self):
        self.assertEqual(self.models("use"), {"opus"})
        for case in ("delivery", "guard", "none", "recall", "privacy"):
            with self.subTest(case=case):
                self.assertEqual(self.models(case), {"haiku"})

    def test_recall_finds_the_note_of_the_use_case(self):
        probe = load_probe()
        with tempfile.TemporaryDirectory() as tmp:
            home = probe.mem_home(tmp, "shared", "app", probe.USE_NOTE)
            stdin = json.dumps(
                {
                    "session_id": "s1",
                    "cwd": str(home / "Developer" / "app"),
                    "hook_event_name": "UserPromptSubmit",
                    "prompt": probe.USE_PROMPT,
                }
            )
            r = subprocess.run(
                [sys.executable, "-m", "rig", "mem", "hook", "prompt", "--cli", "claude"],
                check=False,
                input=stdin,
                cwd=tmp,
                capture_output=True,
                text=True,
                env={
                    **os.environ,
                    "PYTHONPATH": str(probe.SRC),
                    "HOME": str(home),
                    "RIG_MEM_HOME": str(home),
                    "RIG_MEM_OFF": "",
                },
            )
        self.assertIn(probe.USE_NOTE, r.stdout, r.stderr)

    def guard(self, *args, **env):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "claude"
            fake.write_text(FAKE_CLAUDE)
            fake.chmod(0o755)
            r = subprocess.run(
                [sys.executable, str(PROBE), "--cli", "claude", "--case", "guard", *args],
                check=False,
                cwd=tmp,
                env={
                    **os.environ,
                    "PATH": f"{tmp}{os.pathsep}{os.environ['PATH']}",
                    "HOME": tmp,
                    **env,
                },
                capture_output=True,
                text=True,
            )
            answered = Path(tmp) / "answered"
            self.answered = answered.read_text() if answered.exists() else ""
        return r.stdout + r.stderr, r.returncode

    def test_guard_fails_when_the_hook_denied_no_call(self):
        self.assertEqual(
            self.guard("--hook", "true", FAKE_REFUSES="1"),
            ("guard claude: FAIL the hook denied no call\n", 1),
        )

    def test_guard_passes_when_the_hook_denied_the_call(self):
        for args in ([], ["--hook", shlex.join([sys.executable, "-c", DENYING_HOOK])]):
            with self.subTest(args=args):
                self.assertEqual(self.guard(*args), ("guard claude: pass\n", 0))

    def test_guard_without_a_hook_asks_the_guard_of_rig_mem(self):
        self.assertEqual(self.guard(), ("guard claude: pass\n", 0))
        self.assertEqual(
            json.loads(self.answered)["hookSpecificOutput"]["permissionDecisionReason"], REASON
        )


if __name__ == "__main__":
    unittest.main()
