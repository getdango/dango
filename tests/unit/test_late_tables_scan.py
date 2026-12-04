"""tests/unit/test_late_tables_scan.py

dbt YAML is parsed once per run, a first write skips tables declared elsewhere, and the way back
for a file Dango will not change is spelled out.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml
from rich.console import Console

from dango.transformation.generator import DbtModelGenerator
from tests.factories.late_table_projects import (
    add_tables,
    declared,
    first_sync,
    generate,
    model_path,
    sources_file_path,
    stripe_source,
    write,
)

pytestmark = pytest.mark.unit

NAMES = ("shop", "store", "stall")


def _declaration(*tables: str) -> str:
    entries = "".join(f"      - name: {table}\n" for table in tables)
    return f"version: 2\nsources:\n  - name: shop\n    schema: raw_shop\n    tables:\n{entries}"


def _three_sources(root: Path) -> list[Any]:
    sources = [stripe_source(name) for name in NAMES]
    for name in NAMES:
        add_tables(root, "orders", source=name)
    generate(root, *sources)
    write(root / "dbt" / "dbt_project.yml", "name: t\nmodel-paths: [models]\n")
    write(root / "dbt" / "models" / "marts" / "schema.yml", "version: 2\nmodels: []\n")
    return sources


def _parses_per_file(root: Path, sources: list[Any]) -> dict[str, int]:
    """How often each YAML file under dbt/ was handed to the parser during one run."""
    files = {
        path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
        for path in (root / "dbt").rglob("*.yml")
    }
    assert len(set(files.values())) == len(files)
    real_load, seen = yaml.load, Counter()

    def counting_load(stream: Any, Loader: Any) -> Any:
        if isinstance(stream, str):
            seen[stream] += 1
        return real_load(stream, Loader)

    with patch("yaml.load", counting_load):
        generate(root, *sources)
    return {path: seen[text] for path, text in files.items()}


class TestParsedOncePerRun:
    def test_nothing_new(self, tmp_path: Path):
        sources = _three_sources(tmp_path)

        parses = _parses_per_file(tmp_path, sources)

        assert len(parses) == 8  # 3 sources files, 3 stg files, dbt_project.yml, marts
        assert set(parses.values()) == {1}, parses

    def test_new_tables_in_edited_files(self, tmp_path: Path):
        sources = _three_sources(tmp_path)
        for name in NAMES:
            path = sources_file_path(tmp_path, name)
            path.write_bytes(path.read_bytes() + f"# mine {name}\n".encode())
            add_tables(tmp_path, "refunds", source=name)

        parses = _parses_per_file(tmp_path, sources)

        assert set(parses.values()) == {1}, parses

    @pytest.mark.parametrize("already_synced", [True, False], ids=["appended", "first-write"])
    def test_what_this_run_wrote_counts_later_in_the_same_run(
        self, tmp_path: Path, already_synced: bool
    ):
        """The same source twice: the second pass must see what the first one wrote."""
        if already_synced:
            first_sync(tmp_path)
        add_tables(tmp_path, "refunds" if already_synced else "orders")

        summary = generate(tmp_path, stripe_source(), stripe_source())

        expected = ["orders", "refunds"] if already_synced else ["orders"]
        assert declared(tmp_path) == expected
        assert len(summary["source_notices"]) == (1 if already_synced else 0)

    def test_a_reused_generator_reads_the_files_again(self, tmp_path: Path):
        first_sync(tmp_path)
        generator = DbtModelGenerator(tmp_path)
        generator.generate_all_models([stripe_source()], skip_customized=True)
        write(tmp_path / "dbt" / "models" / "mine.yml", _declaration("refunds"))
        add_tables(tmp_path, "refunds")

        generator.generate_all_models([stripe_source()], skip_customized=True)

        assert declared(tmp_path) == ["orders"]

    def test_the_libyaml_loader_is_used_when_pyyaml_has_it(self, tmp_path: Path):
        first_sync(tmp_path)
        real_load, loaders = yaml.load, set()

        def recording_load(stream: Any, Loader: Any) -> Any:
            loaders.add(Loader)
            return real_load(stream, Loader)

        with patch("yaml.load", recording_load):
            generate(tmp_path)

        assert loaders == {getattr(yaml, "CSafeLoader", yaml.SafeLoader)}

    def test_without_libyaml_tables_are_still_appended(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.delattr(yaml, "CSafeLoader", raising=False)
        first_sync(tmp_path)
        add_tables(tmp_path, "refunds")

        generate(tmp_path)

        assert declared(tmp_path) == ["orders", "refunds"]


class TestFirstWriteSkipsTablesDeclaredElsewhere:
    def test_only_the_other_tables_are_listed(self, tmp_path: Path):
        write(tmp_path / "dbt" / "models" / "mine.yml", _declaration("orders"))
        add_tables(tmp_path, "orders", "refunds")

        generate(tmp_path)

        assert declared(tmp_path) == ["refunds"]
        assert model_path(tmp_path, "orders").exists()
        assert model_path(tmp_path, "refunds").exists()

    def test_no_file_when_everything_is_declared_elsewhere(self, tmp_path: Path):
        write(tmp_path / "dbt" / "models" / "mine.yml", _declaration("orders"))
        add_tables(tmp_path, "orders")

        summary = generate(tmp_path)

        assert not sources_file_path(tmp_path).exists()
        assert model_path(tmp_path, "orders").exists()
        assert summary["source_notices"] == []


def _report(root: Path, **kwargs: Any) -> str:
    from dango.transformation.sources_file import report_source_notices

    console = Console(record=True, width=200)
    report_source_notices(console, root, generate(root, **kwargs)["source_notices"])
    return console.export_text()


def _older_project(root: Path) -> None:
    """A sources file with no recorded hash, then a new table."""
    first_sync(root)
    (root / ".dango" / "state" / "staging_yaml_hashes.json").unlink()
    add_tables(root, "refunds")


class TestMovingAnOldFileAside:
    def test_the_message_offers_it(self, tmp_path: Path):
        _older_project(tmp_path)

        output = _report(tmp_path)

        assert "If you never edited that file" in output
        assert "move it out of the dbt folder" in output
        assert "keep the copy" in output
        assert "Edits in the old copy are not carried over." in output
        assert "delete that model too, or dbt stops." in " ".join(output.split())
        assert output.isascii()

    @pytest.mark.parametrize("reason", ["unreadable", "models_only"])
    def test_it_is_not_offered_where_it_does_not_apply(self, tmp_path: Path, reason: str):
        _older_project(tmp_path)
        kwargs: dict[str, Any] = {}
        if reason == "unreadable":
            path = sources_file_path(tmp_path)
            path.write_bytes(path.read_bytes() + b"  - [unclosed\n")
        else:
            kwargs["generate_schema_yml"] = False

        output = _report(tmp_path, **kwargs)

        assert "move it out" not in output

    def test_following_it_gives_a_file_that_is_kept_up_to_date(self, tmp_path: Path):
        _older_project(tmp_path)
        generate(tmp_path)
        sources_file_path(tmp_path).rename(tmp_path / "sources_shop.yml.kept")

        generate(tmp_path)

        assert declared(tmp_path) == ["orders", "refunds"]
        assert model_path(tmp_path, "refunds").exists()
        add_tables(tmp_path, "disputes")
        generate(tmp_path)
        assert declared(tmp_path) == ["orders", "refunds", "disputes"]
