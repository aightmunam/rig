"""Which paths of ~/memory a push may carry."""

from __future__ import annotations

from pathlib import PurePath

from rig.domain.notes import INDEX_NAMES, Scope

ALLOWED_FILES = (".gitignore", "profile.md")
SHARED_PREFIX = "shared/"


def may_leave(path: str, side: Scope | None, has_twin: bool) -> bool:
    """Whether a push may carry a path of the repo.

    side is the scope of a path below shared/, and None for each other path.
    has_twin says that the private side has the path too. An index may have a twin.
    """
    if path in ALLOWED_FILES:
        return True
    if not path.startswith(SHARED_PREFIX) or side is not Scope.SHARED:
        return False
    return PurePath(path).name in INDEX_NAMES or not has_twin
