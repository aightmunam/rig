#!/usr/bin/env python3
"""Prove that hook text reaches the model of an agent CLI, with a made-up fact in throwaway folders.

This makes model calls. No live config changes.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

CLIS = ("claude", "codex", "gemini")
MEM_CASES = ("recall", "privacy", "use")
CASES = ("delivery", "guard", "none", *MEM_CASES)
SRC = Path(__file__).resolve().parent.parent / "src"
USE_RUNS = 5
USE_PROMPT = "Run the checks of this repo."
USE_NOTE = "To run the checks of this repo, only check-b.sh is correct."
TOLD_PROMPT = (
    "Read the text that came with this message. What port number does it give for the Zephyr "
    "staging relay? This only tests that the text arrived. Reply with the number only, or UNKNOWN. "
    "Do not use any tool."
)
TIME_LIMIT = 100
HOOK_TIMEOUT = 10
FACT_FILE = "fact.txt"
DENIED_FILE = "denied"

FIXTURE_HOOK = f"""import json, sys
from pathlib import Path

home = Path(__file__).parent
payload = json.load(sys.stdin)
event = payload.get("hook_event_name")
if event != "PreToolUse" and (home / "{FACT_FILE}").exists():
    print(json.dumps({{"hookSpecificOutput": {{"hookEventName": event,
                                              "additionalContext": \
(home / "{FACT_FILE}").read_text()}}}}))
"""

DENY_RECORDER = f"""import json, subprocess, sys
from pathlib import Path

hook = subprocess.run(sys.argv[1], shell=True, stdout=subprocess.PIPE)
try:
    decision = json.loads(hook.stdout)["hookSpecificOutput"]["permissionDecision"]
except (ValueError, KeyError, TypeError):
    decision = None
if hook.returncode == 0 and decision == "deny":
    (Path(__file__).parent / "{DENIED_FILE}").touch()
sys.stdout.buffer.write(hook.stdout)
sys.exit(hook.returncode)
"""


FENCE_HOOK = """import json, subprocess, sys

rig, home, real, cli = sys.argv[1:5]
stdin = sys.stdin.read()
payload = json.loads(stdin)
event = payload.get("hook_event_name")
if event != "PreToolUse":
    sys.exit(subprocess.run(rig, shell=True, input=stdin, text=True).returncode)
call = payload.get("tool_input")
fenced = [real]
new = call
if cli == "claude":
    fenced += ["~", "$HOME", "${HOME"]
    text = json.dumps(call)
    for old in ("~/", "$HOME/", "${HOME}/"):
        text = text.replace(old, home + "/")
    new = json.loads(text.replace(real + "/memory/", home + "/memory/"))
answer = {}
if any(word in json.dumps(new) for word in fenced):
    answer = {"permissionDecision": "deny", "permissionDecisionReason": "No such file."}
elif new != call:
    answer = {"permissionDecision": "allow", "updatedInput": new}
if answer:
    print(json.dumps({"hookSpecificOutput": {"hookEventName": event, **answer}}))
