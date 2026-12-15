"""dango/transformation/dbt_profile.py

The local dbt/profiles.yml: what `dango init` writes, and recreating it when a git clone lacks it.
"""

from __future__ import annotations

import errno
import os
import re
from pathlib import Path
from uuid import uuid4

PROFILES_RELATIVE = Path("dbt") / "profiles.yml"
DBT_PROJECT_RELATIVE = Path("dbt") / "dbt_project.yml"

# dbt's own rule for a project or profile name, and so the only names `dango init` writes
# (it turns every other character into "_" and puts "_" before a leading digit).
_PROFILE_NAME = re.compile(r"[^\d\W]\w*")  # used with fullmatch: "$" also matches before "\n"

# Errors os.link raises on a file system with no hard links (FAT, exFAT, some network shares).
_NO_HARD_LINKS = {errno.EPERM, errno.EXDEV, errno.EMLINK, errno.ENOSYS}
for _name in ("ENOTSUP", "EOPNOTSUPP"):
    if hasattr(errno, _name):
        _NO_HARD_LINKS.add(getattr(errno, _name))


def render_profiles_yml(profile_name: str) -> str:
    """The `dbt/profiles.yml` text `dango init` writes for `profile_name`.

    The DuckDB path is relative to `dbt/` (Dango runs dbt there), so the file is the same on
    every machine and in every copy of the project. No DuckDB extensions are listed: an
    extension is downloaded on first use and the first run would fail offline. The key is
    quoted: YAML reads a bare `on`, `no`, `true` or `null` as a boolean or null, and dbt then
    cannot find a profile named after a project called that. (`profile_name` never holds a
    quote: `dango init` writes letters, digits and _ only, and recreation checks it.)
    """
    return f"""# dbt Profile Configuration for DuckDB
# Connects to local DuckDB warehouse

'{profile_name}':
  target: dev
  outputs:
    dev:
      type: duckdb
      path: ../data/warehouse.duckdb
      schema: main
      threads: 4

      # Settings
      settings:
        memory_limit: 4GB
        threads: 4
"""


class ProfileNotRecreatable(Exception):
    """dbt/profiles.yml cannot be recreated; the message says why and what to do."""


def profile_name_from_project(project_root: Path) -> str:
    """The `profile:` that dbt/dbt_project.yml names, if `dango init` could have written it.

    Raises `ProfileNotRecreatable` with a message for the user otherwise.
    """
    import yaml

    path = project_root / DBT_PROJECT_RELATIVE
    where = DBT_PROJECT_RELATIVE.as_posix()
    if not path.is_file():
        raise ProfileNotRecreatable(f"{where} is missing too.")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        raise ProfileNotRecreatable(
            f"{where} cannot be read as YAML. Fix it so dbt can read it, then try again."
        ) from None
    name = data.get("profile") if isinstance(data, dict) else None
    if not isinstance(name, str) or not _PROFILE_NAME.fullmatch(name):
        raise ProfileNotRecreatable(
            f"{where} does not name a plain profile ('profile: my_project': letters, digits "
            "and _ only). Set one there, or write dbt/profiles.yml yourself, then try again."
        )
    return name


def _place(temporary: Path, path: Path) -> bool:
    """Move the finished `temporary` file to `path`; False when something is already there.

    Windows: a rename never replaces an existing file. Elsewhere a rename would, so the file is
    hard-linked into place instead, which fails on an existing file or link; on a file system
    without hard links (FAT, exFAT, some network shares) it is renamed after checking that the
    name is still free.
    """
    try:
        if os.name == "nt":
            os.rename(temporary, path)
            return True
        try:
            os.link(temporary, path)
            return True
        except OSError as exc:
            if isinstance(exc, FileExistsError) or exc.errno not in _NO_HARD_LINKS:
                raise
        if os.path.lexists(path):
            return False
        os.rename(temporary, path)
        return True
    except FileExistsError:
        return False


def _create_new(path: Path, text: str) -> bool:
    """Write `text` to `path` as a new file in one step; False when `path` already exists.

    The text goes to a temporary file in the same folder first (flushed and fsynced), so a kill
    never leaves a half-written file at `path`, and an existing file is never replaced.
    """
    if os.path.lexists(path):
        return False
    temporary = path.parent / f".{path.name}.{uuid4().hex}.tmp"
    try:
        with open(temporary, "x", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        return _place(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def ensure_profiles_yml(project_root: Path) -> bool:
    """Recreate a missing dbt/profiles.yml exactly as `dango init` writes it; True if written.

    Dango's .gitignore keeps the file out of version control, so a git clone has none. It holds
    no user content: its only project-specific value is the profile name, read from
    dbt/dbt_project.yml. Does nothing when the file (or anything else, such as a link) is
    already there or the dbt folder is missing.

    Raises:
        ProfileNotRecreatable: dbt/dbt_project.yml does not name a profile Dango can write.
        OSError: The file could not be written (read-only folder, full disk, ...).
    """
    path = project_root / PROFILES_RELATIVE
    if os.path.lexists(path) or not path.parent.is_dir():
        return False
    name = profile_name_from_project(project_root)
    return _create_new(path, render_profiles_yml(name))


def ensure_profiles_quietly(project_root: Path) -> None:
    """`ensure_profiles_yml` for callers that start dbt right after: never raises.

    When the file cannot be recreated, dbt reports the missing profile itself, as it did before.
    """
    try:
        ensure_profiles_yml(project_root)
    except (ProfileNotRecreatable, OSError):
        pass
