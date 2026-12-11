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

"""Pydantic response models for the REST API.

These are the typed contract: FastAPI generates the OpenAPI schema from
them, and the frontend generates its TS types from that schema. Keep them
flat and JSON-friendly (sets become sorted lists, etc.).
"""

from __future__ import annotations

from datetime import datetime

from lsst.ts.rubintv.data.events import SeqNum
from pydantic import BaseModel


class ChannelOut(BaseModel):
    name: str
    title: str
    label: str
    colour: str | None
    text_colour: str | None
    icon: str | None
    per_day: bool


class CameraSummary(BaseModel):
    """Camera as listed under a location (no heavy detail)."""

    name: str
    title: str
    online: bool
    logo: str | None = None
    """Logo image filename from the config. The frontend doesn't draw it:
    the location's camera cards show ``primary_image``."""
    text_colour: str | None = None
    """CSS colour the config gives for a title over the logo. Not read by
    the frontend."""
    text_shadow: bool = False
    """Whether the config asks for a shadow behind a title over the logo.
    Not read by the frontend."""
    latest_date: str | None = None
    """Most recent observing day with data (YYYY-MM-DD), or None if the camera
    has no data yet. The client compares it to the current day_obs to show a
    fresh/stale dot."""
    primary_image: str | None = None
    """Proxied media path for the latest frame of the camera's primary channel
    (see ``Camera.primary_channel``), used as the card thumbnail. Relative to
    the API root (``/api/...``), or None when the primary channel has no
    still frame indexed yet."""


class CameraGroupOut(BaseModel):
    label: str
    cameras: list[CameraSummary]


class LocationSummary(BaseModel):
    name: str
    title: str
    logo: str | None = None
    text_colour: str | None = None
    text_shadow: bool = False
    is_teststand: bool = False
    has_cluster_status: bool = False
    """Whether this location runs a cluster/detector-status service, so the
    Home page can offer a single 'Cluster status' app when any visible
    location has it."""


class LocationOut(BaseModel):
    name: str
    title: str
    logo: str | None
    text_colour: str | None
    text_shadow: bool
    is_teststand: bool
    has_cluster_status: bool
    camera_groups: list[CameraGroupOut]


class TimeSinceClockOut(BaseModel):
    label: str


class ExtraButtonOut(BaseModel):
    title: str
    name: str
    link_url: str
    logo: str | None
    text_colour: str | None


class MosaicViewEntryOut(BaseModel):
    channel: str
    media_type: str
    meta_columns: list[str]


class CameraOut(BaseModel):
    """Full camera detail for the camera page header."""

    name: str
    title: str
    online: bool
    logo: str | None
    text_colour: str | None
    icon: str | None
    channels: list[ChannelOut]
    metadata_columns: dict[str, str]
    locked_columns: list[str]
    image_viewer_link: str | None
    quicklook_viewer_link: str | None
    night_report_label: str | None
    night_report_prefix: str | None
    copy_row_template: str | None
    live_view: bool
    """Render this camera as a single 'latest image + latest movie' panel
    rather than a per-seq-num table. The old ``has_allsky`` flag — renamed
    to describe the rendering mode positively and to apply to any camera
    shaped this way, not just All Sky."""
    time_since_clock: TimeSinceClockOut | None
    extra_buttons: list[ExtraButtonOut]
    mosaic_view_meta: list[MosaicViewEntryOut]


class ExtInfoOut(BaseModel):
    default: str | None
    exceptions: dict[str, str]
    """seq_num (as string) -> extension, for the non-default cases."""


class PerDayOut(BaseModel):
    """Where a per-day artifact lives within its channel/date prefix."""

    seq: str
    """The seq segment — a word sentinel like "final"."""
    ext: str
    """File extension, so the client can tell a movie from a still."""


class DatePayload(BaseModel):
    """What the index holds for one camera and date: the channel data
    behind a camera table. The table's metadata is fetched separately."""

    date: str
    channels: dict[str, list[SeqNum]]
    """channel -> seq_nums present (the structured-data index), in string
    order (1, 10, 2), not numeric."""
    extensions: dict[str, ExtInfoOut]
    per_day: dict[str, PerDayOut]
    """channel -> the per-day artifact's seq segment and file extension.

    The rest of the object's key is ``{camera}/{date}/{channel}/``, which the
    client already has. The proxy finds the file from that, the seq and the
    extension: at the conventional name, else by listing the seq directory.
    So this is all the index needs to carry.
    """
    has_night_report: bool
    # Metadata is deliberately NOT bundled here. It is a large, slow,
    # live-from-S3 fetch, whereas channels/per_day come from the warm-start
    # cache and render instantly. The table loads metadata separately (the
    # /metadata/{date}/changes endpoint) so the grid never waits on it.


class MetadataChangesOut(BaseModel):
    """A date's metadata, as what changed since a version the reader holds.

    The producer rewrites metadata.json as each exposure's rows land, so a
    page that has the document needs only the difference, usually one row.
    """

    etag: str | None
    """The version this brings the reader up to: hand it back as ``since``
    next time. ``None`` when the date has no metadata.json."""

    since: str | None
    """The version the changes apply on top of. ``None`` means ``rows`` is
    the whole document: the reader had none, or the server can no longer
    tell what changed since the one it had."""

    rows: dict[str, dict[str, object]]
    """seq_num -> row: the rows added or altered, or every row."""

    removed: list[str]
    """seq_nums no longer in the document. Empty for a whole document."""


