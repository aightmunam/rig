# rig.toml reference

rig reads `<verify root>/<repo>/rig.toml`. The verify root is `~/.agents/verify`, or the value of `RIG_VERIFY_DIR`. `<repo>` is the dir name of the main checkout, so all worktrees of a repo share one `rig.toml`.

Run `rig check` after each change. It reports unknown keys, wrong types, unknown placeholders and URLs whose host is not `127.0.0.1` or `localhost`. A URL that has no host, such as `sqlite:///x.db`, passes.

## Example

```toml
venv = ".venv"
ports = { app = 18000, db = 18332 }
compose = { project = "myapp", file = "compose.yml", services = ["db"] }
env = { DATABASE_URL = "postgresql://app:app@127.0.0.1:{port.db}/app" }
setup = [{ name = "migrate", cmd = ["{venv}/bin/python", "manage.py", "migrate"], cwd = "{tree}" }]
app = { name = "web", cmd = ["{venv}/bin/python", "manage.py", "runserver", "127.0.0.1:{port.app}"], cwd = "{tree}" }
ready = { name = "health", url = "{base}/health", contains = "ok", timeout = 60 }
doctor = [{ name = "health", url = "{base}/health", contains = "ok" }]
db = { name = "psql", cmd = ["exec", "-T", "db", "psql", "-U", "app", "-c"] }
```

## Keys

