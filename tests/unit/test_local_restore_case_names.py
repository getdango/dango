"""tests/unit/test_local_restore_case_names.py

``dango backup restore`` with archive names that differ only in letter case from a project file.

On a disk that ignores case (macOS and Windows by default), ``data/Warehouse.duckdb`` IS the
warehouse: a restore must treat it as one (move the dlt state aside, warn about duplicates), or
later syncs skip the rows loaded since the backup.  Two archive names that land on one file there
would keep only one of them: the restore refuses before anything changes.  On a disk that keeps
case apart they are different files and nothing changes.
"""

from __future__ import annotations

import io
import re
import sys
import tarfile
import unicodedata
from pathlib import Path
from typing import Any
from unittest.mock import patch

import duckdb
import pytest
from click.testing import CliRunner

from tests.factories.backup_shell import make_duckdb

pytestmark = pytest.mark.unit

_WAREHOUSE = "data/warehouse.duckdb"
_LB = "dango.cli.commands.local_backup"


def _plain(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"\x1b\[[0-9;]*m", "", text))


def _disk_ignores_case(directory: Path) -> bool:
    probe = directory / "case-probe-file"
    probe.write_text("x", encoding="utf-8")
    try:
        return (directory / "CASE-PROBE-FILE").exists()
    finally:
        probe.unlink()


def _project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """A project with a live warehouse and dlt state for source ``mine``."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("DLT_DATA_DIR", raising=False)
    monkeypatch.delenv("DANGO_CLOUD_MODE", raising=False)
    pipelines = tmp_path / "project" / ".dlt" / "pipelines"  # the project's own (1.0.15)
    (pipelines / "mine").mkdir(parents=True)
    (pipelines / "mine" / "state.json").write_text("mine", encoding="utf-8")
    project = tmp_path / "project"
    make_duckdb(project / _WAREHOUSE, "live")
    (project / ".dango").mkdir()
    (project / ".dango" / "sources.yml").write_text(
        "version: '1.0'\nsources:\n  - name: mine\n    type: csv\n"
        "    csv:\n      directory: data/uploads\n",
        encoding="utf-8",
    )
    return project, pipelines


def _restore(tmp_path: Path, project: Path, members: dict[str, bytes]) -> Any:
    from dango.cli.commands.local_backup import backup_group

    archive = tmp_path / "backup-1.tar.gz"
    with tarfile.open(archive, mode="w:gz") as tf:
        for rel, data in members.items():
            info = tarfile.TarInfo(f"backup-1/{rel}")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    with patch(f"{_LB}.require_project_context", return_value=project):
        return CliRunner().invoke(
            backup_group, ["restore", str(archive), "--yes"], obj={"project_root": project}
        )


def _archived_warehouse(tmp_path: Path) -> bytes:
    make_duckdb(tmp_path / "archived.duckdb", "archive")
    return (tmp_path / "archived.duckdb").read_bytes()


def _value(path: Path) -> str:
    conn = duckdb.connect(str(path), read_only=True)
    try:
        return str(conn.execute("SELECT v FROM t").fetchone()[0])
    finally:
        conn.close()


def _state_moved(pipelines: Path) -> bool:
    return (
        not (pipelines / "mine").exists() and len(list(pipelines.glob("mine.pre-restore-*"))) == 1
    )


def _as_if_case_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the restore believe the disk ignores case and Unicode form (any test host)."""
    from dango.cli.commands import local_backup_files

    def collide(_directory: Path, x: str, y: str) -> bool:
        return (
            unicodedata.normalize("NFC", x).casefold() == unicodedata.normalize("NFC", y).casefold()
        )

    monkeypatch.setattr(local_backup_files, "_names_collide", collide, raising=False)


# --- the warehouse under another capitalisation -----------------------------------------------


def test_a_case_variant_warehouse_name_is_handled_like_this_disk_handles_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real disk of the test host decides: one file (macOS, Windows) or two (Linux)."""
    project, pipelines = _project(tmp_path, monkeypatch)
    result = _restore(tmp_path, project, {"data/Warehouse.duckdb": _archived_warehouse(tmp_path)})
    assert result.exit_code == 0, result.output
    output = _plain(result.output)
    if _disk_ignores_case(project / "data"):
        assert _value(project / _WAREHOUSE) == "archive"
        assert _state_moved(pipelines), (
            f"newer dlt state left beside the restored warehouse: {output}"
        )
        assert "(duplicates)" in output, output
    else:
        assert _value(project / _WAREHOUSE) == "live"
        assert _value(project / "data" / "Warehouse.duckdb") == "archive"
        assert (pipelines / "mine" / "state.json").read_text(encoding="utf-8") == "mine"
        assert "(duplicates)" not in output, output


def test_a_case_variant_warehouse_name_resets_the_state_where_case_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same on every host: the restore asks the disk, here told that case is ignored."""
    project, pipelines = _project(tmp_path, monkeypatch)
    _as_if_case_ignored(monkeypatch)
    result = _restore(tmp_path, project, {"data/WAREHOUSE.DuckDB": _archived_warehouse(tmp_path)})
    assert result.exit_code == 0, result.output
    assert _state_moved(pipelines), result.output
    assert "(duplicates)" in _plain(result.output), result.output


