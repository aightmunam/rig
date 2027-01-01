# Changelog

Each entry says what a user of rig sees. rig uses `MAJOR.MINOR.PATCH` versions.

## 0.6.0 - 2027-01-02

The prompt hook of `rig mem` shows notes again when you have many of them, and `rig cleanup` and `rig up` leave alone what rig did not start.

### Changed

- `rig check` and `rig up` reject more mistakes in `rig.toml`. See Compatibility for the list.
- `rig up` stops when the compose project has containers that rig did not start, and prints the `down` command. It also stops when Docker cannot inspect the project or cannot remove the containers of an earlier run.
- `rig cleanup` without a run state leaves a compose project alone when rig has no record that this lane started it.
- `rig cleanup` does not stop a process group whose first process exited. It cleans the rest, then fails and prints the processes and the `kill` command.
- `rig cleanup` does not stop a recorded process when rig could not read its start time.
- `rig call` and the `url` probes refuse a redirect to a host that is not `127.0.0.1` or `localhost`.
- `rig db` runs in `db.cwd`, which 0.5.0 ignored. The default is `{skill}`.
- `rig wait-settle` fails when `settle_queues` is empty, and when `--timeout` is `0`.
- A submodule and a worktree of a bare clone use the name of their own git dir as the repo name.
- `--lane` accepts the names `latest` and `lanes`.

### Fixed

- The prompt hook of `rig mem` no longer hits its time limit on many notes. On 263 notes, the median time went from about 380 ms to 107 ms.
- `rig cleanup` stops the app also after a change of the time zone, and when the app left its port or `state.json` is not readable.
- rig ignores the repo that a git hook sets in the environment. In 0.5.0, `rig thoughts sync` in a git hook could push the notes to the repo of that hook.
- `rig thoughts sync` never overwrites a `.conflict` copy. It aborts the merge when it cannot write the copy.
- `rig thoughts sync` keeps the ssh command that you set for git, and keeps both links when two sides change a symlink.
- `rig thoughts init` keeps a note that is saved while it runs, and finds the main checkout of a submodule.
- A probe that gets no answer now fails, also with an empty `contains`. When two probes share a name, rig reports the one that fails.
- A failed `cmd` probe shows the error output of its command.
- `rig up` gives `docker compose up` the time that `ready.timeout` allows.
- `{mode}` and `{evidence}` have the value of the run in `base_url`, in the `deps` steps, and in `rig db`, `rig routes` and `rig run --dry-run`.
- `rig queues` and `rig wait-settle` pass the `VERIFY_<KEY>_PORT` variables to compose.
- `rig call --json` keeps each value of a repeated header.
- `rig check` accepts a URL with no host, such as `sqlite:///x.db`, and a value that holds `{skill}` inside a longer string.
- Output that is not UTF-8 no longer breaks `rig db`, `rig publish`, `rig queues`, a `cmd` probe or `deps.check`.
- The `fix:` line of an error names the lane, so the command does not act on another lane.
- rig exits quietly when the reader of its output stops early, as `head` does.

### Compatibility

0.6.0 rejects these values, which 0.5.0 accepted. Run `rig check` in each repo after the update:

- A port outside `1` to `65535` with `max_runs = 1`. With more lanes, 0.5.0 rejected it too.
- A `ready.timeout` below `0`, or a `settle_timeout` below `1`.
- An empty command: `cmd` of a step, `cmd` or `host_cmd` of a probe, or `call.header_cmd`.
- A setup step whose `name` holds a `/`.
- An `openapi` path that does not start with `/`, when `base_url` has no path.
- A placeholder in `compose.file`. 0.5.0 accepted it in `rig check` and did not expand it in `rig up`.
- A `cmd` probe when `compose.project` is empty.
- A Postgres URL that names a driver, such as `postgresql+asyncpg://`, and has a second host or a `host=` that is not local.

Two more configs can need a change:

- For a submodule or a worktree of a bare clone, rename the folder in `~/.agents/verify` to the new repo name. `rig check` prints the path that it expects.
- When your `db` step sets a `cwd`, check that the folder exists, because `rig db` now uses it.

0.6.0 reads the run state of 0.5.0, and can check and clean up a run that 0.5.0 started. 0.5.0 cannot always stop a run that 0.6.0 started, so run `rig cleanup` before you go back. Containers of a 0.5.0 run that has no state left are not removed: stop them with the command that `rig up` prints.

