"""tests/unit/conftest.py

Shared fixtures from tests/conftest.py are available automatically.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest


@pytest.fixture(autouse=True)
def _reset_once_per_process_notes() -> Iterator[None]:
    """Clear docker_hints' once-per-process flags around every test.

    ``note_metabase_skipped`` prints once per process and ``dango sync`` then skips the Metabase
    update; a test that printed it (any Docker-less run, e.g. on the Windows CI runner) would
    otherwise change what a later test in the same worker sees.
    """
    from dango.utils import docker_hints

    for name in docker_hints._printed:
        docker_hints._printed[name] = False
    yield
    for name in docker_hints._printed:
        docker_hints._printed[name] = False
