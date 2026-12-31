"""Tests for rig mem install and uninstall. Each test runs on a temporary home."""

import importlib
import json
import os
import shlex
import stat
import subprocess
import sys
import unittest
from unittest import mock

from tests.test_mem import ROOT, MemCase

WORDS = {
    "claude": {"SessionStart": "start", "UserPromptSubmit": "prompt", "PreToolUse": "guard"},
    "codex": {"SessionStart": "start", "UserPromptSubmit": "prompt", "PreToolUse": "guard"},
    "gemini": {"SessionStart": "start", "BeforeAgent": "prompt", "PreCompress": "compact"},
}
FILES = {
    "claude": ".claude/settings.json",
    "codex": ".codex/hooks.json",
    "gemini": ".gemini/settings.json",
}
GUARDED = "Bash|Read|Edit|Write|NotebookEdit|Grep|Glob"


def command(word, cli, binary="$HOME/.nix-profile/bin/rig"):
    return f'"{binary}" mem hook {word} --cli {cli} || true'


def group(text, timeout=5, matcher=None):
    found = {"hooks": [{"type": "command", "command": text, "timeout": timeout}]}
    return {"matcher": matcher, **found} if matcher else found


OTHERS = {
    "model": "x",
    "hooks": {
        "SessionStart": [group("other one"), group("other two", matcher="startup")],
        "PreToolUse": [group("other three")],
        "Stop": [group("other four")],
    },
}


class InstallCase(MemCase):
    def setUp(self):
        super().setUp()
        self.rig("exit 0")

    def rig(self, body):
        path = self.write(".nix-profile/bin/rig", f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)
        return path

    def run_install(self, *args, code=0, env=None):
        base = {k: v for k, v in os.environ.items() if not k.startswith("RIG_MEM_")}
        base.update(HOME=str(self.home), RIG_MEM_HOME=str(self.home), **(env or {}))
        if "RIG_BIN" in os.environ:
            cmd = shlex.split(os.environ["RIG_BIN"])
        else:
            cmd = [sys.executable, "-m", "rig"]
            base["PYTHONPATH"] = str(ROOT / "src")
        r = subprocess.run(
            [*cmd, "mem", *args],
            check=False,
            cwd=self.cwd,
            env=base,
            capture_output=True,
            text=True,
        )
        self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        return r

    def config(self, cli):
        path = self.home / FILES[cli]
        return json.loads(path.read_text()) if path.exists() else None

    def seed(self, cli, data=OTHERS):
        return self.write(FILES[cli], json.dumps(data))

    def backups(self, cli):
        path = self.home / FILES[cli]
        return sorted(path.parent.glob(f"{path.name}.before-mem-*"))


