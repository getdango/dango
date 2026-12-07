"""tests/factories/failure_restore_scenarios.py

Local backup restore scenarios for the failure-injection tests: a csv source's warehouse, and a dlt
source's warehouse with its sync state, restored from an older backup archive, then synced again.
The restore must leave either the old or the restored warehouse, whole, and the next sync must load
what the restored warehouse does not have, and skip nothing.
"""

from __future__ import annotations

import tarfile
from pathlib import Path
from typing import Any

from tests.factories import failure_dlt_scenarios as dlt
from tests.factories.failure_cases import Scenario
from tests.factories.failure_file_scenarios import read, sync, write

ARCHIVE = "older-backup.tar.gz"
SOURCES_YML = "version: '1.0'\nsources:\n  - name: ev\n    type: chess\n    enabled: true\n"


def run(project: Path) -> dict[str, Any]:
    """`dango backup restore <archive> --yes`, after its checks (the caller holds the dbt lock)."""
    from dango.cli.commands.local_backup import _restore_locked

    _restore_locked(project, project / ARCHIVE, yes=True)
    return {"status": "success"}


def prepare_files(project: Path) -> None:
    """Rows of a.csv and b.csv, a backup archive, then b.csv grows and c.csv is new."""
    (project / ".dango").mkdir(exist_ok=True)
    write(project, "a.csv", [(1, "a"), (2, "b")])
    write(project, "b.csv", [(3, "c")])
    assert sync(project, "csv")["status"] == "success"
    with tarfile.open(project / ARCHIVE, "w:gz") as archive:
        archive.add(project / "data" / "warehouse.duckdb", arcname="data/warehouse.duckdb")
    write(project, "b.csv", [(3, "c"), (4, "d")], later=120)
    write(project, "c.csv", [(5, "e")])
    assert sync(project, "csv")["status"] == "success"


def follow(project: Path) -> Any:
    return sync(project, "csv")


def prepare_dlt(project: Path) -> None:
    """Sync events 1-5, keep a backup archive of that warehouse, then sync events 1-8."""
    (project / ".dango").mkdir(exist_ok=True)
    (project / ".dango" / "sources.yml").write_text(SOURCES_YML, encoding="utf-8")
    assert dlt.sync(project, "dlt", dlt.BEFORE, ("events",))["status"] == "success"
    with tarfile.open(project / ARCHIVE, "w:gz") as archive:
        archive.add(project / "data" / "warehouse.duckdb", arcname="data/warehouse.duckdb")
        archive.add(project / ".dango" / "sources.yml", arcname=".dango/sources.yml")
    assert dlt.sync(project, "dlt", dlt.NOW, ("events",))["status"] == "success"


def follow_dlt(project: Path) -> Any:
    """The next sync. A stopped restore may leave its marker, and then every sync is refused (the
    check at the start of ``DltPipelineRunner.run_source``, tested in test_local_restore_unfinished).
    This sync helper calls the loading methods below that check, so the refusal is applied here:
    the restore is run again, as the refusal says, and the sync after it must be right."""
    from dango.utils.restore_marker import unfinished_restore_refusal

    if unfinished_restore_refusal(project) is not None:
        run(project)
    return dlt.sync(project, "dlt", dlt.NOW, ("events",))


SCENARIOS: dict[str, Scenario] = {
    "local-restore-file-source": Scenario(
        name="local-restore-file-source",
        prepare=prepare_files,
        run=run,
        read=read,
        follow=follow,
        whole=True,
    ),
    "local-restore": Scenario(
        name="local-restore",
        prepare=prepare_dlt,
        run=run,
        read=dlt.read,
        follow=follow_dlt,
        whole=True,
    ),
}
