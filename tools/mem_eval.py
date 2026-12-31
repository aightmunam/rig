#!/usr/bin/env python3
"""Measure the recall of rig mem on real past prompts. \
It prints counts and scores, never a prompt or a note."""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import re
import sys
import tempfile
import traceback
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))

try:
    from rig.domain.access import ACCESS, Folder, private_roots
    from rig.domain.notes import claude_name
    from rig.domain.recall import recall_text
    from rig.errors import RigError
    from rig.mem.access import mem_home, read_folders
    from rig.mem.hooks import repo_name
    from rig.mem.notes import below, load_notes, shown
    from rig.mem.recall import recall
except Exception:
    if __name__ != "__main__":
        raise
    traceback.print_exc()
    sys.exit(2)

TYPED_SOURCES = {"t3-code": ("sdk",), "cli": ("typed", "queued", "suggestion_accepted")}
EVAL = Path.home() / ".local/state/rig/mem/eval"
RANKING = (SRC / "rig/domain/recall.py", SRC / "rig/mem/recall.py")
PER_SESSION = 20
FINAL_PER_KIND = 25
SETS = ("tune", "final")
SEED = 1
AGENT_MESSAGE = "[T3 Code"
SLASH_COMMAND = re.compile(r"/[\w:-]+(\s|$)")
MIN_USEFUL = 0.5
MIN_QUIET = 0.8


def share(part: float, whole: float) -> float:
    return part / whole if whole else 0.0


def score(rows: list) -> dict:
    """Score one row for each prompt.

    A row says whether the prompt needs a note, and for each returned note whether it is useful.
    """
    returned = [useful for row in rows for useful in row["useful"]]
    no_need = [row for row in rows if not row["need"]]
    useful = share(sum(returned), len(returned))
    quiet = share(sum(not row["useful"] for row in no_need), len(no_need))
    return {"useful": useful, "quiet": quiet, "pass": useful >= MIN_USEFUL and quiet >= MIN_QUIET}


def real_mix_useful(rows: list, need_share: float) -> float:
    """The useful share of the returned notes when need_share of the prompts need a note."""
    returned = useful = 0.0
    for need, weight in ((True, need_share), (False, 1 - need_share)):
        kind = [row["useful"] for row in rows if row["need"] == need]
        returned += weight * share(sum(len(marks) for marks in kind), len(kind))
        useful += weight * share(sum(sum(marks) for marks in kind), len(kind))
    return share(useful, returned)


def repeats(rows: list) -> int:
    """How many useful notes were returned for an earlier prompt of the same session."""
    seen, count = set(), 0
    for row in sorted(rows, key=lambda row: row["time"]):
        pairs = [(row["session"], note) for note in row["notes"]]
        count += sum(useful and pair in seen for useful, pair in zip(row["useful"], pairs))
        seen.update(pairs)
    return count


def useful_among(rows: list, field: str) -> int:
    """How many useful notes a field of their row names."""
    return sum(
        useful and note in row[field]
        for row in rows
        for useful, note in zip(row["useful"], row["notes"])
    )


class SetupError(Exception):
    pass


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def moment(value) -> datetime | None:
    """The time of an ISO timestamp with a zone, else None."""
    try:
        found = datetime.fromisoformat(value)
    except TypeError, ValueError:
        return None
    return found if found.tzinfo else None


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


def joined_parts(content: list) -> str | None:
    """The text of the parts of a message. A message with a tool result has none."""
    if any(not isinstance(part, dict) or part.get("type") == "tool_result" for part in content):
        return None
    texts = [part.get("text") for part in content if part.get("type") == "text"]
    return "\n".join(texts) if strings(texts) else None


def typed_text(line: dict) -> str:
    """The prompt that the user typed on a line, else an empty string.

    The format is not ours, so a field can be odd.
    """
    typed = TYPED_SOURCES.get(str(line.get("entrypoint")), ())
    if (
        line.get("type") != "user"
        or line.get("isMeta")
        or line.get("isSidechain")
        or line.get("promptSource") not in typed
    ):
        return ""
    message = line.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):
        content = joined_parts(content)
    text = content.strip() if isinstance(content, str) else ""
    return "" if text.startswith(AGENT_MESSAGE) or SLASH_COMMAND.match(text) else text


def throwaway(cwd: Path) -> bool:
    """A test tool runs its prompts in a new hidden folder and removes it.

    The user typed none of them.
    """
    return cwd.name.startswith(".") and not cwd.is_dir()


def shared_cwd(cwd: str, home: Path, folders) -> bool:
    if not os.path.isabs(cwd):
        return False
    real = os.path.realpath(cwd)
    closed = (*private_roots(home, folders), *folders.scratch, *folders.exclude)
    return below(real, folders.shared) and not below(real, closed)


