"""tests/unit/test_csv_date_notices.py

The date warnings that `dango status`, `dango validate` and the MCP `validate_source` show: they
clear after the next clean sync and drop what a declared format already settles.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dango.config.helpers import save_config
from dango.config.models import DataSource
from dango.ingestion.csv_date_notices import recent_date_warnings
from dango.utils.sync_history import save_sync_history_entry

pytestmark = pytest.mark.unit

WARNING = "sales: column 'd' in a.csv has dates that can be read two ways. Set date_format."
DATE_WARNING = (
    "sales: column 'd' in a.csv has dates like NN/NN/NNNN. Set date_format in .dango/sources.yml."
)
TIMESTAMP_WARNING = (
    "sales: column 'at' in a.csv has dates and times like NN/NN/NNNN. "
    "Set timestamp_format in .dango/sources.yml."
)
MORE = "sales: and 4 more date warning(s)"


def _project_with(root: Path, sample_config, **settings: str) -> Path:
    sample_config.sources.sources = [
        DataSource(
            name="sales",
            type="local_files",
            local_files={"directory": "data/uploads/sales", "file_pattern": "*.csv", **settings},
        )
    ]
    save_config(sample_config, root)
    return root


class TestNotices:
    def test_a_summary_line_alone_is_not_a_notice(self, tmp_path: Path, sample_config) -> None:
        _project_with(tmp_path, sample_config, date_format="%d/%m/%Y")
        save_sync_history_entry(
            tmp_path, "sales", {"status": "success", "date_warnings": [DATE_WARNING, MORE]}
        )

        assert recent_date_warnings(tmp_path) == {}

    def test_a_clean_sync_clears_the_notice(self, tmp_path: Path, sample_config) -> None:
        _project_with(tmp_path, sample_config)
        save_sync_history_entry(
            tmp_path, "sales", {"status": "success", "date_warnings": [WARNING]}
        )
        save_sync_history_entry(tmp_path, "sales", {"status": "success", "date_warnings": []})

        assert recent_date_warnings(tmp_path) == {}

    def test_a_sync_that_scanned_no_file_leaves_the_notice(
        self, tmp_path: Path, sample_config
    ) -> None:
        _project_with(tmp_path, sample_config)
        save_sync_history_entry(
            tmp_path, "sales", {"status": "success", "date_warnings": [WARNING]}
        )
        for _ in range(25):
            save_sync_history_entry(tmp_path, "sales", {"status": "success"})

        assert recent_date_warnings(tmp_path) == {"sales": [WARNING]}

    def test_timestamp_warnings_stay_when_only_the_date_format_is_declared(
        self, tmp_path: Path, sample_config
    ) -> None:
        _project_with(tmp_path, sample_config, date_format="%d/%m/%Y")
        save_sync_history_entry(
            tmp_path,
            "sales",
            {"status": "success", "date_warnings": [DATE_WARNING, TIMESTAMP_WARNING]},
        )

        assert recent_date_warnings(tmp_path) == {"sales": [TIMESTAMP_WARNING]}

    def test_date_warnings_stay_when_only_the_timestamp_format_is_declared(
        self, tmp_path: Path, sample_config
    ) -> None:
        _project_with(tmp_path, sample_config, timestamp_format="%d/%m/%Y %H:%M:%S")
        save_sync_history_entry(
            tmp_path,
            "sales",
            {"status": "success", "date_warnings": [DATE_WARNING, TIMESTAMP_WARNING]},
        )

        assert recent_date_warnings(tmp_path) == {"sales": [DATE_WARNING]}

    def test_a_summary_line_is_kept_with_what_is_left(self, tmp_path: Path, sample_config) -> None:
        _project_with(tmp_path, sample_config, date_format="%d/%m/%Y")
        save_sync_history_entry(
            tmp_path,
            "sales",
            {"status": "success", "date_warnings": [DATE_WARNING, TIMESTAMP_WARNING, MORE]},
        )

        shown = recent_date_warnings(tmp_path)["sales"]
        assert shown[0] == TIMESTAMP_WARNING
        assert shown[1] == "sales: and more date warning(s)"  # the 4 can include hidden ones

    def test_the_summary_keeps_its_count_when_nothing_is_hidden(
        self, tmp_path: Path, sample_config
    ) -> None:
        _project_with(tmp_path, sample_config)
        save_sync_history_entry(
            tmp_path, "sales", {"status": "success", "date_warnings": [DATE_WARNING, MORE]}
        )

        assert recent_date_warnings(tmp_path) == {"sales": [DATE_WARNING, MORE]}
