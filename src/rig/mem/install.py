"""Add the hooks of rig mem to the config of the agent CLIs, and remove them again."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import time
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rig.errors import RigError
from rig.mem.state import CLIS, state_dir

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


@dataclass(frozen=True)
class Entry:
    event: str
    matcher: str | None
    word: str
    timeout: int


GUARDED = "Bash|Read|Edit|Write|NotebookEdit|Grep|Glob"
FILES = {
    "claude": ".claude/settings.json",
    "codex": ".codex/hooks.json",
    "gemini": ".gemini/settings.json",
}
ENTRIES = {
    "claude": (
        Entry("SessionStart", None, "start", 5),
        Entry("UserPromptSubmit", None, "prompt", 5),
        Entry("PreToolUse", GUARDED, "guard", 5),
    ),
    "codex": (
        Entry("SessionStart", None, "start", 5),
        Entry("UserPromptSubmit", None, "prompt", 5),
        Entry("PreToolUse", None, "guard", 5),
    ),
    "gemini": (
        Entry("SessionStart", None, "start", 5000),
        Entry("BeforeAgent", None, "prompt", 5000),
        Entry("PreCompress", None, "compact", 5000),
    ),
}
DEFAULT_BIN = "$HOME/.nix-profile/bin/rig"
NO_OP = {"type": "command", "command": "true"}
CHECK_TIMEOUT = 10


@dataclass(frozen=True)
class Wanted:
    event: str
    key: str
    matcher: str | None
    hook: dict[str, str | int]


def entries(cli: str) -> list[Wanted]:
    binary = os.environ.get("RIG_MEM_BIN") or DEFAULT_BIN
    return [
        Wanted(
            e.event,
            f'rig" mem hook {e.word}',
            e.matcher,
            {
                "type": "command",
                "command": f'"{binary}" mem hook {e.word} --cli {cli} || true',
                "timeout": e.timeout,
            },
        )
        for e in ENTRIES[cli]
    ]


def check_binary() -> None:
    """Refuse a rig that a hook command cannot name, or that has no mem command."""
    given = os.environ.get("RIG_MEM_BIN")
    binary = Path(given) if given else Path.home() / ".nix-profile" / "bin" / "rig"
    fix = "install rig 0.5.0 or later, or set RIG_MEM_BIN to the full path of one"
    if given and (not binary.is_absolute() or binary.name != "rig" or set('"$`\\') & set(given)):
        raise RigError(f"RIG_MEM_BIN is not a full path to a file named rig: {given}", fix)
    try:
        found = (
            subprocess.run(
                [binary, "mem", "--help"],
                check=False,
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=CHECK_TIMEOUT,
            ).returncode
            == 0
        )
    except OSError, subprocess.TimeoutExpired:
        found = False
    if not found:
        raise RigError(f"{binary} is missing or has no mem command", fix)


def ours(groups: list[Any], key: str) -> Iterator[tuple[int, int]]:
    """Yield (group index, hook index) of each hook that has the key."""
    for g, group in enumerate(groups):
        hooks = group.get("hooks") if isinstance(group, dict) else None
        for h, hook in enumerate(hooks if isinstance(hooks, list) else ()):
            command = hook.get("command") if isinstance(hook, dict) else None
            if isinstance(command, str) and key in command:
                yield g, h


def merge(config: dict[str, Any], entries: list[Wanted]) -> dict[str, Any]:
    """The config with each entry: replaced where it is, else added as the last group."""
    new = deepcopy(config)
    hooks = new.setdefault("hooks", {})
    for entry in entries:
        groups = hooks.setdefault(entry.event, [])
        found = list(ours(groups, entry.key))
        matcher = {"matcher": entry.matcher} if entry.matcher else {}
        if not found:
            groups.append({**matcher, "hooks": [dict(entry.hook)]})
        for g, h in found:
            group = groups[g]
            group["hooks"][h] = dict(entry.hook)
            if len(group["hooks"]) == 1:
                group.pop("matcher", None)
                group.update(matcher)
    return new


def remove(config: dict[str, Any], entries: list[Wanted], created: set[str]) -> dict[str, Any]:
    """The config without the entries. The position of each other group and hook stays.

    created names the event lists, and "hooks", that the config did not have before the entries.
    """
    new = deepcopy(config)
    hooks = new.get("hooks", {})
    for entry in entries:
        groups = hooks.get(entry.event, [])
        for g, h in reversed(list(ours(groups, entry.key))):
            held = groups[g]["hooks"]
            if h < len(held) - 1:
                held[h] = dict(NO_OP)
                continue
            del held[h]
            if not held and g == len(groups) - 1:
                del groups[g]
            elif not held:
                groups[g].pop("matcher", None)
        if entry.event in created and not hooks.get(entry.event, True):
            del hooks[entry.event]
    if "hooks" in created and not new.get("hooks", True):
        del new["hooks"]
    return new


def parse(data: bytes | None, path: Path, entries: list[Wanted]) -> dict[str, Any]:
    fix = f"correct {path}, then run this again"
    try:
        config = {} if data is None else json.loads(data)
    except ValueError:
        raise RigError(f"{path} is not JSON", fix) from None
    hooks = config.get("hooks", {}) if isinstance(config, dict) else None
    if not isinstance(hooks, dict) or any(
        not isinstance(hooks.get(e.event, []), list) for e in entries
    ):
        raise RigError(f"{path} does not have the form of a hook config", fix)
    return config


def read_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def backup(path: Path, data: bytes, mode: int) -> None:
    stem = f"{path}.before-mem-{time.strftime('%Y%m%d-%H%M%S')}"
    name, number = stem, 1
    while True:
        try:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            break
        except FileExistsError:
            number += 1
            name = f"{stem}-{number}"
    with open(fd, "wb") as out:
        os.fchmod(fd, mode)
        out.write(data)


def rewrite(
    path: Path,
    entries: list[Wanted],
    change: Callable[[dict[str, Any]], dict[str, Any]],
    tries: int = 3,
    drop_empty: bool = False,
) -> bool:
    """Replace the config at path with change(config). Return False when nothing changes."""
    target = Path(os.path.realpath(path))
    for _ in range(tries):
        data = read_bytes(target)
        config = parse(data, path, entries)
        new = change(config)
        drop = drop_empty and data is not None and new == {} and not path.is_symlink()
        if new == config and not drop:
            return False
        if data is not None and not os.access(target, os.W_OK):
            raise RigError(
                f"{path} leads to a read-only file: {target}",
                "add the hooks where that file is made, or replace it with a writable file",
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        mode = 0o600 if data is None else stat.S_IMODE(target.stat().st_mode)
        fd, temporary = tempfile.mkstemp(prefix=".rig-mem-", dir=target.parent)
        try:
            with open(fd, "wb") as out:
                os.fchmod(fd, mode)
                out.write((json.dumps(new, indent=2, ensure_ascii=False) + "\n").encode())
            if read_bytes(target) != data:
                continue
            if data is not None:
                backup(path, data, mode)
            if drop:
                target.unlink()
            else:
                os.replace(temporary, target)
            return True
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temporary)
    raise RigError(
        f"{path} changed {tries} times while rig wrote it", "close the CLI, then run this again"
    )


def write_config(path: Path, entries: list[Wanted], tries: int = 3) -> bool:
    return rewrite(path, entries, lambda config: merge(config, entries), tries)


def record_path(home: Path, cli: str) -> Path:
    return state_dir(home) / "install" / f"{cli}.json"


def created_by_install(home: Path, cli: str) -> set[str]:
    try:
        return set(json.loads(record_path(home, cli).read_bytes()))
    except OSError, ValueError, TypeError:
        return set()


def install_one(home: Path, cli: str) -> None:
    path, wanted = home / FILES[cli], entries(cli)
    data = read_bytes(path)
    config = parse(data, path, wanted)
    absent = {e.event for e in wanted if e.event not in config.get("hooks", {})}
    absent |= {
        name
        for name, missing in (("hooks", "hooks" not in config), ("file", data is None))
        if missing
    }
    if write_config(path, wanted):
        record = record_path(home, cli)
        absent |= created_by_install(home, cli)
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(json.dumps(sorted(absent)))


def uninstall_one(home: Path, cli: str) -> None:
    wanted = entries(cli)
    created = created_by_install(home, cli)
    rewrite(
        home / FILES[cli],
        wanted,
        lambda config: remove(config, wanted, created),
        drop_empty="file" in created,
    )
    record_path(home, cli).unlink(missing_ok=True)


def each(home: Path, clis: list[str], act: Callable[[Path, str], None]) -> list[RigError]:
    """Run act for each CLI, and return the error of each one that failed."""
    errors = []
    for cli in clis:
        try:
            act(home, cli)
        except RigError as e:
            errors.append(RigError(f"{cli}: {e.msg}", e.fix))
        except (OSError, ValueError) as e:
            errors.append(
                RigError(
                    f"{cli}: cannot write {home / FILES[cli]}: {e}",
                    "correct the file or its permissions, then run this again",
                )
            )
    return errors


def untrusted(home: Path, config: dict[str, Any], wanted: list[Wanted]) -> list[str]:
    """The events whose hook Codex has no trust entry for."""
    import re
    import tomllib

    try:
        state = tomllib.loads((home / ".codex" / "config.toml").read_text())["hooks"]["state"]
        trusted = set(state.keys())
    except OSError, ValueError, KeyError, TypeError, AttributeError:
        trusted = set()
    path = home / FILES["codex"]
    paths = {str(path), os.path.realpath(path)}
    hooks = config.get("hooks", {})
    found = []
    for entry in wanted:
        event = re.sub(r"(?<!^)(?=[A-Z])", "_", entry.event).lower()
        for g, h in ours(hooks.get(entry.event, []), entry.key):
            if not any(f"{place}:{event}:{g}:{h}" in trusted for place in paths):
                found.append(entry.event)
    return found


def problems(home: Path, cli: str) -> list[tuple[str, str]]:
    """(event, state) of each entry of a CLI that is not in order."""
    wanted = entries(cli)
    config = parse(read_bytes(home / FILES[cli]), home / FILES[cli], wanted)
    hooks = config.get("hooks", {})
    found = []
    for entry in wanted:
        if not any(ours(hooks.get(entry.event, []), entry.key)):
            found.append((entry.event, "missing"))
        elif merge(config, [entry]) != config:
            found.append((entry.event, "changed"))
    if cli == "codex":
        bad = {event for event, _ in found}
        found += [
            (event, "not trusted") for event in untrusted(home, config, wanted) if event not in bad
        ]
    return found


def codex_trust(home: Path) -> str:
    wanted = entries("codex")
    config = parse(read_bytes(home / FILES["codex"]), home / FILES["codex"], wanted)
    return "not trusted" if untrusted(home, config, wanted) else "trusted"


def state_of(home: Path, cli: str) -> str:
    """The state of the hooks of a CLI, in words without a path."""
    try:
        found = {state for _, state in problems(home, cli)} - {"not trusted"}
        if found:
            return ", ".join(sorted(found))
        return (
            "not trusted" if cli == "codex" and codex_trust(home) == "not trusted" else "installed"
        )
    except RigError, OSError:
        return "cannot be read"


def chosen(names: list[str]) -> list[str]:
    unknown = [name for name in names if name not in CLIS]
    if unknown:
        raise RigError(
            f"unknown CLI: {', '.join(unknown)}", f"give some of {', '.join(CLIS)}, or no name"
        )
    return [cli for cli in CLIS if not names or cli in names]
