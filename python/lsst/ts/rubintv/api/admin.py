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

"""Admin control endpoints.

The site-wide actions (``/admin/controls/set`` and those after it) write to
Redis, all but ``/admin/flush-historical``, which clears the disk cache and
the in-memory index. What Redis then holds comes back through the Redis
readers, which keep the in-memory ``ControlStore`` up to date; the ``GET``
endpoints here answer from that store. The per-location
``POST .../admin/controls`` writes to that store alone: it reaches nothing
outside this process, and the page doesn't call it.

Writes are gated on the admin user list: a location's own for the
per-location write, any location's for the site-wide actions. The
authenticated user arrives in ``X-Auth-Request-User``, which Gafaelfawr's
ingress sets from the login session.
"""

from __future__ import annotations

from typing import NoReturn

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from lsst.ts.rubintv import __version__
from lsst.ts.rubintv.api.deps import get_app_state, get_location
from lsst.ts.rubintv.api.schemas import (
    AdminActionOut,
    AdminMenuItemOut,
    AdminMenuOut,
    AdminMenusOut,
    AdminStatusOut,
    DetectorOut,
    DetectorsConfigOut,
)
from lsst.ts.rubintv.build_info import commit_date, git_sha, is_release
from lsst.ts.rubintv.config.models import Location
from lsst.ts.rubintv.data.redis_inputs import READBACK_SUFFIX, RedisUnavailable
from lsst.ts.rubintv.logging import get_logger
from lsst.ts.rubintv.state import AppState
from pydantic import BaseModel

log = get_logger(__name__)

router = APIRouter()

# Cluster-set restart keys are derived from the set's status key by swapping
# the CLUSTER_STATUS_ prefix for RUBINTV_CONTROL_RESET_ (matches the original
# app).
_STATUS_PREFIX = "CLUSTER_STATUS_"
_RESET_PREFIX = "RUBINTV_CONTROL_RESET_"
# The control namespace. The Admin page's free-form box writes under it, as
# V2's did, so any key here may be set.
_CONTROL_PREFIX = "RUBINTV_CONTROL_"


class ControlValue(BaseModel):
    key: str
    value: str


class ControlsOut(BaseModel):
    values: dict[str, str]


def _deny(request: Request, user: str | None, detail: str, **fields: str) -> NoReturn:
    """Log a refused admin request, then refuse it (403).

    ``user`` is ``None`` when no login reached the app (no header), which is
    what a broken ingress looks like; otherwise a logged-in user who isn't on
    the list.
    """
    log.warning(
        "admin.denied",
        user=user,
        reason="no_user" if user is None else "not_admin",
        path=request.url.path,
        **fields,
    )
    raise HTTPException(status.HTTP_403_FORBIDDEN, detail)


def require_admin(
    request: Request,
    location: Location = Depends(get_location),
    x_auth_request_user: str | None = Header(default=None),
) -> str:
    """Ensure the caller is an admin for this location.

    ``"*"`` in ``admin_users`` means *any authenticated user*: the config's
    convention for open deployments (base/tucson/local), where there is no
    per-user gating. It only gets this far when
    ``RUBINTV_ALLOW_ADMIN_WILDCARD`` is set; otherwise the loader takes it
    out of the list. An empty header is no user.
    """
    user = x_auth_request_user or None
    if user is not None and (
        "*" in location.admin_users or user in location.admin_users
    ):
        return user
    _deny(
        request,
        user,
        "admin access required for this location",
        location=location.name,
    )


@router.get("/locations/{location}/admin/controls", response_model=ControlsOut)
def get_controls(
    location: Location = Depends(get_location),
    state: AppState = Depends(get_app_state),
) -> ControlsOut:
    return ControlsOut(values=state.controls.all(location.name))


@router.post("/locations/{location}/admin/controls", response_model=ControlValue)
def set_control(
    body: ControlValue,
    location: Location = Depends(get_location),
    state: AppState = Depends(get_app_state),
    user: str = Depends(require_admin),
) -> ControlValue:
    # Same key bound as the site-wide ``controls/set`` below: the readback
    # store is served to any client, so an unconstrained key would let an
    # admin (or anything past the auth proxy) park arbitrary key/values in a
    # publicly readable namespace.
    if not control_key_allowed(state, body.key):
        log.warning(
            "admin.control.rejected",
            user=user or "?",
            location=location.name,
            key=body.key,
        )
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"control key not permitted: {body.key}"
        )
    log.info(
        "admin.control.set_local",
        user=user or "?",
        location=location.name,
        key=body.key,
    )
    state.controls.set(location.name, body.key, body.value)
    return body


