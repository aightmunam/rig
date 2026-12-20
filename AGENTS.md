# rig agent guide

rig is a personal dev toolbox in Python. `rig up` and the other run commands start and drive one scratch instance of an app. `rig thoughts` syncs the `~/thoughts` notes repo.
Read [README.md](README.md) for the commands, lanes and install. Read [docs/thoughts.md](docs/thoughts.md) for `rig thoughts`.

## Run the code of this checkout

Run `PYTHONPATH=src python3 -m rig <command>` from the root of the checkout.
Do not use the `rig` on `PATH` to test a change. That `rig` is the nix build of the tag that your system config pins.
The `verify` skill (`.claude/skills/verify`, a link to `~/.agents/verify/rig`) drives a full run of a static scratch target.

## Run the tests

1. Run the full suite: `python3 -m unittest discover -s tests -t . -v`.
2. Run one file: `python3 -m unittest tests.test_rig -v`.
3. To test a nix build, run `nix build`, then set `RIG_BIN=$PWD/result/bin/rig` before step 1.

The tests set `RIG_VERIFY_DIR` and `RIG_CACHE_DIR` to temp dirs, and `RIG_DOCKER` to `tests/fixtures/rig/fake-docker`.
Keep this isolation in each new test. A test must not touch `~/.agents/verify`, `~/.cache/rig`, `~/thoughts` or the real Docker.

## Code map

| Path | Contents |
|---|---|
| `src/rig/__init__.py` | All commands except `thoughts`: config load, lanes, slots, run state, probes, CLI. |
| `src/rig/thoughts.py` | `rig thoughts`. `main()` in `__init__.py` loads it only for that command. |
| `tests/test_rig.py` | Tests for `src/rig/__init__.py`. |
| `tests/test_thoughts.py` | Tests for `src/rig/thoughts.py`. |
| `tests/fixtures/rig/` | The `demo` config and the `fake-docker` script. |
| `docs/` | Long reference pages. The README links to each page. |

The config of each repo is `~/.agents/verify/<repo>/rig.toml`, outside this repo.

## Add or change a command

1. Add a `Command` entry to the `COMMANDS` dict in `src/rig/__init__.py`.
2. Give the entry a `help` text and an `example`. `rig <command> --help` prints both.
3. Set `destructive=True` when the command stops or deletes something. The command then gets `--dry-run`.
4. Report a failure with `raise RigError(msg, fix)`. Each error needs a `fix` that names the next command.
5. Add a test that runs the command through `run_rig`.

`main()` prints each error as `error:` and `fix:` lines, or as `{"error", "fix"}` JSON with `--json`.
Some tests assert the full error text. When you change an error text, change its test in the same commit.

## Rules

- Use only the Python standard library. `pyproject.toml` has `dependencies = []`, and Python 3.11 is the minimum.
- Never stop a process or a compose project that rig did not start. rig compares the recorded process start time before it stops a pid.
- Never read or write the run files of another lane. A lane owns its files under `~/.cache/rig/<repo>/`.
- Do not read `.env` files.
- Keep the README short. Put a long reference section in `docs/` and link to it from the README.

## Release a version

1. Set the same version in `flake.nix` (`version`) and `pyproject.toml` (`version`).
2. Commit with the subject `Release X.Y.Z`.
3. Tag the commit `vX.Y.Z`, then push `main` and the tag. Get the user's OK before the push to `main`.
4. Update each downstream pin, for example a home-manager flake input, to the new tag.

## Write commits

Write the subject as one imperative sentence with no prefix, for example `Skip compose port vars in comments in rig check`.
Put one change in each commit, with its tests.
