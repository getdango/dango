"""tests/unit/test_failure_injection_coverage.py

Every function with a write in the sync, full refresh and restore modules is run by a scenario, or
is listed below with the reason it is not. A new such function fails this test; see the notes below.
"""

from __future__ import annotations

from functools import partial
from pathlib import Path

import pytest

from tests.factories import (
    failure_dlt_scenarios,
    failure_file_scenarios,
    failure_restore_scenarios,
)
from tests.factories.failure_cases import in_project, references, reset
from tests.factories.failure_coverage import reached_site, write_sites
from tests.factories.failure_injection import EXCEPTION, INTERRUPT, Injector, run_injected
from tests.unit import (
    test_failure_injection_dlt_refresh,
    test_failure_injection_dlt_refresh_kills,
    test_failure_injection_dlt_refresh_persistent,
    test_failure_injection_dlt_sync,
    test_failure_injection_dlt_sync_kills,
    test_failure_injection_dlt_sync_persistent,
    test_failure_injection_file_kills,
    test_failure_injection_files,
    test_failure_injection_restore,
    test_failure_injection_state_upgrade,
)

pytestmark = pytest.mark.unit

# What this checks, and what it does not:
# - per function: a new write inside a function that already counts as reached is not noticed;
# - only the modules in failure_coverage.MODULES are scanned;
# - "reached" means a scenario's run without failures (or one of FAILURE_PROBES) ran the function,
#   not that a failure was injected there in every mode.

SUITES = (
    test_failure_injection_files,
    test_failure_injection_file_kills,
    test_failure_injection_dlt_sync,
    test_failure_injection_dlt_sync_kills,
    test_failure_injection_dlt_refresh,
    test_failure_injection_dlt_refresh_kills,
    test_failure_injection_dlt_sync_persistent,
    test_failure_injection_dlt_refresh_persistent,
    test_failure_injection_restore,
    test_failure_injection_state_upgrade,
)

#: Write sites the scenarios above do not reach, and why.
NOT_REACHED = {
    "dango.cli.commands.local_backup._checkpoint_database": (
        "runs only when the warehouse has a live WAL file; the scenarios close DuckDB cleanly"
    ),
    "dango.cli.commands.local_backup_files._names_collide": (
        "writes only an empty probe file, removed at once, and only for an archive whose names "
        "differ just in letter case or Unicode form; no project file is touched"
    ),
    "dango.ingestion.csv_loader._empty_replace_block": (
        "undoes this run's added columns when every file is gone and the schema had changed"
    ),
    "dango.ingestion.csv_loader._evolve_table_schema": (
        "runs only with allow_schema_changes; it adds columns and removes no row"
    ),
    "dango.ingestion.dlt_runner._drop_packages_of_this_run": (
        "runs only when the empty-replace guard refuses a load, before anything is written"
    ),
    "dango.ingestion.dlt_runner._still_open": (
        "only a ROLLBACK, after an interrupt inside the staged swap's transaction; it undoes the "
        "open transaction and writes nothing (the INTERRUPT cases of the staged refresh reach it)"
    ),
    "dango.ingestion.dlt_runner._restore_dlt_state": (
        "runs only after a failure, and the failure probes below do not reach it; the scan "
        "sees runs without failures"
    ),
    "dango.ingestion.dlt_runner.run_sync": "copies dbt's run results file, which holds no rows",
    "dango.ingestion.pipeline_home._remove_dead_copies": (
        "removes only a temp copy a killed adoption left (never the project's or the machine-wide "
        "folders); test_per_project_sync_state.py covers it, and the KILL cases leave such copies"
    ),
    "dango.ingestion.staging_cleanup._drop_if_merge_staging": (
        "end of run_sync; drops only empty schemas or dlt's own merge staging"
    ),
}

#: Code that only a failure reaches: (scenario module, scenario, point key part, failure).
FAILURE_PROBES = (
    (failure_file_scenarios, "csv-full-refresh", "_load_new_file|sql:INSERT INTO", INTERRUPT),
    (failure_dlt_scenarios, "dlt-incremental-plain-sync", "_load_with_lock|step:load", EXCEPTION),
    # the warehouse is not replaced, so the state moved aside before it is put back
    (failure_restore_scenarios, "local-restore", "replace_file|file:replace", EXCEPTION),
)


def _reached(tmp_path: Path) -> set[str]:
    reached: set[str] = set()
    done: set[tuple[str, str]] = set()
    for suite in SUITES:
        for name, _mode in suite.CASES:
            if (suite.scenarios.__name__, name) in done:
                continue
            done.add((suite.scenarios.__name__, name))
            refs = references(suite.scenarios.SCENARIOS[name], tmp_path / f"{len(done)}")
            reached |= {reached_site(p.site) for p in refs.points}
    for module, name, part, mode in FAILURE_PROBES:
        scenario = module.SCENARIOS[name]
        refs = references(scenario, tmp_path / f"probe-{name}")
        point = next(p for p in refs.points if part in p.key)
        project = reset(refs)
        injector = Injector(mode=mode, target=(point.key, point.occurrence))
        with in_project(project):
            run_injected(injector, partial(scenario.run, project))
        assert injector.fired is not None, f"probe {name}/{part} did not fire"
        reached |= {reached_site(p.site) for p in injector.points}
    return {site for site in reached if site.startswith("dango.")}


def test_every_write_site_is_reached_or_explained(tmp_path: Path) -> None:
    static = set(write_sites())
    reached = _reached(tmp_path)

    new_sites = sorted(static - reached - set(NOT_REACHED))
    assert not new_sites, (
        "write sites no failure-injection scenario reaches (add a scenario, or list the site in "
        f"NOT_REACHED with the reason): {new_sites}"
    )
    stale = sorted(set(NOT_REACHED) - static)
    assert not stale, f"NOT_REACHED lists sites that no longer write: {stale}"
    now_reached = sorted(set(NOT_REACHED) & reached)
    assert not now_reached, f"NOT_REACHED lists sites a scenario now reaches: {now_reached}"


def test_the_site_scan_finds_known_writes() -> None:
    """Positive control: the scan sees writes of each kind it looks for."""
    sites = write_sites()
    assert "sql:ALTER" in sites["dango.ingestion.refresh_outcome._swap"]
    assert "file:rmtree" in sites["dango.ingestion.dlt_runner._cleanup_state_backup"]
    assert "step:load" in sites["dango.ingestion.dlt_runner._load_with_lock"]
    assert "step:delete_package" in sites["dango.ingestion.dlt_runner._drop_packages_of_this_run"]
    assert "file:replace" in sites["dango.cli.commands.local_backup_files.replace_file"]