# --- Site-wide control / cluster-status config (not per-location) -----------
#
# The Redis ``redis_detectors`` streams and ``admin_redis_menus`` are defined
# at the top level of the config, not under a location, so these endpoints are
# site-wide. Readback values are published under the ``"*"`` key (see
# ``redis_inputs.py``).


@router.get("/admin/controls", response_model=ControlsOut)
def get_site_controls(
    state: AppState = Depends(get_app_state),
) -> ControlsOut:
    return ControlsOut(values=state.controls.all("*"))


@router.get("/admin/menus", response_model=AdminMenusOut)
def get_admin_menus(
    state: AppState = Depends(get_app_state),
) -> AdminMenusOut:
    return AdminMenusOut(
        menus=[
            AdminMenuOut(
                title=menu.title,
                key=menu.key,
                items=[AdminMenuItemOut(label=item.label) for item in menu.items],
                readback_prefix=menu.readback_prefix,
            )
            for menu in state.models.admin_redis_menus
        ]
    )


@router.get("/detectors/config", response_model=DetectorsConfigOut)
def get_detectors_config(
    state: AppState = Depends(get_app_state),
) -> DetectorsConfigOut:
    return DetectorsConfigOut(
        detectors=[
            DetectorOut(key=d.key, name=d.name) for d in state.models.redis_detectors
        ]
    )


# --- Site-wide admin actions ------------------------------------------------
#
# The admin page is global (one per deployment). Read endpoints are open; the
# write/destructive actions are gated on the site admin user list. Control
# writes are plain Redis ``SET``s via the RedisInputs manager; the readback
# arrives asynchronously on the admin WS topic, so these return immediately.


def is_site_admin(state: AppState, x_auth_request_user: str | None) -> bool:
    """Whether ``x_auth_request_user`` is a site admin (non-raising).

    ``admin_users`` is the same site-wide list on every location (the loader
    copies the site's ``admin_for`` entry), so 'admin for any location' is
    equivalent to 'site admin'. ``"*"`` means any authenticated user. An
    empty header is no user.
    """
    if not x_auth_request_user:
        return False
    return any(
        "*" in loc.admin_users or x_auth_request_user in loc.admin_users
        for loc in state.models.locations
    )


def require_site_admin(
    request: Request,
    state: AppState = Depends(get_app_state),
    x_auth_request_user: str | None = Header(default=None),
) -> str:
    """Ensure the caller is an admin for *any* location in this deployment."""
    user = x_auth_request_user or None
    if user is None or not is_site_admin(state, user):
        _deny(request, user, "admin access required")
    return user


def allowed_control_keys(state: AppState) -> set[str]:
    """The Redis keys the config defines for the admin UI to write.

    The admin menu keys, the witness-detector key, the head-node reset key,
    and the per-set cluster reset keys derived from the ``redis_detectors``
    status keys (the same derivation ``restart_workers`` uses). With the
    default settings and ``CLUSTER_STATUS_`` detector keys they all sit
    under ``RUBINTV_CONTROL_``; listing them keeps an overridden key
    writable. A detector key without that prefix is its own reset key.
    """
    keys = {menu.key for menu in state.models.admin_redis_menus}
    keys.add(state.settings.witness_detector_key)
    keys.add(state.settings.reset_head_node_key)
    for detector in state.models.redis_detectors:
        keys.add(detector.key.replace(_STATUS_PREFIX, _RESET_PREFIX, 1))
    return keys


def control_key_allowed(state: AppState, key: str) -> bool:
    """Whether the admin endpoints may ``SET`` this key.

    The key is caller-supplied; without a bound, an admin (or anything that
    reached the pod past the auth proxy) could ``SET`` any key the analysis
    cluster consumes, such as its stream or status keys. Writes are confined
    to the ``RUBINTV_CONTROL_`` namespace (where V2's free-form box wrote,
    by prefixing what was typed) plus any configured key outside it.

    A ``*_READBACK`` key is never writable, though it sits in the namespace:
    it is the analysis side's acknowledgement of a control, and one written
    from here would show on the Admin page as a setting the cluster took up.
    """
    if key.endswith(READBACK_SUFFIX):
        return False
    return key.startswith(_CONTROL_PREFIX) or key in allowed_control_keys(state)


async def _set_redis(state: AppState, key: str, value: str) -> AdminActionOut:
    """Write one control key, mapping a missing Redis to a 503."""
    if state.redis is None or not state.redis.enabled:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "redis is not configured"
        )
    try:
        await state.redis.set_value(key, value)
    except RedisUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    return AdminActionOut(ok=True, detail=f"set {key}")


