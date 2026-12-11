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

"""The /ws endpoint and the bus pump.

The pump subscribes to the EventBus and, for each ``StoreChange``, computes
the affected topic key(s) and fans a typed ``ServerMessage`` to subscribers
via the ConnectionManager. The endpoint handles one client: accept, read
subscribe/unsubscribe frames, and drain its send queue concurrently.

On (re)subscribe to a detectors or admin topic, the server immediately
sends the current snapshot, so a freshly opened tab is correct without
waiting for the next change. A camera topic is answered with the camera's
list of dates, which the page ignores: camera views load over REST. So does
the nightReport view, and that topic is sent nothing.

The other messages for a camera are hints, not data: they name what
changed (a date's channel data, its metadata.json) and the client fetches
it over REST.

A connection with nothing to carry is sent a heartbeat every
``HEARTBEAT_SECONDS``, so a page that hears nothing knows its socket is dead.

A connection whose send queue fills is closed (see ``ConnectionManager``):
the page reconnects and fetches everything again, which a message left out
would never have told it to do.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress

from fastapi import WebSocket, WebSocketDisconnect, status
from lsst.ts.rubintv.data.controls import ControlStore, DetectorStore, RedisLink
from lsst.ts.rubintv.data.events import StoreChange
from lsst.ts.rubintv.data.store import EventStore
from lsst.ts.rubintv.logging import get_logger
from lsst.ts.rubintv.ws.manager import Connection, ConnectionManager
from lsst.ts.rubintv.ws.protocol import ServerMessage, SubscribeRequest
from pydantic import ValidationError

log = get_logger(__name__)

# Map a StoreChange.type to the topic kind that cares about it.
_CHANGE_TO_TOPIC = {
    "channelData": "camera",
    "metadata": "camera",
    "perDay": "camera",
    "nightReport": "nightReport",
    "dayChange": "camera",
    "calendarUpdate": "camera",
    "detectorStatus": "detectors",
    "controlReadback": "admin",
}

# How long a connection may carry nothing before the server sends a heartbeat
# frame. A page cannot see the protocol's own pings, so without this a socket
# that died without closing looks the same as a quiet night; the page
# reconnects once it has heard nothing for a little over two of these.
HEARTBEAT_SECONDS = 20.0

# The most the close of a connection whose queue overflowed is waited on. A
# peer that isn't reading doesn't take the close frame either; uvicorn gives
# up on it after timeouts of its own (30 s in all, measured) and aborts the
# socket. This must outlast that: a close cut short at 5 s left the socket
# open, behind what it still had to send, for as long as the peer lingered.
_CLOSE_WAIT_SECONDS = 60.0


class WsService:
    """Owns the connection manager and the bus pump task."""

    def __init__(
        self,
        store: EventStore,
        controls: ControlStore,
        detectors: DetectorStore,
        redis_link: RedisLink | None = None,
    ) -> None:
        self._store = store
        self._controls = controls
        self._detectors = detectors
        self._redis_link = redis_link if redis_link is not None else RedisLink()
        self.manager = ConnectionManager()
        self._pump_task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._pump_task = asyncio.create_task(self._pump(), name="ws-bus-pump")

    async def stop(self) -> None:
        if self._pump_task is not None:
            self._pump_task.cancel()
            await asyncio.gather(self._pump_task, return_exceptions=True)

    async def _pump(self) -> None:
        """Translate bus changes into client messages.

        Each change is fanned out under its own guard: a malformed change (e.g.
        a StoreChange whose type has no ServerMessage counterpart) must degrade
        to a dropped message, never escape and kill the pump — a dead pump
        silently stops *all* live updates process-wide until restart.
        """
        async with self._store.bus.subscribe() as stream:
            async for change in stream:
                try:
                    self._fan_out(change)
                # One bad change must not kill the pump.
                except Exception:  # noqa: BLE001
                    log.exception("ws.pump.fan_out.error", change_type=change.type)

    def _fan_out(self, change: StoreChange) -> None:
        topic_kind = _CHANGE_TO_TOPIC.get(change.type)
        if topic_kind is None:
            return
        # Site-wide topics (detectors, admin) key off the kind alone: their
        # changes are published under the "*" location, which is ignored
        # here, and the client subscribes with an empty location and no
        # camera. Their payload travels with the message so a subscriber
        # updates without a follow-up fetch.
        if topic_kind in ("detectors", "admin"):
            topic_key = "|".join([topic_kind, "", ""])
            msg = ServerMessage(type=change.type, data=self._site_payload(change.type))
            self.manager.publish_to_topic(topic_key, msg)
            return
        topic_key = "|".join([topic_kind, change.location, change.camera or ""])
        msg = ServerMessage(
            type=change.type,
            location=change.location,
            camera=change.camera,
            date=change.date,
        )
        self.manager.publish_to_topic(topic_key, msg)

    def _site_payload(self, change_type: str) -> dict[str, object]:
        """The current site-wide snapshot for a detectors/admin message.

        Each carries how fresh it is: whether Redis is being read (``redis``,
        see ``RedisLink.report``) and, for detector sets, how long ago each
        was written (``ages``). Without them a page can't tell what Redis
        says now from what it last said before it stopped answering.
        """
        redis = self._redis_link.report()
        if change_type == "detectorStatus":
            return {
                "detectors": self._detectors.all(),
                "ages": self._detectors.ages(),
                "redis": redis,
            }
        return {"controls": self._controls.all("*"), "redis": redis}

    # -- per-connection handling ----------------------------------------

    async def handle(self, socket: WebSocket) -> None:
        conn = await self.manager.connect(socket)
        sender = asyncio.create_task(self._send_loop(conn))
        receiver = asyncio.create_task(self._recv_loop(conn))
        overflowed = asyncio.create_task(conn.overflowed.wait())
        try:
            await asyncio.wait(
                {receiver, overflowed}, return_when=asyncio.FIRST_COMPLETED
            )
            if receiver.done():
                with suppress(WebSocketDisconnect):
                    receiver.result()
            else:
                await self._close_overflowed(conn, sender, receiver)
        finally:
            # Deregister before any await: if this task is being cancelled
            # (server shutdown, or a test client's close) every await below
            # re-raises, and a disconnect that followed them would be skipped
            # — leaving a dead connection in the registry and no
            # ws.disconnect log line.
            self.manager.disconnect(conn)
            tasks = (sender, receiver, overflowed)
            for task in tasks:
                task.cancel()
            # ``wait``, not ``gather``: cancelled while it waits, ``gather``
            # raises one of these tasks' own cancellations in place of this
            # task's, and whatever cancelled the handler no longer knows
            # the cancellation for its own.
            await asyncio.wait(tasks)
            for task in tasks:
                if not task.cancelled():
                    task.exception()  # seen, so not reported as unretrieved

    async def _close_overflowed(
        self, conn: Connection, *loops: asyncio.Task[None]
    ) -> None:
        """Close a connection whose queue filled, so its page reconnects.

        Its loops are stopped first. The send loop may be parked on the very
        send the peer isn't taking, and either may be part-way through a
        frame the close would otherwise cut into. 1013 is "try again later".
        """
        for loop in loops:
            loop.cancel()
        await asyncio.wait(loops)
        # The close can fail (the peer went meanwhile), and the wait is only
        # a bound on a close that never returns.
        with suppress(Exception):
            await asyncio.wait_for(
                conn.socket.close(
                    code=status.WS_1013_TRY_AGAIN_LATER, reason="send queue full"
                ),
                _CLOSE_WAIT_SECONDS,
            )

    async def _recv_loop(self, conn: Connection) -> None:
        while True:
            raw = await conn.socket.receive_text()
            try:
                req = SubscribeRequest.model_validate_json(raw)
            except ValidationError as exc:
                await conn.socket.send_text(
                    ServerMessage(type="error", message=str(exc)).model_dump_json()
                )
                continue
            log.debug(
                "ws.frame.recv",
                conn=conn.id,
                action=req.action,
                topic=req.topic,
                location=req.location,
                camera=req.camera,
            )
            if req.action == "subscribe":
                self.manager.subscribe(conn, req.topic_key())
                self._send_snapshot(conn, req)
            else:
                self.manager.unsubscribe(conn, req.topic_key())

    async def _send_loop(self, conn: Connection) -> None:
        while True:
            try:
                msg = await asyncio.wait_for(conn.queue.get(), HEARTBEAT_SECONDS)
            except TimeoutError:
                msg = ServerMessage(type="heartbeat")
            payload = msg.model_dump_json()
            await conn.socket.send_text(payload)
            size = len(payload.encode())
            conn.frames_sent += 1
            conn.bytes_sent += size
            log.debug(
                "ws.frame.sent",
                conn=conn.id,
                type=msg.type,
                bytes=size,
                camera=msg.camera,
                date=msg.date,
            )

    def _send_snapshot(self, conn: Connection, req: SubscribeRequest) -> None:
        """Answer a fresh subscription with what the topic holds now.

        The site-wide detectors and admin topics answer from their Redis-fed
        stores, so a freshly opened tab is correct without waiting for the
        next change. A camera topic is sent the camera's list of dates from
        the EventStore, which the page ignores (it loads over REST).
        """
        if req.topic == "detectors":
            self.manager.send_to(
                conn,
                ServerMessage(
                    type="detectorStatus",
                    data=self._site_payload("detectorStatus"),
                ),
            )
            return
        if req.topic == "admin":
            self.manager.send_to(
                conn,
                ServerMessage(
                    type="controlReadback",
                    data=self._site_payload("controlReadback"),
                ),
            )
            return
        if req.topic != "camera" or req.camera is None:
            # nightReport has no snapshot: its view loads over REST and the
            # topic only signals when to refetch.
            return
        self.manager.send_to(
            conn,
            ServerMessage(
                type="channelData",
                location=req.location,
                camera=req.camera,
                data={"calendar": self._store.calendar(req.location, req.camera)},
            ),
        )
