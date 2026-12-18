"""dango/ingestion/sources/setup_removal_scan.py

What `remove_source` reports or removes next to the sources.yml entry: matching .env names, models
that read the source, monitors on it.
"""

from pathlib import Path

from dango.ingestion.sources.kept_data import owned_staging


def _env_vars_matching(project_root: Path, name: str, other_names: list[str]) -> list[str]:
    """Names (never values) of .env vars for this source, minus longer-named sources' vars."""
    env_file = project_root / ".env"
    if not env_file.exists():
        return []
    from dango.utils.env_file import parse_env_file
    from dango.utils.project_env import read_env_text

    def token(n: str) -> str:
        """Env var prefix for a source name."""
        return n.upper().replace("-", "_")

    def belongs(var: str, n: str) -> bool:
        """True if var is named for source n."""
        return var.startswith(token(n) + "_") or var == token(n)

    longer = [o for o in other_names if o.startswith(f"{name}_")]
    return [
        k
        for k in parse_env_file(read_env_text(env_file))
        if belongs(k, name) and not any(belongs(k, o) for o in longer)
    ]


def _downstream_models(project_root: Path, name: str, other_names: list[str]) -> list[str]:
    from dango.transformation.model_common import CUSTOM_MODEL_LAYERS, iter_model_files
    from dango.transformation.model_sql import extract_refs

    found: list[str] = []
    for path, layer in iter_model_files(project_root):
        if layer not in CUSTOM_MODEL_LAYERS:
            continue
        try:
            refs, sources = extract_refs(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            continue  # unreadable model file: cannot be shown to depend on the source
        if any(owned_staging(r, name, other_names) for r in refs) or any(
            s.split(".")[0] == name for s in sources
        ):
            found.append(f"{layer}.{path.stem}")
    return found


def _source_monitors(project_root: Path, name: str, other_names: list[str]) -> list[str]:
    """Monitors on raw_{name}.<t> or staging.stg_{name}__<x> (how add_analysis_monitors writes)."""
    from dango.analysis.config import load_monitors_config

    out: list[str] = []
    for m in load_monitors_config(project_root).monitors:
        schema, _, table = m.source_table.partition(".")
        if schema == f"raw_{name}" or (
            schema == "staging" and owned_staging(table, name, other_names)
        ):
            out.append(m.name)
    return out
