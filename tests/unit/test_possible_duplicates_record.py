"""tests/unit/test_possible_duplicates_record.py

The saved possible-duplicates warning: adding to it, saving it again, and its message and queries.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

NAME = "ev"
RECORD = Path(".dango") / "state" / "possible_duplicates" / f"{NAME}.json"


class TestSavedRecord:
    def test_saving_again_adds_and_keeps_what_was_there(self, tmp_path: Path) -> None:
        from dango.utils.possible_duplicates import read_warning, save_warning

        first = save_warning(tmp_path, NAME, "raw_ev", {"log": {"1"}})
        save_warning(tmp_path, NAME, "raw_ev", {"log": {"2"}, "audit": {"2"}})
        saved = read_warning(tmp_path, NAME)

        assert saved is not None
        assert saved["tables"] == {"audit": ["2"], "log": ["1", "2"]}
        assert saved["first_seen"] == first["first_seen"]

    def test_child_tables_keep_their_parent_tables(self, tmp_path: Path) -> None:
        from dango.utils.possible_duplicates import read_warning, save_warning

        save_warning(tmp_path, NAME, "raw_ev", {"log__tags": {"1"}}, {"log__tags": ["log"]})
        save_warning(
            tmp_path,
            NAME,
            "raw_ev",
            {"log": {"2"}, "log__n__w": {"2"}},
            {"log__n__w": ["log__n", "log"]},
        )
        saved = read_warning(tmp_path, NAME)

        assert saved is not None
        assert saved["tables"] == {"log": ["2"], "log__n__w": ["2"], "log__tags": ["1"]}
        assert saved["parents"] == {"log__n__w": ["log__n", "log"], "log__tags": ["log"]}

    def test_message_has_a_query_for_each_kind_of_table(self) -> None:
        from dango.utils.possible_duplicates import warning_text

        text = warning_text(
            {
                "source": NAME,
                "dataset": "raw_ev",
                "tables": {"log": ["1"], "log__n__w": ["1"], "log__tags": ["1"]},
                "parents": {"log__n__w": ["log__n", "log"], "log__tags": ["log"]},
            }
        )
        queries = sorted(line.strip() for line in text.splitlines() if "SELECT" in line)

        prefix = "SELECT _dlt_id, COUNT(*) AS copies FROM "
        end = " GROUP BY _dlt_id HAVING COUNT(*) > 1;"
        assert queries == [
            f'{prefix}"raw_ev"."log" WHERE _dlt_load_id IN (\'1\'){end}',
            f'{prefix}"raw_ev"."log__n__w"{end}',
            f'{prefix}"raw_ev"."log__tags" WHERE _dlt_parent_id IN (SELECT _dlt_id FROM '
            f'"raw_ev"."log" WHERE _dlt_load_id IN (\'1\')){end}',
        ]
        assert "If a query returns no rows, nothing in that table was stored twice." in text
        assert "holds the lists found inside the rows of 'log'" in text

    def test_saving_the_same_again_changes_nothing(self, tmp_path: Path) -> None:
        from dango.utils.possible_duplicates import save_warning

        save_warning(tmp_path, NAME, "raw_ev", {"log": {"1"}})
        before = (tmp_path / RECORD).read_bytes()
        save_warning(tmp_path, NAME, "raw_ev", {"log": {"1"}})

        assert (tmp_path / RECORD).read_bytes() == before


BAD_PARENTS = [{"log__tags": []}, {"log__tags": "log"}, {"log__tags": [1]}, ["log"]]


@pytest.mark.parametrize("parents", BAD_PARENTS)
def test_bad_parent_tables_count_as_a_record_that_cannot_be_read(
    tmp_path: Path, parents: object
) -> None:
    from dango.utils.possible_duplicates import read_warning, warning_text

    path = tmp_path / RECORD
    path.parent.mkdir(parents=True)
    record = {"dataset": "raw_ev", "tables": {"log__tags": ["1"]}, "parents": parents}
    path.write_text(json.dumps(record), encoding="utf-8")
    warning = read_warning(tmp_path, NAME)

    assert warning is not None and warning["tables"] == {}
    assert "cannot be read" in warning_text(warning)


def test_bad_parent_tables_do_not_break_a_sync_or_its_history(tmp_path: Path) -> None:
    from tests.unit.test_possible_duplicates_surfaces import SUCCESS, history, run_source

    path = tmp_path / RECORD
    path.parent.mkdir(parents=True)
    record = {"dataset": "raw_ev", "tables": {"log__tags": ["1"]}, "parents": {"log__tags": []}}
    path.write_text(json.dumps(record), encoding="utf-8")
    result, output = run_source(tmp_path, dict(SUCCESS), full_refresh=False)

    assert result["status"] == "success"
    assert "cannot be read" in output
    assert "cannot be read" in history(tmp_path)[-1]["possible_duplicates"]["message"]
