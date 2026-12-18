"""tests/factories/failure_coverage.py

Lists, from the source, every function in the sync / full refresh / restore modules that writes: a
warehouse statement that is not a plain read, a file operation (copy, move, rename, delete) or a dlt
pipeline step. The failure-injection coverage test compares this list with the functions the
scenarios really reached, so a new write site that no case covers fails it.
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

#: The modules whose writes sync, full refresh and restore make (relative to the repository).
MODULES = (
    "dango/ingestion/csv_loader.py",
    "dango/ingestion/file_refresh.py",
    "dango/ingestion/refresh_outcome.py",
    "dango/ingestion/dlt_runner.py",
    "dango/ingestion/pipeline_home.py",
    "dango/ingestion/staging_cleanup.py",
    "dango/cli/commands/local_backup.py",
    "dango/cli/commands/local_backup_files.py",
    "dango/platform/cloud/restore_pipeline_state.py",
    "dango/utils/restore_marker.py",
)

_READS = ("SELECT", "DESCRIBE", "PRAGMA", "SHOW", "WITH", "SET", "LOAD", "USE", "SUMMARIZE")
_SQL_CALLS = {"execute", "executemany", "sql"}
_FILE_CALLS = {
    ("shutil", "rmtree"),
    ("shutil", "copytree"),
    ("shutil", "copy2"),
    ("shutil", "move"),
    ("shutil", "copyfileobj"),
    ("os", "replace"),
    ("os", "rename"),
    ("os", "remove"),
    ("os", "unlink"),
}
_DLT_STEPS = {"extract", "normalize", "load", "drop", "drop_pending_packages"}


def _leading_text(node: ast.expr) -> str | None:
    """The literal start of a SQL string argument (None when it is not written out in place)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        text = ""
        for part in node.values:
            if not (isinstance(part, ast.Constant) and isinstance(part.value, str)):
                break
            text += part.value
        return text or None
    return None


def _is_write(call: ast.Call) -> str | None:
    """What *call* writes, or None."""
    func = call.func
    if not isinstance(func, ast.Attribute):
        return None
    owner = func.value.id if isinstance(func.value, ast.Name) else ""
    if func.attr in _SQL_CALLS and call.args:
        text = _leading_text(call.args[0])
        if text is None:
            return "sql:<built elsewhere>"
        words = text.strip().split()
        if words and not words[0].upper().startswith(_READS):
            return f"sql:{words[0].upper()}"
        return None
    if (owner, func.attr) in _FILE_CALLS:
        return f"file:{func.attr}"
    if func.attr in ("unlink", "rename") or (func.attr == "replace" and len(call.args) == 1):
        if func.attr == "replace" and (
            isinstance(func.value, ast.Constant) or owner == "dataclasses"
        ):
            return None  # str.replace on a literal, or dataclasses.replace
        return f"file:{func.attr}"
    if func.attr in _DLT_STEPS and "pipeline" in ast.unparse(func.value).lower():
        return f"step:{func.attr}"
    if func.attr == "delete_package":  # a dlt package storage deletes one waiting package
        return "step:delete_package"
    return None


def write_sites() -> dict[str, set[str]]:
    """``{"module.function": {what it writes}}`` for every function with a write in ``MODULES``."""
    found: dict[str, set[str]] = {}
    for rel in MODULES:
        path = REPO_ROOT / rel
        module = rel[: -len(".py")].replace("/", ".")
        tree = ast.parse(path.read_text(encoding="utf-8"))

        _visit(tree, None, module, found)
    return found


def _visit(node: ast.AST, function: str | None, module: str, found: dict[str, set[str]]) -> None:
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
            _visit(child, child.name, module, found)
            continue
        if isinstance(child, ast.Call) and function is not None:
            kind = _is_write(child)
            if kind is not None:
                found.setdefault(f"{module}.{function}", set()).add(kind)
        _visit(child, function, module, found)


def reached_site(point_site: str) -> str:
    """The Dango function of a recorded point (a dlt write is credited to the Dango caller)."""
    return point_site.removeprefix("via-dlt:")
