from __future__ import annotations

import argparse
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from rig.domain.run import MAIN_LANE
from rig.errors import RigError


@dataclass(frozen=True)
class Checkout:
    tree: Path
    repo: str
    branch: str
    head: str
    main: bool = True
    worktree_id: str | None = None


# git sets these for a hook or an alias, and they win over git -C.
REPO_VARS = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_NAMESPACE",
        "GIT_PREFIX",
    }
)


def git_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in REPO_VARS}


def _git(cwd: Path, *args: str) -> str | None:
    r = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=False,
        capture_output=True,
        text=True,
        env=git_env(),
    )
    return r.stdout.strip() if r.returncode == 0 else None


def resolve_checkout(cwd: Path, override: str | None) -> Checkout:
    start = Path(override).expanduser() if override else cwd
    # Without a commit, git fails on HEAD after it printed the three paths.
    # So read the lines and not the exit code.
    r = subprocess.run(
        [
            "git",
            "-C",
            str(start),
            "rev-parse",
            "--path-format=absolute",
            "--show-toplevel",
            "--git-common-dir",
            "--absolute-git-dir",
            "--short",
            "HEAD",
        ],
        check=False,
        capture_output=True,
        text=True,
        env=git_env(),
    )
    lines = r.stdout.strip().split("\n")
    if lines == [""] and "not a git repository" not in r.stderr:
        raise RigError(
            f"git found no checkout in {start}:\n{r.stderr.strip()}",
            "fix the git error above, or set RIG_REPO to the path of a checkout",
        )
    if lines == [""]:
        raise RigError(
            f"{start} is not inside a git checkout",
            "cd into a checkout of the repo (main or a worktree), or set RIG_REPO to its path",
        )
    # A git older than 2.31 prints the unknown --path-format flag as the first line.
    if len(lines) not in (3, 4) or not all(Path(line).is_absolute() for line in lines[:3]):
        raise RigError(
            f"git printed unexpected paths for {start}: {lines}",
            "run git --version: rig needs git 2.31 or newer, and a checkout path without a newline",
        )
    tree, common, git_dir = map(Path, lines[:3])
    # The git dir of a bare clone or a submodule has the name of the repo itself.
    repo = common.parent.name if common.name.startswith(".") else common.name.removesuffix(".git")
    return Checkout(
        tree=tree,
        repo=repo,
        branch=_git(start, "rev-parse", "--abbrev-ref", "HEAD") or "-",
        head=lines[3] if len(lines) == 4 else "-",
        main=git_dir.resolve() == common.resolve(),
        worktree_id=git_dir.name if git_dir.parent.name == "worktrees" else None,
    )


def lane_name(name: str) -> str:
    if not name or "/" in name or name.startswith("."):
        raise argparse.ArgumentTypeError(f"{name!r} must be one dir name, and not start with a dot")
    return name


def run_name(name: str) -> str:
    if name in ("latest", "latest.tmp"):
        raise argparse.ArgumentTypeError(
            f"{name!r} names the link to the last evidence dir, so pick another name"
        )
    return lane_name(name)


def current_lane(checkout: Checkout, flag: str | None) -> str:
    if flag is not None:
        return flag
    if checkout.main:
        return MAIN_LANE
    source = checkout.worktree_id or checkout.tree.name
    try:
        name = lane_name(source)
    except argparse.ArgumentTypeError as e:
        raise RigError(
            f"worktree {checkout.tree} (git id {source}): {e}", "pass --lane NAME"
        ) from e
    if name == MAIN_LANE:
        raise RigError(
            f"worktree {checkout.tree} has git id {MAIN_LANE}, "
            "the name of the main checkout's lane",
            "pass --lane NAME",
        )
    return name
