"""tests/unit/test_g4f2_csv_delete_guard.py

DELETE /api/sources/<name>/csv-files removes only source input files: never the warehouse,
its sidecars, application state or files outside the source's formats and pattern, and never
unlinks a file when the database cleanup for it failed.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import duckdb
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from dango.auth.models import Role, User
from dango.exceptions import DangoError
from dango.web.routes.upload import router

_AJAX = {"X-Requested-With": "XMLHttpRequest"}


def _project(tmp_path: Path) -> Path:
    data = tmp_path / "data"
    data.mkdir()
    conn = duckdb.connect(str(data / "warehouse.duckdb"))
    conn.execute('CREATE SCHEMA "raw_sales"')
    conn.execute(
        'CREATE TABLE "raw_sales"."sales" '
        "(id INTEGER, _dango_filename VARCHAR, _dango_file_path VARCHAR)"
    )
    # the loader's tracking table (CSVLoader._setup_metadata_table), keyed as 1.0.15 writes it
    conn.execute(
        "CREATE TABLE _dango_file_metadata (source_name VARCHAR, file_path VARCHAR, "
        "file_size BIGINT, file_mtime TIMESTAMP, rows_loaded BIGINT, status VARCHAR, "
        "loaded_at TIMESTAMP, error_message VARCHAR, file_key VARCHAR, "
        "PRIMARY KEY (source_name, file_path))"
    )
    conn.close()
    _add_rows(tmp_path, "synced.csv", "other.csv")
    (data / "warehouse.duckdb.wal").write_text("wal")
    (data / "synced.csv").write_text("id\n1\n")
    (data / "fresh.csv").write_text("id\n2\n")
    (data / "notes.txt").write_text("notes")
    (data / "other.db").write_text("x")
    state = tmp_path / ".dango" / "state"
    state.mkdir(parents=True)
    (state / "kept.csv").write_text("state")
    return tmp_path


def _client(
    root: Path, source_type: str = "local_files", pattern: str = "*", directory: str = "data"
) -> TestClient:
    key = "local_files" if source_type == "local_files" else "csv"
    sources = [
        {
            "name": "sales",
            "type": source_type,
            key: {"directory": directory, "file_pattern": pattern},
        }
    ]
    app = FastAPI()
    app.state.project_root = root
    app.include_router(router)

    @app.exception_handler(DangoError)
    async def _dango_error(request: Request, exc: DangoError) -> JSONResponse:
        return JSONResponse(status_code=403, content={"message": "forbidden"})

    @app.middleware("http")
    async def set_user(request: Any, call_next: Any) -> Any:
        request.state.user = User(email="ed@example.com", role=Role.EDITOR)
        request.state.auth_method = "session"
        return await call_next(request)

    config = MagicMock()
    config.platform.duckdb_path = "data/warehouse.duckdb"
    loader = MagicMock()
    loader.return_value.load_config.return_value = config
    app.state._patches = [
        patch("dango.web.routes.upload.get_project_root", return_value=root),
        patch("dango.web.routes.upload.load_sources_config", return_value=sources),
        patch("dango.config.ConfigLoader", loader),
        patch("dango.web.routes.upload.ws_manager.broadcast", new_callable=AsyncMock),
        patch("dango.web.routes.upload.run_dbt_after_delete", new_callable=AsyncMock),
        patch("dango.web.routes.upload.append_log_entry"),
    ]
    for p in app.state._patches:
        p.start()
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def _stop_patches() -> Any:
    yield
    patch.stopall()


def _delete(client: TestClient, path: Path) -> Any:
    return client.delete(
        "/api/sources/sales/csv-files", params={"file_path": str(path)}, headers=_AJAX
    )


@pytest.mark.unit
class TestProtectedPaths:
    @pytest.mark.parametrize(
        "target",
        ["data/warehouse.duckdb", "data/warehouse.duckdb.wal"],
    )
    def test_warehouse_and_sidecar_are_refused_in_a_broad_directory(
        self, tmp_path: Path, target: str
    ) -> None:
        root = _project(tmp_path)
        resp = _delete(_client(root), root / target)
        assert resp.status_code in (400, 403)
        assert (root / target).exists()

    def test_application_state_is_refused(self, tmp_path: Path) -> None:
        root = _project(tmp_path)
        resp = _delete(_client(root, directory="."), root / ".dango" / "state" / "kept.csv")
        assert resp.status_code in (400, 403)
        assert (root / ".dango" / "state" / "kept.csv").exists()

    def test_symlink_to_the_warehouse_is_refused(self, tmp_path: Path) -> None:
        root = _project(tmp_path)
        link = root / "data" / "link.csv"
        link.symlink_to(root / "data" / "warehouse.duckdb")
        resp = _delete(_client(root), link)
        assert resp.status_code in (400, 403)
        assert (root / "data" / "warehouse.duckdb").exists()


@pytest.mark.unit
class TestOnlySourceInputFiles:
    def test_file_outside_the_source_pattern_is_refused(self, tmp_path: Path) -> None:
        root = _project(tmp_path)
        resp = _delete(
            _client(root, source_type="csv", pattern="*.csv"), root / "data" / "notes.txt"
        )
        assert resp.status_code in (400, 403)
        assert (root / "data" / "notes.txt").exists()

    def test_unsupported_format_is_refused_even_when_the_pattern_matches(
        self, tmp_path: Path
    ) -> None:
        root = _project(tmp_path)
        resp = _delete(_client(root, pattern="*"), root / "data" / "other.db")
        assert resp.status_code in (400, 403)
        assert (root / "data" / "other.db").exists()

    def test_matching_file_is_deleted_with_its_rows(self, tmp_path: Path) -> None:
        root = _project(tmp_path)
        resp = _delete(_client(root, pattern="*.csv"), root / "data" / "synced.csv")
        assert resp.status_code == 200
        assert not (root / "data" / "synced.csv").exists()
        conn = duckdb.connect(str(root / "data" / "warehouse.duckdb"), read_only=True)
        rows = conn.execute('SELECT _dango_filename FROM "raw_sales"."sales"').fetchall()
        conn.close()
        assert rows == [("other.csv",)]

    def test_never_synced_file_is_still_deletable(self, tmp_path: Path) -> None:
        root = _project(tmp_path)
        conn = duckdb.connect(str(root / "data" / "warehouse.duckdb"))
        conn.execute("DROP TABLE _dango_file_metadata")
        conn.execute('DROP SCHEMA "raw_sales" CASCADE')
        conn.close()
        resp = _delete(_client(root, pattern="*.csv"), root / "data" / "fresh.csv")
        assert resp.status_code == 200
        assert not (root / "data" / "fresh.csv").exists()


@pytest.mark.unit
class TestFailedCleanupKeepsTheFile:
    def test_unopenable_warehouse_keeps_the_file(self, tmp_path: Path) -> None:
        root = _project(tmp_path)
        client = _client(root, pattern="*.csv")
        with patch("dango.web.routes.upload.duckdb.connect", side_effect=duckdb.IOException("x")):
            resp = _delete(client, root / "data" / "synced.csv")
        assert resp.status_code >= 500
        assert (root / "data" / "synced.csv").exists()

    def test_failed_row_delete_keeps_the_file(self, tmp_path: Path) -> None:
        root = _project(tmp_path)
        client = _client(root, pattern="*.csv")
        conn = MagicMock()
        conn.execute.side_effect = duckdb.Error("cleanup failed")
        with patch("dango.web.routes.upload.duckdb.connect", return_value=conn):
            resp = _delete(client, root / "data" / "synced.csv")
        assert resp.status_code >= 500
        assert (root / "data" / "synced.csv").exists()


@pytest.mark.unit
class TestDeletionSetIsTheLoadersFileSet:
    """Only files that glob(directory / file_pattern) yields, in a format the loader reads."""

    def test_nested_file_a_non_recursive_pattern_never_reads_is_refused(
        self, tmp_path: Path
    ) -> None:
        root = _project(tmp_path)
        nested = root / "data" / "uploads" / "other"
        nested.mkdir(parents=True)
        (nested / "b.csv").write_text("id\n1\n")
        resp = _delete(_client(root, pattern="*.csv"), nested / "b.csv")
        assert resp.status_code in (400, 403)
        assert (nested / "b.csv").exists()

    def test_csv_under_an_unrelated_directory_of_a_root_source_is_refused(
        self, tmp_path: Path
    ) -> None:
        root = _project(tmp_path)
        seeds = root / "dbt" / "seeds"
        seeds.mkdir(parents=True)
        (seeds / "s.csv").write_text("id\n1\n")
        resp = _delete(_client(root, pattern="*.csv", directory="."), seeds / "s.csv")
        assert resp.status_code in (400, 403)
        assert (seeds / "s.csv").exists()

    def test_recursive_pattern_files_are_deletable(self, tmp_path: Path) -> None:
        root = _project(tmp_path)
        nested = root / "data" / "sub"
        nested.mkdir()
        (nested / "c.csv").write_text("id\n1\n")
        resp = _delete(_client(root, pattern="**/*.csv"), nested / "c.csv")
        assert resp.status_code == 200
        assert not (nested / "c.csv").exists()

    def test_parquet_input_of_a_csv_source_with_a_parquet_pattern_is_deletable(
        self, tmp_path: Path
    ) -> None:
        root = _project(tmp_path)
        (root / "data" / "p.parquet").write_text("parquet")
        resp = _delete(
            _client(root, source_type="csv", pattern="*.parquet"), root / "data" / "p.parquet"
        )
        assert resp.status_code == 200
        assert not (root / "data" / "p.parquet").exists()


def _link(link: Path, target: Path, *, folder: bool = False) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(target, target_is_directory=folder)
    except (OSError, NotImplementedError) as exc:  # Windows without the symlink privilege
        pytest.skip(f"symlinks are not available here: {exc}")


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _add_rows(root: Path, *keys: str) -> None:
    """One row per key (a path below ``data``) and the live record that owns it."""
    conn = duckdb.connect(str(root / "data" / "warehouse.duckdb"))
    for i, key in enumerate(keys):
        name = key.rsplit("/", 1)[-1]
        conn.execute('INSERT INTO "raw_sales"."sales" VALUES (?, ?, ?)', [100 + i, name, key])
        conn.execute(
            "INSERT INTO _dango_file_metadata VALUES "
            "('sales', ?, 1, '2026-01-01', 1, 'loaded', '2026-01-01', NULL, ?)",
            [str(root / "data" / Path(*key.split("/"))), key],
        )
    conn.close()


def _row_names(root: Path) -> list[str]:
    conn = duckdb.connect(str(root / "data" / "warehouse.duckdb"), read_only=True)
    rows = conn.execute('SELECT _dango_filename FROM "raw_sales"."sales" ORDER BY 1').fetchall()
    conn.close()
    return [r[0] for r in rows]


@pytest.mark.unit
class TestALinkIsNeverDeletedThrough:
    """Removing a link removes the link; a path through a linked folder is refused (WP-166).

    The real file keeps its content and its rows, and stays deletable by its own path.
    """

    def test_a_file_link_beside_its_target_removes_only_the_link(self, tmp_path: Path) -> None:
        root = _project(tmp_path)
        real = _write(root / "data" / "a.csv", "id\n7\n")
        _link(root / "data" / "link.csv", real)
        _add_rows(root, "a.csv")

        resp = _delete(_client(root, pattern="*.csv"), root / "data" / "link.csv")

        assert resp.status_code == 200
        assert not os.path.lexists(root / "data" / "link.csv")
        assert real.read_text() == "id\n7\n"
        assert "a.csv" in _row_names(root)

    @pytest.mark.parametrize("rel", ["linkdir/c.csv", "linkdir/deep/d.csv"])
    def test_a_path_through_a_linked_folder_is_refused(self, tmp_path: Path, rel: str) -> None:
        root = _project(tmp_path)
        _write(root / "data" / "sub" / "c.csv", "id\n3\n")
        _write(root / "data" / "sub" / "deep" / "d.csv", "id\n4\n")
        _link(root / "data" / "linkdir", root / "data" / "sub", folder=True)
        _add_rows(root, "sub/c.csv", "sub/deep/d.csv")
        real = root / "data" / rel.replace("linkdir", "sub")

        resp = _delete(_client(root, pattern="**/*.csv"), root / "data" / rel)

        assert resp.status_code == 403
        assert "link" in resp.json()["detail"]
        assert real.read_text() in ("id\n3\n", "id\n4\n")
        assert (root / "data" / "linkdir").is_symlink()
        assert {"c.csv", "d.csv"} <= set(_row_names(root))

    def test_the_refusal_names_the_real_file_way_only_when_it_works(self, tmp_path: Path) -> None:
        root = _project(tmp_path)
        real = _write(root / "data" / "sub" / "c.csv", "id\n3\n")
        _link(root / "data" / "linkdir", root / "data" / "sub", folder=True)
        _add_rows(root, "sub/c.csv")
        through = root / "data" / "linkdir" / "c.csv"

        reachable = _delete(_client(root, pattern="**/*.csv"), through)
        # the pattern reaches only the linked folder: the real file has no row on the page
        only_linked = _delete(_client(root, pattern="linkdir/*.csv"), through)
        own_path = _delete(_client(root, pattern="linkdir/*.csv"), real)

        assert (reachable.status_code, only_linked.status_code, own_path.status_code) == (
            403,
            403,
            403,
        )
        assert "by its own path" in reachable.json()["detail"]
        assert "by its own path" not in only_linked.json()["detail"]
        assert "deleting the folder link" in only_linked.json()["detail"]
        assert "file pattern" in only_linked.json()["detail"]
        assert real.read_text() == "id\n3\n"
        assert "c.csv" in _row_names(root)

    def test_the_real_file_stays_deletable_by_its_own_path(self, tmp_path: Path) -> None:
        root = _project(tmp_path)
        real = _write(root / "data" / "sub" / "c.csv", "id\n3\n")
        _link(root / "data" / "linkdir", root / "data" / "sub", folder=True)
        _add_rows(root, "sub/c.csv")

        resp = _delete(_client(root, pattern="**/*.csv"), real)

        assert resp.status_code == 200
        assert not real.exists()
        assert "c.csv" not in _row_names(root)

    def test_a_link_sharing_the_real_files_name_keeps_the_real_files_rows(
        self, tmp_path: Path
    ) -> None:
        root = _project(tmp_path)
        real = _write(root / "data" / "sub" / "c.csv", "id\n3\n")
        _link(root / "data" / "other" / "c.csv", real)
        _add_rows(root, "sub/c.csv")

        resp = _delete(_client(root, pattern="**/*.csv"), root / "data" / "other" / "c.csv")

        assert resp.status_code == 200
        assert not os.path.lexists(root / "data" / "other" / "c.csv")
        assert real.read_text() == "id\n3\n"
        assert "c.csv" in _row_names(root)

    def test_a_loaded_link_loses_its_own_rows_and_keeps_its_target(self, tmp_path: Path) -> None:
        # the pattern does not reach the target, so the link was loaded under its own name
        root = _project(tmp_path)
        target = _write(root / "data" / "archive" / "x.csv", "id\n9\n")
        _link(root / "data" / "latest.csv", target)
        _add_rows(root, "latest.csv", "archive/x.csv")

        resp = _delete(_client(root, pattern="*.csv"), root / "data" / "latest.csv")

        assert resp.status_code == 200
        assert not os.path.lexists(root / "data" / "latest.csv")
        assert target.read_text() == "id\n9\n"
        names = _row_names(root)
        assert "latest.csv" not in names
        assert "x.csv" in names

    def test_a_folder_link_back_to_the_source_folder_is_refused(self, tmp_path: Path) -> None:
        root = _project(tmp_path)
        real = _write(root / "data" / "a.csv", "id\n7\n")
        _link(root / "data" / "self", root / "data", folder=True)

        resp = _delete(_client(root, pattern="**/*.csv"), root / "data" / "self" / "a.csv")

        assert resp.status_code == 403
        assert real.read_text() == "id\n7\n"

    def test_a_link_from_outside_into_the_source_folder_is_refused(self, tmp_path: Path) -> None:
        root = _project(tmp_path)
        real = _write(root / "data" / "a.csv", "id\n7\n")
        _link(tmp_path / "elsewhere" / "alias", root / "data", folder=True)

        resp = _delete(_client(root, pattern="*.csv"), tmp_path / "elsewhere" / "alias" / "a.csv")

        assert resp.status_code == 403
        assert real.read_text() == "id\n7\n"

    def test_a_dot_dot_path_is_refused(self, tmp_path: Path) -> None:
        root = _project(tmp_path)
        real = _write(root / "data" / "a.csv", "id\n7\n")
        (root / "data" / "sub").mkdir()

        resp = _delete(_client(root, pattern="**/*.csv"), Path(f"{root / 'data' / 'sub'}/../a.csv"))

        assert resp.status_code == 403
        assert real.read_text() == "id\n7\n"

    def test_a_junction_style_folder_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # a Windows junction is not a symlink to os.path.islink; the guard must still see it
        from dango.utils import link_safe_read

        root = _project(tmp_path)
        real = _write(root / "data" / "sub" / "c.csv", "id\n3\n")
        junction = os.stat(root / "data" / "sub")
        plain = link_safe_read.is_link
        monkeypatch.setattr(
            link_safe_read,
            "is_link",
            lambda info: os.path.samestat(info, junction) or plain(info),
        )

        resp = _delete(_client(root, pattern="**/*.csv"), real)

        assert resp.status_code == 403
        assert real.read_text() == "id\n3\n"

    def test_a_link_the_pattern_does_not_match_is_refused(self, tmp_path: Path) -> None:
        # its target is a source file, but the link itself is not one
        root = _project(tmp_path)
        real = _write(root / "data" / "a.csv", "id\n7\n")
        _link(root / "data" / "zlink.csv", real)

        resp = _delete(_client(root, pattern="a*.csv"), root / "data" / "zlink.csv")

        assert resp.status_code == 403
        assert (root / "data" / "zlink.csv").is_symlink()
        assert real.read_text() == "id\n7\n"

    def test_a_listed_folder_that_is_not_the_source_folder_is_ignored(self, tmp_path: Path) -> None:
        from fastapi import HTTPException

        from dango.web.source_file_guard import check_deletable_source_file

        root = _project(tmp_path)
        _write(root / "data" / "a.csv", "id\n7\n")
        other = _write(root / "other" / "a.csv", "id\n8\n")

        with pytest.raises(HTTPException):
            check_deletable_source_file(
                other,
                source_dir=(root / "data").resolve(),
                file_pattern="*.csv",
                project_root=root.resolve(),
                warehouse_path=(root / "data" / "warehouse.duckdb").resolve(),
                listed_dir=root / "other",
            )
        assert other.read_text() == "id\n8\n"

    def test_a_source_folder_that_is_itself_a_link_keeps_its_files_deletable(
        self, tmp_path: Path
    ) -> None:
        root = _project(tmp_path)
        real = _write(tmp_path / "external" / "e.csv", "id\n5\n")
        _link(root / "linked_data", tmp_path / "external", folder=True)

        resp = _delete(
            _client(root, pattern="*.csv", directory="linked_data"), root / "linked_data" / "e.csv"
        )

        assert resp.status_code == 200
        assert not real.exists()
