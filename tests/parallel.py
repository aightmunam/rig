"""Run the test suite in several processes: python3 -m tests.parallel [-j N] [name ...]."""

import argparse
import sys
import time
import unittest
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_names(suite: unittest.TestSuite) -> Iterator[str]:
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from test_names(item)
        else:
            yield item.id()


def run_one(name: str) -> tuple[str, str]:
    """Run one test. Return its status line and the traces of its failures."""
    result = unittest.TestResult()
    start = time.monotonic()
    unittest.defaultTestLoader.loadTestsFromName(name).run(result)
    traces = "\n".join(trace for _, trace in result.errors + result.failures)
    status = "FAIL" if traces else "skipped" if result.skipped else "ok"
    return f"{name} ... {status} ({time.monotonic() - start:.2f} s)", traces


def main() -> int:
    parser = argparse.ArgumentParser(prog="python3 -m tests.parallel", description=__doc__)
    parser.add_argument("-j", "--jobs", type=int, help="default: one for each CPU")
    parser.add_argument("names", nargs="*", help="for example tests.test_rig")
    args = parser.parse_args()
    loader = unittest.defaultTestLoader
    if args.names:
        suite = loader.loadTestsFromNames(args.names)
    else:
        suite = loader.discover(str(ROOT / "tests"), top_level_dir=str(ROOT))
    names = list(test_names(suite))
    if loader.errors or not names:
        print(*loader.errors or ["no tests found"], sep="\n")
        return 1
    start = time.monotonic()
    failures = []
    # A worker imports the tests itself, so it claims its own block of ports.
    with ProcessPoolExecutor(args.jobs) as pool:
        for line, traces in pool.map(run_one, names):
            print(line, flush=True)
            if traces:
                failures.append(f"{'=' * 70}\n{line}\n{traces}")
    print(*failures, "-" * 70, sep="\n")
    print(f"Ran {len(names)} tests in {time.monotonic() - start:.1f} s")
    print(f"FAILED (failed={len(failures)})" if failures else "OK")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
