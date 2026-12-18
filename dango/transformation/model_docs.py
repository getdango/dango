"""dango/transformation/model_docs.py

schema.yml helpers for dbt models: locate, upsert and remove a model's docs entry while preserving every other key.
"""

import copy
from pathlib import Path
from typing import Any

import yaml

from dango.config.comment_backup import keep_comment_copy
from dango.config.transaction import config_transaction, write_config_text
from dango.transformation.model_common import ModelServiceError
from dango.utils.atomic_files import write_bytes_atomic
from dango.utils.yaml_errors import yaml_error_text


def _err(errors: list[str]) -> Exception:
    return ModelServiceError(errors)


def _load_yaml(path: Path) -> dict[str, Any]:
    """Load a yml file as a dict; invalid YAML or a non-mapping raises ModelServiceError."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except UnicodeDecodeError as e:
        raise _err([f"{path.name} is not valid UTF-8; re-save it as UTF-8"]) from e
    except (yaml.YAMLError, OSError) as e:
        # yaml_error_text, not str(e): the text must not quote the line (it can hold a secret)
        raise _err([f"{path.name} is not valid YAML: {yaml_error_text(e)}"]) from e
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise _err([f"{path.name} must contain a YAML mapping at the top level"])
    return data


def _model_entries(data: dict[str, Any]) -> list[dict[str, Any]]:
    models = data.get("models")
    if not isinstance(models, list):
        return []
    return [m for m in models if isinstance(m, dict)]


def locate_model_docs(project_root: Path, model_name: str) -> Path | None:
    """Return the yml file under dbt/models/ whose ``models:`` list holds model_name.

    Two files holding the same model is an error (dbt rejects duplicate patches).
    Files that are not valid YAML are skipped here; they surface when edited.
    """
    models_dir = project_root / "dbt" / "models"
    if not models_dir.exists():
        return None
    found: list[Path] = []
    for pattern in ("*.yml", "*.yaml"):
        for path in sorted(models_dir.rglob(pattern)):
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8"))
            except (yaml.YAMLError, OSError, UnicodeDecodeError):
                continue
            if isinstance(data, dict) and any(
                m.get("name") == model_name for m in _model_entries(data)
            ):
                found.append(path)
    if len(found) > 1:
        names = ", ".join(str(p.relative_to(project_root)) for p in found)
        raise _err([f"Model '{model_name}' is documented in multiple files: {names}"])
    return found[0] if found else None


def default_docs_path(project_root: Path, layer: str, model_name: str) -> Path:
    """Where a model's docs go when no yml holds it yet."""
    models_dir = project_root / "dbt" / "models"
    if layer == "staging" and model_name.startswith("stg_"):
        source = model_name[len("stg_") :].split("__", 1)[0]
        return models_dir / "staging" / f"stg_{source}.yml"
    return models_dir / layer / "schema.yml"


def resolve_docs_path(project_root: Path, layer: str, model_name: str) -> Path:
    """Existing docs file for the model, else the default location."""
    return locate_model_docs(project_root, model_name) or default_docs_path(
        project_root, layer, model_name
    )


def _write_yaml(path: Path, data: dict[str, Any]) -> None:
    """Write a docs file through the config transaction (callers hold it from their read)."""
    root = next((p for p in path.parents if (p / ".dango").is_dir()), path.parent)
    text = yaml.dump(data, default_flow_style=False, sort_keys=False, allow_unicode=True)
    write_config_text(root, path, text)


def validate_column_entries(
    columns: list[dict[str, Any]] | None, description: str | None = None
) -> None:
    """Reject malformed column entries and Jinja/SQL-bearing docs (see model_docs_guard)."""
    from dango.transformation.model_docs_guard import check_docs_input

    for col in columns or []:
        if not isinstance(col, dict) or not col.get("name"):
            raise _err(["every column entry must be a mapping with a 'name'"])
        if "tests" in col and "data_tests" in col:
            raise _err([f"column '{col['name']}': pass either 'data_tests' or 'tests', not both"])
    errors = check_docs_input(description, columns)
    if errors:
        raise _err(errors)


def merge_column_docs(entry: dict[str, Any], columns: list[dict[str, Any]]) -> None:
    """Merge column entries into ``entry["columns"]`` by name (supplied keys override)."""
    existing = entry.get("columns")
    existing = existing if isinstance(existing, list) else []
    for col in columns:
        target = next(
            (c for c in existing if isinstance(c, dict) and c.get("name") == col["name"]), None
        )
        if target is None:
            existing.append(dict(col))
        else:
            if "data_tests" in col or "tests" in col:  # dbt rejects both keys on one column
                target.pop("tests", None)
                target.pop("data_tests", None)
            target.update(col)
    entry["columns"] = existing


def upsert_model_docs(
    project_root: Path,
    layer: str,
    model_name: str,
    *,
    description: str | None = None,
    columns: list[dict[str, Any]] | None = None,
) -> str | None:
    """Set a model's description and merge column docs; preserve everything else.

    Returns the project-relative path if the file changed, else None.
    """
    validate_column_entries(columns, description)

    with config_transaction(project_root):  # read, change and write the docs file as one step
        return _upsert_locked(project_root, layer, model_name, description, columns)


