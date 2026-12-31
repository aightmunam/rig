# rig

Start, drive and check a scratch copy of your app from the command line.

rig reads one `rig.toml` for each repo. The file says how to start the app, its scratch services and its probes. Then `rig up` starts the app, `rig call` and `rig db` drive it, and `rig cleanup` stops it. rig can save each request and query as evidence. Each git worktree gets its own ports, so several branches can run at once.

```console
$ rig up
ready pid=37805 base=http://127.0.0.1:18777 mode=default evidence=~/.cache/rig/myapp/evidence/20261221T125355
$ rig doctor
doctor ok pid=37805 port=18777 tree=~/src/myapp branch=main head=4585812 mode=default health=ok
$ rig call health GET /health.json
{"status": "ok"}
$ rig cleanup
stop pid 37805
```

rig also has `rig thoughts`, which keeps the `thoughts/` notes of each checkout in one git repo.

## Why rig

I wrote rig so that my coding agents have one CLI to run all of my apps.

Each of my repos starts in its own way. One app needs Docker Compose services and a migration. Another needs a venv, and another needs only a static server. Without rig, an agent must find and run those steps again in each repo. With rig, the steps are in one `rig.toml` for each repo. The agent runs the same commands in each repo: `rig up`, `rig call`, `rig db`, `rig logs` and `rig cleanup`.

The other features of rig come from that use:

- An agent must show that a change works, so `rig call` and `rig db` write evidence files.
- Agents work in parallel worktrees, so each worktree gets its own lane and ports.
- An agent reads errors, so each error names the next command to run.
- An agent must not touch a real system, so rig accepts only local URLs and stops only what it started.

## Features

- **One command to start.** `rig up` starts the Docker Compose services, runs the setup steps, starts the app and waits until it is ready.
- **Evidence.** `rig call`, `rig db` and `rig publish` add each exchange to a proof file in the evidence dir of the run.
- **Parallel worktrees.** Each worktree runs in its own lane, with its own ports and its own compose project.
- **Safe stop.** `rig cleanup` stops only the processes and the compose project that rig started.
- **Local only.** `rig check` rejects a URL whose host is not `127.0.0.1` or `localhost`.
- **Scripts and agents.** Add `--json` to any command for machine-readable output. Each error prints a `fix:` line with the next command.
- **No dependencies.** rig uses only the Python standard library.

## Install

rig needs Python 3.14 or newer, and it runs on macOS and Linux. Install it in one of these ways:

```sh
# pipx
pipx install git+https://github.com/aightmunam/rig@v0.5.0

# Nix
nix profile install github:aightmunam/rig/v0.5.0
```

For Home Manager, add the flake input `rig.url = "github:aightmunam/rig/v0.5.0";`, then add `inputs.rig.packages.${system}.default` to `home.packages`.

> [!NOTE]
> `pkgs.rig` in nixpkgs is a different tool with the same name.

## Quick start

This example runs a static site with `python3 -m http.server`. The repo is `~/src/myapp`, and it has a `health.json` file.

1. Write the config. rig reads `~/.agents/verify/<repo>/rig.toml`, where `<repo>` is the dir name of the main checkout. The config lives outside the repo, so you can use rig on a repo without a commit to it, and all worktrees of the repo share one config. Set `RIG_VERIFY_DIR` to keep the configs in another dir:

   ```toml
   # ~/.agents/verify/myapp/rig.toml
   ports = { app = 18777 }
   app = { name = "web", cmd = ["python3", "-m", "http.server", "{port.app}", "--bind", "127.0.0.1"], cwd = "{tree}" }
   ready = { name = "health", url = "{base}/health.json", contains = "ok" }
   doctor = [{ name = "health", url = "{base}/health.json", contains = "\"ok\"" }]
   ```

2. Check the config from the checkout:

   ```console
   $ cd ~/src/myapp
   $ rig check
   ok myapp
   ```

3. Start the app, then send a request to it:

   ```sh
   rig up --run first
   rig call health GET /health.json
   ```

   `rig call` adds the request and the response to `evidence/first/health.txt`. Run `rig info evidence` to print the full path.

4. Stop the app:

   ```console
   $ rig cleanup
   stop pid 37805
   evidence kept at ~/.cache/rig/myapp/evidence/first
   ```

See [docs/config.md](docs/config.md) for the compose services, setup steps, modes and the other keys.

## Commands

Run `rig <command> --help` for the options and an example of each command.

