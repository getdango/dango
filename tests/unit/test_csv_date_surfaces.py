"""tests/unit/test_csv_date_surfaces.py

Where the date format setting shows up: the source wizard, the MCP tools, `dango validate` and
`dango status`.
"""

from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import pytest
from rich.console import Console

from dango.cli import source_wizard
from dango.cli.commands import mcp_sources
from dango.cli.validate import ProjectValidator
from dango.config.helpers import load_config, save_config
from dango.config.models import DataSource
from dango.utils.sync_history import save_sync_history_entry

pytestmark = pytest.mark.unit


def recent_date_warnings(root: Path) -> dict[str, list[str]]:
    from dango.ingestion.csv_date_notices import recent_date_warnings as real

    return real(root)


WARNING = "sales: column 'd' in a.csv has dates that can be read two ways. Set date_format."


def _files(root: Path, **files: str) -> Path:
    folder = root / "data" / "uploads" / "sales"
    folder.mkdir(parents=True)
    for name, text in files.items():
        (folder / f"{name}.csv").write_text(text, encoding="utf-8")
    return folder


def _ask(root: Path, answers: list[str], params: dict | None = None):
    """Run the wizard's date check with the given replies; returns (settings, output, prompts)."""
    wizard = source_wizard.SourceWizard(root)
    replies = iter({"order": a} for a in answers)
    asked: list = []

    def prompt(questions, **kwargs):
        asked.extend(questions)
        return next(replies)

    console = Console(width=4000, record=True)
    with (
        patch("dango.cli.source_wizard.inquirer.prompt", side_effect=prompt),
        patch("dango.cli.source_wizard.console", console),
    ):
        settings = wizard._ask_date_formats(
            "local_files",
            params or {"directory": "data/uploads/sales", "file_pattern": "*.csv"},
        )
    return settings, console.export_text(), asked


