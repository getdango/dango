"""tests/unit/test_windows_product_paths.py

SSH key generation without os.fchmod, and file-source directory spelling across Windows and POSIX.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from unittest.mock import MagicMock, patch

import duckdb
import pytest
import yaml
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from dango.auth.models import Role, User
from dango.config.loader import ConfigLoader
from dango.config.models import CSVSourceConfig, LocalFilesSourceConfig
from dango.exceptions import CloudSSHError
from dango.platform.cloud.ssh import SSHManager

pytestmark = pytest.mark.unit

_BACKSLASHED = "data\\uploads\\orders"


# ---------------------------------------------------------------------------
# SSH key generation
# ---------------------------------------------------------------------------


@pytest.fixture
def no_fchmod(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove os.fchmod, as on Windows before Python 3.13."""
    monkeypatch.delattr(os, "fchmod", raising=False)


def _manager(tmp_path: Path) -> SSHManager:
    return SSHManager(key_path=tmp_path / ".dango" / "cloud_key")


def _assert_pair_matches(manager: SSHManager, public_key: str) -> None:
    from cryptography.hazmat.primitives.serialization import (
        Encoding,
        PublicFormat,
        load_ssh_private_key,
    )

    private = load_ssh_private_key(manager.key_path.read_bytes(), password=None)
    derived = private.public_key().public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH)
    assert derived.decode("utf-8") == public_key
    assert manager.get_public_key() == public_key


def _kept_copies(manager: SSHManager) -> list[Path]:
    base = manager.key_path.parent / "backups" / "ssh-keys"
    return sorted(base.glob(f"*/{manager.key_path.name}"))


class TestKeyGeneration:
    def test_generates_without_fchmod(self, tmp_path: Path, no_fchmod: None) -> None:
        manager = _manager(tmp_path)
        public_key = manager.generate_key_pair()
        _assert_pair_matches(manager, public_key)

    def test_key_bytes_have_no_carriage_returns(self, tmp_path: Path) -> None:
        manager = _manager(tmp_path)
        manager.generate_key_pair()
        assert b"\r" not in manager.key_path.read_bytes()

    def test_retry_over_an_empty_key_file_recovers(self, tmp_path: Path) -> None:
        manager = _manager(tmp_path)
        manager.key_path.parent.mkdir(parents=True)
        manager.key_path.write_bytes(b"")
        public_key = manager.generate_key_pair()
        _assert_pair_matches(manager, public_key)
        assert _kept_copies(manager) == []

    def test_a_non_empty_key_is_kept_before_it_is_replaced(self, tmp_path: Path) -> None:
        manager = _manager(tmp_path)
        manager.key_path.parent.mkdir(parents=True)
        manager.key_path.write_bytes(b"first key\n")
        manager.generate_key_pair()
        manager.key_path.write_bytes(b"second key\n")
        manager.generate_key_pair()

        copies = _kept_copies(manager)
        assert sorted(p.read_bytes() for p in copies) == [b"first key\n", b"second key\n"]
        ignore = manager.key_path.parent / "backups" / "ssh-keys" / ".gitignore"
        assert ignore.read_text(encoding="utf-8") == "*\n"
        if os.name == "posix":
            assert [stat.S_IMODE(p.stat().st_mode) for p in copies] == [0o600, 0o600]

    def test_key_is_left_alone_when_it_cannot_be_kept(self, tmp_path: Path) -> None:
        manager = _manager(tmp_path)
        manager.key_path.parent.mkdir(parents=True)
        manager.key_path.write_bytes(b"only copy\n")
        (manager.key_path.parent / "backups").write_text("not a folder", encoding="utf-8")
        with pytest.raises(CloudSSHError):
            manager.generate_key_pair()
        assert manager.key_path.read_bytes() == b"only copy\n"

    def test_an_existing_looser_key_file_ends_up_owner_only(self, tmp_path: Path) -> None:
        manager = _manager(tmp_path)
        manager.key_path.parent.mkdir(parents=True)
        manager.key_path.write_bytes(b"")
        manager.key_path.chmod(0o644)
        before = stat.S_IMODE(manager.key_path.stat().st_mode)
        manager.generate_key_pair()
        expected = 0o600 if os.name == "posix" else before
        assert stat.S_IMODE(manager.key_path.stat().st_mode) == expected


