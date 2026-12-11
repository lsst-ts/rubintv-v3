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

"""WebSocket relay between DDV browser clients and its worker pods.

The DDV (Derived Data Visualization) app doesn't talk to this service's
data model; it sends opaque job messages that are executed by separate
worker pods (``rubintv_analysis_service``) running in the cluster. This
module is the switchboard between the two:

- Browsers connect on the public client endpoint and send one message per
  job.
- Worker pods connect on the internal worker endpoint and wait for work.
- Jobs go to idle workers in the order they arrived; with none idle they
  wait in a queue. A worker's next message is treated as the completion of
  its current job and is relayed back to the originating client, and the
  worker takes the oldest queued job.
- Workers connect straight to this service from inside the cluster. A
  worker connection that arrived through a reverse proxy (the public
  ingress) is refused: see ``_proxy_headers``.

The relay is deliberately protocol-agnostic: messages are opaque text
frames, one request and one response per job (matching the v2 contract the
DDV client and workers already speak).
"""

from __future__ import annotations

import uuid
from collections import deque
from dataclasses import dataclass, field

from fastapi import WebSocket, WebSocketDisconnect
from lsst.ts.rubintv.logging import get_logger

log = get_logger(__name__)

# A worker message with this text frees the worker and is never relayed, as
# in v2. It stands for a client that vanished mid-job. The analysis
# service's own code uses it only inside its mock server, as that server's
# note to itself, so a real worker may never send it.
_CLIENT_GONE = "Client disconnected"

# Cap the pending-job backlog, in jobs and in bytes. The client endpoint is
# public; without a bound a client flooding jobs while no worker is idle
# would grow the deque until the process runs out of memory. The count
# alone doesn't bound that: a frame may be as large as the server accepts
# (16 MiB by uvicorn's default), so 512 jobs could hold 8 GiB. Past either
# cap, jobs are dropped (their client can retry) so newer work still gets
# through: see ``DdvBridge._trim`` for whose.
_MAX_QUEUE_DEPTH = 512
_MAX_QUEUE_BYTES = 32 * 1024 * 1024

# Headers a reverse proxy adds to the requests it forwards, and a caller
# beyond it can't take off again: the ingress controller's forwarding
# headers, and the login Gafaelfawr attaches. Worker pods reach the Service
# directly, so none of these is ever on a real worker's handshake.
_PROXY_HEADERS = (
    "x-forwarded-for",
    "x-forwarded-host",
    "x-real-ip",
    "forwarded",
    "x-auth-request-user",
)

# WebSocket close code for a connection refused on policy grounds. Sent
# before the handshake is accepted, so the caller sees an HTTP 403.
_POLICY_VIOLATION = 1008


def _proxy_headers(socket: WebSocket) -> list[str]:
    """The headers on this handshake that show it came through a proxy.

    The worker endpoint sits under the app's path prefix, which the public
    ingress routes whole, so a logged-in browser can reach it. A worker is
    handed other people's jobs and its replies are shown to them, so only
    the worker pods may connect, and they never come through the ingress.
    Anything that does carries these headers and is turned away.

    This closes the route in from outside. A pod inside the cluster that
    can reach the Service directly is not stopped by it; that takes a
    NetworkPolicy on the deployment.
    """
    return [name for name in _PROXY_HEADERS if name in socket.headers]


@dataclass
class _Client:
    """One connected browser (DDV frontend)."""

    conn_id: str
    socket: WebSocket


@dataclass
class _Worker:
    """One connected worker pod and the client it is currently serving."""

    conn_id: str
    socket: WebSocket
    busy: bool = False
    """Whether a job is running on this worker. Stays ``True`` after the
    job's client disconnects: the worker only accepts one message at a time,
    so it must not be handed new work until it has replied to the old."""
    client: _Client | None = None
    """The client whose job this worker is running; ``None`` when idle *or*
    when that client disconnected mid-job (the reply is then discarded)."""


@dataclass
class _Job:
    message: str
    client: _Client
    size: int = field(init=False)
    """The message's length in UTF-8 bytes: what it counts for against
    ``_MAX_QUEUE_BYTES`` while it waits."""

    def __post_init__(self) -> None:
        self.size = len(self.message.encode("utf-8"))