class TestWizardDateCheck:
    def test_it_asks_when_the_files_have_ambiguous_dates_and_shows_examples(
        self, tmp_path: Path
    ) -> None:
        _files(tmp_path, a="id,d,note\n1,03/04/2026,SECRET-NOTE\n2,05/06/2026,x\n")

        settings, output, asked = _ask(tmp_path, ["keep"])

        assert len(asked) == 1
        assert "'d'" in output and "03/04/2026" in output
        assert "SECRET-NOTE" not in output
        assert settings == {}

    def test_keeping_current_behaviour_is_the_default(self, tmp_path: Path) -> None:
        _files(tmp_path, a="id,d\n1,03/04/2026\n")

        _, _, asked = _ask(tmp_path, ["keep"])

        assert asked[0].default == "keep"
        assert [c.value for c in asked[0].choices] == ["keep", "dmy", "mdy"]

    @pytest.mark.parametrize(
        ("answer", "expected"),
        [("dmy", "%d/%m/%Y"), ("mdy", "%m/%d/%Y")],
    )
    def test_a_choice_becomes_the_date_format(
        self, tmp_path: Path, answer: str, expected: str
    ) -> None:
        _files(tmp_path, a="id,d,shipped\n1,03/04/2026,05/06/2026\n")

        settings, _, asked = _ask(tmp_path, [answer])

        assert settings == {"date_format": expected}
        assert len(asked) == 1  # one question for all the date columns

    def test_two_digit_years_get_a_two_digit_format(self, tmp_path: Path) -> None:
        _files(tmp_path, a="id,d\n1,05/06/26\n")

        settings, output, _ = _ask(tmp_path, ["mdy"])

        assert settings == {"date_format": "%m/%d/%y"}
        assert "two-digit" in output

    def test_other_separators_are_kept(self, tmp_path: Path) -> None:
        _files(tmp_path, a="id,d\n1,03-04-2026\n")

        settings, _, _ = _ask(tmp_path, ["dmy"])

        assert settings == {"date_format": "%d-%m-%Y"}

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("03/04/2026 10:11:12", "%d/%m/%Y %H:%M:%S"),
            ("03/04/2026 10:11", "%d/%m/%Y %H:%M"),
            ("03/04/2026 10:11 PM", "%d/%m/%Y %I:%M %p"),
        ],
    )
    def test_date_time_columns_set_the_timestamp_format(
        self, tmp_path: Path, value: str, expected: str
    ) -> None:
        _files(tmp_path, a=f"id,at\n1,{value}\n")

        settings, _, _ = _ask(tmp_path, ["dmy"])

        assert settings == {"timestamp_format": expected}

    def test_dates_and_times_are_asked_separately(self, tmp_path: Path) -> None:
        _files(tmp_path, a="id,d,at\n1,03/04/2026,03/04/2026 10:11:12\n")

        settings, _, asked = _ask(tmp_path, ["dmy", "mdy"])

        assert len(asked) == 2
        assert settings == {"date_format": "%d/%m/%Y", "timestamp_format": "%m/%d/%Y %H:%M:%S"}

    @pytest.mark.parametrize(
        "text",
        [
            "id,d\n1,2026-06-05\n",  # ISO is not ambiguous
            "id,d\n1,25/06/2026\n2,03/04/2026\n",  # a day above 12 settles it
            "id,d\n1,06/25/2026\n",
            "id,n\n1,hello\n",
            "id,d\n",
        ],
    )
    def test_it_does_not_ask_when_there_is_nothing_ambiguous(
        self, tmp_path: Path, text: str
    ) -> None:
        _files(tmp_path, a=text)

        settings, _, asked = _ask(tmp_path, [])

        assert settings == {} and asked == []

    def test_it_does_not_ask_when_there_are_no_files_or_no_folder(self, tmp_path: Path) -> None:
        assert _ask(tmp_path, [])[0] == {}
        (tmp_path / "data" / "uploads" / "sales").mkdir(parents=True)
        assert _ask(tmp_path, [])[0] == {}

    def test_an_unreadable_file_does_not_stop_the_wizard(self, tmp_path: Path) -> None:
        folder = _files(tmp_path, a="id,d\n1,03/04/2026\n")
        (folder / "bad.csv").write_bytes(b"\xff\xfe\x00\x01 not a csv \xff")

        settings, _, asked = _ask(tmp_path, ["dmy"])

        assert settings == {"date_format": "%d/%m/%Y"} and len(asked) == 1

    def test_a_cancelled_question_keeps_current_behaviour(self, tmp_path: Path) -> None:
        _files(tmp_path, a="id,d\n1,03/04/2026\n")
        wizard = source_wizard.SourceWizard(tmp_path)

        with (
            patch("dango.cli.source_wizard.inquirer.prompt", return_value=None),
            patch("dango.cli.source_wizard.console"),
        ):
            settings = wizard._ask_date_formats(
                "local_files", {"directory": "data/uploads/sales", "file_pattern": "*.csv"}
            )

        assert settings == {}

    def test_a_year_style_that_changes_inside_a_column_offers_no_format(
        self, tmp_path: Path
    ) -> None:
        _files(tmp_path, a="id,d\n1,03/04/2026\n2,05/06/26\n")

        settings, output, asked = _ask(tmp_path, [])

        assert settings == {} and asked == []
        assert "date_format" in output and "more than one" in output

    def test_columns_written_in_different_layouts_offer_no_single_format(
        self, tmp_path: Path
    ) -> None:
        _files(tmp_path, a="id,d,e\n1,03/04/2026,05/06/26\n")

        settings, _, asked = _ask(tmp_path, [])

        assert settings == {} and asked == []

    def test_files_that_write_the_year_differently_offer_no_single_format(
        self, tmp_path: Path
    ) -> None:
        _files(tmp_path, a="id,d\n1,03/04/2026\n", b="id,d\n2,05/06/26\n")

        settings, _, asked = _ask(tmp_path, [])

        assert settings == {} and asked == []

    def test_a_date_column_in_another_layout_stops_the_offer_too(self, tmp_path: Path) -> None:
        # the declared format would govern the second column as well, and fail it
        _files(tmp_path, a="id,d,e\n1,03/04/2026,2026/04/05\n")

        settings, _, asked = _ask(tmp_path, [])

        assert settings == {} and asked == []

    def test_columns_in_one_layout_across_files_still_get_the_offer(self, tmp_path: Path) -> None:
        _files(tmp_path, a="id,d\n1,03/04/2026\n", b="id,d\n2,25/06/2026\n")

        settings, _, asked = _ask(tmp_path, ["dmy"])

        assert settings == {"date_format": "%d/%m/%Y"} and len(asked) == 1

    def test_an_order_that_another_column_rules_out_is_not_offered(self, tmp_path: Path) -> None:
        _files(tmp_path, a="id,d,e\n1,03/04/2026,01/13/2026\n")  # 01/13 can only be month first

        settings, _, asked = _ask(tmp_path, ["mdy"])

        assert [c.value for c in asked[0].choices] == ["keep", "mdy"]
        assert settings == {"date_format": "%m/%d/%Y"}

    def test_no_order_is_offered_when_the_columns_rule_out_both(self, tmp_path: Path) -> None:
        _files(tmp_path, a="id,d,e,f\n1,03/04/2026,13/01/2026,01/13/2026\n")

        settings, output, asked = _ask(tmp_path, [])

        assert settings == {} and asked == []
        assert "date_format" in output and "no single order" in output

    def test_only_a_few_files_are_looked_at(self, tmp_path: Path) -> None:
        folder = _files(tmp_path, **{f"f{i:02}": "id,d\n1,2026-06-05\n" for i in range(30)})
        (folder / "zz.csv").write_text("id,d\n1,03/04/2026\n")

        settings, _, asked = _ask(tmp_path, [])

        assert asked == [] and settings == {}


