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

"""S3Poller listing behaviour against a moto bucket.

The poller is stateless: every scan reports what is currently under the
prefix, and deletion is detected by the store reconciling against the same
listing (see test_store.py) rather than by a synthesised REMOVED event.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import boto3
import pytest
from botocore.exceptions import EndpointConnectionError
from lsst.ts.rubintv.config.models import Location
from lsst.ts.rubintv.data.events import ObjectKind
from lsst.ts.rubintv.data.source import S3Poller, TruncatedListingError
from lsst.ts.rubintv.s3.client import S3ClientPool
from moto import mock_aws

BUCKET = "rubintv-local"


@dataclass
class PollerFixture:
    poller: S3Poller
    put: object  # boto3 client; typed loosely to avoid stub gymnastics
    delete: object
    client: Any  # the client the poller lists with


@pytest.fixture
def poller() -> Iterator[PollerFixture]:
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket=BUCKET)
        pool = S3ClientPool([Location(name="local", title="L", bucket=BUCKET)])
        p = S3Poller(pool.client_for)
        p.register_bucket("local", BUCKET)

        def put(key: str, body: bytes = b"x") -> None:
            s3.put_object(Bucket=BUCKET, Key=key, Body=body)

        def delete(key: str) -> None:
            s3.delete_object(Bucket=BUCKET, Key=key)

        yield PollerFixture(
            poller=p, put=put, delete=delete, client=pool.client_for("local")
        )


def test_scan_reports_everything_as_created(poller: PollerFixture) -> None:
    poller.put("lsstcam/2026-04-10/c/000001/a.png")  # type: ignore[operator]
    result = poller.poller.scan("local", "lsstcam/")
    assert len(result.events) == 1
    assert result.events[0].kind is ObjectKind.CREATED


def test_repeat_scan_re_emits_the_same_keys(poller: PollerFixture) -> None:
    key = "lsstcam/2026-04-10/c/000001/a.png"
    poller.put(key)  # type: ignore[operator]
    poller.poller.scan("local", "lsstcam/")
    # No diff state, so an unchanged bucket still reports its contents. The
    # store upserts into presence sets, making the repeat a no-op there.
    assert [c.key for c in poller.poller.scan("local", "lsstcam/").events] == [key]


def test_deleted_object_absent_from_next_listing(poller: PollerFixture) -> None:
    key = "lsstcam/2026-04-10/c/000001/a.png"
    poller.put(key)  # type: ignore[operator]
    poller.poller.scan("local", "lsstcam/")
    poller.delete(key)  # type: ignore[operator]
    result = poller.poller.scan("local", "lsstcam/")
    # No REMOVED event is synthesised — the key's absence from `keys` is what
    # the store reconciles against.
    assert result.events == []
    assert result.keys == set()


def test_keys_carry_the_whole_listing(poller: PollerFixture) -> None:
    poller.put("auxtel/2026-04-10/monitor/000001/a.png")  # type: ignore[operator]
    poller.put("auxtel/2026-04-11/metadata.json")  # type: ignore[operator]
    result = poller.poller.scan("local", "auxtel/")
    assert result.keys == {
        "auxtel/2026-04-10/monitor/000001/a.png",
        "auxtel/2026-04-11/metadata.json",
    }


# S3 answers a listing a thousand entries at a time.
PAGE = 1000


def fail_listing_after(client: Any, pages: int) -> None:
    """Let ``pages`` listing requests through, then fail each one after."""
    seen = 0

    def before_call(**_: Any) -> None:
        nonlocal seen
        seen += 1
        if seen > pages:
            raise EndpointConnectionError(endpoint_url="https://s3.test")

    client.meta.events.register("before-call.s3.ListObjectsV2", before_call)


def test_scan_follows_a_listing_past_its_first_page(poller: PollerFixture) -> None:
    # The store drops whatever a listing leaves out, so a scan that stopped
    # at the first page would take every later frame of a busy night out of
    # the index. A night of LSSTCam is several pages.
    keys = {f"lsstcam/2026-04-10/c/{seq:06d}/a.png" for seq in range(1, PAGE + 501)}
    for key in keys:
        poller.put(key)  # type: ignore[operator]
    result = poller.poller.scan("local", "lsstcam/2026-04-10/")
    assert result.keys == keys
    assert len(result.events) == len(keys)


def test_scan_fails_whole_when_a_later_page_does(poller: PollerFixture) -> None:
    # Half a listing can't be told from a whole one once it is returned, and
    # the store would drop the half that is missing. The scan raises instead,
    # and nothing is reconciled against it.
    for seq in range(1, PAGE + 2):
        poller.put(f"lsstcam/2026-04-10/c/{seq:06d}/a.png")  # type: ignore[operator]
    fail_listing_after(poller.client, pages=1)
    with pytest.raises(EndpointConnectionError):
        poller.poller.scan("local", "lsstcam/2026-04-10/")


def test_list_dates_follows_a_listing_past_its_first_page(
    poller: PollerFixture,
) -> None:
    # The full sweep goes through the dates this names and drops the rest,
    # and a camera passes a thousand dates in under three years.
    dates = {
        (date(2023, 1, 1) + timedelta(days=n)).isoformat() for n in range(PAGE + 5)
    }
    for day in dates:
        poller.put(f"lsstcam/{day}/c/000001/a.png")  # type: ignore[operator]
    assert poller.poller.list_dates("local", "lsstcam") == dates


def test_list_dates_fails_whole_when_a_later_page_does(
    poller: PollerFixture,
) -> None:
    for n in range(PAGE + 5):
        day = (date(2023, 1, 1) + timedelta(days=n)).isoformat()
        poller.put(f"lsstcam/{day}/c/000001/a.png")  # type: ignore[operator]
    fail_listing_after(poller.client, pages=1)
    with pytest.raises(EndpointConnectionError):
        poller.poller.list_dates("local", "lsstcam")


def end_listings_truncated(client: Any) -> None:
    """Have a listing's last page say there is more, with no token for it."""

    def after_call(parsed: dict[str, Any], **_: Any) -> None:
        if not parsed.get("NextContinuationToken"):
            parsed["IsTruncated"] = True

    client.meta.events.register("after-call.s3.ListObjectsV2", after_call)


