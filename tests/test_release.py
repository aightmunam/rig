"""Tests for tools/release.py."""

import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "release.py"

README = """# demo
pipx install git+https://github.com/someone/rig@v{0}
nix profile install github:someone/rig/v{1}
Add the input `rig.url = "github:someone/rig/v{2}";`, see https://github.com/someone/rig/blob/main/x.md
"""
CHANGELOG = """# Changelog

## 10.5.0 - 2030-03-01

Ten.

## 0.5.01 - 2030-02-02

Padded.

## 0.5.0 - 2030-02-01

Five.

### Added

- A thing.

## 0.4.0 - 2030-01-01
"""


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "tools").mkdir()
        shutil.copy(TOOL, self.root / "tools")
        self.write("pyproject.toml", '[project]\nversion = "0.5.0"\n')
        self.write("flake.nix", '{\n  version = "0.5.0";\n}\n')
        self.write("README.md", README.format(*["0.5.0"] * 3))
        self.write("CHANGELOG.md", CHANGELOG)

    def write(self, name: str, text: str) -> None:
        (self.root / name).write_text(text, encoding="utf-8")

    def release(self, command: str, tag: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(self.root / "tools" / "release.py"), command, tag],
            check=False,
            cwd=tempfile.gettempdir(),
            capture_output=True,
            text=True,
        )

    def assert_differs(self, tag: str, *names: str) -> None:
        r = self.release("check", tag)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        named = [line.split(":")[1].strip() for line in r.stderr.splitlines()]
        self.assertEqual(named, list(names), r.stderr)

    def test_check_passes_when_each_file_has_the_version(self):
        r = self.release("check", "v0.5.0")
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "ok v0.5.0\n", ""))

    def test_check_names_each_file_that_differs(self):
        self.assert_differs("v0.4.0", "pyproject.toml", "flake.nix", "README.md", "CHANGELOG.md")

    def test_check_names_pyproject(self):
        self.write("pyproject.toml", '[project]\nversion = "0.5.1"\n')
        self.assert_differs("v0.5.0", "pyproject.toml")

    def test_check_needs_exactly_one_flake_version(self):
        for text in ('version = "0.5.1";\n', 'version = "0.5.0";\nversion = "0.5.0";\n', "{ }\n"):
            with self.subTest(text=text):
                self.write("flake.nix", text)
                self.assert_differs("v0.5.0", "flake.nix")

    def test_check_needs_the_version_in_each_install_line(self):
        for stale in range(3):
            with self.subTest(line=stale):
                self.write(
                    "README.md",
                    README.format(*["0.4.0" if i == stale else "0.5.0" for i in range(3)]),
                )
                self.assert_differs("v0.5.0", "README.md")
        self.write("README.md", "github:someone/rig/v0.5.0\n")
        self.assert_differs("v0.5.0", "README.md")

    def test_check_names_a_file_that_it_cannot_read(self):
        (self.root / "flake.nix").unlink()
        self.write("pyproject.toml", "[project]\n")
        self.assert_differs("v0.5.0", "pyproject.toml", "flake.nix")

    def test_notes_prints_the_entry_of_that_version_only(self):
        r = self.release("notes", "v0.5.0")
        self.assertEqual(
            (r.returncode, r.stdout), (0, "Five.\n\n### Added\n\n- A thing.\n"), r.stderr
        )

    def test_notes_fails_for_a_missing_or_empty_entry(self):
        for tag in ("v0.5.1", "v0.4.0", "v5.0.0", "v0.5.010"):
            with self.subTest(tag=tag):
                r = self.release("notes", tag)
                self.assertEqual((r.returncode, r.stdout), (1, ""))
                self.assertIn("CHANGELOG.md", r.stderr)

    def test_a_heading_without_a_date_is_no_entry(self):
        self.write("CHANGELOG.md", "## 0.5.0\n\nFive.\n")
        self.assert_differs("v0.5.0", "CHANGELOG.md")

    def test_a_tag_of_another_shape_fails(self):
        for tag in ("0.5.0", "v0.5", "v0.5.0-rc1"):
            with self.subTest(tag=tag):
                for command in ("check", "notes"):
                    r = self.release(command, tag)
                    self.assertEqual(r.returncode, 1)
                    self.assertIn("vX.Y.Z", r.stderr)

    def test_this_checkout_passes_for_its_version(self):
        version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"][
            "version"
        ]
        r = subprocess.run(
            [sys.executable, str(TOOL), "check", f"v{version}"],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
