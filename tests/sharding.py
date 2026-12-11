"""tests/sharding.py

CI test sharding: split the suite across runners by whole test files.

Loaded with ``python -m pytest -p tests.sharding``. A test file always lands in one shard,
as it lands on one worker under ``--dist loadfile``, so module fixtures and test order inside
a file are the same as in an unsharded run. Files are balanced by the seconds recorded in
``--shard-timings``; the split depends only on the collected tests and that file, so every
runner computes the same one. ``--shard-report`` records what ran, which
``scripts/check_test_shards.py`` compares with an unsharded collection.
"""

import json
from collections import defaultdict
from pathlib import Path

import pytest

_DEFAULT_SECONDS_PER_TEST = 0.5


def _estimate(test_counts: dict[str, int], timings: dict[str, float]) -> dict[str, float]:
    """Seconds per file; a file with no recorded time is estimated from its number of tests."""
    recorded = [(timings[name], count) for name, count in test_counts.items() if name in timings]
    tests = sum(count for _, count in recorded)
    per_test = sum(s for s, _ in recorded) / tests if tests else _DEFAULT_SECONDS_PER_TEST
    return {name: timings.get(name, count * per_test) for name, count in test_counts.items()}


def assign_shards(seconds: dict[str, float], shards: int) -> dict[str, int]:
    """Map each test file to a shard in ``1..shards``: longest file first, to the lightest shard."""
    loads = [0.0] * shards
    assigned = {}
    for name in sorted(seconds, key=lambda n: (-seconds[n], n)):
        lightest = loads.index(min(loads))
        loads[lightest] += seconds[name]
        assigned[name] = lightest + 1
    return assigned


def _file_of(nodeid: str) -> str:
    return nodeid.split("::", 1)[0]


def _parse_shard(value: str) -> tuple[int, int]:
    index, _, total = value.partition("/")
    if not (index.isdigit() and total.isdigit() and 1 <= int(index) <= int(total)):
        raise pytest.UsageError(f"--shard must be I/N with 1 <= I <= N, got {value!r}")
    return int(index), int(total)


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("sharding")
    group.addoption("--shard", help="run shard I of N, written I/N")
    group.addoption("--shard-timings", help="JSON of seconds per test file, to balance shards")
    group.addoption(
        "--shard-report",
        help="write the ids of the tests that ran (with --collect-only: were collected) here",
    )


class _Report:
    """Collect ran test ids and seconds per file; under xdist, on the controller only."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.ids: list[str] = []
        self.seconds: dict[str, float] = defaultdict(float)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if report.when == "setup":  # exactly one per test that ran, skipped ones included
            self.ids.append(report.nodeid)
        self.seconds[_file_of(report.nodeid)] += report.duration

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        if session.config.option.collectonly:
            self.ids = [item.nodeid for item in session.items]

    def pytest_sessionfinish(self) -> None:
        seconds = {name: round(value, 2) for name, value in sorted(self.seconds.items())}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps({"ids": self.ids, "seconds": seconds}), encoding="utf-8", newline="\n"
        )


def pytest_configure(config: pytest.Config) -> None:
    path = config.getoption("--shard-report")
    if path and not hasattr(config, "workerinput"):
        config.pluginmanager.register(_Report(Path(path)), "shard-report")


@pytest.hookimpl(trylast=True)  # after -m and the Windows exclusions have deselected
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    value = config.getoption("--shard")
    if not value:
        return
    index, total = _parse_shard(value)
    timings_path = config.getoption("--shard-timings")
    timings = {}
    if timings_path and Path(timings_path).is_file():
        timings = json.loads(Path(timings_path).read_text(encoding="utf-8"))

    counts: dict[str, int] = defaultdict(int)
    for item in items:
        counts[_file_of(item.nodeid)] += 1
    seconds = _estimate(counts, timings)
    assigned = assign_shards(seconds, total)

    kept = [item for item in items if assigned[_file_of(item.nodeid)] == index]
    dropped = [item for item in items if assigned[_file_of(item.nodeid)] != index]
    if dropped:
        config.hook.pytest_deselected(items=dropped)
    # Longest files first, so none starts late on one worker while the others sit idle (with
    # --no-loadscope-reorder). The sort is stable: order inside a file does not change.
    items[:] = sorted(kept, key=lambda i: (-seconds[_file_of(i.nodeid)], _file_of(i.nodeid)))