def hook_repo(repo: str) -> str:
    """The repo as a hook gives it, also when the evaluation has another home than the user."""
    return repo.removeprefix(claude_name(os.path.realpath(Path.home())) + "-")


def prompt_repo(cwd: Path, home: Path, folders) -> str:
    """The repo of a session folder.

    A deleted worktree gets the checkout that one of its parent folders names.
    """
    name = repo_name(cwd, home)
    if not name and not cwd.is_dir():
        named = (
            folder
            for part in reversed(cwd.parts[1:])
            for root in folders.shared
            for folder in (root / part, root)
            if folder.name == part and (folder / ".git").is_dir()
        )
        checkout = next(named, None)
        name = repo_name(checkout, home) if checkout else ""
    return hook_repo(name)


def candidates(home: Path) -> list:
    """Each typed prompt of a shared folder once, with its earliest time.

    They are in the sample order of SEED.
    """
    folders = read_folders(home)
    found = {}
    for path in sorted(home.glob(".claude/projects/*/*.jsonl")):
        for line in session_lines(path):
            text = typed_text(line)
            cwd, time = str(line.get("cwd") or ""), moment(line.get("timestamp"))
            if (
                text
                and time
                and (text not in found or time < moment(found[text]["time"]))
                and shared_cwd(cwd, home, folders)
                and not throwaway(Path(cwd))
            ):
                found[text] = {
                    "id": digest(text)[:16],
                    "prompt": text,
                    "repo": prompt_repo(Path(cwd), home, folders),
                    "time": line["timestamp"],
                    "session": path.stem,
                }
    return sorted(found.values(), key=lambda c: digest(f"{SEED}\0{c['prompt']}"))


def pick(pool: list, count: int, kept: list = (), taken: set = frozenset()) -> list:
    """The kept rows, then more of the pool up to count, with at most PER_SESSION of one session.

    A prompt in taken is never picked.
    """
    picked = list(kept)
    of_session = Counter(row["session"] for row in kept)
    taken = taken | {row["prompt"] for row in kept}
    for candidate in pool:
        if (
            len(picked) < count
            and candidate["prompt"] not in taken
            and of_session[candidate["session"]] < PER_SESSION
        ):
            picked.append(candidate)
            of_session[candidate["session"]] += 1
    return picked


