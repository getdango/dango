"""tests/factories/failure_file_scenarios.py

File-source scenarios for the failure-injection tests: a plain sync, a full refresh (with and without
--allow-empty-replace), for both csv and local_files, on a real DuckDB warehouse.
"""

from __future__ import annotations

import os
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import duckdb

from dango.config.models import CSVSourceConfig, DataSource, LocalFilesSourceConfig, SourceType
from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.failure_cases import Scenario, Snapshot

NAME = "sales"
SCHEMA = f"raw_{NAME}"
FILES = "files"


def write(project: Path, name: str, rows: list[tuple[int, str]], later: int = 0) -> None:
    """A CSV file (id,item) under the source folder; *later* moves its mtime forward."""
    path = project / FILES / name
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(f"{i},{item}\n" for i, item in rows)
    path.write_text("id,item\n" + body, encoding="utf-8")
    if later:
        st = path.stat()
        os.utime(path, (st.st_atime, st.st_mtime + later))


def source(kind: str, pattern: str = "*.csv") -> DataSource:
    """A csv or local_files source over the project's files folder (relative path)."""
    if kind == "csv":
        config = CSVSourceConfig(directory=Path(FILES), file_pattern=pattern)
        return DataSource(name=NAME, type=SourceType.CSV, csv=config)
    files = LocalFilesSourceConfig(directory=Path(FILES), file_pattern=pattern)
    return DataSource(name=NAME, type=SourceType.LOCAL_FILES, local_files=files)


def sync(project: Path, kind: str, pattern: str = "*.csv", **kwargs: Any) -> dict[str, Any]:
    runner = DltPipelineRunner(project)
    src = source(kind, pattern)
    if kind == "csv":
        return runner._run_csv_source(src, max_lock_wait=0, **kwargs)
    return runner._run_local_files_source(src, max_lock_wait=0, **kwargs)


def _tables(con: duckdb.DuckDBPyConnection) -> list[str]:
    rows = con.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = ?", [SCHEMA]
    ).fetchall()
    return [name for (name,) in rows]


def read(project: Path) -> Snapshot:
    """Live rows by file: ``{file name: Counter((id, item))}`` (empty when there is no table)."""
    con = duckdb.connect(str(project / "data" / "warehouse.duckdb"), read_only=True)
    try:
        if NAME not in _tables(con):
            return {}
        rows = con.execute(f'SELECT _dango_filename, id, item FROM "{SCHEMA}"."{NAME}"').fetchall()
    finally:
        con.close()
    out: Snapshot = {}
    for filename, row_id, item in rows:
        out.setdefault(filename, Counter())[(row_id, item)] += 1
    return out


def backup_rows(project: Path) -> Counter:
    """Rows in any refresh backup table of the source."""
    con = duckdb.connect(str(project / "data" / "warehouse.duckdb"), read_only=True)
    try:
        found: Counter = Counter()
        for table in _tables(con):
            if table.endswith("_pre_refresh_backup"):
                for row in con.execute(f'SELECT id, item FROM "{SCHEMA}"."{table}"').fetchall():
                    found[tuple(row)] += 1
        return found
    finally:
        con.close()


def leftovers(project: Path) -> list[str]:
    """Temporary tables a run left in the warehouse (their names hold the second they were made)."""
    con = duckdb.connect(str(project / "data" / "warehouse.duckdb"), read_only=True)
    try:
        rows = con.execute(
            "SELECT table_schema || '.' || table_name FROM information_schema.tables "
            "WHERE table_name LIKE '\\_temp\\_%' ESCAPE '\\'"
        ).fetchall()
    finally:
        con.close()
    return [name for (name,) in rows]


def _plain(project: Path) -> None:
    write(project, "a.csv", [(1, "a"), (2, "b")])
    write(project, "b.csv", [(3, "c")])
    write(project, "d.csv", [(7, "g")])


def _plain_changes(project: Path) -> None:
    write(project, "b.csv", [(3, "c"), (4, "d")], later=120)  # updated
    write(project, "c.csv", [(5, "e")])  # new
    (project / FILES / "d.csv").unlink()  # removed by the user


def _updated_and_new(project: Path) -> None:
    write(project, "b.csv", [(3, "c"), (4, "d")], later=120)  # updated
    write(project, "c.csv", [(5, "e")])  # new


def _updated_new_and_typed(project: Path) -> None:
    _updated_and_new(project)
    # sorts first with no id, so DuckDB types its id as text: the rebuilt table is made with that
    # type, then changed to the other files' number type, so a failure there is injected too
    (project / FILES / "0.csv").write_text("id,item\n,z\n", encoding="utf-8")


def _moved_project(project: Path) -> None:
    """The project as if moved here after its last sync: every record names the old folder (its
    key stays), so the sync points the records of unchanged files at their paths here
    (``CSVLoader._follow_moved_records``); a file is also updated and one is new."""
    _updated_and_new(project)
    con = duckdb.connect(str(project / "data" / "warehouse.duckdb"))
    try:
        con.execute(
            "UPDATE _dango_file_metadata SET file_path = replace(file_path, ?, ?)",
            [str(project), str(project.parent / "old-place")],
        )
    finally:
        con.close()


def file_scenario(
    name: str,
    kind: str,
    first: Callable[[Path], None],
    changes: Callable[[Path], None],
    pattern: str = "*.csv",
    **run_kwargs: Any,
) -> Scenario:
    def prepare(project: Path) -> None:
        first(project)
        assert sync(project, kind, pattern)["status"] == "success"
        changes(project)

    return Scenario(
        name=name,
        prepare=prepare,
        run=lambda project: sync(project, kind, pattern, **run_kwargs),
        read=read,
        follow=lambda project: sync(project, kind, pattern),
        backup_rows=backup_rows,
        leftovers=leftovers,
    )


SCENARIOS: dict[str, Scenario] = {}
for _kind in ("csv", "local_files"):
    for _scn in (
        file_scenario(f"{_kind}-plain-sync", _kind, _plain, _plain_changes),
        file_scenario(f"{_kind}-plain-sync-no-removal", _kind, _plain, _updated_and_new),
        file_scenario(f"{_kind}-plain-sync-moved-project", _kind, _plain, _moved_project),
        file_scenario(
            f"{_kind}-full-refresh", _kind, _plain, _updated_new_and_typed, full_refresh=True
        ),
        file_scenario(
            f"{_kind}-full-refresh-allow-empty",
            _kind,
            _plain,
            _updated_new_and_typed,
            full_refresh=True,
            allow_empty_replace=True,
        ),
    ):
        SCENARIOS[_scn.name] = _scn
