"""tests/unit/test_privacy_dbt_failure_reason.py

A failed dbt model whose DuckDB error quotes a cell value: the stored and sent reason names the model and error kind only.
"""

from __future__ import annotations

import json
import logging
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from rich.console import Console

from dango.config.models import SourceType
from dango.platform.scheduling import jobs
from dango.transformation.build_outcome import UNEXPLAINED_NOTE
from dango.transformation.failure_report import describe_failure, reason_line
from dango.utils.sync_history import save_sync_history_entry

pytestmark = pytest.mark.unit

CANARY = "dbt.cell.canary@example.com"
CAST_ERROR = f"Conversion Error: Could not convert string '{CANARY}' to INT32"
# the layout of real dbt 1.11 output for a failed model (see tests/unit/test_failure_report.py)
MODEL_FAILED = (
    "dbt build failed\n\ndango: failed models, seeds, snapshots or hooks (1): bad_cast\n"
    "Full output:\n"
    "05:23:54  Completed with 1 error, 0 partial successes, and 0 warnings:\n"
    "05:23:54  \n"
    "05:23:54  Failure in model bad_cast (models/marts/bad_cast.sql)\n"
    "05:23:54    Runtime Error in model bad_cast (models/marts/bad_cast.sql)\n"
    f"  {CAST_ERROR} when casting from source column email\n"
    "  \n"
    f"  LINE 3: select cast('{CANARY}' as integer)\n"
    "05:23:54  \n"
    "05:23:54  Done. PASS=4 WARN=0 ERROR=1 SKIP=0 NO-OP=0 TOTAL=5\n"
)


def _unexplained(raw: str) -> str:
    return f"dbt build failed\n\n{UNEXPLAINED_NOTE}\nFull output:\n{raw}"


def test_reason_line_names_the_model_and_kind_without_the_value() -> None:
    line = reason_line(None, MODEL_FAILED)
    assert CANARY not in line
    assert "bad_cast" in line and "Conversion Error" in line


@pytest.mark.parametrize(
    "raw",
    [
        # dbt prints the DuckDB message under a kind header
        f"05:23:57  Encountered an error:\nRuntime Error in model m (m.sql)\n  {CAST_ERROR}\n",
        f"05:23:57  Encountered an error:\nDatabase Error\n  {CAST_ERROR}\n",
        # or as a line of its own
        f"05:23:57  {CAST_ERROR}\n",
        f'05:23:57  Constraint Error: Duplicate key "email: {CANARY}" violates primary key\n',
    ],
    ids=["runtime-header", "database-header", "bare-line", "constraint"],
)
def test_reason_line_of_an_unexplained_failure_keeps_only_the_duckdb_kind(raw: str) -> None:
    line = reason_line(None, _unexplained(raw))
    assert CANARY not in line
    assert "Error" in line


def test_the_terminal_text_still_shows_dbts_message() -> None:
    failure = describe_failure(None, MODEL_FAILED)
    assert CANARY in " ".join(failure.reason)


def _history(root: Path, name: str) -> str:
    return (root / ".dango" / "history" / f"{name}.json").read_text(encoding="utf-8")


