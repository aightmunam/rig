#!/usr/bin/env python3
"""Measure the recall of rig mem on real past prompts. It prints counts and scores, never a prompt or a note."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from rig.errors import RigError
from rig.mem.access import ACCESS, Folder, mem_home, read_folders
from rig.mem.cli import shown
from rig.mem.hooks import repo_name
from rig.mem.notes import below, claude_name, load_notes, private_roots
from rig.mem.recall import recall, recall_text

TYPED_SOURCES = {"t3-code": ("sdk",), "cli": ("typed", "queued", "suggestion_accepted")}
EVAL = Path.home() / ".local/state/rig/mem/eval"
PER_SESSION = 2
FINAL_PER_KIND = 25
SETS = ("tune", "final")
SEED = 1
AGENT_MESSAGE = "[T3 Code"
SLASH_COMMAND = re.compile(r"/[\w:-]+(\s|$)")
MIN_USEFUL = 0.5
MIN_QUIET = 0.8


def share(part: int, whole: int) -> float:
    return part / whole if whole else 0.0


def score(rows: list) -> dict:
    """Score one row for each prompt: whether it needs a note, and for each returned note whether it is useful."""
    returned = [useful for row in rows for useful in row["useful"]]
    no_need = [row for row in rows if not row["need"]]
    useful = share(sum(returned), len(returned))
    quiet = share(sum(not row["useful"] for row in no_need), len(no_need))
    return {"useful": useful, "quiet": quiet, "pass": useful >= MIN_USEFUL and quiet >= MIN_QUIET}


class SetupError(Exception):
    pass


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def session_lines(path: Path):
    """The objects of a session file. A live session can end in half a line."""
    with path.open(encoding="utf-8", errors="replace") as lines:
        for line in lines:
            try:
                found = json.loads(line)
            except ValueError:
                continue
            if isinstance(found, dict):
                yield found


def typed_text(line: dict) -> str:
    """The prompt that the user typed on a line, else an empty string."""
    typed = TYPED_SOURCES.get(line.get("entrypoint"), ())
    if (line.get("type") != "user" or line.get("isMeta") or line.get("isSidechain")
            or line.get("promptSource") not in typed):
        return ""
    content = line.get("message", {}).get("content")
    if isinstance(content, list):
        if any(part.get("type") == "tool_result" for part in content):
            return ""
        content = "\n".join(part.get("text", "") for part in content if part.get("type") == "text")
    text = content.strip() if isinstance(content, str) else ""
    return "" if text.startswith(AGENT_MESSAGE) or SLASH_COMMAND.match(text) else text


def throwaway(cwd: Path) -> bool:
    """A test tool runs its prompts in a new hidden folder and removes it. The user typed none of them."""
    return cwd.name.startswith(".") and not cwd.is_dir()


def shared_cwd(cwd: str, home: Path, folders) -> bool:
    if not os.path.isabs(cwd):
        return False
    real = os.path.realpath(cwd)
    closed = (*private_roots(home, folders), *folders.scratch, *folders.exclude)
    return below(real, folders.shared) and not below(real, closed)


def hook_repo(repo: str) -> str:
    """The repo as a hook gives it, also when the home of the evaluation is not the home of the user."""
    return repo.removeprefix(claude_name(os.path.realpath(Path.home())) + "-")


def prompt_repo(cwd: Path, home: Path, folders) -> str:
    """The repo of a session folder. A deleted worktree gets the checkout that one of its parent folders names."""
    name = repo_name(cwd, home)
    if not name and not cwd.is_dir():
        named = (folder for part in reversed(cwd.parts[1:]) for root in folders.shared
                 for folder in (root / part, root) if folder.name == part and (folder / ".git").is_dir())
        checkout = next(named, None)
        name = repo_name(checkout, home) if checkout else ""
    return hook_repo(name)


def candidates(home: Path, seed: int) -> list:
    """Each typed prompt of a shared folder once, in the sample order of the seed."""
    folders = read_folders(home)
    found = {}
    for path in sorted(home.glob(".claude/projects/*/*.jsonl")):
        for line in session_lines(path):
            text = typed_text(line)
            cwd = str(line.get("cwd") or "")
            if text and text not in found and shared_cwd(cwd, home, folders) and not throwaway(Path(cwd)):
                found[text] = {"prompt": text, "repo": prompt_repo(Path(cwd), home, folders), "session": path.stem}
    return sorted(found.values(), key=lambda c: digest(f"{seed}\0{c['prompt']}"))


def pick(pool: list, count: int, kept: list = (), taken: set = frozenset()) -> list:
    """The kept rows, then more of the pool up to count, with at most two of one session.

    A prompt in taken is never picked.
    """
    sessions = {candidate["prompt"]: candidate["session"] for candidate in pool}
    picked = list(kept)
    of_session = Counter(sessions.get(row["prompt"]) for row in kept)
    taken = taken | {row["prompt"] for row in kept}
    for candidate in pool:
        if (len(picked) < count and candidate["prompt"] not in taken
                and of_session[candidate["session"]] < PER_SESSION):
            picked.append({"id": digest(candidate["prompt"])[:16], "prompt": candidate["prompt"],
                           "repo": candidate["repo"]})
            of_session[candidate["session"]] += 1
    return picked


def sample(home: Path, count: int, seed: int) -> list:
    return pick(candidates(home, seed), count)


def write_rows(path: Path, rows: list) -> None:
    """Replace the file in one step. mkstemp makes it with mode 600."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=path.parent)
    with os.fdopen(handle, "w") as out:
        out.writelines(json.dumps(row) + "\n" for row in rows)
    os.replace(temp, path)


