"""tests/unit/test_portability_server_reach.py

Server-package functions that code on a person's computer reaches must not use Unix-only names unguarded.
"""

from __future__ import annotations

import ast
import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]

#: (module, definition) pairs with a known finding that is handled outside this rule.
KNOWN = frozenset({("dango.platform.cloud.ssh", "SSHManager")})


def _load_rule() -> Any:
    spec = importlib.util.spec_from_file_location(
        "portability_rule_for_reach", Path(__file__).with_name("test_portability_static_rule.py")
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve their module through sys.modules
    try:
        spec.loader.exec_module(module)
    finally:
        del sys.modules[spec.name]
    return module


RULE = _load_rule()


def _module_name(path: Path) -> str:
    parts = list(path.relative_to(REPO_ROOT).with_suffix("").parts)
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


class _Module:
    """Top-level definitions of one module and what each imported name in it points to."""

    def __init__(self, name: str, source: str, *, is_package: bool) -> None:
        self.name = name
        tree = ast.parse(source)
        self.defs: dict[str, ast.stmt] = {}
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                self.defs[node.name] = node
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if isinstance(target, ast.Name):
                        self.defs[target.id] = node
        #: local name -> (module, name); name is None when the local name is a module.
        self.imports: dict[str, tuple[str, str | None]] = {}
        self.aliases = {module: module for module in RULE.UNIX_ONLY_ATTRS}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level:
                    parts = name.split(".")
                    package = parts[: len(parts) - node.level + int(is_package)]
                    base = ".".join(package + ([base] if base else []))
                for alias in node.names:
                    self.imports[alias.asname or alias.name] = (base, alias.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname:
                        self.imports[alias.asname] = (alias.name, None)
                        if alias.name in RULE.UNIX_ONLY_ATTRS:
                            self.aliases[alias.asname] = alias.name


def _resolve(modules: dict[str, _Module], module: str, name: str) -> list[tuple[str, str]]:
    """The definition(s) that ``from module import name`` stands for, following re-exports."""
    if f"{module}.{name}" in modules:
        return []  # a submodule: its attributes are followed where they are used
    found = modules.get(module)
    if found is None:
        return []
    if name in found.defs:
        return [(module, name)]
    base, original = found.imports.get(name, ("", None))
    if original is None or (base, original) == (module, name):
        return []
    return _resolve(modules, base, original)


def _references(
    modules: dict[str, _Module], module: _Module, node: ast.AST
) -> set[tuple[str, str]]:
    refs: set[tuple[str, str]] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Name):
            if child.id in module.defs:
                refs.add((module.name, child.id))
            elif child.id in module.imports:
                base, original = module.imports[child.id]
                if original is not None:
                    refs.update(_resolve(modules, base, original))
        elif isinstance(child, ast.Attribute) and isinstance(child.value, ast.Name):
            base, original = module.imports.get(child.value.id, ("", None))
            target = base if original is None else f"{base}.{original}"
            if target in modules:
                refs.update(_resolve(modules, target, child.attr))
    return refs


def find_reached_findings(sources: dict[str, str]) -> set[tuple[str, str, str]]:
    """(module, definition, name) findings in server-package code that local code reaches.

    *sources* maps module name to source for the whole package. Roots are what modules outside
    the server packages import from them; references are followed by name inside the server
    packages. A class is followed as a whole.
    """
    packages = {name.rsplit(".", 1)[0] for name in sources if "." in name}
    modules = {
        name: _Module(name, source, is_package=name in packages) for name, source in sources.items()
    }
    server = tuple(p.rstrip("/").replace("/", ".") for p in RULE.SERVER_ONLY)

    def is_server(name: str) -> bool:
        return name in server or name.startswith(tuple(f"{s}." for s in server))

    inner = {name: module for name, module in modules.items() if is_server(name)}
    pending: list[tuple[str, str]] = []
    for name, module in modules.items():
        if is_server(name):
            continue
        references = _references(inner, module, ast.parse(sources[name]))
        pending.extend(ref for ref in references if ref[0] in inner)  # not its own definitions
        for base, original in module.imports.values():
            if original is not None:
                pending.extend(_resolve(inner, base, original))
    seen: set[tuple[str, str]] = set()
    findings: set[tuple[str, str, str]] = set()
    while pending:
        key = pending.pop()
        if key in seen:
            continue
        seen.add(key)
        module = inner[key[0]]
        node = module.defs[key[1]]
        checker = RULE._Checker(module.aliases)
        checker.block([node], RULE._Ctx())
        findings.update((key[0], key[1], found) for _line, found in checker.found)
        pending.extend(_references(inner, module, node))
    return findings


def _package_sources() -> dict[str, str]:
    return {
        _module_name(path): path.read_text(encoding="utf-8")
        for path in sorted((REPO_ROOT / "dango").rglob("*.py"))
        if "dlt_sources" not in path.parts
    }


def test_local_code_reaches_no_unguarded_unix_only_server_function() -> None:
    found = sorted(
        finding for finding in find_reached_findings(_package_sources()) if finding[:2] not in KNOWN
    )
    assert not found, f"Unix-only use reachable from a command on a person's computer: {found}"


# Positive controls on synthetic packages.

_SERVER = "dango.platform.cloud"
_READER = (
    "import os\n"
    "def _read(p):\n    return os.open(p, os.O_DIRECTORY)\n"
    "def write(p):\n    return _read(p)\n"
    "def other():\n    return 1\n"
)


@pytest.mark.parametrize(
    "local",
    [
        f"from {_SERVER}.mod import write\n",
        f"def f():\n    from {_SERVER}.mod import write\n    write(1)\n",
        f"from {_SERVER} import write\n",
        f"from {_SERVER} import mod\nmod.write(1)\n",
        f"from {_SERVER} import mod as m\nm.write(1)\n",
        f"import {_SERVER}.mod as m\nm.write(1)\n",
    ],
)
def test_reach_follows_calls_from_local_code(local: str) -> None:
    sources = {
        "dango.cli.x": local,
        _SERVER: "from .mod import write\n",
        f"{_SERVER}.mod": _READER,
    }
    assert find_reached_findings(sources) == {(f"{_SERVER}.mod", "_read", "O_DIRECTORY")}


@pytest.mark.parametrize(
    ("local", "server"),
    [
        (f"from {_SERVER}.mod import other\n", _READER),
        (
            f"from {_SERVER}.mod import write\n",
            "import os, sys\n"
            "def write(p):\n"
            "    if sys.platform == 'win32':\n        return None\n"
            "    return os.open(p, os.O_DIRECTORY)\n",
        ),
    ],
)
def test_reach_ignores_unreached_and_guarded_code(local: str, server: str) -> None:
    sources = {"dango.cli.x": local, f"{_SERVER}.mod": server}
    assert find_reached_findings(sources) == set()