| Command | Does |
|---|---|
| `rig check` | Check `rig.toml`: keys, placeholders and local hosts only. |
| `rig up` | Start the scratch services and the app, if there is one, then wait until it is ready. |
| `rig doctor` | Check that the run is healthy: the app pid, its port, and the doctor probes. |
| `rig cleanup` | Stop the app and the scratch services. Keep the evidence. |
| `rig info [field]` | Show the checkout, the run state, the ports and the evidence dir. |
| `rig call <proof> <method> <path> [body]` | Send an HTTP request to the app and record it as proof. |
| `rig run <proof> -- <command>` | Run a command in the lane env of the run and record it as proof. |
| `rig routes` | List the HTTP routes from the OpenAPI document. |
| `rig db <sql>` | Run SQL in the scratch database service. |
| `rig publish <file>` | Publish one message to the scratch broker. |
| `rig queues` | List the broker queues and their message counts. |
| `rig wait-settle` | Wait until the watched queues are empty. |
| `rig logs` | Print the app log of the current run. |
| `rig thoughts` | Link, sync and check the `~/thoughts` notes repo. |
| `rig mem` | Search, hook up and sync the notes of your agents. See [docs/mem.md](docs/mem.md). |

`rig up`, `rig call`, `rig run`, `rig db`, `rig publish` and `rig cleanup` take `--dry-run`, which prints what would run and runs nothing.

## Run tools and workers

A tool config has no `app`. `rig up` starts the compose services and runs the setup steps. Then `rig run` runs a command in the lane env:

```toml
compose = { project = "etl", file = "compose.yml", services = ["db"] }
ready = { name = "db", cmd = ["exec", "-T", "db", "pg_isready"], contains = "accepting" }
```

```sh
rig up && rig run load -- python3 load.py && rig cleanup
```

A worker config has an `app` but no `ports.app`. It needs a ready probe, for example `ready = { name = "started", log = "app.log", contains = "worker started" }`.
Give each parallel `rig run` its own proof name. See [App shapes](docs/config.md#app-shapes).

## Run several worktrees at once

Each worktree of a repo runs in its own lane. The main checkout uses the lane `main`, and a worktree uses its git worktree id. Run `rig info lane` to print the lane name.

```sh
cd ~/src/myapp && rig up              # lane main, port 18777
cd ~/wt/myapp/feature && rig up       # lane feature, port 19777
```

Each lane gets its own ports, compose project, run files and evidence. `max_runs` in `rig.toml` sets how many lanes can be up at once. The default is `4`.

See [docs/lanes.md](docs/lanes.md) for the lane names, the port slots and the compose rules.

## Keep notes with `rig thoughts`

`rig thoughts` links the `thoughts/` dir of each checkout into one git repo, `~/thoughts`, and syncs it.

```sh
rig thoughts init      # link thoughts/ of this checkout to ~/thoughts
rig thoughts sync      # commit, merge and push ~/thoughts
rig thoughts status    # check the links of this checkout and the last sync
```

See [docs/thoughts.md](docs/thoughts.md) for the links, the conflict handling and the env vars.

## Environment variables

| Variable | Default | Sets |
|---|---|---|
| `RIG_VERIFY_DIR` | `~/.agents/verify` | The dir of the per-repo `rig.toml` files. |
| `RIG_CACHE_DIR` | `~/.cache/rig` | The dir of the run state, the logs and the evidence. |
| `RIG_DOCKER` | `docker` | The Docker binary for compose commands. |
| `RIG_THOUGHTS_REPO` | `~/thoughts` | The notes repo of `rig thoughts`. |
| `RIG_THOUGHTS_LOG_DIR` | `~/Library/Logs/rig` | The log dir of `rig thoughts`. |

## Development

Run rig from a checkout:

```sh
PYTHONPATH=src python3 -m rig --help
```

Run the tests:

```sh
python3 -m tests.parallel
```

To run the tests against a Nix build, build it and set `RIG_BIN`:

```sh
nix build
RIG_BIN=$PWD/result/bin/rig python3 -m tests.parallel
```

Install the commit hook with `uvx pre-commit install --allow-missing-config`.
Complexipy checks staged Python files in `src/` with the same limit as CI.

## Contributing

rig is a personal tool that I share as is. Bug reports and small fixes are welcome as issues and pull requests. Open an issue before you start a large change. [AGENTS.md](AGENTS.md) describes the code map and the rules of the code.

## License

[MIT](LICENSE)
