"""scripts/check_test_shards.py

Check that CI's test shards together ran every test exactly once.

Each input is a ``--shard-report`` file written by ``tests/sharding.py``: ``--all`` from an
unsharded collection, the rest from the shards. ``--write-timings`` merges the shards' seconds
per file into the file that balances the next runs.

Exit codes:
    0 — the shards ran exactly the collected tests, each once
    1 — a report is missing, or a test was missed, repeated or not in the collection
"""

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

_SHOWN = 20


def compare(collected: list[str], ran: list[str]) -> list[str]:
    """Return one message per way ``ran`` differs from ``collected``, counting repeats."""
    if not collected:
        return ["the unsharded collection is empty"]
    problems = []
    for label, difference in (
        ("not run by any shard", Counter(collected) - Counter(ran)),
        ("run more often than collected", Counter(ran) - Counter(collected)),
    ):
        if difference:
            names = sorted(difference)
            problems.append(f"{sum(difference.values())} test(s) {label}:")
            problems.extend(f"  {name}" for name in names[:_SHOWN])
    return problems


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    """Check the reports named on the command line; return the process exit code."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--all", type=Path, required=True, help="unsharded collection report")
    parser.add_argument("--shards", type=int, required=True, help="number of shard reports due")
    parser.add_argument("--write-timings", type=Path, help="write merged seconds per file")
    parser.add_argument("reports", type=Path, nargs="+", help="one report per shard")
    args = parser.parse_args(argv)

    if len(args.reports) != args.shards:
        print(f"expected {args.shards} shard reports, got {len(args.reports)}")
        return 1
    reports = [_load(path) for path in args.reports]
    collected = _load(args.all)["ids"]
    ran = [nodeid for report in reports for nodeid in report["ids"]]

    for path, report in zip(args.reports, reports, strict=True):
        print(f"{path.name}: {len(report['ids'])} tests, {sum(report['seconds'].values()):.0f}s")
    problems = compare(collected, ran)
    if problems:
        print("\n".join(problems))
        return 1
    print(f"all {len(collected)} collected tests ran exactly once")

    if args.write_timings:
        seconds = {name: s for report in reports for name, s in report["seconds"].items()}
        text = json.dumps(dict(sorted(seconds.items())), indent=0) + "\n"
        args.write_timings.write_text(text, encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
