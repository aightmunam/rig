import argparse
import sys

import rig
from rig.args import (
    call_args,
    db_args,
    info_args,
    lane_name,
    logs_args,
    publish_args,
    routes_args,
    run_args,
    up_args,
    wait_settle_args,
)
from rig.command import Command, Ctx, Group, check_owner, emit, load

COMMANDS: dict[str, Command] = {
    c.name: c
    for c in (
        Command(
            "up",
            Group.HEALTH,
            "Start the scratch services and the app, then wait until it is ready.",
            "rig up --mode real --run login",
            True,
            "rig.run_commands:up",
            up_args,
            owner_check=False,
        ),
        Command(
            "doctor",
            Group.HEALTH,
            "Check that the running app answers its doctor probes.",
            "rig doctor",
            False,
            "rig.run_commands:doctor",
        ),
        Command(
            "cleanup",
            Group.HEALTH,
            "Stop the app and the scratch services. Keep the evidence.",
            "rig cleanup",
            True,
            "rig.run_commands:cleanup",
        ),
        Command(
            "check",
            Group.HEALTH,
            "Validate rig.toml: keys, placeholders, local hosts, ports, compose and deps.",
            "rig check",
            False,
            "rig.run_commands:check",
            owner_check=False,
        ),
        Command(
            "info",
            Group.INSPECT,
            "Show the checkout, the run state, the ports and the evidence dir.",
            "rig info evidence",
            False,
            "rig.run_commands:info",
            info_args,
            owner_check=False,
        ),
        Command(
            "routes",
            Group.INSPECT,
            "List the HTTP routes from the OpenAPI document.",
            "rig routes --grep items",
            False,
            "rig.drive_commands:routes",
            routes_args,
        ),
        Command(
            "db",
            Group.INSPECT,
            "Run SQL in the scratch database service. Reads and writes.",
            "rig db 'select 1' --proof seed",
            True,
            "rig.drive_commands:db",
            db_args,
        ),
        Command(
            "call",
            Group.INTERACT,
            "Send an HTTP request to the running app and record it as proof. "
            "Secret-named headers are masked; bodies are stored in clear.",
            "rig call items POST /items '{\"name\": \"a\"}' -H 'X-Trace: 1'",
            True,
            "rig.drive_commands:call",
            call_args,
        ),
        Command(
            "run",
            Group.INTERACT,
            "Run a command in the lane env of the running run and record it as proof.",
            "rig run seed -- python3 manage.py seed",
            True,
            "rig.drive_commands:run",
            run_args,
        ),
        Command(
            "publish",
            Group.INTERACT,
            "Publish one message to the scratch broker.",
            "rig publish payload.json --proof ev",
            True,
            "rig.drive_commands:publish",
            publish_args,
        ),
        Command(
            "wait-settle",
            Group.INTERACT,
            "Wait until the watched queues are empty.",
            "rig wait-settle",
            False,
            "rig.drive_commands:wait_settle",
            wait_settle_args,
        ),
        Command(
            "logs",
            Group.STREAM,
            "Print the app log of the current run.",
            "rig logs --grep error",
            False,
            "rig.drive_commands:logs",
            logs_args,
        ),
        Command(
            "queues",
            Group.STREAM,
            "List the broker queues and their message counts.",
            "rig queues",
            False,
            "rig.drive_commands:queues",
        ),
    )
}


def build_parser() -> argparse.ArgumentParser:
    groups = "\n\n".join(
        f"{g.value}:\n"
        + "\n".join(f"  {c.name:<13}{c.help}" for c in COMMANDS.values() if c.group is g)
        for g in Group
    )
    parser = argparse.ArgumentParser(
        prog="rig",
        description=rig.__doc__,
        epilog=groups
        + "\n\nNotes:\n  thoughts     Link, sync and check the ~/thoughts notes repo."
        + "\n  mem          Search and keep the notes of your agents."
        + "\n\nRun 'rig <command> --help' for the options and an example.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="print machine-readable JSON")
    common.add_argument(
        "--lane",
        type=lane_name,
        help="the run identity (default: main in the main checkout, else git's worktree id, "
        "which is the worktree dir name with a number added when two worktrees share a dir name; "
        "rig info lane prints it)",
    )
    sub = parser.add_subparsers(metavar="<command>", required=True)
    for c in COMMANDS.values():
        p = sub.add_parser(
            c.name,
            parents=[common],
            description=c.help,
            epilog=f"Example:\n  {c.example}",
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        if c.destructive:
            p.add_argument(
                "--dry-run", action="store_true", help="print what would run, and run nothing"
            )
        c.add_args(p)
        p.set_defaults(command=c)
    return parser


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    args = build_parser().parse_args(argv)
    import json
    import os
    from pathlib import Path

    from rig.checkout import current_lane, resolve_checkout
    from rig.config import cache_root, docker_bin, load_config, private_dir, verify_root
    from rig.errors import RigError
    from rig.lanes import Lane

    try:
        checkout = resolve_checkout(Path.cwd(), os.environ.get("RIG_REPO"))
        config = load_config(verify_root() / checkout.repo)
        lane = current_lane(checkout, args.lane)
        if args.command.name not in ("check", "info"):
            private_dir(cache_root() / checkout.repo)
        if args.lane is None and args.command.owner_check:
            check_owner(checkout, Lane(config.repo, lane), args.command.name)
        result = load(args.command.run)(Ctx(checkout, config, args, lane))
        try:
            emit(result, args.json)
            sys.stdout.flush()
        except BrokenPipeError:
            # The reader stopped early, as head does. Python flushes stdout again at exit.
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return result.code
    except (RigError, OSError) as e:
        if isinstance(e, OSError):
            e = RigError(
                f"{args.command.name} failed: {e}",
                "install Docker or fix RIG_DOCKER, then rig cleanup and retry"
                if e.filename == docker_bin()
                else "check the path and permissions in the error, "
                "or install the program that it names, then rig cleanup and retry",
            )
        text = (
            json.dumps({"error": e.msg, "fix": e.fix})
            if args.json
            else f"error: {e.msg}\nfix: {e.fix}"
        )
        print(text, file=sys.stderr)
        return 1
