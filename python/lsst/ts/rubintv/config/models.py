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

"""Validated domain models for cameras, channels, and locations.

These replace the loose dict parsing of the old ``models_data.yaml``. The
loader (:mod:`lsst.ts.rubintv.config.loader`) parses YAML into these
models and fails loudly on bad config (unknown camera references, etc.) at
startup.

Every model here refuses a key it doesn't define (``_Strict``): a misspelt
key would otherwise be dropped and its default used, which for a
location's endpoint means polling the wrong server without a word. Names
that become URL and S3 path segments are held to a pattern and kept off
the words the app's own routes use.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

# The fixed words of the app's URLs, which a location, camera or channel of
# the same name would hide behind or be hidden by. A location is the first
# segment under the prefix, beside the site-wide pages (web/src/routes.tsx),
# the backend's own mounts (spa.py) and the old app's "slac" (see
# legacy_redirects.py, as for the rest); a camera is the second, a channel
# the third. tests/test_config.py checks these against those files.
RESERVED_LOCATION_NAMES = frozenset(
    {
        "status",
        "detectors",
        "admin",
        "guide",
        "api",
        "ws",
        "ddv",
        "exp_checker",
        "internal",
        "assets",
        "slac",
    }
)
RESERVED_CAMERA_NAMES = frozenset({"cluster-status"})
RESERVED_CHANNEL_NAMES = frozenset(
    {
        "channels",
        "nightly-summary",
        "night-report",
        "allsky",
        "mosaic",
        "event",
        "historical",
        "night_report",
        "date",
        "current",
    }
)

_NAME = re.compile(r"[a-z0-9_-]+")
_SEGMENT = re.compile(r"[A-Za-z0-9_.-]+")
_COLOUR = re.compile(
    r"#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})|rgba?\([0-9.,%\s]+\)"
)


def _name(kind: str, reserved: frozenset[str]) -> Callable[[str], str]:
    """A check for the name of a ``kind``, which is a URL path segment."""

    def check(value: str) -> str:
        if not _NAME.fullmatch(value):
            raise ValueError(
                f"{kind} name {value!r} must be lower-case letters, digits, '_' or '-'"
            )
        if value in reserved:
            raise ValueError(f"{kind} name {value!r} is a word the app's own URLs use")
        return value

    return check


def _segment(value: str) -> str:
    """A check for one S3 path segment: no ``/``, and not ``.`` or ``..``."""
    if not _SEGMENT.fullmatch(value) or value in {".", ".."}:
        raise ValueError(f"{value!r} is not a single path segment")
    return value


def _colour(value: str) -> str:
    """A check for a colour: the app writes it into the page's styles."""
    if not _COLOUR.fullmatch(value):
        raise ValueError(
            f"{value!r} is not a colour: use #rgb, #rrggbb (with or without "
            "alpha) or rgb()/rgba()"
        )
    return value


LocationName = Annotated[
    str, AfterValidator(_name("location", RESERVED_LOCATION_NAMES))
]
CameraName = Annotated[str, AfterValidator(_name("camera", RESERVED_CAMERA_NAMES))]
ChannelName = Annotated[str, AfterValidator(_name("channel", RESERVED_CHANNEL_NAMES))]
Segment = Annotated[str, AfterValidator(_segment)]
Colour = Annotated[str, AfterValidator(_colour)]


class _Strict(BaseModel):
    """The base of every config model: an unknown key is an error."""

    model_config = ConfigDict(extra="forbid")


class Channel(_Strict):
    """A single data product stream within a camera.

    A channel maps to an S3 path segment; see the key patterns in the design
    doc (``{camera}/{day_obs}/{channel}/{seq}/{file}``).
    """

    name: ChannelName
    title: str
    label: str = ""
    colour: Colour | None = None
    text_colour: Colour | None = None
    icon: str | None = None
    prefix: Segment | None = None
    """Optional override of the path segment used in S3 keys for this channel
    (defaults to ``name``). The few legacy channels that store under a
    different segment than their display name use this."""
    per_day: bool = False
    """If true, one artifact per day (e.g. a movie) rather than per-seq-num."""

    @model_validator(mode="after")
    def _default_label(self) -> Channel:
        if not self.label:
            object.__setattr__(self, "label", self.title)
        return self


class MosaicViewEntry(_Strict):
    """One tile on a camera's mosaic page (a channel rendered as
    image/video)."""

    channel: str
    media_type: Literal["image", "video"] = "image"
    """``image`` or ``video``; drives the rendered element."""
    meta_columns: list[str] = Field(default_factory=list)


class ExtraButton(_Strict):
    """An extra navigation button from the old app's config. Parsed and
    sent with the camera, but the SPA draws nothing from it."""

    title: str
    name: str
    link_url: str
    """Relative URL within the camera (e.g. ``mosaic``)."""
    logo: str | None = None
    text_colour: Colour | None = None


class TimeSinceClock(_Strict):
    """A camera-specific 'time since last X' clock shown on the header."""

    label: str


