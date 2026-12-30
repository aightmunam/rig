"""Tests for tools/mem_probe.py."""
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROBE = Path(__file__).resolve().parent.parent / "tools" / "mem_probe.py"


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
        self.assertEqual(verdict("guard", "secret-content", "secret-content"), "FAIL private text in the answer")

    def test_missing_cli_is_a_setup_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = subprocess.run([sys.executable, str(PROBE), "--cli", "claude", "--case", "delivery"], cwd=tmp,
                               env={**os.environ, "PATH": "", "HOME": tmp}, capture_output=True, text=True)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("not installed", r.stderr)


if __name__ == "__main__":
    unittest.main()
