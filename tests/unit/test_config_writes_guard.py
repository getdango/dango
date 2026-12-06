"""tests/unit/test_config_writes_guard.py

Every Dango write of a shared configuration file goes through `dango.config.transaction`: the
read it decides from happens inside `config_transaction()`, and the text is written by
`write_config_text()`. This test fails when new code saves a config file outside a transaction
without a stated reason, so the lost-update bug cannot come back one writer at a time.

What it checks: calls of the "raw savers" (they write what the caller gives them, so the caller
must hold the lock from its read) must be inside a `with` of the lock, and every
`keep_comment_copy` call (the marker every config rewrite carries) must be in the transaction
module. Anything else needs an entry below, with the reason.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2] / "dango"

LOCKS = {"config_lock", "config_transaction", "_config_lock", "_schedules_lock"}
RAW_SAVERS = {
    "save_yaml",
    "save_sources_config",
    "save_schedules_config",
    "_save_schedules_yaml",
    "save_config",
    "save_monitors_config",
    "save_project_config",
}
MARKER = "keep_comment_copy"

# (file, function) -> why a call there is not inside a lock block
ALLOWED: dict[tuple[str, str], str] = {
    # savers whose callers hold the lock from their read (checked at each call site)
    (
        "config/loader.py",
        "ConfigLoader.save_sources_config",
    ): "the loader's saver; callers hold the lock",
    ("config/loader.py", "ConfigLoader.save_config"): "the loader's saver; callers hold the lock",
    (
        "config/loader.py",
        "ConfigLoader.save_project_context",
    ): "the loader's saver; callers hold the lock",
    ("config/helpers.py", "save_config"): "thin wrapper; callers hold the lock",
    (
        "config/schedules.py",
        "save_schedules_config",
    ): "raw saver of schedules.yml; callers hold the lock",
    (
        "cli/commands/schedule.py",
        "_save_schedules_yaml",
    ): "raw saver of schedules.yml; callers hold the lock",
    (
        "cli/commands/mcp_schedules.py",
        "_save_validated",
    ): "only called inside the tools' `with _config_lock`",
    (
        "ingestion/sources/setup_lifecycle.py",
        "_update_source_locked",
    ): "only called by update_source, inside the lock",
    (
        "oauth/__init__.py",
        "OAuthManager.save_oauth_credentials",
    ): "CredentialManager.save_config takes the lock itself",
    (
        "cli/init.py",
        "ProjectInitializer._write_auth_to_project_yml",
    ): "`dango init` creates the files before anything else runs",
    (
        "config/loader.py",
        "ConfigLoader.save_cloud_config",
    ): "cloud.yml: written by the deploy commands, one at a time",
    ("transformation/model_docs.py", "remove_model_docs"): "dbt model docs",
    (
        "oauth/storage.py",
        "OAuthStorage._save_secrets",
    ): "inside config_transaction; the writer is write_private_text, which tests replace here",
    # files that are not read-modify-written by two commands at once
    (
        "cli/init.py",
        "ProjectInitializer.initialize",
    ): "`dango init` creates the files before anything else runs",
    (
        "cli/init.py",
        "ProjectInitializer._create_monitors_config",
    ): "`dango init` creates the files before anything else runs",
    (
        "cli/init_force.py",
        "save_project_config",
    ): "`dango init --force` replaces the files on purpose",
    # dbt files and PII overrides: not one of the shared configuration files (not in this change)
    ("cli/commands/seed.py", "seed_add"): "dbt_project.yml seed entry",
    ("cli/schema_manager.py", "SchemaManager._write_schema_yml"): "dbt schema file",
    ("transformation/model_docs.py", "_write_yaml"): "dbt model docs",
    ("governance/pii_overrides.py", "_save_overrides"): "PII overrides file",
}


def _call_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _scan() -> tuple[list[str], set[tuple[str, str]]]:
    offenders: list[str] = []
    used: set[tuple[str, str]] = set()
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        _visit(tree, rel, [], [], offenders, used)
    return offenders, used


def _visit(node, rel, scope, in_lock, offenders, used) -> None:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        scope = [*scope, node.name]
        if not isinstance(node, ast.ClassDef):
            in_lock = []  # a lock held by the caller is not visible here
    if isinstance(node, (ast.With, ast.AsyncWith)):
        locked = any(
            isinstance(item.context_expr, ast.Call) and _call_name(item.context_expr) in LOCKS
            for item in node.items
        )
        for child in ast.iter_child_nodes(node):
            _visit(child, rel, scope, in_lock + ([True] if locked else []), offenders, used)
        return
    if isinstance(node, ast.Call):
        name = _call_name(node)
        if name == MARKER and rel != "config/transaction.py" and rel != "config/comment_backup.py":
            _check(rel, scope, node, False, offenders, used, name)
        elif name in RAW_SAVERS:
            _check(rel, scope, node, bool(in_lock), offenders, used, name)
    for child in ast.iter_child_nodes(node):
        _visit(child, rel, scope, in_lock, offenders, used)


def _check(rel, scope, node, locked, offenders, used, name) -> None:
    if locked:
        return
    function = ".".join(scope)
    if (rel, function) in ALLOWED:
        used.add((rel, function))
        return
    offenders.append(f"{rel}:{node.lineno} {name}() in {function or '<module>'}")


def test_every_config_write_is_in_a_transaction_or_has_a_reason() -> None:
    offenders, _ = _scan()
    assert offenders == [], (
        "Config writes outside `with ...config_lock()/config_transaction()`; read the file "
        "inside the transaction and write with write_config_text, or add the function to "
        "ALLOWED with the reason:\n" + "\n".join(offenders)
    )


def test_every_allowed_entry_is_still_needed() -> None:
    _, used = _scan()
    stale = sorted(set(ALLOWED) - used)
    assert stale == [], f"ALLOWED entries no call needs any more: {stale}"


def test_the_guard_notices_an_unlocked_save(tmp_path: Path) -> None:
    """Positive control: the scan reports an unlocked saver and accepts a locked one."""
    source = (
        "def bad(loader, cfg):\n    loader.save_sources_config(cfg)\n"
        "def good(loader, cfg):\n    with loader.config_lock():\n        loader.save_sources_config(cfg)\n"
    )
    offenders: list[str] = []
    _visit(ast.parse(source), "x.py", [], [], offenders, set())
    assert offenders == ["x.py:2 save_sources_config() in bad"]
