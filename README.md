# rig

rig is a personal dev toolbox. `rig up` and its siblings launch, drive and check one local scratch instance of the app in a checkout. `rig thoughts` links, syncs and checks the `~/thoughts` notes repo.

Each repo keeps its recipe in `~/.agents/verify/<repo>/rig.toml`.
Run `rig --help` for the commands and `rig <command> --help` for an example of each.

## Thoughts

`rig thoughts` keeps the notes of each checkout in one git repo, `~/thoughts`.

```sh
rig thoughts init      # link thoughts/ of this checkout to ~/thoughts
rig thoughts sync      # commit, merge and push ~/thoughts
rig thoughts status    # check the links of this checkout and the last sync
```

See [docs/thoughts.md](docs/thoughts.md) for the links that `init` makes, how `sync` handles conflicts, and the env vars.

## Lanes

A lane is one run identity of a repo. Each worktree of a repo can have its own run up at the same time.

- The main checkout uses lane `main`. A worktree uses git's worktree id as the lane name. The id is the worktree dir name. When two worktrees share a dir name (`~/wt/rig/x` and `~/wt/rig/review/x`), git adds a number to the second id, so the lanes are `x` and `x1`. The id stays the same after `git worktree move`.
- Run `rig info lane` to read the lane name. Do not guess it from the dir name.
- Two clones of one repo (each with its own `.git`) both use lane `main`. To run both at once, pass `--lane NAME` to each `rig` command in the second clone.
- `doctor`, `cleanup` and the other run commands stop with `lane L of R belongs to <tree>` when another checkout ran `up` for that lane. The error prints the command with `--lane` that acts on that run.
- Pass `--lane NAME` to any command to pick a lane yourself.
- `max_runs` in `rig.toml` caps the lanes of a repo that are up at once. The default is `4`. It must be `1` or more.
- When live lanes hold all slots, `up` stops with `max_runs N reached`. Run `rig cleanup --lane <name>`, or raise `max_runs`.
- `cleanup` stops with `still starting` while `up` of that lane runs. Wait for `up`, or stop its pid.
- After a crash of `up`, `cleanup` (and the next `up`) stops the setup step that still runs, with its whole process group.
- rig records the start time of each process that it starts in `run/app.pid` and `run/setup.pid`. `cleanup` stops a recorded pid only while the same process still has it. It prints `skip pid N: another process has this pid now` when the OS gave the pid to another process.

Each lane keeps its own files under `~/.cache/rig` (`RIG_CACHE_DIR`):

| Lane | Files |
|---|---|
| `main` | `<repo>/run`, `<repo>/evidence`, `<repo>/start.lock` |
| other | `<repo>/lanes/<name>/run`, `<repo>/lanes/<name>/evidence`, `<repo>/lanes/<name>/start.lock` |

`up` gives each lane a slot from `0` to `max_runs - 1`. Slot `S` uses port `port + S * 1000` for each key in `ports`, and the compose project `<project>-S` (slot `0` keeps `<project>`). rig passes each slot port to compose as `VERIFY_<KEY>_PORT`.

When `max_runs` is more than `1`, `rig check` also reports:

- A slot port above `65535`.
- `ports` that span `1000` or more, so that two slots can share a port.
- A fixed host port in the compose file. Write `"127.0.0.1:${VERIFY_DB_PORT:-18332}:5432"`, not `"127.0.0.1:18332:5432"`.
- A `container_name` in the compose file.
- A `VERIFY_<KEY>_PORT` in the compose file that has no key in `ports`.

`up` does not run these checks, so slot `0` runs as before.

Known limits:

- `up --dry-run` shows the slot `0` project and ports in every lane.
- A bad state file in another lane stops `up` until you run `rig cleanup --lane <name>`.

## Install

rig needs Python 3.14 or newer and only the standard library.
Pick one of these ways to install it:

- With Nix: `nix profile install github:aightmunam/rig/v0.3.0`.
- With pipx: `pipx install git+https://github.com/aightmunam/rig@v0.3.0`.
- With Home Manager: add the flake input `rig.url = "github:aightmunam/rig/v0.3.0";`, then add `inputs.rig.packages.${system}.default` to `home.packages`.

Do not use `pkgs.rig` from nixpkgs. It is a different tool with the same name.

## Defaults

Set these env vars to change where rig reads and writes:

- `RIG_VERIFY_DIR`: the dir of the per-repo `rig.toml` recipes. The default is `~/.agents/verify`.
- `RIG_CACHE_DIR`: the dir of run state, logs and evidence. The default is `~/.cache/rig`.
- `RIG_THOUGHTS_REPO`: the notes repo of `rig thoughts`. The default is `~/thoughts`.
- `RIG_THOUGHTS_LOG_DIR`: the log dir of `rig thoughts`. The default is `~/Library/Logs/rig`.

rig puts placeholder values into a command as they are, so a `["sh", "-c", "..."]` recipe must quote `{tree}` and other paths itself.

## Build

```sh
nix build
./result/bin/rig --help
```

## Test

```sh
python3 -m unittest discover -s tests -t . -v
```

To run the suite against a built rig, set `RIG_BIN`:

```sh
RIG_BIN=$PWD/result/bin/rig python3 -m unittest discover -s tests -t . -v
```
