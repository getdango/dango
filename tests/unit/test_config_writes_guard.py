"""tests/unit/test_config_writes_guard.py

Every Dango write of a shared configuration file goes through `dango.config.transaction`: the
read it decides from happens inside `config_transaction()`, and the text is written by
`write_config_text()`. This test is a TRIPWIRE, not a proof. It fails when:

- one of the named savers (`save_yaml`, `save_sources_config`, ...) is called with no lock block
  (`with ...config_lock()` / `config_transaction()`) around it in the same function;
- `keep_comment_copy` (the marker every config rewrite carries) is called outside the
  transaction module;
- `write_text(...)`, `open(..., "w")`, or one of the atomic helpers (`write_text_atomic`,
  `write_private_text`, `write_bytes_atomic`) is called on a path whose text names a config file
  (`sources_file`, `secrets_file`, `.env`, ...).

It does NOT catch: a read made BEFORE the lock followed by a save inside it (the stale-read bug
this change fixed), a saver called through an alias or `getattr`, or a lock taken by a caller.
Reviewers must check the read-inside-the-lock rule by hand. Every exception below needs a reason.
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
# the atomic writers: their first argument is the path they replace
ATOMIC_WRITERS = {"write_text_atomic", "write_private_text", "write_bytes_atomic"}
# a raw write whose path text mentions one of these is a config write
CONFIG_PATH_WORDS = (
    "sources_file",
    "schedules_file",
    "project_file",
    "monitors",
    "secrets_file",
    "config_file",
    "env_file",
    "secrets.toml",
    "config.toml",
    "sources.yml",
    "schedules.yml",
    "project.yml",
    '".env"',
)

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
    (
        "config/credentials.py",
        "CredentialManager._create_templates",
    ): "only called inside the transaction of init_dlt_directory, which checks again for each file",
    # files that are not read-modify-written by two commands at once
    (
        "transformation/generator.py",
        "DbtModelGenerator.generate_all_models",
    ): "creates sources_<name>.yml only when it is missing and never overwrites it",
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
    ("governance/pii_overrides.py", "_save_overrides"): "PII overrides file",
}


def _call_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _is_raw_config_write(node: ast.Call) -> bool:
    """A raw or atomic write (`.write_text`, `open(.., "w")`, `write_text_atomic(..)`, ...) on a
    path that names a config file."""
    func = node.func
    target = ""
    if isinstance(func, ast.Attribute) and func.attr == "write_text":
        target = ast.unparse(func.value)
    elif _call_name(node) in ATOMIC_WRITERS and node.args:
        target = ast.unparse(node.args[0])
    elif isinstance(func, ast.Name) and func.id == "open" and node.args:
        modes = [a for a in node.args[1:2] if isinstance(a, ast.Constant)]
        modes += [
            k.value for k in node.keywords if k.arg == "mode" and isinstance(k.value, ast.Constant)
        ]
        if not any(isinstance(m.value, str) and set(m.value) & set("wax") for m in modes):
            return False
        target = ast.unparse(node.args[0])
    return any(word in target for word in CONFIG_PATH_WORDS)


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
            _check(rel, scope, node, bool(in_lock), offenders, used, name)
        elif name in RAW_SAVERS:
            _check(rel, scope, node, bool(in_lock), offenders, used, name)
        elif _is_raw_config_write(node):
            _check(rel, scope, node, bool(in_lock), offenders, used, "raw write")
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


def test_the_guard_notices_a_raw_write_to_a_config_file() -> None:
    """Positive control for the raw-write check (and a plain write it must leave alone)."""
    source = (
        "def bad(root):\n    (root / 'x').write_text('a')\n"
        "def bad2(secrets_file):\n    open(secrets_file, 'w').write('a')\n"
        "def fine(path):\n    path.write_text('a')\n"
        "def read_only(env_file):\n    open(env_file).read()\n"
    )
    offenders: list[str] = []
    _visit(ast.parse(source), "x.py", [], [], offenders, set())
    assert offenders == ["x.py:4 raw write() in bad2"]


def test_the_guard_notices_an_unlocked_atomic_write_to_a_config_file() -> None:
    """Positive control: the atomic helpers are writes too; a locked one and a non-config path pass."""
    source = (
        "def bad(env_file):\n    write_private_text(env_file, 'a')\n"
        "def bad2(self):\n    write_text_atomic(self.sources_file, 'a')\n"
        "def bad3(self):\n    atomic_files.write_bytes_atomic(self.secrets_file, b'a')\n"
        "def good(root, env_file):\n    with config_transaction(root):\n        write_text_atomic(env_file, 'a')\n"
        "def fine(history_file):\n    write_text_atomic(history_file, 'a')\n"
    )
    offenders: list[str] = []
    _visit(ast.parse(source), "x.py", [], [], offenders, set())
    assert offenders == [
        "x.py:2 raw write() in bad",
        "x.py:4 raw write() in bad2",
        "x.py:6 raw write() in bad3",
    ]