def test_a_case_variant_warehouse_name_with_no_live_warehouse_still_resets_the_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No warehouse to compare with: the name alone is checked against the disk's rules."""
    project, pipelines = _project(tmp_path, monkeypatch)
    (project / _WAREHOUSE).unlink()
    _as_if_case_ignored(monkeypatch)
    result = _restore(tmp_path, project, {"data/Warehouse.duckdb": _archived_warehouse(tmp_path)})
    assert result.exit_code == 0, result.output
    assert _state_moved(pipelines), result.output
    assert "(duplicates)" in _plain(result.output), result.output


def test_an_unrelated_data_file_never_resets_the_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, pipelines = _project(tmp_path, monkeypatch)
    _as_if_case_ignored(monkeypatch)
    result = _restore(tmp_path, project, {"data/uploads/orders.csv": b"a\n1\n"})
    assert result.exit_code == 0, result.output
    assert (pipelines / "mine" / "state.json").read_text(encoding="utf-8") == "mine"
    assert "(duplicates)" not in _plain(result.output)


# --- two archive names, one file on this disk --------------------------------------------------


def test_two_names_for_one_file_are_refused_before_anything_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, pipelines = _project(tmp_path, monkeypatch)
    (project / "data" / "uploads").mkdir(parents=True)
    (project / "data" / "uploads" / "a.csv").write_text("live\n", encoding="utf-8")
    _as_if_case_ignored(monkeypatch)
    result = _restore(
        tmp_path,
        project,
        {
            _WAREHOUSE: _archived_warehouse(tmp_path),
            "data/uploads/a.csv": b"one\n",
            "data/uploads/A.csv": b"two\n",
        },
    )
    output = _plain(result.output)
    assert result.exit_code != 0, output
    assert "data/uploads/a.csv" in output and "data/uploads/A.csv" in output, output
    assert "Nothing was restored" in output, output
    assert _value(project / _WAREHOUSE) == "live"
    assert (project / "data" / "uploads" / "a.csv").read_text(encoding="utf-8") == "live\n"
    assert (pipelines / "mine" / "state.json").read_text(encoding="utf-8") == "mine"
    from dango.utils.restore_marker import MARKER

    assert not (project / MARKER).exists()


def test_two_warehouse_names_are_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project, pipelines = _project(tmp_path, monkeypatch)
    _as_if_case_ignored(monkeypatch)
    archived = _archived_warehouse(tmp_path)
    result = _restore(tmp_path, project, {_WAREHOUSE: archived, "data/Warehouse.duckdb": archived})
    assert result.exit_code != 0, result.output
    assert _value(project / _WAREHOUSE) == "live"
    assert (pipelines / "mine" / "state.json").read_text(encoding="utf-8") == "mine"


def test_names_this_disk_keeps_apart_are_both_restored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, _ = _project(tmp_path, monkeypatch)
    from dango.cli.commands import local_backup_files

    monkeypatch.setattr(
        local_backup_files, "_names_collide", lambda _d, x, y: x == y, raising=False
    )
    result = _restore(
        tmp_path, project, {"data/uploads/a.csv": b"one\n", "data/uploads/A.csv": b"two\n"}
    )
    assert result.exit_code == 0, result.output


