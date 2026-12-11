# This file is part of rubintv-v3.
#
# Developed for the Vera C. Rubin Observatory Telescope and Site Systems.
# This product includes software developed by the LSST Project
# (https://www.lsst.org).
# See the COPYRIGHT file at the top-level directory of this distribution
# for details of code ownership.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

"""Requests a browser sends for another site's page are refused.

The test client's own origin is ``http://testserver``: it sends
``Host: testserver`` and, like a script, no ``Origin`` or
``Sec-Fetch-Site`` unless a test adds them.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import WebSocketDisconnect
from fastapi.testclient import TestClient
from lsst.ts.rubintv import cross_site as cross_site_mod
from lsst.ts.rubintv.app import create_app
from lsst.ts.rubintv.config.settings import Settings
from lsst.ts.rubintv.cross_site import foreign_origin
from starlette.datastructures import Headers

from tests.conftest import PrefixedTestClient

ADMIN = {"X-Auth-Request-User": "tester"}
# A destructive admin action that takes no body, so a plain HTML form on
# any page can post it.
FLUSH = "/api/admin/flush-historical"
# What a browser sends with a form posted from a page on another host of
# the app's own domain: the case a SameSite cookie lets through.
SAME_SITE_FORM = {
    "Origin": "https://attacker.example",
    "Sec-Fetch-Site": "same-site",
    "Content-Type": "application/x-www-form-urlencoded",
}


class _Log:
    """Stands in for the module's logger: records (level, event, fields)."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict[str, object]]] = []

    def __getattr__(self, level: str) -> Any:
        def record(event: str, **fields: object) -> None:
            self.events.append((level, event, fields))

        return record


def _app_state(client: TestClient) -> Any:
    app: Any = client.app
    return app.state.app_state


