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

"""Worker threads for the media proxy's S3 reads, a set per location.

A proxied image or movie is read from S3 with blocking calls, so each
needs a thread while it waits. FastAPI's own pool (40 threads, shared by
every sync handler, by static files and by background tasks) used to
supply them, and a location whose endpoint had hung could hold all 40:
nothing else that needed one was answered until its calls timed out.

Here each location has its own allowance instead. A location whose
endpoint hangs fills only that, its further requests wait their turn
without a thread, and the other locations' media and the shared pool
carry on.

The text files of a night report are read on the same threads, against
the same allowance.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator
from typing import TypeVar

from anyio import CapacityLimiter, to_thread

T = TypeVar("T")

# A page asks for a handful of images at once, and a stream holds a thread
# only while a chunk is being read, so this is rarely reached. It is half
# of the 32 connections each location's client keeps (see ``S3ClientPool``),
# which leaves the rest to the thumbnails and the metadata.
THREADS_PER_LOCATION = 16


class ProxyThreads:
    """Runs the media proxy's blocking S3 calls, and the reads of a night
    report's text, so many at once a location.

    Args:
        per_location: How many calls for one location may run at once.
    """

    def __init__(self, per_location: int = THREADS_PER_LOCATION) -> None:
        self._per_location = per_location
        self._limiters: dict[str, CapacityLimiter] = {}

    def _limiter(self, location: str) -> CapacityLimiter:
        limiter = self._limiters.get(location)
        if limiter is None:
            limiter = self._limiters[location] = CapacityLimiter(self._per_location)
        return limiter

    async def run(self, location: str, fn: Callable[..., T], *args: object) -> T:
        """Call ``fn(*args)`` on one of the location's threads.

        Waits, without a thread, while the location's allowance is in use.
        Like Starlette's ``run_in_threadpool``, a caller that is cancelled
        still waits for a call already running, so nothing ``fn`` holds is
        released under it.
        """
        return await to_thread.run_sync(fn, *args, limiter=self._limiter(location))

    async def iterate(
        self, location: str, chunks: Iterator[bytes]
    ) -> AsyncIterator[bytes]:
        """Yield from ``chunks``, each read on one of the location's threads.

        Starlette's ``iterate_in_threadpool`` on these threads: a thread is
        held while a chunk is read, not while it is sent.
        """
        while True:
            chunk = await self.run(location, next, chunks, None)
            if chunk is None:
                return
            yield chunk
