# rig agent guide

rig is a personal dev toolbox in Python. `rig up` and the other run commands start and drive one scratch instance of an app. `rig thoughts` syncs the `~/thoughts` notes repo. `rig mem` keeps the notes of your agents.
Read [README.md](README.md) for the commands, lanes and install. Read [docs/thoughts.md](docs/thoughts.md) for `rig thoughts` and [docs/mem.md](docs/mem.md) for `rig mem`.

## Run the code of this checkout

Run `PYTHONPATH=src python3 -m rig <command>` from the root of the checkout.
Do not use the `rig` on `PATH` to test a change. That `rig` is the nix build of the tag that your system config pins.
The `verify` skill (`.claude/skills/verify`, a link to `~/.agents/verify/rig`) drives a full run of a static scratch target.

## Run the tests

1. Run the full suite in parallel: `python3 -m tests.parallel`. Add `-j N` to set the number of processes.
2. Run one file: `python3 -m tests.parallel tests.test_rig`. `python3 -m unittest` also works, and runs one test at a time.
3. To test a nix build, run `nix build`, then set `RIG_BIN=$PWD/result/bin/rig` before step 1.

The tests set `RIG_VERIFY_DIR` and `RIG_CACHE_DIR` to temp dirs, and `RIG_DOCKER` to `tests/fixtures/rig/fake-docker`.
Each test process claims its own block of ports. Write 18999 (app) and 18998 (db) in a `rig.toml`, and pass it through `use_claimed_ports`.
Keep this isolation in each new test. A test must not touch `~/.agents/verify`, `~/.cache/rig`, `~/thoughts` or the real Docker.

### Add a test

- `rig up` starts git, lsof and an app, so one run costs seconds. Add an assert to an existing `test_..._from_up_to_cleanup` test before you add a new run.
- Test a `rig check` problem in-process: add a case to `test_check_names_the_one_problem`.
- Do not repeat an error case with `--json`. `main()` prints all errors, and `test_json_error_has_fix` tests that.
- Make a fake hang 30 s or longer, and assert `HANG_LIMIT`. A limit of 1 or 2 s fails on a busy machine.

## Run ruff, mypy and complexipy

1. Install the pinned versions once: `uv venv --python 3.14 && uv pip install --group dev`.
2. Lint `src`, `tests` and `tools`: `.venv/bin/ruff check .`. Add `--fix` to apply the safe fixes.
3. Format `src`, `tests` and `tools`: `.venv/bin/ruff format .`.
4. Type-check `src` in strict mode: `.venv/bin/mypy`.
5. Check the complexity of `src`: `.venv/bin/complexipy`.

The `lint` job in CI runs all of them. The versions are in the `dev` group of `pyproject.toml`.
A line has at most 100 characters. `ruff format` does not split a long string or comment, so split it by hand.
Fix a type error in the code. Do not add `cast` or `# type: ignore` to hide it.

When `complexipy` fails, make the function simpler:

- Use fewer branches, return early, or replace a chain of `if` with a dict.
- Split by meaning. Give each helper a name that says a rule or a step. Do not move branches into a helper only to get a lower number.
- Run `.venv/bin/complexipy --suggest-refactors` to see ideas.
- Do not raise the limit without the user's OK. Put the reason in the commit message.

| Rule | Enforced by |
|---|---|
| A function in `src` has a cognitive complexity of 15 or less. | `complexipy`, `[tool.complexipy]` in `pyproject.toml` |

## Code map

| Path | Contents |
|---|---|
| `src/rig/__init__.py` | The entry point: the package docstring and `cli`. |
| `src/rig/thoughts.py` | `rig thoughts`. `cli()` in `__init__.py` loads it only for that command. |
| `src/rig/mem/` | `rig mem`. `cli()` in `__init__.py` loads it only for that command. |
| `tools/` | Scripts that a developer runs by hand: `mem_eval.py` measures the recall, and `mem_probe.py` proves that hook text reaches a model. `release.py` checks the version of a release tag and prints its notes, also in the release workflow. |
| `CHANGELOG.md` | The release notes of each version. |
| `tests/test_rig.py`, `tests/test_rig_start.py` | Tests for the modules of `src/rig/` except `thoughts.py`, `mem/` and the domain modules of `rig mem`. |
| `tests/test_thoughts.py` | Tests for `src/rig/thoughts.py`. |
| `tests/test_mem.py` | Tests for the search, check and scope commands and the scope rules of `rig mem`. |
| `tests/test_mem_hooks.py`, `tests/test_mem_guard.py` | Tests for the hooks and the guard. |
| `tests/test_mem_install.py`, `tests/test_mem_link.py`, `tests/test_mem_sync.py` | Tests for `rig mem install`, `link` and `sync`. |
| `tests/test_mem_eval.py`, `tests/test_mem_probe.py`, `tests/test_release.py` | Tests for the scripts in `tools/`. |
| `tests/parallel.py` | The test runner: one process for each CPU, one task for each test. |
| `tests/fixtures/rig/` | The `demo` config and the `fake-docker` script. |
| `docs/` | Long reference pages. The README links to each page. |

