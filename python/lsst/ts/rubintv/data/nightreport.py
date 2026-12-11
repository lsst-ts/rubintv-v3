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

"""Assemble night-report content for a date from S3.

The store holds the night-report object keys (and their ETags). The text
items (``*_md.json``) are fetched here on demand; the plots are only named
here, grouped by folder, and the proxy serves their bytes. The code keeps
the ``night_report`` name (mirrors the S3 prefix); the routes and the UI
call it the Nightly Summary.

Historical night reports do not mutate; the current day's text and plots
are rewritten under the same keys after every exposure, so the text is read
from S3 on each request (nothing here caches it).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from lsst.ts.rubintv.data.nrtext import NightReportTextItem, parse_text_items
from lsst.ts.rubintv.data.parser import parse_night_report
from lsst.ts.rubintv.logging import get_logger

if TYPE_CHECKING:
    from lsst.ts.rubintv.s3.client import S3ClientPool

log = get_logger(__name__)


@dataclass
class NightReportPlot:
    key: str
    group: str
    filename: str


@dataclass
class NightReport:
    """Assembled content: structured text items and grouped plots."""

    text: list[NightReportTextItem] = field(default_factory=list)
    plots: list[NightReportPlot] = field(default_factory=list)


class NightReportFetcher:
    """Fetches and assembles night-report content from S3."""

    def __init__(self, pool: S3ClientPool, buckets: dict[str, str]) -> None:
        self._pool = pool
        self._buckets = buckets

    def fetch(self, location: str, keys: set[str]) -> NightReport:
        """Assemble a NightReport from the given object keys.

        Per-key best-effort: today's report is rewritten through the night, so
        a ``*_md.json`` can vanish or hold partial JSON between the store's
        index and this fetch (the same TOCTOU the metadata cache guards). One
        bad text object must degrade to a report missing that section, not
        500 the endpoint and discard every valid plot.
        """
        report = NightReport()
        client = self._pool.client_for(location)
        bucket = self._buckets[location]
        for key in sorted(keys):
            ref = parse_night_report(key)
            if ref is None:
                continue
            if ref.is_text:
                try:
                    obj = client.get_object(Bucket=bucket, Key=key)
                    raw = json.loads(obj["Body"].read())
                except Exception:  # noqa: BLE001 - any S3/parse failure
                    log.warning("nightreport.fetch.skip", location=location, key=key)
                    continue
                report.text.extend(
                    parse_text_items(raw, day_obs=ref.day_obs, source=key)
                )
            else:
                report.plots.append(
                    NightReportPlot(
                        key=key,
                        group=ref.group or "",
                        filename=key.rsplit("/", 1)[-1],
                    )
                )
        return report
