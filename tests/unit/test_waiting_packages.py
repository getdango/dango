"""tests/unit/test_waiting_packages.py

`waiting_packages`: whether a job file holds a row (files real dlt writes, plus parquet and csv
written by DuckDB), the load plan over several waiting packages, and the refusal text. The sync
cases (both methods) are in test_waiting_packages_guard.py.
"""

from __future__ import annotations

import gzip
from pathlib import Path
from typing import Any

import dlt
import duckdb
import pytest

from dango.ingestion.waiting_packages import LoadPlan, job_has_rows, load_refusal, read_load_plan

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _isolate_dlt_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DLT_DATA_DIR", str(tmp_path / "dlt_data"))


def source(dims: list[int], file_format: str | None = None, kids: bool = False) -> Any:
    hints = {"file_format": file_format} if file_format else {}

    @dlt.resource(name="dims", write_disposition="replace", **hints)
    def _dims() -> Any:
        for i in dims:
            yield {"id": i, "kids": [{"k": i}]} if kids else {"id": i}

    @dlt.resource(name="facts", write_disposition="append")
    def _facts() -> Any:
        yield from ({"id": i} for i in dims)

    @dlt.source(name="jobs")
    def _src() -> Any:
        return [_dims, _facts]

    return _src()


def pipeline(tmp_path: Path) -> Any:
    return dlt.pipeline(
        pipeline_name="jobs",
        destination=dlt.destinations.duckdb(str(tmp_path / "w.duckdb")),
        dataset_name="raw_jobs",
    )


def jobs_of(p: Any, load_id: str) -> dict[str, Any]:
    return {
        job.job_file_info.table_name: job
        for jobs in p.get_load_package_info(load_id).jobs.values()
        for job in jobs
    }


@pytest.mark.parametrize("file_format", [None, "jsonl"], ids=["insert_values", "jsonl"])
def test_normalized_jobs_written_by_dlt(tmp_path: Path, file_format: str | None):
    p = pipeline(tmp_path)
    p.run(source([9], file_format))  # dlt writes an empty job only for a table it knows
    p.extract(source([], file_format))
    p.normalize()
    p.extract(source([1, 2], file_format))
    p.normalize()
    empty, full = sorted(p.list_normalized_load_packages())

    job = jobs_of(p, empty)["dims"]
    assert job_has_rows(job.file_path, job.job_file_info.file_format) is False
    job = jobs_of(p, full)["dims"]
    assert job_has_rows(job.file_path, job.job_file_info.file_format) is True


def test_extracted_jobs_written_by_dlt(tmp_path: Path):
    p = pipeline(tmp_path)
    p.run(source([9]))
    p.extract(source([]))
    (load_id,) = p.list_extracted_load_packages()
    jobs = jobs_of(p, load_id)
    assert jobs["dims"].job_file_info.file_format == "typed-jsonl"
    assert job_has_rows(jobs["dims"].file_path, "typed-jsonl") is False
    p.extract(source([1]))
    load_id = max(p.list_extracted_load_packages())
    assert job_has_rows(jobs_of(p, load_id)["dims"].file_path, "typed-jsonl") is True


@pytest.mark.parametrize("compressed", [False, True])
def test_insert_values_files(tmp_path: Path, compressed: bool):
    header = 'INSERT INTO {}("id","_dlt_id")\nVALUES\n'

    def write(name: str, text: str) -> str:
        path = tmp_path / name
        path.write_bytes(gzip.compress(text.encode()) if compressed else text.encode())
        return str(path)

    assert job_has_rows(write("empty", header), "insert_values") is False
    assert job_has_rows(write("zero", ""), "insert_values") is False
    assert job_has_rows(write("row", header + "(1,E'a');"), "insert_values") is True
    assert job_has_rows(write("bad", "something else\n(1);"), "insert_values") is None


