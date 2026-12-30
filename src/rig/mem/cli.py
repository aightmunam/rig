"""Search and keep the notes of your agents."""
from __future__ import annotations

import argparse
import sys


def main(argv: list) -> int:
    parser = argparse.ArgumentParser(prog="rig mem", description=__doc__)
    parser.parse_args(argv)
    parser.print_help(sys.stderr)
    return 2