@pytest.fixture()
def project(tmp_path: Path, sample_config, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    sample_config.sources.sources = []
    save_config(sample_config, root)
    monkeypatch.setattr(mcp_sources, "_get_project_root", lambda: root)
    monkeypatch.setattr(mcp_sources, "_git_warnings", lambda project_root: [])
    return root


class TestMcp:
    def test_the_setup_schema_lists_both_settings_and_tells_the_agent_when_to_use_them(
        self,
    ) -> None:
        schema = mcp_sources.get_source_setup_schema("local_files")

        names = [f["name"] for f in schema["fields"]]
        assert "date_format" in names and "timestamp_format" in names
        assert "date_format" in schema["note"] and "ambiguous" in schema["note"]

    def test_create_source_stores_the_settings(self, project: Path) -> None:
        r = mcp_sources.create_source(
            "local_files",
            "orders",
            config={"date_format": "%m/%d/%Y", "timestamp_format": "%m/%d/%Y %H:%M"},
        )

        assert r["status"] == "created", r
        block = load_config(project).sources.get_source("orders").local_files
        assert (block.date_format, block.timestamp_format) == ("%m/%d/%Y", "%m/%d/%Y %H:%M")
        assert r["source_config"]["local_files"]["date_format"] == "%m/%d/%Y"

    def test_create_source_without_them_stores_neither(self, project: Path) -> None:
        mcp_sources.create_source("local_files", "orders")

        text = (project / ".dango" / "sources.yml").read_text()
        assert "date_format" not in text and "timestamp_format" not in text

    def test_create_source_rejects_a_bad_format_and_names_it(self, project: Path) -> None:
        r = mcp_sources.create_source("local_files", "orders", config={"date_format": "dd/mm"})

        assert "error" in r
        assert any("date_format" in e for e in r["errors"])
        assert load_config(project).sources.get_source("orders") is None

    def test_update_source_sets_clears_and_rejects(self, project: Path) -> None:
        mcp_sources.create_source("local_files", "orders")

        assert mcp_sources.update_source("orders", {"date_format": "%d/%m/%Y"})["status"] == (
            "updated"
        )
        assert load_config(project).sources.get_source("orders").local_files.date_format == (
            "%d/%m/%Y"
        )
        assert mcp_sources.update_source("orders", {"date_format": None})["status"] == "updated"
        assert load_config(project).sources.get_source("orders").local_files.date_format is None
        bad = mcp_sources.update_source("orders", {"timestamp_format": "%d/%m/%Y"})
        assert any("timestamp_format" in e for e in bad["errors"])

    def test_validate_source_reports_the_last_syncs_date_warnings(self, project: Path) -> None:
        mcp_sources.create_source("local_files", "sales")
        save_sync_history_entry(project, "sales", {"status": "success", "date_warnings": [WARNING]})

        r = mcp_sources.validate_source("sales")

        assert r["date_warnings"] == [WARNING]

    def test_validate_source_has_no_date_warnings_once_a_format_is_declared(
        self, project: Path
    ) -> None:
        mcp_sources.create_source("local_files", "sales", config={"date_format": "%d/%m/%Y"})
        save_sync_history_entry(project, "sales", {"status": "success", "date_warnings": [WARNING]})

        assert mcp_sources.validate_source("sales")["date_warnings"] == []


def _project_with(root: Path, sample_config, **settings: str) -> Path:
    sample_config.sources.sources = [
        DataSource(
            name="sales",
            type="local_files",
            local_files={"directory": "data/uploads/sales", "file_pattern": "*.csv", **settings},
        ),
        DataSource(name="off", type="local_files", enabled=False, local_files={"directory": "x"}),
    ]
    save_config(sample_config, root)
    return root


class TestNotices:
    def test_the_latest_warnings_of_a_source_with_no_format_are_returned(
        self, tmp_path: Path, sample_config
    ) -> None:
        _project_with(tmp_path, sample_config)
        save_sync_history_entry(tmp_path, "sales", {"status": "success", "date_warnings": ["old"]})
        save_sync_history_entry(
            tmp_path, "sales", {"status": "success", "date_warnings": [WARNING]}
        )
        save_sync_history_entry(tmp_path, "sales", {"status": "success"})

        assert recent_date_warnings(tmp_path) == {"sales": [WARNING]}

    def test_a_source_with_a_declared_format_has_none(self, tmp_path: Path, sample_config) -> None:
        _project_with(tmp_path, sample_config, date_format="%d/%m/%Y")
        save_sync_history_entry(
            tmp_path, "sales", {"status": "success", "date_warnings": [WARNING]}
        )

        assert recent_date_warnings(tmp_path) == {}

    def test_disabled_sources_and_projects_without_history_have_none(
        self, tmp_path: Path, sample_config
    ) -> None:
        _project_with(tmp_path, sample_config)
        save_sync_history_entry(tmp_path, "off", {"status": "success", "date_warnings": ["x"]})

        assert recent_date_warnings(tmp_path) == {}

    def test_a_project_that_cannot_be_read_has_none(self, tmp_path: Path) -> None:
        assert recent_date_warnings(tmp_path) == {}


class TestValidate:
    def test_a_warning_row_names_the_source_and_how_to_fix_it(
        self, tmp_path: Path, sample_config
    ) -> None:
        _project_with(tmp_path, sample_config)
        save_sync_history_entry(
            tmp_path, "sales", {"status": "success", "date_warnings": [WARNING]}
        )
        validator = ProjectValidator(tmp_path)

        validator._check_file_dates()

        rows = [r for r in validator.results if r.name == "Dates: sales"]
        assert [r.status for r in rows] == ["warn"]
        assert "date_format" in rows[0].message and "a.csv" in rows[0].message

    def test_validate_all_includes_the_row(self, tmp_path: Path, sample_config) -> None:
        _project_with(tmp_path, sample_config)
        save_sync_history_entry(
            tmp_path, "sales", {"status": "success", "date_warnings": [WARNING]}
        )
        validator = ProjectValidator(tmp_path)
        others = [n for n in dir(validator) if n.startswith("_check_") and n != "_check_file_dates"]

        with ExitStack() as stack:
            for name in others:
                stack.enter_context(patch.object(validator, name))
            stack.enter_context(patch("dango.cli.validate.check_script_env", return_value=[]))
            validator.validate_all(display=False, include_connectivity=False)

        assert "Dates: sales" in [r.name for r in validator.results]

    def test_no_row_when_the_format_is_declared(self, tmp_path: Path, sample_config) -> None:
        _project_with(tmp_path, sample_config, date_format="%d/%m/%Y")
        save_sync_history_entry(
            tmp_path, "sales", {"status": "success", "date_warnings": [WARNING]}
        )
        validator = ProjectValidator(tmp_path)

        validator._check_file_dates()

        assert validator.results == []

    def test_a_bad_format_in_sources_yml_is_explained_in_full(
        self, tmp_path: Path, sample_config
    ) -> None:
        _project_with(tmp_path, sample_config)
        path = tmp_path / ".dango" / "sources.yml"
        path.write_text(
            path.read_text().replace("file_pattern: '*.csv'", "date_format: dd/mm/yyyy")
        )
        validator = ProjectValidator(tmp_path)

        validator._check_config_files()

        row = next(r for r in validator.results if r.name == "Config: sources.yml")
        assert row.status == "fail"
        assert "sales" in row.message and "date_format" in row.message
        assert "%d/%m/%Y" in row.message  # says what a good value looks like


class TestStatus:
    def test_status_lists_the_warnings_and_how_to_clear_them(
        self, tmp_path: Path, sample_config
    ) -> None:
        from tests.unit.test_cli_status_metabase_port import TestStatusMetabasePort

        _project_with(tmp_path, sample_config)
        save_sync_history_entry(
            tmp_path, "sales", {"status": "success", "date_warnings": [WARNING]}
        )

        result = TestStatusMetabasePort()._invoke(tmp_path, 3000)

        assert "Dates" in result.output
        assert "a.csv" in result.output and "date_format" in result.output

    def test_status_says_nothing_when_there_are_no_warnings(
        self, tmp_path: Path, sample_config
    ) -> None:
        from tests.unit.test_cli_status_metabase_port import TestStatusMetabasePort

        _project_with(tmp_path, sample_config)

        result = TestStatusMetabasePort()._invoke(tmp_path, 3000)

        assert "date_format" not in result.output
