"""tests/factories/failure_restore_scenarios.py

Local backup restore scenario for the failure-injection tests: a project whose warehouse was synced
by a real dlt pipeline (merge table, incremental) is restored from an older backup archive, then
synced again. The restore must leave either the old or the restored warehouse, whole, and the next
sync must load the rows the restored warehouse does not have.
"""

from __future__ import annotations

import tarfile
from pathlib import Path
from typing import Any

from tests.factories.failure_cases import Scenario
from tests.factories.failure_dlt_scenarios import BEFORE, NOW, read, sync
from tests.factories.failure_file_scenarios import read as read_files
from tests.factories.failure_file_scenarios import sync as file_sync
from tests.factories.failure_file_scenarios import write

TABLES = ("events",)
ARCHIVE = "older-backup.tar.gz"
SOURCES_YML = "version: '1.0'\nsources:\n  - name: ev\n    type: chess\n    enabled: true\n"


def prepare(project: Path) -> None:
    """Sync rows 1-5, keep a backup archive of that warehouse, then sync rows 1-8."""
    (project / ".dango").mkdir(exist_ok=True)
    (project / ".dango" / "sources.yml").write_text(SOURCES_YML, encoding="utf-8")
    assert sync(project, "dlt", BEFORE, TABLES)["status"] == "success"
    with tarfile.open(project / ARCHIVE, "w:gz") as archive:
        archive.add(project / "data" / "warehouse.duckdb", arcname="data/warehouse.duckdb")
        archive.add(project / ".dango" / "sources.yml", arcname=".dango/sources.yml")
    assert sync(project, "dlt", NOW, TABLES)["status"] == "success"


def run(project: Path) -> dict[str, Any]:
    """`dango backup restore <archive> --yes`, after its checks (the caller holds the dbt lock)."""
    from dango.cli.commands.local_backup import _restore_locked

    _restore_locked(project, project / ARCHIVE, yes=True)
    return {"status": "success"}


def follow(project: Path) -> Any:
    return sync(project, "dlt", NOW, TABLES)


def prepare_files(project: Path) -> None:
    """A file source: rows of a.csv and b.csv, a backup archive, then b.csv grows and c.csv is new."""
    (project / ".dango").mkdir(exist_ok=True)
    write(project, "a.csv", [(1, "a"), (2, "b")])
    write(project, "b.csv", [(3, "c")])
    assert file_sync(project, "csv")["status"] == "success"
    with tarfile.open(project / ARCHIVE, "w:gz") as archive:
        archive.add(project / "data" / "warehouse.duckdb", arcname="data/warehouse.duckdb")
    write(project, "b.csv", [(3, "c"), (4, "d")], later=120)
    write(project, "c.csv", [(5, "e")])
    assert file_sync(project, "csv")["status"] == "success"


SCENARIOS: dict[str, Scenario] = {
    "local-restore": Scenario(
        name="local-restore",
        prepare=prepare,
        run=run,
        read=read,
        follow=follow,
        whole=True,
    ),
    "local-restore-file-source": Scenario(
        name="local-restore-file-source",
        prepare=prepare_files,
        run=run,
        read=read_files,
        follow=lambda project: file_sync(project, "csv"),
        whole=True,
    ),
}
