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

"""Observing-block guide endpoints.

Thin readers over the ``GuideService`` (blocks per instrument, built from
ConsDB) and the ``BlockNameService`` (program key -> description). When no
ConsDB URL is configured the guide is disabled: ``/guide`` says so and the
block endpoint answers 404 for every instrument, so the SPA can hide the
page rather than show an empty timeline. A guide that is configured but
has a setting it can't use is disabled in the same way, and ``/guide``
gives the reason as ``error``, so the SPA can keep the page and say so.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from lsst.ts.rubintv.api.admin import require_site_admin
from lsst.ts.rubintv.api.deps import get_app_state
from lsst.ts.rubintv.api.schemas import (
    AdminActionOut,
    BlockOut,
    GuideBlocksOut,
    GuideConfigOut,
    GuideInstrumentOut,
    GuideStatusOut,
    ProgramNamesOut,
)
from lsst.ts.rubintv.config.models import Models
from lsst.ts.rubintv.logging import get_logger
from lsst.ts.rubintv.state import AppState

router = APIRouter()
log = get_logger(__name__)

# The observing day rolls over at noon UTC (see data/dayobs.py); the timeline
# draws each day_obs row as the 24 h starting then.
DAY_START_UTC_HOUR = 12

# ConsDB instrument -> the RubinTV camera names that show its exposures, where
# they differ. LATISS is the AuxTel camera; everything else matches by name.
_CAMERA_ALIASES: dict[str, tuple[str, ...]] = {"latiss": ("auxtel", "latiss")}


def _instrument_out(models: Models, name: str) -> GuideInstrumentOut:
    """Pair a ConsDB instrument with the camera that shows its data.

    Camera names match ConsDB instrument names (``lsstcam``) except where
    :data:`_CAMERA_ALIASES` says otherwise (``latiss`` -> ``auxtel``);
    prefer a real observing site over a test stand so the block links
    land on the page observers actually use.
    """
    camera_names = _CAMERA_ALIASES.get(name, (name,))
    hits = [
        (loc, cam)
        for loc in models.locations
        for cam in loc.cameras
        if cam.name in camera_names
    ]
    hits.sort(key=lambda pair: pair[0].is_teststand)
    if not hits:
        return GuideInstrumentOut(
            name=name,
            location=None,
            camera=None,
            image_viewer_link=None,
            quicklook_viewer_link=None,
        )
    loc, cam = hits[0]
    return GuideInstrumentOut(
        name=name,
        location=loc.name,
        camera=cam.name,
        image_viewer_link=cam.image_viewer_link,
        quicklook_viewer_link=cam.quicklook_viewer_link,
    )


@router.get("/guide", response_model=GuideConfigOut)
def guide_config(state: AppState = Depends(get_app_state)) -> GuideConfigOut:
    guide = state.guide
    return GuideConfigOut(
        enabled=guide is not None,
        instruments=(
            [_instrument_out(state.models, n) for n in guide.instruments]
            if guide
            else []
        ),
        day_start_utc_hour=DAY_START_UTC_HOUR,
        max_gap_minutes=state.settings.guide_max_gap_minutes,
        error=state.guide_error,
    )


@router.get("/guide/status", response_model=list[GuideStatusOut])
def guide_status(state: AppState = Depends(get_app_state)) -> list[GuideStatusOut]:
    """Each instrument's state, for the Status page; empty with no guide.

    Here and not in ``/api/health/status``: nothing about the guide bears
    on whether the app is healthy or ready.
    """
    service = state.guide
    if service is None:
        return []
    return [
        GuideStatusOut(
            instrument=guide.instrument,
            running=service.running(guide),
            loading=not guide.swept,
            checked_at=guide.checked_at,
            updated_at=guide.updated_at,
            swept_at=guide.swept_at,
            blocks=len(guide.blocks()),
            exposures=guide.exposures_seen,
            error=guide.error,
        )
        for guide in service.instruments.values()
    ]


@router.get("/guide/programs", response_model=ProgramNamesOut)
def program_names(state: AppState = Depends(get_app_state)) -> ProgramNamesOut:
    names = state.block_names
    return ProgramNamesOut(
        names=names.names,
        aliases=names.aliases,
        source=names.source,
        updated_at=names.updated_at,
        error=names.error,
    )


@router.get("/guide/{instrument}/blocks", response_model=GuideBlocksOut)
def guide_blocks(
    instrument: str, state: AppState = Depends(get_app_state)
) -> GuideBlocksOut:
    guide = state.guide.get(instrument) if state.guide else None
    if guide is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, f"no guide for instrument: {instrument}"
        )
    return GuideBlocksOut(
        instrument=instrument,
        blocks=[BlockOut(**b.to_dict()) for b in guide.blocks()],
        loading=not guide.swept,
        updated_at=guide.updated_at,
        checked_at=guide.checked_at,
        exposures=guide.exposures_seen,
        error=guide.error,
    )


@router.post("/guide/rebuild", response_model=AdminActionOut)
async def rebuild_guide(
    state: AppState = Depends(get_app_state),
    user: str = Depends(require_site_admin),
) -> AdminActionOut:
    """Drop the guide's cache and read every night from ConsDB again.

    The guide reads its older nights again by itself once a day, so this
    is for when what it shows is doubted sooner. The blocks stay served
    until the new read has succeeded. Apart from "Flush historical cache",
    which is the S3 index's and would cost a rescan of the buckets.
    """
    if state.guide is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "the guide is not running")
    log.warning("admin.guide_rebuild.request", user=user or "?")
    await state.guide.rebuild()
    return AdminActionOut(ok=True, detail="reading the guide from ConsDB again")
