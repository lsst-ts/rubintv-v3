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

"""FastAPI application factory and lifespan.

The lifespan builds the pieces (S3 clients, the store and its disk cache,
the WebSocket service, the Redis readers, the poll engine), starts the
engine, the WebSocket service and the Redis readers in that order, and
stops them in reverse at shutdown. Each step of the shutdown runs whether
or not the one before it failed.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from datetime import timedelta
from importlib.resources import as_file, files
from pathlib import Path
from typing import Any

import lsst.ts.rubintv.api.guide as guide_api
import structlog
from fastapi import FastAPI, Request, WebSocket, status
from fastapi.responses import JSONResponse, RedirectResponse
from lsst.ts.rubintv import __version__, legacy_redirects
from lsst.ts.rubintv.api import (
    admin,
    data,
    health,
    nightreport,
    proxy,
)
from lsst.ts.rubintv.config.loader import load_models
from lsst.ts.rubintv.config.settings import Settings, get_settings
from lsst.ts.rubintv.cross_site import CrossSiteMiddleware
from lsst.ts.rubintv.data.blocknames import (
    INTERIM_ISSUE_NAMES,
    BlockNameService,
    load_snapshot,
)
from lsst.ts.rubintv.data.cache import DiskCache, SliceWriter
from lsst.ts.rubintv.data.consdb import ConsDbClient, read_token
from lsst.ts.rubintv.data.controls import ControlStore, DetectorStore, RedisLink
from lsst.ts.rubintv.data.guide import GuideService
from lsst.ts.rubintv.data.metadata import MetadataCache, MetadataUnavailable
from lsst.ts.rubintv.data.nightreport import NightReportFetcher
from lsst.ts.rubintv.data.redis_inputs import RedisInputs
from lsst.ts.rubintv.data.source import S3Poller
from lsst.ts.rubintv.data.store import EventStore
from lsst.ts.rubintv.data.tasks import PollEngine
from lsst.ts.rubintv.data.thumbs import ThumbnailCache
from lsst.ts.rubintv.logging import configure_logging, get_logger
from lsst.ts.rubintv.middleware import CompressionMiddleware, CorrelationMiddleware
from lsst.ts.rubintv.s3.client import S3ClientPool, S3Unavailable
from lsst.ts.rubintv.spa import mount_spa
from lsst.ts.rubintv.state import AppState
from lsst.ts.rubintv.subapps import mount_subapps
from lsst.ts.rubintv.ws import protocol
from lsst.ts.rubintv.ws.ddv import DdvBridge
from lsst.ts.rubintv.ws.handler import WsService

log = get_logger(__name__)


def _resolve_models_path(configured: Path | None) -> Path:
    """Locate the models YAML.

    When ``configured`` is set (via ``RUBINTV_MODELS_PATH``) it wins, allowing
    a site to mount its own config. Otherwise fall back to the copy packaged
    in ``lsst.ts.rubintv.models`` so the app works from any CWD once installed
    (pip, conda, or EUPS) — not just from a checkout where ``config/`` happens
    to sit next to the process.
    """
    if configured is not None:
        return configured
    resource = files("lsst.ts.rubintv.models").joinpath("models_data.yaml")
    # The packaged file is a real file on disk for wheel/conda installs,
    # which is the only case this handles: from a zipped import as_file
    # makes a temp copy and removes it as the with block is left.
    with as_file(resource) as path:
        return path


def _build_guide(settings: Settings) -> tuple[BlockNameService, GuideService | None]:
    """The observing-block guide's two services.

    The block names always exist (a snapshot ships in the package); the
    ConsDB-backed guide itself only when ``RUBINTV_CONSDB_URL`` is set, and
    then the names service also looks up the test executions among the
    guide's programs. A token file that can't be read is logged and
    treated as "no token" (see ``read_token``) so an unpopulated secret
    never blocks startup.
    """
    guide: GuideService | None = None
    if settings.consdb_url:
        client = ConsDbClient(
            settings.consdb_url, read_token(settings.consdb_token_file)
        )
        guide = GuideService(
            client,
            list(settings.guide_instruments),
            since_day_obs=settings.guide_since,
            max_gap=timedelta(minutes=settings.guide_max_gap_minutes),
            poll_interval=settings.guide_poll_interval_seconds,
            page_size=settings.guide_page_size,
            cache_dir=settings.cache_dir,
        )
        log.info(
            "guide.enabled",
            consdb_url=settings.consdb_url,
            instruments=list(settings.guide_instruments),
        )
    else:
        log.info("guide.disabled", reason="no consdb_url configured")
    block_names = BlockNameService(
        {**load_snapshot(), **INTERIM_ISSUE_NAMES},
        zephyr_url=settings.zephyr_url,
        zephyr_token=read_token(settings.zephyr_token_file),
        jira_url=settings.jira_url,
        jira_credential=read_token(settings.jira_token_file),
        project_key=settings.zephyr_project_key,
        refresh_interval=settings.block_names_refresh_seconds,
        programs=guide.programs if guide else None,
    )
    return block_names, guide


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Assemble and tear down application state.

    Order: config -> S3 pool -> store/bus -> warm-start from cache ->
    metadata cache -> start the poll engine. Readiness flips once every
    location's first current-day poll has ended, failed or stalled (the
    poll engine fires the callback).
    """
    settings: Settings = app.state.settings
    log.info("startup.begin", site=settings.site, version=__version__)

    models_path = _resolve_models_path(settings.models_path)
    models = load_models(models_path, site=settings.site)
    s3 = S3ClientPool(models.locations, default_endpoint=settings.s3_endpoint_url)
    # Cold-init every client up front in parallel so the first poll cycle
    # (and the first API request that lands during it) doesn't pay the
    # boto3 session-creation cost for each location serially. A location
    # whose clients can't be built is carried as unavailable; the start
    # fails only if none can.
    await s3.warm_up()
    log.info(
        "s3.pool.ready",
        locations=[loc.name for loc in models.locations],
        unavailable=s3.unavailable(),
    )
    buckets = {loc.name: loc.bucket for loc in models.locations}

    store = EventStore(reconcile_dry_run=settings.reconcile_dry_run)
    if settings.reconcile_dry_run:
        # Loud: in this mode deleted objects are never dropped from the index,
        # so the UI keeps offering data the bucket no longer has.
        log.warning("store.reconcile.dry_run_enabled")
    # The poller uses a dedicated client per location so its sustained
    # list_objects_v2 traffic doesn't share an HTTP connection pool with
    # the interactive handlers (metadata fetches, proxy GETs).
    poller = S3Poller(s3.poller_client_for)
    for loc in models.locations:
        poller.register_bucket(loc.name, loc.bucket)

    # Warm start: seed from disk cache if present (never trusted as truth —
    # the historical scan reconciles against S3).
    cache = DiskCache(settings.cache_dir)
    warm_start = False
    if cache.enabled:
        # Slices of a camera the config no longer has are left on disk and
        # not loaded: nothing would list them again or show them.
        snapshot = cache.load_all(
            {(loc.name, cam.name) for loc in models.locations for cam in loc.cameras}
        )
        store.load_snapshot(snapshot)
        loc_cams = len(snapshot)
        slices = sum(len(d) for d in snapshot.values())
        # A warm start means the calendar is already populated from cache, so
        # the ongoing scan is a refresh rather than a cold load. An enabled
        # cache that loaded nothing (empty/first run) is still effectively a
        # cold start, hence gating on slices rather than cache.enabled alone.
        warm_start = slices > 0
        log.info(
            "cache.loaded",
            dir=str(settings.cache_dir),
            location_cameras=loc_cams,
            date_slices=slices,
        )
    else:
        # With a directory configured, the cache has just warned that it
        # couldn't be created (a pod with no volume at /scratch), and why.
        log.info(
            "cache.disabled",
            reason=(
                "no cache_dir configured"
                if settings.cache_dir is None
                else "cache_dir could not be created"
            ),
        )

    metadata = MetadataCache(s3, buckets)
    controls = ControlStore()
    detectors = DetectorStore()
    redis_link = RedisLink()
    ws_service = WsService(store, controls, detectors, redis_link, models)
    block_names, guide = _build_guide(settings)
    state = AppState(
        settings=settings,
        models=models,
        s3=s3,
        store=store,
        metadata=metadata,
        nightreport=NightReportFetcher(s3, buckets),
        controls=controls,
        detectors=detectors,
        ws=ws_service,
        block_names=block_names,
        guide=guide,
        thumbs=ThumbnailCache(),
        cache_enabled=cache.enabled,
        warm_start=warm_start,
    )
    app.state.app_state = state

    redis_inputs = RedisInputs(
        settings.redis_url,
        store.bus,
        controls,
        detectors,
        models.redis_detectors,
        control_keys=[
            *(menu.key for menu in models.admin_redis_menus),
            settings.witness_detector_key,
        ],
        link=redis_link,
    )

    # Cache writes are blocking file I/O (json.dumps + write per slice). The
    # full-snapshot rewrite is thousands of files (~45MB / 5.5k slices on the
    # PVC); running it inline would stall the event loop — every HTTP request,
    # WS send and the 1s poll cycle — for its whole multi-second duration. So
    # the files are written on worker threads, a batch of slices to a hop,
    # and the loop does only the encoding: the threads must not read the
    # index (see ``SliceWriter``).
    slice_writer = SliceWriter(cache, store.date_index)

    async def write_cache(location: str | None = None) -> None:
        # One location's slices (after its own full sweep), or all of them.
        if not cache.enabled:
            return
        await slice_writer.write(
            [
                (loc, camera, date)
                for (loc, camera), dates in store.snapshot().items()
                if location is None or loc == location
                for date in dates
            ]
        )

    async def warm_metadata(location: str, camera: str) -> None:
        # Pre-fetch the most recent dates' metadata into the LRU after the
        # recent scan, so the first table view of a recent date is a warm hit.
        # Capped by the configured window and by the dates actually present;
        # reading a date caches it, and it is compressed here too, as the
        # first page to open it will want it. One that can't be read is left
        # for the first page that asks.
        n = settings.metadata_preload_days
        if n <= 0:
            return
        dates = store.calendar(location, camera)[:n]
        for date in dates:
            with suppress(MetadataUnavailable):
                doc = await metadata.get(location, camera, date)
                await metadata.gzipped(location, camera, date, doc)
        if dates:
            log.info(
                "metadata.preloaded",
                location=location,
                camera=camera,
                dates=len(dates),
            )

    engine = PollEngine(
        models,
        store,
        poller,
        poll_interval=settings.poll_interval_seconds,
        previous_day_refresh=settings.previous_day_refresh_seconds,
        recent_window_days=settings.recent_window_days,
        recent_refresh=settings.recent_refresh_seconds,
        recent_known_days=settings.recent_known_days,
        on_ready=lambda: setattr(state, "ready", True),
        cache_writer=write_cache,
        # Just the slices a scan changed, so the disk cache fills in as
        # history is discovered rather than only every 12h / at shutdown;
        # and gone again for the dates a scan found deleted, so a vanished
        # date doesn't reseed the calendar on the next warm start.
        cache_slice_writer=slice_writer.write,
        cache_slice_deleter=slice_writer.delete,
        metadata_warmer=warm_metadata,
    )
    # Expose the engine's scan-progress to the status endpoint: the global
    # loading flag plus the per-camera readiness map, and each location's
    # own polling beside the flags that sum them.
    state.historical_loading = lambda: engine.historical_loading
    state.camera_status = engine.camera_status
    state.location_status = engine.location_status
    state.s3_healthy = lambda: engine.s3_healthy
    state.s3_slow = lambda: engine.s3_slow
    state.s3_last_cycle_seconds = lambda: engine.s3_last_cycle_seconds
    state.poll_stalled = engine.poll_stalled
    state.last_poll_age_seconds = engine.last_poll_age_seconds
    state.cache_write_error = lambda: cache.write_error
    state.cache_write_stalled_seconds = engine.cache_write_stalled_seconds

    # Admin handles: the Redis manager (control writes / flush) and the
    # flush-historical action that clears the disk + in-memory cache and kicks
    # an immediate cold rescan.
    state.redis = redis_inputs

    async def flush_historical() -> int:
        # Not while the rescan an earlier flush started is still refilling
        # the store (raises ``RescanInFlight``, which the endpoint reports):
        # this one would empty it again and start the cold load over.
        engine.ensure_no_rescan_in_flight()
        # cache.clear() unlinks thousands of files; run it off the loop so the
        # admin request (and everything else) isn't stalled for its duration.
        removed = await asyncio.to_thread(cache.clear)
        store.clear()
        # The poller is stateless, so the rescan re-lists the bucket and
        # refills the emptied store with nothing further to undo here. It
        # also puts the scan progress the status endpoint reports back to
        # the start. The endpoint logs the flush, with who asked for it.
        engine.trigger_rescan()
        return removed

    state.flush_historical = flush_historical
    state.backfill_date = engine.scan_date

    engine.start()
    ws_service.start()
    block_names.start()
    if guide is not None:
        guide.start()
    await redis_inputs.start()
    log.info("startup.complete", locations=[loc.name for loc in models.locations])

    try:
        yield
    finally:
        log.info("shutdown.begin")
        steps: list[tuple[str, Callable[[], object]]] = [
            ("redis", redis_inputs.stop),
        ]
        if guide is not None:
            steps.append(("guide", guide.stop))
        steps += [
            ("block names", block_names.stop),
            ("websocket", ws_service.stop),
            ("polls", engine.stop),
            ("cache", write_cache),
            ("thumbnails", state.thumbs.close),
            ("metadata", metadata.close),
            ("s3", s3.close),
        ]
        for name, step in steps:
            await _shutdown_step(name, step)
        log.info("shutdown.complete")


