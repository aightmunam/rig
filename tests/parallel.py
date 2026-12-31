"""Run the test suite in several processes: python3 -m tests.parallel [-j N] [name ...]."""

import argparse
import multiprocessing
import os
import sys
import time
import unittest
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Outcome:
    name: str
    seconds: float
    problems: list[str]
    skips: list[str]


def test_names(suite: unittest.TestSuite) -> Iterator[str]:
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from test_names(item)
        else:
            yield item.id()


def run_one(name: str) -> Outcome:
    result = unittest.TestResult()
    start = time.monotonic()
    unittest.defaultTestLoader.loadTestsFromName(name).run(result)
    problems = [f"{test}\n{trace}" for test, trace in result.errors + result.failures]
    problems += [f"{test}\nunexpected success" for test in result.unexpectedSuccesses]
    if result.testsRun != 1 and not problems:
        problems = [f"{name}\nran {result.testsRun} tests, not 1"]
    return Outcome(
        name, time.monotonic() - start, problems, [reason for _, reason in result.skipped]
    )


def main() -> int:
    parser = argparse.ArgumentParser(prog="python3 -m tests.parallel", description=__doc__)
    parser.add_argument("-j", "--jobs", type=int, default=os.process_cpu_count() or 1)
    parser.add_argument("--slowest", type=int, default=0, help="print the N slowest tests")
    parser.add_argument("names", nargs="*", help="for example tests.test_rig")
    args = parser.parse_args()
    loader = unittest.defaultTestLoader
    if args.names:
        suite = loader.loadTestsFromNames(args.names)
    else:
        suite = loader.discover(str(ROOT / "tests"), top_level_dir=str(ROOT))
    if loader.errors:
        print(*loader.errors, sep="\n")
        return 1
    names = list(test_names(suite))
    if not names:
        print("no tests found")
        return 1
    start = time.monotonic()
    outcomes = []
    # Each worker is a fresh process, so it claims its own block of ports.
    context = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(args.jobs, mp_context=context) as pool:
        for future in as_completed([pool.submit(run_one, name) for name in names]):
            outcome = future.result()
            outcomes.append(outcome)
            status = "FAIL" if outcome.problems else "skipped" if outcome.skips else "ok"
            print(f"{outcome.name} ... {status} ({outcome.seconds:.2f} s)", flush=True)
    failed = [o for o in outcomes if o.problems]
    for outcome in failed:
        print("=" * 70, *outcome.problems, sep="\n")
    if args.slowest:
        print("-" * 70, "Slowest tests:", sep="\n")
        for o in sorted(outcomes, key=lambda o: -o.seconds)[: args.slowest]:
            print(f"{o.seconds:8.2f} s  {o.name}")
    skipped = sum(bool(o.skips) for o in outcomes)
    print("-" * 70)
    print(f"Ran {len(outcomes)} tests in {time.monotonic() - start:.1f} s with {args.jobs} jobs")
    print(f"{'FAILED' if failed else 'OK'} (failed={len(failed)}, skipped={skipped})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
