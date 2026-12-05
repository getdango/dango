"""dango/cli/init_guard.py

Which of the user's existing files `dango init` would replace, checked before it writes anything.
"""

import os
from pathlib import Path

PRE_COMMIT_CONFIG = """\
repos:
  - repo: https://github.com/astral-sh/ruff-pre-commit
    rev: v0.11.0
    hooks:
      - id: ruff
        args: [--fix]
      - id: ruff-format
  - repo: local
    hooks:
      - id: dango-validate
        name: dango config validate
        entry: dango config validate
        language: system
        pass_filenames: false
        files: '(\\.dango/|dbt/)'
      - id: no-secrets
        name: check for secrets
        entry: >-
          bash -c 'git diff --cached --name-only |
          grep -qE "\\.dlt/secrets\\.toml|\\.env$|\\.env\\.local|cloud_key|\\.key$"
          && echo "ERROR: Sensitive files staged" && exit 1 || exit 0'
        language: system
        pass_filenames: false
"""

SCHEMA_MACRO = """{#
    Override dbt's default schema naming to use clean schema names

    Default behavior: custom_schema_name="staging" → "main_staging"
    Our behavior: custom_schema_name="staging" → "staging"

    This gives us clean schemas: raw, staging, marts (not main_staging, main_marts)
#}

{% macro generate_schema_name(custom_schema_name, node) -%}
    {%- if custom_schema_name is none -%}
        {{ target.schema }}
    {%- else -%}
        {{ custom_schema_name | trim }}
    {%- endif -%}
{%- endmacro %}
"""

# Written on every run from content that depends on this run (project name and id, answers, a
# blank source list), so whatever is already there would be replaced.
GENERATED_FILES = (
    ".dango/sources.yml",
    ".dango/monitors.yml",
    "docker-compose.yml",
    "dbt/dbt_project.yml",
    "dbt/profiles.yml",
)


def packaged_template(name: str) -> str:
    """Render a packaged template that takes no variables (`Dockerfile.metabase`, ...)."""
    from jinja2 import Environment, PackageLoader, select_autoescape

    env = Environment(
        loader=PackageLoader("dango", "templates"), autoescape=select_autoescape(["html"])
    )
    return env.get_template(name).render()


def _holds(path: Path, content: str) -> bool:
    """True when `path` is a readable file with exactly the bytes init would write."""
    try:
        return path.is_file() and path.read_bytes() == content.encode("utf-8")
    except OSError:
        return False


def files_init_would_replace(project_dir: Path) -> list[str]:
    """Existing paths, relative to `project_dir`, that init would overwrite with other content.

    Files init only creates when missing, or only adds to (`.gitignore`, `.dango/auth.yml`, the
    databases), are not listed. A link counts as existing even when its target does not.
    """
    from dango.utils.driver import DRIVER_JAR_NAME, verify_driver_jar

    fixed = {
        ".pre-commit-config.yaml": PRE_COMMIT_CONFIG,
        "Dockerfile.metabase": packaged_template("Dockerfile.metabase"),
        "entrypoint.sh": packaged_template("entrypoint.sh"),
        "dbt/macros/get_custom_schema.sql": SCHEMA_MACRO,
    }
    found = [rel for rel in GENERATED_FILES if os.path.lexists(project_dir / rel)]
    found += [
        rel
        for rel, content in fixed.items()
        if os.path.lexists(project_dir / rel) and not _holds(project_dir / rel, content)
    ]
    jar = f"metabase-plugins/{DRIVER_JAR_NAME}"
    if os.path.lexists(project_dir / jar) and not verify_driver_jar(project_dir / jar):
        found.append(jar)
    return sorted(found)