# ---------------------------------------------------------------------------
# sources.yml directory spelling
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "written"),
    [
        (PureWindowsPath("data\\uploads\\orders"), "data/uploads/orders"),
        (PureWindowsPath("..\\shared"), "../shared"),
        (PureWindowsPath("C:\\exports\\orders"), "C:\\exports\\orders"),
        (PureWindowsPath("\\\\server\\share\\orders"), "\\\\server\\share\\orders"),
        (PureWindowsPath("\\exports"), "\\exports"),
        (PureWindowsPath("C:exports\\orders"), "C:exports\\orders"),
        (PurePosixPath("data/uploads/orders"), "data/uploads/orders"),
        (PurePosixPath("/srv/exports"), "/srv/exports"),
        (PurePosixPath("data/My\\ Folder"), "data/My\\ Folder"),
    ],
)
@pytest.mark.parametrize("model", [CSVSourceConfig, LocalFilesSourceConfig])
def test_written_directory(model: type[CSVSourceConfig], value: Any, written: str) -> None:
    config = model.model_construct(directory=value, file_pattern="*.csv")
    assert config.model_dump(mode="json")["directory"] == written
    assert config.model_dump()["directory"] == value


def test_relative_directory_is_written_with_forward_slashes() -> None:
    """With this platform's own Path type (backslashes on Windows)."""
    config = LocalFilesSourceConfig(directory=Path("data") / "uploads" / "orders")
    assert config.model_dump(mode="json")["directory"] == "data/uploads/orders"


@pytest.mark.parametrize(
    "directory",
    [
        "data/uploads/orders",
        "data/My\\ Folder",
        "C:\\exports\\orders",
        "\\\\server\\share\\orders",
        "\\exports",
        "C:exports\\orders",
        "/srv/ex\\ports",
        "orders",
    ],
)
def test_directory_read_unchanged(tmp_path: Path, directory: str) -> None:
    from dango.config.source_paths import read_directory

    assert read_directory(tmp_path, directory) == directory


def test_backslashed_directory_is_read_as_folders(tmp_path: Path) -> None:
    from dango.config.source_paths import read_directory

    (tmp_path / "data" / "uploads" / "orders").mkdir(parents=True)
    read = read_directory(tmp_path, _BACKSLASHED)
    assert (tmp_path / read).samefile(tmp_path / "data" / "uploads" / "orders")


def test_existing_folder_named_with_backslashes_still_wins(tmp_path: Path) -> None:
    """On POSIX this is one folder whose name holds backslashes; it keeps being the one read."""
    from dango.config.source_paths import read_directory

    literal = tmp_path / _BACKSLASHED
    literal.mkdir(parents=True)
    (tmp_path / "data" / "uploads" / "orders").mkdir(parents=True, exist_ok=True)
    assert (tmp_path / read_directory(tmp_path, _BACKSLASHED)).samefile(literal)


def _project(
    tmp_path: Path, directory: str = _BACKSLASHED, source_type: str = "local_files"
) -> Path:
    (tmp_path / ".dango").mkdir()
    data = {
        "version": "1.0",
        "sources": [
            {
                "name": "orders",
                "type": source_type,
                "enabled": True,
                source_type: {"directory": directory, "file_pattern": "*.csv"},
            }
        ],
    }
    (tmp_path / ".dango" / "sources.yml").write_text(yaml.safe_dump(data), encoding="utf-8")
    return tmp_path


def _nested(root: Path) -> Path:
    folder = root / "data" / "uploads" / "orders"
    folder.mkdir(parents=True)
    (folder / "orders.csv").write_text("id\n1\n2\n", encoding="utf-8")
    return folder