class CalendarOut(BaseModel):
    dates: list[str]
    """All dates with data, newest first."""

    counts: dict[str, int] = {}
    """Per-date exposure count (distinct seq_nums across channels), for the
    date picker's activity overview. Days with no per-seq channels map to 0."""

    max_seq: dict[str, int] = {}
    """Per-date highest integer seq_num, shown in the calendar's month cells.
    Days with no numeric seqs are absent."""

    channel_latest: dict[str, str] = {}
    """Per-channel most recent date with data. Lets the channel grid link a
    card with no frame on the newest date to that channel's last known plot
    instead of a live view that would render nothing."""

    per_day_dates: dict[str, list[str]] = {}
    """Per per-day channel, every date with its artifact, newest first. Drives
    the per-day viewer's date picker, which offers only nights with a movie."""


class EventOut(BaseModel):
    key: str
    camera: str
    day_obs: str
    channel: str
    seq_num: SeqNum
    filename: str
    ext: str


class DetectorOut(BaseModel):
    """One configured cluster-status stream (site-wide)."""

    key: str
    name: str


class DetectorsConfigOut(BaseModel):
    detectors: list[DetectorOut]


class AdminMenuItemOut(BaseModel):
    label: str


class AdminMenuOut(BaseModel):
    title: str
    key: str
    items: list[AdminMenuItemOut]
    readback_prefix: str = ""
    """What the analysis side puts before a sent value in its readback
    ("AOS_" makes DANISH read back as AOS_DANISH); "" if nothing."""


class AdminMenusOut(BaseModel):
    menus: list[AdminMenuOut]


class AdminStatusOut(BaseModel):
    """Site-wide admin panel header info."""

    version: str
    git_sha: str
    """Short git hash of the built commit ("unknown" if unavailable)."""
    commit_date: str
    """Commit date of the built commit as YYYY-MM-DD ("unknown" if
    unavailable)."""
    is_release: bool
    """Whether the running code is a built/deployed image (True) rather than a
    live local checkout (False). The frontend shows the setuptools-scm
    ``version`` (less its ``+g<sha>`` local part, which repeats the sha) only
    when True; locally it shows just the sha and date."""
    redis_enabled: bool
    """Whether a Redis is configured. Control writes answer 503 without
    one."""
    redis_connected: bool
    """Whether that Redis is answering now. The Admin page takes it from
    here until its live subscription says (and keeps saying) the same."""
    cache_enabled: bool
    witness_detector_key: str
    is_admin: bool
    """Whether the requesting user is a site admin (``X-Auth-Request-User`` vs
    the deployment's ``admin_users`` list). The Admin page uses this to
    disable its controls and say why; the endpoints themselves stay
    server-gated regardless."""
    user: str | None
    """The login the request arrived with (``X-Auth-Request-User``), or
    ``None`` when no login reached the app. The Admin page shows it, so a
    refused user can see who they are signed in as."""


class AdminActionOut(BaseModel):
    """Generic result of an admin action."""

    ok: bool
    detail: str = ""


# --- observing-block guide -------------------------------------------------


class GuideInstrumentOut(BaseModel):
    """An instrument the guide covers, and where its exposures live in
    RubinTV so a block can link to its camera date page and viewers."""

    name: str
    location: str | None
    """First non-teststand location with a camera of this name, else the
    first location that has one; ``None`` if no camera matches."""
    camera: str | None
    image_viewer_link: str | None
    quicklook_viewer_link: str | None


class GuideConfigOut(BaseModel):
    """Whether the guide is configured and for which instruments."""

    enabled: bool
    instruments: list[GuideInstrumentOut]
    day_start_utc_hour: int
    """UTC hour at which a day_obs row begins (the noon-UTC rollover)."""
    max_gap_minutes: float


class NightOut(BaseModel):
    """A block's seq range on one of the nights it covers."""

    day_obs: int
    seq_num_0: int
    seq_num_1: int


class BlockOut(BaseModel):
    """One observing block: a run of exposures of one science program."""

    program: str
    begin: str
    """UTC, ISO-8601 with ``Z``."""
    end: str
    seq_num_0: int
    seq_num_1: int
    day_obs: int
    """day_obs (YYYYMMDD) of the first exposure."""
    day_obs_end: int
    n_exposures: int
    nights: list[NightOut]
    """For a block over the day_obs rollover, where seq numbers restart, its
    seq range on each night in turn; empty for a block within one night."""


class GuideBlocksOut(BaseModel):
    instrument: str
    blocks: list[BlockOut]
    loading: bool
    """True until the first sweep has caught up with ConsDB."""
    updated_at: datetime | None
    last_exposure_id: int
    exposures: int
    error: str | None
    """Why the last poll failed, if it did; the blocks are still served."""


class ProgramNamesOut(BaseModel):
    names: dict[str, str]
    """Science-program key (``BLOCK-T123`` or ``BLOCK-123``) -> description."""
    aliases: dict[str, str]
    """Program key -> the program it belongs with: known typos
    (``BLOCK-487`` -> ``BLOCK-T487``) and test executions recorded as the
    program (``BLOCK-E8024`` -> the ``BLOCK-T382`` it ran)."""
    source: str
    """``snapshot`` (bundled file), or the sources fetched since: ``zephyr``,
    ``jira`` or ``zephyr+jira``."""
    updated_at: datetime | None
    error: str | None
