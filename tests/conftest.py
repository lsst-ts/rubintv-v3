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

"""Shared test fixtures."""

from __future__ import annotations

import os
import tempfile
import time
from collections.abc import Callable, Iterator
from importlib.resources import files
from pathlib import Path
from typing import Any

import anyio
import boto3
import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from lsst.ts.rubintv.app import create_app
from lsst.ts.rubintv.config.settings import Settings
from moto import mock_aws
from starlette.testclient import WebSocketTestSession

# The models YAML now ships inside the package; point tests at the packaged
# copy so there is a single source of truth. It's a real file on disk in a
# checkout, so a plain Path is fine (no zip-import materialisation needed
# for tests).
CONFIG_PATH = Path(str(files("lsst.ts.rubintv.models").joinpath("models_data.yaml")))

# The whole app is served under this prefix (settings.path_prefix). Tests
# address routes by their unprefixed path (e.g. "/api/health/ready") and the
# client below prepends the prefix, so both the prefix wiring and the routes
# stay covered without threading it through every call site.
TEST_PREFIX = "/rubintv"


class PrefixedTestClient(TestClient):
    """TestClient that prepends ``TEST_PREFIX`` to same-app request paths.

    Absolute URLs (``http://...``) pass through untouched; anything starting
    ``/`` is treated as an in-app path and gets the prefix. Covers the HTTP
    verbs and ``websocket_connect``.
    """

    def request(self, method: str, url: Any, *args: Any, **kwargs: Any) -> Any:
        return super().request(method, self._prefixed(url), *args, **kwargs)

    def websocket_connect(self, url: str, *args: Any, **kwargs: Any) -> Any:
        return super().websocket_connect(self._prefixed(url), *args, **kwargs)

    @staticmethod
    def _prefixed(url: Any) -> Any:
        if isinstance(url, str) and url.startswith("/"):
            return f"{TEST_PREFIX}{url}"
        if isinstance(url, httpx.URL) and url.path.startswith("/"):
            return url.copy_with(path=f"{TEST_PREFIX}{url.path}")
        return url


# The test site exposes a single location named "test" backed by this bucket.
# Tests never touch the production-shaped sites (usdf, summit, etc.).
TEST_SITE = "test"
TEST_LOCATION = "test"
TEST_BUCKET = "rubintv-local"

# Back-compat aliases for tests written before the rename.
LOCAL_BUCKET = TEST_BUCKET


@pytest.fixture(scope="session", autouse=True)
def aws_profiles() -> Iterator[None]:
    """Hermetic AWS config declaring every profile the models YAML names.

    Deployments mount an AWS config that defines these profiles; without
    one, building a boto3 session for a real location raises
    ProfileNotFound. Write a stand-in config and point boto3 at it, so the
    suite neither requires nor reads the developer's ~/.aws and behaves
    the same locally and on CI.
    """
    raw = yaml.safe_load(CONFIG_PATH.read_text())
    profiles = sorted(
        {loc["profile_name"] for loc in raw["locations"] if loc.get("profile_name")}
    )
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / "config"
        config.write_text(
            "".join(f"[profile {p}]\nregion = us-east-1\n" for p in profiles)
        )
        (Path(tmp) / "credentials").touch()
        saved = {
            var: os.environ.get(var)
            for var in ("AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE")
        }
        os.environ["AWS_CONFIG_FILE"] = str(config)
        os.environ["AWS_SHARED_CREDENTIALS_FILE"] = str(Path(tmp) / "credentials")
        try:
            yield
        finally:
            for var, value in saved.items():
                if value is None:
                    del os.environ[var]
                else:
                    os.environ[var] = value


@pytest.fixture(scope="session", autouse=True)
def no_dotenv() -> Iterator[None]:
    """Keep every Settings in the suite off the developer's ``.env``.

    Settings reads ``.env`` from the working directory, so a run started in a
    checkout set up for local work picked up its cache dir, ConsDB URL and
    token files: tests then touched the real cache or services, slowed down,
    or failed depending on where pytest was launched. With the file switched
    off, a test's Settings hold only what it passes and the environment it
    sets, wherever the suite runs.
    """
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(Settings.model_config, "env_file", None)
        yield


