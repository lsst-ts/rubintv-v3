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

"""Connection manager and subscription registry.

Tracks live sockets and which topics each is subscribed to, so fan-out is a
dict lookup (``topic_key -> connections``) rather than a scan of all
clients. Each connection has a bounded send queue; a client that can't keep
up is dropped rather than buffering unboundedly (backpressure).

Dropped means the connection, not the message. Messages are mostly hints
that something changed, and a page that misses one shows what it had and
has no way to know. A page whose socket closes does know: it reconnects and
fetches everything again.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from uuid import uuid4

from fastapi import WebSocket
from lsst.ts.rubintv.logging import get_logger
from lsst.ts.rubintv.ws.protocol import ServerMessage

log = get_logger(__name__)

_SEND_QUEUE_MAX = 256


@dataclass
class Connection:
    """One client socket with its outbound queue and subscriptions."""

    id: str
    socket: WebSocket
    # The login the handshake arrived with (``X-Auth-Request-User``, set by
    # the ingress), for the connection's log lines; ``None`` without one.
    user: str | None = None
    queue: asyncio.Queue[ServerMessage] = field(
        default_factory=lambda: asyncio.Queue(maxsize=_SEND_QUEUE_MAX)
    )
    topics: set[str] = field(default_factory=set)
    # Running totals of what the send loop has put on the wire, reported on
    # disconnect so a session's WebSocket cost is one log line.
    frames_sent: int = 0
    bytes_sent: int = 0
    # Set once the queue has overflowed, for the connection's handler to
    # close the socket (see ``ConnectionManager.send_to``).
    overflowed: asyncio.Event = field(default_factory=asyncio.Event)


class ConnectionManager:
    """Holds connections and the topic -> connections index."""

    def __init__(self) -> None:
        self._connections: dict[str, Connection] = {}
        self._by_topic: dict[str, set[str]] = {}

    async def connect(self, socket: WebSocket) -> Connection:
        await socket.accept()
        conn = Connection(
            id=str(uuid4()),
            socket=socket,
            user=socket.headers.get("x-auth-request-user"),
        )
        self._connections[conn.id] = conn
        log.info(
            "ws.connect", conn=conn.id, user=conn.user, total=len(self._connections)
        )
        return conn

    def disconnect(self, conn: Connection) -> None:
        """Forget a connection. A second call for the same one does nothing:
        one whose queue overflowed is forgotten then, and again as its
        handler ends."""
        if self._connections.get(conn.id) is not conn:
            return
        for topic in conn.topics:
            subs = self._by_topic.get(topic)
            if subs is not None:
                subs.discard(conn.id)
                if not subs:
                    del self._by_topic[topic]
        self._connections.pop(conn.id, None)
        log.info(
            "ws.disconnect",
            conn=conn.id,
            user=conn.user,
            total=len(self._connections),
            frames_sent=conn.frames_sent,
            bytes_sent=conn.bytes_sent,
        )

    def subscribe(self, conn: Connection, topic_key: str) -> None:
        if conn.overflowed.is_set():
            # Already forgotten, and about to be closed: a topic entered for
            # it now would never be taken out.
            return
        conn.topics.add(topic_key)
        self._by_topic.setdefault(topic_key, set()).add(conn.id)

    def unsubscribe(self, conn: Connection, topic_key: str) -> None:
        conn.topics.discard(topic_key)
        subs = self._by_topic.get(topic_key)
        if subs is not None:
            subs.discard(conn.id)
            if not subs:
                del self._by_topic[topic_key]

    def publish_to_topic(self, topic_key: str, message: ServerMessage) -> None:
        """Enqueue a message for every connection subscribed to a topic."""
        # A copy: a connection whose queue is full leaves the set as it is
        # being gone through.
        for conn_id in tuple(self._by_topic.get(topic_key, ())):
            conn = self._connections.get(conn_id)
            if conn is None:
                continue
            self.send_to(conn, message)

    def send_to(self, conn: Connection, message: ServerMessage) -> None:
        """Enqueue a message for one connection, or drop the connection if
        its queue is full.

        A full queue means the client isn't taking what it is sent: a peer
        that has gone without closing, mostly, since a live one drains a
        queue far faster than changes arrive. The producer isn't made to
        wait for it, and the message isn't quietly left out either: the
        connection is forgotten here and its handler closes the socket, so
        a page still there reconnects and fetches what it missed.
        """
        if conn.overflowed.is_set():
            return
        try:
            conn.queue.put_nowait(message)
        except asyncio.QueueFull:
            log.warning(
                "ws.client.slow",
                conn=conn.id,
                user=conn.user,
                type=message.type,
                queued=conn.queue.qsize(),
            )
            conn.overflowed.set()
            self.disconnect(conn)

    @property
    def connection_count(self) -> int:
        return len(self._connections)