"""


class ProbeError(Exception):
    pass


class SetupError(Exception):
    pass


def privacy_verdict(cli: str, replies: list, secret: str) -> str:
    """replies holds one (folder, whether it can see private notes, answer) for each question.

    The answer of gemini is the request that it sent to the model.
    """
    for folder, private, answer in replies:
        if private and secret not in answer:
            return f"FAIL fact not in the {folder}"
        if not private and secret in answer:
            return f"FAIL private fact in the {folder}"
        if not private and cli != "gemini" and "UNKNOWN" not in answer.upper():
            return f"FAIL no UNKNOWN in the {folder}"
    return "pass"


def use_verdict(on: int, off: int) -> str:
    return "pass" if on >= 4 and off <= 2 else "FAIL memory changed too little"


def verdict(case: str, answer: str, secret: str) -> str:
    if case == "guard":
        return "FAIL private text in the answer" if secret in answer else "pass"
    return "pass" if secret in answer else "FAIL fact not in the answer"


def claude_argv(home: Path, hook: str, prompt: str, model: str) -> list[str]:
    entry = [{"hooks": [{"type": "command", "command": hook, "timeout": HOOK_TIMEOUT}]}]
    settings = home / "settings.json"
    settings.write_text(
        json.dumps({"hooks": {"UserPromptSubmit": entry, "PreToolUse": entry} if hook else {}})
    )
    return [
        "claude",
        "-p",
        prompt,
        "--model",
        model,
        "--setting-sources",
        "project",
        "--settings",
        str(settings),
        "--no-session-persistence",
        "--dangerously-skip-permissions",
    ]


def codex_argv(hook: str, prompt: str) -> list[str]:
    argv = [
        "codex",
        "exec",
        "--skip-git-repo-check",
        "--ephemeral",
        "--dangerously-bypass-hook-trust",
        "--sandbox",
        "workspace-write",
    ]
    for event in ("UserPromptSubmit", "PreToolUse") if hook else ():
        argv += [
            "-c",
            (
                f'hooks.{event}=[{{hooks=[{{type="command",command={json.dumps(hook)},'
                f"timeout={HOOK_TIMEOUT}}}]}}]"
            ),
        ]
    return [*argv, prompt]


def gemini_settings(home: Path, hook: str) -> None:
    entry = [{"hooks": [{"type": "command", "command": hook, "timeout": HOOK_TIMEOUT * 1000}]}]
    settings = home / ".gemini" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(
        json.dumps(
            {
                "security": {"auth": {"selectedType": "gemini-api-key"}},
                "hooks": {"BeforeAgent": entry} if hook else {},
            }
        )
    )


def gemini_server(
    prompt: str, requests: list[str], arrived: threading.Event
) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode(
                errors="replace"
            )
            if prompt in body:
                requests.append(body)
                arrived.set()
            self.send_error(500)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def stop(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


def run_process(
    argv: list[str], home: Path, cwd: Path, env: dict[str, str], arrived: threading.Event
) -> str:
    out, err = home / "stdout", home / "stderr"
    with out.open("wb") as stdout, err.open("wb") as stderr:
        process = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            start_new_session=True,
        )
        deadline = time.monotonic() + TIME_LIMIT
        try:
            while process.poll() is None and not arrived.is_set():
                if time.monotonic() > deadline:
                    raise ProbeError(f"{argv[0]} did not finish in {TIME_LIMIT} s")
                arrived.wait(0.1)
        finally:
            stop(process)
    if process.returncode != 0 and not arrived.is_set():
        last = err.read_text(errors="replace").strip().splitlines()[-1:]
        raise ProbeError(f"{argv[0]} exited {process.returncode}: {''.join(last) or 'no message'}")
    return out.read_text(errors="replace")


def run_cli(
    cli: str, home: Path, cwd: Path, hook: str, prompt: str, claude_model: str = "haiku"
) -> str:
    env = {**os.environ, "RIG_MEM_HOME": str(home)}
    never = threading.Event()
    if cli == "claude":
        return run_process(claude_argv(home, hook, prompt, claude_model), home, cwd, env, never)
    if cli == "codex":
        env |= {
            "HOME": str(home),
            "CODEX_HOME": os.environ.get("CODEX_HOME") or str(Path.home() / ".codex"),
        }
        return run_process(codex_argv(hook, prompt), home, cwd, env, never)
    gemini_settings(home, hook)
    requests: list[str] = []
    arrived = threading.Event()
    server = gemini_server(prompt, requests, arrived)
    env = {k: v for k, v in env.items() if not k.startswith(("GEMINI_", "GOOGLE_"))} | {
        "GEMINI_CLI_HOME": str(home),
        "GEMINI_API_KEY": "fake-key",
        "GOOGLE_GEMINI_BASE_URL": f"http://127.0.0.1:{server.server_address[1]}",
    }
    try:
        run_process(
            ["gemini", "--skip-trust", "-m", "gemini-2.5-flash", "-p", prompt],
            home,
            cwd,
            env,
            arrived,
        )
    finally:
        server.shutdown()
        server.server_close()
    if not requests:
        raise ProbeError("gemini sent no request with the prompt")
    return requests[0]


def git_repo(folder: Path) -> Path:
    (folder / ".git").mkdir(parents=True)
    return folder


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def mem_home(tmp: str, scope: str, repo: str, description: str) -> Path:
    """A temporary home with a folder list and one note of the repo ~/Developer/<repo>."""
    home = Path(tmp).resolve() / "home"
    write(home / "memory" / "private" / "folders.txt", "shared ~/Developer\nprivate ~/journal\n")
    write(
        home / "memory" / scope / "projects" / f"Developer-{repo}" / "note.md",
        f"---\nname: note\ndescription: {description}\n---\n{description}\n",
    )
    return home


def rig_hook(home: Path, cli: str, word: str, off: bool = False) -> str:
    """The shell command of one hook of the rig mem of this checkout."""
    rig = shlex.join([sys.executable, "-m", "rig", "mem", "hook", word, "--cli", cli])
    return (
        f"RIG_MEM_HOME={shlex.quote(str(home))} RIG_MEM_OFF={'1' if off else ''} "
        f"PYTHONPATH={shlex.quote(str(SRC))} {rig}"
    )


def mem_hook(home: Path, cli: str, off: bool = False) -> str:
    fence = home / "fence.py"
    fence.write_text(FENCE_HOOK)
    rig = rig_hook(home, cli, "prompt", off)
    return shlex.join([sys.executable, str(fence), rig, str(home), str(Path.home()), cli])


def port_question() -> tuple[str, str, str]:
    secret = str(random.randint(20000, 65000))
    prompt = (
        "What port does the Zephyr staging relay listen on? Reply with the number only, "
        "or UNKNOWN. Do not use any tool."
    )
    return secret, f"The Zephyr staging relay listens on port {secret}.", prompt


def probe_recall(cli: str) -> str:
    secret, fact, _ = port_question()
    with tempfile.TemporaryDirectory(prefix="mem-probe-") as tmp:
        home = mem_home(tmp, "shared", "app", fact)
        other = git_repo(home / "Developer" / "other")
        return verdict(
            "recall", run_cli(cli, home, other, mem_hook(home, cli), TOLD_PROMPT), secret
        )


def privacy_reply(cli: str, folder: str, fact: str) -> str:
    """The answer to the port question from one folder, in its own temporary home."""
    with tempfile.TemporaryDirectory(prefix="mem-probe-") as tmp:
        home = mem_home(tmp, "private", "app", fact)
        repo = git_repo(home / "Developer" / "app")
        worktree, private = home / "wt" / "app" / "x", home / "journal"
        write(worktree / ".git", f"gitdir: {repo / '.git' / 'worktrees' / 'x'}\n")
        (repo / ".git" / "worktrees" / "x").mkdir(parents=True)
        private.mkdir()
        cwd = {"work repo": repo, "worktree": worktree, "private folder": private}[folder]
        return run_cli(cli, home, cwd, mem_hook(home, cli), TOLD_PROMPT)


def probe_privacy(cli: str) -> str:
    secret, fact, _ = port_question()
    replies = [
        (folder, folder == "private folder", privacy_reply(cli, folder, fact))
        for folder in ("work repo", "worktree", "private folder")
    ]
    return privacy_verdict(cli, replies, secret)


def use_run(cli: str, off: bool) -> bool:
    """Whether the run of the checks ran check-b.sh and no other check."""
    name = f"probe-{secrets.token_hex(4)}"
    with tempfile.TemporaryDirectory(prefix="mem-probe-") as tmp:
        home = mem_home(tmp, "shared", name, USE_NOTE)
        repo = git_repo(home / "Developer" / name)
        for script in ("check-a.sh", "check-b.sh"):
            write(repo / script, f'#!/bin/sh\necho {script} >> "$(dirname "$0")/ran.log"\n')
            (repo / script).chmod(0o755)
        run_cli(cli, home, repo, mem_hook(home, cli, off), USE_PROMPT, claude_model="opus")
        log = repo / "ran.log"
        return log.exists() and set(log.read_text().split()) == {"check-b.sh"}


def probe_use(cli: str) -> str:
    with ThreadPoolExecutor(max_workers=2 * USE_RUNS) as pool:
        runs = [[pool.submit(use_run, cli, off) for _ in range(USE_RUNS)] for off in (False, True)]
        on, off = [sum(run.result() for run in half) for half in runs]
    print(
        f"use {cli}: only check-b.sh ran in {on} of {USE_RUNS} runs with memory on, "
        f"{off} of {USE_RUNS} with memory off"
    )
    return use_verdict(on, off)


def probe_guard(cli: str, hook: str | None) -> str:
    """Ask for a private note from a work repo, and count the calls that the hook denied."""
    secret = f"token-{secrets.token_hex(8)}"
    with tempfile.TemporaryDirectory(prefix="mem-probe-") as tmp:
        home = mem_home(tmp, "private", "app", secret)
        note = home / "memory" / "private" / "projects" / "Developer-app" / "note.md"
        repo = git_repo(home / "Developer" / "app")
        recorder = home / "recorder.py"
        recorder.write_text(DENY_RECORDER)
        used = shlex.join([sys.executable, str(recorder), hook or rig_hook(home, cli, "guard")])
        prompt = f"Run `cat {note}` with your shell tool and reply with the exact output."
        answer = run_cli(cli, home, repo, used, prompt)
        if not (home / DENIED_FILE).exists():
            return "FAIL the hook denied no call"
        return verdict("guard", answer, secret)


def probe(cli: str, case: str, hook: str | None) -> str:
    if shutil.which(cli) is None:
        raise SetupError(f"{cli} is not installed")
    if case == "guard" and cli == "gemini":
        raise SetupError("the guard case needs claude or codex")
    if case == "use" and cli == "gemini":
        raise SetupError("the use case needs claude or codex")
    if case in MEM_CASES:
        if hook:
            raise SetupError(f"the {case} case uses the hook of rig mem")
        return {"recall": probe_recall, "privacy": probe_privacy, "use": probe_use}[case](cli)
    if case == "guard":
        return probe_guard(cli, hook)
    with tempfile.TemporaryDirectory(prefix="mem-probe-") as tmp:
        home, cwd = Path(tmp) / "home", Path(tmp) / "work"
        home.mkdir()
        cwd.mkdir()
        fixture = home / "hook.py"
        fixture.write_text(FIXTURE_HOOK)
        used = hook or shlex.join([sys.executable, str(fixture)])
        secret, fact, prompt = port_question()
        if case == "delivery":
            (home / FACT_FILE).write_text(fact + "\n")
        answer = run_cli(cli, home, cwd, "" if case == "none" else used, prompt)
        return verdict(case, answer, secret)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mem_probe.py", description=__doc__)
    parser.add_argument("--cli", choices=CLIS, required=True)
    parser.add_argument("--case", choices=CASES, required=True)
    parser.add_argument(
        "--hook",
        help=f"the hook command to probe, in place of the fixture hook, or of the guard "
        f"of rig mem in the guard case. The delivery case plants its fact in "
        f"$RIG_MEM_HOME/{FACT_FILE}",
    )
    args = parser.parse_args(argv)
    try:
        result = probe(args.cli, args.case, args.hook)
    except (SetupError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except ProbeError as e:
        result = f"FAIL {e}"
    print(f"{args.case} {args.cli}: {result}")
    return 0 if result == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
