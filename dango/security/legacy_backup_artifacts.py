"""dango/security/legacy_backup_artifacts.py

Safe discovery of local artifacts that may predate protected backups.
"""

from __future__ import annotations

import re
from pathlib import Path

# What Dango itself writes to .dango/backups, none of which holds an unprotected Metabase
# administrator password: a folder made by `dango upgrade`, an archive made by `dango backup
# restore` (named with a random part, so two restores never share a name), that archive while
# it is still being written, the files `dango init --force` replaced and the replaced SSH
# keys. These can be the only copy of what they hold. The comment copies count as Dango's
# too (see `_unknown_entries`).
_OWN_COPIES = (
    re.compile(r"pre-upgrade-\d{8}T\d{6}Z(-[0-9a-f]{6})?"),
    re.compile(r"pre-restore-\d{8}-\d{6}-[a-z0-9_]{8}\.tar\.gz(\.\d+\.part|\.part)?"),
    re.compile(r"init-force-\d{8}T\d{6}Z(-[0-9a-f]{6})?"),
    re.compile(r"ssh-keys"),
)


def find_legacy_backup_artifacts(project_root: Path) -> list[Path]:
    """Return local backup artifact paths without reading their contents.

    The paths are only candidates: callers must describe them as potentially
    legacy and must not infer that any particular archive contains a secret.
    """
    root = Path(project_root)
    candidates: list[Path] = []
    local_backup_dir = root / ".dango" / "backups"
    if local_backup_dir.exists():
        candidates.extend(_unknown_entries(local_backup_dir))
    candidates.extend(sorted(root.glob("dango-backup-*")))
    return candidates


def _is_own_copy(name: str) -> bool:
    return any(pattern.fullmatch(name) for pattern in _OWN_COPIES)


def _unknown_entries(backup_dir: Path) -> list[Path]:
    """What to report for ``.dango/backups``: nothing when Dango made everything in it (the
    comment copies count as Dango's), the folder when it is empty or holds none of Dango's
    other copies, else only the entries that are not Dango's own, so a warning never names
    one of those copies."""
    try:
        entries = sorted(backup_dir.iterdir())
    except OSError:
        return [backup_dir]
    own = [entry for entry in entries if _is_own_copy(entry.name)]
    unknown = [entry for entry in entries if entry.name != "comments" and entry not in own]
    if not unknown:
        return [] if entries else [backup_dir]
    return unknown if own else [backup_dir]


def legacy_backup_artifact_warning(project_root: Path) -> str | None:
    """Return non-secret guidance for local artifacts that may predate 1.0.10."""
    artifacts = find_legacy_backup_artifacts(project_root)
    if not artifacts:
        return None
    rendered = ", ".join(str(path) for path in artifacts)
    return (
        f"Found {len(artifacts)} local backup artifact(s) that may predate protected "
        f"Metabase metadata: {rendered}. Restrict access or remove them manually; "
        "Dango did not inspect or delete them."
    )
