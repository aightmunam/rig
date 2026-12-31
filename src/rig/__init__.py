"""Personal dev toolbox: verify runs of an app, a worker or a tool, \
the thoughts repo and agent notes.

The config is <verify root>/<repo>/rig.toml, where <repo> is the name of the main checkout.
Add --json to any command for machine-readable output.
"""

import sys


def cli() -> None:
    argv = sys.argv[1:]
    if argv[:1] == ["mem"]:
        from rig.mem.cli import main

        sys.exit(main(argv[1:]))
    if argv[:1] == ["thoughts"]:
        from rig.thoughts import main

        sys.exit(main(argv[1:]))
    from rig.cli import main

    sys.exit(main(argv))
