"""Personal dev toolbox: verify runs of an app, a worker or a tool, and the thoughts notes repo.

The config is <verify root>/<repo>/rig.toml, where <repo> is the name of the main checkout.
Add --json to any command for machine-readable output.
"""

from rig.cli import cli

__all__ = ["cli"]
