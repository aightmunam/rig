"""Tests for the start of rig: what a help command loads, and what it prints."""

import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
COMMANDS = (
    "up",
    "doctor",
    "cleanup",
    "check",
    "info",
    "routes",
    "db",
    "call",
    "run",
    "publish",
    "wait-settle",
    "logs",
    "queues",
)
LATE_MODULES = {"rig.run_commands", "rig.drive_commands", "http.client", "ssl"}

HELP = {
    "": r"""usage: rig [-h] <command> ...

Personal dev toolbox: verify runs of an app, a worker or a tool, the thoughts repo and agent notes.

The config is <verify root>/<repo>/rig.toml, where <repo> is the name of the main checkout.
Add --json to any command for machine-readable output.

positional arguments:
  <command>

options:
  -h, --help  show this help message and exit

Health and cleanup:
  up           Start the scratch services and the app, then wait until it is ready.
  doctor       Check that the running app answers its doctor probes.
  cleanup      Stop the app and the scratch services. Keep the evidence.
  check        Validate rig.toml: keys, placeholders and local hosts only.

Inspection:
  info         Show the checkout, the run state, the ports and the evidence dir.
  routes       List the HTTP routes from the OpenAPI document.
  db           Run SQL in the scratch database service. Reads and writes.

Interaction:
  call         Send an HTTP request to the running app and record it as proof. """
    r"""Secret-named headers are masked; bodies are stored in clear.
  run          Run a command in the lane env of the running run and record it as proof.
  publish      Publish one message to the scratch broker.
  wait-settle  Wait until the watched queues are empty.

Streaming:
  logs         Print the app log of the current run.
  queues       List the broker queues and their message counts.

Notes:
  thoughts     Link, sync and check the ~/thoughts notes repo.
  mem          Search and keep the notes of your agents.

Run 'rig <command> --help' for the options and an example.
""",
    "up": r"""usage: rig up [-h] [--json] [--lane LANE] [--dry-run] [--mode MODE]
              [--run RUN]

Start the scratch services and the app, then wait until it is ready.

options:
  -h, --help   show this help message and exit
  --json       print machine-readable JSON
  --lane LANE  the run identity (default: main in the main checkout, else
               git's worktree id, which is the worktree dir name with a number
               added when two worktrees share a dir name; rig info lane prints
               it)
  --dry-run    print what would run, and run nothing
  --mode MODE  the mode from rig.toml (default: default_mode)
  --run RUN    the evidence dir name (default: a timestamp)

Example:
  rig up --mode real --run login
""",
    "doctor": r"""usage: rig doctor [-h] [--json] [--lane LANE]

Check that the running app answers its doctor probes.

options:
  -h, --help   show this help message and exit
  --json       print machine-readable JSON
  --lane LANE  the run identity (default: main in the main checkout, else
               git's worktree id, which is the worktree dir name with a number
               added when two worktrees share a dir name; rig info lane prints
               it)

Example:
  rig doctor
""",
    "cleanup": r"""usage: rig cleanup [-h] [--json] [--lane LANE] [--dry-run]

Stop the app and the scratch services. Keep the evidence.

options:
  -h, --help   show this help message and exit
  --json       print machine-readable JSON
  --lane LANE  the run identity (default: main in the main checkout, else
               git's worktree id, which is the worktree dir name with a number
               added when two worktrees share a dir name; rig info lane prints
               it)
  --dry-run    print what would run, and run nothing

Example:
  rig cleanup
""",
    "check": r"""usage: rig check [-h] [--json] [--lane LANE]

Validate rig.toml: keys, placeholders and local hosts only.

options:
  -h, --help   show this help message and exit
  --json       print machine-readable JSON
  --lane LANE  the run identity (default: main in the main checkout, else
               git's worktree id, which is the worktree dir name with a number
               added when two worktrees share a dir name; rig info lane prints
               it)

Example:
  rig check
""",
    "info": r"""usage: rig info [-h] [--json] [--lane LANE] [field]

Show the checkout, the run state, the ports and the evidence dir.

positional arguments:
  field        print only this field, for example evidence

options:
  -h, --help   show this help message and exit
  --json       print machine-readable JSON
  --lane LANE  the run identity (default: main in the main checkout, else
               git's worktree id, which is the worktree dir name with a number
               added when two worktrees share a dir name; rig info lane prints
               it)

Example:
  rig info evidence
""",
    "routes": r"""usage: rig routes [-h] [--json] [--lane LANE] [--grep GREP]

List the HTTP routes from the OpenAPI document.

options:
  -h, --help   show this help message and exit
  --json       print machine-readable JSON
  --lane LANE  the run identity (default: main in the main checkout, else
               git's worktree id, which is the worktree dir name with a number
               added when two worktrees share a dir name; rig info lane prints
               it)
  --grep GREP  print only routes that contain this text

Example:
  rig routes --grep items
""",
    "db": r"""usage: rig db [-h] [--json] [--lane LANE] [--dry-run] [--proof PROOF] sql

Run SQL in the scratch database service. Reads and writes.

positional arguments:
  sql            the SQL, passed as the last argument of the db step

options:
  -h, --help     show this help message and exit
  --json         print machine-readable JSON
  --lane LANE    the run identity (default: main in the main checkout, else
                 git's worktree id, which is the worktree dir name with a
                 number added when two worktrees share a dir name; rig info
                 lane prints it)
  --dry-run      print what would run, and run nothing
  --proof PROOF  append the SQL and its output to evidence/<run>/<proof>.txt

Example:
  rig db 'select 1' --proof seed
""",
    "call": r"""usage: rig call [-h] [--json] [--lane LANE] [--dry-run] [-H HEADER]
                proof method path [body]

Send an HTTP request to the running app and record it as proof. """
    r"""Secret-named headers are masked; bodies are stored in clear.

positional arguments:
  proof                append the exchange to evidence/<run>/<proof>.txt
  method               the HTTP method, for example GET
  path                 the path after the base URL, for example /items
  body                 the request body, sent as application/json

options:
  -h, --help           show this help message and exit
  --json               print machine-readable JSON
  --lane LANE          the run identity (default: main in the main checkout,
                       else git's worktree id, which is the worktree dir name
                       with a number added when two worktrees share a dir
                       name; rig info lane prints it)
  --dry-run            print what would run, and run nothing
  -H, --header HEADER  an extra 'Name: value' header

Example:
  rig call items POST /items '{"name": "a"}' -H 'X-Trace: 1'
""",
    "run": r"""usage: rig run [-h] [--json] [--lane LANE] [--dry-run] [--cwd CWD]
               [--timeout TIMEOUT]
               proof argv [argv ...]

Run a command in the lane env of the running run and record it as proof.

positional arguments:
  proof              append the command and its output to
                     evidence/<run>/<proof>.txt
  argv               the command, after --

options:
  -h, --help         show this help message and exit
  --json             print machine-readable JSON
  --lane LANE        the run identity (default: main in the main checkout,
                     else git's worktree id, which is the worktree dir name
                     with a number added when two worktrees share a dir name;
                     rig info lane prints it)
  --dry-run          print what would run, and run nothing
  --cwd CWD          the working dir; placeholders expand (default: {tree})
  --timeout TIMEOUT  stop the command after this many seconds (default: 600)

Example:
  rig run seed -- python3 manage.py seed
""",
    "publish": r"""usage: rig publish [-h] [--json] [--lane LANE] [--dry-run] [--proof PROOF]
                   file

Publish one message to the scratch broker.

positional arguments:
  file           the message payload file

options:
  -h, --help     show this help message and exit
  --json         print machine-readable JSON
  --lane LANE    the run identity (default: main in the main checkout, else
                 git's worktree id, which is the worktree dir name with a
                 number added when two worktrees share a dir name; rig info
                 lane prints it)
  --dry-run      print what would run, and run nothing
  --proof PROOF  append the payload to the proof file

Example:
  rig publish payload.json --proof ev
""",
    "wait-settle": r"""usage: rig wait-settle [-h] [--json] [--lane LANE] [--timeout TIMEOUT]

Wait until the watched queues are empty.

options:
  -h, --help         show this help message and exit
  --json             print machine-readable JSON
  --lane LANE        the run identity (default: main in the main checkout,
                     else git's worktree id, which is the worktree dir name
                     with a number added when two worktrees share a dir name;
                     rig info lane prints it)
  --timeout TIMEOUT  seconds to wait (default: settle_timeout in rig.toml)

Example:
  rig wait-settle
""",
    "logs": r"""usage: rig logs [-h] [--json] [--lane LANE] [--lines LINES] [--grep GREP]

Print the app log of the current run.

options:
  -h, --help     show this help message and exit
  --json         print machine-readable JSON
  --lane LANE    the run identity (default: main in the main checkout, else
                 git's worktree id, which is the worktree dir name with a
                 number added when two worktrees share a dir name; rig info
                 lane prints it)
  --lines LINES  number of tail lines (default: 50)
  --grep GREP    print only tail lines that contain this text

Example:
  rig logs --grep error
""",
    "queues": r"""usage: rig queues [-h] [--json] [--lane LANE]

List the broker queues and their message counts.

options:
  -h, --help   show this help message and exit
  --json       print machine-readable JSON
  --lane LANE  the run identity (default: main in the main checkout, else
               git's worktree id, which is the worktree dir name with a number
               added when two worktrees share a dir name; rig info lane prints
               it)

Example:
  rig queues
""",
    "thoughts": r"""usage: rig thoughts [-h] <command> ...

Link, sync and check the ~/thoughts notes repo.

positional arguments:
  <command>
    sync      Commit, merge and push the ~/thoughts repo.
    init      Link the thoughts/ folder of this checkout to ~/thoughts.
    status    Check the links of this checkout and the last sync.

options:
  -h, --help  show this help message and exit
""",
}


class StartTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(tmp.name)
        self.addCleanup(tmp.cleanup)
        self.env = {k: v for k, v in os.environ.items() if k not in ("FORCE_COLOR", "PYTHONPATH")}
        self.env.update(HOME=str(self.tmp), COLUMNS="80", NO_COLOR="1", PYTHON_COLORS="0")

    def run_python(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, *args],
            check=False,
            cwd=self.tmp,
            env={**self.env, "PYTHONPATH": str(SRC)},
            capture_output=True,
            text=True,
        )

    def run_rig(self, *args: str) -> subprocess.CompletedProcess:
        if "RIG_BIN" not in os.environ:
            return self.run_python("-m", "rig", *args)
        return subprocess.run(
            [*shlex.split(os.environ["RIG_BIN"]), *args],
            check=False,
            cwd=self.tmp,
            env=self.env,
            capture_output=True,
            text=True,
        )

    def test_help_does_not_load_the_run_modules(self):
        for words in [(), *((name,) for name in COMMANDS), ("thoughts",), ("mem",)]:
            with self.subTest(words=words):
                r = self.run_python("-X", "importtime", "-m", "rig", *words, "--help")
                self.assertEqual(r.returncode, 0, r.stderr)
                loaded = {line.rsplit("|", 1)[-1].strip() for line in r.stderr.splitlines()}
                self.assertEqual(loaded & LATE_MODULES, set())

    def test_help_text_is_unchanged(self):
        for name, text in HELP.items():
            with self.subTest(command=name):
                r = self.run_rig(*name.split(), "--help")
                self.assertEqual(r.stdout, text, r.stderr)

    def test_unknown_mem_word_is_an_error(self):
        r = self.run_rig("mem", "nonsense")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("usage: rig mem", r.stderr)


if __name__ == "__main__":
    unittest.main()
