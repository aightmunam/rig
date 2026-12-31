"""The arguments of each command. It imports little, so that help starts fast."""

from __future__ import annotations

import argparse


def run_name(name: str) -> str:
    if not name or "/" in name or name.startswith(".") or name in ("latest", "latest.tmp"):
        raise argparse.ArgumentTypeError(
            f"{name!r} must be one dir name, not latest, and not start with a dot"
        )
    return name


def lane_name(name: str) -> str:
    if name == "lanes":
        raise argparse.ArgumentTypeError(f"{name!r} must be one dir name, not lanes")
    return run_name(name)


def up_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--mode", help="the mode from rig.toml (default: default_mode)")
    parser.add_argument("--run", type=run_name, help="the evidence dir name (default: a timestamp)")


def info_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("field", nargs="?", help="print only this field, for example evidence")


def routes_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--grep", help="print only routes that contain this text")


def db_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("sql", help="the SQL, passed as the last argument of the db step")
    parser.add_argument(
        "--proof", type=run_name, help="append the SQL and its output to evidence/<run>/<proof>.txt"
    )


def url_path(path: str) -> str:
    if not path.startswith("/"):
        raise argparse.ArgumentTypeError(
            f"{path!r} must start with /, it is appended to the base URL"
        )
    return path


def header_arg(value: str) -> tuple[str, str]:
    name, colon, content = value.partition(":")
    if not colon or not name.strip():
        raise argparse.ArgumentTypeError("a header must have the shape 'Name: value'")
    return name.strip(), content.strip()


def call_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "proof", type=run_name, help="append the exchange to evidence/<run>/<proof>.txt"
    )
    parser.add_argument("method", help="the HTTP method, for example GET")
    parser.add_argument(
        "path", type=url_path, help="the path after the base URL, for example /items"
    )
    parser.add_argument("body", nargs="?", help="the request body, sent as application/json")
    parser.add_argument(
        "-H",
        "--header",
        type=header_arg,
        action="append",
        default=[],
        help="an extra 'Name: value' header",
    )


RUN_TIMEOUT = 600


def run_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "proof",
        type=run_name,
        help="append the command and its output to evidence/<run>/<proof>.txt",
    )
    parser.add_argument(
        "--cwd", default="{tree}", help="the working dir; placeholders expand (default: {tree})"
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=RUN_TIMEOUT,
        help=f"stop the command after this many seconds (default: {RUN_TIMEOUT})",
    )
    parser.add_argument("argv", nargs="+", help="the command, after --")


def logs_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--lines", type=int, default=50, help="number of tail lines (default: 50)")
    parser.add_argument("--grep", help="print only tail lines that contain this text")


def wait_settle_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--timeout", type=float, help="seconds to wait (default: settle_timeout in rig.toml)"
    )


def publish_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("file", help="the message payload file")
    parser.add_argument("--proof", type=run_name, help="append the payload to the proof file")