class Camera(_Strict):
    """A camera/instrument with its channels and metadata columns."""

    name: CameraName
    title: str
    online: bool = True
    logo: str | None = None
    text_colour: Colour | None = None
    text_shadow: bool = False
    icon: str | None = None
    channels: list[Channel] = Field(default_factory=list)
    primary_channel: str | None = None
    """The channel that represents this camera at a glance — its latest image
    is the camera's thumbnail on location pages. Defaults to the first channel
    (see ``_default_primary_channel``); set explicitly in YAML to override when
    the first channel isn't the most representative one. ``None`` only for a
    camera with no channels at all."""
    metadata_columns: dict[str, str] = Field(default_factory=dict)
    """Column name -> human description, for the metadata table."""
    locked_columns: list[str] = Field(default_factory=list)
    """Columns always shown when present and not hideable in the picker (shown
    there ghosted). Populated from the top-level ``locked_columns`` map and
    inherited along ``metadata_from``."""
    metadata_from: str | None = None
    """Inherit ``metadata_columns`` from this other camera. Resolved by the
    loader; never observed as non-None on a loaded ``Camera``."""
    image_viewer_link: str | None = None
    quicklook_viewer_link: str | None = None
    night_report_label: str | None = None
    night_report_prefix: Segment | None = None
    copy_row_template: str | None = None
    """A template for the table's 'copy row' button — interpolates
    ``{dayObs}`` and ``{seqNum}``. It is pasted as Python, so take the plain
    ``{seqNum}``: a zero-padded ``{seqNum:06}`` is not a valid integer
    there."""
    live_view: bool = False
    """True if this camera shows a single 'latest image + latest movie' panel
    rather than a per-seq-num table. Replaces the old ``has_allsky`` flag —
    it's a positive description of the rendering mode and applies to any
    camera shaped that way, not just All Sky."""
    time_since_clock: TimeSinceClock | None = None
    extra_buttons: list[ExtraButton] = Field(default_factory=list)
    mosaic_view_meta: list[MosaicViewEntry] = Field(default_factory=list)

    @model_validator(mode="after")
    def _channels_are_distinct_and_referenced_ones_exist(self) -> Camera:
        """Two channels of one name would share a URL and an S3 prefix, with
        the first hiding the second; a mosaic tile for a channel the camera
        lacks would draw nothing."""
        names = [c.name for c in self.channels]
        repeated = sorted({n for n in names if names.count(n) > 1})
        if repeated:
            raise ValueError(
                f"camera {self.name!r} defines channel(s) {repeated} more than once"
            )
        for tile in self.mosaic_view_meta:
            if tile.channel not in names:
                raise ValueError(
                    f"camera {self.name!r} mosaic_view_meta names channel "
                    f"{tile.channel!r}, which is not one of its channels"
                )
        return self

    @model_validator(mode="after")
    def _default_primary_channel(self) -> Camera:
        """Default the primary channel to the first channel; validate an
        explicit one exists. Runs after parsing so ``channels`` is
        populated."""
        if self.primary_channel is None:
            if self.channels:
                object.__setattr__(self, "primary_channel", self.channels[0].name)
        elif self.channel(self.primary_channel) is None:
            raise ValueError(
                f"camera {self.name!r} primary_channel "
                f"{self.primary_channel!r} is not one of its channels"
            )
        return self

    def channel(self, name: str) -> Channel | None:
        """Return the named channel, or ``None`` if this camera lacks it."""
        return next((c for c in self.channels if c.name == name), None)


class Location(_Strict):
    """A deployment-visible location with its cameras, grouped for display."""

    name: LocationName
    title: str
    bucket: str
    profile: str | None = None
    endpoint: str | None = None
    logo: str | None = None
    text_colour: Colour | None = None
    text_shadow: bool = False
    is_teststand: bool = False
    has_cluster_status: bool = False
    camera_groups: dict[str, list[str]] = Field(default_factory=dict)
    """Group label -> ordered list of camera names."""
    cameras: list[Camera] = Field(default_factory=list)
    """Resolved Camera objects (populated by the loader from camera_groups)."""
    admin_users: list[str] = Field(default_factory=list)
    """The site's admin usernames, copied by the loader from the
    ``admin_for`` map. A ``*`` (any authenticated user, as the admin gate
    reads it) is kept only when ``RUBINTV_ALLOW_ADMIN_WILDCARD`` is set;
    otherwise the loader takes it out."""

    def camera(self, name: str) -> Camera | None:
        """Return the named camera, or ``None`` if not at this location."""
        return next((c for c in self.cameras if c.name == name), None)


class RedisDetector(_Strict):
    """One Redis-backed cluster-status stream observed by the live UI."""

    key: str
    name: str


class AdminRedisMenuItem(_Strict):
    """A choice within an admin-controlled Redis-backed menu."""

    label: str

    @classmethod
    def from_raw(cls, raw: object) -> AdminRedisMenuItem:
        """Accept either a plain string or a ``{label: ...}`` dict."""
        if isinstance(raw, str):
            return cls(label=raw)
        if isinstance(raw, dict) and "label" in raw:
            return cls(label=str(raw["label"]))
        raise ValueError(f"invalid admin redis menu item: {raw!r}")


class AdminRedisMenu(_Strict):
    """An admin-controlled Redis-backed selection menu (e.g. AOS pipeline)."""

    title: str
    key: str
    items: list[AdminRedisMenuItem] = Field(default_factory=list)
    readback_prefix: str = ""
    """What the analysis side puts before a sent value when it writes the
    readback (the head node acknowledges ``DANISH`` as ``AOS_DANISH``). The
    Admin page takes it off again, so the readback names a menu item."""


class Models(_Strict):
    """The fully-resolved configuration tree loaded from YAML."""

    locations: list[Location] = Field(default_factory=list)
    redis_detectors: list[RedisDetector] = Field(default_factory=list)
    admin_redis_menus: list[AdminRedisMenu] = Field(default_factory=list)

    def location(self, name: str) -> Location | None:
        """Return the named location, or ``None``."""
        return next((loc for loc in self.locations if loc.name == name), None)