@router.get("/admin/status", response_model=AdminStatusOut)
def get_admin_status(
    state: AppState = Depends(get_app_state),
    x_auth_request_user: str | None = Header(default=None),
) -> AdminStatusOut:
    return AdminStatusOut(
        version=__version__,
        git_sha=git_sha(),
        commit_date=commit_date(),
        is_release=is_release(),
        redis_enabled=state.redis is not None and state.redis.enabled,
        redis_connected=state.redis is not None and state.redis.link.connected,
        cache_enabled=state.cache_enabled,
        witness_detector_key=state.settings.witness_detector_key,
        is_admin=is_site_admin(state, x_auth_request_user),
        user=x_auth_request_user or None,
    )


@router.post("/admin/controls/set", response_model=AdminActionOut)
async def set_site_control(
    body: ControlValue,
    state: AppState = Depends(get_app_state),
    user: str = Depends(require_site_admin),
) -> AdminActionOut:
    """Write a control key/value from the menus or the free-form box.

    A key outside the control namespace (see ``control_key_allowed``) is
    rejected 400 rather than blindly SET, so this endpoint can't be used to
    write the analysis cluster's other keys.
    """
    if not control_key_allowed(state, body.key):
        log.warning("admin.control.rejected", user=user or "?", key=body.key)
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"control key not permitted: {body.key}"
        )
    log.info("admin.control.set", user=user or "?", key=body.key, value=body.value)
    return await _set_redis(state, body.key, body.value)


@router.post("/admin/witness-detector", response_model=AdminActionOut)
async def set_witness_detector(
    body: ControlValue,
    state: AppState = Depends(get_app_state),
    user: str = Depends(require_site_admin),
) -> AdminActionOut:
    """Write the witness-detector value to its configured control key."""
    key = state.settings.witness_detector_key
    log.info("admin.control.set", user=user or "?", key=key, value=body.value)
    return await _set_redis(state, key, body.value)


@router.post("/admin/reset-head-node", response_model=AdminActionOut)
async def reset_head_node(
    state: AppState = Depends(get_app_state),
    user: str = Depends(require_site_admin),
) -> AdminActionOut:
    """Trigger a head-node reset by writing its sentinel control value."""
    log.warning("admin.reset_head_node", user=user or "?")
    return await _set_redis(
        state,
        state.settings.reset_head_node_key,
        state.settings.reset_head_node_value,
    )


@router.post("/detectors/{set_name}/restart", response_model=AdminActionOut)
async def restart_workers(
    set_name: str,
    state: AppState = Depends(get_app_state),
    user: str = Depends(require_site_admin),
) -> AdminActionOut:
    """Restart a cluster set's workers.

    Resolves the set's status key from ``redis_detectors`` config, derives the
    reset key (``CLUSTER_STATUS_X`` -> ``RUBINTV_CONTROL_RESET_X``) and writes
    the ``reset`` sentinel (matching the original app).
    """
    detector = next(
        (d for d in state.models.redis_detectors if d.name == set_name), None
    )
    if detector is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, f"unknown detector set: {set_name}"
        )
    reset_key = detector.key.replace(_STATUS_PREFIX, _RESET_PREFIX, 1)
    log.warning("admin.restart_workers", user=user or "?", set=set_name)
    return await _set_redis(state, reset_key, "reset")


@router.post("/admin/flush-historical", response_model=AdminActionOut)
async def flush_historical(
    state: AppState = Depends(get_app_state),
    user: str = Depends(require_site_admin),
) -> AdminActionOut:
    """Clear the disk + in-memory historical cache and trigger a cold
    rescan."""
    if state.flush_historical is None:  # pragma: no cover - always wired
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "flush not available")
    log.warning("admin.flush_historical.request", user=user or "?")
    removed = await state.flush_historical()
    return AdminActionOut(ok=True, detail=f"cleared {removed} cached slices")


@router.post("/admin/flush-redis", response_model=AdminActionOut)
async def flush_redis(
    state: AppState = Depends(get_app_state),
    user: str = Depends(require_site_admin),
) -> AdminActionOut:
    """Danger zone: flush the entire Redis database."""
    log.warning("admin.flush_redis.request", user=user or "?")
    if state.redis is None or not state.redis.enabled:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "redis is not configured"
        )
    try:
        await state.redis.flushdb()
    except RedisUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    return AdminActionOut(ok=True, detail="redis flushed")
