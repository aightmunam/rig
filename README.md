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
rig thoughts unhook    # remove the old thoughts git hooks from this checkout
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
`init --dry-run` and `unhook --dry-run` print the actions and change nothing.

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