def _upsert_locked(
    project_root: Path,
    layer: str,
    model_name: str,
    description: str | None,
    columns: list[dict[str, Any]] | None,
) -> str | None:
    """The read-change-write of ``upsert_model_docs`` (the caller holds the config lock)."""
    path = resolve_docs_path(project_root, layer, model_name)
    existed = path.exists()
    data = _load_yaml(path) if existed else {"version": 2, "models": []}
    original = copy.deepcopy(data) if existed else None
    data.setdefault("version", 2)
    if not isinstance(data.get("models"), list):
        data["models"] = []

    entry = next((m for m in _model_entries(data) if m.get("name") == model_name), None)
    if entry is None:
        entry = {"name": model_name}
        data["models"].append(entry)
    if description is not None:
        entry["description"] = description
    if columns:
        merge_column_docs(entry, columns)

    if existed and data == original:
        return None
    _write_yaml(path, data)
    return str(path.relative_to(project_root))


def remove_model_docs(project_root: Path, layer: str, model_name: str) -> str | None:
    """Remove a model's docs entry, preserving everything else.

    The file is deleted only when no models and no other top-level keys remain.
    Returns the project-relative path if changed.
    """
    with config_transaction(project_root):
        path = locate_model_docs(project_root, model_name)
        if path is None:
            return None
        data = _load_yaml(path)
        models = data["models"]
        data["models"] = [
            m for m in models if not (isinstance(m, dict) and m.get("name") == model_name)
        ]
        rel = str(path.relative_to(project_root))
        if not data["models"] and set(data) <= {"version", "models"}:
            keep_comment_copy(path, "")
            path.unlink()
        else:
            _write_yaml(path, data)
        return rel


class DocsMemo:
    """One model's docs entry as it was before a change, so only that entry can be put back.

    A failed ``update_model`` / ``remove_model`` must not write the whole docs file back: the
    file holds every model of the layer, and another call may have saved its own entry in
    the meantime (``dbt parse`` runs for seconds, outside the config lock).

    ``note_written()`` (called under the lock, right after the change) records what this call
    left in the file. ``restore()`` then
    - leaves the model's entry alone if it no longer matches that (another call changed it),
    - writes the original bytes back when the file still matches it exactly (comments and
      formatting come back), and
    - otherwise puts back this model's entry only.
    """

    def __init__(self, project_root: Path, layer: str, model_name: str) -> None:
        self.project_root = project_root
        self.model_name = model_name
        self._noted = False
        self._written_entry: dict[str, Any] | None = None
        self._written_data: dict[str, Any] | None = None
        with config_transaction(project_root):
            self.path = resolve_docs_path(project_root, layer, model_name)
            self.file_existed = self.path.exists()
            self.raw = self.path.read_bytes() if self.file_existed else None
            self.entry = self._entry_in(_load_yaml(self.path)) if self.file_existed else None

    def _entry_in(self, data: dict[str, Any]) -> dict[str, Any] | None:
        found = next((m for m in _model_entries(data) if m.get("name") == self.model_name), None)
        return copy.deepcopy(found)

    def note_written(self) -> None:
        """Remember what the file holds now (call under the config lock, after the change)."""
        self._noted = True
        self._written_data = _load_yaml(self.path) if self.path.exists() else None
        self._written_entry = self._entry_in(self._written_data) if self._written_data else None

    def restore(self) -> bool:
        """Undo this call's change to the docs; False if another call changed the entry since."""
        with config_transaction(self.project_root):
            exists = self.path.exists()
            current = _load_yaml(self.path) if exists else None
            if self._noted:
                if (self._entry_in(current) if current else None) != self._written_entry:
                    return False  # another call changed this model's entry: it is theirs now
                if current == self._written_data and self.raw is not None:
                    if not exists or self.path.read_bytes() != self.raw:
                        write_bytes_atomic(self.path, self.raw)  # nobody else wrote: as it was
                    return True
            if not exists and self.entry is None:
                return True
            data = current if current is not None else {"version": 2, "models": []}
            original = copy.deepcopy(data)
            models = data.get("models")
            models = models if isinstance(models, list) else []
            kept = [
                m for m in models if not (isinstance(m, dict) and m.get("name") == self.model_name)
            ]
            if self.entry is not None:
                position = next(
                    (
                        i
                        for i, m in enumerate(models)
                        if isinstance(m, dict) and m.get("name") == self.model_name
                    ),
                    len(kept),
                )
                kept.insert(min(position, len(kept)), copy.deepcopy(self.entry))
            data["models"] = kept
            if not self.file_existed and not kept and set(data) <= {"version", "models"}:
                keep_comment_copy(self.path, "")  # the file is new and nothing else is in it
                self.path.unlink()
            elif data != original or not exists:
                _write_yaml(self.path, data)
            return True