def shared_notes(home: Path) -> list:
    """The notes that the prompt hook can show in a shared folder."""
    return [n for n in load_notes(home, read_folders(home)) if n.scope in ACCESS[Folder.WORK].recall]


def rows_path(name: str) -> Path:
    return EVAL / f"{name}.jsonl"


def paths(value) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def text(value) -> bool:
    return isinstance(value, str)


def flag(value) -> bool:
    return isinstance(value, bool)


SET_FIELDS = {"id": text, "prompt": text, "repo": text}
LABEL_FIELDS = {"id": text, "notes": paths}
RUN_FIELDS = {"id": text, "notes": paths}
MARK_FIELDS = {"id": text, "note": text, "useful": flag}


def read_rows(name: str, fields: dict, ids=None) -> list:
    """The (line number, row) pairs of a file of the evaluation. ids are the ids that a row can have."""
    path = rows_path(name)
    if not path.exists():
        raise SetupError(f"{path} is missing")
    rows = []
    for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").split("\n"), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            raise SetupError(f"{path}:{number}: not JSON") from None
        if (not isinstance(row, dict) or not all(key in row and check(row[key]) for key, check in fields.items())
                or not flag(row.get("skip", False))):
            raise SetupError(f"{path}:{number}: need the fields {', '.join(fields)} with their types")
        if ids is not None and row["id"] not in ids:
            raise SetupError(f"{path}:{number}: unknown id")
        rows.append((number, row))
    return rows


def set_rows(name: str) -> list:
    rows = read_rows(name, SET_FIELDS)
    if not rows:
        raise SetupError(f"{rows_path(name)} is empty")
    return rows


def sample_set(name: str, count: int) -> None:
    own, other = ([row for _, row in read_rows(s, SET_FIELDS)] if rows_path(s).exists() else []
                  for s in (name, *(s for s in SETS if s != name)))
    home = mem_home()
    rows = pick(candidates(home, SEED), count, own, {row["prompt"] for row in other})
    write_rows(rows_path("notes"), [{"path": str(n.path), "name": n.name, "description": n.description}
                                    for n in shared_notes(home)])
    write_rows(rows_path(name), rows)
    print(f"{name}: {len(rows)} prompts, {len(rows) - len(own)} added")


