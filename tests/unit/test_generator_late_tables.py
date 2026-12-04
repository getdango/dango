"""tests/unit/test_generator_late_tables.py

A table that first appears in a later sync is added to an unedited sources file; an edited one is kept.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import duckdb
import pytest
import yaml
from click.testing import CliRunner
from rich.console import Console

from dango.config.models import DataSource, SourceType
from dango.transformation.generator import DbtModelGenerator

pytestmark = pytest.mark.unit

STAGING = Path("dbt") / "models" / "staging"


def _tables(root: Path, *names: str, source: str = "shop") -> None:
    db = root / "data" / "warehouse.duckdb"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = duckdb.connect(str(db))
    try:
        conn.execute(f"CREATE SCHEMA IF NOT EXISTS raw_{source}")
        for name in names:
            conn.execute(f'CREATE TABLE raw_{source}."{name}" (id INTEGER, note VARCHAR)')
    finally:
        conn.close()


def _source(name: str = "shop", kind: SourceType = SourceType.STRIPE) -> DataSource:
    return DataSource(name=name, type=kind)


def _generate(root: Path, *sources: DataSource, **kwargs: Any) -> dict[str, Any]:
    kwargs.setdefault("skip_customized", True)
    summary = DbtModelGenerator(root).generate_all_models(list(sources or [_source()]), **kwargs)
    assert summary["errors"] == []
    return summary


def _sources_file(root: Path, source: str = "shop") -> Path:
    return root / STAGING / f"sources_{source}.yml"


def _model(root: Path, table: str, source: str = "shop") -> Path:
    return root / STAGING / f"stg_{source}__{table}.sql"


def _declared(root: Path, source: str = "shop") -> list[str]:
    data = yaml.safe_load(_sources_file(root, source).read_text(encoding="utf-8"))
    return [t["name"] for t in data["sources"][0]["tables"]]


def _notice(summary: dict[str, Any], source: str = "shop") -> dict[str, Any]:
    found = [n for n in summary.get("source_notices", []) if n["source"] == source]
    assert len(found) == 1, summary.get("source_notices")
    return found[0]


def _first_sync(root: Path) -> bytes:
    _tables(root, "orders")
    _generate(root)
    return _sources_file(root).read_bytes()


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _assert_withheld(root: Path, summary: dict[str, Any], before: bytes, reason: str) -> None:
    assert _sources_file(root).read_bytes() == before
    assert not _model(root, "refunds").exists()
    assert _model(root, "orders").exists()
    notice = _notice(summary)
    assert notice["file"] == "dbt/models/staging/sources_shop.yml"
    assert notice["missing"] == ["refunds"]
    assert notice["reason"] == reason


class TestUnmodifiedFileIsUpdated:
    def test_new_table_is_appended_and_nothing_already_there_changes(self, tmp_path: Path):
        before = _first_sync(tmp_path)
        _tables(tmp_path, "refunds")

        summary = _generate(tmp_path)

        after = _sources_file(tmp_path).read_bytes()
        assert after.startswith(before) and after != before
        assert b"\r" not in after
        assert _declared(tmp_path) == ["orders", "refunds"]
        assert _model(tmp_path, "refunds").exists()
        assert _notice(summary)["added"] == ["refunds"]
        assert _notice(summary)["missing"] == []
        entry = yaml.safe_load(after)["sources"][0]["tables"][1]
        assert [c["name"] for c in entry["columns"]] == ["id", "note"]

    def test_the_updated_file_still_counts_as_unmodified(self, tmp_path: Path):
        _first_sync(tmp_path)
        _tables(tmp_path, "refunds")
        _generate(tmp_path)
        _tables(tmp_path, "disputes")

        _generate(tmp_path)

        assert _declared(tmp_path) == ["orders", "refunds", "disputes"]

    def test_nothing_new_means_no_write_and_no_notice(self, tmp_path: Path):
        before = _first_sync(tmp_path)

        summary = _generate(tmp_path)

        assert _sources_file(tmp_path).read_bytes() == before
        assert summary.get("source_notices", []) == []

    def test_a_table_gone_from_the_warehouse_stays_listed(self, tmp_path: Path):
        _first_sync(tmp_path)
        conn = duckdb.connect(str(tmp_path / "data" / "warehouse.duckdb"))
        conn.execute("DROP TABLE raw_shop.orders")
        conn.close()
        _tables(tmp_path, "refunds")

        _generate(tmp_path)

        assert _declared(tmp_path) == ["orders", "refunds"]

    def test_two_sources_with_the_same_new_table_name(self, tmp_path: Path):
        shops = [_source("shop"), _source("store")]
        for name in ("shop", "store"):
            _tables(tmp_path, "orders", source=name)
        _generate(tmp_path, *shops)
        for name in ("shop", "store"):
            _tables(tmp_path, "refunds", source=name)

        _generate(tmp_path, *shops)

        for name in ("shop", "store"):
            assert _declared(tmp_path, name) == ["orders", "refunds"]
            data = yaml.safe_load(_sources_file(tmp_path, name).read_text(encoding="utf-8"))
            assert data["sources"][0]["schema"] == f"raw_{name}"

    def test_line_endings_converted_to_crlf_are_not_an_edit(self, tmp_path: Path):
        before = _first_sync(tmp_path).replace(b"\n", b"\r\n")
        _sources_file(tmp_path).write_bytes(before)
        _tables(tmp_path, "refunds")

        _generate(tmp_path)

        after = _sources_file(tmp_path).read_bytes()
        assert after.startswith(before) and after != before
        assert after.count(b"\n") == after.count(b"\r\n")
        assert _declared(tmp_path) == ["orders", "refunds"]

        _tables(tmp_path, "disputes")
        _generate(tmp_path)
        assert _declared(tmp_path) == ["orders", "refunds", "disputes"]

    def test_a_customized_model_for_the_new_table_gets_its_entry(self, tmp_path: Path):
        _first_sync(tmp_path)
        _tables(tmp_path, "refunds")
        mine = "select * from {{ source('shop', 'refunds') }}\n"
        _write(_model(tmp_path, "refunds"), mine)

        _generate(tmp_path)

        assert _declared(tmp_path) == ["orders", "refunds"]
        assert _model(tmp_path, "refunds").read_text(encoding="utf-8") == mine


class TestOtherFilesAreNeverRewritten:
    @pytest.mark.parametrize(
        "edit",
        [
            lambda raw: raw + b"# my note\n",
            lambda raw: raw.replace(b"TODO: Add description", b"Orders we received", 1),
            lambda raw: raw.replace(b"\n", b"\r\n") + b"# my note\r\n",
            lambda raw: raw.rstrip(b"\n"),
        ],
        ids=["comment", "description", "crlf-and-comment", "final-newline-removed"],
    )
    def test_edited_file(self, tmp_path: Path, edit):
        edited = edit(_first_sync(tmp_path))
        _sources_file(tmp_path).write_bytes(edited)
        _tables(tmp_path, "refunds")

        summary = _generate(tmp_path)

        _assert_withheld(tmp_path, summary, edited, "edited")

    @pytest.mark.parametrize("record", ["absent", "only-staging-yml", "corrupt"])
    def test_file_without_a_recorded_hash(self, tmp_path: Path, record: str):
        """A file written by an earlier Dango version has no record for it."""
        before = _first_sync(tmp_path)
        sidecar = tmp_path / ".dango" / "state" / "staging_yaml_hashes.json"
        if record == "absent":
            sidecar.unlink()
        elif record == "corrupt":
            sidecar.write_text("{not json", encoding="utf-8")
        else:
            sidecar.write_text(
                '{"version": 1, "files": {"dbt/models/staging/stg_shop.yml": "abc"}}',
                encoding="utf-8",
            )
        _tables(tmp_path, "refunds")

        summary = _generate(tmp_path)

        _assert_withheld(tmp_path, summary, before, "edited")

    def test_the_model_is_created_once_the_user_lists_the_table(self, tmp_path: Path):
        edited = _first_sync(tmp_path) + b"      - name: refunds\n"
        _sources_file(tmp_path).write_bytes(edited)
        _tables(tmp_path, "refunds")

        summary = _generate(tmp_path)

        assert _sources_file(tmp_path).read_bytes() == edited
        assert _model(tmp_path, "refunds").exists()
        assert summary.get("source_notices", []) == []

    @pytest.mark.parametrize(
        "where", ["models/mine.yml", "models/marts/mine.yaml", "seeds/mine.yml"]
    )
    def test_a_table_declared_elsewhere_is_not_declared_twice(self, tmp_path: Path, where: str):
        before = _first_sync(tmp_path)
        _write(
            tmp_path / "dbt" / where,
            "version: 2\nsources:\n  - name: shop\n    tables:\n      - name: refunds\n",
        )
        _tables(tmp_path, "refunds")

        summary = _generate(tmp_path)

        assert _sources_file(tmp_path).read_bytes() == before
        assert _model(tmp_path, "refunds").exists()
        assert summary.get("source_notices", []) == []

    def test_the_same_table_name_under_another_source_does_not_count(self, tmp_path: Path):
        edited = _first_sync(tmp_path) + b"# mine\n"
        _sources_file(tmp_path).write_bytes(edited)
        _write(
            tmp_path / "dbt" / "models" / "mine.yml",
            "version: 2\nsources:\n  - name: other\n    tables:\n      - name: refunds\n",
        )
        _tables(tmp_path, "refunds")

        summary = _generate(tmp_path)

        _assert_withheld(tmp_path, summary, edited, "edited")

    def test_an_existing_generated_model_is_kept_and_reported(self, tmp_path: Path):
        """A project already broken by an earlier version: say what to add, delete nothing."""
        _tables(tmp_path, "orders", "refunds")
        _generate(tmp_path)
        text = _sources_file(tmp_path).read_text(encoding="utf-8")
        edited = text.split("      - name: refunds\n")[0]
        if "      - name: orders\n" not in edited:
            pytest.fail("expected orders to be listed before refunds")
        _write(_sources_file(tmp_path), edited)

        summary = _generate(tmp_path)

        assert _model(tmp_path, "refunds").exists()
        assert _sources_file(tmp_path).read_text(encoding="utf-8") == edited
        assert _notice(summary)["broken"] == ["refunds"]
        assert _notice(summary)["missing"] == []

    def test_force_does_not_point_a_customized_model_at_an_unlisted_table(self, tmp_path: Path):
        edited = _first_sync(tmp_path) + b"# mine\n"
        _sources_file(tmp_path).write_bytes(edited)
        _tables(tmp_path, "refunds")
        _write(_model(tmp_path, "refunds"), "select 1 as mine\n")

        summary = _generate(tmp_path, skip_customized=False)

        assert _model(tmp_path, "refunds").read_text(encoding="utf-8") == "select 1 as mine\n"
        assert _notice(summary)["missing"] == ["refunds"]

    def test_models_only_leaves_the_file_alone(self, tmp_path: Path):
        before = _first_sync(tmp_path)
        _tables(tmp_path, "refunds")

        summary = _generate(tmp_path, generate_schema_yml=False)

        _assert_withheld(tmp_path, summary, before, "models_only")

    def test_unreadable_sources_file(self, tmp_path: Path):
        broken = _first_sync(tmp_path) + b"  - [unclosed\n"
        _sources_file(tmp_path).write_bytes(broken)
        _tables(tmp_path, "refunds")

        summary = _generate(tmp_path)

        assert _sources_file(tmp_path).read_bytes() == broken
        assert not _model(tmp_path, "refunds").exists()
        assert _notice(summary)["reason"] == "unreadable"

    def test_a_failed_write_leaves_the_file_whole_and_withholds_the_model(self, tmp_path: Path):
        before = _first_sync(tmp_path)
        _tables(tmp_path, "refunds")

        with patch("os.replace", side_effect=PermissionError("in use")):
            summary = _generate(tmp_path)

        _assert_withheld(tmp_path, summary, before, "write_failed")
        assert not list((tmp_path / STAGING).glob("*.tmp"))


class TestGeoNamesModel:
    GEO = "stg_ads__geo_names.sql"

    def _ads(self) -> DataSource:
        return _source("ads", SourceType.GOOGLE_ADS)

    def _first(self, root: Path) -> None:
        _tables(root, "campaigns", source="ads")
        _generate(root, self._ads())

    def test_table_appearing_later_is_listed_with_the_model(self, tmp_path: Path):
        self._first(tmp_path)
        _tables(tmp_path, "geographic_stats", source="ads")

        _generate(tmp_path, self._ads())

        assert "geographic_stats" in _declared(tmp_path, "ads")
        assert (tmp_path / STAGING / self.GEO).exists()

    def test_not_written_while_the_edited_file_does_not_list_the_table(self, tmp_path: Path):
        self._first(tmp_path)
        _write(
            _sources_file(tmp_path, "ads"),
            _sources_file(tmp_path, "ads").read_text(encoding="utf-8") + "# mine\n",
        )
        _tables(tmp_path, "geographic_stats", source="ads")

        summary = _generate(tmp_path, self._ads())

        assert not (tmp_path / STAGING / self.GEO).exists()
        assert not _model(tmp_path, "geographic_stats", "ads").exists()
        assert _notice(summary, "ads")["missing"] == ["geographic_stats"]


class TestTheUserIsTold:
    def _edited_project(self, root: Path) -> None:
        edited = _first_sync(root) + b"# mine\n"
        _sources_file(root).write_bytes(edited)
        _tables(root, "refunds")

    def _assert_message(self, output: str) -> None:
        text = " ".join(output.split())
        assert "dbt/models/staging/sources_shop.yml" in text
        assert "- name: refunds" in text
        named = [line for line in output.splitlines() if "sources_shop.yml" in line]
        assert named and all(line.isascii() for line in named)

    def test_dango_generate_names_the_file_and_the_table(self, tmp_path: Path):
        from dango.cli.commands.transform import generate

        self._edited_project(tmp_path)
        config = type("C", (), {})()
        config.sources = type("S", (), {"get_enabled_sources": lambda self: [_source()]})()
        with (
            patch("dango.cli.utils.require_project_context", return_value=tmp_path),
            patch("dango.config.get_config", return_value=config),
        ):
            result = CliRunner().invoke(generate, [], obj={})

        assert result.exit_code == 0, result.output
        self._assert_message(result.output)

    def test_sync_prints_it_and_records_a_warning(self, tmp_path: Path):
        from dango.ingestion import dlt_runner
        from dango.utils.activity_log import log_activity

        self._edited_project(tmp_path)
        console = Console(record=True, width=60)
        outcome = {"status": "success", "source": "shop", "rows_loaded": 1}
        with (
            patch.object(dlt_runner, "console", console),
            patch.object(dlt_runner.DltPipelineRunner, "run_source", return_value=outcome),
            patch("dango.utils.post_sync.dispatch_post_sync_hooks", return_value=None),
            patch("dango.utils.activity_log.log_activity", wraps=log_activity) as logged,
        ):
            dlt_runner.run_sync(tmp_path, [_source()], skip_dbt=True)

        self._assert_message(console.export_text())
        warnings = [c for c in logged.call_args_list if "sources_shop.yml" in str(c)]
        assert len(warnings) == 1 and "warning" in str(warnings[0])