class DdvBridge:
    """Relay jobs from DDV clients to worker pods and results back.

    All mutation happens on the event loop between ``await`` points, so no
    locking is needed; the queue and registries are plain containers. What
    keeps that safe is one rule: a worker is given a job only in
    ``_assign``, which picks an idle worker and marks it busy in a single
    step, with no ``await`` between the two.
    """

    def __init__(self) -> None:
        self._clients: dict[str, _Client] = {}
        self._workers: dict[str, _Worker] = {}
        self._queue: deque[_Job] = deque()

    async def handle_client(self, socket: WebSocket) -> None:
        """Serve one browser connection for its lifetime."""
        await socket.accept()
        client = _Client(str(uuid.uuid4()), socket)
        self._clients[client.conn_id] = client
        log.info("ddv.client.connected", client_id=client.conn_id)
        try:
            while True:
                message = await socket.receive_text()
                await self._dispatch(message, client)
        except WebSocketDisconnect:
            pass
        finally:
            # Clean up on *any* exit, not just a clean disconnect: a binary
            # frame makes receive_text() raise KeyError (not
            # WebSocketDisconnect), and other teardowns raise RuntimeError.
            # Without the finally the client would leak into _clients forever
            # and its queued jobs would be relayed into a dead socket.
            self._drop_client(client)

    async def handle_worker(self, socket: WebSocket) -> None:
        """Serve one worker-pod connection for its lifetime."""
        proxied = _proxy_headers(socket)
        if proxied:
            log.warning(
                "ddv.worker.refused",
                reason="proxied",
                headers=proxied,
                user=socket.headers.get("x-auth-request-user"),
            )
            await socket.close(code=_POLICY_VIOLATION)
            return
        await socket.accept()
        worker = _Worker(str(uuid.uuid4()), socket)
        self._workers[worker.conn_id] = worker
        log.info("ddv.worker.connected", worker_id=worker.conn_id)
        try:
            # A fresh worker can immediately take queued work (v2 left
            # queued jobs waiting until some *other* job finished).
            await self._assign()
            while True:
                message = await socket.receive_text()
                await self._finish(worker, message)
        except WebSocketDisconnect:
            pass
        finally:
            # Same rationale as handle_client: a non-WebSocketDisconnect exit
            # (binary frame → KeyError, teardown → RuntimeError) must still
            # deregister the worker, or it lingers as a phantom idle worker
            # that future jobs are dispatched to and fail against.
            self._drop_worker(worker)

    async def _dispatch(self, message: str, client: _Client) -> None:
        """Queue a client's job and start whatever work can start."""
        # Every job joins the back of the queue, so one arriving just as a
        # worker comes free doesn't overtake those already waiting.
        self._queue.append(_Job(message, client))
        self._trim()
        if self._idle_worker() is None:
            log.info("ddv.job.queued", client_id=client.conn_id, depth=len(self._queue))
        await self._assign()

    def _trim(self) -> None:
        """Drop queued jobs until the backlog is within both caps.

        Each job dropped is the oldest one of whichever client has the
        most bytes waiting, whichever cap was passed. A client that floods
        the queue with large jobs so loses its own. One that floods it
        with many small ones can still push out another client's larger
        job: it is the count that is over, and the bytes that pick.
        """
        while self._queue:
            held: dict[str, int] = {}
            for job in self._queue:
                held[job.client.conn_id] = held.get(job.client.conn_id, 0) + job.size
            total = sum(held.values())
            if len(self._queue) <= _MAX_QUEUE_DEPTH and total <= _MAX_QUEUE_BYTES:
                return
            heaviest = max(held, key=held.__getitem__)
            dropped = next(j for j in self._queue if j.client.conn_id == heaviest)
            self._queue.remove(dropped)
            log.warning(
                "ddv.job.dropped",
                client_id=heaviest,
                depth=len(self._queue),
                bytes=total - dropped.size,
                reason="queue_full",
            )

    def _idle_worker(self) -> _Worker | None:
        return next((w for w in self._workers.values() if not w.busy), None)

    async def _assign(self) -> None:
        """Hand queued jobs, oldest first, to idle workers.

        Picking a worker and marking it busy happen in one step, with no
        ``await`` between them. Calls to this overlap (a job arrives, or a
        worker replies, while another job is still being sent), and
        that step is what stops two of them giving the same worker a job
        each: the second job's reply would then go to the wrong client,
        and so would every reply after it.
        """
        while self._queue:
            worker = self._idle_worker()
            if worker is None:
                return
            job = self._queue.popleft()
            worker.busy = True
            worker.client = job.client
            log.info(
                "ddv.job.started",
                worker_id=worker.conn_id,
                client_id=job.client.conn_id,
            )
            try:
                await worker.socket.send_text(job.message)
            except Exception:  # the worker has gone; don't lose the job
                log.warning("ddv.worker.send_failed", worker_id=worker.conn_id)
                # The job never reached it, so the worker holds nothing
                # and the job goes back to the head of the queue, unless
                # its client left while the send was being tried.
                worker.busy = False
                worker.client = None
                self._drop_worker(worker)
                if job.client.conn_id in self._clients:
                    self._queue.appendleft(job)

    async def _finish(self, worker: _Worker, message: str) -> None:
        """Free a worker that has replied, and relay its result."""
        client, worker.client, worker.busy = worker.client, None, False
        # Queued work goes out before the result is relayed: results are
        # large and browsers can be slow to take them, and the next job
        # shouldn't wait on that.
        await self._assign()
        if client is None or message == _CLIENT_GONE:
            # Either the client disconnected mid-job (see _drop_client) or
            # the worker reported it gone: the reply has no recipient.
            log.info(
                "ddv.job.unclaimed", worker_id=worker.conn_id, has_client=bool(client)
            )
            return
        try:
            await client.socket.send_text(message)
        except Exception:  # client left before the result arrived
            log.info("ddv.client.send_failed", client_id=client.conn_id)

    def _drop_client(self, client: _Client) -> None:
        self._clients.pop(client.conn_id, None)
        # Abandon its queued jobs and detach any worker still running one, so
        # results aren't sent into a closed socket. The worker stays busy:
        # marking it idle here would hand it the next job while the old one
        # is still running, and the old job's reply would then be relayed to
        # that next client (and the next client's own reply dropped as
        # unclaimed), leaving every later reply off by one.
        self._queue = deque(j for j in self._queue if j.client is not client)
        for worker in self._workers.values():
            if worker.client is client:
                worker.client = None
        log.info("ddv.client.disconnected", client_id=client.conn_id)

    def _drop_worker(self, worker: _Worker) -> None:
        if self._workers.pop(worker.conn_id, None) is None:
            return  # already dropped (a failed send, then its handler's exit)
        if worker.busy:
            # The in-flight job is lost (its message isn't retained) and
            # its client is told nothing: the request times out there.
            log.warning(
                "ddv.worker.lost_job",
                worker_id=worker.conn_id,
                client_id=worker.client.conn_id if worker.client else None,
            )
        log.info("ddv.worker.disconnected", worker_id=worker.conn_id)
