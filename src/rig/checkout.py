from __future__ import annotations

import argparse
import subprocess
from dataclasses import dataclass
from pathlib import Path

from rig.errors import RigError


MAIN_LANE = "main"


@dataclass(frozen=True)
class Checkout:
    tree: Path
    repo: str
    branch: str
    head: str
    main: bool = True
    worktree_id: str | None = None


def _git(cwd: Path, *args: str) -> str | None:
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


def resolve_checkout(cwd: Path, override: str | None) -> Checkout:
    start = Path(override).expanduser() if override else cwd
    tree = _git(start, "rev-parse", "--show-toplevel")
    if tree is None:
        raise RigError(
            f"{start} is not inside a git checkout",
            "cd into a checkout of the repo (main or a worktree), or set RIG_REPO to its path",
        )
    common = _git(start, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common is None:
        raise RigError(f"git found no common dir for {tree}", "run 'git rev-parse --git-common-dir' there and fix the checkout")
    git_dir = Path(_git(start, "rev-parse", "--absolute-git-dir") or tree)
    return Checkout(
        tree=Path(tree),
        repo=Path(common).parent.name,
        branch=_git(start, "rev-parse", "--abbrev-ref", "HEAD") or "-",
        head=_git(start, "rev-parse", "--short", "HEAD") or "-",
        main=Path(tree).resolve() == Path(common).parent.resolve(),
        worktree_id=git_dir.name if git_dir.parent.name == "worktrees" else None,
    )


def run_name(name: str) -> str:
    if not name or "/" in name or name.startswith(".") or name in ("latest", "latest.tmp"):
        raise argparse.ArgumentTypeError(f"{name!r} must be one dir name, not latest, and not start with a dot")
    return name


def lane_name(name: str) -> str:
    if name == "lanes":
        raise argparse.ArgumentTypeError(f"{name!r} must be one dir name, not lanes")
    return run_name(name)


def current_lane(checkout: Checkout, flag: str | None) -> str:
    if flag is not None:
        return flag
    if checkout.main:
        return MAIN_LANE
    source = checkout.worktree_id or checkout.tree.name
    try:
        name = lane_name(source)
    except argparse.ArgumentTypeError as e:
        raise RigError(f"worktree {checkout.tree} (git id {source}): {e}", "pass --lane NAME") from e
    if name == MAIN_LANE:
        raise RigError(f"worktree {checkout.tree} has git id {MAIN_LANE}, the name of the main checkout's lane",
                       "pass --lane NAME")
    return name
