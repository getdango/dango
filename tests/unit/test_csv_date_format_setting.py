"""tests/unit/test_csv_date_format_setting.py

The ``date_format`` / ``timestamp_format`` source settings: validated, offered by every way of
setting up or editing a source, and absent from existing projects.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from pydantic import ValidationError

from dango.config.helpers import load_config, save_config
from dango.config.loader import ConfigLoader
from dango.config.models import CSVSourceConfig, DataSource, LocalFilesSourceConfig
from dango.ingestion.sources.setup_lifecycle import update_source
from dango.ingestion.sources.setup_service import (
    SourceSetupError,
    create_source,
    get_setup_schema,
    normalize_params,
)
from tests.factories.csv_dates import DateSource

pytestmark = pytest.mark.unit

GOOD_DATES = ["%d/%m/%Y", "%m/%d/%Y", "%Y-%m-%d", "%d.%m.%y", "%d %b %Y", "%B %d, %Y", "%y/%m/%d"]
GOOD_TIMES = [
    "%d/%m/%Y %H:%M:%S",
    "%m/%d/%Y %H:%M",
    "%Y-%m-%dT%H:%M:%S",
    "%d/%m/%y %I:%M %p",
    "%d %b %Y %I:%M:%S %p",
]
BAD_FORMATS = [
    "",
    "   ",
    "dd/mm/yyyy",  # not strptime codes
    "%d/%m",  # no year
    "%m/%Y",  # no day
    "%d/%Y",  # no month
    "%d/%d/%Y",  # day twice
    "%Y/%y/%m/%d",  # year twice
    "%d/%m/%Y %Q",  # unknown code
    "%d/%m/%Y'; DROP TABLE x; --",
    "%d/%m\n/%Y",
    "%" * 5,
    "%d/%m/%Y " + "x" * 80,
]


def _block(**settings: str) -> dict:
    return {"directory": "data/uploads", "file_pattern": "*.csv", **settings}


class TestModel:
    @pytest.mark.parametrize("config_class", [CSVSourceConfig, LocalFilesSourceConfig])
    def test_both_settings_are_optional_and_default_to_none(self, config_class) -> None:
        config = config_class(directory="x")

        assert config.date_format is None
        assert config.timestamp_format is None

    @pytest.mark.parametrize("config_class", [CSVSourceConfig, LocalFilesSourceConfig])
    @pytest.mark.parametrize("fmt", GOOD_DATES)
    def test_date_formats_are_accepted(self, config_class, fmt: str) -> None:
        assert config_class(directory="x", date_format=fmt).date_format == fmt

    @pytest.mark.parametrize("fmt", GOOD_TIMES)
    def test_timestamp_formats_are_accepted(self, fmt: str) -> None:
        assert LocalFilesSourceConfig(directory="x", timestamp_format=fmt).timestamp_format == fmt

    @pytest.mark.parametrize("fmt", BAD_FORMATS)
    def test_bad_date_formats_are_rejected_with_the_setting_named(self, fmt: str) -> None:
        with pytest.raises(ValidationError) as exc:
            LocalFilesSourceConfig(directory="x", date_format=fmt)

        assert "date_format" in str(exc.value)

    @pytest.mark.parametrize("fmt", [*BAD_FORMATS[:-1], "%d/%m/%Y"])
    def test_a_date_format_with_no_time_is_rejected_for_timestamps(self, fmt: str) -> None:
        with pytest.raises(ValidationError) as exc:
            LocalFilesSourceConfig(directory="x", timestamp_format=fmt)

        assert "timestamp_format" in str(exc.value)

    def test_a_date_format_that_has_a_time_is_rejected_for_dates(self) -> None:
        with pytest.raises(ValidationError):
            LocalFilesSourceConfig(directory="x", date_format="%d/%m/%Y %H:%M")

    def test_a_twelve_hour_clock_needs_am_pm(self) -> None:
        with pytest.raises(ValidationError):
            LocalFilesSourceConfig(directory="x", timestamp_format="%d/%m/%Y %I:%M")

    def test_the_setting_survives_a_save_and_load(self, tmp_path: Path, sample_config) -> None:
        source = DataSource(
            name="sales",
            type="local_files",
            local_files={"directory": "data/uploads", "date_format": "%m/%d/%Y"},
        )
        sample_config.sources.sources = [source]
        save_config(sample_config, tmp_path)

        stored = yaml.safe_load((tmp_path / ".dango" / "sources.yml").read_text())
        assert stored["sources"][0]["local_files"]["date_format"] == "%m/%d/%Y"
        assert load_config(tmp_path).sources.sources[0].local_files.date_format == "%m/%d/%Y"


class TestSetupSchema:
    @pytest.mark.parametrize("source_type", ["local_files", "csv"])
    @pytest.mark.parametrize("name", ["date_format", "timestamp_format"])
    def test_the_schema_offers_the_setting_as_optional_text(
        self, source_type: str, name: str
    ) -> None:
        fields = {f["name"]: f for f in get_setup_schema(source_type)["fields"]}

        assert fields[name]["required"] is False
        assert fields[name]["type"] == "string"
        assert "%" in fields[name]["help"] and "ambiguous" in fields[name]["help"].lower()

    def test_normalize_keeps_a_good_value_and_trims_it(self) -> None:
        out, _ = normalize_params("local_files", "s", {"date_format": " %d/%m/%Y "})

        assert out["date_format"] == "%d/%m/%Y"

    def test_normalize_leaves_the_setting_out_when_not_given(self) -> None:
        out, _ = normalize_params("local_files", "s", {})

        assert "date_format" not in out and "timestamp_format" not in out

    @pytest.mark.parametrize("name", ["date_format", "timestamp_format"])
    def test_normalize_rejects_a_bad_value_naming_the_setting(self, name: str) -> None:
        with pytest.raises(SourceSetupError) as exc:
            normalize_params("local_files", "s", {name: "dd/mm/yyyy"})

        assert any(name in e and "dd/mm/yyyy" in e for e in exc.value.errors)

    def test_normalize_rejects_a_time_format_given_as_the_date_format(self) -> None:
        with pytest.raises(SourceSetupError):
            normalize_params("local_files", "s", {"date_format": "%d/%m/%Y %H:%M"})


@pytest.fixture()
def project(tmp_path: Path, sample_config) -> Path:
    sample_config.sources.sources = [
        DataSource(
            name="orders",
            type="local_files",
            local_files={"directory": "data/uploads/orders", "file_pattern": "*.csv"},
        )
    ]
    save_config(sample_config, tmp_path)
    return tmp_path


def _stored(root: Path) -> dict:
    return yaml.safe_load((root / ".dango" / "sources.yml").read_text())["sources"][0]


class TestSetUpAndEdit:
    def test_create_source_stores_the_setting(self, project: Path) -> None:
        create_source(
            project,
            "local_files",
            "sales",
            {"directory": "data/uploads/sales", "date_format": "%d/%m/%Y"},
        )

        stored = yaml.safe_load((project / ".dango" / "sources.yml").read_text())["sources"]
        sales = next(s for s in stored if s["name"] == "sales")
        assert sales["local_files"]["date_format"] == "%d/%m/%Y"

    def test_create_source_with_a_bad_value_writes_nothing(self, project: Path) -> None:
        before = (project / ".dango" / "sources.yml").read_bytes()

        with pytest.raises(SourceSetupError) as exc:
            create_source(project, "local_files", "sales", {"date_format": "%d/%m"})

        assert any("date_format" in e for e in exc.value.errors)
        assert (project / ".dango" / "sources.yml").read_bytes() == before

    def test_update_source_sets_both_settings(self, project: Path) -> None:
        result = update_source(
            project,
            "orders",
            {"date_format": "%m/%d/%Y", "timestamp_format": "%m/%d/%Y %H:%M"},
        )

        assert result.validation_errors == []
        assert _stored(project)["local_files"]["date_format"] == "%m/%d/%Y"
        assert _stored(project)["local_files"]["timestamp_format"] == "%m/%d/%Y %H:%M"
        assert load_config(project).sources.sources[0].local_files.date_format == "%m/%d/%Y"

    def test_update_source_rejects_a_bad_value_and_writes_nothing(self, project: Path) -> None:
        before = (project / ".dango" / "sources.yml").read_bytes()

        with pytest.raises(SourceSetupError) as exc:
            update_source(project, "orders", {"date_format": "dd/mm/yyyy"})

        assert any("date_format" in e for e in exc.value.errors)
        assert (project / ".dango" / "sources.yml").read_bytes() == before

    def test_a_changed_setting_is_used_by_the_next_sync(self, project: Path) -> None:
        update_source(project, "orders", {"date_format": "%m/%d/%Y"})
        block = load_config(project).sources.sources[0].local_files
        source = DateSource(project / "run")
        source.config = LocalFilesSourceConfig(
            directory=source.data, file_pattern="*.csv", date_format=block.date_format
        )
        source.write("a.csv", "1,05/06/2026")
        source.load()

        assert source.values() == {1: date(2026, 5, 6)}

    def test_validate_reports_a_bad_value_typed_into_sources_yml(self, project: Path) -> None:
        path = project / ".dango" / "sources.yml"
        data = yaml.safe_load(path.read_text())
        data["sources"][0]["local_files"]["date_format"] = "dd/mm/yyyy"
        path.write_text(yaml.safe_dump(data))

        ok, errors = ConfigLoader(project).validate_config()

        assert not ok
        assert any("date_format" in e for e in errors)


class TestWizardRegistry:
    def test_the_settings_are_in_the_registry_for_both_file_types(self) -> None:
        from dango.ingestion.sources.registry import SOURCE_REGISTRY

        for key in ("local_files", "csv"):
            params = {p["name"]: p for p in SOURCE_REGISTRY[key]["optional_params"]}
            for name in ("date_format", "timestamp_format"):
                assert params[name]["validator"] == name
                # asked about by the wizard's date check, not as a bare text prompt
                assert params[name]["prompt_in_wizard"] is False

    def test_the_generic_optional_prompts_skip_them(self, tmp_path: Path) -> None:
        from dango.cli.source_wizard import SourceWizard
        from dango.ingestion.sources.registry import get_source_metadata

        wizard = SourceWizard(tmp_path)
        asked: list[str] = []

        def prompt(param, *args, **kwargs):
            asked.append(param["name"])
            return {"directory": "data/uploads/sales", "file_pattern": "*.csv"}.get(param["name"])

        with (
            patch.object(wizard, "_prompt_parameter", side_effect=prompt),
            patch.object(wizard, "_ask_date_formats", return_value={"date_format": "%d/%m/%Y"}),
            patch("dango.cli.source_wizard.console"),
        ):
            params = wizard._collect_parameters(
                "local_files", get_source_metadata("local_files"), "sales"
            )

        assert "notes" in asked
        assert not {"date_format", "timestamp_format"} & set(asked)
        assert params["date_format"] == "%d/%m/%Y"


class TestExistingProjects:
    SOURCES_YML = (
        "sources:\n"
        "  - name: sales\n"
        "    type: local_files\n"
        "    enabled: true\n"
        "    description: from an earlier version\n"
        "    local_files:\n"
        "      directory: data/uploads/sales\n"
        "      file_pattern: '*.csv'\n"
        "      notes: weekly export\n"
    )

    def _project(self, tmp_path: Path, sample_config) -> Path:
        save_config(sample_config, tmp_path)
        (tmp_path / ".dango" / "sources.yml").write_text(self.SOURCES_YML)
        return tmp_path

    def test_a_file_with_no_setting_loads_and_validates(self, tmp_path, sample_config) -> None:
        root = self._project(tmp_path, sample_config)

        assert ConfigLoader(root).validate_config() == (True, [])
        block = load_config(root).sources.sources[0].local_files
        assert block.date_format is None and block.timestamp_format is None

    def test_editing_something_else_adds_no_setting(self, tmp_path, sample_config) -> None:
        root = self._project(tmp_path, sample_config)

        update_source(root, "sales", {"notes": "daily export"})

        block = _stored(root)["local_files"]
        assert "date_format" not in block and "timestamp_format" not in block

    def test_the_existing_project_reads_dates_as_before_and_is_told_about_them(
        self, tmp_path, sample_config
    ) -> None:
        root = self._project(tmp_path, sample_config)
        block = load_config(root).sources.sources[0].local_files
        source = DateSource(root / "run")
        source.config = LocalFilesSourceConfig(directory=source.data, file_pattern="*.csv")
        assert source.config.model_dump(exclude={"directory"}) == block.model_dump(
            exclude={"directory"}
        ) | {"notes": None}
        source.write("a.csv", "1,03/04/2026")
        result = source.load()

        assert source.values() == {1: date(2026, 4, 3)}
        assert result["status"] == "success"
        assert "date_format" in result["date_warnings"][0]
