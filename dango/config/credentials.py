"""dango/config/credentials.py

This module handles loading and saving credentials for dlt sources, supporting both .dlt/ directory (dlt-native) and .env file (legacy) formats.
"""

from pathlib import Path
from typing import Any

import toml
from rich.console import Console

from dango.config.transaction import config_transaction, write_config_text
from dango.error_format import format_structured_error
from dango.exceptions import ConfigError
from dango.utils.atomic_files import write_text_atomic
from dango.utils.private_files import write_private_text

console = Console()


def _not_toml_error(label: str, cause: Exception) -> ConfigError:
    """Error for a .dlt TOML file with a syntax error (nothing is read or replaced).

    Only the position is kept: the parser's message can quote lines of the file.
    """
    line, column = getattr(cause, "lineno", None), getattr(cause, "colno", None)
    where = type(cause).__name__ if line is None else f"line {line}, column {column}"
    return ConfigError(
        f"{label} is not valid TOML ({where}); fix it by hand (the file was left unchanged)",
        user_message=format_structured_error(
            what_failed=f"Cannot read {label}: the file is not valid TOML",
            causes=[f"Syntax error: {where}"],
            suggested_fix="Fix the syntax error in your editor and try again",
        ),
    )


def _not_utf8_error(label: str) -> ConfigError:
    """Error for a .dlt TOML file that is not valid UTF-8 (nothing is read or replaced)."""
    return ConfigError(
        f"{label} is not valid UTF-8; re-save it as UTF-8 (the file was left unchanged)",
        user_message=format_structured_error(
            what_failed=f"Cannot read {label}: the file is not valid UTF-8",
            causes=["The file was saved in another encoding (for example Windows cp1252)"],
            suggested_fix="Re-save the file as UTF-8 in your editor and try again",
        ),
    )


SENSITIVE_ARTIFACT_GITIGNORE_PATTERNS = (
    ".dango/backups/",
    "dango-backup-*",
    ".dango/metabase.yml*",
    ".dango/credentials",
    ".dlt/.encryption_key",
    ".env*.backup",
    ".env*.tmp",
    ".dlt/secrets.toml.*.tmp",
    ".dlt/*.tmp",
)


def ensure_sensitive_artifact_gitignores(project_root: Path) -> bool:
    """Add Dango's credential-artifact ignore patterns without rewriting a file.

    Returns ``True`` only when the project's ``.gitignore`` changes.  This is
    intentionally additive: it neither interprets nor modifies any existing
    ignore rules or archive contents.
    """
    gitignore_path = Path(project_root) / ".gitignore"
    existing = gitignore_path.read_text(encoding="utf-8") if gitignore_path.exists() else ""
    existing_lines = existing.splitlines()
    missing_patterns = [
        pattern
        for pattern in SENSITIVE_ARTIFACT_GITIGNORE_PATTERNS
        if pattern not in existing_lines
    ]

    if not missing_patterns:
        return False

    section_header = "# Dango sensitive artifacts"
    if section_header in existing_lines:
        addition = "\n".join(missing_patterns) + "\n"
    else:
        addition = "\n".join((section_header, *missing_patterns)) + "\n"

    if existing and not existing.endswith("\n"):
        existing += "\n"

    write_text_atomic(gitignore_path, existing + addition)
    return True


