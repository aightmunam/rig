# Lanes

A lane is one run identity of a repo. Each worktree of a repo can have its own run up at the same time.

## Lane names

- The main checkout uses lane `main`. A worktree uses git's worktree id as the lane name. The id is the worktree dir name. When two worktrees share a dir name (`~/wt/rig/x` and `~/wt/rig/review/x`), git adds a number to the second id, so the lanes are `x` and `x1`. The id stays the same after `git worktree move`.
- Run `rig info lane` to read the lane name. Do not guess it from the dir name.
- Two clones of one repo (each with its own `.git`) both use lane `main`. To run both at once, pass `--lane NAME` to each `rig` command in the second clone.
- Pass `--lane NAME` to any command except `rig thoughts` to pick a lane yourself.

## Ownership and stops

- `doctor`, `cleanup` and the other run commands stop with `lane L of R belongs to <tree>` when another checkout ran `up` for that lane. The error prints the command with `--lane` that acts on that run.
- `max_runs` in `rig.toml` caps the lanes of a repo that are up at once. The default is `4`. It must be `1` or more.
- When live lanes hold all slots, `up` stops with `max_runs N reached`. Run `rig cleanup --lane <name>`, or raise `max_runs`.
- `cleanup` stops with `still starting` while `up` of that lane runs. Wait for `up`, or stop its pid.
- After a crash of `up`, `cleanup` (and the next `up`) stops the setup step that still runs, with its whole process group.
- rig records the start time of each process that it starts in `run/app.pid` and `run/setup.pid`. `cleanup` stops a recorded pid only while the same process still has it, also when the app left its port or `state.json` is not readable. It prints `skip pid N: another process has this pid now` when the OS gave the pid to another process.
- When a recorded process exited but its process group still runs, `cleanup` does not stop that group. It cleans the rest, then fails and prints the processes and the `kill` command.

## Files

Each lane keeps its own files under `~/.cache/rig` (`RIG_CACHE_DIR`):

| Lane | Files |
|---|---|
| `main` | `<repo>/run`, `<repo>/evidence`, `<repo>/start.lock` |
| other | `<repo>/lanes/<name>/run`, `<repo>/lanes/<name>/evidence`, `<repo>/lanes/<name>/start.lock` |

## Slots, ports and compose projects

`up` gives each lane a slot from `0` to `max_runs - 1`. Slot `S` uses port `port + S * 1000` for each key in `ports`, and the compose project `<project>-S` (slot `0` keeps `<project>`). rig passes each slot port to compose as `VERIFY_<KEY>_PORT`.

When `max_runs` is more than `1`, `rig check` also reports:

- A slot port above `65535`.
- `ports` that span `1000` or more, so that two slots can share a port.
- A fixed host port in the compose file. Write `"127.0.0.1:${VERIFY_DB_PORT:-18332}:5432"`, not `"127.0.0.1:18332:5432"`.
- A `container_name` in the compose file.
- A `VERIFY_<KEY>_PORT` in the compose file that has no key in `ports`.

`up` runs the same checks and stops when one fails.

## Known limits

- `up --dry-run` shows the slot `0` project and ports in every lane.
- A bad state file in another lane stops `up` until you run `rig cleanup --lane <name>`.
