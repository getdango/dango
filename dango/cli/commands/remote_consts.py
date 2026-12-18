"""dango/cli/commands/remote_consts.py

Server-side constants shared by the ``remote_*`` command modules.

This is a leaf module (no ``dango.cli.commands`` imports) so that any of the
``remote_*`` modules can be imported first without a circular import: each of
them registers on the ``remote`` group, and ``remote`` imports them all.
"""

from __future__ import annotations

# Isolated (-I): never imports from the working directory or user site.
_VENV_PYTHON = "/srv/dango/venv/bin/python3 -I"
_PROJECT_ROOT = "/srv/dango/project"
# Environment dango.service gives the web and scheduled syncs: dlt state under the project,
# and logging/config rooted at the project even though SSH-launched commands start from /.
SERVICE_ENV = f"env DANGO_CLOUD_MODE=true DANGO_PROJECT_ROOT={_PROJECT_ROOT} DLT_DATA_DIR={_PROJECT_ROOT}/.dlt"
