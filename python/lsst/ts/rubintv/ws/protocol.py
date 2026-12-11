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

"""Typed WebSocket protocol — client requests and server messages.

Both directions are Pydantic models, and the frontend's types for them are
generated the way its REST types are. A WebSocket route has no place in an
OpenAPI document, so the app adds these models to its ``components.schemas``
(``json_schemas`` here, ``create_app`` for the adding). From there they reach
``web/src/lib/api-types.ts`` with the rest, under the same two checks:
``tests/test_openapi_contract.py`` and CI's regeneration of the types.

Only the envelope is typed. What a message carries in ``data`` is a plain
mapping here, so the frontend still names those shapes by hand.

A *topic* is what a client subscribes to. It is identified by a
``(kind, location, camera?)`` tuple and rendered to a stable string key for
the subscription registry.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel
from pydantic.json_schema import models_json_schema

TopicKind = Literal["camera", "nightReport", "detectors", "admin"]


class SubscribeRequest(BaseModel):
    action: Literal["subscribe", "unsubscribe"]
    topic: TopicKind
    location: str
    camera: str | None = None

    def topic_key(self) -> str:
        """Stable string key identifying this topic for the registry."""
        return "|".join([self.topic, self.location, self.camera or ""])


# --- server -> client messages ---

ServerMessageType = Literal[
    "channelData",
    "metadata",
    "perDay",
    "nightReport",
    "dayChange",
    "detectorStatus",
    "controlReadback",
    "calendarUpdate",
    # Sent on a connection that has had nothing else to carry for a while, so
    # the page can tell a quiet night from a dead socket (see ws/handler.py).
    "heartbeat",
    "error",
]


class ServerMessage(BaseModel):
    type: ServerMessageType
    location: str | None = None
    camera: str | None = None
    date: str | None = None
    data: dict[str, object] | None = None
    message: str | None = None


def json_schemas() -> dict[str, dict[str, Any]]:
    """The protocol's models as OpenAPI component schemas, by name.

    A request is described as the server validates it and a message as the
    server serialises it, which is how FastAPI describes a route's body and
    its response.
    """
    _, schema = models_json_schema(
        [(SubscribeRequest, "validation"), (ServerMessage, "serialization")],
        ref_template="#/components/schemas/{model}",
    )
    schemas: dict[str, dict[str, Any]] = schema["$defs"]
    return schemas
