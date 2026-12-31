#!/usr/bin/env python3
"""Check the version of a release tag, and print its CHANGELOG.md entry.

    python3 tools/release.py check vX.Y.Z
    python3 tools/release.py notes vX.Y.Z
"""
from __future__ import annotations

import argparse
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TAG = re.compile(r"v(\d+\.\d+\.\d+)")
FLAKE_VERSION = re.compile(r'^\s*version\s*=\s*"([^"]*)"\s*;', re.M)
INSTALL_PIN = re.compile(r"\brig[@/]v(\d+(?:\.\d+)*[0-9A-Za-z-]*)")
# For each file with a version: how to find its versions, and how many it must have.
VERSIONS = {
    "pyproject.toml": (lambda text: [tomllib.loads(text)["project"]["version"]], 1),
    "flake.nix": (FLAKE_VERSION.findall, 1),
    "README.md": (INSTALL_PIN.findall, 3),
}


def read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def changelog_entry(version: str) -> str:
    """The text below the heading '## X.Y.Z - YYYY-MM-DD', or '' when there is none."""
    heading = rf"^## {re.escape(version)} - \d{{4}}-\d{{2}}-\d{{2}}[ \t]*$"
    try:
        found = re.search(rf"{heading}(.*?)(?=^## |\Z)", read("CHANGELOG.md"), re.M | re.S)
    except (OSError, ValueError):
        return ""
    return found[1].strip() if found else ""


def no_entry(version: str) -> str:
    return f"CHANGELOG.md: no text below a heading '## {version} - YYYY-MM-DD'"


def problems(version: str) -> list[str]:
    found = []
    for name, (versions_of, count) in VERSIONS.items():
        try:
            versions = versions_of(read(name))
        except (OSError, ValueError, KeyError) as e:
            found.append(f"{name}: cannot read the version ({type(e).__name__})")
            continue
        if versions != [version] * count:
            has = ", ".join(map(str, versions)) or "no version"
            found.append(f"{name}: has {has}, needs {version} exactly {count} time(s)")
    if not changelog_entry(version):
        found.append(no_entry(version))
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check a release tag, or print its release notes.")
    parser.add_argument("command", choices=("check", "notes"))
    parser.add_argument("tag", help="vX.Y.Z")
    args = parser.parse_args(argv)
    tag = TAG.fullmatch(args.tag)
    if tag is None:
        errors = [f"{args.tag!r} is not a tag of the form vX.Y.Z"]
    elif args.command == "check":
        errors = problems(tag[1])
        if not errors:
            print(f"ok {args.tag}")
    elif entry := changelog_entry(tag[1]):
        errors = []
        print(entry)
    else:
        errors = [no_entry(tag[1])]
    for error in errors:
        print(f"error: {error}", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
