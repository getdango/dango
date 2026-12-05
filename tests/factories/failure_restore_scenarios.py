"""tests/factories/failure_restore_scenarios.py

Local backup restore scenario for the failure-injection tests: a csv source's warehouse is restored
from an older backup archive, then synced again. The restore must leave either the old or the
restored warehouse, whole, and the next sync must load what the restored warehouse does not have.
"""

from __future__ import annotations

import tarfile
from pathlib import Path
from typing import Any

from tests.factories.failure_cases import Scenario
from tests.factories.failure_file_scenarios import read, sync, write

ARCHIVE = "older-backup.tar.gz"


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


SCENARIOS: dict[str, Scenario] = {
    "local-restore-file-source": Scenario(
        name="local-restore-file-source",
        prepare=prepare_files,
        run=run,
        read=read,
        follow=follow,
        whole=True,
    ),
}
