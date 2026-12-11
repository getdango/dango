"""scripts/check_stale_ignores.py

Report entries in the pip-audit ignore list that no longer match any advisory.
Runs pip-audit without the ignores. An entry nothing reports is usually a sign
that a fixed release is now installed, so the entry should be removed (exit 1).
Used by the weekly audit only, so it never blocks a pull request.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from check_audit_ignores import DEFAULT_PATH, parse_entries


def reported_ids(output: str) -> set[str]:
    """Return every advisory id and alias in `pip-audit -f json` output."""
    found: set[str] = set()
    for dependency in json.loads(output)["dependencies"]:
        for vuln in dependency.get("vulns", []):
            found.add(vuln["id"])
            found.update(vuln.get("aliases", []))
    return found


def run_audit() -> str:
    """Run pip-audit with no ignores. It exits non-zero when it finds anything."""
    result = subprocess.run(["pip-audit", "-f", "json"], capture_output=True, text=True)
    if not result.stdout.strip():
        raise ValueError(f"pip-audit produced no report: {result.stderr.strip()}")
    return result.stdout


def main(argv: list[str] | None = None) -> int:
    """Return 0 when every ignored advisory is still reported."""
    args = sys.argv[1:] if argv is None else argv
    path = Path(args[0]) if args else DEFAULT_PATH
    try:
        entries = parse_entries(path.read_text(encoding="utf-8"))
        found = reported_ids(run_audit())
    except (OSError, ValueError, KeyError) as exc:
        print(f"could not check for stale ignores: {exc}", file=sys.stderr)
        return 1

    stale = [vuln_id for vuln_id, _ in entries if vuln_id not in found]
    for vuln_id in stale:
        print(
            f"{vuln_id}: no longer reported (a fix is probably installed; remove it from {path})",
            file=sys.stderr,
        )
    return 1 if stale else 0


if __name__ == "__main__":
    sys.exit(main())
