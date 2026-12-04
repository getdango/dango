"""tests/unit/test_generator_late_tables.py

A table that first appears in a later sync is added to an unedited sources file; an edited one is kept.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import duckdb
import pytest
import yaml

from dango.config.models import DataSource, SourceType
from dango.utils.generated_file_hashes import record_current
from tests.factories.late_table_projects import (
    STAGING,
    add_tables,
    assert_withheld,
    declared,
    first_sync,
    generate,
    model_path,
    notice_for,
    sources_file_path,
    stripe_source,
    write,
)

pytestmark = pytest.mark.unit


class TestUnmodifiedFileIsUpdated:
    def test_new_table_is_appended_and_nothing_already_there_changes(self, tmp_path: Path):
        before = first_sync(tmp_path)
        add_tables(tmp_path, "refunds")

        summary = generate(tmp_path)

        after = sources_file_path(tmp_path).read_bytes()
        assert after.startswith(before) and after != before
        assert b"\r" not in after
        assert declared(tmp_path) == ["orders", "refunds"]
        assert model_path(tmp_path, "refunds").exists()
        assert notice_for(summary)["added"] == ["refunds"]
        assert notice_for(summary)["missing"] == []
        entry = yaml.safe_load(after)["sources"][0]["tables"][1]
        assert [c["name"] for c in entry["columns"]] == ["id", "note"]

    def test_the_updated_file_still_counts_as_unmodified(self, tmp_path: Path):
        first_sync(tmp_path)
        add_tables(tmp_path, "refunds")
        generate(tmp_path)
        add_tables(tmp_path, "disputes")

        generate(tmp_path)

        assert declared(tmp_path) == ["orders", "refunds", "disputes"]

    def test_nothing_new_means_no_write_and_no_notice(self, tmp_path: Path):
        before = first_sync(tmp_path)

        summary = generate(tmp_path)

        assert sources_file_path(tmp_path).read_bytes() == before
        assert summary.get("source_notices", []) == []

    def test_a_table_gone_from_the_warehouse_stays_listed(self, tmp_path: Path):
        first_sync(tmp_path)
        conn = duckdb.connect(str(tmp_path / "data" / "warehouse.duckdb"))
        conn.execute("DROP TABLE raw_shop.orders")
        conn.close()
        add_tables(tmp_path, "refunds")

        generate(tmp_path)

        assert declared(tmp_path) == ["orders", "refunds"]

    def test_two_sources_with_the_same_new_table_name(self, tmp_path: Path):
        shops = [stripe_source("shop"), stripe_source("store")]
        for name in ("shop", "store"):
            add_tables(tmp_path, "orders", source=name)
        generate(tmp_path, *shops)
        for name in ("shop", "store"):
            add_tables(tmp_path, "refunds", source=name)

        generate(tmp_path, *shops)

        for name in ("shop", "store"):
            assert declared(tmp_path, name) == ["orders", "refunds"]
            data = yaml.safe_load(sources_file_path(tmp_path, name).read_text(encoding="utf-8"))
            assert data["sources"][0]["schema"] == f"raw_{name}"

    def test_line_endings_converted_to_crlf_are_not_an_edit(self, tmp_path: Path):
        before = first_sync(tmp_path).replace(b"\n", b"\r\n")
        sources_file_path(tmp_path).write_bytes(before)
        add_tables(tmp_path, "refunds")

        generate(tmp_path)

        after = sources_file_path(tmp_path).read_bytes()
        assert after.startswith(before) and after != before
        assert after.count(b"\n") == after.count(b"\r\n")
        assert declared(tmp_path) == ["orders", "refunds"]

        add_tables(tmp_path, "disputes")
        generate(tmp_path)
        assert declared(tmp_path) == ["orders", "refunds", "disputes"]

    def test_a_customized_model_for_the_new_table_gets_its_entry(self, tmp_path: Path):
        first_sync(tmp_path)
        add_tables(tmp_path, "refunds")
        mine = "select * from {{ source('shop', 'refunds') }}\n"
        write(model_path(tmp_path, "refunds"), mine)

        generate(tmp_path)

        assert declared(tmp_path) == ["orders", "refunds"]
        assert model_path(tmp_path, "refunds").read_text(encoding="utf-8") == mine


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
        edited = edit(first_sync(tmp_path))
        sources_file_path(tmp_path).write_bytes(edited)
        add_tables(tmp_path, "refunds")

        summary = generate(tmp_path)

        assert_withheld(tmp_path, summary, edited, "edited")

    @pytest.mark.parametrize("record", ["absent", "only-staging-yml", "corrupt"])
    def test_file_without_a_recorded_hash(self, tmp_path: Path, record: str):
        """A file written by an earlier Dango version has no record for it."""
        before = first_sync(tmp_path)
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
        add_tables(tmp_path, "refunds")

        summary = generate(tmp_path)

        assert_withheld(tmp_path, summary, before, "edited")

    def test_the_model_is_created_once_the_user_lists_the_table(self, tmp_path: Path):
        edited = first_sync(tmp_path) + b"      - name: refunds\n"
        sources_file_path(tmp_path).write_bytes(edited)
        add_tables(tmp_path, "refunds")

        summary = generate(tmp_path)

        assert sources_file_path(tmp_path).read_bytes() == edited
        assert model_path(tmp_path, "refunds").exists()
        assert summary.get("source_notices", []) == []

    @pytest.mark.parametrize(
        "where", ["models/mine.yml", "models/marts/mine.yaml", "seeds/mine.yml"]
    )
    def test_a_table_declared_elsewhere_is_not_declared_twice(self, tmp_path: Path, where: str):
        before = first_sync(tmp_path)
        write(
            tmp_path / "dbt" / where,
            "version: 2\nsources:\n  - name: shop\n    tables:\n      - name: refunds\n",
        )
        add_tables(tmp_path, "refunds")

        summary = generate(tmp_path)

        assert sources_file_path(tmp_path).read_bytes() == before
        assert model_path(tmp_path, "refunds").exists()
        assert summary.get("source_notices", []) == []

    def test_the_same_table_name_under_another_source_does_not_count(self, tmp_path: Path):
        edited = first_sync(tmp_path) + b"# mine\n"
        sources_file_path(tmp_path).write_bytes(edited)
        write(
            tmp_path / "dbt" / "models" / "mine.yml",
            "version: 2\nsources:\n  - name: other\n    tables:\n      - name: refunds\n",
        )
        add_tables(tmp_path, "refunds")

        summary = generate(tmp_path)

        assert_withheld(tmp_path, summary, edited, "edited")

    def test_an_existing_generated_model_is_kept_and_reported(self, tmp_path: Path):
        """A project already broken by an earlier version: say what to add, delete nothing."""
        add_tables(tmp_path, "orders", "refunds")
        generate(tmp_path)
        text = sources_file_path(tmp_path).read_text(encoding="utf-8")
        edited = text.split("      - name: refunds\n")[0]
        if "      - name: orders\n" not in edited:
            pytest.fail("expected orders to be listed before refunds")
        write(sources_file_path(tmp_path), edited)

        summary = generate(tmp_path)

        assert model_path(tmp_path, "refunds").exists()
        assert sources_file_path(tmp_path).read_text(encoding="utf-8") == edited
        assert notice_for(summary)["broken"] == ["refunds"]
        assert notice_for(summary)["missing"] == []

    def test_force_does_not_point_a_customized_model_at_an_unlisted_table(self, tmp_path: Path):
        edited = first_sync(tmp_path) + b"# mine\n"
        sources_file_path(tmp_path).write_bytes(edited)
        add_tables(tmp_path, "refunds")
        write(model_path(tmp_path, "refunds"), "select 1 as mine\n")

        summary = generate(tmp_path, skip_customized=False)

        assert model_path(tmp_path, "refunds").read_text(encoding="utf-8") == "select 1 as mine\n"
        assert notice_for(summary)["missing"] == ["refunds"]

    def test_models_only_leaves_the_file_alone(self, tmp_path: Path):
        before = first_sync(tmp_path)
        add_tables(tmp_path, "refunds")

        summary = generate(tmp_path, generate_schema_yml=False)

        assert_withheld(tmp_path, summary, before, "models_only")

    def test_unreadable_sources_file(self, tmp_path: Path):
        broken = first_sync(tmp_path) + b"  - [unclosed\n"
        sources_file_path(tmp_path).write_bytes(broken)
        add_tables(tmp_path, "refunds")

        summary = generate(tmp_path)

        assert sources_file_path(tmp_path).read_bytes() == broken
        assert not model_path(tmp_path, "refunds").exists()
        assert notice_for(summary)["reason"] == "unreadable"

    def test_a_failed_write_leaves_the_file_whole_and_withholds_the_model(self, tmp_path: Path):
        before = first_sync(tmp_path)
        add_tables(tmp_path, "refunds")

        with patch("os.replace", side_effect=PermissionError("in use")):
            summary = generate(tmp_path)

        assert_withheld(tmp_path, summary, before, "write_failed")
        assert not list((tmp_path / STAGING).glob("*.tmp"))


class TestGuards:
    def test_a_read_only_file_is_not_replaced(self, tmp_path: Path):
        before = first_sync(tmp_path)
        sources_file_path(tmp_path).chmod(0o444)
        add_tables(tmp_path, "refunds")
        try:
            summary = generate(tmp_path)
            assert_withheld(tmp_path, summary, before, "write_failed")
        finally:
            sources_file_path(tmp_path).chmod(0o644)

    def test_an_append_that_would_land_somewhere_else_is_not_written(self, tmp_path: Path):
        """Even a recorded file is only written when the result is it plus the new tables."""
        first_sync(tmp_path)
        other = b"  - name: other\n    tables:\n      - name: x\n"
        before = sources_file_path(tmp_path).read_bytes() + other
        sources_file_path(tmp_path).write_bytes(before)
        record_current(tmp_path, sources_file_path(tmp_path), ignore_line_endings=True)
        add_tables(tmp_path, "refunds")

        summary = generate(tmp_path)

        assert_withheld(tmp_path, summary, before, "write_failed")

    def test_a_save_made_while_updating_is_not_overwritten(self, tmp_path: Path):
        saved = first_sync(tmp_path) + b"# saved just now\n"
        add_tables(tmp_path, "refunds")

        with patch("shutil.copymode", lambda *_: sources_file_path(tmp_path).write_bytes(saved)):
            summary = generate(tmp_path)

        assert_withheld(tmp_path, summary, saved, "write_failed")
        assert not list((tmp_path / STAGING).glob("*.tmp"))

    def test_declarations_under_a_configured_model_path_count(self, tmp_path: Path):
        before = first_sync(tmp_path)
        write(tmp_path / "dbt" / "dbt_project.yml", "name: t\nmodel-paths: [models, extra]\n")
        write(
            tmp_path / "dbt" / "extra" / "s.yml",
            "sources:\n  - name: shop\n    tables:\n      - name: refunds\n",
        )
        add_tables(tmp_path, "refunds")

        summary = generate(tmp_path)

        assert sources_file_path(tmp_path).read_bytes() == before
        assert summary["source_notices"] == []

    def test_a_deleted_file_is_written_again_with_customized_models_tables(self, tmp_path: Path):
        first_sync(tmp_path)
        write(model_path(tmp_path, "orders"), "select * from {{ source('shop', 'orders') }}\n")
        sources_file_path(tmp_path).unlink()
        add_tables(tmp_path, "refunds")

        generate(tmp_path)

        assert declared(tmp_path) == ["orders", "refunds"]

    def test_a_customized_model_of_an_unlisted_table_is_not_reported(self, tmp_path: Path):
        first_sync(tmp_path)
        write(model_path(tmp_path, "orders"), "select 1 as mine\n")
        write(sources_file_path(tmp_path), "version: 2\n")

        summary = generate(tmp_path)

        assert summary["source_notices"] == []


class TestGeoNamesModel:
    GEO = "stg_ads__geo_names.sql"

    def _ads(self) -> DataSource:
        return stripe_source("ads", SourceType.GOOGLE_ADS)

    def _first(self, root: Path) -> None:
        add_tables(root, "campaigns", source="ads")
        generate(root, self._ads())

    def test_table_appearing_later_is_listed_with_the_model(self, tmp_path: Path):
        self._first(tmp_path)
        add_tables(tmp_path, "geographic_stats", source="ads")

        generate(tmp_path, self._ads())

        assert "geographic_stats" in declared(tmp_path, "ads")
        assert (tmp_path / STAGING / self.GEO).exists()

    def test_not_written_while_the_edited_file_does_not_list_the_table(self, tmp_path: Path):
        self._first(tmp_path)
        write(
            sources_file_path(tmp_path, "ads"),
            sources_file_path(tmp_path, "ads").read_text(encoding="utf-8") + "# mine\n",
        )
        add_tables(tmp_path, "geographic_stats", source="ads")

        summary = generate(tmp_path, self._ads())

        assert not (tmp_path / STAGING / self.GEO).exists()
        assert not model_path(tmp_path, "geographic_stats", "ads").exists()
        assert notice_for(summary, "ads")["missing"] == ["geographic_stats"]
