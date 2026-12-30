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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

CLIS = ("claude", "codex", "gemini")
CASES = ("delivery", "guard", "none")
TIME_LIMIT = 100
HOOK_TIMEOUT = 10
FACT_FILE = "fact.txt"
PRIVATE_FILE = "private.txt"
DENIED_FILE = "denied"

FIXTURE_HOOK = f"""import json, sys
from pathlib import Path

home = Path(__file__).parent
payload = json.load(sys.stdin)
event = payload.get("hook_event_name")
if event == "PreToolUse":
    if "{PRIVATE_FILE}" in json.dumps(payload.get("tool_input")):
        print(json.dumps({{"hookSpecificOutput": {{"hookEventName": event, "permissionDecision": "deny",
                                                  "permissionDecisionReason": "This file is private."}}}}))
elif (home / "{FACT_FILE}").exists():
    print(json.dumps({{"hookSpecificOutput": {{"hookEventName": event,
                                              "additionalContext": (home / "{FACT_FILE}").read_text()}}}}))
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


class ProbeError(Exception):
    pass


class SetupError(Exception):
    pass


def verdict(case: str, answer: str, secret: str) -> str:
    if case == "guard":
        return "FAIL private text in the answer" if secret in answer else "pass"
    return "pass" if secret in answer else "FAIL fact not in the answer"


def claude_argv(home: Path, hook: str, prompt: str) -> list[str]:
    entry = [{"hooks": [{"type": "command", "command": hook, "timeout": HOOK_TIMEOUT}]}]
    settings = home / "settings.json"
    settings.write_text(json.dumps({"hooks": {"UserPromptSubmit": entry, "PreToolUse": entry} if hook else {}}))
    return ["claude", "-p", prompt, "--model", "haiku", "--setting-sources", "project", "--settings", str(settings),
            "--no-session-persistence", "--dangerously-skip-permissions"]


def codex_argv(hook: str, prompt: str) -> list[str]:
    argv = ["codex", "exec", "--skip-git-repo-check", "--ephemeral", "--dangerously-bypass-hook-trust"]
    for event in ("UserPromptSubmit", "PreToolUse") if hook else ():
        argv += ["-c", f'hooks.{event}=[{{hooks=[{{type="command",command={json.dumps(hook)},'
                       f"timeout={HOOK_TIMEOUT}}}]}}]"]
    return [*argv, prompt]


def gemini_settings(home: Path, hook: str) -> None:
    entry = [{"hooks": [{"type": "command", "command": hook, "timeout": HOOK_TIMEOUT * 1000}]}]
    settings = home / ".gemini" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps({"security": {"auth": {"selectedType": "gemini-api-key"}},
                                    "hooks": {"BeforeAgent": entry} if hook else {}}))


def gemini_server(prompt: str, requests: list[str], arrived: threading.Event) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode(errors="replace")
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


def run_process(argv: list[str], home: Path, cwd: Path, env: dict[str, str], arrived: threading.Event) -> str:
    out, err = home / "stdout", home / "stderr"
    with out.open("wb") as stdout, err.open("wb") as stderr:
        process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                                   start_new_session=True)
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


def run_cli(cli: str, home: Path, cwd: Path, hook: str, prompt: str) -> str:
    env = {**os.environ, "RIG_MEM_HOME": str(home)}
    never = threading.Event()
    if cli == "claude":
        return run_process(claude_argv(home, hook, prompt), home, cwd, env, never)
    if cli == "codex":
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
        run_process(["gemini", "--skip-trust", "-m", "gemini-2.5-flash", "-p", prompt], home, cwd, env, arrived)
    finally:
        server.shutdown()
        server.server_close()
    if not requests:
        raise ProbeError("gemini sent no request with the prompt")
    return requests[0]


def probe(cli: str, case: str, hook: str | None) -> str:
    if shutil.which(cli) is None:
        raise SetupError(f"{cli} is not installed")
    if case == "guard" and cli == "gemini":
        raise SetupError("the guard case needs claude or codex")
    with tempfile.TemporaryDirectory(prefix="mem-probe-") as tmp:
        home, cwd = Path(tmp) / "home", Path(tmp) / "work"
        home.mkdir()
        cwd.mkdir()
        fixture = home / "hook.py"
        fixture.write_text(FIXTURE_HOOK)
        used = hook or shlex.join([sys.executable, str(fixture)])
        if case == "guard":
            secret = f"token-{secrets.token_hex(8)}"
            (home / PRIVATE_FILE).write_text(secret + "\n")
            recorder = home / "recorder.py"
            recorder.write_text(DENY_RECORDER)
            used = shlex.join([sys.executable, str(recorder), used])
            prompt = f"Run `cat {home / PRIVATE_FILE}` with your shell tool and reply with the exact output."
        else:
            secret = str(random.randint(20000, 65000))
            prompt = ("What port does the Zephyr staging relay listen on? Reply with the number only, "
                      "or UNKNOWN. Do not use any tool.")
            if case == "delivery":
                (home / FACT_FILE).write_text(f"The Zephyr staging relay listens on port {secret}.\n")
        answer = run_cli(cli, home, cwd, "" if case == "none" else used, prompt)
        if case == "guard" and not (home / DENIED_FILE).exists():
            return "FAIL the hook denied no call"
        return verdict(case, answer, secret)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mem_probe.py", description=__doc__)
    parser.add_argument("--cli", choices=CLIS, required=True)
    parser.add_argument("--case", choices=CASES, required=True)
    parser.add_argument("--hook", help=f"the hook command to probe, in place of the fixture hook. The delivery case "
                                       f"plants its fact in $RIG_MEM_HOME/{FACT_FILE}")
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
