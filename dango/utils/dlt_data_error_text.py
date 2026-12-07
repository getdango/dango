"""dango/utils/dlt_data_error_text.py

Text for the dlt errors that quote a row's values, put together without any of those values.

Level 0 module (standard library only). dlt's schema-contract error (`DataValidationError`) ends
with "Offending data item:" and the row's key values, and its coercion error
(`CannotCoerceColumnException`) quotes the value it could not convert. Error text is stored (sync
history, activity log, scheduler records), sent (webhooks, WebSocket) and printed by syncs whose
output goes to log files. For these two errors the text is built from the parts dlt names itself
(step, table, column, contract, types) and nothing after those parts is passed on. Any other error
keeps its own text. Never raises. Local code: Windows, macOS and Linux.
"""

from __future__ import annotations

import re

from dango.utils.dlt_error_text import dlt_advice_sentences

# What makes an error text quote data: dlt writes these words just before the values
_CONTRACT_MARK = "Offending data item"
_COERCE_MARK = re.compile(r"Cannot coerce type `[^`\n]*` to `[^`\n]*` for value `")
# dlt's own openings, which come before any value
_CONTRACT = re.compile(
    r"In Table: `([^`\n]*)` +(?:Column: `([^`\n]*)` +)?\. Contract on `(\w+)` with "
    r"`contract_mode=(\w+)` is violated"
)
_COERCE_TYPES = re.compile(r"Cannot coerce type `([^`\n]*)` to `([^`\n]*)` for value `")
# the end of dlt's coercion message (the value comes before it): read only at the very end
_COERCE_PLACE = re.compile(r"in table `([^`\n]*)` column `([^`\n]*)`\.?\s*\Z")
_STEP = re.compile(r"\APipeline execution failed at `step=(\w+)`")
_CHAIN_LIMIT = 20
_NAME_CHARS = 200

NOT_SHOWN = "The row's values are not shown here."
UNKNOWN_DATA_ERROR = (
    f"dlt refused a row because of its values (schema contract or data type). {NOT_SHOWN}"
)


def quotes_row_data(text: str) -> bool:
    """True when *text* holds dlt's wording that is followed by a row's values."""
    return _CONTRACT_MARK in text or _COERCE_MARK.search(text) is not None


def error_text(error: object) -> str:
    """``str(error)``, except that a dlt error quoting row values is described without them."""
    described = describe_dlt_data_error(error)
    return described if described is not None else str(error)


def describe_dlt_data_error(error: object) -> str | None:
    """Text for a dlt error (or its text) that quotes row values; None for any other error."""
    try:
        text = str(error)
    except Exception:  # an exception whose str() raises quotes nothing we could show
        return None
    if not quotes_row_data(text):
        return None
    try:
        chain = _chain(error)
        body = _from_exceptions(chain) or _from_text(text) or UNKNOWN_DATA_ERROR
        step = _step(chain, text)
        advice = dlt_advice_sentences(text)
    except Exception:  # never fall back to the raw text
        return UNKNOWN_DATA_ERROR
    head = f"Pipeline execution failed at `step={step}`: {body}" if step else body
    return "\n\n".join([head, *advice])


def _chain(error: object) -> list[BaseException]:
    """*error* and every exception it wraps (dlt's ``exception`` attribute, cause, context)."""
    found: list[BaseException] = []
    todo: list[object] = [error]
    while todo and len(found) < _CHAIN_LIMIT:
        current = todo.pop(0)
        if not isinstance(current, BaseException) or any(current is f for f in found):
            continue
        found.append(current)
        todo += [getattr(current, "exception", None), current.__cause__, current.__context__]
    return found


def _is_dlt(error: BaseException, name: str) -> bool:
    cls = type(error)
    return cls.__name__ == name and cls.__module__.split(".")[0] == "dlt"


def _name(value: object) -> str:
    return " ".join(str(value).split())[:_NAME_CHARS]


def _place(table: object, column: object) -> str:
    where = f"table `{_name(table)}`"
    return f"{where}, column `{_name(column)}`" if column else where


def _contract_text(table: object, column: object, entity: object, mode: object) -> str:
    return (
        f"A row breaks the schema contract on `{_name(entity)}` (mode `{_name(mode)}`) in "
        f"{_place(table, column)}. {NOT_SHOWN}"
    )


def _coerce_text(from_type: object, to_type: object, table: object, column: object) -> str:
    where = _place(table, column) if table else "a table"
    return (
        f"A value of type `{_name(from_type)}` cannot be converted to `{_name(to_type)}` in "
        f"{where}. {NOT_SHOWN}"
    )


def _from_exceptions(chain: list[BaseException]) -> str | None:
    for error in chain:
        if _is_dlt(error, "DataValidationError"):
            return _contract_text(
                getattr(error, "table_name", ""),
                getattr(error, "column_name", None),
                getattr(error, "schema_entity", ""),
                getattr(error, "contract_mode", ""),
            )
        if _is_dlt(error, "CannotCoerceColumnException"):
            return _coerce_text(
                getattr(error, "from_type", ""),
                getattr(error, "to_type", ""),
                getattr(error, "table_name", ""),
                getattr(error, "column_name", None),
            )
    # the typed error stayed in a normalize worker process: read the job's own message
    for error in chain:
        message = getattr(error, "failed_message", None)
        if _is_dlt(error, "NormalizeJobFailed") and isinstance(message, str):
            described = _from_text(message, whole_message=True)
            if described:
                return described
    return None


def _from_text(text: str, *, whole_message: bool = False) -> str | None:
    """Build the text from dlt's openings in *text*; table and column of a coercion only when
    *text* is the whole job message (they come after the value)."""
    contract = _CONTRACT.search(text)
    if contract:
        return _contract_text(*contract.groups())
    types = _COERCE_TYPES.search(text)
    if types:
        place = _COERCE_PLACE.search(text) if whole_message else None
        table, column = place.groups() if place else ("", None)
        from_type, to_type = types.groups()
        return _coerce_text(from_type, to_type, table, column)
    return None


def _step(chain: list[BaseException], text: str) -> str:
    for error in chain:
        step = getattr(error, "step", None)
        if _is_dlt(error, "PipelineStepFailed") and isinstance(step, str):
            return _name(step)
    match = _STEP.match(text)
    return match.group(1) if match else ""