def test_scan_refuses_a_listing_that_ends_truncated(poller: PollerFixture) -> None:
    # botocore stops paging when a page gives no token for the next, even
    # one that says it isn't the last. What it has by then looks like a
    # whole listing, and the store would drop everything after the cut.
    for seq in range(1, PAGE + 2):
        poller.put(f"lsstcam/2026-04-10/c/{seq:06d}/a.png")  # type: ignore[operator]
    end_listings_truncated(poller.client)
    with pytest.raises(TruncatedListingError, match="lsstcam/2026-04-10/.*2 page"):
        poller.poller.scan("local", "lsstcam/2026-04-10/")


def test_list_dates_refuses_a_listing_that_ends_truncated(
    poller: PollerFixture,
) -> None:
    # Dates list in order, so the ones cut off would be the newest.
    poller.put("lsstcam/2026-04-10/c/000001/a.png")  # type: ignore[operator]
    end_listings_truncated(poller.client)
    with pytest.raises(TruncatedListingError, match="rubintv-local/lsstcam/"):
        poller.poller.list_dates("local", "lsstcam")


def test_events_are_emitted_in_sorted_key_order(poller: PollerFixture) -> None:
    # ExtInfo takes the first extension it sees for a channel as the default,
    # so emission order decides how a date's extensions are classified. A set
    # iterates arbitrarily; sorting keeps the lowest seq authoritative and the
    # result stable across scans.
    poller.put("lsstcam/2026-04-10/c/000002/b.jpg")  # type: ignore[operator]
    poller.put("lsstcam/2026-04-10/c/000001/a.png")  # type: ignore[operator]
    poller.put("lsstcam/2026-04-10/c/000003/c.png")  # type: ignore[operator]
    emitted = [e.key for e in poller.poller.scan("local", "lsstcam/").events]
    assert emitted == sorted(emitted)


def test_scan_carries_each_objects_etag(poller: PollerFixture) -> None:
    # The ETag is on every listing entry; the store uses it to notice a
    # rewritten metadata.json, whose key never changes.
    poller.put("lsstcam/2026-04-10/metadata.json")  # type: ignore[operator]
    (event,) = poller.poller.scan("local", "lsstcam/").events
    first = event.etag
    assert first
    poller.put("lsstcam/2026-04-10/metadata.json", body=b"changed")  # type: ignore[operator]
    (event,) = poller.poller.scan("local", "lsstcam/").events
    assert event.etag and event.etag != first


def test_scan_of_an_unregistered_location_fails_loud(poller: PollerFixture) -> None:
    # A location the app never registered is a wiring bug, not an empty
    # bucket: listing must not quietly report "nothing here".
    with pytest.raises(KeyError, match="no bucket registered for location 'ghost'"):
        poller.poller.scan("ghost", "auxtel/")


def test_list_dates_names_a_cameras_dates_without_its_objects(
    poller: PollerFixture,
) -> None:
    # What lets the full sweep go a date at a time: one entry per date,
    # however many objects each holds. Another camera's dates, a camera
    # whose name this one's begins, and a sub-prefix that isn't a date (which
    # can hold nothing the parser would accept) are all left out.
    for key in (
        "lsstcam/2026-04-10/c/000001/a.png",
        "lsstcam/2026-04-10/c/000002/a.png",
        "lsstcam/2026-04-11/metadata.json",
        "lsstcam/scratch/notes.txt",
        "lsstcam/readme.txt",
        "lsstcam_aos/2026-04-12/c/000001/a.png",
        "auxtel/2026-04-13/c/000001/a.png",
    ):
        poller.put(key)  # type: ignore[operator]
    assert poller.poller.list_dates("local", "lsstcam") == {
        "2026-04-10",
        "2026-04-11",
    }
    assert poller.poller.list_dates("local", "comcam") == set()


def test_list_dates_of_an_unregistered_location_fails_loud(
    poller: PollerFixture,
) -> None:
    with pytest.raises(KeyError, match="no bucket registered for location 'ghost'"):
        poller.poller.list_dates("ghost", "auxtel")
