"""dango/web/uvicorn_masked.py

Entry point of the background web server that ``dango start`` runs with its output in
``.dango/web.log``: masks the project's secrets in that output as it is written, then runs uvicorn
with the arguments it was given (``python -m dango.web.uvicorn_masked dango.web.app:app --host ...``).

The module name contains ``uvicorn`` on purpose: ``dango stop`` and ``dango start`` recognise the
server by ``uvicorn`` and ``dango.web.app`` in its command line.

The streams are replaced before uvicorn configures its logging, so uvicorn's own handlers, the
app's console handler, ``print`` and tracebacks of uncaught exceptions all write through the
masking stream (``utils/log_redaction.redact_standard_streams``). Not covered: child processes
that inherit the file descriptors and native writes (see that module). Without
``DANGO_PROJECT_ROOT`` only the secret-looking patterns would be known, so the streams are left
alone and uvicorn runs as before (the app itself refuses to start without it).

Local code: runs on Windows, macOS and Linux.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> None:
    """Mask the standard streams for the project in ``DANGO_PROJECT_ROOT`` and run uvicorn."""
    from dango.utils.log_redaction import redact_standard_streams
    from dango.utils.stdio import ensure_safe_stdio

    ensure_safe_stdio()
    project_root = os.environ.get("DANGO_PROJECT_ROOT")
    if project_root:
        redact_standard_streams(Path(project_root))

    import uvicorn

    args = sys.argv[1:] if argv is None else argv
    uvicorn.main.main(args=args, prog_name="uvicorn")


if __name__ == "__main__":
    main()