def test_parquet_and_csv_files(tmp_path: Path):
    con = duckdb.connect()
    con.execute(f"COPY (SELECT 1 AS id) TO '{tmp_path / 'one.parquet'}' (FORMAT parquet)")
    con.execute(f"COPY (SELECT 1 AS id LIMIT 0) TO '{tmp_path / 'none.parquet'}' (FORMAT parquet)")
    con.close()
    assert job_has_rows(str(tmp_path / "one.parquet"), "parquet") is True
    assert job_has_rows(str(tmp_path / "none.parquet"), "parquet") is False
    (tmp_path / "none.csv").write_text("\n")
    (tmp_path / "one.csv").write_text("id\n")
    (tmp_path / "r.csv").write_text("id\n1\n")
    assert job_has_rows(str(tmp_path / "none.csv"), "csv") is False
    assert job_has_rows(str(tmp_path / "r.csv"), "csv") is True
    # one line is a header alone, or one row when dlt's `include_header` is off: unknown
    assert job_has_rows(str(tmp_path / "one.csv"), "csv") is None


def test_a_format_or_file_that_cannot_be_read_is_unknown(tmp_path: Path):
    (tmp_path / "x").write_text("anything")
    assert job_has_rows(str(tmp_path / "x"), "model") is None
    assert job_has_rows(str(tmp_path / "missing"), "insert_values") is None
    assert job_has_rows(str(tmp_path / "x"), "parquet") is None


def test_the_last_package_that_writes_a_replace_chain_decides(tmp_path: Path):
    p = pipeline(tmp_path)
    for dims in ([1], [], [2]):
        p.extract(source(dims, kids=True))
        p.normalize()

    plan = read_load_plan(p, None, ["dims", "dims__kids", "facts"])

    assert plan.rewrites_replace and not plan.unreadable
    assert plan.after["dims"] == 1 and plan.after["dims__kids"] == 1
    assert plan.after["facts"] == 1  # append rows load whatever comes before

    p.extract(source([3]).with_resources("facts"))
    p.normalize()
    p.extract(source([]))
    p.normalize()
    plan = read_load_plan(p, None, ["dims", "dims__kids", "facts"])
    assert plan.after["dims"] == 0 and plan.after["dims__kids"] == 0
    assert plan.after["facts"] == 1  # an empty append job takes nothing away
    assert plan.writer["dims__kids"] == "dims"


def test_nothing_waiting_rewrites_nothing(tmp_path: Path):
    plan = read_load_plan(pipeline(tmp_path), None, ["dims"])
    assert plan == LoadPlan()
    assert not plan.needs_guard


def test_a_listing_that_fails_makes_the_plan_unreadable():
    class Broken:
        def list_normalized_load_packages(self) -> Any:
            raise OSError("sharing violation")

    plan = read_load_plan(Broken(), None, ["dims"])
    assert plan.unreadable and plan.needs_guard
    assert load_refusal(plan, "s", {"dims": 0}, set()) is None  # nothing to lose
    message = load_refusal(plan, "s", {"dims": 3}, set())
    assert message is not None
    assert "dango sync s --full-refresh" in message
    assert "--allow-empty-replace" in message

    # this run's own normalize counts still name a selected table it empties
    norm = type("N", (), {"metrics": {}, "row_counts": {"dims": 0, "_dlt_loads": 1}})()
    plan = read_load_plan(Broken(), norm, ["dims"])
    assert plan.unreadable and plan.after == {} and plan.run_counts == {"dims": 0}
    message = load_refusal(plan, "s", {"dims": 3}, {"dims"})
    assert message is not None
    assert message.startswith("Sync would truncate 1 table(s) with existing data:\n  - dims: 3")
    assert "Could not read the data waiting to load" in message


def test_refusal_text_keeps_the_old_text_for_selected_tables():
    plan = LoadPlan(after={"dims": 0, "other": 0, "odd": None}, writer={"other": "others"})
    pre = {"dims": 3, "other": 2, "odd": 1, "facts": 5}

    message = load_refusal(plan, "s", pre, {"dims"})

    assert message is not None
    assert message.startswith("Sync would truncate 1 table(s) with existing data:\n  - dims: 3")
    assert "would empty 1 table(s) this sync does not select:\n  - other: 2 rows" in message
    assert "Sync s with others selected" in message
    assert "Could not read what loading it would leave in odd" in message
    assert "facts" not in message
    assert load_refusal(plan, "s", {"dims": 0, "other": 0, "odd": 0}, {"dims"}) is None