def write_rows(path: Path, rows: list) -> None:
    """Replace the file in one step. mkstemp makes it with mode 600."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=path.parent)
    with os.fdopen(handle, "w") as out:
        out.writelines(json.dumps(row) + "\n" for row in rows)
    os.replace(temp, path)


def shared_notes(home: Path) -> list:
    """The notes that the prompt hook can show in a shared folder."""
    return [
        n for n in load_notes(home, read_folders(home)) if n.scope in ACCESS[Folder.WORK].recall
    ]


def file_hash(*paths: Path) -> str:
    return hashlib.sha256(b"".join(path.read_bytes() for path in paths)).hexdigest()


def note_times(path: Path) -> tuple:
    """When a note was made and last edited.

    Made is the birth time where the system has it, else the last edit.
    """
    found = path.stat()
    return tuple(
        datetime.fromtimestamp(seconds, UTC)
        for seconds in (getattr(found, "st_birthtime", found.st_mtime), found.st_mtime)
    )


def rows_path(name: str) -> Path:
    return EVAL / f"{name}.jsonl"


def strings(value) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def text(value) -> bool:
    return isinstance(value, str)


def flag(value) -> bool:
    return isinstance(value, bool)


SET_FIELDS = {"id": text, "prompt": text, "repo": text, "time": moment, "session": text}
NOTE_FIELDS = {"path": text, "name": text, "description": text}
LABEL_FIELDS = {"id": text, "notes": strings}
RUN_FIELDS = {
    "id": text,
    "notes": strings,
    "newer": strings,
    "edited": strings,
    "ranking": text,
    "labels": text,
}
MARK_FIELDS = {"id": text, "note": text, "useful": flag}


def parsed_row(place: str, line: str, fields: dict) -> dict:
    try:
        row = json.loads(line)
    except ValueError:
        raise SetupError(f"{place}: not JSON") from None
    if (
        not isinstance(row, dict)
        or not all(key in row and check(row[key]) for key, check in fields.items())
        or not flag(row.get("skip", False))
    ):
        raise SetupError(f"{place}: need the fields {', '.join(fields)} with their types")
    return row


def read_rows(name: str, fields: dict, ids=None, key: tuple = ("id",)) -> list:
    """The (line number, row) pairs of a file of the evaluation.

    ids are the ids that a row can have. Two rows cannot have the same values in the key fields.
    """
    path = rows_path(name)
    if not path.exists():
        raise SetupError(f"{path} is missing")
    rows, seen = [], set()
    for number, line in enumerate(
        path.read_text(encoding="utf-8", errors="replace").split("\n"), 1
    ):
        if not line.strip():
            continue
        row = parsed_row(f"{path}:{number}", line, fields)
        if ids is not None and row["id"] not in ids:
            raise SetupError(f"{path}:{number}: unknown id")
        if (this := tuple(row[field] for field in key)) in seen:
            raise SetupError(f"{path}:{number}: a second row with the same {' and '.join(key)}")
        seen.add(this)
        rows.append((number, row))
    return rows


def filled_rows(name: str, fields: dict, ids=None, key: tuple = ("id",)) -> list:
    rows = read_rows(name, fields, ids, key)
    if not rows:
        raise SetupError(f"{rows_path(name)} is empty")
    return rows


def listed_notes() -> set:
    return {row["path"] for _, row in filled_rows("notes", NOTE_FIELDS, key=("path",))}


def labelled_prompts(name: str) -> tuple:
    """The (line number, row) pairs of the prompts that score takes, and the label of each id."""
    prompts = filled_rows(name, SET_FIELDS)
    listed = listed_notes()
    labels = {}
    for number, row in filled_rows(
        f"{name}-labels", LABEL_FIELDS, {row["id"] for _, row in prompts}
    ):
        if not listed.issuperset(row["notes"]):
            raise SetupError(
                f"{rows_path(f'{name}-labels')}:{number}: a note path is not in notes.jsonl"
            )
        labels[row["id"]] = row
    for number, row in prompts:
        if row["id"] not in labels:
            raise SetupError(f"{rows_path(name)}:{number}: no label in {name}-labels.jsonl")
    prompts = [(number, row) for number, row in prompts if not labels[row["id"]].get("skip")]
    return (first_of_each_kind(prompts, labels) if name == "final" else prompts), labels


def sample_set(name: str, count: int) -> None:
    """Add prompts to a set.

    The note list of the first sample stays, because labels can depend on it.
    """
    own, other = (
        [row for _, row in read_rows(s, SET_FIELDS)] if rows_path(s).exists() else []
        for s in (name, *(s for s in SETS if s != name))
    )
    home = mem_home()
    rows = pick(candidates(home), count, own, {row["prompt"] for row in other})
    if not rows_path("notes").exists():
        write_rows(
            rows_path("notes"),
            [
                {"path": str(n.path), "name": n.name, "description": n.description}
                for n in shared_notes(home)
            ],
        )
    write_rows(rows_path(name), rows)
    print(f"{name}: {len(rows)} prompts, {len(rows) - len(own)} added")


def run_set(name: str) -> None:
    """Write for each prompt the notes that the prompt hook would show.

    It takes each prompt as the first of its session. The hook leaves out the notes that the session
    saw before, and shows the next ones that fit. run does not.
    """
    target = rows_path(f"{name}-run")
    if name == "final" and target.exists():
        raise SetupError(f"{target} exists. final runs one time only, it is not for tuning")
    labelled_prompts(name)
    hashes = {"ranking": file_hash(*RANKING), "labels": file_hash(rows_path(f"{name}-labels"))}
    home = mem_home()
    listed = listed_notes()
    notes = [
        dataclasses.replace(n, repo=hook_repo(n.repo))
        for n in shared_notes(home)
        if str(n.path) in listed
    ]
    if gone := len(listed - {str(n.path) for n in notes}):
        raise SetupError(
            f"{rows_path('notes')}: {gone} of {len(listed)} notes are not among "
            "the shared notes now"
        )
    rows = []
    for _, row in filled_rows(name, SET_FIELDS):
        _, used = recall_text(
            recall(notes, row["prompt"], row["repo"]), lambda path: shown(path, home)
        )
        times = {str(n.path): note_times(n.path) for n in used}
        asked = moment(row["time"])
        rows.append(
            {
                "id": row["id"],
                "notes": list(times),
                "newer": [path for path, (made, _) in times.items() if made > asked],
                "edited": [path for path, (_, edited) in times.items() if edited > asked],
                **hashes,
            }
        )
    write_rows(target, rows)
    print(f"{name}: {len(rows)} prompts, {sum(len(row['notes']) for row in rows)} notes returned")


def first_of_each_kind(prompts: list, labels: dict) -> list:
    """The first prompts in sample order that need a note, and the first that need none."""
    kinds = (
        [p for p in prompts if labels[p[1]["id"]]["notes"]],
        [p for p in prompts if not labels[p[1]["id"]]["notes"]],
    )
    for kind, words in zip(kinds, ("need a note", "need none")):
        if len(kind) < FINAL_PER_KIND:
            raise SetupError(
                f"final has {len(kind)} prompts that {words}, not {FINAL_PER_KIND}. "
                "Sample and label more"
            )
    return [prompt for kind in kinds for prompt in kind[:FINAL_PER_KIND]]


def current_run(name: str, ids) -> dict:
    """The run row of each id. A run of another ranking or of other labels is refused."""
    ranking, labels = file_hash(*RANKING), file_hash(rows_path(f"{name}-labels"))
    run = {}
    for number, row in read_rows(f"{name}-run", RUN_FIELDS, ids):
        place = f"{rows_path(f'{name}-run')}:{number}"
        if row["ranking"] != ranking:
            fix = "the result is for another ranking" if name == "final" else f"run {name} again"
            raise SetupError(f"{place}: recall.py is different now, {fix}")
        if row["labels"] != labels:
            raise SetupError(
                f"{place}: "
                + (
                    "the labels changed after the only run"
                    if name == "final"
                    else f"the labels are different now, run {name} again"
                )
            )
        run[row["id"]] = row
    return run


def scored_rows(name: str, prompts: list, labels: dict) -> list:
    """The run row of each prompt: its session, its time, its need and the marks of its notes."""
    ids = labels.keys()
    run = current_run(name, ids)
    if name == "final":
        marks = {
            (row["id"], row["note"]): row["useful"]
            for _, row in read_rows("final-marks", MARK_FIELDS, ids, ("id", "note"))
        }
    scored = []
    for number, row in prompts:
        key, wanted = row["id"], labels[row["id"]]["notes"]
        if key not in run:
            raise SetupError(f"{rows_path(name)}:{number}: no row in {name}-run.jsonl")
        if name == "final" and any((key, note) not in marks for note in run[key]["notes"]):
            raise SetupError(
                f"{rows_path(name)}:{number}: a returned note has no mark in final-marks.jsonl"
            )
        useful = [
            marks[key, note] if name == "final" else note in wanted for note in run[key]["notes"]
        ]
        scored.append(
            {
                **run[key],
                "session": row["session"],
                "time": moment(row["time"]),
                "need": bool(wanted),
                "useful": useful,
            }
        )
    return scored


def final_facts(scored: list, labels: dict) -> list:
    """The result of final at the real mix of prompts, and without the sessions of tune."""
    needs = [bool(label["notes"]) for label in labels.values() if not label.get("skip")]
    tuned = {row["session"] for _, row in filled_rows("tune", SET_FIELDS)}
    fresh = [row for row in scored if row["session"] not in tuned]
    facts = [
        (
            f"useful {real_mix_useful(scored, share(sum(needs), len(needs))):.2f} at the real mix, "
            f"{sum(needs)} of {len(needs)} prompts need a note"
        )
    ]
    if not fresh:
        return [*facts, "0 prompts are from no session of tune"]
    result = score(fresh)
    return [
        *facts,
        (
            f"{len(fresh)} prompts ({sum(row['need'] for row in fresh)} need a note) are from no "
            f"session of tune: useful {result['useful']:.2f}, quiet {result['quiet']:.2f}"
        ),
    ]


def score_set(name: str) -> int:
    prompts, labels = labelled_prompts(name)
    scored = scored_rows(name, prompts, labels)
    result = score(scored)
    need = [row for row in scored if row["need"]]
    useful = sum(sum(row["useful"]) for row in scored)
    facts = [
        (
            f"useful {result['useful']:.2f} (bar {MIN_USEFUL:.2f}), quiet {result['quiet']:.2f} "
            f"(bar {MIN_QUIET:.2f}): {'pass' if result['pass'] else 'FAIL'}"
        ),
        *(final_facts(scored, labels) if name == "final" else []),
        (
            f"{sum(len(row['useful']) for row in scored)} notes returned, "
            f"{sum(any(row['useful']) for row in need)} of {len(need)} prompts that need a note "
            "got a useful one"
        ),
        (
            f"{repeats(scored)} of {useful} useful notes are repeats in their session, "
            "which the prompt hook does not show"
        ),
        (
            f"{useful_among(scored, 'newer')} of {useful} useful notes are newer than their "
            "prompt, so they can come from its session"
        ),
        f"{useful_among(scored, 'edited')} of {useful} useful notes were edited after their prompt",
        f"skipped prompts: {sum(label.get('skip', False) for label in labels.values())}",
    ]
    for fact in facts:
        print(f"{name}: {fact}")
    return 0 if result["pass"] else 1


def main(argv: list | None = None) -> int:
    """Exit 0 when both bars pass, 1 when a score is below a bar, 2 for each error.

    An error never shows a text.
    """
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
        print(
            f"error: {e}" + (f"\nfix: {e.fix}" if isinstance(e, RigError) else ""), file=sys.stderr
        )
        return 2
    except Exception as e:  # noqa: BLE001 - exit 1 means a low score
        place = traceback.extract_tb(e.__traceback__)[-1]
        print(
            f"error: unexpected {type(e).__name__} at {place.filename}:{place.lineno}",
            file=sys.stderr,
        )
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
