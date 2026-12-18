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

"""Health endpoint behaviour."""

from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient
from lsst.ts.rubintv.app import create_app
from lsst.ts.rubintv.config.settings import Settings
from lsst.ts.rubintv.data.source import S3Poller, ScanResult

from tests.conftest import PrefixedTestClient, wait_until


def test_live(client: TestClient) -> None:
    resp = client.get("/api/health/live")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert "version" in body


def test_ready_once_the_first_poll_has_ended(client: TestClient) -> None:
    # The ``client`` fixture waits for the first poll.
    resp = client.get("/api/health/ready")
    assert resp.status_code == 200
    assert resp.json() == {"ready": True}


def test_not_ready_until_the_first_poll_has_ended(
    settings: Settings, s3_bucket: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Readiness is what keeps requests off a pod whose store is still empty:
    # until today's first listing is in, every page would say there is no
    # data. The first listing is held here, so however long the checks take
    # the app can't have become ready behind them.
    release = threading.Event()
    scan = S3Poller.scan

    def held(self: S3Poller, location: str, prefix: str) -> ScanResult:
        release.wait(60)
        return scan(self, location, prefix)

    monkeypatch.setattr(S3Poller, "scan", held)
    with PrefixedTestClient(create_app(settings)) as client:
        try:
            resp = client.get("/api/health/ready")
            assert resp.status_code == 503
            assert resp.json() == {"ready": False}
            assert client.get("/api/health/status").json()["ready"] is False
            # Being alive doesn't wait for it.
            assert client.get("/api/health/live").status_code == 200
        finally:
            release.set()
        assert wait_until(lambda: client.get("/api/health/ready").status_code == 200)
        assert client.get("/api/health/ready").json() == {"ready": True}
        assert client.get("/api/health/status").json()["ready"] is True
