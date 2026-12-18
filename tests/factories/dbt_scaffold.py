"""tests/factories/dbt_scaffold.py

The two dbt files `run_dbt_models` requires, for tests that fake the dbt subprocess.
"""

from __future__ import annotations

from pathlib import Path


def write_dbt_scaffold(root: Path) -> Path:
    """Create ``dbt/dbt_project.yml`` and ``dbt/profiles.yml`` (placeholders) under *root*."""
    dbt = root / "dbt"
    dbt.mkdir(parents=True, exist_ok=True)
    for name in ("dbt_project.yml", "profiles.yml"):
        (dbt / name).write_text("# test placeholder\n", encoding="utf-8")
    return root
