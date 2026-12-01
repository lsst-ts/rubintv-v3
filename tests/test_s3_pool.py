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

"""S3 client pool against a moto-mocked S3.

The pool creates and reuses a client per location, rejects unknown
locations, and carries a location whose clients can't be built without
letting it stop the others.
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import boto3
import pytest
from botocore.exceptions import ProfileNotFound
from lsst.ts.rubintv.config.models import Location
from lsst.ts.rubintv.s3 import client as client_mod
from lsst.ts.rubintv.s3.client import S3ClientPool, S3Unavailable
from lsst.ts.rubintv.s3.threads import ProxyThreads
from moto import mock_aws

# No AWS config declares this, so a session for it can't be built.
NO_PROFILE = "rubintv-test-no-such-profile"


@pytest.fixture
def locations() -> list[Location]:
    return [Location(name="local", title="Local", bucket="rubintv-local")]


@mock_aws
def test_client_created_and_reused(locations: list[Location]) -> None:
    # Stand up a fake bucket with one well-formed object.
    s3 = boto3.client("s3", region_name="us-east-1")
    s3.create_bucket(Bucket="rubintv-local")
    s3.put_object(
        Bucket="rubintv-local",
        Key="lsstcam/2026-04-10/witness_detector/000001/image.png",
        Body=b"x",
    )

    pool = S3ClientPool(locations)
    client_a = pool.client_for("local")
    client_b = pool.client_for("local")
    assert client_a is client_b  # reused, not recreated

    listing = client_a.list_objects_v2(Bucket="rubintv-local")
    assert listing["KeyCount"] == 1

    pool.close()


def test_unknown_location_raises(locations: list[Location]) -> None:
    pool = S3ClientPool(locations)
    with pytest.raises(KeyError, match="unknown location"):
        pool.client_for("nowhere")


@mock_aws
def test_clients_set_their_own_timeouts(locations: list[Location]) -> None:
    # Neither client may wait on botocore's defaults (60s to connect, 60s a
    # read, 4 attempts in all): the poller runs on a ~1s cadence, and an
    # on-demand call holds a worker thread for as long as it waits.
    pool = S3ClientPool(locations)
    poller = pool.poller_client_for("local")
    default = pool.client_for("local")

    # botocore stores the configured retry count as total attempts
    # (max_attempts=1 -> 1 initial + 1 retry = 2 total).
    pcfg = poller.meta.config
    assert pcfg.connect_timeout == 5
    assert pcfg.read_timeout == 10
    assert pcfg.retries["total_max_attempts"] == 2

    # The default client waits twice as long, with the same single retry.
    dcfg = default.meta.config
    assert dcfg.connect_timeout == 10
    assert dcfg.read_timeout == 20
    assert dcfg.retries["total_max_attempts"] == 2

    pool.close()


def test_default_endpoint_fills_only_locations_without_their_own() -> None:
    # The chart's S3_ENDPOINT_URL is a fallback: a location that declares an
    # endpoint keeps it; one that doesn't would otherwise hit real AWS.
    pool = S3ClientPool(
        [
            Location(name="bare", title="Bare", bucket="b"),
            Location(
                name="own", title="Own", bucket="b", endpoint="https://own.example"
            ),
        ],
        default_endpoint="https://fallback.example",
    )
    assert pool.client_for("bare").meta.endpoint_url == "https://fallback.example"
    assert pool.poller_client_for("bare").meta.endpoint_url == (
        "https://fallback.example"
    )
    assert pool.client_for("own").meta.endpoint_url == "https://own.example"


def test_empty_default_endpoint_counts_as_unset() -> None:
    pool = S3ClientPool(
        [Location(name="bare", title="Bare", bucket="b")], default_endpoint=""
    )
    assert "amazonaws.com" in pool.client_for("bare").meta.endpoint_url


async def test_warm_up_builds_only_the_clients_still_missing(
    locations: list[Location],
) -> None:
    # Startup pre-builds every client in parallel; one a request already
    # built is kept (handlers may hold it), and a second warm-up is free.
    with mock_aws():
        pool = S3ClientPool(locations)
        default = pool.client_for("local")
        await pool.warm_up()
        assert pool.client_for("local") is default
        poller = pool.poller_client_for("local")
        await pool.warm_up()
        assert pool.poller_client_for("local") is poller
        pool.close()


async def test_proxy_threads_keep_one_locations_calls_from_anothers() -> None:
    # Each location has its own allowance: with "a"'s in use by a call that
    # doesn't return, a second call for "a" waits and one for "b" runs.
    threads = ProxyThreads(per_location=1)
    started = threading.Event()
    answer = threading.Event()

    def hung() -> str:
        started.set()
        answer.wait(60)
        return "first"

    first = asyncio.ensure_future(threads.run("a", hung))
    try:
        assert await asyncio.to_thread(started.wait, 30)
        second = asyncio.ensure_future(threads.run("a", lambda: "second"))
        assert await threads.run("b", lambda: "other") == "other"
        assert not second.done()
    finally:
        answer.set()
    assert await first == "first"
    assert await second == "second"


async def test_proxy_threads_iterate_reads_every_chunk() -> None:
    threads = ProxyThreads()
    chunks = [chunk async for chunk in threads.iterate("a", iter([b"ab", b"c"]))]
    assert chunks == [b"ab", b"c"]


def _pair() -> list[Location]:
    return [
        Location(name="good", title="Good", bucket="b"),
        Location(name="bad", title="Bad", bucket="b", profile=NO_PROFILE),
    ]


class _Log:
    """Stands in for the pool's logger: records (level, event, fields)."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict[str, object]]] = []

    def __getattr__(self, level: str) -> Any:
        def record(event: str, **fields: object) -> None:
            self.events.append((level, event, fields))

        return record


