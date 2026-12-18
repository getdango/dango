"""dango/cli/init.py

Handles creation of new Dango projects.
"""

import os
import re
from pathlib import Path

import click
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel

from dango.config import ConfigLoader, DangoConfig, ProjectContext, SourcesConfig
from dango.config.credentials import ensure_sensitive_artifact_gitignores

from .init_force import (
    finish_force_rollback,
    load_kept_config,
    refuse_existing_project,
    save_copies,
    save_project_config,
)
from .init_guard import (
    PRE_COMMIT_CONFIG,
    SCHEMA_MACRO,
    files_init_would_replace,
    packaged_template,
)
from .init_rollback import InitSnapshot, rollback_to_snapshot, take_snapshot
from .utils import print_error, print_success
from .wizard import ProjectWizard

console = Console()


class ProjectInitializer:
    """Handles Dango project initialization"""

    def __init__(self, project_dir: Path):
        self.project_dir = project_dir.resolve()
        self.loader = ConfigLoader(self.project_dir)
        self._snapshot: InitSnapshot | None = None
        self._existing = False  # reinitializing an existing project (`--force`)
        self._copies: str | None = None  # where that run saved the files it may rewrite
        # Paths of `CREATED_IF_MISSING` this run created: only these are removed by a rollback
        self._created: set[str] = set()

    def initialize(self, skip_wizard: bool = False, force: bool = False):
        """
        Initialize a new Dango project.

        Args:
            skip_wizard: Skip interactive wizard, create blank project
            force: Reinitialize an existing project. Its configuration is kept (see
                `init_force.py`) and the wizard is not run

        Raises:
            SystemExit: If project already exists and not force; if an existing project's
                configuration cannot be read or copies cannot be saved; or if a directory that
                is not a Dango project holds files init would replace (`force` does not override)
        """
        # Track initialization status
        warnings = []

        # Never in the home folder (or `/`, or around dlt's own folder): before any write, --force too
        self._refuse_shared_folder()

        # Check if project already exists
        existing = self._existing = self.loader.is_dango_project()
        if existing and not force:
            refuse_existing_project(self.project_dir)

        # Outside a Dango project nothing of the user's is replaced: stop before any write
        if not existing:
            self._refuse_to_replace_files()

        # Create project directory if it doesn't exist
        if not self.project_dir.exists():
            console.print(f"Creating directory: {self.project_dir}")
            self.project_dir.mkdir(parents=True)

        # Keep an existing project's config, else run wizard or create blank config
        if existing:
            config = load_kept_config(self.loader)
        elif skip_wizard:
            config = self._create_blank_config()
        else:
            wizard = ProjectWizard(self.project_dir)
            config = wizard.run()

        # Copies are saved before the snapshot, so a rollback never removes them
        self._copies = save_copies(self.project_dir) if existing else None

        # Remember what exists so a rollback removes only what this run creates
        self._snapshot = take_snapshot(self.project_dir)

        # Wrap initialization in try/catch for atomic rollback on critical errors
        try:
            # Create project structure
            self._create_directory_structure()

            # Save configuration
            save_project_config(self.loader, config, existing=existing)

            # Create monitors config
            self._create_monitors_config(force=force)

            # Create default .gitignore
            self._create_gitignore()

            # Create pre-commit config
            self._create_pre_commit_config()

            # Create README
            self._create_readme(config)

            # Create CLAUDE.md — LLM entry point for the project
            self._create_claude_md(config)

            # Create COMPATIBILITY.md and SCALABILITY.md
            self._create_compatibility_md()
            self._create_scalability_md()

            # Create docker-compose.yml
            self._create_docker_compose(config)

            # Setup Metabase (Dockerfile + DuckDB driver)
            # NON-CRITICAL: Can retry on 'dango start'
            metabase_success = self._setup_metabase()
            if not metabase_success:
                warnings.append(
                    "DuckDB driver download failed (will retry automatically on 'dango start')"
                )

            # Create dbt project files
            self._create_dbt_project(config)

            # Generate dbt docs (even for empty project)
            # CRITICAL: Required for platform to work correctly
            docs_success = self._generate_dbt_docs()
            if not docs_success:
                # dbt docs is critical - rollback initialization
                print_error("✗ dbt docs generation is required for Dango to work correctly")
                console.print("[red]  Rolling back initialization...[/red]")
                self._rollback_initialization()
                console.print("\n[red]❌ Initialization failed[/red]")
                console.print("\n[yellow]To fix:[/yellow]")
                console.print("  1. Install dbt-duckdb: pip install dbt-duckdb")
                console.print("  2. Verify dbt works: dbt --version")
                console.print(f"  3. Retry: dango init{' --force' if existing else ''}")
                raise SystemExit(1)

            # Setup authentication (admin user + auth.yml)
            # NON-CRITICAL: Can set up later via 'dango auth enable'
            auth_success = self._setup_auth(skip_wizard=skip_wizard, force=force)
            if not auth_success:
                warnings.append("Auth setup skipped (run 'dango auth enable' to set up later)")

        except (KeyboardInterrupt, click.Abort):
            # User cancelled (Ctrl+C or EOF at an admin prompt; click raises Abort) - rollback
            console.print("\n\n[red]✗ Initialization cancelled by user[/red]")
            console.print("[red]  Rolling back...[/red]")
            self._rollback_initialization()
            raise SystemExit(1) from None

        except Exception as e:
            # Unexpected error - rollback
            console.print(
                f"\n\n[red]✗ Unexpected error during initialization: {escape(str(e))}[/red]"
            )
            console.print("[red]  Rolling back...[/red]")
            self._rollback_initialization()
            raise

        # Install pre-push hook if .git exists (non-critical)
        try:
            self._create_pre_push_hook()
        except Exception as exc:
            # Never fail init over a convenience hook, but say it is missing
            hook_path = self.project_dir / ".git" / "hooks" / "pre-push"
            console.print(
                "[yellow]Could not install the pre-push secret-scanning hook: "
                f"{escape(str(exc))}. The hook file would be {escape(str(hook_path))}.[/yellow]"
            )

        # Print success message
        self._print_success_message(warnings=warnings, auth_success=auth_success)
        if self._copies:
            console.print(
                f"Copies of the previous files: {self._copies}", markup=False, soft_wrap=True
            )

        # First-run anonymous telemetry consent (install ping now, plus a
        # periodic heartbeat while the project exists — one consent answer
        # gates both, see telemetry.py's ping()/heartbeat()). Skipped for
        # --skip-wizard blank-project creation, non-interactive sessions,
        # CI environments, and any prior opt-out or stored answer.
        if not skip_wizard:
            self._prompt_telemetry_consent(config)

    def _refuse_shared_folder(self) -> None:
        """Exit when the folder would make the project's ``.dlt/pipelines`` one others use.

        A project in the home folder gets dlt's machine-wide ``~/.dlt/pipelines``, which other dlt
        pipelines and 1.0.14 projects use (`shared_dlt_folder.unsafe_project_folder()`).
        """
        from dango.ingestion.shared_dlt_folder import MOVE_PROJECT_TEXT, unsafe_project_folder

        reason = unsafe_project_folder(self.project_dir)
        if reason is None:
            return
        print_error(
            f"'dango init' does not make a project in {escape(str(self.project_dir))}: "
            f"{escape(reason)}. The project's .dlt/pipelines would then be a folder that other dlt "
            "pipelines and Dango projects on this computer use too, and removing a source or "
            "cleaning the warehouse could delete their saved state."
        )
        console.print(
            "Nothing was changed. Create a folder of its own for the project and run "
            "'dango init' there, for example: dango init my-dango",
            markup=False,
            highlight=False,
            soft_wrap=True,
        )
        if self.loader.is_dango_project():  # made there by an earlier version: how to move it
            console.print(MOVE_PROJECT_TEXT, markup=False, highlight=False, soft_wrap=True)
        raise SystemExit(1)

    def _refuse_to_replace_files(self) -> None:
        """Exit with the list of existing files init would replace, if there are any."""
        existing = files_init_would_replace(self.project_dir)
        if not existing:
            return
        print_error(
            f"'dango init' would replace files that already exist in "
            f"{escape(str(self.project_dir))}:"
        )
        for rel in existing:
            console.print(f"  - {rel}", markup=False, highlight=False, soft_wrap=True)
        console.print(
            "Nothing was changed. Move or rename these files, or run 'dango init' "
            "in a new, empty folder."
        )
        raise SystemExit(1)

    def _create_blank_config(self) -> DangoConfig:
        """Create blank configuration"""
        project_name = self.project_dir.name.replace("-", " ").replace("_", " ").title()

        project = ProjectContext(
            name=project_name,
            dango_version=self._get_dango_version(),
            created_by="Unknown",
            purpose="Data analytics project",
        )

        sources = SourcesConfig()

        return DangoConfig(project=project, sources=sources)

    def _create_monitors_config(self, *, force: bool = False) -> None:
        """Create ``.dango/monitors.yml`` with default monitors, never over an existing one.

        Fresh init creates an empty config.  ``--force`` re-init of a project without
        ``monitors.yml`` generates templates for the source types in ``sources.yml``.
        """
        if os.path.lexists(self.project_dir / ".dango" / "monitors.yml"):
            return
        try:
            from dango.analysis.config import save_monitors_config
            from dango.analysis.models import MonitorsConfig
            from dango.analysis.templates import generate_metrics_for_source

            all_monitors = []  # type: ignore[var-annotated]
            if force:
                existing_config = self.loader.load_config()
                if existing_config.sources and existing_config.sources.sources:
                    for src in existing_config.sources.sources:
                        all_monitors.extend(generate_metrics_for_source(src.type, src.name))

            monitors_config = MonitorsConfig(enabled=True, monitors=all_monitors)
            save_monitors_config(self.project_dir, monitors_config)
        except Exception:
            pass  # Non-critical — never block init

    def _create_directory_structure(self):
        """Create Dango project directory structure"""
        directories = [
            ".dango",
            "data",
            "data/uploads",  # Default CSV upload location
            "data/warehouse",
            "custom_sources",  # Custom dlt sources (dlt_native)
            "dbt",
            "dbt/models",
            "dbt/models/staging",
            "dbt/models/intermediate",
            "dbt/models/marts",
            "dbt/analyses",
            "dbt/tests",
            "dbt/macros",
            "dbt/seeds",
        ]

        for dir_path in directories:
            full_path = self.project_dir / dir_path
            full_path.mkdir(parents=True, exist_ok=True)

        # Create DuckDB database with schemas
        import duckdb

        duckdb_path = self.project_dir / "data" / "warehouse.duckdb"

        # Always ensure schemas exist (CREATE IF NOT EXISTS is idempotent)
        conn = duckdb.connect(str(duckdb_path))
        conn.execute("CREATE SCHEMA IF NOT EXISTS raw")
        conn.execute("CREATE SCHEMA IF NOT EXISTS staging")
        conn.execute("CREATE SCHEMA IF NOT EXISTS intermediate")
        conn.execute("CREATE SCHEMA IF NOT EXISTS marts")
        conn.close()
        console.print(
            "[green]✓[/green] Created DuckDB database with schemas (raw, staging, intermediate, marts)"
        )

        # Create marts README with guidance
        self._create_marts_readme()

        # Create custom_sources __init__.py and README with guidance
        self._create_custom_sources_init()
        self._create_custom_sources_readme()

        # Made here (empty) when missing, so a rollback knows this run created it: the .dlt setup
        # below and `_create_gitignore` add their rules to it
        self._create_new(self.project_dir / ".gitignore", "")

        # Initialize .dlt/ directory for dlt-native credential storage
        from dango.config.credentials import init_dlt_directory

        init_dlt_directory(self.project_dir)

        print_success("Created project structure")

    def _create_new(self, path: Path, content: str) -> bool:
        """Write *content* to *path* only if nothing is there; True when this run created it.

        An exclusive create: a file (or a link, even a dangling one) another program saved
        meanwhile is never overwritten, and only a file this run created is recorded for the
        rollback (`init_rollback.CREATED_IF_MISSING`).

        The `lexists` check comes first because Windows has no O_NOFOLLOW: there an exclusive
        create follows a link to a missing file and creates that file. On POSIX the exclusive
        create alone already refuses any link.
        """
        if os.path.lexists(path):
            return False
        try:
            handle = open(path, "x", encoding="utf-8", newline="\n")
        except FileExistsError:
            return False
        with handle:
            self._created.add(path.relative_to(self.project_dir).as_posix())
            handle.write(content)
        return True

    def _create_gitignore(self):
        """Create .gitignore file"""
        gitignore_content = """# Dango
.dango/state/
.dango/logs/
.dango/auth.db
.dango/metabase.yml
.dango/backups/
dango-backup-*
.dango/metabase.yml*
.dango/credentials
.dlt/.encryption_key
.env*.backup
.env*.tmp
.dlt/*.tmp
.dango/dev/
.dango/snapshots/
.dango/*.pid
.dango/*.log
.dango/auth.yml
.dango/dbt_model_status.json
.dango/history/
.dango/metabase_telemetry_state
data/
metabase-data/
metabase-plugins/
metabase.db/
dashboards/
*.db
*.db-shm
*.db-wal
*.duckdb
*.duckdb.wal

# dlt
.dlt/secrets.toml
.dlt/*.db
dbt/.user.yml

# dbt
dbt/target/
dbt/dbt_packages/
dbt/logs/
dbt/profiles.yml

# Auto-generated
.dango/monitors.yml
requirements.txt
COMPATIBILITY.md
SCALABILITY.md
.github/

# Python
__pycache__/
*.py[cod]
*$py.class
*.so
.Python
venv/
ENV/
.venv

# IDEs
.vscode/
.idea/
*.swp
*.swo

# OS
.DS_Store
Thumbs.db

# Secrets
.env
.env.local
secrets/
*.key
"""

        gitignore_path = self.project_dir / ".gitignore"

        # Create it, or merge into the one that exists (also one saved since the check)
        if self._create_new(gitignore_path, gitignore_content):
            print_success("Created .gitignore")
        else:
            try:
                with open(gitignore_path, encoding="utf-8") as f:
                    existing = f.read()
            except FileNotFoundError:  # a link to a missing file: not written through
                console.print(
                    "[yellow]⚠[/yellow] .gitignore is a link to a missing file, so Dango's rules "
                    "were not added to it"
                )
                return

            if "# Dango" not in existing:
                with open(gitignore_path, "a", encoding="utf-8", newline="\n") as f:
                    f.write("\n" + gitignore_content)
                print_success("Updated .gitignore")
            else:
                ensure_sensitive_artifact_gitignores(self.project_dir)

    def _create_pre_push_hook(self):
        """Create git pre-push hook with checklist reminder.

        Only creates the hook if .git/ exists and the hook file doesn't
        already exist (never overwrites user hooks).
        """
        git_dir = self.project_dir / ".git"
        if not git_dir.is_dir():
            return

        hooks_dir = git_dir / "hooks"
        hooks_dir.mkdir(exist_ok=True)

        hook_path = hooks_dir / "pre-push"
        import os
        import sys

        if sys.platform == "win32":
            hook_content = """\
#!/usr/bin/env python3
print()
print("  Warning: Dango pre-push checklist:")
print("    - Run 'dango validate' to check config and models")
print("    - Run 'dango dev' to verify model changes against data")
print("    - Ensure no credentials are committed (.dlt/secrets.toml, .env)")
print()
"""
        else:
            hook_content = """\
#!/bin/bash
echo ""
echo "  ⚠ Dango pre-push checklist:"
echo "    • Run 'dango validate' to check config and models"
echo "    • Run 'dango dev' to verify model changes against data"
echo "    • Ensure no credentials are committed (.dlt/secrets.toml, .env)"
echo ""
"""

        try:
            fd = os.open(str(hook_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o755)
        except FileExistsError:
            return
        try:
            os.write(fd, hook_content.encode())
        finally:
            os.close(fd)

        console.print("[green]✓[/green] Created .git/hooks/pre-push checklist")

    def _create_pre_commit_config(self):
        """Create .pre-commit-config.yaml with ruff and dango validation hooks."""
        config_path = self.project_dir / ".pre-commit-config.yaml"
        with open(config_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(PRE_COMMIT_CONFIG)

        print_success("Created .pre-commit-config.yaml")

    def _create_ci_workflow(self):
        """Create GitHub Actions CI workflow for PR validation."""
        workflow_content = """\
name: Dango Validate
on:
  pull_request:
    branches: [main]
jobs:
  validate:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: '3.11'
      - run: pip install getdango
      - run: dango config validate
      - run: cd dbt && dbt parse --profiles-dir .
      - name: Check for secrets
        run: |
          # Fail if sensitive files are tracked
          if git ls-files | grep -qE '\\.dlt/secrets\\.toml|\\.env$|\\.env\\.local|cloud_key|\\.key$'; then
            echo "ERROR: Sensitive files detected in repository"
            git ls-files | grep -E '\\.dlt/secrets\\.toml|\\.env$|\\.env\\.local|cloud_key|\\.key$'
            exit 1
          fi
"""
        workflow_dir = self.project_dir / ".github" / "workflows"
        workflow_dir.mkdir(parents=True, exist_ok=True)

        workflow_path = workflow_dir / "dango-validate.yml"
        with open(workflow_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(workflow_content)

        print_success("Created .github/workflows/dango-validate.yml")

    def _create_readme(self, config: DangoConfig):
        """Create README.md"""
        readme_content = f"""# {config.project.name}

**Dango Data Project**

## Purpose

{config.project.purpose}

## Stakeholders

"""

        if config.project.stakeholders:
            for stakeholder in config.project.stakeholders:
                readme_content += (
                    f"- **{stakeholder.name}** - {stakeholder.role} ({stakeholder.contact})\n"
                )
        else:
            readme_content += "*(No stakeholders defined)*\n"

        readme_content += f"""
## Data Freshness SLA

{config.project.sla or "*(Not defined)*"}

## Getting Started

{
            config.project.getting_started
            or '''
1. Add data sources: `dango source add`
2. Sync data: `dango sync`
3. Start platform: `dango start`
4. Open dashboards: http://localhost:8800
'''
        }

## Project Structure

```
.
├── .dango/              # Dango configuration
│   ├── project.yml      # Project metadata
│   └── sources.yml      # Data source definitions
├── data/
│   ├── uploads/         # CSV upload directory
│   └── warehouse/       # DuckDB database
├── dbt/                 # dbt transformations
│   └── models/
│       ├── staging/     # Clean, deduplicated data
│       ├── intermediate/# Reusable business logic
│       └── marts/       # Final business metrics
└── README.md           # This file
```

## 📊 Using Your Data in Metabase

### Which Tables Should I Use?

When creating dashboards and reports in Metabase, use tables in this priority order:

1. **staging.*** ✅ **Start here!**
   - Clean, ready-to-use data for dashboards
   - Best for most analysis and visualizations
   - Automatically generated from your data sources

2. **marts.*** ✅ **Pre-built metrics**
   - Business-ready aggregates and facts
   - Optimized for dashboard performance
   - Custom models you create for specific questions

3. **raw.*** ⚠️ **Avoid (engineers only)**
   - Untouched source data
   - Use only for debugging or advanced analysis

### Understanding the Data Layers

| Layer   | Purpose                      | Who Uses It        |
|---------|------------------------------|--------------------|
| raw     | Untouched source data        | Engineers only     |
| staging | Clean, analysis-ready data   | Everyone (start here!) |
| marts   | Business metrics & aggregates| Everyone           |

💡 **Tip:** In Metabase, look for the helpful icons (✅ ⚠️ 📈) in table descriptions to guide you!

## Documentation

- **Project details**: `.dango/project.yml`
- **Data sources**: `.dango/sources.yml`
- **dbt documentation**: Run `dango start` and visit http://localhost:8800/docs

## Limitations

{config.project.limitations or "*(None documented)*"}

---

*Generated with Dango {self._get_dango_version()}*
"""

        readme_path = self.project_dir / "README.md"

        # Only create if doesn't exist
        if self._create_new(readme_path, readme_content):
            print_success("Created README.md")

    def _create_claude_md(self, config: DangoConfig) -> None:
        """Create CLAUDE.md — LLM entry point for the project."""
        claude_path = self.project_dir / "CLAUDE.md"
        if claude_path.exists():
            return  # Never overwrite user-edited CLAUDE.md

        content = f"""# {config.project.name} — Dango Project

## Purpose

{config.project.purpose or "*(Not defined — edit .dango/project.yml)*"}

## How to navigate this project

**Start here:**
1. Read this file to understand the project
2. Run `dango mcp setup` to connect your LLM tool to Dango
3. Use `list_sources()` and `get_catalog()` MCP tools to see current data sources and tables —
   this file doesn't list them, since that changes independently of this file and the MCP
   tools are always accurate and current

**Data layers (use in this order):**
| Layer | Schema | Use for |
|-------|--------|---------|
| Staging | `staging.*` | ✅ Clean, analysis-ready — start here |
| Intermediate | `intermediate.*` | ✅ Reusable business logic |
| Marts | `marts.*` | ✅ Final business metrics and facts |
| Raw | `raw_*.*` | ⚠️ Avoid — engineers only |

## Key commands

```bash
dango sync                    # Load data from all sources
dango run                     # Run dbt transformations
dango start                   # Start the full platform (Metabase + UI)
dango doctor                  # Check credential health
dango mcp setup               # Connect Claude Code / Cursor / Windsurf
```

## Project structure

```
.dango/
  project.yml     # Project metadata
  sources.yml     # Data source definitions
  schedules.yml   # Sync schedules
dbt/
  models/
    staging/      # stg_<source>__<entity>.sql
    intermediate/ # int_<description>.sql
    marts/        # fct_<metric>.sql, dim_<entity>.sql
data/
  warehouse.duckdb  # DuckDB warehouse (do not edit directly)
```

---
*Generated by Dango. Edit freely — this file is yours.*
"""

        if self._create_new(claude_path, content):
            print_success("Created CLAUDE.md")

        if self._create_new(self.project_dir / "AGENTS.md", content):
            print_success("Created AGENTS.md")

    @staticmethod
    def _get_duckdb_version() -> str:
        """Return the installed DuckDB version for COMPATIBILITY.md."""
        try:
            import duckdb

            return duckdb.__version__
        except ImportError:
            return "1.5.x"

    def _create_compatibility_md(self):
        """Create COMPATIBILITY.md with version requirements and platform support."""
        content = f"""\
# Compatibility

Version requirements and platform support for this Dango project.

## Python

- **Required:** Python 3.11, 3.12, or 3.13 (`>=3.11,<3.14`)
- System Python on macOS is 3.9 — use `python3.11`, `python3.12`, or `python3.13` explicitly

## Operating Systems

| OS | Version | Notes |
|----|---------|-------|
| macOS | 12 (Monterey)+ | Primary development platform |
| Ubuntu | 22.04 LTS | Recommended for cloud deployment |
| Windows | 10 and 11 | Native (PowerShell, `install.ps1`) or WSL2. `dango deploy` and `dango remote push` need WSL2 |

## Docker

- **Docker Engine:** 20.10+
- **Docker Compose:** v2 (ships with Docker Desktop)
- Required for Metabase and the full platform stack (`dango start`)

## Browsers (Metabase + Dango Web UI)

Latest 2 versions of:
- Chrome
- Firefox
- Safari
- Edge

## Core Dependencies

| Component | Version | Notes |
|-----------|---------|-------|
| DuckDB | {self._get_duckdb_version()} | Embedded analytical database |
| dbt-core | 1.11.14 | Data transformation framework |
| dlt | 1.28.1 | Data ingestion toolkit |
| Metabase | v0.62.18 | Business intelligence / dashboards |

## spaCy (Data Governance)

The `en_core_web_sm` language model is required for PII scanning (data governance).

- **Automatic:** Downloaded on first governance scan
- **Manual** (if the download fails, e.g. offline or behind a proxy; run it with the Python that runs Dango): `python -m spacy download en_core_web_sm`
- Without the model only the PII scan is skipped; everything else works

## Upgrade Notes

- Pin your Python version in CI/CD — Python 3.14+ is not yet supported
- DuckDB minor version upgrades may require a database re-sync (`dango sync`)
- dbt and dlt versions are pinned to compatible ranges in `pyproject.toml`

---

*Generated with Dango {self._get_dango_version()}*
"""

        compat_path = self.project_dir / "COMPATIBILITY.md"
        if self._create_new(compat_path, content):
            print_success("Created COMPATIBILITY.md")

    def _create_scalability_md(self):
        """Create SCALABILITY.md with platform limits and upgrade guidance."""
        content = f"""\
# Scalability

Honest guidance on what Dango handles well and when to consider alternatives.

## DuckDB (Data Warehouse)

- **Sweet spot:** Datasets up to ~500 GB on a single machine
- **Row counts:** Handles billions of rows — query performance depends on data shape \
and available RAM
- **Architecture:** In-process columnar engine with no network overhead — excellent for \
analytics workloads
- **Single-writer constraint:** Only one process can write at a time. Dango serializes \
all writes through `DbtLock` (file lock at `.dango/state/dbt.lock`). Concurrent reads \
during writes are fine.

## Concurrent Users

- **Dango Web UI:** Comfortable for ~10-20 concurrent users
- **Metabase:** Has its own connection pool and handles concurrent dashboard viewers \
independently
- **DuckDB reads:** Multiple users can query simultaneously — reads don't block each other

## File Watcher

- Monitors `data/uploads/` for new CSV files
- Debounce interval: 10 minutes (configurable in schedule settings)
- Best suited for small-to-medium file counts — not designed for high-frequency file drops

## Cloud Deployment

- **Default droplet:** `s-2vcpu-4gb` (2 vCPUs, 4 GB RAM) on DigitalOcean
- **Resize:** `dango remote resize` to scale up without data loss
- **Moving servers:** `dango remote migrate` is switched off in 1.0.14; run it for the manual steps (backup, destroy, redeploy, restore)

## When to Consider Alternatives

| Signal | Consider |
|--------|----------|
| Data exceeds single-machine disk/RAM | [MotherDuck](https://motherduck.com/) (managed DuckDB in the cloud) |
| Need multi-region or multi-tenant | Cloud-managed warehouse (BigQuery, Snowflake, Redshift) |
| >50 concurrent dashboard users | Dedicated Metabase instance with PostgreSQL backend |
| Real-time streaming ingestion | Kafka/Flink pipeline feeding a separate warehouse |

Dango is designed for small teams with analytical workloads that fit on one machine. \
If you outgrow it, your dbt models and SQL are portable — migration is straightforward.

---

*Generated with Dango {self._get_dango_version()}*
"""

        scale_path = self.project_dir / "SCALABILITY.md"
        if self._create_new(scale_path, content):
            print_success("Created SCALABILITY.md")

    def _create_marts_readme(self):
        """Create README.md in marts/ directory with guidance"""
        marts_readme_content = """# Marts Layer

The **marts** layer contains your final business-ready models that answer specific business questions.

## What Goes Here?

### 📊 Fact Tables (`fct_*.sql`)
Central business process tables with numeric measures:
- `fct_orders.sql` - Order transactions with amounts, quantities
- `fct_customer_activity.sql` - User behavior events
- `fct_revenue.sql` - Revenue metrics

### 📁 Dimension Tables (`dim_*.sql`)
Descriptive attributes for analysis:
- `dim_customers.sql` - Customer attributes (name, segment, location)
- `dim_products.sql` - Product catalog with categories
- `dim_dates.sql` - Date calendar with fiscal periods

### 📈 Aggregates (`agg_*.sql`)
Pre-calculated summary tables for dashboards:
- `agg_daily_sales.sql` - Daily sales rollups
- `agg_customer_lifetime_value.sql` - Customer metrics
- `agg_product_performance.sql` - Product analytics

## Quick Start

Create your first mart:

```sql
-- dbt/models/marts/fct_orders.sql

{{ config(
    materialized='table',
    schema='marts'
) }}

SELECT
    order_id,
    customer_id,
    order_date,
    total_amount,
    order_status
FROM {{ ref('orders') }}  -- Reference staging model
WHERE order_status != 'cancelled'
```

Then reference it in dashboards or other models:

```sql
SELECT * FROM marts.fct_orders
```

## Best Practices

✅ **DO:**
- Use clear naming: `fct_`, `dim_`, `agg_` prefixes
- Document business logic in comments
- Add dbt tests for data quality
- Materialize as tables (performance)

❌ **DON'T:**
- Put raw data transformations here (use staging)
- Create circular dependencies
- Hard-code values (use seeds or variables)

## Need Help?

- Run `dango model add` to use the modeling wizard
- Check dbt docs: http://localhost:8800/dbt-docs (after `dango start`)
- See examples in staging/ and intermediate/ layers

---
*Auto-generated by Dango*
"""
        marts_readme_path = self.project_dir / "dbt" / "models" / "marts" / "README.md"

        if self._create_new(marts_readme_path, marts_readme_content):
            console.print("[green]✓[/green] Created marts/README.md with guidance")

    def _create_custom_sources_init(self):
        """Create __init__.py in custom_sources/ directory for Python imports"""
        init_path = self.project_dir / "custom_sources" / "__init__.py"

        self._create_new(init_path, "# Custom dlt sources for this project\n")

    def _create_custom_sources_readme(self):
        """Create README.md in custom_sources/ directory with guidance"""
        custom_sources_readme_content = """# Custom Sources (dlt Native)

This directory is for **advanced users** who want to:
- Use dlt sources not in Dango's registry
- Write custom dlt sources
- Have full control over dlt source configuration

## Quick Example

1. **Create a custom source file** (`custom_sources/my_api.py`):

```python
import dlt
from dlt.sources.helpers import requests

@dlt.source
def my_api_source(api_key: str = dlt.secrets.value):
    \"\"\"Load data from my custom API\"\"\"

    @dlt.resource(write_disposition="merge", primary_key="id")
    def users():
        response = requests.get(
            "https://api.example.com/users",
            headers={"Authorization": f"Bearer {api_key}"}
        )
        yield response.json()

    return users

```

2. **Configure in `.dango/sources.yml`**:

```yaml
sources:
  - name: my_api
    type: dlt_native
    enabled: true
    dlt_native:
      source_module: my_api  # Looks in custom_sources/my_api.py
      source_function: my_api_source
      function_kwargs:
        api_key: "env:MY_API_KEY"  # From .env or .dlt/secrets.toml
```

3. **Add credentials to `.dlt/secrets.toml`**:

```toml
[sources.my_api]
api_key = "your_api_key_here"
```

4. **Sync**: `dango sync my_api`

## Using dlt Verified Sources (Not in Registry)

Install a dlt source that's not in Dango's registry:

```bash
pip install dlt[zendesk]
```

Configure in `.dango/sources.yml`:

```yaml
sources:
  - name: zendesk_custom
    type: dlt_native
    enabled: true
    dlt_native:
      source_module: zendesk  # Installed dlt package
      source_function: zendesk_support
      function_kwargs:
        subdomain: "mycompany"
        credentials:
          email: "env:ZENDESK_EMAIL"
          token: "env:ZENDESK_TOKEN"
```

## File Structure

```
custom_sources/
├── README.md          # This file
├── my_api.py          # Your custom source
├── another_source.py  # Another custom source
└── helpers.py         # Shared helper functions
```

## Important Notes

⚠️ **Advanced Feature**
- Requires Python/dlt knowledge
- No wizard support (file-based config only)
- Manual troubleshooting required

📚 **Learn More**
- dlt Documentation: https://dlthub.com/docs
- Dango Advanced Guide: docs/ADVANCED_USAGE.md
- Registry Bypass Guide: docs/REGISTRY_BYPASS.md

---
*Auto-generated by Dango*
"""
        custom_sources_readme_path = self.project_dir / "custom_sources" / "README.md"

        if self._create_new(custom_sources_readme_path, custom_sources_readme_content):
            console.print("[green]✓[/green] Created custom_sources/README.md with guidance")

    def _create_docker_compose(self, config: DangoConfig):
        """Create docker-compose.yml from template"""
        from dango.platform.docker import render_docker_compose

        render_docker_compose(self.project_dir, config)
        print_success("Created docker-compose.yml")

    def _setup_metabase(self) -> bool:
        """
        Setup Metabase with DuckDB support

        Returns:
            True if successful, False if driver download failed
        """
        console.print("Setting up Metabase with DuckDB support...")

        # Copy Dockerfile.metabase from templates
        dockerfile_path = self.project_dir / "Dockerfile.metabase"
        with open(dockerfile_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(packaged_template("Dockerfile.metabase"))

        console.print("[green]✓[/green] Created Dockerfile.metabase")

        # Copy entrypoint.sh from templates (required by Dockerfile.metabase)
        entrypoint_path = self.project_dir / "entrypoint.sh"
        with open(entrypoint_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(packaged_template("entrypoint.sh"))
        entrypoint_path.chmod(0o755)

        console.print("[green]✓[/green] Created entrypoint.sh")

        # Create metabase-plugins directory
        plugins_dir = self.project_dir / "metabase-plugins"
        plugins_dir.mkdir(exist_ok=True)

        # Install the pinned, digest-verified MotherDuck driver
        from rich.progress import (
            BarColumn,
            DownloadColumn,
            Progress,
            TextColumn,
            TransferSpeedColumn,
        )

        from dango.utils.driver import (
            DriverCertificateError,
            DriverFilesystemError,
            DriverIntegrityError,
            download_verified_driver,
            reuse_verified_driver,
        )
        from dango.utils.tls_errors import print_certificate_guidance

        try:
            reused = reuse_verified_driver(plugins_dir)
        except DriverFilesystemError:
            reused = False  # the download path below reports the local write failure

        if reused:
            console.print("[green]✓[/green] DuckDB driver already exists")
        else:
            try:
                with Progress(
                    TextColumn("[progress.description]{task.description}"),
                    BarColumn(),
                    DownloadColumn(),
                    TransferSpeedColumn(),
                    console=console,
                ) as progress:
                    task = progress.add_task("Downloading DuckDB driver", total=None)

                    def _on_chunk(done: int, total: int | None) -> None:
                        progress.update(task, completed=done, total=total)

                    download_verified_driver(plugins_dir, _on_chunk)
                console.print("[green]✓[/green] Downloaded and verified DuckDB driver")
            except Exception as exc:
                if isinstance(exc, DriverIntegrityError):
                    print_error("✗ DuckDB driver integrity verification failed")
                elif isinstance(exc, DriverFilesystemError):
                    print_error("✗ DuckDB driver could not be written locally")
                elif isinstance(exc, DriverCertificateError):
                    print_error("✗ DuckDB driver download failed certificate verification")
                    print_certificate_guidance(console)
                else:
                    print_error("✗ Failed to download DuckDB driver (network issue)")
                console.print(
                    "    [yellow]Don't worry![/yellow] The driver will be downloaded automatically when you run:"
                )
                console.print("    [bold cyan]dango start[/bold cyan]")
                print_success("Metabase setup complete (driver pending)")
                return False

        print_success("Metabase setup complete")
        return True

    def _create_dbt_project(self, config: DangoConfig):
        """Create dbt project configuration files"""
        # Sanitize project name for dbt: must match dbt's project-name regex
        # (^[^\d\W]\w*$ — starts with a letter/underscore, rest is word chars only).
        # Any character outside [A-Za-z0-9_] (dots, spaces, hyphens, etc.) becomes "_".
        dbt_project_name = re.sub(r"\W", "_", config.project.name.lower())
        if re.match(r"^\d", dbt_project_name):
            dbt_project_name = f"_{dbt_project_name}"

        # Create dbt_project.yml
        # Every key that is the project name is quoted: YAML reads a bare `on`, `no`, `true` or
        # `null` as a boolean or null, and dbt then rejects the project.
        dbt_project_content = f"""# dbt Project Configuration
# Auto-generated by Dango

name: '{dbt_project_name}'
version: '1.0.0'
config-version: 2

# Project profile
profile: '{dbt_project_name}'

# Directories
model-paths: ["models"]
analysis-paths: ["analyses"]
test-paths: ["tests"]
seed-paths: ["seeds"]
macro-paths: ["macros"]
snapshot-paths: ["snapshots"]

target-path: "target"
clean-targets:
  - "target"
  - "dbt_packages"
  - "logs"

# Model configurations
models:
  '{dbt_project_name}':
    # Staging models (clean, deduplicated source data)
    staging:
      +materialized: table
      +schema: staging

    # Intermediate models (reusable business logic)
    intermediate:
      +materialized: table
      +schema: intermediate

    # Marts models (final business metrics)
    marts:
      +materialized: table
      +schema: marts

# Seeds configuration
seeds:
  '{dbt_project_name}':
    +quote_columns: false
    +schema: seeds

# Documentation
docs-paths: ["docs"]

# Logging
on-run-start:
  - "{{{{ log('Starting dbt run', info=true) }}}}"

on-run-end:
  - "{{{{ log('Completed dbt run', info=true) }}}}"
"""

        dbt_project_path = self.project_dir / "dbt" / "dbt_project.yml"
        with open(dbt_project_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(dbt_project_content)

        # Create profiles.yml (the same text `dango sync`/`run` write when a git clone lacks it)
        from dango.transformation.dbt_profile import render_profiles_yml

        profiles_content = render_profiles_yml(dbt_project_name)

        profiles_path = self.project_dir / "dbt" / "profiles.yml"
        with open(profiles_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(profiles_content)

        # Create dbt macro for clean schema naming (removes main_ prefix)
        macro_path = self.project_dir / "dbt" / "macros" / "get_custom_schema.sql"
        with open(macro_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(SCHEMA_MACRO)

        print_success("Created dbt project files (dbt_project.yml, profiles.yml, macros)")

    def _generate_dbt_docs(self) -> bool:
        """
        Generate dbt documentation (works even for empty project)

        Returns:
            True if successful, False if generation failed
        """
        import subprocess

        from dango.transformation import _dbt_telemetry_env, _get_dbt_executable

        console.print("Generating dbt documentation...")

        dbt_dir = self.project_dir / "dbt"

        # Prefer the venv's dbt to avoid using system dbt
        # (system dbt may use ~/.dbt/profiles.yml which won't have this project's profile)
        dbt_cmd = _get_dbt_executable()

        try:
            # Run dbt docs generate
            result = subprocess.run(
                [
                    dbt_cmd,
                    "docs",
                    "generate",
                    "--project-dir",
                    str(dbt_dir),
                    "--profiles-dir",
                    str(dbt_dir),
                ],
                cwd=dbt_dir,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                env=_dbt_telemetry_env(),
            )

            if result.returncode == 0:
                console.print("[green]✓[/green] dbt docs generated successfully")

                # Check that index.html was created
                index_path = dbt_dir / "target" / "index.html"
                if index_path.exists():
                    console.print(
                        "[green]✓[/green] Documentation available at dbt/target/index.html"
                    )
                    return True
                else:
                    print_error("✗ index.html not found after generation")
                    return False
            else:
                # dbt outputs errors to stdout, not stderr
                error_output = result.stderr or result.stdout or "Unknown error"
                print_error(f"✗ dbt docs generate failed: {error_output}")
                console.print("    You can generate docs later with: cd dbt && dbt docs generate")
                return False

        except subprocess.TimeoutExpired:
            print_error("✗ dbt docs generate timed out")
            console.print("    You can generate docs later with: cd dbt && dbt docs generate")
            return False
        except FileNotFoundError:
            print_error("✗ dbt command not found")
            console.print("    Install dbt-duckdb: pip install dbt-duckdb")
            return False
        except Exception as e:
            print_error(f"✗ Failed to generate dbt docs: {escape(str(e))}")
            console.print("    You can generate docs later with: cd dbt && dbt docs generate")
            return False

    def _write_auth_to_project_yml(self) -> None:
        """Write auth.enabled to project.yml for user visibility."""
        project_yml = self.project_dir / ".dango" / "project.yml"
        if project_yml.exists():
            data = self.loader.load_yaml(project_yml)
            auth = data.setdefault("auth", {})
            if auth.get("enabled") is True:
                return  # nothing to change: leave the user's file and its comments alone
            auth["enabled"] = True
            self.loader.save_yaml(data, project_yml)

    def _setup_auth(self, *, skip_wizard: bool = False, force: bool = False) -> bool:
        """Set up authentication: create admin user and enable auth.

        Runs database migrations to create auth.db, then either prompts for
        admin credentials (interactive) or creates the admin non-interactively
        (skip-wizard mode: ``DANGO_ADMIN_EMAIL`` or ``admin@dango.test``, and
        ``DANGO_ADMIN_PASSWORD`` if set, otherwise a random temporary password).

        Args:
            skip_wizard: If True, create the admin non-interactively.
            force: If True, skip admin creation when admins already exist.

        Returns:
            True if auth was set up successfully, False otherwise.
        """
        import os
        import re

        from dango.auth.admin import (
            SKIP_WIZARD_DEFAULT_ADMIN_EMAIL,
            ensure_admin,
            format_credentials_panel,
            get_auth_db_path,
            set_auth_enabled,
        )
        from dango.auth.database import create_user, list_users
        from dango.auth.models import Role, User
        from dango.auth.security import (
            check_password_strength,
            generate_temp_password,
            hash_password,
        )
        from dango.migrations import apply_all_pending

        console.print("\nSetting up authentication...")

        try:
            # Create auth.db via migrations framework
            apply_all_pending(self.project_dir)

            db_path = get_auth_db_path(self.project_dir)

            # On --force re-init, skip admin creation if admins already exist
            if force:
                existing_users = list_users(db_path, active_only=True)
                existing_admins = [u for u in existing_users if u.role == Role.ADMIN]
                if existing_admins:
                    # Just ensure auth.yml is written
                    set_auth_enabled(self.project_dir, enabled=True)
                    self._write_auth_to_project_yml()
                    console.print("[green]✓[/green] Auth already configured (admin exists)")
                    return True

            if skip_wizard:
                # Non-interactive: random admin unless DANGO_ADMIN_PASSWORD is supplied
                import os

                env_email = os.environ.get("DANGO_ADMIN_EMAIL") or None
                email = env_email or SKIP_WIZARD_DEFAULT_ADMIN_EMAIL
                env_password = os.environ.get("DANGO_ADMIN_PASSWORD") or None
                if env_password:
                    # Only check against an email the user actually chose.
                    issues = check_password_strength(env_password, email=env_email)
                    if issues:
                        console.print(
                            f"  [red]DANGO_ADMIN_PASSWORD is weak:[/red] {'; '.join(issues)}"
                        )
                        console.print("  [yellow]Skipping auth setup.[/yellow]")
                        return False
                result = ensure_admin(db_path, email=email, password=env_password)
                if result is not None:
                    user, password = result
                    set_auth_enabled(self.project_dir, enabled=True)
                    self._write_auth_to_project_yml()
                    console.print()
                    if env_password:
                        console.print(
                            f"[green]✓[/green] Admin account created for {user.email} "
                            "(password from DANGO_ADMIN_PASSWORD)"
                        )
                    else:
                        console.print(format_credentials_panel(user.email, password))
                    console.print()
                else:
                    set_auth_enabled(self.project_dir, enabled=True)
                    self._write_auth_to_project_yml()
                    console.print("[green]✓[/green] Auth enabled (admin already exists)")
                return True

            # Interactive: prompt for admin credentials
            email_re = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")

            console.print("  Create the admin account for your project.\n")

            # Email
            while True:
                email = click.prompt("  Admin email")
                if not email_re.fullmatch(email):
                    console.print("  [red]Invalid email format.[/red]")
                    continue
                confirm_email = click.prompt("  Confirm email")
                if email.lower() != confirm_email.lower():
                    console.print("  [red]Emails don't match.[/red]")
                    continue
                break

            # Password (from env or prompt)
            env_password = os.environ.get("DANGO_ADMIN_PASSWORD")
            if env_password:
                issues = check_password_strength(env_password, email=email)
                if issues:
                    console.print(f"  [red]DANGO_ADMIN_PASSWORD is weak:[/red] {'; '.join(issues)}")
                    console.print("  [yellow]Skipping auth setup.[/yellow]")
                    return False
                password = env_password
                console.print("  [dim]Using password from DANGO_ADMIN_PASSWORD env var.[/dim]")
            else:
                password = generate_temp_password()

            # Create admin user
            from datetime import datetime, timezone

            must_change_password = env_password is None  # True for auto-gen, False for env var
            user = User(
                email=email,
                password_hash=hash_password(password),
                role=Role.ADMIN,
                must_change_password=must_change_password,
                password_changed_at=datetime.now(timezone.utc),
            )
            create_user(db_path, user)

            # Enable auth
            set_auth_enabled(self.project_dir, enabled=True)
            self._write_auth_to_project_yml()

            console.print()
            console.print(format_credentials_panel(email, password, title="Admin account created"))
            console.print()
            return True

        except click.Abort:
            # Ctrl+C / EOF at an admin prompt is a cancel, not an auth failure
            raise
        except Exception as e:
            print_error(f"Auth setup failed: {escape(str(e) or type(e).__name__)}")
            console.print("  [yellow]You can set up auth later with:[/yellow] dango auth enable")
            return False

    def _rollback_initialization(self):
        """
        Rollback project initialization by removing created files/directories.

        Called when critical initialization steps fail to prevent partial state.
        Removes only paths created since init started (compared with a snapshot taken
        before the first write); files and directories that existed before are kept, and a
        pre-existing top-level file init changed (such as `.gitignore`) is put back.
        In an existing project nothing inside a folder is deleted, and the saved copies are put
        back instead.
        """
        from dango.logging import close_file_handlers

        console.print("[dim]Cleaning up partial initialization...[/dim]")

        # Release the open .dango/logs/dango.log so .dango can be removed on Windows
        close_file_handlers()

        if self._snapshot is None:
            console.print("[dim]  Nothing recorded to roll back; no files were removed.[/dim]")
            return

        for line in rollback_to_snapshot(
            self.project_dir,
            self._snapshot,
            existing_project=self._existing,
            created=frozenset(self._created),
        ):
            console.print(f"[dim]  {escape(line)}[/dim]")
        if self._copies:
            finish_force_rollback(self.project_dir, self._copies)

        console.print("[green]✓[/green] Cleanup complete")

    def _get_dango_version(self) -> str:
        """Get Dango version"""
        from dango import __version__

        return __version__

    def _print_success_message(self, warnings=None, auth_success=True):
        """Print success message with next steps"""
        warnings = warnings or []

        console.print()

        # Determine overall status
        if warnings:
            title = "⚠️  Initialization Completed with Warnings"
            border_style = "yellow"
            status_msg = "[bold yellow]⚠ Project initialized with some warnings[/bold yellow]"
        else:
            title = "🎉 Success"
            border_style = "green"
            status_msg = "[bold green]✓ Project initialized successfully![/bold green]"

        # Build message
        message = f"{status_msg}\n\n"

        # Add warnings if any
        if warnings:
            message += "[bold yellow]Warnings:[/bold yellow]\n"
            for warning in warnings:
                message += f"⚠ {warning}\n"
            message += "\n"

        # Add next steps
        if auth_success:
            message += "[dim]Auth is enabled — log in with your admin credentials on first visit.[/dim]\n\n"
        message += "[bold]Next steps:[/bold]\n\n"

        # Check if user is already in the project directory
        already_in_dir = self.project_dir == Path.cwd()

        if already_in_dir:
            # Pattern B: User already in directory, skip cd step
            message += "1. dango source add     # Add your first data source\n"
            message += "2. dango sync           # Fetch data from sources to database\n"
            message += "3. dango start          # Start platform\n"
            message += "4. Open http://localhost:8800"
        else:
            # Pattern A: User needs to cd into directory first
            message += (
                f"1. cd {self.project_dir.name}                # Navigate to project directory\n"
            )
            message += "2. dango source add     # Add your first data source\n"
            message += "3. dango sync           # Fetch data from sources to database\n"
            message += "4. dango start          # Start platform\n"
            message += "5. Open http://localhost:8800"

        console.print(Panel(message, title=title, border_style=border_style))

        # Print detect-secrets recommendation after main panel
        console.print(
            "[dim]Tip: Add secret scanning to prevent accidentally committing credentials:\n"
            "  pip install pre-commit detect-secrets\n"
            "  detect-secrets scan > .secrets.baseline\n"
            "  # Add detect-secrets hook to .pre-commit-config.yaml[/dim]"
        )

        console.print()

    def _prompt_telemetry_consent(self, config: DangoConfig) -> None:
        """Ask for anonymous telemetry consent on first `dango init` run.

        Never shows the interactive prompt when telemetry is already ruled
        out by CI detection, a prior stored answer, or an opt-out
        (``DO_NOT_TRACK``, ``DANGO_TELEMETRY``, or ``telemetry: false`` in
        ``~/.dango/config.yml``). CI detection and opt-out stay completely
        silent; a prior stored answer instead prints a one-line
        informational note, since that answer came from a *different*
        project on this machine and the user has no other way to know it's
        being inherited here.

        Also a no-op, without persisting anything, when no real answer
        can be obtained at all — see `_ask_telemetry_consent` for what
        that covers and why `safe_confirm()` isn't used here.

        Args:
            config: The project's freshly created configuration, used to
                read configured source *type* names for the install ping.
        """
        from dango.telemetry import (
            apply_all_providers,
            has_recorded_consent,
            is_ci,
            is_telemetry_enabled,
            ping,
        )

        if is_ci():
            return
        if has_recorded_consent():
            # Checked before the is_telemetry_enabled() gate below: a prior
            # recorded answer can itself be "off" (opted out), in which case
            # is_telemetry_enabled() also returns False — checking it first
            # would silently swallow the disclosure for exactly the case
            # (an inherited opt-out) this message exists to surface.
            console.print(
                "[dim]Telemetry: already configured machine-wide "
                f"({'on' if is_telemetry_enabled() else 'off'}) — "
                "`dango telemetry status` to review, `dango telemetry off --all` to change.[/dim]"
            )
            return
        if not is_telemetry_enabled():
            return

        console.print()
        consent = _ask_telemetry_consent()
        if consent is None:
            return
        results = apply_all_providers(consent, self.project_dir)
        failed = [name for name, outcome in results.items() if outcome == "failed"]
        if failed:
            console.print(
                f"[yellow]Could not save telemetry setting for: {', '.join(failed)}. "
                "Run `dango telemetry on|off --all` to retry.[/yellow]"
            )
        if consent:
            source_types = [s.type.value for s in config.sources.get_enabled_sources()]
            ping("install", source_types=source_types)


def _ask_telemetry_consent() -> bool | None:
    """Ask the telemetry yes/no question directly, not via `safe_confirm()`.

    Returns the user's real answer, or ``None`` if no real answer could
    be obtained at all — closed stdin, genuine EOF, or any other failure
    reading input (e.g. ``sys.stdin`` being ``None`` because fd 0 is
    closed entirely, as in a daemonized invocation). ``None`` is
    deliberately distinct from ``False``: the caller persists a real
    "no" forever, but must never persist an unseen non-answer as if it
    were one — that would silently and permanently lock the machine
    into opt-out.

    Deliberately does not pre-check ``sys.stdin.isatty()`` the way an
    earlier version of this function did: that gate also silently
    discarded a real answer piped into stdin (e.g. ``echo yes | dango
    init``), since piped input is never a TTY even when it has genuine
    data to read. `click.prompt()` only raises on true EOF — when
    there is really nothing left to read — so relying on that directly
    (via a broad ``except``, since a closed ``sys.stdin`` raises
    something other than the ``EOFError``/``click.Abort`` that
    `safe_confirm()` itself catches) is what actually distinguishes
    "no real answer" from "a real answer that happens to arrive
    non-interactively".

    Returns:
        True or False for a real answer, None if none could be obtained.
    """
    text = (
        "Dango can send anonymous usage data, and the tools it uses report their own telemetry:\n"
        "  - Dango: an install ping and a periodic heartbeat (version, OS, configured "
        "source types). Never source names, credentials, or data.\n"
        "  - dbt: dbt Labs usage statistics (dbt's own anonymous telemetry).\n"
        "  - dlt: dlthub usage statistics (dlt's own anonymous telemetry).\n"
        "  - Metabase: Metabase's anonymous usage statistics.\n"
        "Allow all of the above?"
    )
    hint = "You can change this any time: dango telemetry on|off --all"
    while True:
        try:
            # No default on purpose — this is a real consent decision, not
            # a prompt to blast through with Enter. click.prompt() with no
            # default keeps re-asking on an empty line until it gets a real
            # answer or a genuine abort (Ctrl+C/EOF), which the except
            # below already handles correctly.
            result = click.prompt(f"{text} (yes/no)   {hint}")
        except Exception:
            return None
        normalised = str(result).lower().strip()
        if normalised in ("yes", "y", "no", "n"):
            return normalised in ("yes", "y")
        click.echo("Please answer yes or no.")


def init_project(project_dir: Path, skip_wizard: bool = False, force: bool = False):
    """
    Initialize a new Dango project.

    Args:
        project_dir: Directory to initialize project in
        skip_wizard: Skip interactive wizard
        force: Force initialization even if project exists
    """
    initializer = ProjectInitializer(project_dir)
    initializer.initialize(skip_wizard=skip_wizard, force=force)