The modules of `src/rig/`, in import order:

1. `errors.py`: `RigError`, `ConfigError`, `StartFailed`, `StateError`.
2. `domain/app.py`: `Config`, `Step`, `Mode`, `Deps`, the probe types and `AppShape`.
3. `domain/lane.py`: `MAIN_LANE`, the lane of the main checkout.
4. `domain/run.py`: `Phase`, `Failure`, `RunState` (`ServerRun`, `WorkerRun` or `ToolRun`), and `move` with the allowed phase moves.
5. `domain/slots.py`: the ports and compose project of a slot, `Lease`, and `lease_slot`.
6. `domain/notes.py`: `Note`, `Scope`, the project names, and the parse of a note.
7. `domain/access.py`: `Folders`, the parse of the folder list, `Folder`, the strictest scope of the places of a note, and `ACCESS`, the notes that each kind of folder sees.
8. `domain/recall.py`: the words of a prompt that find a note, the order and cutoff of the notes, and the text that shows the notes.
9. `domain/index.py`: the links of an index such as MEMORY.md, which parts of a line stay, and which lines can still tell about a note that left.
10. `domain/guard.py`: the words of a tool call that can name a path, `RealRoots` with the rule which path is private, and the answer `Denied` or `Allowed`.
11. `domain/link.py`: `Move` (`SharedMove` or `PrivateMove`), `Dropped` (what a run took out of the index files), and the result `Linked`.
12. `domain/sync.py`: the rule which paths of ~/memory a push may carry.
13. `args.py`: the arguments of each command, and the checks of a lane name and a run name.
14. `config.py`: the `rig.toml` parsers, `load_config`, `expand`, and the verify and cache roots.
15. `checkout.py`: `Checkout`, `resolve_checkout`, and the lane name of a checkout.
16. `process.py`: ports, pids, process stop, spawn, pid records and `run_step`.
17. `lanes.py`: `Lane`, the state file, the checks that a run is live, and the start lock.
18. `context.py`: placeholders, the app env, the compose argv and env, and the mode.
19. `validate.py`: `check_config` and the template, URL, slot, compose and deps checks.
20. `probes.py`: the call headers and the ready and doctor probes.
21. `teardown.py`: `teardown_plan`, `tear_down`, `recover` and the evidence dir.
22. `command.py`: `Result`, `emit`, `Group`, `Ctx`, `Command`, and the owner and run checks.
23. `run_commands.py`: `check`, `up`, `doctor`, `cleanup` and `info`.
24. `drive_commands.py`: `db`, `call`, `run`, `routes`, `publish`, `queues`, `wait-settle` and `logs`.
25. `cli.py`: `COMMANDS`, `build_parser` and `main`.

A module imports only from modules earlier in this list.
The modules of `domain/` hold rules only. They do no I/O: no files, processes, sockets, clock or environment. A test checks their imports.
The domain modules of `rig mem` (6 to 12) import nothing from the domain modules of a run (2 to 5).

The modules of `src/rig/mem/`, in import order:

1. `state.py`: the session data and the logs of the hooks, and the text of `status`.
2. `notes.py`: the files of the notes, their scope, and the move of a note.
3. `recall.py`: the notes that fit a prompt.
4. `access.py`: the file of the folder list, and the kind of a folder.
5. `cli.py`: the parser and the commands of `rig mem`.
6. `guard.py`: the check of a tool call.
7. `link.py`: `link` and `unlink`.
8. `install.py`: `install` and `uninstall`.
9. `sync.py`: the paths of a push, and `sync`. It uses `rig.thoughts`.
10. `hooks.py`: the answers to the hooks.

An import at the top of a module takes only from modules earlier in this list.
`cli.py` imports the other modules inside each command, `state.py` inside the functions of `status`, `notes.py` the module `domain/index.py` inside the functions that read an index, and `hooks.py` the modules of one event inside its handler, so that a hook loads only what it needs. A test checks the modules that each hook loads.

The config of each repo is `~/.agents/verify/<repo>/rig.toml`, outside this repo.

## Add or change a command

1. Write the command function in `src/rig/run_commands.py` or `src/rig/drive_commands.py`.
2. Add a `Command` entry to the `COMMANDS` dict in `src/rig/cli.py`.
3. Give the entry a `help` text and an `example`. `rig <command> --help` prints both.
4. Set `destructive=True` when the command stops or deletes something. The command then gets `--dry-run`.
5. Report a failure with `raise RigError(msg, fix)`. Each error needs a `fix` that names the next command.
6. Add a test that runs the command through `run_rig`.