def test_run_sync_stores_logs_and_sends_no_value(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from dango.ingestion import dlt_runner
    from dango.utils.post_sync import _send_sync_notification

    caplog.set_level(logging.DEBUG)
    save_sync_history_entry(tmp_path, "people", {"status": "success", "timestamp": "t"})
    ok = {"status": "success", "source": "people", "rows_loaded": 1}
    src = MagicMock()
    src.name = "people"
    src.enabled = True
    src.type = SourceType.HUBSPOT
    printed = StringIO()
    with (
        patch.object(dlt_runner.DltPipelineRunner, "run_source", return_value=ok),
        patch("dango.transformation.run_dbt_models", return_value=(False, MODEL_FAILED)),
        patch("dango.transformation.generator.DbtModelGenerator"),
        patch(
            "dango.platform.common.metabase_lifecycle.stop_metabase_for_writes", return_value=False
        ),
        patch("dango.utils.dbt_lock.DbtLock"),
        patch("dango.utils.post_sync.dispatch_post_sync_hooks", return_value=None),
        patch.object(dlt_runner, "_connect_with_lock_retry"),
        patch.object(dlt_runner, "console", Console(file=printed, width=300)),
    ):
        summary = dlt_runner.run_sync(tmp_path, [src])

    sent: list[Any] = []
    config = MagicMock(webhooks=[MagicMock()])
    with (
        patch("dango.platform.notifications.webhook.load_notification_config", return_value=config),
        patch("dango.platform.notifications.webhook.should_notify", return_value=True),
        patch(
            "dango.utils.post_sync._deliver_to_webhooks",
            side_effect=lambda _hooks, payload: sent.append(payload.model_dump()),
        ),
    ):
        _send_sync_notification(tmp_path, ["people"], summary)

    assert summary["transform_status"] == "failed"
    sinks = {
        "summary": summary["transform_error"],
        "history": _history(tmp_path, "people"),
        "log records": caplog.text,
        "webhook": json.dumps(sent, default=str),
    }
    for sink, text in sinks.items():
        assert CANARY not in text, f"the cell value reached the {sink}"
    assert "bad_cast" in summary["transform_error"]
    assert sent, "no webhook was sent"
    assert CANARY in printed.getvalue()  # the local terminal keeps dbt's message


def test_scheduled_dbt_sends_and_stores_no_value(tmp_path: Path, monkeypatch: Any) -> None:
    out: dict[str, list[Any]] = {"broadcast": [], "notify": [], "record": [], "execution": []}
    monkeypatch.setattr(jobs, "_broadcast", out["broadcast"].append)
    monkeypatch.setattr(jobs, "_notify", lambda _sender, **kw: out["notify"].append(kw))
    monkeypatch.setattr(
        jobs, "_try_finish_record", lambda _r, _s, _id, _fn, **kw: out["record"].append(kw)
    )
    monkeypatch.setattr(jobs, "_log_execution_event", lambda **kw: out["execution"].append(kw))
    with patch("dango.transformation.run_dbt_models", return_value=(False, MODEL_FAILED)):
        jobs.run_scheduled_dbt("nightly", None, project_root=str(tmp_path))
    activity = (tmp_path / ".dango" / "logs" / "activity.jsonl").read_text(encoding="utf-8")
    assert out["notify"] and out["record"] and out["execution"]
    for sink, values in {**out, "activity": [activity]}.items():
        assert CANARY not in json.dumps(values, default=str), f"the cell value reached {sink}"
    assert "bad_cast" in str(out["notify"][0]["error"])


def test_dbt_after_a_file_delete_stores_no_value(tmp_path: Path) -> None:
    import asyncio

    from dango.web.routes import upload

    save_sync_history_entry(tmp_path, "people", {"status": "success", "timestamp": "t"})
    broadcast = AsyncMock()
    with (
        patch.object(upload, "get_project_root", return_value=tmp_path),
        patch("dango.web.helpers.get_project_root", return_value=tmp_path),
        patch("dango.utils.DbtLock"),
        patch("dango.transformation.run_dbt_models", return_value=(False, MODEL_FAILED)),
        patch.object(upload, "get_source_row_count", return_value=0),
        patch.object(upload.ws_manager, "broadcast", broadcast),
    ):
        asyncio.run(upload.run_dbt_after_delete("people"))
    activity = (tmp_path / ".dango" / "logs" / "activity.jsonl").read_text(encoding="utf-8")
    history = _history(tmp_path, "people")
    assert "bad_cast" in history
    for sink, text in {"activity log": activity, "history": history}.items():
        assert CANARY not in text, f"the cell value reached the {sink}"
    assert CANARY not in json.dumps([c.args for c in broadcast.call_args_list], default=str)


CRAFTED = "Jane Doe Error: py.cell.canary"


def test_a_crafted_kind_line_never_reaches_the_reason() -> None:
    """A Python model whose first message line is not a DuckDB kind, then a value shaped like one."""
    output = (
        "dbt build failed\n\ndango: failed models, seeds, snapshots or hooks (1): pym\n"
        "Full output:\n"
        "05:23:54  Completed with 1 error, 0 partial successes, and 0 warnings:\n"
        "05:23:54  \n"
        "05:23:54  Failure in model pym (models/pym.py)\n"
        "05:23:54    Runtime Error in model pym (models/pym.py)\n"
        "  Python model failed: ValueError: bad 'x\n"
        f"  {CRAFTED}'\n"
        "05:23:54  \n"
        "05:23:54  Done. PASS=0 WARN=0 ERROR=1 SKIP=0 NO-OP=0 TOTAL=1\n"
    )
    line = reason_line(None, output)
    assert "pym" in line
    assert "Jane" not in line and "Doe" not in line and "canary" not in line


def test_an_unexplained_crafted_kind_line_keeps_no_words_of_it() -> None:
    line = reason_line(None, _unexplained(f"05:23:57  {CRAFTED}\n"))
    assert "Jane" not in line and "Doe" not in line and "canary" not in line


@pytest.mark.parametrize(
    "raw",
    [
        "05:23:57  Python model failed: ValueError: bad value py.cell.canary\n",
        "05:23:57  Encountered an error:\nRuntime Error in model pym (models/pym.py)\n"
        "  Python model failed: ValueError: bad value py.cell.canary\n",
    ],
    ids=["bare-line", "under-node-header"],
)
def test_an_unexplained_python_model_error_keeps_no_value(raw: str) -> None:
    """dbt stopped before its summary: only dbt's header and a listed kind may be stored."""
    line = reason_line(None, _unexplained(raw))
    assert "canary" not in line and "bad value" not in line and "ValueError" not in line


def test_an_unexplained_node_error_keeps_the_header_and_the_duckdb_kind() -> None:
    raw = f"05:23:57  Encountered an error:\nRuntime Error in model m (m.sql)\n  {CAST_ERROR}\n"
    assert reason_line(None, _unexplained(raw)) == (
        "Runtime Error in model m (m.sql): Conversion Error"
    )


def test_dangos_own_timeout_sentence_is_still_stored() -> None:
    from dango.error_format import format_structured_error

    timeout = format_structured_error(
        what_failed="dbt build timed out after 5 minutes", causes=["a"], suggested_fix="b"
    )
    assert reason_line(None, timeout) == "dbt build timed out after 5 minutes"


HOOK_CANARY = "ZQHOOKCANARY7"


def _explained(note: str, block: str) -> str:
    """run_dbt_models' output for a build whose summary names the failed nodes."""
    return (
        f"dbt build failed\n\ndango: failed models, seeds, snapshots or hooks (1): {note}\n"
        f"Full output:\n14:43:31  Completed with 1 error, 0 partial successes, and 0 warnings:\n"
        f"14:43:31  \n{block}14:43:31  \n14:43:31  Done. PASS=1 WARN=0 ERROR=1 SKIP=0 TOTAL=2\n"
    )


# real dbt 1.11.14 output: a hook macro reads a warehouse value with run_query and raises with it
@pytest.mark.parametrize("hook", ["on-run-start", "on-run-end"])
def test_a_failing_hook_macro_stores_only_its_header(hook: str) -> None:
    header = f"Compilation Error in operation proj-{hook}-0 (./dbt_project.yml)"
    raw = (
        "14:43:24  Encountered an error:\n"
        f"{header}\n"
        f"  hook {HOOK_CANARY}\n"
        "  \n"
        "  > in macro hk (macros/hk.sql)\n"
        f"  > called by operation proj-{hook}-0 (./dbt_project.yml)\n"
    )
    assert reason_line(None, _unexplained(raw)) == header


def test_a_failing_sql_hook_stores_the_operation_and_kind() -> None:
    """Real dbt output for an on-run-start SQL hook that fails on a value: dbt's summary names it."""
    block = (
        "14:43:31  Failure in operation proj-on-run-start-0 (./dbt_project.yml)\n"
        "14:43:31    proj.on-run-start.0 failed, error:\n"
        f" Conversion Error: Could not convert string '{HOOK_CANARY}' to INT32 when casting from "
        "source column v\n"
    )
    line = reason_line(None, _explained("proj-on-run-start-0", block))
    assert HOOK_CANARY not in line
    assert "operation proj-on-run-start-0 (Conversion Error)" in line


def test_text_after_dangos_timeout_sentence_is_not_stored() -> None:
    line = reason_line(
        None, _unexplained(f"05:23:57  dbt build timed out after 5 minutes {CANARY}\n")
    )
    assert CANARY not in line


def test_an_unexplained_database_error_in_a_model_stores_only_its_header() -> None:
    raw = f"05:23:57  Encountered an error:\nDatabase Error in model m (m.sql)\n  bad {CANARY}\n"
    assert reason_line(None, _unexplained(raw)) == "Database Error in model m (m.sql)"


def test_a_value_shaped_like_a_dbt_header_adds_no_node() -> None:
    """Real dbt output: the value has a new line and then `Failure in model ZQLEAK8 more`."""
    block = (
        "14:43:45  Failure in model mv (models/marts/mv.sql)\n"
        "14:43:45    Runtime Error in model mv (models/marts/mv.sql)\n"
        "  Conversion Error: Could not convert string 'x\n"
        "  Failure in model ZQLEAK8 more' to INT32\n"
        "  \n"
        "  LINE 10:       select cast('x' || chr(10) || 'Failure in model ZQLEAK8 more' as...\n"
    )
    line = reason_line(None, _explained("mv", block))
    assert "ZQLEAK8" not in line
    assert "model mv (Conversion Error)" in line