@pytest.mark.parametrize("source_type", ["local_files", "csv"])
def test_a_windows_written_project_loads_its_files(tmp_path: Path, source_type: str) -> None:
    from dango.ingestion.csv_loader import CSVLoader

    root = _project(tmp_path, source_type=source_type)
    _nested(root)
    source = ConfigLoader(root).load_sources_config().sources[0]
    config = getattr(source, source_type)
    database = root / "data" / "warehouse.duckdb"
    CSVLoader(root, database).load("orders", config, target_schema="raw_orders")
    with duckdb.connect(str(database), read_only=True) as conn:
        assert conn.execute("SELECT count(*) FROM raw_orders.orders").fetchone() == (2,)


def test_saving_a_loaded_windows_file_writes_forward_slashes(tmp_path: Path) -> None:
    root = _project(tmp_path)
    _nested(root)
    loader = ConfigLoader(root)
    loader.save_sources_config(loader.load_sources_config())
    saved = yaml.safe_load((root / ".dango" / "sources.yml").read_text(encoding="utf-8"))
    assert saved["sources"][0]["local_files"]["directory"] == "data/uploads/orders"


def test_absolute_directory_inside_the_project_is_stored_with_forward_slashes(
    tmp_path: Path,
) -> None:
    from dango.ingestion.sources.setup_service import prepare_source_directory

    absolute = str(tmp_path / "data" / "uploads" / "orders")
    params, warnings, _ = prepare_source_directory(tmp_path, "orders", {"directory": absolute})
    assert params["directory"] == "data/uploads/orders"
    assert not any(".gitignore" in warning for warning in warnings)


# ---------------------------------------------------------------------------
# Web file endpoints read sources.yml themselves
# ---------------------------------------------------------------------------


@pytest.fixture
def web(tmp_path: Path) -> Any:
    from dango.web.routes.upload import router

    root = _project(tmp_path)
    app = FastAPI()
    app.state.project_root = root
    app.include_router(router)

    @app.middleware("http")
    async def set_user(request: Request, call_next: Any) -> Any:
        request.state.user = User(email="ed@example.com", role=Role.EDITOR)
        request.state.auth_method = "session"
        return await call_next(request)

    with (
        patch("dango.web.routes.upload.get_project_root", return_value=root),
        patch("dango.web.helpers.get_project_root", return_value=root),
        patch("dango.web.routes.upload.ws_manager.broadcast"),
        patch("dango.web.routes.upload.append_log_entry"),
    ):
        yield root, TestClient(app, raise_server_exceptions=False)


def test_web_file_list_reads_the_nested_folder(web: Any) -> None:
    root, client = web
    _nested(root)
    body = client.get("/api/sources/orders/csv-files").json()
    assert [f["filename"] for f in body["files"]] == ["orders.csv"]


def test_web_upload_writes_into_the_nested_folder(web: Any) -> None:
    root, client = web
    response = client.post(
        "/api/sources/orders/upload-csv",
        files={"file": ("new.csv", b"id\n1\n", "text/csv")},
        headers={"X-Requested-With": "XMLHttpRequest"},
    )
    assert response.status_code == 200, response.text
    assert (root / "data" / "uploads" / "orders" / "new.csv").is_file()