class CredentialManager:
    """
    Manages credentials for dlt sources

    Supports both .dlt/ directory (dlt-native) and .env file formats.
    """

    def __init__(self, project_root: Path):
        """
        Initialize credential manager

        Args:
            project_root: Path to dango project root
        """
        self.project_root = Path(project_root)
        self.dlt_dir = self.project_root / ".dlt"
        self.secrets_file = self.dlt_dir / "secrets.toml"
        self.config_file = self.dlt_dir / "config.toml"
        self.env_file = self.project_root / ".env"

    def init_dlt_directory(self) -> None:
        """
        Initialize .dlt/ directory with template files

        Creates:
        - .dlt/secrets.toml (empty, gitignored)
        - .dlt/config.toml (empty, can be committed)
        """
        # Create .dlt directory if it doesn't exist
        self.dlt_dir.mkdir(exist_ok=True)

        # Create secrets.toml if it doesn't exist (checked again under the lock, so a file another
        # command saved in between is never overwritten with the template)
        with config_transaction(self.project_root):
            self._create_templates()

        # Ensure .gitignore includes .dlt/secrets.toml
        self._update_gitignore()

    def _create_templates(self) -> None:
        """Write the secrets.toml and config.toml templates that are missing."""
        if not self.secrets_file.exists():
            secrets_template = """# dlt secrets configuration
# This file contains sensitive credentials and is gitignored
#
# Example structure:
# [sources.google_ads]
# [sources.google_ads.credentials]
# client_id = "your-client-id"
# client_secret = "your-client-secret"
# refresh_token = "your-refresh-token"
#
# [sources.facebook_ads]
# access_token = "your-long-lived-token"
# account_id = "act_123456789"
"""
            write_private_text(self.secrets_file, secrets_template)
            console.print(f"[dim]Created {self.secrets_file.relative_to(self.project_root)}[/dim]")

        # Create config.toml if it doesn't exist
        if not self.config_file.exists():
            config_template = """# dlt configuration
# This file contains non-sensitive parameters
# Can be safely committed to git

# Clean up staging tables after successful load
[load]
truncate_staging_dataset = true

# Example source configuration:
# [sources.google_ads]
# start_date = "2024-01-01"
#
# [sources.facebook_ads]
# start_date = "2024-01-01"
"""
            write_config_text(
                self.project_root, self.config_file, config_template, comment_copy=False
            )
            console.print(f"[dim]Created {self.config_file.relative_to(self.project_root)}[/dim]")

    def _update_gitignore(self) -> None:
        """
        Ensure .gitignore includes .dlt/secrets.toml
        """
        gitignore_path = self.project_root / ".gitignore"
        dlt_ignore_patterns = [
            ".dlt/secrets.toml",
            ".dlt/*.db",
        ]

        # Read existing .gitignore
        existing_lines = []
        if gitignore_path.exists():
            existing_lines = gitignore_path.read_text(encoding="utf-8").splitlines()

        # Check which patterns are missing
        missing_patterns = []
        for pattern in dlt_ignore_patterns:
            if pattern not in existing_lines:
                missing_patterns.append(pattern)

        # Add missing patterns
        if missing_patterns:
            with open(gitignore_path, "a", encoding="utf-8", newline="\n") as f:
                if existing_lines and not existing_lines[-1].strip():
                    # .gitignore exists but doesn't end with newline
                    pass
                elif existing_lines:
                    # Add blank line before our section
                    f.write("\n")

                f.write("# dlt credentials (sensitive)\n")
                for pattern in missing_patterns:
                    f.write(f"{pattern}\n")

            console.print("[dim]Updated .gitignore with .dlt/ exclusions[/dim]")

    def load_secrets(self) -> dict[str, Any]:
        """
        Load secrets from .dlt/secrets.toml

        Returns:
            Dictionary with secrets structure
        """
        if not self.secrets_file.exists():
            return {}

        try:
            with open(self.secrets_file, encoding="utf-8") as f:
                secrets: dict[str, Any] = toml.load(f)
            return secrets
        except UnicodeDecodeError as e:
            # Returning {} here would let a later save drop every other credential.
            raise _not_utf8_error(".dlt/secrets.toml") from e
        except (toml.TomlDecodeError, IndexError) as e:
            raise _not_toml_error(".dlt/secrets.toml", e) from None
        except Exception as e:
            console.print(f"[yellow]Warning: Could not load .dlt/secrets.toml: {e}[/yellow]")
            return {}

    def load_config(self) -> dict[str, Any]:
        """
        Load configuration from .dlt/config.toml

        Returns:
            Dictionary with config structure
        """
        if not self.config_file.exists():
            return {}

        try:
            with open(self.config_file, encoding="utf-8") as f:
                config: dict[str, Any] = toml.load(f)
            return config
        except UnicodeDecodeError as e:
            # Returning {} here would let a later save drop every other credential.
            raise _not_utf8_error(".dlt/config.toml") from e
        except (toml.TomlDecodeError, IndexError) as e:
            raise _not_toml_error(".dlt/config.toml", e) from None
        except Exception as e:
            console.print(f"[yellow]Warning: Could not load .dlt/config.toml: {e}[/yellow]")
            return {}

    def save_secrets(self, secrets: dict[str, Any], merge: bool = True) -> None:
        """
        Save secrets to .dlt/secrets.toml

        Args:
            secrets: Dictionary of secrets to save
            merge: If True, merge with existing secrets. If False, overwrite completely.
        """
        # Read, merge and write with no other change in between
        with config_transaction(self.project_root):
            if merge and self.secrets_file.exists():
                merged = self._deep_merge(self.load_secrets(), secrets)
            else:
                merged = secrets
            write_config_text(
                self.project_root, self.secrets_file, toml.dumps(merged), private=True
            )

        console.print("[green]✓[/green] Saved credentials to .dlt/secrets.toml")

    def save_config(self, config: dict[str, Any], merge: bool = True) -> None:
        """
        Save configuration to .dlt/config.toml

        Args:
            config: Dictionary of config to save
            merge: If True, merge with existing config. If False, overwrite completely.
        """
        # Read, merge and write with no other change in between
        with config_transaction(self.project_root):
            if merge and self.config_file.exists():
                merged = self._deep_merge(self.load_config(), config)
            else:
                merged = config
            write_config_text(self.project_root, self.config_file, toml.dumps(merged))

        console.print("[green]✓[/green] Saved config to .dlt/config.toml")

    def _deep_merge(self, base: dict[str, Any], update: dict[str, Any]) -> dict[str, Any]:
        """
        Deep merge two dictionaries

        Args:
            base: Base dictionary
            update: Dictionary to merge into base

        Returns:
            Merged dictionary
        """
        result = base.copy()

        for key, value in update.items():
            if key in result and isinstance(result[key], dict) and isinstance(value, dict):
                result[key] = self._deep_merge(result[key], value)
            else:
                result[key] = value

        return result

    def get_source_credentials(self, source_name: str) -> dict[str, Any] | None:
        """
        Get credentials for a specific source

        Checks in order:
        1. .dlt/secrets.toml under sources.<source_name>
        2. .env file (for backward compatibility)

        Args:
            source_name: Name of the source (e.g., "google_ads", "facebook_ads")

        Returns:
            Dictionary of credentials or None if not found
        """
        # Check .dlt/secrets.toml first
        secrets = self.load_secrets()
        if "sources" in secrets and source_name in secrets["sources"]:
            result: dict[str, Any] = secrets["sources"][source_name]
            return result

        # Fallback to .env file
        # This is for backward compatibility with existing .env-based setup
        # Each source type has its own .env variable mapping
        return None

    def has_credentials(self, source_name: str) -> bool:
        """
        Check if credentials exist for a source

        Args:
            source_name: Name of the source

        Returns:
            True if credentials exist, False otherwise
        """
        return self.get_source_credentials(source_name) is not None

    def delete_source_credentials(self, source_name: str) -> bool:
        """
        Delete credentials for a specific source

        Args:
            source_name: Name of the source

        Returns:
            True if credentials were deleted, False if not found
        """
        secrets = self.load_secrets()

        if "sources" not in secrets or source_name not in secrets["sources"]:
            return False

        # Remove the source
        del secrets["sources"][source_name]

        # If sources is now empty, remove it
        if not secrets["sources"]:
            del secrets["sources"]

        # Save updated secrets
        self.save_secrets(secrets, merge=False)

        console.print(f"[green]✓[/green] Deleted credentials for {source_name}")
        return True

    def list_configured_sources(self) -> list[str]:
        """
        List all sources with configured credentials

        Returns:
            List of source names
        """
        secrets = self.load_secrets()

        if "sources" not in secrets:
            return []

        return list(secrets["sources"].keys())


def init_dlt_directory(project_root: Path) -> None:
    """
    Initialize .dlt/ directory for a project

    Args:
        project_root: Path to project root
    """
    manager = CredentialManager(project_root)
    manager.init_dlt_directory()
