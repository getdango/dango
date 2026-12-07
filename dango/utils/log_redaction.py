"""dango/utils/log_redaction.py

Mask secrets in log text as it is written: ``dango.log`` records and a process's own output.

Level 0 module (standard library and ``dango.utils.redact``). The masking itself is
``redact.redact_text`` with the project's known values, read again whenever ``.env`` or
``.dlt/secrets.toml`` changes. Neither entry point lets a redaction failure through: the text is
replaced by a fixed note instead of being written unmasked.

Not covered by ``RedactingStream``: anything written below ``sys.stdout``/``sys.stderr`` (child
processes that inherit the file descriptors, native libraries, ``.buffer``).
"""

from __future__ import annotations

import atexit
import re
import sys
import threading
from collections.abc import Callable, Iterable, MutableMapping
from pathlib import Path
from typing import Any, TextIO, cast

from dango.utils.redact import load_secret_values, redact_text

# A private key block that has started and not ended: held back so it is masked as one piece.
_OPEN_KEY_RE = re.compile(r"-----BEGIN [A-Z ]{0,20}PRIVATE KEY-----[A-Za-z0-9+/=\s\\]*\Z")
# Most text held while waiting for the end of a line or of a key block.
_MAX_PENDING = 64 * 1024
_WITHHELD = "[log text withheld: it could not be redacted]"
# Set by Dango's own log processors, never from user data; ``dango.log`` readers filter on them.
_GENERATED_FIELDS = frozenset({"level", "logger", "timestamp", "dango_version"})


def _known_values(project_root: Path | None) -> frozenset[str]:
    """The project's secret values, plus each line of a multi-line one (output arrives in lines)."""
    if project_root is None:
        return frozenset()
    values = load_secret_values(project_root)
    return values | {
        line.strip() for value in values if "\n" in value for line in value.split("\n")
    }


def _redact_value(value: Any, secrets: frozenset[str]) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return redact_text(value, secrets)
    if isinstance(value, dict):
        return {k: _redact_value(v, secrets) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_value(v, secrets) for v in value]
    # The JSON renderer would write repr() of anything else (an exception passed as a field).
    return redact_text(repr(value), secrets)


def redaction_processor(
    project_root: Path | None,
) -> Callable[[Any, str, MutableMapping[str, Any]], MutableMapping[str, Any]]:
    """A structlog processor that masks every value of an event before it is rendered.

    It runs before the renderer, so tracebacks are already text and the JSON stays valid.
    Without a *project_root* only the secret-looking patterns are masked.
    """

    def processor(
        logger: Any, method_name: str, event_dict: MutableMapping[str, Any]
    ) -> MutableMapping[str, Any]:
        """Return the event with its values masked."""
        try:
            secrets = _known_values(project_root)
            return {
                key: value if key in _GENERATED_FIELDS else _redact_value(value, secrets)
                for key, value in event_dict.items()
            }
        except Exception:  # never write the unmasked record, never break the caller
            kept = {k: v for k, v in event_dict.items() if k in _GENERATED_FIELDS}
            return {"event": _WITHHELD, **kept}

    return processor


class RedactingStream:
    """A text stream that masks secrets and passes the text on a whole line at a time.

    Waiting for the line end keeps a value that arrives in several writes in one piece.
    Every other attribute is the wrapped stream's.
    """

    def __init__(self, stream: TextIO, project_root: Path) -> None:
        self._stream = stream
        self._project_root = project_root
        self._pending = ""
        self._hold = True
        self._lock = threading.RLock()

    def write(self, text: str) -> int:
        """Take *text*, passing on the complete lines. Returns the length taken."""
        with self._lock:
            self._pending += text
            cut = len(self._pending)
            if self._hold and cut <= _MAX_PENDING:
                cut = max(self._pending.rfind("\n"), self._pending.rfind("\r")) + 1
                open_key = _OPEN_KEY_RE.search(self._pending, 0, cut)
                if open_key:
                    cut = open_key.start()
            self._emit(cut)
        return len(text)

    def writelines(self, lines: Iterable[str]) -> None:
        """Write each of *lines*."""
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        """Flush what has been passed on; an unfinished line stays held until it ends."""
        self._stream.flush()

    def finish(self) -> None:
        """Pass on everything held, and hold nothing from now on (the process is ending)."""
        with self._lock:
            self._hold = False
            try:
                self._emit(len(self._pending))
                self._stream.flush()
            except (OSError, ValueError):  # the underlying stream is closed or unwritable
                pass

    def _emit(self, cut: int) -> None:
        if not cut:
            return
        chunk, self._pending = self._pending[:cut], self._pending[cut:]
        try:
            chunk = redact_text(chunk, _known_values(self._project_root))
        except Exception:  # never write the unmasked text, never break the caller
            chunk = f"{_WITHHELD}\n"
        self._stream.write(chunk)
        self._stream.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def redact_standard_streams(project_root: Path) -> tuple[RedactingStream, RedactingStream]:
    """Replace ``sys.stdout`` and ``sys.stderr`` with redacting streams for the rest of the process.

    Call it before logging is configured, so that console handlers write through them. Tracebacks
    of uncaught exceptions go through ``sys.stderr`` and are masked too. Whatever is still held at
    exit is written then. The original streams stay available as ``sys.__stdout__``/``__stderr__``.
    """
    out = RedactingStream(sys.stdout, project_root)
    err = RedactingStream(sys.stderr, project_root)
    sys.stdout, sys.stderr = cast(TextIO, out), cast(TextIO, err)
    atexit.register(out.finish)
    atexit.register(err.finish)
    return out, err