All keys are optional.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `ports` | table of name to integer, `1` to `65535` | `{}` | The ports of the run. |
| `app` | step | none | The app process. `up` starts it and `cleanup` stops it. Without it and without a mode `app`, `up` runs compose and setup, then waits on the ready probes. |
| `base_url` | string | `"http://127.0.0.1:{port.app}"` when `ports` has `app`, else none | The base URL of the app. It is the `{base}` placeholder. |
| `venv` | string | none | The Python venv, as a path relative to the checkout. The value `"poetry"` asks `poetry env info -p` for the path. |
| `compose` | table | none | The Docker Compose project. See [Compose](#compose). |
| `env` | table of name to string | `{}` | Env vars for the setup steps, the app, the `publish` step, `host_cmd` probes and `rig run`. These get only `HOME`, `PATH` and these vars. |
| `setup` | list of steps | `[]` | Steps that `up` runs in order before it starts the app. |
| `ready` | probe, or list of probes | `[]` | The probes that `up` waits for. |
| `doctor` | list of probes | `[]` | The probes of `rig doctor`. |
| `modes` | table of modes | one mode, `default` | See [Modes](#modes). |
| `default_mode` | string | `"default"` | The mode of `up` without `--mode`. |
| `openapi` | string | `"/openapi.json"` | The path of the OpenAPI document that `rig routes` reads. |
| `db` | step | none | The step of `rig db`. |
| `publish` | step | none | The step of `rig publish`. |
| `queues` | step | none | The step of `rig queues` and `rig wait-settle`. |
| `settle_queues` | list of strings | `[]` | The queues that `rig wait-settle` waits for. The command fails when the list is empty. |
| `settle_timeout` | integer, `1` or more | `10` | The seconds that `rig wait-settle` waits. |
| `call` | table | none | `call.header_cmd`: a command whose output lines are `Name: value` headers for `rig call` and the probes. |
| `deps` | table | none | See [Dependencies](#dependencies). |
| `max_runs` | integer, `1` or more | `4` | The number of lanes that can be up at once. See [lanes.md](lanes.md). |

## Steps

A step is a table with these keys:

| Key | Type | Default | Meaning |
|---|---|---|---|
| `name` | string | (required) | The name in the logs and the errors. The name of a setup step cannot hold a `/`, because its log file is `<name>.log`. |
| `cmd` | list of strings | (required) | The argv. rig runs it without a shell. |
| `cwd` | string | `"{run}"`, and `"{skill}"` for `db` | The working dir. |

These steps run inside the compose project. rig puts `docker compose -p <project> -f <file>` before `cmd`:

- `db`. rig adds the SQL as the last argument.
- `queues`. The output must have one tab-separated row for each queue: `name`, `messages_ready`, `messages_unacknowledged` and `consumers`.

The `publish` step runs on the host. rig adds the path of the payload file as the last argument.

rig starts the app in a new process group. For a server, the app process, or a child in its group, must listen on `port.app`. See [App shapes](#app-shapes). So a wrapper such as `npm run dev`, `cargo run` or `go run .` works. A server that starts its own session, as a daemon does, fails `rig up`. `rig cleanup` stops the whole group.

rig puts a placeholder value into `cmd` as it is. A `["sh", "-c", "..."]` step must quote `{tree}` and the other paths itself.

## App shapes

The keys `app` and `ports.app` set the shape of the run:

| Shape | Config | `up` waits for | `doctor` checks | `cleanup` stops |
|---|---|---|---|---|
| server | `app` and `ports.app` | The ready probes, and the app or a child in its process group listens on `port.app`. | The app pid is alive, and it or a child in its process group owns `port.app`, then the doctor probes. | The process group of the app, then the compose project. |
| worker | `app`, no `ports.app` | The ready probes. The app must still run after they pass. | The app pid is alive and is the process rig started, then the doctor probes. | The process group of the app, then the compose project. |
| tool | no `app` | The ready probes. | The doctor probes. | The compose project. |

A worker must have a `ready` probe. Use a `log` probe on `app.log` when the worker writes a start line.

A tool run starts no process. Use `rig run <proof> -- <command>` to run a command in the lane env. The command gets the env of the app. Its default cwd is `{tree}` (`--cwd`) and its default timeout is `600` seconds (`--timeout`). rig appends the command and its output to `evidence/<run>/<proof>.txt`. When the command exits, rig stops the processes that it left in its process group, so start a long-lived process with `rig up`, not `rig run`. Give each parallel `rig run` its own proof name.

## Probes

A probe is a table with `name`, `contains`, and one of `url`, `cmd`, `host_cmd` or `log`. The probe passes when the response body, the command output or the file contains the `contains` string.

- A `url` probe sends a GET request. The host must be `127.0.0.1` or `localhost`.
- A `cmd` probe runs in the compose project, as the `db` step does. Use it for a tool that is in a compose service.
- A `host_cmd` probe runs on the host, in the env of the app, with `{tree}` as its cwd. Use it for a tool that is on the host, such as a CLI in the venv.
- A `log` probe reads a file in the run dir, for example `app.log`. The value is a file name, not a path.

When `ready` is one table, it can also have `timeout`, in seconds. The default is `60`.

## Placeholders

rig expands these placeholders in commands, URLs, `cwd` and `env` values:

| Placeholder | Value |
|---|---|
| `{tree}` | The checkout dir. |
| `{skill}` | The dir of `rig.toml`. |
| `{run}` | The run dir of the lane. |
| `{evidence}` | The evidence dir of the run. |
| `{mode}` | The mode of the run. |
| `{base}` | The expanded `base_url`. It exists only with a base URL. |
| `{port.<key>}` | The port of `<key>` in `ports`, for the slot of the lane. |
| `{compose.project}` | The compose project of the lane. It exists only with `compose`. |
| `{venv}` | The venv dir. It exists only with `venv`. |

## Compose

| Key | Type | Meaning |
|---|---|---|
| `project` | string | The compose project name. Slot `0` uses `<project>`, and slot `S` above `0` uses `<project>-S`. |
| `file` | string | The compose file, as a path relative to the dir of `rig.toml`. rig expands no placeholder in it. |
| `services` | list of strings | The services that `up` starts. An empty list starts all services. |

A `compose` table must have `project` and `file`. `up` runs `docker compose up -d --wait` before the setup steps. It passes each port to compose as `VERIFY_<KEY>_PORT`, so write host ports in the compose file as `"127.0.0.1:${VERIFY_DB_PORT:-18332}:5432"`.

rig marks each project that it starts in `~/.cache/rig/<repo>/compose/`. When a project without a mark has containers, `up` stops and prints the `down` command. `cleanup` without a run state leaves such a project alone. Both delete the volumes of a project that rig started, so do not share the project name with another stack.

## Modes

A mode changes the env or the app of a run. Pick a mode with `rig up --mode NAME`.

```toml
default_mode = "fake"

[modes.fake]
env = { PAYMENTS_URL = "http://127.0.0.1:{port.app}/fake-payments" }

[modes.real]
env = { PAYMENTS_URL = false }
app = { name = "web", cmd = ["{venv}/bin/python", "manage.py", "runserver", "127.0.0.1:{port.app}"], cwd = "{tree}" }
```

- `env` adds vars to the top-level `env`, or replaces them. `NAME = false` removes `NAME`.
- `app` replaces the top-level `app`.

## Dependencies

`deps` keeps the dependencies of the checkout in sync:

| Key | Type | Default | Meaning |
|---|---|---|---|
| `check` | list of strings | (required) | A command that exits `0` when the dependencies are in sync. |
| `sync` | list of strings | (required) | A command that installs the dependencies. |
| `cwd` | string | `"{tree}"` | The working dir of both commands. |

`up` runs `check`. When `check` fails, `up` runs `sync`, then runs `check` again.
