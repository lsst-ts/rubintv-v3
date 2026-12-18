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

"""Parse S3 object keys into typed objects.

All bucket data follows strict naming conventions (design doc §3). Keys that
do not match are *safely ignored* (confirmed: anything not matching the
rules can be skipped) — every parse function returns ``None`` on no match
rather than raising.

Key shapes::

    channel event:    {camera}/{day_obs}/{channel}/{seq:06d}/{filename}.{ext}
    per-day event:    {camera}/{day_obs}/{channel}/{final}/{filename}.{ext}
    metadata:         {camera}/{day_obs}/metadata.json
    night report md:  {camera}/{day_obs}/night_report/{filename}_md.json
    night report plot:{camera}/{day_obs}/night_report/{group}/{filename}.{ext}
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from lsst.ts.rubintv.data.events import Event, SeqNum

# day_obs is an ISO date; seq segment is digits or a word sentinel ("final").
# The digits are spelt out, not ``\d``, which also takes every other
# script's digits: a date or seq would then have many spellings, each a date
# or a slot of its own. The patterns are used with ``fullmatch``: ``$`` would
# pass a key with a newline after its last character.
_DATE = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"

_CHANNEL_RE = re.compile(
    rf"(?P<camera>[^/]+)/(?P<day_obs>{_DATE})/(?P<channel>[^/]+)/"
    r"(?P<seq>[0-9]+|[a-zA-Z]+)/(?P<filename>[^/]+)\.(?P<ext>[^./]+)"
)

_METADATA_RE = re.compile(rf"(?P<camera>[^/]+)/(?P<day_obs>{_DATE})/metadata\.json")

_NR_MD_RE = re.compile(
    rf"(?P<camera>[^/]+)/(?P<day_obs>{_DATE})/night_report/"
    r"(?P<filename>[^/]+)_md\.json"
)

_NR_PLOT_RE = re.compile(
    rf"(?P<camera>[^/]+)/(?P<day_obs>{_DATE})/night_report/"
    r"(?P<group>[^/]+)/(?P<filename>[^/]+)\.(?P<ext>[^./]+)"
)


@dataclass(frozen=True, slots=True)
class MetadataRef:
    """A reference to a metadata.json object (content fetched separately)."""

    camera: str
    day_obs: str
    key: str


@dataclass(frozen=True, slots=True)
class NightReportRef:
    """A reference to a night-report object (text item or plot).

    The code keeps the ``night_report`` name (mirrors the S3 prefix); the
    routes and the UI call it the Nightly Summary.
    """

    camera: str
    day_obs: str
    key: str
    is_text: bool
    group: str | None = None


_DATE_RE = re.compile(_DATE)


def is_day_obs(segment: str) -> bool:
    """Whether a key's second segment is a date, by the rule the key
    patterns above apply to it."""
    return _DATE_RE.fullmatch(segment) is not None


def parse_seq(raw: str) -> SeqNum:
    """Coerce a seq segment to int, or keep the sentinel string
    (e.g. final). Only ASCII digits make a number: ``str.isdigit`` alone
    also takes other scripts' digits, and superscripts ``int`` can't read."""
    return int(raw) if raw.isascii() and raw.isdigit() else raw


def parse_channel_event(key: str) -> Event | None:
    """Parse a channel/per-day event key, or ``None`` if it doesn't match."""
    m = _CHANNEL_RE.fullmatch(key)
    if m is None:
        return None
    # night_report keys also have a channel-like third segment; exclude them.
    if m.group("channel") == "night_report":
        return None
    return Event(
        key=key,
        camera=m.group("camera"),
        day_obs=m.group("day_obs"),
        channel=m.group("channel"),
        seq_num=parse_seq(m.group("seq")),
        filename=m.group("filename"),
        ext=m.group("ext"),
    )


def parse_metadata(key: str) -> MetadataRef | None:
    """Parse a metadata.json key, or ``None``."""
    m = _METADATA_RE.fullmatch(key)
    if m is None:
        return None
    return MetadataRef(camera=m.group("camera"), day_obs=m.group("day_obs"), key=key)


def parse_night_report(key: str) -> NightReportRef | None:
    """Parse a night-report text item or plot key, or ``None``."""
    m = _NR_MD_RE.fullmatch(key)
    if m is not None:
        return NightReportRef(
            camera=m.group("camera"),
            day_obs=m.group("day_obs"),
            key=key,
            is_text=True,
        )
    m = _NR_PLOT_RE.fullmatch(key)
    if m is not None:
        return NightReportRef(
            camera=m.group("camera"),
            day_obs=m.group("day_obs"),
            key=key,
            is_text=False,
            group=m.group("group"),
        )
    return None