def test_web_delete_accepts_a_file_in_the_nested_folder(web: Any) -> None:
    root, client = web
    target = _nested(root) / "orders.csv"
    (root / "data" / "warehouse.duckdb").unlink(missing_ok=True)
    duckdb.connect(str(root / "data" / "warehouse.duckdb")).close()
    config = MagicMock()
    config.platform.duckdb_path = "data/warehouse.duckdb"
    loader = MagicMock()
    loader.return_value.load_config.return_value = config
    with (
        patch("dango.web.routes.upload.run_dbt_after_delete"),
        patch("dango.config.ConfigLoader", loader),
    ):
        response = client.delete(
            "/api/sources/orders/csv-files",
            params={"file_path": str(target)},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
    assert response.status_code == 200, response.text
    assert not target.exists()


# ---------------------------------------------------------------------------
# Push change detection compares local keys with the server's
# ---------------------------------------------------------------------------


def _nested_dbt_files(root: Path) -> str:
    """One unchanged model and macro in subfolders; returns their MD5."""
    import hashlib

    content = b"select 1\n"
    for kind in ("models", "macros"):
        folder = root / "dbt" / kind / "staging"
        folder.mkdir(parents=True)
        (folder / f"{kind}_item.sql").write_bytes(content)
    return hashlib.md5(content, usedforsecurity=False).hexdigest()


def test_local_hash_keys_use_forward_slashes(tmp_path: Path) -> None:
    from dango.platform.cloud.file_sync import _compute_local_hashes

    _nested_dbt_files(tmp_path)
    keys = list(_compute_local_hashes(tmp_path / "dbt" / "models", "*.sql"))
    assert keys == ["staging/models_item.sql"]


def test_unchanged_nested_files_are_not_reported_as_changed(tmp_path: Path) -> None:
    from dango.platform.cloud import file_sync
    from dango.platform.cloud.ssh import CommandResult

    md5 = _nested_dbt_files(tmp_path)
    remote = file_sync.REMOTE_PROJECT_DIR

    def exec_command(command: str, **_kwargs: Any) -> CommandResult:
        out = ""
        for kind in ("models", "macros"):
            if command.startswith(f"find {remote}/dbt/{kind} "):
                out = f"{md5}  {remote}/dbt/{kind}/staging/{kind}_item.sql\n"
        return CommandResult(stdout=out, stderr="", exit_code=0)

    ssh = MagicMock()
    ssh.exec_command.side_effect = exec_command
    with (
        patch.object(file_sync.shutil, "which", return_value="rsync"),
        patch.object(file_sync, "refuse_empty_mirrors"),
        patch.object(file_sync, "rsync_target"),
        patch.object(file_sync, "_rsync_directory"),
    ):
        result = file_sync.sync_project_files(
            ssh, tmp_path, remote_host="203.0.113.10", dry_run=True
        )

    assert result.is_first_deploy is False
    assert (result.added_models, result.changed_models, result.removed_models) == ([], [], [])
    assert result.has_macro_changes is False


# ---------------------------------------------------------------------------
# Script names are the keys of scripts.yml and schedules.yml
# ---------------------------------------------------------------------------


def test_a_script_in_a_subfolder_matches_its_config_entry(tmp_path: Path) -> None:
    from dango.web.routes.scripts_helpers import _discover_scripts

    (tmp_path / "scripts" / "marketing").mkdir(parents=True)
    (tmp_path / "scripts" / "marketing" / "report.py").write_text("print(1)\n", encoding="utf-8")
    (tmp_path / ".dango").mkdir()
    (tmp_path / ".dango" / "scripts.yml").write_text(
        "scripts:\n- path: marketing/report.py\n  timeout_seconds: 1234\n", encoding="utf-8"
    )

    scripts = _discover_scripts(tmp_path)

    assert scripts == [
        {"name": "marketing/report.py", "path": "marketing/report.py", "timeout_seconds": 1234}
    ]


def test_names_typed_with_this_computers_separator_still_match(tmp_path: Path) -> None:
    """On Windows ``marketing\\report.py`` is the same file as ``marketing/report.py``."""
    from dango.config.schedules import ScheduleConfig
    from dango.config.scripts import ScriptConfig
    from dango.web.routes.scripts_helpers import _get_script_timeout

    typed = os.path.join("marketing", "report.py")
    (tmp_path / ".dango").mkdir()
    (tmp_path / ".dango" / "scripts.yml").write_text(
        f"scripts:\n- path: {typed}\n  timeout_seconds: 1234\n", encoding="utf-8"
    )
    schedule = ScheduleConfig(name="report", type="script", cron="0 6 * * *", script_path=typed)

    assert ScriptConfig(path=typed).path == "marketing/report.py"
    assert schedule.script_path == "marketing/report.py"
    assert _get_script_timeout(tmp_path, "marketing/report.py") == 1234
