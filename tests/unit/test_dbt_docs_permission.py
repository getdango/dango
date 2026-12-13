"""tests/unit/test_dbt_docs_permission.py

The dbt docs proxy (/dbt-docs, /manifest.json, /catalog.json) needs the dbt.view permission, like
the other dbt routes: with sign-in turned off only a local same-origin request gets through, so a
DNS-rebinding page (Host = the attacker's name) cannot read model code and column names.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from dango.auth.models import Role
from dango.web.routes.dbt import router as dbt_router
from tests.factories.auth_app_factories import AuthProject, build_client

pytestmark = pytest.mark.unit

_DOCS_PATHS = ["/manifest.json", "/catalog.json", "/dbt-docs", "/dbt-docs/index.html"]
_BODY = b'{"nodes": {"model.p.orders": {"raw_code": "select 1"}}}'


class _FakeResponse:
    status_code = 200
    content = _BODY
    headers = {"content-type": "application/json"}


class _FakeClient:
    """Stands in for httpx.AsyncClient; records every upstream request."""

    calls: list[str] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def __aenter__(self) -> _FakeClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def get(self, url: str, **kwargs: Any) -> _FakeResponse:
        _FakeClient.calls.append(url)
        return _FakeResponse()


@pytest.fixture(autouse=True)
def upstream() -> Iterator[list[str]]:
    _FakeClient.calls = []
    with patch("dango.web.routes.dbt.httpx.AsyncClient", _FakeClient):
        yield _FakeClient.calls


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AuthProject:
    monkeypatch.delenv("DANGO_CLOUD_MODE", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    p = AuthProject(tmp_path / "proj")
    p.create_db()
    return p


class TestSignInOff:
    @pytest.mark.parametrize("path", _DOCS_PATHS)
    def test_dns_rebinding_host_is_refused(
        self, project: AuthProject, upstream: list[str], path: str
    ) -> None:
        project.write_toggle("enabled: false\n")
        client = build_client(project.root, dbt_router)

        resp = client.get(path, headers={"host": "rebind.attacker.example:8800"})

        assert resp.status_code == 401
        assert _BODY not in resp.content
        assert upstream == []

    @pytest.mark.parametrize("path", _DOCS_PATHS)
    def test_lan_peer_is_refused(
        self, project: AuthProject, upstream: list[str], path: str
    ) -> None:
        project.write_toggle("enabled: false\n")
        client = build_client(project.root, dbt_router, peer=("192.168.1.5", 50000))

        resp = client.get(path, headers={"host": "192.168.1.10:8800"})

        assert resp.status_code == 401
        assert upstream == []

    @pytest.mark.parametrize("path", _DOCS_PATHS)
    def test_local_same_origin_request_still_works(
        self, project: AuthProject, upstream: list[str], path: str
    ) -> None:
        project.write_toggle("enabled: false\n")
        client = build_client(project.root, dbt_router)

        resp = client.get(path)

        assert resp.status_code == 200
        assert resp.content == _BODY
        assert len(upstream) == 1


class TestSignInOn:
    @pytest.mark.parametrize("path", ["/manifest.json", "/catalog.json"])
    def test_anonymous_is_refused(
        self, project: AuthProject, upstream: list[str], path: str
    ) -> None:
        project.write_toggle("enabled: true\n")
        client = build_client(project.root, dbt_router)

        resp = client.get(path)

        assert resp.status_code == 401
        assert upstream == []

    @pytest.mark.parametrize("path", _DOCS_PATHS)
    def test_viewer_can_read_the_docs(
        self, project: AuthProject, upstream: list[str], path: str
    ) -> None:
        project.write_toggle("enabled: true\n")
        user = project.add_user("viewer@example.com", Role.VIEWER)
        client = build_client(project.root, dbt_router)

        resp = client.get(path, headers={"Cookie": project.session_cookie(user)})

        assert resp.status_code == 200
        assert resp.content == _BODY