async def _shutdown_step(name: str, step: Callable[[], object]) -> None:
    """Run one step of the shutdown; a failure is logged, not raised.

    Each step stops or releases something of its own. Run one after
    another with nothing between, the first to fail took the rest with it:
    the cache went unwritten and the threads unstopped because, say, Redis
    had gone.
    """
    try:
        result = step()
        if inspect.isawaitable(result):
            await result
    except Exception:
        log.exception("shutdown.step.failed", step=name)


def _describe_ws_protocol(app: FastAPI) -> None:
    """Add the WebSocket protocol's models to the app's OpenAPI document.

    FastAPI describes HTTP routes only, so nothing about ``/ws`` would reach
    the document, nor the frontend types generated from it. The models go in
    as component schemas with no path that uses them.
    """
    rest_openapi = app.openapi

    def openapi() -> dict[str, Any]:
        # FastAPI builds the document on the first call and keeps it, so
        # the schemas are added that once.
        described = app.openapi_schema is not None
        spec = rest_openapi()
        if not described:
            spec.setdefault("components", {}).setdefault("schemas", {}).update(
                protocol.json_schemas()
            )
        return spec

    app.openapi = openapi  # type: ignore[method-assign]


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the FastAPI app.

    Args:
        settings: Override settings (tests inject these). Defaults to the
            process settings from the environment.
    """
    settings = settings or get_settings()
    configure_logging(json_logs=settings.json_logs, level=settings.log_level)

    app = FastAPI(title="RubinTV", version=__version__)
    app.state.settings = settings
    # Re-bind the lifespan now that settings are on app.state.
    app.router.lifespan_context = lifespan

    # Refuse what another site's page sends through a logged-in user's
    # browser. Added first, which puts it innermost: a refusal then shows in
    # the access log like any other response.
    app.add_middleware(
        CrossSiteMiddleware, trusted_origins=settings.trusted_origin_list
    )
    app.add_middleware(CorrelationMiddleware)
    # Gzip the JSON API and the SPA's text; media passes through
    # untouched. The page's whole-night metadata reply (10 MB and more)
    # arrives here gzipped by its handler and is passed through too.
    app.add_middleware(CompressionMiddleware)

    @app.exception_handler(S3Unavailable)
    async def s3_unavailable(request: Request, exc: S3Unavailable) -> JSONResponse:
        # A location with no S3 client (see ``S3ClientPool``): a request for
        # its media or its night report says so. Unhandled, it would read
        # as a fault in the app.
        return JSONResponse(
            {"detail": str(exc)}, status_code=status.HTTP_503_SERVICE_UNAVAILABLE
        )

    # The whole app is served under this prefix (default /rubintv), so external
    # deep links from the previous app resolve. The prefix carries no trailing
    # slash, so f"{prefix}/api" yields "/rubintv/api"; an empty prefix serves
    # everything at the root.
    prefix = settings.path_prefix

    app.include_router(health.router, prefix=f"{prefix}/api/health", tags=["health"])
    app.include_router(data.router, prefix=f"{prefix}/api", tags=["data"])
    app.include_router(guide_api.router, prefix=f"{prefix}/api", tags=["guide"])
    app.include_router(
        nightreport.router, prefix=f"{prefix}/api", tags=["nightly-summary"]
    )
    app.include_router(admin.router, prefix=f"{prefix}/api", tags=["admin"])
    app.include_router(proxy.router, prefix=f"{prefix}/api", tags=["proxy"])

    @app.websocket(f"{prefix}/ws")
    async def ws_endpoint(socket: WebSocket) -> None:
        state: AppState = app.state.app_state
        await state.ws.handle(socket)

    _describe_ws_protocol(app)

    # DDV job relay. The client path matches the address baked into the DDV
    # build (DDV_CLIENT_WS_ADDRESS, default rubintv/ws/ddv, plus /client).
    # Worker pods connect on the internal endpoint (v2 served this
    # at the unprefixed /ws/worker; the pods' target URL is deployment
    # config, updated alongside this app). That endpoint is under the
    # prefix, which the public ingress routes, so the bridge refuses a
    # worker handshake that came through a proxy.
    ddv_bridge = DdvBridge()
    app.state.ddv_bridge = ddv_bridge

    @app.websocket(f"{prefix}/ws/ddv/client")
    async def ddv_client_endpoint(socket: WebSocket) -> None:
        # Who holds the socket (the login the ingress passes on) goes on
        # every line logged while it is served.
        user = socket.headers.get("x-auth-request-user")
        with structlog.contextvars.bound_contextvars(user=user):
            await ddv_bridge.handle_client(socket)

    @app.websocket(f"{prefix}/internal/ddv/worker")
    async def ddv_worker_endpoint(socket: WebSocket) -> None:
        await ddv_bridge.handle_worker(socket)

    # Optional sub-apps (DDV, exp_checker). Each is isolated: a failure to
    # mount is logged and skipped, never blocking the main app.
    mounted = mount_subapps(app, settings)
    app.state.subapps = mounted

    # These two are ``async``, like the data and health routes every page
    # fetches on arrival, so they never wait for a worker thread. (The
    # Admin page's own GETs in api/admin.py are sync handlers.)
    @app.get(f"{prefix}/api/subapps", tags=["subapps"])
    async def list_subapps() -> dict[str, list[str]]:
        """Mounted sub-app paths, for the frontend nav."""
        return {"mounted": app.state.subapps}

    @app.get(f"{prefix}/api/config", tags=["config"])
    async def app_config() -> dict[str, str]:
        """Deployment bootstrap the SPA reads at startup.

        ``site`` is the deployment site name (``RAPID_ANALYSIS_LOCATION``:
        ``summit``, ``usdf-k8s``, ``local`` …). The frontend uses it for the
        header's non-prod notice: a ``local``, ``gha`` or ``test`` site is
        flagged whatever the instance env says. The processing banner goes
        by the location in view, not by this.
        """
        return {"site": settings.site}

    # Bare "/" sits outside the prefix, so nothing above answers it — yet
    # the deployment chart's readiness probe (and anyone hitting the host
    # root) GETs exactly that. Redirect into the SPA: Kubernetes httpGet
    # probes count any 2xx/3xx as healthy.
    if prefix:

        @app.get("/", include_in_schema=False)
        async def root_redirect() -> RedirectResponse:
            return RedirectResponse(f"{prefix}/")

    # Translate legacy /rubintv deep links (old URL shapes: date-in-path,
    # type/visit events, reversed current/{channel}) to the new SPA routes.
    # Registered before the SPA catch-all so it isn't swallowed.
    app.include_router(legacy_redirects.build_router(prefix))

    # Serve the built SPA last so its deep-link catch-all never shadows the
    # API, WebSocket, or sub-app routes registered above.
    mount_spa(
        app,
        settings.spa_dist,
        prefix,
        settings.instance_env,
        settings.frame_ancestor_list,
    )

    return app