async def test_a_location_that_cannot_be_built_leaves_the_others() -> None:
    # One profile missing from the deployment's AWS config used to stop the
    # whole app at startup. It costs that location: the rest are built, and
    # asking for the missing one's client says it is unavailable.
    with mock_aws():
        pool = S3ClientPool(_pair())
        await pool.warm_up()
        assert pool.unavailable() == ["bad"]
        assert pool.client_for("good") is pool.client_for("good")
        assert pool.poller_client_for("good") is not pool.client_for("good")
        for ask in (pool.client_for, pool.poller_client_for):
            with pytest.raises(S3Unavailable) as raised:
                ask("bad")
            assert raised.value.location == "bad"
            # The cause is kept for the log; the message, which reaches the
            # browser, doesn't name the profile.
            assert isinstance(raised.value.__cause__, ProfileNotFound)
            assert NO_PROFILE not in str(raised.value)
        pool.close()


async def test_warm_up_fails_when_no_location_can_be_built() -> None:
    # With nothing to serve, a start that fails says so more plainly than a
    # running app with every page empty.
    pool = S3ClientPool(
        [
            Location(name="a", title="A", bucket="b", profile=NO_PROFILE),
            Location(name="b", title="B", bucket="b", profile=NO_PROFILE),
        ]
    )
    with pytest.raises(S3Unavailable) as raised:
        await pool.warm_up()
    assert isinstance(raised.value.__cause__, ProfileNotFound)


@mock_aws
def test_a_failed_build_is_tried_again_only_after_a_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A broken location's poll asks for its client every second. The build
    # isn't run for each ask; it is run again once the wait is over, so a
    # corrected profile is picked up without a restart.
    log = _Log()
    monkeypatch.setattr(client_mod, "log", log)
    pool = S3ClientPool(_pair())
    real_build = pool._build
    builds: list[str] = []
    mended = False

    def build(location_name: str, *, role: str) -> Any:
        builds.append(location_name)
        if location_name == "bad" and mended:
            return real_build("good", role=role)
        return real_build(location_name, role=role)

    monkeypatch.setattr(pool, "_build", build)

    for _ in range(3):
        with pytest.raises(S3Unavailable):
            pool.client_for("bad")
    assert builds == ["bad"]

    monkeypatch.setattr(client_mod, "_REBUILD_SECONDS", 0.0)  # the wait is over
    with pytest.raises(S3Unavailable):
        pool.client_for("bad")
    assert builds == ["bad", "bad"]
    # Logged as the trouble began, and not again for the same trouble.
    errors = [fields for _, event, fields in log.events if event == "s3.client.error"]
    assert len(errors) == 1
    assert errors[0]["location"] == "bad"
    assert NO_PROFILE in str(errors[0]["error"])

    mended = True
    client = pool.client_for("bad")
    assert pool.client_for("bad") is client
    assert pool.unavailable() == []
    pool.close()
