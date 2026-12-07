"""tests/unit/test_child_stdio_rule.py

Static (AST) rule: a new child process or module entry point cannot skip the standard-stream setup.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
PACKAGE = REPO_ROOT / "dango"

# Linux-server-only code, and vendored connector sources (not started by Dango).
SKIPPED = ("dango/platform/cloud/", "dango/runtime/", "dango/ingestion/dlt_sources/")

LAUNCHERS = {
    "subprocess": {"Popen", "run", "call", "check_call", "check_output", "getoutput"},
    "asyncio": {"create_subprocess_exec", "create_subprocess_shell"},
    "os": {"system", "popen", "execv", "execve", "execvp", "execl", "spawnv", "spawnl"},
}
# Calls that give a Python child an environment with UTF-8 standard streams.
UTF8_ENVS = {"utf8_stdio_env", "_dbt_telemetry_env"}
# A literal program name other than these is not a Python program.
PYTHON_PROGRAMS = {"python", "python3", "dango", "dbt", "pip", "marimo", "uvicorn"}

# Launches whose program is not a literal and that need no UTF-8 environment: why.
EXEMPT_LAUNCHES = {
    "dango/platform/common/metabase_admin_repair.py::_compose": "docker compose",
    "dango/platform/common/metabase_admin_repair.py::_run_reset_cli": "docker compose",
    "dango/platform/compose_exec.py::_local_run": "docker compose",
    "dango/platform/compose_exec.py::_helper_run": "server compose helper",
    "dango/platform/compose_exec.py::render": "server compose helper",
    "dango/platform/local/network.py::_run_text": "system network tools",
    "dango/platform/run_as.py::_sudo_kill": "sudo kill on servers",
    "dango/platform/script_launch.py::start_script": (
        "sets PYTHONIOENCODING itself (tests/unit/test_script_launch_encoding.py)"
    ),
}

# Modules with a ``__main__`` block that need no ``ensure_safe_stdio()`` of their own: why.
EXEMPT_ENTRY_POINTS = {
    "dango/platform/__main__.py": "runs watcher_runner.main, which does it",
    "dango/platform/compose_exec.py": "run by server scripts on Linux",
    "dango/web/app.py": "development shortcut; Dango starts the app through uvicorn",
}


def _modules() -> Iterator[tuple[str, ast.Module]]:
    for path in sorted(PACKAGE.rglob("*.py")):
        name = path.relative_to(REPO_ROOT).as_posix()
        if not name.startswith(SKIPPED):
            yield name, ast.parse(path.read_text(encoding="utf-8"))


def _called_name(node: ast.expr | None) -> str | None:
    if isinstance(node, ast.Call):
        func = node.func
        return func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
    return None


def _program(node: ast.expr | None) -> str | None:
    """The program a launch starts, when the source names it literally."""
    if isinstance(node, ast.BinOp):
        return _program(node.left)
    if isinstance(node, (ast.List, ast.Tuple)) and node.elts:
        node = node.elts[0]
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _launches(tree: ast.Module) -> Iterator[tuple[str, ast.Call]]:
    """Every process launch with the name of the function it is in."""

    def walk(node: ast.AST, function: str) -> Iterator[tuple[str, ast.Call]]:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.attr in LAUNCHERS.get(node.func.value.id, ())
        ):
            yield function, node
        for child in ast.iter_child_nodes(node):
            yield from walk(child, function)

    yield from walk(tree, "<module>")


def _launch_problems(name: str, tree: ast.Module) -> tuple[list[str], set[str]]:
    """Launches in *tree* that break the rule, and the exemptions it uses."""
    problems: list[str] = []
    used: set[str] = set()
    for function, call in _launches(tree):
        program = _program(call.args[0] if call.args else None)
        if program is not None and program not in PYTHON_PROGRAMS:
            continue
        env = next((k.value for k in call.keywords if k.arg == "env"), None)
        if _called_name(env) in UTF8_ENVS:
            continue
        key = f"{name}::{function}"
        if key in EXEMPT_LAUNCHES:
            used.add(key)
            continue
        problems.append(f"{name}:{call.lineno} in {function}()")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname and alias.name in {"subprocess", "asyncio"}:
                    problems.append(f"{name}:{node.lineno} imports {alias.name} under another name")
        if isinstance(node, ast.ImportFrom) and node.module in LAUNCHERS:
            bare = {a.name for a in node.names} & LAUNCHERS[node.module]
            if bare:
                problems.append(f"{name}:{node.lineno} imports {sorted(bare)} by name")
    return problems, used


def _is_entry_point(tree: ast.Module) -> bool:
    return any(isinstance(node, ast.If) and "__name__" in ast.dump(node.test) for node in tree.body)


def _makes_stdio_safe(tree: ast.Module) -> bool:
    return any(_called_name(node) == "ensure_safe_stdio" for node in ast.walk(tree))


def test_every_child_process_launch_sets_utf8_stdio() -> None:
    problems: list[str] = []
    used: set[str] = set()
    for name, tree in _modules():
        found, exempted = _launch_problems(name, tree)
        problems += found
        used |= exempted
    assert not problems, (
        "pass env=utf8_stdio_env(...) from dango.utils.stdio (or add an exemption with its "
        "reason if the program is not Python):\n" + "\n".join(problems)
    )
    assert used == set(EXEMPT_LAUNCHES), "remove exemptions that no longer match a launch"


def test_every_module_entry_point_makes_its_stdio_safe() -> None:
    entry_points = {name: tree for name, tree in _modules() if _is_entry_point(tree)}
    missing = [
        name
        for name, tree in entry_points.items()
        if not _makes_stdio_safe(tree) and name not in EXEMPT_ENTRY_POINTS
    ]
    assert not missing, "call ensure_safe_stdio() in: " + ", ".join(missing)
    assert set(EXEMPT_ENTRY_POINTS) <= set(entry_points)


@pytest.mark.parametrize(
    ("source", "flagged"),
    [
        ("subprocess.run([sys.executable, '-m', 'x'])", True),
        ("subprocess.Popen(cmd, stdout=log)", True),
        ("subprocess.Popen(['dbt', 'run'], env=dict(os.environ))", True),
        ("from subprocess import Popen", True),
        ("import subprocess as sp", True),
        ("subprocess.run([sys.executable, 'x.py'], env=utf8_stdio_env())", False),
        ("subprocess.run(['docker', 'ps'])", False),
        ("subprocess.run(['docker', 'stop'] + ids)", False),
    ],
)
def test_the_launch_rule_detects_what_it_should(source: str, flagged: bool) -> None:
    problems, _ = _launch_problems("dango/x.py", ast.parse(source))
    assert bool(problems) is flagged