See [docs/config.md](https://github.com/aightmunam/rig/blob/v0.6.0/docs/config.md) and [docs/lanes.md](https://github.com/aightmunam/rig/blob/v0.6.0/docs/lanes.md).

## 0.5.0 - 2026-12-31

`rig mem` searches and checks the notes of your agents and your `~/thoughts` pages, and hooks them into your agent CLIs.

### Added

- `rig mem search` ranks the notes and pages that match your words. `-n` sets how many it prints.
- `rig mem check` lists notes that name a missing path or have no index line. It also lists each Confluence page in `~/thoughts/global/*/page-map.md` that was edited after its "Checked" date. To read the date of the last edit, it needs the helper `~/.agents/bin/atl`.
- `rig mem scope <note> shared|private` moves a note between the shared and the private side of `~/memory`.
- A folder list, `~/memory/private/folders.txt`, sets what is `shared`, `private`, `scratch` or `exclude`. It decides which notes each folder sees.
- `rig mem install` adds hooks to Claude, Codex and Gemini, and `rig mem uninstall` removes them. `--check` changes nothing.
- The hooks give a session your profile, `~/memory/profile.md`, and at most 3 notes that fit a prompt. `RIG_MEM_OFF=1` turns both off.
- For Claude and Codex, a hook denies a tool call that names a private path in a folder that sees shared notes only. It stops accidents and is not a sandbox.
- `rig mem link` moves the note folders of Claude to `~/memory` and leaves links. `rig mem unlink` puts them back.
- `rig mem sync` pushes and pulls the shared notes and the profile with a git repo of yours. It refuses to push private paths.
- `rig mem status` shows the state of the folder list, the profile, the links, the sync and the hooks.
- The hooks run `~/.nix-profile/bin/rig`. When your `rig` is at another place, for example after `pipx`, set `RIG_MEM_BIN` to its path.
- From this release on, each GitHub release has a wheel, a source archive and a `SHA256SUMS` file.

See [docs/mem.md](https://github.com/aightmunam/rig/blob/v0.5.0/docs/mem.md).

### Changed

- `rig up` checks the `ready` probes more often in the first seconds, so an app that starts fast is ready sooner.
- `rig up` now watches a worker for 0.5 seconds after its `ready` probes pass, and fails when the worker exits in that time. 0.4.0 checked the worker one time, up to 1 second after its ready text. So a worker that exits more than 0.5 seconds after its ready text could fail `rig up` in 0.4.0, and can now pass. `rig doctor` still finds that it stopped.

### Fixed

- An empty `compose.project` now means no compose. `rig up` of 0.4.0 ran `docker compose` with an empty project name.

### Compatibility

A 0.4.0 config and the run state of 0.4.0 work with no change. `rig mem` adds no hook until you run `rig mem install`.

rig now checks that git is 2.31 or newer. 0.4.0 did not check it: with an older git it failed in a main checkout with a wrong error, but worked in a linked worktree. Now each command except `rig mem` and `rig thoughts` stops with an error that asks for git 2.31 or newer. It also stops when the path of the checkout contains a newline.

## 0.4.0 - 2026-12-21

rig now runs apps that do not listen on a port, configs with no app, and one-off commands in the lane env.

### Added

- `rig run <proof> -- <command>` runs a command in the lane env and adds the command and its output to `evidence/<run>/<proof>.txt`. It returns the exit code of the command.
- An app with no port runs as a worker. Its `ready` probe can be a new `log` probe, which waits for a line in `app.log`.
- A config with no `app` is a tool config. `rig up` starts the compose services and runs the setup steps, and `rig run` runs the tool.
- `host_cmd` probes run a command on the host in the app env.
- When the command of `rig run` exits, rig stops the processes that it left in its process group.
- `rig run` keeps output that is not UTF-8, and it gives the shell exit code (128 + n) for a command that a signal stopped.
- A `host_cmd` probe gets no stdin, and rig stops its process group on a timeout.

### Compatibility

A server config of 0.3.1 works with no change. The run state that 0.4.0 writes for a server run is still readable by 0.3.1.

See [docs/config.md](https://github.com/aightmunam/rig/blob/v0.4.0/docs/config.md#app-shapes) for the app shapes.

## 0.3.1 - 2026-12-21

rig is now easier to rely on: it hides secret headers, bounds its waits and stops the whole app.

### Added

- rig has the MIT license.

### Changed

- `rig call` masks each header whose name has `auth`, `token`, `key`, `secret` or `cookie`, in its output and in the proof file.
- `rig cleanup` stops the whole process group of the app, not only the app process.
- `rig up` now also runs the parallel-run checks of `rig check`, such as for a fixed host port in the compose file.
- The compose commands of `rig up` and `rig cleanup`, `call.header_cmd` and the `cmd` probes of `rig doctor` have timeouts.
- Only your user can read the cache dir of each repo and the log dir of `rig thoughts`.

### Fixed

- `rig cleanup` holds the start lock until it ends, so `rig up` cannot start in the lane during a cleanup.
- `rig cleanup` also stops an app whose pid is missing from the run state.
- A bad HTTP response is a failing probe, not a crash.
- A config without `ports.app` is an error that names the key. `rig check` accepted it before, and `rig up` crashed.
- `rig cleanup` takes down the compose project that the run started, also after you change its name in `rig.toml`.

### Compatibility

rig now needs Python 3.14 or newer. A config with a fixed host port or a `container_name` in its compose file needs a change, or `max_runs = 1`.

## 0.3.0 - 2026-12-19

Each git worktree can now have its own run up at the same time.

### Added

- Each worktree runs in its own lane, with its own ports, compose project, run files and evidence.
- `max_runs` in `rig.toml` sets how many lanes can be up at once. The default is `4`.
- `--lane` picks a lane, and `rig info lane` prints it.
- The `{compose.project}` placeholder, and a `VERIFY_<KEY>_PORT` var for each port in the compose env.
- `rig check` reports what stops parallel runs, such as a fixed host port or a `container_name` in the compose file.

### Changed

- Without `--lane`, each command except `up`, `check` and `info` refuses a run that another checkout started.
- `rig thoughts unhook` is gone.

### Fixed

- `rig cleanup` stops a recorded pid only while the process that rig started still has it.
- A setup step that a crashed `rig up` left running is now stopped.

## 0.2.1 - 2026-11-19

`rig thoughts unhook` now finds more of the old thoughts git hooks.

### Fixed

- `rig thoughts unhook` matches a HumanLayer hook in any case.

## 0.2.0 - 2026-11-19

rig now keeps the `thoughts/` notes of each checkout in one git repo.

### Added

- `rig thoughts init` links `thoughts/` of a checkout into `~/thoughts`.
- `rig thoughts sync` commits, merges and pushes `~/thoughts`. It keeps your text of a conflict in a `.conflict` file.
- `rig thoughts status` checks the links and the last sync.
- `rig thoughts unhook` removes the old thoughts git hooks from a checkout.

## 0.1.3 - 2026-11-06

`rig up` now prepares the dependencies, recovers a dead run and says why a start failed.

### Added

- `deps = { check, sync, cwd }` in `rig.toml`: `rig up` runs `sync` when `check` fails, and `rig check` reports dependencies that are not ready.

### Changed

- `rig up` recovers a failed or interrupted run, or one whose app exited, and keeps its logs in the evidence.
- `rig doctor` names the step, the exit code and the log of a failed start.
- The error for a busy port also names the working directory of each process that holds it.
- The error for a run that is already up also names its port.

### Fixed

- A failed start no longer leaves the run in the starting state.

## 0.1.2 - 2026-11-06

`rig up` now works for an app with no ready probe.

### Fixed

- `rig up` waits until something listens on the app port before it checks that the app owns the port.

## 0.1.1 - 2026-11-06

Apps that rig starts now see your own environment.

### Fixed

- The Nix build of rig no longer puts its own Python first on `PATH` or sets `PYTHONNOUSERSITE` for the processes that it starts.

## 0.1.0 - 2026-11-06

The first version: start, drive and check one local scratch instance of the app in a checkout.

### Added

- One `rig.toml` for each repo, in `~/.agents/verify/<repo>/`.
- The commands `up`, `doctor`, `cleanup`, `check`, `info`, `routes`, `db`, `call`, `publish`, `queues`, `wait-settle` and `logs`.
- `--json` on each command, and `--dry-run` on the commands that start, change or stop something.
