"""tests/unit/test_unknown_key_copy.py

A Dango save of `project.yml` or `sources.yml` that drops settings Dango does not know (the setup
wizard, `source add`/`remove`/`enable`, rename) saves a copy of the file first and names them (A14).
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from dango.config.helpers import load_config, save_config
from dango.config.loader import ConfigLoader
from dango.config.models import DataSource
from dango.ingestion.sources.setup_lifecycle import remove_source, set_source_enabled

pytestmark = pytest.mark.unit


def _local(name: str) -> DataSource:
    return DataSource(
        name=name,
        type="local_files",
        local_files={"directory": f"data/uploads/{name}", "file_pattern": "*.csv"},
    )


@pytest.fixture
def project(tmp_path: Path, sample_config) -> Path:
    sample_config.sources.sources = [_local("orders"), _local("returns")]
    save_config(sample_config, tmp_path)
    return tmp_path


def _edit(root: Path, rel: str, change) -> bytes:
    path = root / rel
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8", newline="\n")
    return path.read_bytes()


def _copies(root: Path, rel: str) -> list[Path]:
    base = root / ".dango" / "backups" / "comments"
    return sorted(p for p in base.glob(f"*/{rel}") if p.is_file())


def _no_copies(root: Path) -> bool:
    return not (root / ".dango" / "backups" / "comments").exists()


def test_unknown_top_level_key_in_sources_yml_is_copied_and_named(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    original = _edit(project, ".dango/sources.yml", lambda d: d.update(owner="data team"))

    assert set_source_enabled(project, "orders", False)

    assert [p.read_bytes() for p in _copies(project, ".dango/sources.yml")] == [original]
    assert "owner" not in yaml.safe_load((project / ".dango/sources.yml").read_text())
    err = " ".join(capsys.readouterr().err.split())
    assert ".dango/sources.yml" in err
    assert "owner" in err


def test_unknown_key_inside_a_source_block_is_copied(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def change(data: dict) -> None:
        data["sources"][1]["local_files"]["archive_after_days"] = 30

    original = _edit(project, ".dango/sources.yml", change)

    assert set_source_enabled(project, "orders", False)

    assert [p.read_bytes() for p in _copies(project, ".dango/sources.yml")] == [original]
    err = " ".join(capsys.readouterr().err.split())
    assert "archive_after_days" in err


def test_unknown_keys_in_project_yml_are_copied_on_a_wizard_save(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def change(data: dict) -> None:
        data["project"]["team_channel"] = "#data"
        data["notes"] = {"owner": "me"}

    original = _edit(project, ".dango/project.yml", change)

    # The source wizard and `dango init --force` save through this
    save_config(load_config(project), project)

    assert [p.read_bytes() for p in _copies(project, ".dango/project.yml")] == [original]
    err = " ".join(capsys.readouterr().err.split())
    assert "team_channel" in err
    assert "notes" in err


def test_save_project_context_keeps_a_copy_of_unknown_keys(project: Path) -> None:
    original = _edit(project, ".dango/project.yml", lambda d: d.update(extra_section=[1, 2]))
    loader = ConfigLoader(project)

    loader.save_project_context(loader.load_project_context())

    assert [p.read_bytes() for p in _copies(project, ".dango/project.yml")] == [original]


def test_removing_a_source_is_not_a_dropped_setting(project: Path) -> None:
    remove_source(project, "returns")

    assert _no_copies(project)


def test_known_settings_only_make_no_copy(project: Path) -> None:
    assert set_source_enabled(project, "orders", False)
    save_config(load_config(project), project)

    assert _no_copies(project)


def test_unknown_key_dango_keeps_makes_no_copy(project: Path) -> None:
    """`save_project_context` keeps `platform` as it was, unknown keys included."""
    _edit(project, ".dango/project.yml", lambda d: d["platform"].update(my_port_note="x"))
    loader = ConfigLoader(project)

    loader.save_project_context(loader.load_project_context())

    assert _no_copies(project)
    assert (
        yaml.safe_load((project / ".dango/project.yml").read_text())["platform"]["my_port_note"]
        == "x"
    )


def test_a_documented_alias_is_not_reported_as_unknown(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Slack's `token_env` / `channels` are aliases Dango reads: kept under the field names."""

    def change(data: dict) -> None:
        data["sources"].append(
            {
                "name": "team_chat",
                "type": "slack",
                "enabled": True,
                "slack": {"token_env": "MY_SLACK_TOKEN", "channels": ["C1"]},
            }
        )

    _edit(project, ".dango/sources.yml", change)

    assert set_source_enabled(project, "orders", False)

    assert _no_copies(project)
    assert "does not use" not in " ".join(capsys.readouterr().err.split())
    saved = yaml.safe_load((project / ".dango/sources.yml").read_text())
    chat = next(s for s in saved["sources"] if s["name"] == "team_chat")["slack"]
    assert chat["access_token_env"] == "MY_SLACK_TOKEN"
    assert chat["selected_channels"] == ["C1"]


def test_an_alias_beside_its_field_name_is_copied_and_named(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """With both spellings in the file Dango keeps the field name's value; the alias's differing
    value is dropped, so the file is copied first and the alias named."""

    def change(data: dict) -> None:
        data["sources"].append(
            {
                "name": "team_chat",
                "type": "slack",
                "enabled": True,
                "slack": {
                    "access_token_env": "KEPT_TOKEN",
                    "token_env": "OTHER_TOKEN",
                    "selected_channels": ["C2"],
                    "channels": ["C1"],
                },
            }
        )

    original = _edit(project, ".dango/sources.yml", change)

    assert set_source_enabled(project, "orders", False)

    assert [p.read_bytes() for p in _copies(project, ".dango/sources.yml")] == [original]
    err = " ".join(capsys.readouterr().err.split())
    assert "sources[team_chat].slack.token_env" in err
    assert "sources[team_chat].slack.channels" in err


def test_an_alias_with_the_same_value_as_its_field_name_is_not_copied(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def change(data: dict) -> None:
        data["sources"].append(
            {
                "name": "team_chat",
                "type": "slack",
                "enabled": True,
                "slack": {"access_token_env": "SAME", "token_env": "SAME"},
            }
        )

    _edit(project, ".dango/sources.yml", change)

    assert set_source_enabled(project, "orders", False)

    assert _no_copies(project)
    assert "does not use" not in " ".join(capsys.readouterr().err.split())
