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

"""Refuse what a browser sends on behalf of a page that isn't this app's.

A user is logged in by a cookie, and a browser attaches that cookie to any
request for this app, whichever page makes it. The ingress then vouches for
the request as the user's own. So a page on another site could, in the
browser of an admin who opened it, post a form at an admin action or open
the WebSocket and read what it carries. Gafaelfawr turns away the
cross-origin requests a browser asks leave for first (preflights) and
passes on the ones it doesn't ("simple" requests: a form post, a WebSocket
handshake), which it leaves to the app. This is the app's part.

The browser itself says where a request came from, in headers a page
can't set or alter: ``Sec-Fetch-Site`` and ``Origin``. A request that can
change something (any method but GET, HEAD and OPTIONS) and every
WebSocket handshake is refused when they name another origin. One with
neither header isn't from a browser (a script, ``curl``), carries no
cookie a page could borrow, and passes. So does a DDV worker pod: its
WebSocket library sends an ``Origin`` made from the address it connects
to, which is the ``Host`` it sends.

The test is same *origin*, not same site: a page on another host of the
same domain (``*.stanford.edu``, ``*.lsst.codes``) is refused as well,
which a ``SameSite`` cookie would not do. A page served from this app's
own origin by another application passes; nothing in a request tells the
two apart.
"""

from __future__ import annotations

from collections.abc import Iterable
from urllib.parse import urlsplit

from lsst.ts.rubintv.logging import get_logger
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

log = get_logger(__name__)

# Methods that only read. A page elsewhere may make these: it can't see
# the answer (the app sends no CORS headers), and nothing changes.
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# ``Sec-Fetch-Site`` values for a request from the app's own pages
# (``same-origin``) or from the user directly, such as a typed address
# (``none``). The others are ``same-site`` and ``cross-site``.
_OWN_FETCH_SITES = frozenset({"same-origin", "none"})

# WebSocket close code for a connection refused on policy grounds. Sent
# before the handshake is accepted, so the caller sees an HTTP 403.
_POLICY_VIOLATION = 1008


def foreign_origin(headers: Headers, trusted: Iterable[str] = ()) -> str | None:
    """Where a request came from, if that isn't this app's own pages.

    Returns ``None`` for a request from the app's own origin, from an
    origin in ``trusted``, or from something other than a browser (neither
    header present). Otherwise returns what to call the sender in the log:
    its ``Origin`` or, lacking one, its ``Sec-Fetch-Site``.

    ``Sec-Fetch-Site`` is the browser's own verdict and is used when
    present. Without it (older browsers, and WebSocket handshakes in some
    current ones) the ``Origin`` is compared with the ``Host`` the request
    was sent to. The ingress passes ``Host`` on as the browser sent it; a
    proxy that rewrites it needs its public origin listed in ``trusted``.
    """
    origin = headers.get("origin")
    if origin is not None and origin.lower().rstrip("/") in trusted:
        return None
    fetch_site = headers.get("sec-fetch-site")
    if fetch_site is not None:
        if fetch_site.lower() in _OWN_FETCH_SITES:
            return None
        return origin or fetch_site
    if origin is None:
        return None
    host = headers.get("host", "")
    # An opaque origin ("null": a sandboxed frame, a file) has no netloc
    # and matches nothing.
    netloc = urlsplit(origin).netloc
    if netloc and netloc.lower() == host.lower():
        return None
    return origin


class CrossSiteMiddleware:
    """Refuse state-changing requests and WebSockets from other origins.

    A plain ASGI middleware over the whole app, sub-apps included, so a
    route added later is covered without having to remember it.
    """

    def __init__(self, app: ASGIApp, trusted_origins: Iterable[str] = ()) -> None:
        self.app = app
        self._trusted = frozenset(o.lower().rstrip("/") for o in trusted_origins)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        kind = scope["type"]
        checked = kind == "websocket" or (
            kind == "http" and scope["method"] not in _SAFE_METHODS
        )
        if not checked:
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        source = foreign_origin(headers, self._trusted)
        if source is None:
            await self.app(scope, receive, send)
            return
        log.warning(
            "http.cross_site_refused",
            kind=kind,
            method=scope.get("method"),
            path=scope["path"],
            origin=source,
            user=headers.get("x-auth-request-user"),
        )
        if kind == "websocket":
            await send({"type": "websocket.close", "code": _POLICY_VIOLATION})
            return
        response = JSONResponse(
            {"detail": "request from another origin refused"}, status_code=403
        )
        await response(scope, receive, send)