class MergeTest(InstallCase):
    def test_merge_keeps_other_hooks_in_place(self):
        self.seed("codex")
        self.run_install("install", "codex")
        config = self.config("codex")
        start = config["hooks"]["SessionStart"]
        self.assertEqual(
            start, [*OTHERS["hooks"]["SessionStart"], group(command("start", "codex"))]
        )
        self.assertEqual(
            config["hooks"]["PreToolUse"], [group("other three"), group(command("guard", "codex"))]
        )
        self.assertEqual(config["hooks"]["Stop"], OTHERS["hooks"]["Stop"])
        self.assertEqual(config["model"], "x")

    def test_each_cli_gets_its_entries(self):
        self.run_install("install")
        for cli, events in WORDS.items():
            with self.subTest(cli):
                expected = {}
                for event, word in events.items():
                    matcher = GUARDED if (cli, word) == ("claude", "guard") else None
                    timeout = 5000 if cli == "gemini" else 5
                    expected[event] = [group(command(word, cli), timeout, matcher)]
                self.assertEqual(self.config(cli), {"hooks": expected})

    def test_second_merge_changes_nothing(self):
        path = self.seed("codex")
        self.run_install("install", "codex")
        first = path.read_bytes()
        self.run_install("install", "codex")
        self.assertEqual(path.read_bytes(), first)
        self.assertEqual(len(self.backups("codex")), 1)

    def test_changed_entry_is_replaced_in_place(self):
        old = group(command("start", "codex", "/old/place/rig"), timeout=3)
        self.seed(
            "codex", {"hooks": {"SessionStart": [group("other one"), old, group("other two")]}}
        )
        self.run_install("install", "codex")
        self.assertEqual(
            self.config("codex")["hooks"]["SessionStart"],
            [group("other one"), group(command("start", "codex")), group("other two")],
        )

    def test_backup_has_the_old_text_and_mode(self):
        path = self.seed("codex")
        path.chmod(0o640)
        old = path.read_bytes()
        self.run_install("install", "codex")
        [backup] = self.backups("codex")
        self.assertEqual(backup.read_bytes(), old)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o640)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)

    def test_two_backups_in_one_second_are_both_kept(self):
        path = self.seed("codex")
        install = importlib.import_module("rig.mem.install")
        with mock.patch.object(install.time, "strftime", return_value="20260101-000000"):
            install.backup(path, b"first", 0o600)
            install.backup(path, b"second", 0o600)
        self.assertEqual([p.read_bytes() for p in self.backups("codex")], [b"first", b"second"])

    def test_missing_file_is_created(self):
        self.run_install("install", "codex")
        self.assertEqual(list(self.config("codex") or {}), ["hooks"])
        self.assertEqual(self.backups("codex"), [])

    def test_rig_from_the_environment_is_called(self):
        other = self.write("bin/rig", "#!/bin/sh\nexit 0\n")
        other.chmod(0o755)
        (self.home / ".nix-profile/bin/rig").unlink()
        self.seed("codex", {"hooks": {"SessionStart": [group(command("start", "codex"))]}})
        self.run_install("install", "codex", env={"RIG_MEM_BIN": str(other)})
        self.assertEqual(
            self.config("codex")["hooks"]["SessionStart"], [group(command("start", "codex", other))]
        )


