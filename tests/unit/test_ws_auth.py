"""tests/unit/test_ws_auth.py

WebSocket scopes are authenticated by AuthMiddleware, origin-checked, and /ws connections are capped.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from fastapi.routing import iter_route_contexts
from starlette.routing import WebSocketRoute
from starlette.websockets import WebSocketDisconnect

from dango.web.routes import websocket as ws_module
from dango.web.routes.websocket import router as ws_router
from tests.factories.auth_app_factories import AuthProject, build_client


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AuthProject:
    monkeypatch.delenv("DANGO_CLOUD_MODE", raising=False)
    monkeypatch.setattr(ws_module.ws_manager, "active_connections", [])
    p = AuthProject(tmp_path)
    p.create_db()
    p.write_toggle("enabled: true\n")
    return p


def _connect_and_read(client: Any, path: str = "/ws", **kwargs: Any) -> dict[str, Any]:
    with client.websocket_connect(path, **kwargs) as ws:
        return ws.receive_json()


def _assert_refused(client: Any, code: int, path: str = "/ws", **kwargs: Any) -> None:
    """The server closes with *code* before sending anything."""
    received: list[dict[str, Any]] = []
    with pytest.raises(WebSocketDisconnect) as excinfo:
        with client.websocket_connect(path, **kwargs) as ws:
            received.append(ws.receive_json())
    assert received == []
    assert excinfo.value.code == code


@pytest.mark.unit
class TestWebSocketAuth:
    def test_ws_anonymous_refused(self, project: AuthProject) -> None:
        client = build_client(project.root, ws_router)

        _assert_refused(client, 1008)
        assert ws_module.ws_manager.active_connections == []

    def test_ws_viewer_session_connects(self, project: AuthProject) -> None:
        cookie = project.session_cookie(project.add_user())
        client = build_client(project.root, ws_router)

        msg = _connect_and_read(client, headers={"cookie": cookie})

        assert msg["event"] == "connected"

    def test_ws_api_key_connects(self, project: AuthProject) -> None:
        key = project.api_key(project.add_user())
        client = build_client(project.root, ws_router)

        msg = _connect_and_read(client, headers={"authorization": f"Bearer {key}"})

        assert msg["event"] == "connected"

    def test_ws_invalid_cookie_refused(self, project: AuthProject) -> None:
        client = build_client(project.root, ws_router)

        _assert_refused(client, 1008, headers={"cookie": "dango_session=not-a-real-token"})

    @pytest.mark.parametrize("host", ["localhost:8800", "127.0.0.1:8800"])
    def test_ws_auth_disabled_local_connects(self, project: AuthProject, host: str) -> None:
        project.write_toggle("enabled: false\n")
        client = build_client(project.root, ws_router)

        msg = _connect_and_read(client, headers={"host": host, "origin": f"http://{host}"})

        assert msg["event"] == "connected"

    def test_ws_auth_disabled_no_origin_header_connects(self, project: AuthProject) -> None:
        project.write_toggle("enabled: false\n")
        client = build_client(project.root, ws_router)

        assert _connect_and_read(client, headers={"host": "localhost:8800"})["event"] == (
            "connected"
        )

    def test_ws_auth_disabled_rebinding_host_refused_and_logged(
        self, project: AuthProject, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """DNS rebinding: Host and Origin are both the attacker's name, so the same-origin
        check passes; the HTTP API answers 401 and the socket must be refused too."""
        events: list[tuple[Any, dict[str, Any]]] = []
        monkeypatch.setattr(
            "dango.auth.audit.log_auth_event",
            lambda event, **kw: events.append((event, kw)),
        )
        project.write_toggle("enabled: false\n")
        client = build_client(project.root, ws_router)
        host = "rebind.attacker.example:18947"

        _assert_refused(client, 1008, headers={"host": host, "origin": f"http://{host}"})

        assert ws_module.ws_manager.active_connections == []
        assert [e.value for e, _ in events] == ["permission_denied"]
        assert events[0][1]["details"]["reason"] == "websocket_unauthenticated"

    def test_ws_auth_disabled_non_loopback_peer_refused(self, project: AuthProject) -> None:
        project.write_toggle("enabled: false\n")
        client = build_client(project.root, ws_router, peer=("203.0.113.9", 5000))

        _assert_refused(
            client, 1008, headers={"host": "localhost:8800", "origin": "http://localhost:8800"}
        )

    def test_ws_auth_disabled_rebinding_host_http_also_refused(self, project: AuthProject) -> None:
        """The HTTP side of the same state, to pin that the two now agree."""
        project.write_toggle("enabled: false\n")
        client = build_client(project.root)

        resp = client.get("/api/probe", headers={"host": "rebind.attacker.example:18947"})

        assert resp.json()["auth_disabled"] is False

    def test_ws_local_no_auth_db_without_credential_refused(self, tmp_path: Path) -> None:
        """Toggle on but no auth.db (local): HTTP never sets auth_disabled; so /ws refuses."""
        p = AuthProject(tmp_path)
        p.write_toggle("enabled: true\n")
        client = build_client(p.root, ws_router)

        _assert_refused(client, 1008, headers={"host": "localhost:8800"})


@pytest.mark.unit
class TestWebSocketOrigin:
    """Origin must match Host. TestClient ignores base_url for WebSockets, so Host is set explicitly."""

    def test_ws_cross_origin_refused(self, project: AuthProject) -> None:
        cookie = project.session_cookie(project.add_user())
        client = build_client(project.root, ws_router)

        _assert_refused(
            client,
            1008,
            headers={"cookie": cookie, "host": "dango.example", "origin": "https://evil.example"},
        )

    def test_ws_same_origin_connects(self, project: AuthProject) -> None:
        cookie = project.session_cookie(project.add_user())
        client = build_client(project.root, ws_router)

        msg = _connect_and_read(
            client,
            headers={"cookie": cookie, "host": "dango.example", "origin": "http://dango.example"},
        )

        assert msg["event"] == "connected"

    def test_ws_localhost_alias_same_port_connects(self, project: AuthProject) -> None:
        cookie = project.session_cookie(project.add_user())
        client = build_client(project.root, ws_router)

        msg = _connect_and_read(
            client,
            headers={"cookie": cookie, "host": "127.0.0.1:8800", "origin": "http://localhost:8800"},
        )

        assert msg["event"] == "connected"

    @pytest.mark.parametrize(
        ("host", "origin"),
        [
            ("d.example", "https://d.example"),  # cloud Caddy over https, Host kept
            ("dango.local", "http://dango.local"),  # local nginx, Host $host, port 80
            ("localhost:8800", "http://localhost:8800"),  # direct local access
        ],
        ids=["caddy-https-domain", "nginx-local-domain", "direct-localhost"],
    )
    def test_ws_same_origin_proxy_shapes_connect(
        self, project: AuthProject, host: str, origin: str
    ) -> None:
        cookie = project.session_cookie(project.add_user())
        client = build_client(project.root, ws_router)

        msg = _connect_and_read(client, headers={"cookie": cookie, "host": host, "origin": origin})

        assert msg["event"] == "connected"

    @pytest.mark.parametrize(
        ("host", "origin"),
        [
            ("localhost:8800", "http://localhost:9999"),  # other local port
            ("d.example", "http://d.example:8443"),  # explicit non-default port
            ("d.example", "https://d.example.evil.example"),  # suffix trick
            ("d.example", "null"),  # opaque origin
        ],
        ids=["other-port", "non-default-port", "host-suffix", "null-origin"],
    )
    def test_ws_mismatched_origin_refused(
        self, project: AuthProject, host: str, origin: str
    ) -> None:
        cookie = project.session_cookie(project.add_user())
        client = build_client(project.root, ws_router)

        _assert_refused(client, 1008, headers={"cookie": cookie, "host": host, "origin": origin})

    def test_ws_no_origin_requires_credentials(self, project: AuthProject) -> None:
        """Non-browser clients send no Origin: allowed only with valid credentials."""
        key = project.api_key(project.add_user())
        client = build_client(project.root, ws_router)

        _assert_refused(client, 1008)
        msg = _connect_and_read(client, headers={"authorization": f"Bearer {key}"})
        assert msg["event"] == "connected"

    def test_ws_cross_origin_refused_even_when_auth_disabled(self, project: AuthProject) -> None:
        project.write_toggle("enabled: false\n")
        client = build_client(project.root, ws_router)

        _assert_refused(
            client, 1008, headers={"host": "127.0.0.1:8800", "origin": "https://evil.example"}
        )


@pytest.mark.unit
class TestWebSocketCap:
    def test_ws_connection_cap(self, project: AuthProject, monkeypatch: pytest.MonkeyPatch) -> None:
        cookie = project.session_cookie(project.add_user())
        client = build_client(project.root, ws_router)
        cap = getattr(ws_module, "MAX_WS_CONNECTIONS", 100)
        monkeypatch.setattr(ws_module.ws_manager, "active_connections", [object()] * cap)

        _assert_refused(client, 1013, headers={"cookie": cookie})
        assert len(ws_module.ws_manager.active_connections) == cap

    def test_ws_below_cap_connects(
        self, project: AuthProject, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cookie = project.session_cookie(project.add_user())
        client = build_client(project.root, ws_router)
        monkeypatch.setattr(ws_module.ws_manager, "active_connections", [object()] * 99)

        assert _connect_and_read(client, headers={"cookie": cookie})["event"] == "connected"


@pytest.mark.unit
def test_every_websocket_route_requires_auth(project: AuthProject) -> None:
    from dango.web.app import app as dango_app

    ws_paths = [
        ctx.route.path
        for ctx in iter_route_contexts(dango_app.routes)
        if isinstance(ctx.route, WebSocketRoute)
    ]
    assert "/ws" in ws_paths

    client = build_client(project.root, dango_app.router)
    for path in ws_paths:
        concrete = re.sub(r"\{[^}]+\}", "x", path)
        _assert_refused(client, 1008, path=concrete)
