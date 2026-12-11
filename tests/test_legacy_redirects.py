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

"""Legacy deep-link redirects: old URL shapes -> new SPA routes.

The previous app's HTML endpoints used a different URL shape (dates/channels in
path segments, type/visit events, reversed current/{channel}). These 301 to the
new-app equivalent under the same /rubintv prefix. Redirects are pure URL
rewriting — they don't touch S3 — so the shared ``client`` fixture (which the
PrefixedTestClient wraps to add the prefix) is enough.

Requests below are written unprefixed; the client adds the prefix, and the
asserted Location values carry it, mirroring what a browser sees.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests.conftest import TEST_PREFIX


def _location(client: TestClient, path: str) -> str:
    resp = client.get(path, follow_redirects=False)
    assert resp.status_code == 301, (path, resp.status_code)
    return resp.headers["location"]


def test_admin_is_not_a_redirect(client: TestClient) -> None:
    # /admin must NOT be a legacy redirect: the old and new URLs are
    # identical, so a redirect would loop (ERR_TOO_MANY_REDIRECTS). It is
    # served by the SPA catch-all instead: the page where the SPA is built,
    # and a 404 where it isn't (as in most test runs).
    resp = client.get("/admin", follow_redirects=False)
    assert resp.status_code in (200, 404)
    assert "location" not in resp.headers


def test_slac_aliases_to_usdf(client: TestClient) -> None:
    assert _location(client, "/slac") == f"{TEST_PREFIX}/usdf"


def test_slac_tail_first_hop_swaps_location(client: TestClient) -> None:
    # /slac is the old usdf alias: the first hop just swaps the segment to the
    # equivalent /usdf legacy URL (same shape, query intact), landing on the
    # real legacy handler for the second hop.
    assert (
        _location(client, "/slac/lsstcam/date/2025-04-22?seq_num=7")
        == f"{TEST_PREFIX}/usdf/lsstcam/date/2025-04-22?seq_num=7"
    )


def test_slac_tail_chains_to_spa_route(client: TestClient) -> None:
    # Following both hops, a /slac deep link ends at the correct SPA URL — the
    # date moves to a query param and the location is usdf. This proves the two
    # hops chain rather than just asserting the intermediate.
    resp = client.get("/slac/lsstcam/date/2025-04-22", follow_redirects=True)
    # The SPA isn't built in tests, so the final GET 404s at the catch-all —
    # what matters is the resolved URL the redirects walked to.
    assert resp.request.url.path == f"{TEST_PREFIX}/usdf/lsstcam"
    assert resp.request.url.query == b"date=2025-04-22"


def test_cluster_status_drops_location(client: TestClient) -> None:
    # Old shape was /{location}/cluster-status (two segments); the new app's
    # cluster status is deployment-wide, so the location is discarded.
    assert _location(client, "/summit/cluster-status") == f"{TEST_PREFIX}/detectors"


def test_historical_collapses_to_bare_camera(client: TestClient) -> None:
    assert (
        _location(client, "/summit/lsstcam/historical")
        == f"{TEST_PREFIX}/summit/lsstcam"
    )


def test_date_moves_to_query(client: TestClient) -> None:
    assert (
        _location(client, "/summit/lsstcam/date/2025-04-22")
        == f"{TEST_PREFIX}/summit/lsstcam?date=2025-04-22"
    )


def test_date_historical_sentinel_dropped(client: TestClient) -> None:
    # The "historical" sentinel means newest-with-data; the new bare camera
    # route resolves that, so no date param is emitted.
    assert (
        _location(client, "/summit/lsstcam/date/historical")
        == f"{TEST_PREFIX}/summit/lsstcam"
    )


def test_date_carries_seq_num_as_seq_filter(client: TestClient) -> None:
    # The old ?seq_num= row survives as the new table's ?seq_filter=,
    # alongside the moved date.
    assert (
        _location(client, "/summit/lsstcam/date/2025-04-22?seq_num=42")
        == f"{TEST_PREFIX}/summit/lsstcam?seq_filter=42&date=2025-04-22"
    )


@pytest.mark.parametrize(
    ("seq_num", "seq_filter"),
    [
        # The old table highlighted from the smallest to the largest of
        # the numbers it was given, both included: a range, however many.
        ("770,786", "between770_786"),
        ("786,770", "between770_786"),
        ("10,20,30", "between10_30"),
        # One number, however often, is one row.
        ("42,42", "42"),
        # Only a piece's digits counted, and an empty piece not at all.
        (" 770 , 786x,", "between770_786"),
        # A number over 9999 was dropped: the rest still stand.
        ("5,10000", "5"),
    ],
)
def test_seq_num_range_becomes_a_between_filter(
    client: TestClient, seq_num: str, seq_filter: str
) -> None:
    loc = _location(client, f"/summit/lsstcam/date/2025-04-22?seq_num={seq_num}")
    assert loc == (
        f"{TEST_PREFIX}/summit/lsstcam?seq_filter={seq_filter}&date=2025-04-22"
    )


@pytest.mark.parametrize("seq_num", ["", "abc", ",", "770-786", "12345"])
def test_seq_num_the_old_app_ignored_sets_no_filter(
    client: TestClient, seq_num: str
) -> None:
    # The old app highlighted nothing for these (a hyphenated range ran its
    # digits together into a number over its limit). A filter made of one
    # would hide every row.
    assert (
        _location(client, f"/summit/lsstcam/date/2025-04-22?seq_num={seq_num}")
        == f"{TEST_PREFIX}/summit/lsstcam?date=2025-04-22"
    )


def test_night_report_rename(client: TestClient) -> None:
    assert (
        _location(client, "/summit/lsstcam/night_report")
        == f"{TEST_PREFIX}/summit/lsstcam/nightly-summary"
    )


def test_night_report_date_to_query(client: TestClient) -> None:
    assert (
        _location(client, "/summit/lsstcam/night_report/2025-04-22")
        == f"{TEST_PREFIX}/summit/lsstcam/nightly-summary?date=2025-04-22"
    )


def test_current_segment_order_swaps(client: TestClient) -> None:
    assert (
        _location(client, "/summit/lsstcam/current/calexp_mosaic")
        == f"{TEST_PREFIX}/summit/lsstcam/calexp_mosaic/current"
    )


def test_event_by_type_and_visit(client: TestClient) -> None:
    # visit = day_obs (YYYYMMDD) + zero-padded seq; decoded to date + int seq.
    loc = _location(
        client,
        "/summit/lsstcam/event?type=calexp_mosaic&visit=2025042200233",
    )
    assert loc == f"{TEST_PREFIX}/summit/lsstcam/calexp_mosaic?date=2025-04-22&seq=233"


def test_event_by_split_form(client: TestClient) -> None:
    loc = _location(
        client,
        "/summit/lsstcam/event?channel_name=witness_detector"
        "&date_str=2025-04-22&seq_num=7",
    )
    assert loc == f"{TEST_PREFIX}/summit/lsstcam/witness_detector?date=2025-04-22&seq=7"


def test_event_by_key(client: TestClient) -> None:
    key = (
        "lsstcam/2025-04-22/calexp_mosaic/000233/"
        "lsstcam_calexp_mosaic_2025-04-22_000233.png"
    )
    loc = _location(client, f"/summit/lsstcam/event?key={key}")
    assert loc == f"{TEST_PREFIX}/summit/lsstcam/calexp_mosaic?date=2025-04-22&seq=233"


def test_event_without_addressing_is_404(client: TestClient) -> None:
    resp = client.get("/summit/lsstcam/event", follow_redirects=False)
    assert resp.status_code == 404


def test_event_malformed_visit_is_404(client: TestClient) -> None:
    resp = client.get(
        "/summit/lsstcam/event?type=x&visit=2025042200abc",
        follow_redirects=False,
    )
    assert resp.status_code == 404


def test_event_with_a_truncated_key_is_404(client: TestClient) -> None:
    # A link whose key lost its tail can't be resolved: a clean 404, not 500.
    resp = client.get(
        "/summit/lsstcam/event?key=lsstcam/2025-04-22", follow_redirects=False
    )
    assert resp.status_code == 404
