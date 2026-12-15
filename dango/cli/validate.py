"""dango/cli/validate.py

Validates Dango project configuration and resources.
"""

import importlib.util
import re
import subprocess
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from dango.cli.validate_script_env import check_script_env
from dango.config import ConfigLoader

console = Console()


_FILE_FUNC_RE = re.compile(r"^(\w+)\(\) is not allowed")
_FILE_PATH_RE = re.compile(r"^'([^']*)' (?:looks like a file path|ends in a file extension)")


def _file_access_subject(error: str) -> str | None:
    """Function or path named by a model-SQL guard error, if it is about reading files."""
    m = _FILE_PATH_RE.match(error)
    if m:
        return m.group(1)
    m = _FILE_FUNC_RE.match(error)
    if m:
        name = m.group(1)
        if name in ("glob", "sniff_csv") or name.startswith(("read_", "parquet_")):
            return f"{name}()"
        if name.endswith("_scan"):
            return f"{name}()"
    return None


# dbt imports dbt-core and the adapter on every start: ~1.5 s warm and ~3.5 s with a cold bytecode
# cache on a fast Apple Silicon Mac, so a slow runner or a virus scan can pass 5 s.
DBT_VERSION_TIMEOUT_SECONDS = 30


class ValidationResult:
    """Result of a validation check"""

    def __init__(self, name: str, status: str, message: str = "", command: str = ""):
        """
        Initialize validation result

        Args:
            name: Name of check
            status: Status (pass, warn, fail)
            message: Additional message
            command: Shell command the user can run to fix it (printed unwrapped below the table)
        """
        self.name = name
        self.status = status  # pass, warn, fail
        self.message = message
        self.command = command

    def __repr__(self):
        return f"ValidationResult({self.name}, {self.status})"


