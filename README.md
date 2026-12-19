# rig

rig is a personal dev toolbox. `rig up` and its siblings launch, drive and check one local scratch instance of the app in a checkout. `rig thoughts` links, syncs and checks the `~/thoughts` notes repo.

Each repo keeps its recipe in `~/.agents/verify/<repo>/rig.toml`.
Run `rig --help` for the commands and `rig <command> --help` for an example of each.

## Thoughts

`rig thoughts` keeps the notes of each checkout in one git repo, `~/thoughts`.
Run each command from inside a checkout. Add `--json` for machine-readable output.

```sh
rig thoughts init      # link thoughts/ of this checkout to ~/thoughts
rig thoughts sync      # commit, merge and push ~/thoughts
rig thoughts status    # check the links of this checkout and the last sync
```

`init` makes three links in `thoughts/` of the main checkout:

- `shared` -> `~/thoughts/repos/<repo>/shared`
- `global` -> `~/thoughts/global`
- `<user>` -> `~/thoughts/repos/<repo>/<user>`

It also adds `/thoughts` to `.git/info/exclude`.
It deletes `thoughts/searchable` and `thoughts/CLAUDE.md`.
It moves the loose files of a real `thoughts/` folder into `~/thoughts/repos/<repo>/shared`.
It moves the files of real `shared`, `global` and `<user>` folders into their targets, then makes the links.
Other subfolders of `thoughts/` stay in place.
It stops when the thoughts repo is not the top of a git clone.
Run `init` again at any time. It gives the same tree.
`init --dry-run` prints the actions and changes nothing.

`sync` commits all changes, merges the remote branch, and pushes.
It never asks for input.
When both sides change a file, it keeps the remote file and writes your local version next to it as `<file>.<host>-<short sha>.conflict`.
When one side deletes a file and the other side changes it, the changed file stays and no `.conflict` copy is made.
When both sides delete a file, it stays deleted.
On a file system that ignores case (the macOS default), two notes whose names differ only in case collapse into one file. The other text stays in git history.
A `sync` waits for the lock of a running `sync`. It exits `75` when the wait times out.
It exits `1` on a git failure. The first failure after a success posts one macOS notification.
It writes the result to `~/Library/Logs/rig/thoughts-sync.json` and appends to `thoughts-sync.log` there.
A lock timeout only appends to `thoughts-sync.log`. It writes no `thoughts-sync.json` and posts no notification.
Pass `-m <message>` to set the commit message.

`status` prints the checks `last_sync`, `unsynced` and `conflicts`.
Inside a git checkout, it also prints `links`, `exclude` and `tracked` first.
It exits `0` when all pass, and `1` when one fails.

To search the notes of a repo, run `rg <pattern> thoughts/shared`.

These env vars change the defaults:

| Variable | Default |
|---|---|
| `RIG_THOUGHTS_REPO` | `~/thoughts` |
| `USER` | none, it must be set |
| `RIG_THOUGHTS_HOST` | the short host name |
| `RIG_THOUGHTS_LOG_DIR` | `~/Library/Logs/rig` |
| `RIG_THOUGHTS_LOCK_WAIT` | `300` (seconds) |
| `RIG_THOUGHTS_NOTIFY` | a command that runs `osascript` |

`RIG_THOUGHTS_NOTIFY` is the path to one program. rig passes the alert text as its only argument.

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

## Build

```sh
nix build
./result/bin/rig --help
```

rig needs Python 3.11 or newer and only the standard library.

## Test

```sh
python3 -m unittest discover -s tests -t . -v
```

To run the suite against a built rig, set `RIG_BIN`:

```sh
RIG_BIN=$PWD/result/bin/rig python3 -m unittest discover -s tests -t . -v
```

## Install from dotfiles

Add the flake input to `home-manager/flake.nix`:

```nix
rig.url = "git+ssh://git@github.com/aightmunam/rig?ref=refs/tags/v0.1.0";
```

Then add `inputs.rig.packages.${system}.default` to `home.packages`.
Do not use `pkgs.rig`: nixpkgs has a different tool with that name.
Nix fetches this private repo over SSH, so load your GitHub SSH key first.