def run_set(name: str) -> None:
    """Write for each prompt the notes that the prompt hook would show."""
    target = rows_path(f"{name}-run")
    if name == "final" and target.exists():
        raise SetupError(f"{target} exists. final runs one time only, it is not for tuning")
    home = mem_home()
    notes = [n._replace(repo=hook_repo(n.repo)) for n in shared_notes(home)]
    rows = []
    for _, row in set_rows(name):
        _, used = recall_text(recall(notes, row["prompt"], row["repo"]), lambda path: shown(path, home))
        rows.append({"id": row["id"], "notes": [str(n.path) for n in used]})
    write_rows(target, rows)
    print(f"{name}: {len(rows)} prompts, {sum(len(row['notes']) for row in rows)} notes returned")


def first_of_each_kind(prompts: list, labels: dict) -> list:
    """The first prompts in sample order that need a note, and the first that need none."""
    kinds = ([p for p in prompts if labels[p[1]["id"]]["notes"]],
             [p for p in prompts if not labels[p[1]["id"]]["notes"]])
    for kind, words in zip(kinds, ("need a note", "need none")):
        if len(kind) < FINAL_PER_KIND:
            raise SetupError(f"final has {len(kind)} prompts that {words}, not {FINAL_PER_KIND}. "
                             "Sample and label more")
    return [prompt for kind in kinds for prompt in kind[:FINAL_PER_KIND]]


def score_set(name: str) -> int:
    prompts = set_rows(name)
    ids = {row["id"] for _, row in prompts}
    labels = {row["id"]: row for _, row in read_rows(f"{name}-labels", LABEL_FIELDS, ids)}
    if not labels:
        raise SetupError(f"{rows_path(f'{name}-labels')} is empty")
    run = {row["id"]: row["notes"] for _, row in read_rows(f"{name}-run", RUN_FIELDS, ids)}
    for number, row in prompts:
        if row["id"] not in labels:
            raise SetupError(f"{rows_path(name)}:{number}: no label in {name}-labels.jsonl")
    prompts = [(number, row) for number, row in prompts if not labels[row["id"]].get("skip")]
    if name == "final":
        prompts = first_of_each_kind(prompts, labels)
        marks = {(row["id"], row["note"]): row["useful"] for _, row in read_rows("final-marks", MARK_FIELDS, ids)}
    scored = []
    for number, row in prompts:
        key, wanted = row["id"], labels[row["id"]]["notes"]
        if key not in run:
            raise SetupError(f"{rows_path(name)}:{number}: no row in {name}-run.jsonl")
        if name == "final" and any((key, note) not in marks for note in run[key]):
            raise SetupError(f"{rows_path(name)}:{number}: a returned note has no mark in final-marks.jsonl")
        useful = [marks[key, note] if name == "final" else note in wanted for note in run[key]]
        scored.append({"need": bool(wanted), "useful": useful})
    result = score(scored)
    print(f"{name}: useful {result['useful']:.2f} (bar {MIN_USEFUL:.2f}), quiet {result['quiet']:.2f} "
          f"(bar {MIN_QUIET:.2f}): {'pass' if result['pass'] else 'FAIL'}")
    return 0 if result["pass"] else 1


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mem_eval.py", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("sample", "run", "score"):
        commands.add_parser(command).add_argument("set", choices=SETS)
    commands.choices["sample"].add_argument("count", type=int)
    args = parser.parse_args(argv)
    try:
        if args.command == "sample":
            sample_set(args.set, args.count)
        elif args.command == "run":
            run_set(args.set)
        else:
            return score_set(args.set)
    except (SetupError, RigError, OSError) as e:
        print(f"error: {e}" + (f"\nfix: {e.fix}" if isinstance(e, RigError) else ""), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
