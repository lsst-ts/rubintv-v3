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

"""A minimal ConsDB client: one SQL string in, columns and rows out.

ConsDB's ``pqserver`` exposes ``POST <root>/consdb/query`` taking
``{"query": "<sql>"}`` and answering ``{"columns": [...], "data": [[...]]}``
(capped at a million rows server-side). In the cluster the service is
reached directly (``http://consdb-pq.consdb:8080``) with no auth; from a
laptop it sits behind Gafaelfawr on an RSP host and wants a bearer token.
This mirrors how the Rapid Analysis log explorer reaches the same
endpoint from its Phalanx deployment.

Only the standard library is used: the query runs in a worker thread so
the event loop is never blocked by a slow database.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from lsst.ts.rubintv.logging import get_logger

log = get_logger(__name__)


class ConsDbError(RuntimeError):
    """The query could not be run or its reply could not be read."""


@dataclass(frozen=True)
class QueryResult:
    columns: list[str]
    rows: list[list[Any]]

    def records(self) -> list[dict[str, Any]]:
        """Rows as dicts keyed by column name."""
        return [dict(zip(self.columns, row, strict=True)) for row in self.rows]


def read_token(path: Path | None) -> str | None:
    """Read a bearer token from ``path``; ``None`` when unset, missing or
    empty.

    A missing or unreadable file is logged, not raised: the token gates an
    optional feature (a Zephyr refresh, an out-of-cluster ConsDB), and a
    site whose secret hasn't been populated yet should come up without it
    rather than crash-loop. An empty file is "no token" for the same
    reason, and so a mounted-but-blank secret never sends a bare
    ``Bearer`` header the server would reject outright.

    All whitespace is dropped, not only the ends: no token holds any, and
    one wrapped over lines (pasted from a terminal, or a CRLF file) is
    still one token. Left in, a line break makes ``http.client`` refuse
    the header with an error that quotes it whole (see ``UNSENDABLE``).
    """
    if path is None:
        return None
    try:
        token = "".join(Path(path).expanduser().read_text().split())
    except OSError as exc:
        log.warning("token.unreadable", path=str(path), error=str(exc))
        return None
    return token or None


# What a client says when ``urlopen`` raises a ``ValueError`` of its own,
# before anything is sent: a URL it can't parse, or a header ``http.client``
# won't put on the wire. The exception's text is left out, and the exception
# is not chained, because for a refused header that text is the header:
# ``Invalid header value b'Bearer <the token>'``. These messages are logged
# and served to every user of the guide.
UNSENDABLE = "{} request not sent: its URL or its credential is malformed"


class ConsDbClient:
    """POST SQL to a ConsDB query endpoint."""

    def __init__(self, url: str, token: str | None = None, timeout: float = 120.0):
        self.url = url
        self._token = token
        self._timeout = timeout

    def query_sync(self, sql: str) -> QueryResult:
        """Run ``sql`` and return its result (blocking)."""
        body = json.dumps({"query": sql}).encode("utf-8")
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        try:
            # Request() is inside the try: it is what refuses a URL with no
            # scheme, with the ValueError caught below.
            req = Request(self.url, data=body, headers=headers, method="POST")
            with urlopen(req, timeout=self._timeout) as resp:
                raw = resp.read()
        except HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:500]
            except Exception:  # noqa: BLE001 - the status is the message
                pass
            raise ConsDbError(f"ConsDB HTTP {exc.code}: {exc.reason} {detail}") from exc
        except HTTPException as exc:
            # A reply cut short or not HTTP at all (IncompleteRead,
            # BadStatusLine): http.client's own errors, which are not
            # OSErrors and so used to get past this as something other than
            # a ConsDbError. Named by class: their text can quote the reply.
            raise ConsDbError(
                f"ConsDB's reply could not be read ({type(exc).__name__})"
            ) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise ConsDbError(f"ConsDB unreachable: {exc}") from exc
        except ValueError:
            raise ConsDbError(UNSENDABLE.format("ConsDB")) from None
        try:
            payload = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise ConsDbError(f"ConsDB returned non-JSON: {exc}") from exc
        # A reply of the wrong shape is a ConsDbError, which the guide
        # reports, rather than an AttributeError or a zip() ValueError later.
        if not isinstance(payload, dict):
            raise ConsDbError("ConsDB returned an unexpected reply")
        columns = payload.get("columns")
        rows = payload.get("data")
        if not isinstance(columns, list) or not isinstance(rows, list):
            raise ConsDbError("ConsDB reply lacks 'columns'/'data'")
        if not all(isinstance(r, list) and len(r) == len(columns) for r in rows):
            raise ConsDbError("ConsDB reply has a row unlike its columns")
        return QueryResult(columns=[str(c) for c in columns], rows=rows)

    async def query(self, sql: str) -> QueryResult:
        """Run ``sql`` off the event loop."""
        return await asyncio.to_thread(self.query_sync, sql)