# Every environment variable Settings reads: its ``RUBINTV_`` prefix and the
# unprefixed names it takes from the Rapid Analysis environment.
_SETTINGS_ENV_PREFIXES = ("RUBINTV_", "RA_REDIS_")
_SETTINGS_ENV_NAMES = ("RAPID_ANALYSIS_LOCATION", "S3_ENDPOINT_URL")


@pytest.fixture(scope="session", autouse=True)
def no_settings_env() -> Iterator[None]:
    """Keep every Settings in the suite off the developer's environment.

    ``no_dotenv`` covers the ``.env`` file; this covers the same variables
    when they are exported. Settings assembles a Redis URL from
    ``RA_REDIS_HOST`` even when a test passes ``redis_url=None``, and the
    ``settings`` fixture makes every user an admin, so a run in a shell (or a
    pod) set up for Rapid Analysis sent ``FLUSHDB`` to that Redis from the
    admin tests. Exported ConsDB, Zephyr and Jira settings likewise sent real
    queries, with their tokens, from every app the suite started. A test that
    wants one of these variables sets it itself with ``monkeypatch.setenv``.
    """
    with pytest.MonkeyPatch.context() as mp:
        for var in list(os.environ):
            if var.startswith(_SETTINGS_ENV_PREFIXES) or var in _SETTINGS_ENV_NAMES:
                mp.delenv(var)
        yield


# How long a test waits for a WebSocket frame before it fails. Generous on
# purpose: it bounds a hung test, it is not a timing assertion.
WS_RECEIVE_SECONDS = 30.0


@pytest.fixture(autouse=True)
def ws_receive_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail a test whose WebSocket read never returns, instead of hanging.

    Starlette's test session waits for a frame without limit. A server that
    stopped sending (a dead pump, a snapshot never sent) therefore stalled
    the whole run until the job was killed, with nothing to say which test
    it was. The wait is given a deadline here, inside the session's own
    loop, so the read ends and the test fails by name.
    """
    original = WebSocketTestSession.receive

    def receive(self: WebSocketTestSession) -> Any:
        frames = getattr(self, "_send_rx", None)
        if frames is None:  # pragma: no cover - another Starlette's internals
            return original(self)

        async def within_deadline() -> Any:
            with anyio.fail_after(WS_RECEIVE_SECONDS):
                return await frames.receive()

        try:
            return self.portal.call(within_deadline)
        except TimeoutError:
            raise AssertionError(
                f"nothing arrived on the WebSocket in {WS_RECEIVE_SECONDS:g} s"
            ) from None

    monkeypatch.setattr(WebSocketTestSession, "receive", receive)


@pytest.fixture
def settings() -> Settings:
    """Settings pointed at the repo's sample config, no Redis, no cache.

    The ``test`` site's ``admin_for`` is the ``["*"]`` wildcard, which is now
    fail-closed by default; enable it here so admin-path tests exercise the
    open-admin behaviour they mean to.
    """
    return Settings(
        site=TEST_SITE,
        models_path=CONFIG_PATH,
        cache_dir=None,
        redis_url=None,
        poll_interval_seconds=0.05,
        allow_admin_wildcard=True,
    )


@pytest.fixture
def s3_bucket() -> Iterator[None]:
    """A moto-mocked S3 with the test bucket created."""
    with mock_aws():
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket=TEST_BUCKET)
        yield


def wait_until(predicate: Callable[[], bool], timeout: float = 30.0) -> bool:
    """Poll ``predicate`` until it holds. The budget is generous on purpose:
    it bounds a hung test, it is not a timing assertion.

    Assert on what it returns. A wait that runs out and is carried on from
    fails later, somewhere else, for a reason that names neither.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


@pytest.fixture
def client(settings: Settings, s3_bucket: None) -> Iterator[TestClient]:
    """A TestClient with the lifespan run (store, poll engine started).

    Waits for the first poll to flip readiness.
    """
    app = create_app(settings)
    with PrefixedTestClient(app) as test_client:
        assert wait_until(
            lambda: bool(test_client.get("/api/health/ready").json()["ready"])
        ), "the app never became ready"
        yield test_client