class ProjectValidator:
    """Validates Dango project configuration and setup"""

    def __init__(self, project_root: Path):
        """
        Initialize validator

        Args:
            project_root: Path to project root
        """
        self.project_root = project_root
        self.results: list[ValidationResult] = []
        # Model files already warned about by _check_model_file_access (project-relative)
        self._file_access_flagged: set[Path] = set()

    def validate_all(
        self, *, display: bool = True, include_connectivity: bool = True
    ) -> dict[str, Any]:
        """
        Run all validation checks

        Args:
            display: Print the header and results table (False for programmatic use)
            include_connectivity: Run live source connectivity checks (API calls)

        Returns:
            Validation summary
        """
        if display:
            console.print("[bold cyan]🔍 Validating Dango Project[/bold cyan]\n")

        # Run all checks (scaffold first: later checks may create what it looks for)
        self._check_scaffold()
        self._check_project_structure()
        self._check_config_files()
        self._check_data_sources()
        self._check_source_names()
        self._check_source_keys()
        self._check_file_dates()
        self._check_dataset_collisions()
        self._check_orphaned_staging()
        self._check_custom_sources()  # Check for unreferenced custom sources
        self._check_oauth_credentials()  # NEW: OAuth validation
        if include_connectivity:
            self._check_source_connectivity()
        self._check_env_vars()
        self._check_dbt_setup()
        self._check_model_file_access()  # before portability: it de-duplicates against this
        self._check_model_sql_portability()
        self._check_script_paths()
        self.results.extend(ValidationResult(*r) for r in check_script_env(self.project_root))
        self._check_database()
        self._check_dependencies()
        self._check_permissions()
        self._check_tracked_secrets()
        self._check_description_completeness()

        # Summarize results
        summary = self._create_summary()
        if display:
            self._display_results()

        return summary

    def _check_project_structure(self):
        """Check if project directory structure is correct"""
        required_dirs = [
            ".dango",
            "data",
            "dbt",
            "dbt/models",
            "dbt/models/staging",
        ]

        for dir_path in required_dirs:
            full_path = self.project_root / dir_path
            if full_path.exists():
                self.results.append(ValidationResult(f"Directory: {dir_path}", "pass"))
            else:
                self.results.append(
                    ValidationResult(
                        f"Directory: {dir_path}", "warn", f"Missing directory: {dir_path}"
                    )
                )

    def _check_config_files(self):
        """Check if configuration files exist and are valid"""
        # Check project.yml
        project_yml = self.project_root / ".dango" / "project.yml"
        if project_yml.exists():
            try:
                loader = ConfigLoader(self.project_root)
                config = loader.load_config()

                self.results.append(
                    ValidationResult(
                        "Config: project.yml", "pass", f"Project: {config.project.name}"
                    )
                )
            except Exception as e:
                self.results.append(
                    ValidationResult("Config: project.yml", "fail", f"Invalid YAML: {str(e)[:100]}")
                )
        else:
            self.results.append(
                ValidationResult(
                    "Config: project.yml", "fail", "File not found. Run 'dango init' first."
                )
            )

        # Check sources.yml
        sources_yml = self.project_root / ".dango" / "sources.yml"
        if sources_yml.exists():
            try:
                loader = ConfigLoader(self.project_root)
                config = loader.load_config()
                sources = config.sources.sources  # Direct attribute, not a method

                self.results.append(
                    ValidationResult(
                        "Config: sources.yml", "pass", f"{len(sources)} source(s) configured"
                    )
                )
            except Exception as e:
                self.results.append(
                    ValidationResult("Config: sources.yml", "fail", self._sources_problem(e))
                )
        else:
            self.results.append(
                ValidationResult(
                    "Config: sources.yml",
                    "warn",
                    "No sources configured. Run 'dango source add' to add sources.",
                )
            )

    def _sources_problem(self, error: Exception) -> str:
        """Why sources.yml is invalid: the plain-words problems when they can be found."""
        from dango.config.source_checks import describe_sources_errors, load_raw_source_entries

        try:
            entries = load_raw_source_entries(self.project_root)
            problems = describe_sources_errors({"sources": entries or []})
        except Exception:
            problems = []
        if problems:
            return escape("; ".join(problems)[:400])
        return f"Invalid YAML: {str(error)[:100]}"

    def _check_file_dates(self):
        """Warn about ambiguous dates the last syncs of file sources found."""
        from dango.ingestion.csv_date_notices import recent_date_warnings

        for name, warnings in recent_date_warnings(self.project_root).items():
            self.results.append(
                ValidationResult(f"Dates: {escape(name)}", "warn", escape(" ".join(warnings)))
            )

    def _check_data_sources(self):
        """Check if data sources are properly configured"""
        try:
            loader = ConfigLoader(self.project_root)
            config = loader.load_config()
            sources = config.sources.get_enabled_sources()

            if not sources:
                self.results.append(
                    ValidationResult("Data Sources", "warn", "No enabled sources found")
                )
                return

            for source in sources:
                # Check if source has required parameters
                # Note: Most validation happens during source add/wizard
                # This just checks basic structure

                # Just report that source exists and is configured
                self.results.append(
                    ValidationResult(f"Source: {source.name}", "pass", f"Type: {source.type.value}")
                )

        except Exception as e:
            self.results.append(
                ValidationResult("Data Sources", "fail", f"Error checking sources: {str(e)[:100]}")
            )

    def _check_source_names(self):
        """Fail on duplicate source names; the config loader refuses them too."""
        from dango.config.source_checks import (
            duplicate_names_message,
            duplicate_source_names,
            entry_names,
            load_raw_source_entries,
        )

        entries = load_raw_source_entries(self.project_root)
        duplicates = duplicate_source_names(entry_names(entries or []))
        if duplicates:
            self.results.append(
                ValidationResult(
                    "Source names", "fail", escape(duplicate_names_message(duplicates))
                )
            )

    def _check_source_keys(self):
        """Warn about keys inside a source block that Dango does not know (they are ignored)."""
        from dango.config.source_checks import load_raw_source_entries, unknown_source_keys

        for name, keys in unknown_source_keys(
            load_raw_source_entries(self.project_root) or []
        ).items():
            self.results.append(
                ValidationResult(
                    f"Source keys: {escape(name)}",
                    "warn",
                    f"Unknown key(s) ignored: {escape(', '.join(keys))}. "
                    "Check the spelling in .dango/sources.yml.",
                )
            )

    def _check_dataset_collisions(self):
        """Warn when sources collide in a staging schema, or share a dataset or pipeline name."""
        from dango.config.source_checks import refresh_staging_collisions, staging_collisions
        from dango.ingestion.shared_dataset import shared_dataset_warnings, shared_pipeline_warnings

        try:
            sources = ConfigLoader(self.project_root).load_sources_config().sources
        except Exception:
            return  # the source checks above already report an unreadable sources.yml
        for name, other, schema in staging_collisions(sources):
            self.results.append(
                ValidationResult(
                    f"Dataset: {escape(name)}",
                    "warn",
                    f"Source '{escape(name)}' loads into the schema {escape(schema)}, which dlt "
                    f"also uses for the merge-staging tables of source '{escape(other)}'. "
                    f"dlt empties same-named tables there after every sync of '{escape(other)}', "
                    f"so `dango sync` refuses to sync '{escape(other)}' until one of the two "
                    "sources is renamed (or given another dataset_name).",
                )
            )
        for name, other, schema in refresh_staging_collisions(sources):
            self.results.append(
                ValidationResult(
                    f"Dataset: {escape(name)}",
                    "warn",
                    f"Source '{escape(name)}' loads into the schema {escape(schema)}, where a "
                    f"full refresh of source '{escape(other)}' stages its merge and append tables "
                    f"and which it then drops, so `dango sync {escape(other)} --full-refresh` is "
                    "refused until one of the two sources is renamed (or given another "
                    "dataset_name).",
                )
            )

        for name, message in shared_dataset_warnings(sources):
            self.results.append(
                ValidationResult(f"Dataset: {escape(name)}", "warn", escape(message))
            )
        for name, message in shared_pipeline_warnings(sources):
            self.results.append(
                ValidationResult(f"Pipeline: {escape(name)}", "warn", escape(message))
            )

    def _check_orphaned_staging(self):
        """Warn about generated staging files whose source is no longer configured."""
        from dango.config.source_checks import (
            delete_command,
            entry_names,
            find_orphaned_staging_files,
            load_raw_source_entries,
        )

        entries = load_raw_source_entries(self.project_root)
        if entries is None:
            return  # no readable sources.yml: cannot tell which sources are configured
        orphans = find_orphaned_staging_files(self.project_root, entry_names(entries))
        if orphans:
            self.results.append(
                ValidationResult(
                    "Staging files",
                    "warn",
                    "Generated files for sources no longer in sources.yml: "
                    f"{escape(', '.join(p.as_posix() for p in orphans))}. "
                    "Nothing is deleted automatically; the command to remove them is printed "
                    "below the table.",
                    command=delete_command(orphans),
                )
            )

    def _check_custom_sources(self):
        """Check for unreferenced Python files in custom_sources/"""
        from dango.config.helpers import check_unreferenced_custom_sources

        try:
            loader = ConfigLoader(self.project_root)
            config = loader.load_config()

            unreferenced = check_unreferenced_custom_sources(self.project_root, config.sources)

            if unreferenced:
                files_list = ", ".join(f"{f}.py" for f in unreferenced)
                self.results.append(
                    ValidationResult(
                        "Custom Sources",
                        "warn",
                        f"Unreferenced files in custom_sources/: {files_list}. "
                        "Add dlt_native entries to sources.yml to use them.",
                    )
                )
            else:
                # Only report if custom_sources dir exists
                custom_sources_dir = self.project_root / "custom_sources"
                if custom_sources_dir.exists():
                    py_files = list(custom_sources_dir.glob("*.py"))
                    py_files = [f for f in py_files if f.name != "__init__.py"]
                    if py_files:
                        self.results.append(
                            ValidationResult(
                                "Custom Sources",
                                "pass",
                                "All custom sources are referenced in sources.yml",
                            )
                        )

        except Exception as e:
            self.results.append(
                ValidationResult(
                    "Custom Sources", "fail", f"Error checking custom sources: {str(e)[:100]}"
                )
            )

    def _check_oauth_credentials(self):
        """Check OAuth credentials for configured sources"""
        from dango.ingestion.sources.registry import AuthType, get_source_metadata
        from dango.oauth.storage import OAuthStorage

        try:
            loader = ConfigLoader(self.project_root)
            config = loader.load_config()
            sources = config.sources.sources  # All sources (enabled and disabled)

            storage = OAuthStorage(self.project_root)

            # Filter to OAuth sources only
            oauth_sources = [
                s
                for s in sources
                if get_source_metadata(s.type.value).get("auth_type") == AuthType.OAUTH
            ]

            if not oauth_sources:
                # No OAuth sources configured - skip check
                return

            for source in oauth_sources:
                source_type = source.type.value
                source_name = source.name

                # Check if OAuth credentials exist
                oauth_cred = storage.get(source_type)

                if not oauth_cred:
                    # OAuth source but no credentials found
                    self.results.append(
                        ValidationResult(
                            f"OAuth: {source_name}",
                            "fail",
                            f"No OAuth credentials found. Run 'dango oauth {source_type}'",
                        )
                    )
                    continue

                # Check if credentials are expired
                if oauth_cred.is_expired():
                    self.results.append(
                        ValidationResult(
                            f"OAuth: {source_name}",
                            "fail",
                            f"Token expired on {oauth_cred.expires_at.strftime('%Y-%m-%d')}. Run 'dango oauth {source_type}'",
                        )
                    )
                elif oauth_cred.is_expiring_soon(days=7):
                    # Expiring soon - warning but not failure
                    days_left = oauth_cred.days_until_expiry()
                    self.results.append(
                        ValidationResult(
                            f"OAuth: {source_name}",
                            "warn",
                            f"Token expires in {days_left} day(s) on {oauth_cred.expires_at.strftime('%Y-%m-%d')}",
                        )
                    )
                else:
                    # Valid OAuth credentials
                    if oauth_cred.expires_at:
                        days_left = oauth_cred.days_until_expiry()
                        self.results.append(
                            ValidationResult(
                                f"OAuth: {source_name}",
                                "pass",
                                f"Valid ({days_left} days until expiry)",
                            )
                        )
                    else:
                        self.results.append(
                            ValidationResult(f"OAuth: {source_name}", "pass", "Valid (no expiry)")
                        )

        except Exception as e:
            self.results.append(
                ValidationResult(
                    "OAuth Credentials", "fail", f"Error checking OAuth: {str(e)[:100]}"
                )
            )

    def _check_source_connectivity(self):
        """Test source connectivity with live API calls for OAuth sources."""
        try:
            from dango.oauth.validation import validate_all_tokens

            results = validate_all_tokens(self.project_root)

            for result in results:
                source_type = result.source_type
                if result.valid and result.error_code in ("network_error", "server_error"):
                    # Treated as valid so a sync is not blocked, but the provider never
                    # confirmed the credential: not a pass.
                    reason = (
                        "could not reach provider"
                        if result.error_code == "network_error"
                        else "provider returned a server error"
                    )
                    self.results.append(
                        ValidationResult(
                            f"Connectivity: {source_type}",
                            "warn",
                            f"API connection not checked ({reason}). Syncs are not blocked.",
                        )
                    )
                elif result.valid:
                    info = result.account_info or ""
                    self.results.append(
                        ValidationResult(
                            f"Connectivity: {source_type}",
                            "pass",
                            f"API connection OK{f' ({info})' if info else ''}",
                        )
                    )
                else:
                    self.results.append(
                        ValidationResult(
                            f"Connectivity: {source_type}",
                            "fail",
                            f"API check failed: {result.message}",
                        )
                    )

        except Exception as e:
            self.results.append(
                ValidationResult(
                    "Source Connectivity",
                    "warn",
                    f"Could not test connectivity: {str(e)[:100]}",
                )
            )

    def _check_env_vars(self):
        """Check that environment variables referenced in sources.yml are set."""
        from dango.ingestion.sources.setup_lifecycle import credential_requirements
        from dango.utils.project_env import EnvFileError, read_env

        try:
            loader = ConfigLoader(self.project_root)
            config = loader.load_config()
            sources = config.sources.sources

            # An unreadable .env is reported once, up front, whatever the sources need
            read_env(self.project_root)

            for source in sources:
                # The variable the source really uses (its own name for it, else the derived
                # default), exactly as the setup and runner paths resolve it
                for req in credential_requirements(self.project_root, source):
                    if req.kind != "env_var":
                        continue
                    self.results.append(
                        ValidationResult(
                            f"Env: {source.name}",
                            "warn",
                            f"Environment variable {req.name} not set. Sync will fail at runtime."
                            if req.detail.startswith("Set ")
                            else f"{req.detail}. Sync will fail at runtime.",
                        )
                    )

        except EnvFileError as e:
            self.results.append(ValidationResult("Env Vars", "fail", escape(str(e))))
        except Exception as e:
            self.results.append(
                ValidationResult(
                    "Env Vars",
                    "fail",
                    f"Error checking env vars: {str(e)[:100]}",
                )
            )

    def _check_scaffold(self):
        """Rows for the scaffold files init writes that no other check covers"""
        from dango.cli import scaffold

        report = scaffold.check_scaffold(self.project_root, "validate")
        problems = {p.item.path: ("warn", p.message) for p in report.missing}
        problems.update({p.item.path: ("fail", p.message) for p in report.unreadable})
        for item in scaffold.SCAFFOLD_ITEMS:
            # dbt_project.yml and profiles.yml have their own "dbt: ..." rows
            if "validate" not in item.commands or item.action in (
                scaffold.REQUIRED,
                scaffold.GENERATE,
            ):
                continue
            status, message = problems.get(item.path, ("pass", ""))
            self.results.append(ValidationResult(f"Scaffold: {item.path}", status, message))

    def _missing_profiles_problem(self):
        """The scaffold check's entry for a missing dbt/profiles.yml, or None when it is there."""
        from dango.cli import scaffold

        report = scaffold.check_scaffold(self.project_root, "validate")
        return next((p for p in report.missing if p.item.path == scaffold.PROFILES_PATH), None)

    def _check_dbt_setup(self):
        """Check if dbt is properly configured"""
        # Check dbt_project.yml
        dbt_project_yml = self.project_root / "dbt" / "dbt_project.yml"
        if dbt_project_yml.exists():
            self.results.append(ValidationResult("dbt: dbt_project.yml", "pass"))
        else:
            self.results.append(ValidationResult("dbt: dbt_project.yml", "fail", "File not found"))

        # Check profiles.yml: a git clone has none (Dango's .gitignore lists it), and `dango sync`
        # and `dango run` recreate it, so a missing one is a warning when it can be recreated
        profiles_yml = self.project_root / "dbt" / "profiles.yml"
        if profiles_yml.exists():
            self.results.append(ValidationResult("dbt: profiles.yml", "pass"))
        else:
            problem = self._missing_profiles_problem()
            if problem is None:  # gone between the two checks: report it plainly
                self.results.append(ValidationResult("dbt: profiles.yml", "fail", "File not found"))
            else:
                status = "warn" if problem.regenerable else "fail"
                self.results.append(ValidationResult("dbt: profiles.yml", status, problem.message))

        # Check if dbt models exist
        staging_dir = self.project_root / "dbt" / "models" / "staging"
        if staging_dir.exists():
            staging_models = list(staging_dir.glob("*.sql"))
            if staging_models:
                self.results.append(
                    ValidationResult(
                        "dbt: Staging models", "pass", f"{len(staging_models)} model(s) found"
                    )
                )
            else:
                self.results.append(
                    ValidationResult(
                        "dbt: Staging models",
                        "warn",
                        "No staging models found. Run 'dango sync' to auto-generate.",
                    )
                )

        # Validate dbt models by running dbt parse
        self._validate_dbt_models()

    def _validate_dbt_models(self):
        """Validate dbt models by running dbt parse"""
        from dango.transformation import _dbt_telemetry_env, _get_dbt_executable

        dbt_dir = self.project_root / "dbt"

        if not dbt_dir.exists():
            return

        if not (dbt_dir / "dbt_project.yml").is_file() or not (dbt_dir / "profiles.yml").is_file():
            problem = self._missing_profiles_problem()
            if (dbt_dir / "dbt_project.yml").is_file() and problem and problem.regenerable:
                status, text = (
                    "warn",
                    "Skipped: dbt/profiles.yml is missing. Run 'dango run' (it recreates the "
                    "file), then validate again.",
                )
            else:
                status, text = (
                    "fail",
                    "Skipped: dbt project files are missing (see the checks above).",
                )
            self.results.append(ValidationResult("dbt: Model validation", status, text))
            return

        try:
            # Run dbt parse to validate all models
            result = subprocess.run(
                [
                    _get_dbt_executable(),
                    "parse",
                    "--project-dir",
                    str(dbt_dir),
                    "--profiles-dir",
                    str(dbt_dir),
                ],
                cwd=str(self.project_root),
                capture_output=True,
                text=True,
                timeout=60,
                stdin=subprocess.DEVNULL,
                env=_dbt_telemetry_env(),
                encoding="utf-8",
                errors="replace",
            )

            if result.returncode == 0:
                # Parse successful - count model files directly for accurate count
                staging_dir = dbt_dir / "models" / "staging"
                intermediate_dir = dbt_dir / "models" / "intermediate"
                marts_dir = dbt_dir / "models" / "marts"

                model_count = 0
                for models_dir in [staging_dir, intermediate_dir, marts_dir]:
                    if models_dir.exists():
                        model_count += len(list(models_dir.glob("*.sql")))

                if model_count > 0:
                    self.results.append(
                        ValidationResult(
                            "dbt: Model validation",
                            "pass",
                            f"All {model_count} model(s) validated successfully",
                        )
                    )
                else:
                    self.results.append(
                        ValidationResult(
                            "dbt: Model validation",
                            "pass",
                            "No models to validate (run 'dango sync' to generate)",
                        )
                    )
            else:
                # Parse failed - extract error message
                error_output = result.stderr or result.stdout

                # Try to extract meaningful error
                error_lines = error_output.split("\n")
                error_msg = "Syntax errors found"

                # Look for specific error patterns
                for line in error_lines:
                    if "ERROR" in line or "Error" in line:
                        # Extract the actual error message
                        error_msg = line.strip()
                        break

                self.results.append(
                    ValidationResult(
                        "dbt: Model validation",
                        "fail",
                        f"{error_msg}. Run 'dbt parse' for details.",
                    )
                )

        except subprocess.TimeoutExpired:
            self.results.append(
                ValidationResult(
                    "dbt: Model validation",
                    "warn",
                    "Validation timed out (>60s). Models may be complex.",
                )
            )
        except FileNotFoundError:
            self.results.append(
                ValidationResult(
                    "dbt: Model validation",
                    "fail",
                    "dbt command not found. Ensure dbt is installed.",
                )
            )
        except Exception as e:
            self.results.append(
                ValidationResult(
                    "dbt: Model validation", "warn", f"Could not validate models: {str(e)[:100]}"
                )
            )

    def _check_model_sql_portability(self):
        """Warn on hardcoded DuckDB read_* calls / absolute paths in model SQL.

        Absolute paths and DuckDB ``read_csv_auto``/``read_parquet``/etc. calls
        break when models run in Metabase (Docker) or on a cloud server. Suggest
        the portable dbt seed pattern (``dango seed add`` + ``{{ ref() }}``) instead.

        Emits warning-only results (non-fatal): each offending file yields one warn.
        """
        models_dir = self.project_root / "dbt" / "models"
        if not models_dir.exists():
            return

        read_fn_re = re.compile(
            r"\bread_(csv_auto|csv|parquet|json_auto|json|ndjson_auto|ndjson)\s*\("
        )
        abs_path_re = re.compile(r"~/|/(?:Users|home|srv)/|[A-Za-z]:\\|['\"]/")

        for sql_file in sorted(models_dir.rglob("*.sql")):
            if sql_file in self._file_access_flagged:
                continue  # already reported with a clearer message
            try:
                content = sql_file.read_text(encoding="utf-8")
            except Exception:  # noqa: BLE001
                continue

            offending_lines: list[int] = []
            for lineno, raw_line in enumerate(content.splitlines(), 1):
                # Strip `--` line comments so the wizard's own guidance text
                # (which documents the seed pattern) is not flagged.
                code = raw_line.split("--", 1)[0]
                if read_fn_re.search(code) or abs_path_re.search(code):
                    offending_lines.append(lineno)

            if offending_lines:
                rel_path = sql_file.relative_to(self.project_root)
                lines_str = ", ".join(str(n) for n in offending_lines[:5])
                self.results.append(
                    ValidationResult(
                        "dbt: Model SQL portability",
                        "warn",
                        f"{rel_path} (line(s) {lines_str}) uses read_csv_auto/absolute path. "
                        "Use 'dango seed add <file>' and {{ ref('seed_name') }} instead.",
                    )
                )

    def _check_model_file_access(self):
        """Warn on human-written models/snapshots that read files or URLs.

        The web query page, MCP ``query`` and Metabase run on a connection without file
        access, so such a view builds under dbt but cannot be queried there. Warning-only.
        Jinja is ignored (``jinja="ignore"``); seeds are not scanned.
        """
        from dango.transformation.model_sql_guard import check_model_sql

        for sub in ("models", "snapshots"):
            base = self.project_root / "dbt" / sub
            if not base.exists():
                continue
            for sql_file in sorted(base.rglob("*.sql")):
                try:
                    content = sql_file.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    continue
                errors = check_model_sql(content, jinja="ignore")
                what = next((w for w in map(_file_access_subject, errors) if w), None)
                if what is None:
                    continue
                self._file_access_flagged.add(sql_file)
                rel = sql_file.relative_to(self.project_root).as_posix()
                self.results.append(
                    ValidationResult(
                        "dbt: Model file access",
                        "warn",
                        f"{rel}: reads files or URLs ({what}); this model will not be "
                        "queryable from the web query page, MCP, or Metabase. Load the file "
                        "with a local_files source and ref() it instead.",
                    )
                )

    def _check_script_paths(self):
        """Warn if any script hardcodes an absolute path instead of DANGO_PROJECT_ROOT."""
        scripts_dir = self.project_root / "scripts"
        if not scripts_dir.exists():
            return

        bad_patterns = [
            (re.compile(r"Path\.home\(\)"), "Path.home() — use DANGO_PROJECT_ROOT env var instead"),
            (
                re.compile(r"/Users/\S"),
                "hardcoded /Users/... path — use DANGO_PROJECT_ROOT env var",
            ),
            (
                re.compile(r"/home/\S"),
                "hardcoded /home/... path — use DANGO_PROJECT_ROOT env var",
            ),
            (
                re.compile(r'Path\(["\'][/~]'),
                "hardcoded absolute path in Path() — use DANGO_PROJECT_ROOT env var",
            ),
        ]

        for script in sorted(scripts_dir.rglob("*.py")):
            if script.name == "__init__.py" or script.name.startswith((".", "_")):
                continue
            try:
                content = script.read_text(encoding="utf-8")
            except OSError:
                continue
            for pattern, message in bad_patterns:
                if pattern.search(content):
                    rel = script.relative_to(scripts_dir)
                    self.results.append(
                        ValidationResult(
                            f"scripts: {rel}",
                            "warn",
                            f'{message}. Fix: PROJECT_ROOT = os.environ["DANGO_PROJECT_ROOT"]',
                        )
                    )
                    break

    def _check_database(self):
        """Check if DuckDB database exists and is accessible"""
        db_path = self.project_root / "data" / "warehouse.duckdb"

        if db_path.exists():
            try:
                import duckdb

                con = duckdb.connect(str(db_path), config={"access_mode": "read_only"})
                try:
                    # Check if database has tables across ALL schemas (not just main)
                    # Query information_schema to get all user tables
                    result = con.execute("""
                        SELECT table_schema, COUNT(*) as table_count
                        FROM information_schema.tables
                        WHERE table_schema NOT IN ('information_schema', 'pg_catalog')
                          AND table_type = 'BASE TABLE'
                          AND table_name NOT LIKE '_dlt_%'
                        GROUP BY table_schema
                    """).fetchall()
                finally:
                    con.close()

                # Count total tables and format schema summary
                total_tables = sum(row[1] for row in result)
                schema_summary = ", ".join(f"{row[0]}: {row[1]}" for row in result if row[1] > 0)

                if total_tables > 0:
                    self.results.append(
                        ValidationResult(
                            "Database: DuckDB",
                            "pass",
                            f"{total_tables} table(s) found ({schema_summary})",
                        )
                    )
                else:
                    self.results.append(
                        ValidationResult(
                            "Database: DuckDB",
                            "warn",
                            "Database is empty. Run 'dango sync' to load data.",
                        )
                    )

            except Exception as e:
                from dango.utils.duckdb_lock_text import describe_error, is_duckdb_lock_error

                detail = (
                    describe_error(e, self.project_root)
                    if is_duckdb_lock_error(e)
                    else f"Cannot open database: {str(e)[:100]}"
                )
                self.results.append(ValidationResult("Database: DuckDB", "fail", detail))
        else:
            self.results.append(
                ValidationResult(
                    "Database: DuckDB", "warn", "Database not found. Run 'dango sync' to create."
                )
            )

    def _check_dependencies(self):
        """Check if required Python packages are installed"""
        from dango.transformation import (
            _dbt_telemetry_env,
            _get_dbt_executable,
            installed_dbt_version,
        )

        required_packages = [
            ("duckdb", "DuckDB"),
            ("dlt", "dlt"),
            ("dbt.adapters.duckdb", "dbt-duckdb"),  # Module name is different from package name
            ("rich", "Rich"),
            ("click", "Click"),
            ("pydantic", "Pydantic"),
            ("jinja2", "Jinja2"),
            ("watchdog", "Watchdog"),
        ]

        for module_name, display_name in required_packages:
            try:
                spec = importlib.util.find_spec(module_name)
                if spec is not None:
                    self.results.append(ValidationResult(f"Package: {display_name}", "pass"))
                else:
                    self.results.append(
                        ValidationResult(
                            f"Package: {display_name}",
                            "fail",
                            f"Package not installed: {display_name}",
                        )
                    )
            except Exception:
                self.results.append(
                    ValidationResult(
                        f"Package: {display_name}", "fail", f"Package not installed: {display_name}"
                    )
                )

        # Check dbt CLI. `dbt --help` proves the executable starts and is purely local;
        # `dbt --version` also asks PyPI for the latest dbt versions (two requests).
        try:
            result = subprocess.run(
                [_get_dbt_executable(), "--help"],
                env=_dbt_telemetry_env(),
                capture_output=True,
                text=True,
                timeout=DBT_VERSION_TIMEOUT_SECONDS,
                encoding="utf-8",
                errors="replace",
            )
            if result.returncode == 0:
                self.results.append(ValidationResult("CLI: dbt", "pass", installed_dbt_version()))
            else:
                self.results.append(ValidationResult("CLI: dbt", "fail", "dbt command failed"))
        except FileNotFoundError:
            self.results.append(ValidationResult("CLI: dbt", "fail", "dbt not found in PATH"))
        except subprocess.TimeoutExpired:
            self.results.append(
                ValidationResult(
                    "CLI: dbt",
                    "fail",
                    f"dbt --help timed out after {DBT_VERSION_TIMEOUT_SECONDS} seconds. "
                    "A first run or a busy disk can be slow: run 'dango validate' again, and if "
                    "it persists check that dbt starts quickly in this environment.",
                )
            )
        except Exception as e:
            self.results.append(
                ValidationResult("CLI: dbt", "fail", f"Error checking dbt: {str(e)[:100]}")
            )

    def _check_permissions(self):
        """Check if directories are writable"""
        check_dirs = [
            "data",
            "dbt/models",
            ".dango",
        ]

        for dir_path in check_dirs:
            full_path = self.project_root / dir_path
            if full_path.exists():
                # Try to create a test file
                test_file = full_path / ".dango_test_write"
                try:
                    test_file.touch()
                    test_file.unlink()
                    self.results.append(ValidationResult(f"Permissions: {dir_path}", "pass"))
                except Exception:
                    self.results.append(
                        ValidationResult(
                            f"Permissions: {dir_path}", "fail", "Directory is not writable"
                        )
                    )

    def _check_tracked_secrets(self):
        """Warn if sensitive files are tracked by git."""
        git_dir = self.project_root / ".git"
        if not git_dir.is_dir():
            return  # Not a git repo — skip

        try:
            result = subprocess.run(
                ["git", "ls-files"],
                cwd=str(self.project_root),
                capture_output=True,
                text=True,
                timeout=10,
                encoding="utf-8",
                errors="replace",
            )
            if result.returncode != 0:
                return  # git command failed — skip silently

            import re

            tracked = result.stdout.strip().splitlines()
            sensitive_patterns = [
                re.compile(r"^\.dlt/secrets\.toml$"),
                re.compile(r"^\.env$"),
                re.compile(r"^\.env\.local$"),
                re.compile(r".*\.key$"),
                re.compile(r"(.*/)?cloud_key$"),
            ]

            for filepath in tracked:
                for pattern in sensitive_patterns:
                    if pattern.match(filepath):
                        self.results.append(
                            ValidationResult(
                                f"Security: {filepath}",
                                "warn",
                                f"Sensitive file tracked by git: {filepath}. "
                                f"Remove with: git rm --cached {filepath} "
                                f"&& echo '{filepath}' >> .gitignore",
                            )
                        )
                        break  # One match per file is enough

        except (subprocess.TimeoutExpired, FileNotFoundError):  # noqa: BLE001
            pass  # git not installed or timed out — skip silently

    def _check_description_completeness(self) -> None:
        """Check that dbt model and column descriptions are not placeholders."""
        models_dir = self.project_root / "dbt" / "models"
        if not models_dir.exists():
            return

        schema_files = list(models_dir.glob("**/*.yml")) + list(models_dir.glob("**/*.yaml"))
        if not schema_files:
            self.results.append(
                ValidationResult(
                    "Docs: schema YML", "warn", "No schema.yml files found in dbt/models/"
                )
            )
            return

        todo_models: list[str] = []
        todo_columns: list[str] = []
        empty_models: list[str] = []

        _TODO_PATTERNS = ("# TODO", "TODO:", "todo:", "Add description", "add description")

        for schema_file in schema_files:
            try:
                import yaml

                data = yaml.safe_load(schema_file.read_text(encoding="utf-8")) or {}
            except Exception:
                continue

            for model in data.get("models", []):
                model_name = model.get("name", "unknown")
                desc = model.get("description", "")

                if not desc or not str(desc).strip():
                    empty_models.append(model_name)
                elif any(p in str(desc) for p in _TODO_PATTERNS):
                    todo_models.append(model_name)

                for col in model.get("columns", []):
                    col_name = col.get("name", "unknown")
                    col_desc = col.get("description", "")
                    if col_desc and any(p in str(col_desc) for p in _TODO_PATTERNS):
                        todo_columns.append(f"{model_name}.{col_name}")

        total_issues = len(todo_models) + len(empty_models) + len(todo_columns)

        if total_issues == 0:
            self.results.append(
                ValidationResult(
                    "Docs: descriptions",
                    "pass",
                    f"All model descriptions complete ({len(schema_files)} schema file(s) checked)",
                )
            )
            return

        if empty_models:
            self.results.append(
                ValidationResult(
                    "Docs: empty descriptions",
                    "warn",
                    f"{len(empty_models)} model(s) have no description: {', '.join(empty_models[:5])}"
                    + (f" +{len(empty_models) - 5} more" if len(empty_models) > 5 else ""),
                )
            )

        if todo_models:
            self.results.append(
                ValidationResult(
                    "Docs: TODO descriptions",
                    "warn",
                    f"{len(todo_models)} model(s) still have placeholder descriptions: "
                    + ", ".join(todo_models[:5])
                    + (f" +{len(todo_models) - 5} more" if len(todo_models) > 5 else ""),
                )
            )

        if todo_columns:
            self.results.append(
                ValidationResult(
                    "Docs: TODO column descriptions",
                    "warn",
                    f"{len(todo_columns)} column(s) still have placeholder descriptions: "
                    + ", ".join(todo_columns[:5])
                    + (f" +{len(todo_columns) - 5} more" if len(todo_columns) > 5 else ""),
                )
            )

    def _create_summary(self) -> dict[str, Any]:
        """Create validation summary"""
        pass_count = sum(1 for r in self.results if r.status == "pass")
        warn_count = sum(1 for r in self.results if r.status == "warn")
        fail_count = sum(1 for r in self.results if r.status == "fail")

        return {
            "total": len(self.results),
            "pass": pass_count,
            "warn": warn_count,
            "fail": fail_count,
            "results": self.results,
            "is_valid": fail_count == 0,
        }

    def _display_results(self):
        """Display validation results in a table"""
        # Group by category
        categories = {}
        for result in self.results:
            category = result.name.split(":")[0] if ":" in result.name else "General"
            if category not in categories:
                categories[category] = []
            categories[category].append(result)

        # Display each category
        for category, results in categories.items():
            console.print(f"\n[bold]{category}[/bold]")

            table = Table(show_header=True, header_style="bold cyan", box=None)
            table.add_column("Check", style="white")
            table.add_column("Status", style="white")
            table.add_column("Details", style="dim")

            for result in results:
                # Status emoji and color
                if result.status == "pass":
                    status_str = "[green]✓ PASS[/green]"
                elif result.status == "warn":
                    status_str = "[yellow]⚠ WARN[/yellow]"
                else:
                    status_str = "[red]✗ FAIL[/red]"

                # Clean name (remove category prefix)
                clean_name = result.name.split(": ", 1)[1] if ": " in result.name else result.name

                table.add_row(clean_name, status_str, result.message)

            console.print(table)

            for result in results:
                if result.command:
                    console.print("To remove these files, run this from the project folder:")
                    for line in result.command.splitlines():
                        console.print(f"  {line}", markup=False, highlight=False, soft_wrap=True)

        # Overall summary
        summary = self._create_summary()

        console.print()
        if summary["is_valid"]:
            console.print(
                Panel(
                    f"[green]✓ Project is valid![/green]\n\n"
                    f"Passed: {summary['pass']}\n"
                    f"Warnings: {summary['warn']}\n"
                    f"Failed: {summary['fail']}",
                    title="Validation Summary",
                    border_style="green",
                )
            )
        else:
            console.print(
                Panel(
                    f"[red]✗ Project has issues[/red]\n\n"
                    f"Passed: {summary['pass']}\n"
                    f"Warnings: {summary['warn']}\n"
                    f"Failed: {summary['fail']}\n\n"
                    f"[dim]Fix the failed checks above and run 'dango validate' again.[/dim]",
                    title="Validation Summary",
                    border_style="red",
                )
            )


def validate_project(
    project_root: Path, *, display: bool = True, include_connectivity: bool = True
) -> dict[str, Any]:
    """
    Validate a Dango project

    Args:
        project_root: Path to project root

    Returns:
        Validation summary
    """
    validator = ProjectValidator(project_root)
    return validator.validate_all(display=display, include_connectivity=include_connectivity)