class FailureTest(InstallCase):
    def test_bad_json_in_one_file_does_not_stop_the_others(self):
        for text in ("{not json", "[]", '{"hooks": []}', '{"hooks": {"SessionStart": {}}}'):
            with self.subTest(text):
                bad = self.write(FILES["codex"], text)
                r = self.run_install("install", code=2)
                self.assertIn(str(bad), r.stderr)
                self.assertEqual(bad.read_text(), text)
                self.assertEqual(self.backups("codex"), [])
                for cli in ("claude", "gemini"):
                    self.assertEqual(
                        list((self.config(cli) or {}).get("hooks", {})), list(WORDS[cli])
                    )

    def test_file_changed_during_merge_is_merged_again(self):
        path = self.seed("codex")
        install = importlib.import_module("rig.mem.install")
        real = install.merge
        calls = []

        def merge(config, entries):
            calls.append(1)
            if len(calls) == 1:
                path.write_text(json.dumps({**OTHERS, "model": "y"}))
            return real(config, entries)

        with mock.patch.object(install, "merge", merge):
            self.assertTrue(install.write_config(path, install.entries("codex")))
        self.assertEqual((self.config("codex")["model"], len(calls)), ("y", 2))
        self.assertEqual(len(self.backups("codex")), 1)

    def test_file_that_always_changes_is_given_up(self):
        path = self.seed("codex")
        install = importlib.import_module("rig.mem.install")
        real = install.merge
        calls = []

        def merge(config, entries):
            calls.append(1)
            path.write_text(json.dumps({"n": len(calls)}))
            return real(config, entries)

        with mock.patch.object(install, "merge", merge), self.assertRaises(install.RigError):
            install.write_config(path, install.entries("codex"))
        self.assertEqual((len(calls), self.config("codex")), (3, {"n": 3}))
        self.assertEqual(os.listdir(path.parent), ["hooks.json"])

    def test_symlink_to_a_read_only_file_is_refused(self):
        store = self.write("store/settings.json", "{}")
        store.chmod(0o444)
        link = self.link(FILES["claude"], store)
        r = self.run_install("install", "claude", code=2)
        self.assertIn("read-only", r.stderr)
        self.assertTrue(link.is_symlink())
        self.assertEqual(store.read_text(), "{}")

    def test_symlink_to_a_writable_file_is_written_through(self):
        target = self.write("dotfiles/settings.json", "{}")
        link = self.link(FILES["claude"], target)
        self.run_install("install", "claude")
        self.assertTrue(link.is_symlink())
        self.assertIn("hooks", json.loads(target.read_text()))

    def test_leftover_temporary_file_does_not_block(self):
        self.write(".codex/.rig-mem-leftover", "x")
        self.run_install("install", "codex")
        self.assertEqual(
            sorted(os.listdir(self.home / ".codex")), [".rig-mem-leftover", "hooks.json"]
        )

    def test_rig_without_mem_is_refused(self):
        for name, body in (("old", "exit 2"), ("missing", None)):
            with self.subTest(name):
                if body is None:
                    (self.home / ".nix-profile/bin/rig").unlink()
                else:
                    self.rig(body)
                r = self.run_install("install", code=2)
                self.assertIn("fix:", r.stderr)
                self.assertEqual([self.config(cli) for cli in FILES], [None, None, None])

    def test_rig_that_hangs_is_refused(self):
        self.rig("exec sleep 30")
        install = importlib.import_module("rig.mem.install")
        environ = {k: v for k, v in os.environ.items() if k != "RIG_MEM_BIN"}
        with (
            mock.patch.dict(os.environ, {**environ, "HOME": str(self.home)}, clear=True),
            mock.patch.object(install, "CHECK_TIMEOUT", 0.2),
            self.assertRaises(install.RigError),
        ):
            install.check_binary()

    def test_binary_that_the_key_cannot_find_is_refused(self):
        for name in ("bin/rig-dev", 'bin/a"b/rig', "bin/$x/rig"):
            with self.subTest(name):
                other = self.write(name, "#!/bin/sh\nexit 0\n")
                other.chmod(0o755)
                self.run_install("install", "codex", code=2, env={"RIG_MEM_BIN": str(other)})
                self.assertIsNone(self.config("codex"))

    def test_unknown_cli_name_is_refused(self):
        r = self.run_install("install", "cursor", code=2)
        self.assertIn("claude, codex, gemini", r.stderr)


