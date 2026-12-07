"""tests/unit/test_damaged_state_files.py

Files an earlier interrupted write left empty or unreadable are written again, not kept as user edits, and a full disk is reported in plain words.
"""

from __future__ import annotations

import errno
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.factories import failure_injection as fi
from tests.factories.state_write_scenarios import SCENARIOS, USER_SCHEMA
from tests.factories.write_injection import injecting

pytestmark = pytest.mark.unit


def _staging(root: Path) -> Path:
    return root / "dbt" / "models" / "staging"


@pytest.mark.parametrize("name", ["stg_sales__sales.sql", "sources_sales.yml", "stg_sales.yml"])
@pytest.mark.parametrize("blank", [b"", b"\n  \n"])
def test_blank_generated_file_is_generated_again(tmp_path: Path, name: str, blank: bytes) -> None:
    scenario = SCENARIOS["generate"]
    scenario.prepare(tmp_path)
    _staging(tmp_path).mkdir(parents=True)
    (_staging(tmp_path) / name).write_bytes(blank)

    summary = scenario.run(tmp_path)

    assert scenario.check_final(tmp_path) == []
    reasons = [s.get("reason", "") for s in summary["skipped"]]
    assert not any("customized" in r.lower() for r in reasons), reasons


def test_blank_model_is_not_a_customized_model(tmp_path: Path) -> None:
    from dango.utils.inferred_tests import is_customized_model

    (tmp_path / "stg_sales__sales.sql").write_bytes(b"")
    assert is_customized_model(tmp_path, "stg_sales__sales") is False
    (tmp_path / "stg_sales__sales.sql").write_text("select 1\n", encoding="utf-8")
    assert is_customized_model(tmp_path, "stg_sales__sales") is True


def _save(root: Path, rows: int) -> None:
    from dango.utils.sync_history import save_sync_history_entry

    save_sync_history_entry(root, "sales", {"status": "success", "rows_processed": rows})


def test_empty_history_file_does_not_stop_later_saves(tmp_path: Path) -> None:
    from dango.utils.sync_history import load_sync_history

    history = tmp_path / ".dango" / "history"
    history.mkdir(parents=True)
    (history / "sales.json").write_bytes(b"")

    _save(tmp_path, 7)
    _save(tmp_path, 8)

    assert [e["rows_processed"] for e in load_sync_history(tmp_path, "sales")] == [8, 7]
    assert sorted(p.name for p in history.iterdir()) == ["sales.json"]


@pytest.mark.parametrize("content", [b'[{"status": "succ', b"{}", b"\xff\xfe not text"])
def test_unreadable_history_is_kept_aside_and_a_new_one_started(
    tmp_path: Path, content: bytes
) -> None:
    from dango.utils.sync_history import load_sync_history

    history = tmp_path / ".dango" / "history"
    history.mkdir(parents=True)
    (history / "sales.json").write_bytes(content)

    _save(tmp_path, 7)
    _save(tmp_path, 8)

    assert [e["rows_processed"] for e in load_sync_history(tmp_path, "sales")] == [8, 7]
    kept = [p for p in history.iterdir() if p.name != "sales.json"]
    assert len(kept) == 1, kept
    assert kept[0].name.startswith("sales.json.unreadable-")
    assert kept[0].read_bytes() == content


class _FullDisk(fi.Injector):
    """Every write into a file fails as on a full disk (the open itself still works)."""

    def reach(self, key: str, kind: str, in_transaction: bool, detail: str, error: type) -> None:
        if key.endswith("|file:write"):
            raise OSError(errno.ENOSPC, "No space left on device")


def test_full_disk_during_schema_sync_keeps_the_file_and_says_so(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from dango.cli.schema_manager import SchemaManager

    SCENARIOS["schema-sync"].prepare(tmp_path)

    with injecting(_FullDisk()):
        manager = SchemaManager(tmp_path, tmp_path / "data" / "warehouse.duckdb")
        unsaved = manager.update_schemas_for_models(["fct_orders"])

    assert unsaved == ["fct_orders"]  # reported up to `dango run` and MCP run_transform
    schema = tmp_path / "dbt" / "models" / "marts" / "schema.yml"
    assert schema.read_text(encoding="utf-8") == USER_SCHEMA
    out = " ".join(capsys.readouterr().out.split())
    assert "not enough free disk space" in out
    assert "unchanged" in out
    assert sorted(p.name for p in schema.parent.iterdir()) == ["fct_orders.sql", "schema.yml"]


def test_full_disk_during_history_save_keeps_the_history(tmp_path: Path) -> None:
    scenario = SCENARIOS["history-save"]
    scenario.prepare(tmp_path)
    history = tmp_path / ".dango" / "history"
    before = (history / "sales.json").read_bytes()

    with injecting(_FullDisk()):
        scenario.run(tmp_path)

    assert (history / "sales.json").read_bytes() == before
    assert sorted(p.name for p in history.iterdir()) == ["sales.json"]


def test_full_disk_during_dbt_status_save_keeps_the_status_and_warns(tmp_path: Path) -> None:
    from dango.utils.dbt_status import update_model_status

    SCENARIOS["dbt-status"].prepare(tmp_path)
    status = tmp_path / ".dango" / "dbt_model_status.json"
    before = status.read_bytes()

    with patch("dango.utils.dbt_status.logger") as logger, injecting(_FullDisk()):
        saved = update_model_status(tmp_path)

    assert saved is False
    assert logger.warning.call_args.args == ("dbt_model_status_save_failed",)
    assert status.read_bytes() == before
    assert sorted(p.name for p in status.parent.iterdir()) == ["dbt_model_status.json"]
