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

"""S3 client pool: pooled boto3 clients per location.

Locations differ in bucket, profile, and endpoint (summit direct S3 vs.
USDF, etc.), so each gets its own client. Two separate clients are kept
per location:

- the **default** client serves on-demand request traffic (metadata
  fetches, the object proxy, night-report fetches),
- the **poller** client is used by the background ``S3Poller`` only.

The split exists because the poller issues a sustained burst of
``list_objects_v2`` calls each cycle that can fill a shared HTTP
connection pool, leaving an interactive ``head_object`` for a
``metadata.json`` queued behind tens of seconds of listings (observed:
30+ second metadata fetches under a serial 30-camera scan loop).

Clients are created lazily and reused; ``close`` releases them on
shutdown. Use ``warm_up`` at startup to create both sets concurrently —
each ``boto3.session.Session`` is ~0.5–1s of cold init.

A location whose clients can't be built (its AWS profile is missing from the
deployment's config, say) is unavailable on its own: asking for its client
raises ``S3Unavailable``, the build is tried again every
``_REBUILD_SECONDS``, and every other location is served as usual.
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

import boto3
from botocore.config import Config
from lsst.ts.rubintv.config.models import Location
from lsst.ts.rubintv.logging import get_logger

if TYPE_CHECKING:
    from mypy_boto3_s3.client import S3Client

log = get_logger(__name__)

# How long a location whose client couldn't be built waits before the build
# is tried again. Its poll asks for the client every second and each of its
# requests does too, and nothing they could be told changes that fast: what
# mends it is a corrected profile or secret, which the next try picks up
# without a restart.
_REBUILD_SECONDS = 30.0


class S3Unavailable(Exception):
    """A location's S3 client couldn't be built, so there is none to use.

    The cause (botocore's ``ProfileNotFound``, for one) is chained. The
    message leaves it out: it reaches the browser, and the cause names the
    deployment's profiles.
    """

    def __init__(self, location: str) -> None:
        super().__init__(f"S3 is not available for {location}")
        self.location = location


class S3ClientPool:
    """Holds default and poller S3 clients per location."""

    def __init__(
        self, locations: list[Location], *, default_endpoint: str | None = None
    ) -> None:
        self._locations = {loc.name: loc for loc in locations}
        # Used for a location that declares no endpoint of its own (the
        # deployment's ``S3_ENDPOINT_URL``). Empty counts as unset.
        self._default_endpoint = default_endpoint or None
        self._clients: dict[str, S3Client] = {}
        self._poller_clients: dict[str, S3Client] = {}
        # (location, role) -> when its build last failed, and why.
        self._failed: dict[tuple[str, str], tuple[float, Exception]] = {}

    def client_for(self, location_name: str) -> S3Client:
        """Return (creating if needed) the on-demand client for a location.

        Raises:
            S3Unavailable: The client can't be built.
        """
        return self._client(location_name, "default")

    def poller_client_for(self, location_name: str) -> S3Client:
        """Return (creating if needed) the poller-only client for a location.

        Kept separate from ``client_for`` so the background poller's
        sustained ``list_objects_v2`` traffic doesn't saturate the HTTP
        connection pool the interactive handlers share.

        Raises:
            S3Unavailable: The client can't be built.
        """
        return self._client(location_name, "poller")

    def unavailable(self) -> list[str]:
        """The locations with a client that couldn't be built."""
        return sorted({location for location, _ in self._failed})

    def _client(self, location_name: str, role: str) -> S3Client:
        clients = self._clients if role == "default" else self._poller_clients
        client = clients.get(location_name)
        if client is not None:
            return client
        if location_name not in self._locations:
            raise KeyError(f"unknown location: {location_name}")
        failed = self._failed.get((location_name, role))
        if failed is not None and time.monotonic() - failed[0] < _REBUILD_SECONDS:
            raise S3Unavailable(location_name) from failed[1]
        try:
            client = self._build(location_name, role=role)
        # Whatever stops one location's client being built is that
        # location's trouble, and is told to whoever asked for it.
        except Exception as exc:  # noqa: BLE001
            # Logged as the trouble starts and when it changes, not at each
            # try: the tries go on for as long as it lasts.
            if failed is None or str(failed[1]) != str(exc):
                log.error(
                    "s3.client.error",
                    location=location_name,
                    role=role,
                    error=str(exc),
                )
            self._failed[(location_name, role)] = (time.monotonic(), exc)
            raise S3Unavailable(location_name) from exc
        self._failed.pop((location_name, role), None)
        # Two callers can build at once (the poller's thread and a request);
        # the first client stored is the one both use.
        return clients.setdefault(location_name, client)

    def _build(self, location_name: str, *, role: str) -> S3Client:
        location = self._locations[location_name]
        session = boto3.session.Session(profile_name=location.profile)
        endpoint = location.endpoint or self._default_endpoint
        # Neither client is left on botocore's defaults (60s to connect, 60s
        # a read, and retries on top): the poller runs on a ~1s cadence, and
        # an on-demand call holds a worker thread, and a person, for as long
        # as it waits. botocore's ``max_attempts`` is the retry count, so 1
        # is two attempts. An endpoint that can't be connected to raises in
        # ~10s on the poller client and ~20s on the default one; one that
        # connects and never answers, in ~20s and ~40s. The default client
        # gets the longer waits because nothing asks again a second later.
        # The read timeout is per socket read, not per object, so it doesn't
        # cut a large or slow download short.
        if role == "poller":
            config = Config(
                connect_timeout=5,
                read_timeout=10,
                retries={"max_attempts": 1, "mode": "standard"},
                max_pool_connections=32,
            )
        else:
            config = Config(
                connect_timeout=10,
                read_timeout=20,
                retries={"max_attempts": 1, "mode": "standard"},
                max_pool_connections=32,
            )
        client = session.client(
            "s3",
            endpoint_url=endpoint,
            config=config,
        )
        log.info(
            "s3.client.created",
            location=location_name,
            role=role,
            endpoint=endpoint or "default",
        )
        return client

    async def warm_up(self) -> None:
        """Pre-create every pooled client (default + poller) concurrently.

        Each boto3 session init is blocking (~0.5–1s cold), so doing them
        serially on the event loop would otherwise stretch startup and
        the first poll cycle. We run them in worker threads in parallel.

        A location whose clients can't be built is left unavailable (see
        ``unavailable``) and the rest are built regardless: one profile
        missing from the deployment's config costs that location, not the
        app.

        Raises:
            S3Unavailable: No location's clients could be built. There is
                then nothing to serve, and a start that fails says so more
                plainly than a running app with every page empty.
        """
        jobs = [
            (name, role) for name in self._locations for role in ("default", "poller")
        ]
        results = await asyncio.gather(
            *(asyncio.to_thread(self._client, name, role) for name, role in jobs),
            return_exceptions=True,
        )
        errors = [r for r in results if isinstance(r, BaseException)]
        if errors and len(self.unavailable()) == len(self._locations):
            raise errors[0]

    def close(self) -> None:
        """Close all pooled clients."""
        for name, client in self._clients.items():
            client.close()
            log.info("s3.client.closed", location=name, role="default")
        for name, client in self._poller_clients.items():
            client.close()
            log.info("s3.client.closed", location=name, role="poller")
        self._clients.clear()
        self._poller_clients.clear()