@pytest.fixture
def flushes(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each flush the app carries out, in place of the real one."""
    calls: list[str] = []

    async def flush() -> int:
        calls.append("flush")
        return 0

    monkeypatch.setattr(_app_state(client), "flush_historical", flush)
    return calls


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        # Not a browser: a script, curl, a worker pod.
        ({}, None),
        # The browser's own verdict.
        ({"sec-fetch-site": "same-origin"}, None),
        ({"sec-fetch-site": "none"}, None),
        (
            {"sec-fetch-site": "same-site", "origin": "https://other.example"},
            "https://other.example",
        ),
        ({"sec-fetch-site": "cross-site"}, "cross-site"),
        # It outranks Origin against Host: the dev server's proxy may
        # rewrite Host on the way to the backend.
        (
            {
                "sec-fetch-site": "same-origin",
                "origin": "http://localhost:5173",
                "host": "localhost:8000",
            },
            None,
        ),
        # Without it, Origin against Host. The scheme isn't compared: TLS
        # ends at the ingress.
        ({"origin": "https://rsp.example", "host": "rsp.example"}, None),
        ({"origin": "https://RSP.example", "host": "rsp.EXAMPLE"}, None),
        ({"origin": "http://localhost:5173", "host": "localhost:5173"}, None),
        (
            {"origin": "https://evil.example", "host": "rsp.example"},
            "https://evil.example",
        ),
        (
            {"origin": "https://rsp.example", "host": "rsp.example:8443"},
            "https://rsp.example",
        ),
        ({"origin": "https://rsp.example"}, "https://rsp.example"),
        # An opaque origin (a sandboxed frame) is nobody's.
        ({"origin": "null", "host": "rsp.example"}, "null"),
    ],
)
def test_foreign_origin(headers: dict[str, str], expected: str | None) -> None:
    assert foreign_origin(Headers(headers)) == expected


def test_foreign_origin_passes_a_trusted_origin() -> None:
    headers = Headers(
        {"origin": "https://Front.example/", "sec-fetch-site": "cross-site"}
    )
    assert foreign_origin(headers) == "https://Front.example/"
    assert foreign_origin(headers, {"https://front.example"}) is None


def test_form_post_from_another_site_is_refused(
    client: TestClient, flushes: list[str]
) -> None:
    resp = client.post(FLUSH, headers={**ADMIN, **SAME_SITE_FORM})
    assert resp.status_code == 403
    assert resp.json() == {"detail": "request from another origin refused"}
    assert flushes == []


def test_post_is_refused_on_origin_alone(
    client: TestClient, flushes: list[str]
) -> None:
    # A browser that sends no Sec-Fetch-Site still sends Origin.
    resp = client.post(FLUSH, headers={**ADMIN, "Origin": "https://evil.example"})
    assert resp.status_code == 403
    assert flushes == []


@pytest.mark.parametrize(
    "browser",
    [
        # A script: no browser headers at all.
        {},
        # The app's own page, as a current browser and as an older one.
        {"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
        {"Origin": "http://testserver"},
    ],
)
def test_own_pages_and_scripts_still_post(
    client: TestClient, flushes: list[str], browser: dict[str, str]
) -> None:
    resp = client.post(FLUSH, headers={**ADMIN, **browser})
    assert resp.status_code == 200
    assert flushes == ["flush"]


def test_reads_from_another_site_pass(client: TestClient) -> None:
    # Nothing changes, and without CORS headers the page can't see the
    # answer; an image or link on another site is an ordinary thing.
    resp = client.get(
        "/api/health/ready",
        headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
    )
    assert resp.status_code == 200


def test_websocket_from_another_site_is_refused(client: TestClient) -> None:
    with pytest.raises(WebSocketDisconnect) as refused:
        with client.websocket_connect(
            "/ws", headers={"Origin": "https://evil.example"}
        ):
            pass  # pragma: no cover - the handshake is refused
    assert refused.value.code == 1008
    assert _app_state(client).ws.manager._connections == {}


def test_ddv_sockets_from_another_site_are_refused(client: TestClient) -> None:
    # The middleware is over the whole app, so every WebSocket is covered.
    for path in ("/ws/ddv/client", "/internal/ddv/worker"):
        with pytest.raises(WebSocketDisconnect) as refused:
            with client.websocket_connect(
                path, headers={"Origin": "https://evil.example"}
            ):
                pass  # pragma: no cover - the handshake is refused
        assert refused.value.code == 1008


def test_ddv_worker_handshake_passes(client: TestClient) -> None:
    # The worker's library (websocket-client) sends an Origin built from
    # the URL it connects to, ws://rubintv:8080/..., and the same Host.
    worker = {"Host": "rubintv:8080", "Origin": "http://rubintv:8080"}
    app: Any = client.app
    with client.websocket_connect("/internal/ddv/worker", headers=worker):
        assert len(app.state.ddv_bridge._workers) == 1


@pytest.mark.parametrize("browser", [{}, {"Origin": "http://testserver"}])
def test_websocket_from_own_page_or_a_script_connects(
    client: TestClient, browser: dict[str, str]
) -> None:
    with client.websocket_connect("/ws", headers=browser) as ws:
        ws.send_json({"action": "subscribe", "topic": "admin"})
        assert ws.receive_json()["type"]


def test_refusal_is_logged_with_the_sender(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = _Log()
    monkeypatch.setattr(cross_site_mod, "log", log)
    client.post(FLUSH, headers={**ADMIN, **SAME_SITE_FORM})
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(
            "/ws", headers={"Origin": "https://evil.example"}
        ):
            pass  # pragma: no cover - the handshake is refused
    assert log.events == [
        (
            "warning",
            "http.cross_site_refused",
            {
                "kind": "http",
                "method": "POST",
                "path": "/rubintv/api/admin/flush-historical",
                "origin": "https://attacker.example",
                "user": "tester",
            },
        ),
        (
            "warning",
            "http.cross_site_refused",
            {
                "kind": "websocket",
                "method": None,
                "path": "/rubintv/ws",
                "origin": "https://evil.example",
                "user": None,
            },
        ),
    ]


def test_trusted_origins_setting_lets_a_named_origin_in(
    settings: Settings, s3_bucket: None
) -> None:
    settings = settings.model_copy(
        update={"trusted_origins": " https://front.example/ ,, "}
    )
    assert settings.trusted_origin_list == ["https://front.example/"]
    with PrefixedTestClient(create_app(settings)) as client:
        named = {"Origin": "https://front.example", "Sec-Fetch-Site": "cross-site"}
        assert client.post(FLUSH, headers={**ADMIN, **named}).status_code == 200
        other = {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"}
        assert client.post(FLUSH, headers={**ADMIN, **other}).status_code == 403


def test_trusted_origins_default_to_none() -> None:
    assert Settings(site="test").trusted_origin_list == []