class CheckTest(InstallCase):
    def trust(self, *positions):
        path = self.home.resolve() / FILES["codex"]
        self.write(
            ".codex/config.toml",
            "".join(
                f'[hooks.state."{path}:{position}"]\ntrusted_hash = "sha256:0"\n'
                for position in positions
            ),
        )

    def check(self, *args, code):
        return self.run_install("install", "--check", *args, code=code).stdout.splitlines()

    def test_check_names_a_missing_entry(self):
        self.run_install("install")
        self.trust("session_start:0:0", "user_prompt_submit:0:0", "pre_tool_use:0:0")
        self.assertEqual(self.check(code=0), [])
        config = self.config("codex")
        del config["hooks"]["PreToolUse"]
        self.seed("codex", config)
        before = (self.home / FILES["codex"]).read_bytes()
        self.assertEqual(self.check(code=1), ["codex PreToolUse: missing"])
        self.assertEqual((self.home / FILES["codex"]).read_bytes(), before)

    def test_check_names_a_changed_entry(self):
        self.run_install("install", "claude")
        config = self.config("claude")
        config["hooks"]["PreToolUse"][0]["matcher"] = "Bash"
        self.seed("claude", config)
        self.assertEqual(self.check("claude", code=1), ["claude PreToolUse: changed"])

    def test_check_names_an_entry_that_codex_does_not_trust(self):
        self.seed("codex")
        self.run_install("install", "codex")
        for name, positions, expected in (
            ("no file", None, ["SessionStart", "UserPromptSubmit", "PreToolUse"]),
            (
                "other positions",
                ("session_start:0:0", "user_prompt_submit:0:0", "pre_tool_use:0:0"),
                ["SessionStart", "PreToolUse"],
            ),
            (
                "our positions",
                ("session_start:2:0", "user_prompt_submit:0:0", "pre_tool_use:1:0"),
                [],
            ),
        ):
            with self.subTest(name):
                if positions:
                    self.trust(*positions)
                self.assertEqual(
                    self.check("codex", code=1 if expected else 0),
                    [f"codex {event}: not trusted" for event in expected],
                )

    def test_config_toml_that_cannot_be_parsed_is_not_trusted(self):
        self.run_install("install", "codex")
        for text in ("[hooks", "hooks = 1", "[hooks]\nstate = 1"):
            with self.subTest(text):
                self.write(".codex/config.toml", text)
                self.assertEqual(len(self.check("codex", code=1)), 3)

    def test_status_names_the_state_of_the_hooks(self):
        self.run_install("install", "claude", "codex")
        lines = self.run_install("status").stdout.splitlines()
        self.assertEqual(
            [line for line in lines if " hooks: " in line],
            ["claude hooks: installed", "codex hooks: not trusted", "gemini hooks: missing"],
        )


class UninstallTest(InstallCase):
    def test_uninstall_restores_the_other_hooks(self):
        empty = {"hooks": {"SessionStart": [], "Stop": []}}
        for name, start in (
            ("other groups", OTHERS),
            ("empty lists", empty),
            ("empty hooks", {"hooks": {}}),
            ("no hooks", {"model": "x"}),
            ("no file", None),
        ):
            with self.subTest(name):
                for cli, rel in FILES.items():
                    (self.home / rel).unlink(missing_ok=True)
                    if start is not None:
                        self.seed(cli, start)
                self.run_install("install")
                self.run_install("install")
                self.run_install("uninstall")
                self.assertEqual([self.config(cli) for cli in FILES], [start, start, start])

    def test_uninstall_does_not_move_the_groups_of_others(self):
        self.seed("codex", {"hooks": {}})
        self.run_install("install", "codex")
        config = self.config("codex")
        config["hooks"]["SessionStart"].append(group("later"))
        config["hooks"]["UserPromptSubmit"][0]["hooks"].append(
            {"type": "command", "command": "joined"}
        )
        self.seed("codex", config)
        self.run_install("uninstall")
        self.assertEqual(
            self.config("codex"),
            {
                "hooks": {
                    "SessionStart": [{"hooks": []}, group("later")],
                    "UserPromptSubmit": [
                        {
                            "hooks": [
                                {"type": "command", "command": "true"},
                                {"type": "command", "command": "joined"},
                            ]
                        }
                    ],
                }
            },
        )


class CommandTest(InstallCase):
    def test_hook_command_exits_0_with_an_old_rig(self):
        self.run_install("install")
        for name, body in (("old", "exit 2"), ("missing", None)):
            if body is None:
                (self.home / ".nix-profile/bin/rig").unlink()
            else:
                self.rig(body)
            for cli, events in WORDS.items():
                for event in events:
                    with self.subTest((name, cli, event)):
                        groups = (
                            (self.config(cli) or {}).get("hooks", {}).get(event, [group("false")])
                        )
                        r = subprocess.run(
                            ["sh", "-c", groups[-1]["hooks"][0]["command"]],
                            check=False,
                            capture_output=True,
                            text=True,
                            env={**os.environ, "HOME": str(self.home)},
                        )
                        self.assertEqual((r.returncode, r.stdout), (0, ""))


if __name__ == "__main__":
    unittest.main()