def test_the_refusal_says_where_such_names_come_from_and_what_to_do(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Linux server backup can hold both names; restoring it on macOS or Windows is refused."""
    project, _ = _project(tmp_path, monkeypatch)
    _as_if_case_ignored(monkeypatch)
    result = _restore(
        tmp_path, project, {"data/uploads/a.csv": b"one\n", "data/uploads/A.csv": b"two\n"}
    )
    output = _plain(result.output)
    assert result.exit_code != 0, output
    assert "Linux server" in output, output
    assert "rename or remove one" in output, output
    assert "dango remote backup restore" in output and "--from-local" in output, output


# --- other spellings of a path -----------------------------------------------------------------


@pytest.mark.parametrize(
    "name", ["data/./warehouse.duckdb", "data//warehouse.duckdb", "data/uploads/./orders.csv"]
)
def test_a_name_with_an_empty_or_dot_part_is_never_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """``data/./warehouse.duckdb`` lands on the warehouse; no Dango archive has such names."""
    project, pipelines = _project(tmp_path, monkeypatch)
    result = _restore(tmp_path, project, {name: _archived_warehouse(tmp_path)})
    output = _plain(result.output)
    assert result.exit_code == 1, output
    assert "Restore incomplete" in output, output
    assert _value(project / _WAREHOUSE) == "live"
    assert not (project / "data" / "uploads" / "orders.csv").exists()
    assert (pipelines / "mine" / "state.json").read_text(encoding="utf-8") == "mine"


@pytest.mark.parametrize("name", ["data/./x.csv", "data//x.csv", "./data/x.csv", "data/x.csv/"])
def test_is_safe_member_path_refuses_empty_and_dot_parts(name: str) -> None:
    from dango.cli.commands.local_backup_files import is_safe_member_path

    assert not is_safe_member_path(name, windows=False)
    assert is_safe_member_path("data/x.csv", windows=False)


def test_a_short_name_of_the_warehouse_counts_as_the_warehouse(tmp_path: Path) -> None:
    """Windows 8.3 names (``WAREHO~1.DUC``): one file under two names, found by its file id.

    Simulated with a hard link, which has the same file id; a real short name is tested below.
    ``~9`` keeps clear of the short name Windows itself may give the warehouse (``~1``).
    """
    from dango.cli.commands.local_backup_files import warehouse_names

    root = tmp_path / "root"
    make_duckdb(root / _WAREHOUSE, "live")
    alias = root / "data" / "WAREHO~9.DUC"
    alias.hardlink_to(root / _WAREHOUSE)
    (root / "data" / "OTHER~1.CSV").write_text("x", encoding="utf-8")
    names = ["data/WAREHO~9.DUC", "data/OTHER~1.CSV", "data/NEW~1.DUC"]
    assert warehouse_names(root, names, _WAREHOUSE) == {"data/WAREHO~9.DUC"}


def test_two_names_of_the_warehouse_by_file_id_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, pipelines = _project(tmp_path, monkeypatch)
    (project / "data" / "WAREHO~9.DUC").hardlink_to(project / _WAREHOUSE)
    archived = _archived_warehouse(tmp_path)
    result = _restore(tmp_path, project, {_WAREHOUSE: archived, "data/WAREHO~9.DUC": archived})
    output = _plain(result.output)
    assert result.exit_code != 0, output
    assert "Nothing was restored" in output, output
    assert _value(project / _WAREHOUSE) == "live"
    assert (pipelines / "mine" / "state.json").read_text(encoding="utf-8") == "mine"


def _short_name(path: Path) -> str | None:
    import ctypes

    buffer = ctypes.create_unicode_buffer(520)
    size = ctypes.windll.kernel32.GetShortPathNameW(str(path), buffer, 520)  # type: ignore[attr-defined]
    short = Path(buffer.value).name if size else None
    return short if short and short != path.name else None


@pytest.mark.skipif(sys.platform != "win32", reason="8.3 short names exist only on Windows")
def test_a_real_short_name_of_the_warehouse_resets_the_state_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, pipelines = _project(tmp_path, monkeypatch)
    short = _short_name(project / _WAREHOUSE)
    if short is None:
        pytest.skip("this volume makes no 8.3 short names")
    result = _restore(tmp_path, project, {f"data/{short}": _archived_warehouse(tmp_path)})
    assert result.exit_code == 0, result.output
    assert _value(project / _WAREHOUSE) == "archive"
    assert _state_moved(pipelines), result.output
    assert "(duplicates)" in _plain(result.output), result.output


# --- the disk probe itself -------------------------------------------------------------------


def test_same_destination_asks_the_real_disk(tmp_path: Path) -> None:
    from dango.cli.commands.local_backup_files import same_destination

    root = tmp_path / "root"
    (root / "data").mkdir(parents=True)
    ignores = _disk_ignores_case(root / "data")
    assert same_destination(root, "data/a.csv", "data/a.csv")
    assert same_destination(root, "data/a.csv", "data/A.csv") is ignores
    assert same_destination(root, "data/new/a.csv", "data/NEW/a.csv") is ignores  # dirs not there
    assert same_destination(root, "Data/x/a.csv", "data/x/A.csv") is ignores
    assert not same_destination(root, "data/a.csv", "data/b.csv")
    assert not same_destination(root, "data/a.csv", "data/x/a.csv")
    assert not list(root.rglob("*probe*")), "the probe file was left behind"


def test_a_probe_that_cannot_be_made_counts_as_one_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read-only folder (no probe) leans to the safe side: the names are treated as one file."""
    from dango.cli.commands import local_backup_files

    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise PermissionError("read-only folder")

    monkeypatch.setattr(local_backup_files.tempfile, "mkstemp", refuse)
    root = tmp_path / "root"
    (root / "data").mkdir(parents=True)
    assert local_backup_files.same_destination(root, "data/a.csv", "data/A.csv")
    assert not local_backup_files.same_destination(root, "data/a.csv", "data/b.csv")