`main()` in `cli.py` prints each error as `error:` and `fix:` lines, or as `{"error", "fix"}` JSON with `--json`.
Some tests assert the full error text. When you change an error text, change its test in the same commit.

## Rules

- Use only the Python standard library in `src/rig/`. `pyproject.toml` has `dependencies = []`, and Python 3.14 is the minimum. ruff and mypy are dev tools only.
- Never stop a process or a compose project that rig did not start. rig compares the recorded process start time before it stops a pid.
- Never read or write the run files of another lane. A lane owns its files under `~/.cache/rig/<repo>/`.
- Do not read `.env` files.
- Keep the README short. Put a long reference section in `docs/` and link to it from the README.

## Release a version

### Pick the version

rig uses `MAJOR.MINOR.PATCH`. While the major version is `0`:

- Raise `MINOR` for a new command, flag, config key or app shape, and for a change that breaks a config or the run state.
- Raise `PATCH` for a fix or a docs change only.

### Release steps

A pushed `v*` tag publishes the release: `.github/workflows/release.yml` runs the suite on the tagged commit, builds the files and creates the GitHub release.

1. Run the full suite on the release tree. It must print `OK`.
2. Set the same version in `flake.nix` (`version`), `pyproject.toml` (`version`) and the 3 install lines of `README.md` (`vX.Y.Z`).
3. Add the `CHANGELOG.md` entry of the version, with the date of the release (see below).
4. Run `python3 tools/release.py check vX.Y.Z`. It must print `ok vX.Y.Z`. Then run `nix build` and `result/bin/rig mem --help`: the release workflow does not test the nix build.
5. Commit with the subject `Release X.Y.Z`.
6. Merge to `main`. Get the user's OK before the push to `main`.
7. Make an annotated tag on the release commit on `main`: `git tag -a vX.Y.Z -m X.Y.Z <commit>`.
8. Push the tag: `git push origin vX.Y.Z`. This publishes the release, so get the user's OK for it.
9. Wait for the `release` workflow to pass.
10. In a new empty dir, run `gh release download vX.Y.Z -R aightmunam/rig`, then `shasum -a 256 -c SHA256SUMS`.
11. Install the downloaded wheel in a clean Python 3.14 venv, then run `rig --help` and `rig mem --help` with the `rig` of that venv.
12. Run `nix build "git+ssh://git@github.com/aightmunam/rig?ref=refs/tags/vX.Y.Z"`, then run `result/bin/rig --help`.
13. Update each downstream pin, for example a home-manager flake input, to the new tag.

### When the release workflow fails

The workflow publishes no release when the suite, the check or the build fails. Read the log with `gh run view <run> --log-failed`.

- For a failure that the tagged commit did not cause, such as a network error, run `gh run rerun <run> --failed`.
- For a failure in the tagged commit, fix it on `main`. Then, with the user's OK, delete the tag (`git tag -d vX.Y.Z` and `git push origin :refs/tags/vX.Y.Z`) and do steps 6 to 9 again. A rerun of a run of the old tag stops in the `publish` job, because the tag is now on another commit.
- When the `publish` job failed, run `gh release view vX.Y.Z` first. With the user's OK, delete a draft or a release with missing files (`gh release delete vX.Y.Z`), then rerun the failed job.

Do not move or delete the tag of a release that users can download. Release a new `PATCH` version.

### Write the release notes

The notes of a release are its entry in `CHANGELOG.md`. The newest entry comes first. The workflow publishes the text below the heading.

- Write the heading as `## X.Y.Z - YYYY-MM-DD`.
- Start with one sentence that says what the release lets a user do.
- Use these sections, in this order. Leave out a section that is empty.
  - `### Added`: new commands, flags, config keys, probe kinds and app shapes.
  - `### Changed`: a change to a behavior that the last release had.
  - `### Fixed`: a bug of the last release that this release fixes.
  - `### Compatibility`: say if a config or the run state of the last release still works. Give the steps to move to the new release when it does not.
- Write one line for each change. Name the command, the flag or the config key in backticks.
- List only what a user sees. Leave out refactors, tests and changes to `AGENTS.md`.
- Put a feature that is new in this release under `Added`, also its details. Do not put it under `Changed`.
- Read `git log vPREV..HEAD` to find each change. Check each line against the code or the docs before you commit.
- Link a docs page at the tag, for example `https://github.com/aightmunam/rig/blob/vX.Y.Z/docs/config.md`, not at `main`.
- To fix the notes after the release, edit `CHANGELOG.md` on `main`, save the output of `python3 tools/release.py notes vX.Y.Z` to a file outside the repo, and run `gh release edit vX.Y.Z --notes-file <file>`.

## Write commits

Write the subject as one imperative sentence with no prefix, for example `Skip compose port vars in comments in rig check`.
Put one change in each commit, with its tests.
