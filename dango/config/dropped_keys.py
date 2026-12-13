"""dango/config/dropped_keys.py

Which settings of a config file a Dango save would drop because Dango's models do not know them.

`project.yml` and `sources.yml` are rewritten from Dango's models (the setup wizard, `source add`,
`remove`, `enable`, rename). A key the models do not know (a typo, a note, a setting of a newer
Dango) is not in the new text. `ConfigLoader` passes the keys found here to the comment copy
(`comment_backup.keep_comment_copy`), which saves the file first. A key Dango knows and removes on
purpose (a removed source, an unset option) is not listed. Pure functions; Windows, macOS, Linux.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml
from pydantic import AliasChoices, BaseModel

__all__ = [
    "dropped_unknown_keys",
    "key_paths",
    "known_project_data",
    "known_sources_data",
    "unknown_keys_dropped_from",
]


def _item_label(item: Any, index: int) -> str:
    """A list item is named by its `name` (sources move when one is removed), else by position."""
    if isinstance(item, dict) and isinstance(item.get("name"), str):
        return f"[{item['name']}]"
    return f"[{index}]"


def key_paths(data: Any, prefix: str = "") -> set[str]:
    """Every mapping key in *data*, as a dotted path (`sources[orders].local_files.directory`)."""
    found: set[str] = set()
    if isinstance(data, dict):
        for key, value in data.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            found.add(path)
            found |= key_paths(value, path)
    elif isinstance(data, list):
        for index, item in enumerate(data):
            found |= key_paths(item, prefix + _item_label(item, index))
    return found


def dropped_unknown_keys(old: Any, known: Any, new: Any) -> list[str]:
    """Paths in *old* that *known* (old as Dango's models read it) lacks and *new* lacks too.

    A key inside a dropped key is not listed separately.
    """
    gone = (key_paths(old) - key_paths(known)) - key_paths(new)
    return sorted(
        path
        for path in gone
        if not any(path.startswith((f"{other}.", f"{other}[")) for other in gone)
    )


def unknown_keys_dropped_from(
    path: Path, read_known: Callable[[dict[str, Any]], dict[str, Any]], new: dict[str, Any]
) -> list[str]:
    """The keys of the file at *path* that saving *new* drops and *read_known* does not keep.

    *read_known* maps the file's data to what Dango's models make of it (raise if it cannot: then
    every key that *new* lacks counts). Empty when the file is missing or is not a YAML mapping.
    """
    try:
        old = yaml.safe_load(path.read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError, yaml.YAMLError):
        return []
    if not isinstance(old, dict):
        return []
    try:
        known = read_known(old)
    except Exception:
        known = {}
    return dropped_unknown_keys(old, known, new)


def known_project_data(data: dict[str, Any]) -> dict[str, Any]:
    """project.yml as Dango's models read it: the four sections it knows, each as its model keeps it.

    A section the models refuse counts as unknown, so its keys are listed when a save drops them.
    """
    from .models import ApiConfig, AuthConfig, PlatformSettings, ProjectContext

    known: dict[str, Any] = {}
    for section, model in (
        ("project", ProjectContext),
        ("platform", PlatformSettings),
        ("auth", AuthConfig),
        ("api", ApiConfig),
    ):
        value = data.get(section)
        if value is None:
            continue
        try:
            known[section] = _dump_known(model(**value), value)
        except Exception:
            known[section] = {}
    return known


def known_sources_data(data: dict[str, Any]) -> dict[str, Any]:
    """sources.yml as Dango's models read it."""
    from .models import SourcesConfig

    return _dump_known(SourcesConfig(**data), data)


def _dump_known(model: BaseModel, raw: Any) -> dict[str, Any]:
    """*model* (read from the file data *raw*) as a dict, with a field's validation alias (Slack's
    `token_env`, `channels`) listed beside its name when the file's value under the alias is the
    one the field keeps. With both spellings and different values, the alias's value is dropped,
    so the alias stays unknown and the save copies the file first."""
    dumped: dict[str, Any] = model.model_dump(mode="json", exclude_none=False)
    _add_alias_keys(model, dumped, raw)
    return dumped


def _add_alias_keys(model: Any, dumped: Any, raw: Any) -> None:
    if isinstance(model, BaseModel) and isinstance(dumped, dict):
        raw_map = raw if isinstance(raw, dict) else {}
        for name, field in type(model).model_fields.items():
            if name not in dumped:
                continue
            alias = field.validation_alias
            choices: list[Any] = list(alias.choices) if isinstance(alias, AliasChoices) else [alias]
            names = [c for c in choices if isinstance(c, str) and c != name]
            for choice in names:
                if choice in raw_map and choice not in dumped and raw_map[choice] == dumped[name]:
                    dumped[choice] = dumped[name]
            # the value the model read: the field name, else the first alias the file has
            source = next((key for key in [name, *names] if key in raw_map), name)
            _add_alias_keys(getattr(model, name, None), dumped[name], raw_map.get(source))
    elif isinstance(model, list) and isinstance(dumped, list):
        raw_list = raw if isinstance(raw, list) else []
        for index, (item, item_dump) in enumerate(zip(model, dumped, strict=False)):
            _add_alias_keys(item, item_dump, raw_list[index] if index < len(raw_list) else None)
    elif isinstance(model, dict) and isinstance(dumped, dict):
        raw_map = raw if isinstance(raw, dict) else {}
        for key, value in model.items():
            if key in dumped:
                _add_alias_keys(value, dumped[key], raw_map.get(key))
