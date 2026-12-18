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

"""Serve the built SPA with a deep-link catch-all.

In production the React build (``web/dist``) is served by FastAPI: hashed
assets under ``/assets``, and a catch-all that returns ``index.html`` for
any non-API path so client-side deep links survive a hard reload (the
multi-tab guarantee, Decision 7). The assets go out with an ETag and no
``Cache-Control``, so a browser decides for itself how long to keep one;
``index.html`` is sent ``no-cache``.

Registered last, so it never shadows ``/api``, ``/ws``, or sub-app mounts.
If the build directory is absent (dev, where Vite serves the SPA), the
catch-all is not installed.

One image serves every deployment, whatever its prefix, so the build can't
know where it lives: Vite builds with a relative base (``./``) and
``index.html`` is rewritten once, when the app starts
(:func:`render_index`).

The page is sent with a ``frame-ancestors`` policy, so only pages of the
app's own origin (and any listed in ``RUBINTV_FRAME_ANCESTORS``) can show
it in a frame. A page elsewhere could otherwise lay the Admin page,
invisible, under something of its own and have a logged-in admin click
through to it.
"""

from __future__ import annotations

import html
import json
import re
from collections.abc import Iterable
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from lsst.ts.rubintv.logging import get_logger

log = get_logger(__name__)

# A src/href in the built index.html that is relative to the page (Vite's
# "./" base). Only index.html needs rewriting: the bundle resolves its own
# chunk and asset URLs against import.meta.url, and CSS url()s against the
# stylesheet.
_PAGE_RELATIVE_URL = re.compile(r'(\s(?:src|href)=")\./')

# The element the SPA reads its deployment facts from (web/src/lib/
# deployment.ts). A JSON data block, not a script: it never executes.
DEPLOYMENT_ELEMENT_ID = "rubintv-deployment"

# First path segments (under the prefix) that belong to the backend: the
# API, the WebSocket and the sub-app mounts. The catch-all never answers one
# of these with the SPA. config/models.py reserves the same words, so no
# location can be given one as its name.
BACKEND_MOUNTS = frozenset({"api", "ws", "ddv", "exp_checker", "internal"})


def render_index(page: str, prefix: str, instance_env: str) -> str:
    """Fit the built ``index.html`` to this deployment.

    Two changes. Page-relative ``./`` URLs become absolute ``{prefix}/``
    ones: a deep link such as ``{prefix}/summit/lsstcam`` would otherwise
    send ``./assets/…`` to ``{prefix}/summit/assets/…``. And a JSON block
    before ``</head>`` gives the SPA its prefix (the router basename, and the
    root of every fetch and WebSocket URL) and the instance env (the dev
    strip, ``{dev}`` link templates) before it renders.
    """
    rooted = html.escape(prefix, quote=True)
    page = _PAGE_RELATIVE_URL.sub(lambda m: f"{m.group(1)}{rooted}/", page)
    # "<" escaped so no value can close the element early.
    data = json.dumps({"prefix": prefix, "env": instance_env}).replace("<", "\\u003c")
    block = (
        f'<script id="{DEPLOYMENT_ELEMENT_ID}" type="application/json">{data}</script>'
    )
    if "</head>" not in page:
        # Vite always emits a <head>. Without the block the SPA falls back to
        # the build's "./" base and can't route, so say why.
        log.warning("spa.index_without_head", reason="deployment block not added")
        return page
    return page.replace("</head>", f"{block}</head>", 1)


def mount_spa(
    app: FastAPI,
    dist_dir: Path | None,
    prefix: str = "",
    instance_env: str = "prod",
    frame_ancestors: Iterable[str] = (),
) -> bool:
    """Serve the SPA from ``dist_dir``; returns True if mounted.

    The app is served beneath ``prefix`` (e.g. ``/rubintv``), so the catch-all
    and the hashed-asset mount live there too, and ``index.html`` is rendered
    once here to request its assets at ``{prefix}/assets`` and to tell the SPA
    its prefix and ``instance_env``. ``frame_ancestors`` are the origins,
    besides the app's own, whose pages may show it in a frame.
    """
    if dist_dir is None or not (dist_dir / "index.html").is_file():
        log.info("spa.skip", reason="no build directory", dir=str(dist_dir))
        return False

    index = render_index(
        (dist_dir / "index.html").read_text(encoding="utf-8"), prefix, instance_env
    )
    assets = dist_dir / "assets"
    if assets.is_dir():
        app.mount(f"{prefix}/assets", StaticFiles(directory=assets), name="assets")

    # index.html must NOT be heuristically cached by the browser: the :deploy
    # image tag is mutable, so after a repush the hashed bundle filenames
    # change. A stale cached index would request the previous build's bundles
    # (now 404) and the page would break until a hard refresh. no-cache forces
    # revalidation so a new deploy is picked up. (The hashed /assets are
    # content-addressed and safe for the browser to keep.)
    #
    # Views opened with ?headerless are made to be framed (LOVE does). At
    # the summit LOVE is served from the app's own hostname, so 'self' lets
    # it through; an embedder elsewhere has to be listed.
    headers = {
        "Cache-Control": "no-cache",
        "Content-Security-Policy": " ".join(
            ["frame-ancestors", "'self'", *frame_ancestors]
        ),
    }

    def _index_response() -> HTMLResponse:
        return HTMLResponse(index, headers=headers)

    # A visit to the bare prefix (e.g. /rubintv) must also serve the SPA; the
    # catch-all below only matches paths *under* the prefix.
    #
    # Both handlers are ``async`` so the index never waits for a worker
    # thread (FastAPI runs a sync handler on a shared pool, which slow work
    # can fill): every page load needs it, and the chart's readiness probe
    # ends at it (the kubelet follows the redirect from bare "/"). The
    # catch-all's look for a real file is a stat or two of the image's own
    # disk.
    if prefix:

        @app.get(prefix, include_in_schema=False)
        async def spa_root() -> HTMLResponse:
            return _index_response()

    @app.get(f"{prefix}/{{full_path:path}}", include_in_schema=False)
    async def spa_catch_all(full_path: str) -> Response:
        # API/WS/sub-app routes are registered before this and take
        # precedence; anything reaching here that looks like an API call is
        # a genuine 404, not an SPA route. full_path is relative to the prefix,
        # so the first segment is the same whatever the prefix. The whole
        # segment is compared: a location called "wstest" is a page.
        if full_path.split("/", 1)[0] in BACKEND_MOUNTS:
            raise HTTPException(status_code=404)
        # A NUL ("%00"): no file and no page has one in its name, and
        # resolve() below raises ValueError when given one.
        if "\x00" in full_path:
            raise HTTPException(status_code=404)
        # Vite copies web/public/* verbatim into the dist root (the icons,
        # licenses/), so a path naming a real file is a static asset,
        # not an SPA route. resolve() + is_relative_to guards traversal.
        root = dist_dir.resolve()
        candidate = (dist_dir / full_path).resolve()
        # The built index.html itself is never sent as a file: it has the
        # build's "./" URLs and no deployment block, and would go out without
        # the headers above.
        if (
            candidate.is_file()
            and candidate.is_relative_to(root)
            and candidate != root / "index.html"
        ):
            return FileResponse(candidate)
        return _index_response()

    log.info("spa.mounted", dir=str(dist_dir), prefix=prefix, env=instance_env)
    return True
