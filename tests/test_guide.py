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

"""Observing-block guide: grouping, incremental polling, and the cache."""

from __future__ import annotations

import asyncio
import io
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from lsst.ts.rubintv.data import consdb
from lsst.ts.rubintv.data.consdb import ConsDbClient, ConsDbError, QueryResult
from lsst.ts.rubintv.data.guide import (
    TAI_MINUS_UTC,
    Block,
    BlockGrouper,
    Exposure,
    GuideService,
    day_obs_str,
    exposure_from_record,
    parse_since,
    tai_to_utc,
)

T0 = datetime(2025, 4, 12, 0, 30, tzinfo=UTC)
MAX_GAP = timedelta(minutes=15)
COLUMNS = [
    "exposure_id",
    "day_obs",
    "seq_num",
    "science_program",
    "obs_start",
    "obs_end",
]


def exp(
    seq: int,
    program: str,
    begin_min: float,
    *,
    day_obs: int = 20250411,
    dur_s: float = 30,
) -> Exposure:
    begin = T0 + timedelta(minutes=begin_min)
    return Exposure(
        exposure_id=day_obs * 100000 + seq,
        day_obs=day_obs,
        seq_num=seq,
        program=program,
        begin=begin,
        end=begin + timedelta(seconds=dur_s),
    )


def reference_group(exposures: list[Exposure]) -> list[tuple[str, int, int]]:
    """The original guide's ``group_into_blocks`` (scrape_blocks.py), kept
    as the oracle: (program, seq0, seq1) per block."""
    if not exposures:
        return []
    blocks = []
    begin_row = exposures[0]
    for i, row in enumerate(exposures):
        if i == 0:
            continue
        previous = exposures[i - 1]
        same_program = row.program == previous.program
        gap_ok = (row.begin - previous.end) < MAX_GAP
        not_last = i != len(exposures) - 1
        if same_program and gap_ok and not_last:
            continue
        end_row = row if i == len(exposures) - 1 else previous
        blocks.append((end_row.program, begin_row.seq_num, end_row.seq_num))
        begin_row = row
    return blocks


def group_all(exposures: list[Exposure]) -> list[tuple[str, int, int]]:
    g = BlockGrouper(MAX_GAP)
    for e in exposures:
        g.add(e)
    return [(b.program, b.seq_num_0, b.seq_num_1) for b in g.blocks()]


def test_grouping_matches_the_original_guide() -> None:
    exposures = [
        exp(1, "BLOCK-T1", 0),
        exp(2, "BLOCK-T1", 1),
        exp(3, "BLOCK-T1", 2),
        exp(4, "BLOCK-T2", 3),  # program change closes the block
        exp(5, "BLOCK-T2", 4),
        exp(6, "BLOCK-T2", 30),  # 26 min pause: same program, new block
        exp(7, "BLOCK-T2", 31),
        exp(8, "unknown", 32),
    ]
    assert group_all(exposures) == [
        ("BLOCK-T1", 1, 3),
        ("BLOCK-T2", 4, 5),
        ("BLOCK-T2", 6, 7),
        ("unknown", 8, 8),
    ]
    # Every closed block agrees with the oracle. The tail differs on purpose:
    # the original folds a final exposure that *starts* a new block into the
    # previous block (and relabels it with the new program) — a quirk of its
    # "last row closes" shortcut that a cron re-run papered over. Here the
    # tail is the open block and is grouped like any other.
    ref = reference_group(exposures)
    assert ref[-1] == ("unknown", 6, 8)
    assert group_all(exposures)[:-2] == ref[:-1]


def test_gap_exactly_at_the_limit_starts_a_new_block() -> None:
    # The guide compares delay < max_gap, so a pause of exactly 15 minutes
    # (measured from the previous shutter close) splits the run.
    a = exp(1, "P", 0, dur_s=60)
    b = Exposure(
        exposure_id=a.exposure_id + 1,
        day_obs=a.day_obs,
        seq_num=2,
        program="P",
        begin=a.end + MAX_GAP,
        end=a.end + MAX_GAP + timedelta(seconds=60),
    )
    assert group_all([a, b]) == [("P", 1, 1), ("P", 2, 2)]
    just_under = Exposure(
        **{**b.__dict__, "begin": a.end + MAX_GAP - timedelta(seconds=1)}
    )
    assert group_all([a, just_under]) == [("P", 1, 2)]


def test_short_series_group_sensibly() -> None:
    # The original returned nothing for a single exposure and merged a
    # two-exposure, two-program series into one block; neither is wanted.
    one = [exp(1, "P", 0)]
    two = [exp(1, "P", 0), exp(2, "Q", 1)]
    assert reference_group(one) == []
    assert group_all(one) == [("P", 1, 1)]
    assert group_all(two) == [("P", 1, 1), ("Q", 2, 2)]


def test_block_records_span_and_exposure_count() -> None:
    g = BlockGrouper(MAX_GAP)
    g.add(exp(1, "P", 0, day_obs=20250411))
    g.add(exp(2, "P", 1, day_obs=20250411))
    g.add(exp(3, "P", 2, day_obs=20250412))  # rolled over mid-block
    (block,) = g.blocks()
    assert (block.day_obs, block.day_obs_end, block.n_exposures) == (
        20250411,
        20250412,
        3,
    )
    assert block.begin == T0
    assert block.end == T0 + timedelta(minutes=2, seconds=30)


def test_a_block_across_rollovers_records_its_seq_range_on_each_night() -> None:
    # Seq numbers restart at each day_obs rollover, so a block that carries
    # on over one keeps where it stopped on each night and started on the
    # next; a block within one night has nothing to add to its own range.
    g = BlockGrouper(MAX_GAP)
    g.add(exp(7, "Q", 0, day_obs=20250411))
    g.add(exp(8, "P", 1, day_obs=20250411))
    g.add(exp(9, "P", 2, day_obs=20250411))
    g.add(exp(1, "P", 3, day_obs=20250412))
    g.add(exp(2, "P", 4, day_obs=20250412))
    g.add(exp(1, "P", 5, day_obs=20250413))
    q, p = g.blocks()
    assert q.nights == []

    def nights(b: Block) -> list[tuple[int, int, int]]:
        return [(n.day_obs, n.seq_num_0, n.seq_num_1) for n in b.nights]

    assert nights(p) == [(20250411, 8, 9), (20250412, 1, 2), (20250413, 1, 1)]
    # The nights survive the cache, and the open block's last one goes on
    # growing after a reload.
    h = BlockGrouper.from_dict(json.loads(json.dumps(g.to_dict())), MAX_GAP)
    assert h.blocks() == g.blocks()
    h.add(exp(2, "P", 6, day_obs=20250413))
    assert nights(h.blocks()[1])[-1] == (20250413, 1, 2)


def test_grouper_round_trips_through_its_dict_form() -> None:
    g = BlockGrouper(MAX_GAP)
    for e in [exp(1, "P", 0), exp(2, "Q", 1), exp(3, "Q", 2)]:
        g.add(e)
    h = BlockGrouper.from_dict(json.loads(json.dumps(g.to_dict())), MAX_GAP)
    assert [b.to_dict() for b in h.blocks()] == [b.to_dict() for b in g.blocks()]
    assert h.last == g.last and h.exposures == 3
    # Continues the open block seamlessly after reload.
    h.add(exp(4, "Q", 3))
    assert [(b.program, b.seq_num_0, b.seq_num_1) for b in h.blocks()] == [
        ("P", 1, 1),
        ("Q", 2, 4),
    ]


def test_tai_timestamps_become_utc() -> None:
    utc = tai_to_utc("2025-04-12T00:30:37.000")
    assert utc == datetime(2025, 4, 12, 0, 30, tzinfo=UTC)
    assert TAI_MINUS_UTC == timedelta(seconds=37)
    assert day_obs_str(20250412) == "2025-04-12"


def test_records_without_shutter_times_are_skipped_and_nulls_are_unknown() -> None:
    base = {"exposure_id": 2025041200001, "day_obs": 20250412, "seq_num": 1}
    assert exposure_from_record({**base, "obs_start": None, "obs_end": "x"}) is None
    e = exposure_from_record(
        {
            **base,
            "science_program": None,
            "obs_start": "2025-04-12T00:30:37",
            "obs_end": "2025-04-12T00:31:07",
        }
    )
    assert e is not None and e.program == "unknown"


# --- the service against a fake ConsDB ---------------------------------------


_NEWEST = re.compile(
    r"SELECT MAX\(day_obs\) AS day_obs FROM cdb_(\w+)\.exposure "
    r"WHERE day_obs >= (\d+) AND day_obs <= (\d+)$"
)
_PAGE = re.compile(
    r"SELECT exposure_id, day_obs, seq_num, science_program, obs_start, obs_end "
    r"FROM cdb_(\w+)\.exposure WHERE day_obs >= (\d+) (?:AND day_obs < (\d+) )?"
    r"AND seq_num IS NOT NULL "
    r"AND \(day_obs, seq_num, exposure_id\) > \((\d+), (-?\d+), (-?\d+)\) "
    r"ORDER BY day_obs, seq_num, exposure_id LIMIT (\d+)$"
)


class FakeConsDb(ConsDbClient):
    """Answers the guide's two queries from an in-memory row list, which a
    test can add to, change and delete from between polls, recording every
    SQL it sees. ``errors`` maps a query's index (0 = the first query) to
    the exception it raises."""

    def __init__(
        self, rows: list[list[Any]], errors: dict[int, Exception] | None = None
    ) -> None:
        super().__init__("http://fake/consdb/query")
        self.rows = rows
        self.queries: list[str] = []
        self.fail = False
        self.errors = errors or {}

    def query_sync(self, sql: str) -> QueryResult:
        self.queries.append(sql)
        if self.fail:
            raise ConsDbError("ConsDB HTTP 503")
        if (error := self.errors.get(len(self.queries) - 1)) is not None:
            raise error
        if m := _NEWEST.match(sql):
            first, last = int(m.group(2)), int(m.group(3))
            days = [r[1] for r in self.rows if r[1] and first <= r[1] <= last]
            return QueryResult(["day_obs"], [[max(days, default=None)]])
        m = _PAGE.match(sql)
        assert m, sql
        first, limit = int(m.group(2)), int(m.group(7))
        before = int(m.group(3)) if m.group(3) else None
        after = (int(m.group(4)), int(m.group(5)), int(m.group(6)))
        rows = [
            r
            for r in self.rows
            if r[2] is not None
            and r[1] >= first
            and (before is None or r[1] < before)
            and (r[1], r[2], r[0]) > after
        ]
        rows.sort(key=lambda r: (r[1], r[2], r[0]))
        return QueryResult(COLUMNS, rows[:limit])

    def pages(self) -> list[str]:
        """The page queries seen, as their "from where" clauses."""
        return [q.split("WHERE ")[1].split(" ORDER")[0] for q in self.queries[1:]]


def tai(t: datetime) -> str:
    return (t + TAI_MINUS_UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")


def row(seq: int, program: str, begin_min: float, day_obs: int = 20250411) -> list[Any]:
    e = exp(seq, program, begin_min, day_obs=day_obs)
    return [e.exposure_id, e.day_obs, e.seq_num, program, tai(e.begin), tai(e.end)]


def on(day_obs: int, seq: int, program: str, minute: float = 0) -> list[Any]:
    """A row taken on the night of ``day_obs``, ``minute`` after 00:30 UTC
    of the calendar day that follows (as ``row``'s are for 2025-04-11)."""
    day = datetime.strptime(str(day_obs), "%Y%m%d").replace(tzinfo=UTC)
    begin = day + timedelta(days=1, minutes=30 + minute)
    end = begin + timedelta(seconds=30)
    return [day_obs * 100000 + seq, day_obs, seq, program, tai(begin), tai(end)]


class Clock:
    """A clock a test sets; the service asks it for today's day_obs and
    for how old the base is."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


# Mid-evening UTC of 2025-04-12, during the night of day_obs 20250412.
NOW = datetime(2025, 4, 13, 2, 0, tzinfo=UTC)


def make_service(
    client: ConsDbClient,
    cache_dir: Path | None,
    page_size: int = 2,
    poll_interval: float = 3600,
    max_gap: timedelta = MAX_GAP,
    since: str = "2025-04-01",
    clock: Clock | None = None,
) -> GuideService:
    return GuideService(
        client,
        ["lsstcam"],
        since_day_obs=since,
        max_gap=max_gap,
        poll_interval=poll_interval,
        page_size=page_size,
        cache_dir=cache_dir,
        now=clock or Clock(NOW),
    )


def spans(guide: Any) -> list[tuple[str, int, int, int]]:
    return [(b.program, b.day_obs, b.seq_num_0, b.seq_num_1) for b in guide.blocks()]


async def test_programs_are_every_one_a_block_was_recorded_under() -> None:
    client = FakeConsDb([row(1, "P", 0), row(2, "E8024", 1), row(3, "P", 2)])
    svc = make_service(client, None, page_size=10)
    assert svc.programs() == set()

    await svc.poll(svc.instruments["lsstcam"])

    assert svc.programs() == {"P", "E8024"}


async def test_a_poll_reads_the_older_nights_once_and_the_newest_two_again(
    tmp_path: Path,
) -> None:
    client = FakeConsDb(
        [
            on(20250409, 1, "P"),
            on(20250409, 2, "P", 1),
            on(20250410, 1, "Q"),
            on(20250411, 1, "Q"),
            on(20250411, 2, "R", 1),
        ]
    )
    svc = make_service(client, tmp_path)
    guide = svc.get("lsstcam")
    assert guide is not None and not guide.swept

    assert await svc.poll(guide)

    # The newest night is 04-11, so 04-10 and 04-11 are the recent ones and
    # everything before 04-10 is the base. Pages of 2 until a short one.
    assert "day_obs >= 20250401 AND day_obs <= 20250412" in client.queries[0]
    assert client.pages() == [
        "day_obs >= 20250401 AND day_obs < 20250410 AND seq_num IS NOT NULL "
        "AND (day_obs, seq_num, exposure_id) > (20250401, -1, -1)",
        "day_obs >= 20250401 AND day_obs < 20250410 AND seq_num IS NOT NULL "
        "AND (day_obs, seq_num, exposure_id) > (20250409, 2, 2025040900002)",
        "day_obs >= 20250410 AND seq_num IS NOT NULL "
        "AND (day_obs, seq_num, exposure_id) > (20250410, -1, -1)",
        "day_obs >= 20250410 AND seq_num IS NOT NULL "
        "AND (day_obs, seq_num, exposure_id) > (20250411, 1, 2025041100001)",
    ]
    assert guide.swept and guide.error is None
    assert guide.checked_at == NOW and guide.updated_at == NOW
    assert guide.exposures_seen == 5
    assert spans(guide) == [
        ("P", 20250409, 1, 2),
        ("Q", 20250410, 1, 1),
        ("Q", 20250411, 1, 1),
        ("R", 20250411, 2, 2),
    ]

    # The next poll leaves the base alone and reads the two nights again.
    client.queries.clear()
    assert await svc.poll(guide)
    assert all(q.startswith("SELECT exposure_id") for q in client.queries)
    assert all("day_obs >= 20250410 AND seq_num" in q for q in client.queries)

    # On disk: the base, and the recent nights' blocks beside it.
    base = json.loads((tmp_path / "guide" / "lsstcam.json").read_text())
    recent = json.loads((tmp_path / "guide" / "lsstcam.recent.json").read_text())
    assert base["key"] == recent["key"] and base["key"]["boundary"] == 20250410
    assert [b["program"] for b in base["base"]["closed"]] == []
    assert base["base"]["open"]["program"] == "P" and base["base"]["exposures"] == 2
    assert [b["program"] for b in recent["blocks"]] == ["P", "Q", "Q", "R"]
    assert recent["exposures"] == 5


async def test_a_row_with_another_controllers_id_does_not_stop_the_guide() -> None:
    # obs_lsst adds a thousand years a controller to the day_obs part of the
    # id. Read by "exposure_id above the last one seen", such a row was the
    # last one seen from then on, and no real exposure was ever read again.
    client = FakeConsDb([row(1, "P", 0), row(2, "P", 1)])
    other = row(3, "P", 2)
    other[0] = 3025041100003
    old = on(20220315, 7, "OLD")  # before the start day, whatever its id
    old[0] = 3022031500007
    client.rows += [other, old]
    svc = make_service(client, None, page_size=10)
    guide = svc.instruments["lsstcam"]
    await svc.poll(guide)
    assert spans(guide) == [("P", 20250411, 1, 3)]

    client.rows.append(row(4, "P", 3))
    assert await svc.poll(guide)

    assert spans(guide) == [("P", 20250411, 1, 4)]
    assert guide.blocks()[0].n_exposures == 4


async def test_two_controllers_on_a_night_are_grouped_in_the_order_taken() -> None:
    # Each numbers its own exposures, so seq order is not time order: the
    # other controller's first exposure came after this one's second.
    rows = [row(1, "P", 0), row(2, "P", 2), row(1, "Q", 5)]
    rows[2][0] = 3025041100001
    svc = make_service(FakeConsDb(rows), None, page_size=10)
    guide = svc.instruments["lsstcam"]
    await svc.poll(guide)
    # By seq it would read P, Q, P: three blocks, P's run cut in two.
    assert [(b.program, b.n_exposures) for b in guide.blocks()] == [("P", 2), ("Q", 1)]
    assert guide.blocks()[0].end == T0 + timedelta(minutes=2, seconds=30)


async def test_recent_rows_that_arrive_late_change_or_go_are_seen_next_poll() -> None:
    rows = [row(1, "P", 0), row(2, "P", 1), row(3, "P", 2), row(5, "P", 4)]
    untimed = row(6, "P", 5)
    untimed[4] = untimed[5] = None  # a header that has no shutter times yet
    client = FakeConsDb([*rows, untimed])
    svc = make_service(client, None, page_size=10)
    guide = svc.instruments["lsstcam"]
    await svc.poll(guide)
    assert spans(guide) == [("P", 20250411, 1, 5)]
    assert guide.blocks()[0].n_exposures == 4
    first = guide.updated_at

    # A row below the newest arrives late, the untimed one gets its times,
    # one's program is corrected and one is deleted.
    clock = svc._now
    assert isinstance(clock, Clock)
    clock.now = NOW + timedelta(minutes=1)
    client.rows.append(row(4, "P", 3))
    client.rows[4] = row(6, "P", 5)
    client.rows[1] = row(2, "Q", 1)
    del client.rows[0]
    assert await svc.poll(guide)

    assert spans(guide) == [("Q", 20250411, 2, 2), ("P", 20250411, 3, 6)]
    assert guide.blocks()[1].n_exposures == 4 and guide.exposures_seen == 5
    assert guide.updated_at == clock.now != first

    # Nothing new: checked again, but not "updated".
    clock.now = NOW + timedelta(minutes=2)
    assert await svc.poll(guide)
    assert guide.checked_at == clock.now
    assert guide.updated_at == NOW + timedelta(minutes=1)


async def test_a_row_that_cannot_be_read_is_left_out_and_the_rest_are_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warnings: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        "lsst.ts.rubintv.data.guide.log.warning",
        lambda event, **kw: warnings.append((event, kw)),
    )
    bad = row(2, "P", 1)
    bad[4] = "not-a-time"
    worse = row(4, "P", 3)
    worse[1] = "tonight"  # reaches the parser only from a ConsDB gone odd
    client = FakeConsDb([row(1, "P", 0), bad, row(3, "P", 2)])
    svc = make_service(client, None, page_size=10)
    guide = svc.instruments["lsstcam"]

    assert await svc.poll(guide)

    # It used to stop the guide at that row, the same row failing each
    # minute with nothing on the page to say so.
    assert guide.error is None and guide.swept
    assert spans(guide) == [("P", 20250411, 1, 3)]
    assert guide.blocks()[0].n_exposures == 2
    ((event, kw),) = warnings
    assert event == "guide.rows.rejected" and kw["rows"] == 1
    assert kw["first"].startswith("2025041100002: ValueError")

    # The row is read again at every poll while its night is recent, and
    # said once; again when the count changes.
    await svc.poll(guide)
    assert len(warnings) == 1
    client.rows[1] = row(2, "P", 1)
    await svc.poll(guide)
    assert len(warnings) == 1 and guide.rejected == 0
    assert guide.blocks()[0].n_exposures == 3

    # Two in one page: both counted, the first given as the example.
    real_query = client.query_sync
    page = [bad, worse, row(5, "P", 4)]
    client.query_sync = lambda sql: (  # type: ignore[method-assign]
        QueryResult(COLUMNS, page) if "20250410, -1" in sql else real_query(sql)
    )
    assert await svc.poll(guide)
    assert warnings[-1][1]["rows"] == 2
    assert warnings[-1][1]["first"].startswith("2025041100002: ")
    assert spans(guide) == [("P", 20250411, 5, 5)]


async def test_a_newest_night_that_is_not_a_number_is_an_error() -> None:
    svc = make_service(FakeConsDb([]), None)
    client = svc._client
    client.query_sync = lambda sql: QueryResult(  # type: ignore[method-assign]
        ["day_obs"], [["tonight"]]
    )
    guide = svc.instruments["lsstcam"]
    assert not await svc.poll(guide)
    assert guide.error == "ConsDB's newest day_obs is not a number"


async def test_a_page_whose_last_row_has_no_place_is_an_error() -> None:
    bad = row(2, "P", 1)
    bad[0] = None  # nothing to ask for the next page after
    svc = make_service(FakeConsDb([row(1, "P", 0), bad]), None, page_size=10)
    client = svc._client
    assert isinstance(client, FakeConsDb)
    monkeypatch_rows = sorted(client.rows, key=lambda r: r[2])
    client.query_sync = lambda sql: (  # type: ignore[method-assign]
        QueryResult(["day_obs"], [[20250411]])
        if sql.startswith("SELECT MAX")
        else QueryResult(COLUMNS, monkeypatch_rows if "20250410, -1" in sql else [])
    )
    guide = svc.instruments["lsstcam"]
    assert not await svc.poll(guide)
    assert guide.error == (
        "ConsDB returned a row without day_obs, seq_num and exposure_id"
    )


async def test_the_boundary_follows_the_newest_night_and_blocks_carry_over(
    tmp_path: Path,
) -> None:
    # One program right through: a single block over three nights, whichever
    # side of the boundary each night is on.
    client = FakeConsDb([on(20250409, 1, "P"), on(20250410, 1, "P", -1430)])
    clock = Clock(datetime(2025, 4, 11, 2, 0, tzinfo=UTC))
    svc = make_service(client, tmp_path, max_gap=timedelta(hours=30), clock=clock)
    guide = svc.instruments["lsstcam"]
    await svc.poll(guide)
    assert guide.boundary == 20250409
    assert spans(guide) == [("P", 20250409, 1, 1)]
    assert guide.blocks()[0].day_obs_end == 20250410
    base_file = tmp_path / "guide" / "lsstcam.json"
    assert json.loads(base_file.read_text())["base"]["exposures"] == 0

    # A new night, before the daily read is due: 04-09 leaves the recent
    # nights and joins the base.
    clock.now += timedelta(hours=23)
    client.rows.append(on(20250411, 1, "P", -1430))
    client.queries.clear()
    await svc.poll(guide)

    assert guide.boundary == 20250410
    assert "MAX(day_obs)" not in "".join(client.queries)  # not a new sweep
    (block,) = guide.blocks()
    assert (block.day_obs, block.day_obs_end, block.n_exposures) == (
        20250409,
        20250411,
        3,
    )
    cached = json.loads(base_file.read_text())
    assert cached["key"]["boundary"] == 20250410
    assert cached["base"]["exposures"] == 1 and cached["base"]["open"]

    # And the next polls start from there, each from the same place: the
    # block that carries over is not counted again every time.
    client.queries.clear()
    for _ in range(3):
        await svc.poll(guide)
    assert all("day_obs >= 20250410 AND seq_num" in q for q in client.queries)
    assert len(guide.blocks()) == 1 and guide.blocks()[0].n_exposures == 3
    assert guide.exposures_seen == 3


async def test_a_row_dated_ahead_is_shown_but_does_not_move_the_boundary() -> None:
    client = FakeConsDb([row(1, "P", 0), on(20991231, 1, "FUTURE")])
    svc = make_service(client, None, page_size=10)
    guide = svc.instruments["lsstcam"]
    await svc.poll(guide)
    # Were the boundary to follow it, no real night would be read again.
    assert guide.boundary == 20250410
    assert [b.program for b in guide.blocks()] == ["P", "FUTURE"]
    client.rows.append(row(2, "P", 1))
    await svc.poll(guide)
    assert spans(guide)[0] == ("P", 20250411, 1, 2)


async def test_older_nights_are_read_again_once_a_day(tmp_path: Path) -> None:
    client = FakeConsDb([on(20250405, 1, "P"), row(1, "Q", 0)])
    clock = Clock(NOW)
    svc = make_service(client, tmp_path, page_size=10, clock=clock)
    guide = svc.instruments["lsstcam"]
    await svc.poll(guide)

    # A correction to a night that is no longer recent: not seen by a poll,
    client.rows[0] = on(20250405, 1, "FIXED")
    clock.now = NOW + timedelta(hours=23, minutes=59)
    await svc.poll(guide)
    assert [b.program for b in guide.blocks()] == ["P", "Q"]
    assert guide.swept_at == NOW

    # but by the daily read of everything, which replaces the base.
    clock.now = NOW + timedelta(hours=24)
    await svc.poll(guide)
    assert [b.program for b in guide.blocks()] == ["FIXED", "Q"]
    assert guide.swept_at == clock.now and guide.updated_at == clock.now
    cached = json.loads((tmp_path / "guide" / "lsstcam.json").read_text())
    assert cached["base"]["open"]["program"] == "FIXED"


async def test_a_daily_read_that_fails_leaves_the_blocks_it_had() -> None:
    client = FakeConsDb([on(20250405, 1, "P"), row(1, "Q", 0)])
    clock = Clock(NOW)
    svc = make_service(client, None, page_size=10, clock=clock)
    guide = svc.instruments["lsstcam"]
    await svc.poll(guide)
    clock.now = NOW + timedelta(days=1)
    client.rows[0] = on(20250405, 1, "FIXED")
    client.fail = True

    assert not await svc.poll(guide)

    assert guide.error == "ConsDB HTTP 503"
    assert [b.program for b in guide.blocks()] == ["P", "Q"]
    assert guide.checked_at == NOW and guide.swept_at == NOW
    client.fail = False
    assert await svc.poll(guide)
    assert guide.error is None and guide.checked_at == clock.now
    assert [b.program for b in guide.blocks()] == ["FIXED", "Q"]


async def test_a_sweep_cut_short_carries_on_from_the_page_it_reached() -> None:
    # Page 1 lands, then ConsDB drops out on page 2: the error is reported,
    # nothing is shown as done, and the next poll asks for page 2, not for
    # the history from the start again.
    client = FakeConsDb(
        [on(20250405, 1, "P"), on(20250405, 2, "P", 1), on(20250406, 1, "P")]
        + [row(1, "Q", 0)],
        errors={2: ConsDbError("ConsDB unreachable: connection reset")},
    )
    svc = make_service(client, None)
    guide = svc.instruments["lsstcam"]

    assert not await svc.poll(guide)

    assert guide.error == "ConsDB unreachable: connection reset"
    assert not guide.swept and guide.blocks() == []
    assert guide.exposures_seen == 2  # the page shows how far it got
    client.queries.clear()
    client.errors = {}
    assert await svc.poll(guide)
    assert client.pages()[0].endswith("> (20250405, 2, 2025040500002)")
    assert guide.swept
    assert spans(guide) == [("P", 20250405, 1, 2), ("P", 20250406, 1, 1)] + [
        ("Q", 20250411, 1, 1)
    ]


async def test_consdb_failure_keeps_blocks_and_reports_error(tmp_path: Path) -> None:
    client = FakeConsDb([row(1, "P", 0)])
    svc = make_service(client, None)
    guide = svc.instruments["lsstcam"]
    await svc.poll(guide)
    client.fail = True
    assert not await svc.poll(guide)
    assert guide.error and "503" in guide.error
    assert len(guide.blocks()) == 1
    client.fail = False
    await svc.poll(guide)
    assert guide.error is None


async def test_a_consdb_reply_that_is_not_an_object_is_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Reported like any other failure, so the page says why it is stale,
    # rather than escaping poll() as an AttributeError.
    monkeypatch.setattr(consdb, "urlopen", lambda req, timeout=0: io.BytesIO(b"null"))
    svc = make_service(ConsDbClient("http://consdb.test/consdb/query"), None)
    guide = svc.instruments["lsstcam"]
    assert not await svc.poll(guide)
    assert guide.error == "ConsDB returned an unexpected reply"
    assert not guide.swept


async def test_a_fault_that_is_not_an_outage_is_reported_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Only a ConsDbError used to set the error. Anything else left the page
    # reading "updated <the last good time>", with no warning, for as long
    # as it went on.
    logged: list[str] = []
    monkeypatch.setattr(
        "lsst.ts.rubintv.data.guide.log.exception",
        lambda event, **kw: logged.append(event),
    )
    client = FakeConsDb([row(1, "P", 0)])
    svc = make_service(client, None)
    guide = svc.instruments["lsstcam"]
    await svc.poll(guide)
    client.errors = {len(client.queries): KeyError("secret detail")}

    assert not await svc.poll(guide)

    assert guide.error == "the guide could not be updated (KeyError)"
    assert logged == ["guide.poll.error"]
    assert len(guide.blocks()) == 1 and guide.checked_at == NOW
    assert await svc.poll(guide)
    assert guide.error is None


async def test_a_cache_is_shown_at_once_and_as_last_known_while_consdb_is_down(
    tmp_path: Path,
) -> None:
    client = FakeConsDb([on(20250405, 1, "P"), row(1, "Q", 0), row(2, "Q", 1)])
    svc = make_service(client, tmp_path, page_size=10)
    await svc.poll(svc.instruments["lsstcam"])
    client.queries.clear()
    client.fail = True

    fresh = make_service(client, tmp_path, page_size=10)
    guide = fresh.instruments["lsstcam"]
    fresh._load_cache(guide)

    # Before any query: the whole of what was last known, and not "loading".
    assert guide.swept and client.queries == []
    assert spans(guide) == [("P", 20250405, 1, 1), ("Q", 20250411, 1, 2)]
    assert guide.exposures_seen == 3 and guide.updated_at == NOW
    assert guide.checked_at is None
    assert not await fresh.poll(guide)
    assert guide.swept and guide.error == "ConsDB HTTP 503"
    assert len(guide.blocks()) == 2

    # Back up: the base is a day old at most, so only the recent nights.
    client.fail = False
    client.queries.clear()
    client.rows.append(row(3, "Q", 2))
    assert await fresh.poll(guide)
    assert all("day_obs >= 20250410 AND seq_num" in q for q in client.queries)
    assert spans(guide) == [("P", 20250405, 1, 1), ("Q", 20250411, 1, 3)]


@pytest.mark.parametrize(
    "change",
    [
        {"key": "version"},
        {"since": "2025-04-02"},
        {"max_gap": timedelta(minutes=10)},
    ],
)
async def test_a_cache_built_otherwise_is_ignored(
    change: dict[str, Any], tmp_path: Path
) -> None:
    client = FakeConsDb([on(20250405, 1, "P"), row(1, "Q", 0)])
    svc = make_service(client, tmp_path)
    await svc.poll(svc.instruments["lsstcam"])
    path = tmp_path / "guide" / "lsstcam.json"
    if "key" in change:
        raw = json.loads(path.read_text())
        raw["key"]["version"] = 99
        path.write_text(json.dumps(raw))
        change = {}

    fresh = make_service(client, tmp_path, **change)
    guide = fresh.instruments["lsstcam"]
    fresh._load_cache(guide)
    assert guide.blocks() == [] and guide.base is None and not guide.swept


@pytest.mark.parametrize("recent", ["of another base", "missing"])
async def test_recent_blocks_from_another_base_are_not_joined_to_this_one(
    recent: str, tmp_path: Path
) -> None:
    client = FakeConsDb([on(20250405, 1, "P"), row(1, "Q", 0)])
    svc = make_service(client, tmp_path)
    await svc.poll(svc.instruments["lsstcam"])
    path = tmp_path / "guide" / "lsstcam.recent.json"
    raw = json.loads(path.read_text())
    raw["key"]["swept_at"] = "2025-04-01T00:00:00.000Z"
    path.write_text(json.dumps(raw))
    if recent == "missing":
        path.unlink()

    fresh = make_service(client, tmp_path)
    guide = fresh.instruments["lsstcam"]
    fresh._load_cache(guide)
    assert spans(guide) == [("P", 20250405, 1, 1)]  # the base alone


async def test_a_cache_that_fails_partway_leaves_nothing_half_loaded(
    tmp_path: Path,
) -> None:
    # The closed blocks used to be kept when the open one failed to load,
    # and the cold sweep that followed then added every block a second time.
    client = FakeConsDb([on(20250405, 1, "P"), on(20250406, 1, "Q"), row(1, "R", 0)])
    svc = make_service(client, tmp_path)
    await svc.poll(svc.instruments["lsstcam"])
    path = tmp_path / "guide" / "lsstcam.json"
    raw = json.loads(path.read_text())
    del raw["base"]["open"]["begin"]
    path.write_text(json.dumps(raw))

    fresh = make_service(client, tmp_path)
    guide = fresh.instruments["lsstcam"]
    with pytest.raises(KeyError):
        fresh._load_cache(guide)
    assert guide.blocks() == [] and guide.base is None
    await fresh.poll(guide)
    assert [b.program for b in guide.blocks()] == ["P", "Q", "R"]


async def test_a_failed_cache_write_is_said_once_and_retried_next_poll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(
        "lsst.ts.rubintv.data.guide.log.warning",
        lambda event, **kw: warnings.append(event),
    )
    client = FakeConsDb([row(1, "P", 0)])
    svc = make_service(client, tmp_path)
    guide = svc.instruments["lsstcam"]
    # Mid-run, a file where the cache directory should be makes the write
    # raise an OSError, and does so even when the tests run as root (unlike
    # chmod).
    blocker = tmp_path / "guide"
    blocker.rmdir()
    blocker.write_text("not a directory")

    await svc.poll(guide)
    await svc.poll(guide)

    # The polls still succeed: the blocks are served, only persistence lags,
    # and a directory that stays unwritable is not a warning a minute.
    assert guide.swept and guide.error is None and len(guide.blocks()) == 1
    assert warnings == ["guide.cache.write_failed"]
    assert guide.base_dirty  # the write is still owed

    blocker.unlink()
    await svc.poll(guide)  # no new rows, but the owed write goes out
    assert not guide.base_dirty and not guide.recent_dirty
    assert (blocker / "lsstcam.json").is_file()
    assert (blocker / "lsstcam.recent.json").is_file()


async def test_an_unusable_cache_dir_disables_the_cache_with_one_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # As the S3 disk cache does: cache_dir defaults to the PVC mount, which
    # a pod without one, or a dev machine, lacks. That is "no cache", not a
    # write retried, and warned about, on every poll.
    warnings: list[str] = []
    monkeypatch.setattr(
        "lsst.ts.rubintv.data.guide.log.warning",
        lambda event, **kw: warnings.append(event),
    )
    (tmp_path / "guide").write_text("not a directory")
    client = FakeConsDb([row(1, "P", 0)])
    svc = make_service(client, tmp_path)
    guide = svc.instruments["lsstcam"]

    await svc.poll(guide)
    client.rows.append(row(2, "P", 1))
    await svc.poll(guide)

    assert len(guide.blocks()) == 1 and guide.error is None
    assert warnings == ["guide.cache.disabled"]
    assert not guide.base_dirty and not guide.recent_dirty


async def test_a_cache_file_that_cannot_be_dropped_does_not_stop_a_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(
        "lsst.ts.rubintv.data.guide.log.warning",
        lambda event, **kw: warnings.append(event),
    )
    client = FakeConsDb([on(20250405, 1, "P"), row(1, "Q", 0)])
    svc = make_service(client, tmp_path, page_size=10)
    guide = svc.instruments["lsstcam"]
    await svc.poll(guide)
    # A directory where the file was: unlink raises an OSError for it, and
    # does so even when the tests run as root.
    base_file = tmp_path / "guide" / "lsstcam.json"
    base_file.unlink()
    base_file.mkdir()

    await svc.rebuild()

    assert warnings == ["guide.cache.drop_failed", "guide.rebuild"]
    assert guide.sweep_due and guide.wake.is_set()
    client.queries.clear()
    assert await svc.poll(guide)  # the read goes ahead all the same
    assert "MAX(day_obs)" in client.queries[0] and not guide.sweep_due


async def until(condition: Any) -> None:
    """Let the loop run until ``condition()`` holds; a bound, not a timing."""
    async with asyncio.timeout(30):
        while not condition():
            await asyncio.sleep(0)


async def test_the_loop_survives_a_corrupt_cache_and_keeps_polling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    logged: list[str] = []
    monkeypatch.setattr(
        "lsst.ts.rubintv.data.guide.log.exception",
        lambda event, **kw: logged.append(event),
    )
    cache = tmp_path / "guide" / "lsstcam.json"
    cache.parent.mkdir()
    cache.write_text('{"key": {"version": 3, "si')  # a torn write
    # The first query fails with something other than a ConsDbError: a
    # fault, not an outage, which the loop must outlive just the same.
    client = FakeConsDb([row(1, "P", 0)], errors={0: KeyError("exposure_id")})
    svc = make_service(client, tmp_path, poll_interval=0.001)
    guide = svc.instruments["lsstcam"]

    svc.start()
    assert svc.running(guide)
    await until(lambda: guide.swept and not guide.recent_dirty)
    await svc.stop()

    assert not svc.running(guide)
    assert logged == ["guide.cache.load_failed", "guide.poll.error"]
    # A cold start: the second tick swept from the beginning and the good
    # state replaced the corrupt cache.
    assert spans(guide) == [("P", 20250411, 1, 1)]
    assert json.loads(cache.read_text())["key"]["version"] == 3


async def test_stop_during_a_poll_ends_the_loop_without_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logged: list[str] = []
    monkeypatch.setattr(
        "lsst.ts.rubintv.data.guide.log.exception",
        lambda event, **kw: logged.append(event),
    )
    svc = make_service(FakeConsDb([]), None)
    polling = asyncio.Event()

    async def hanging_poll(guide: Any) -> bool:
        polling.set()
        await asyncio.Event().wait()  # a query that never returns
        return True

    monkeypatch.setattr(svc, "poll", hanging_poll)
    svc.start()
    guide = svc.instruments["lsstcam"]
    task = guide.task
    assert task is not None
    await polling.wait()

    await svc.stop()

    assert task.cancelled() and guide.task is None
    assert logged == []  # a shutdown is not a failed poll


async def test_rebuild_drops_the_cache_and_reads_the_base_again_at_once(
    tmp_path: Path,
) -> None:
    client = FakeConsDb([on(20250405, 1, "P"), row(1, "Q", 0)])
    # An hour between polls: only a rebuild's wake-up can bring the next.
    svc = make_service(client, tmp_path, page_size=10, poll_interval=3600)
    guide = svc.instruments["lsstcam"]
    svc.start()
    base_file = tmp_path / "guide" / "lsstcam.json"
    recent_file = tmp_path / "guide" / "lsstcam.recent.json"
    await until(lambda: base_file.is_file() and recent_file.is_file())
    swept = len([q for q in client.queries if "MAX(day_obs)" in q])
    assert swept == 1

    # What an operator does on doubting what is shown: an older night was
    # corrected, and the daily read is hours off.
    client.rows[0] = on(20250405, 1, "FIXED")
    client.fail = True
    await svc.rebuild()
    await until(lambda: guide.error is not None)
    # The files are gone, and the blocks stay up until the new read works.
    assert not base_file.exists() and not recent_file.exists()
    assert [b.program for b in guide.blocks()] == ["P", "Q"]

    client.fail = False
    await svc.rebuild()
    await until(lambda: [b.program for b in guide.blocks()] == ["FIXED", "Q"])
    await until(base_file.is_file)
    await svc.stop()
    assert json.loads(base_file.read_text())["base"]["open"]["program"] == "FIXED"


def build_service(**override: Any) -> GuideService:
    """A service from the smallest values it accepts, bar ``override``."""
    kwargs: dict[str, Any] = {
        "instruments": ["lsstcam"],
        "since_day_obs": "2025-04-01",
        "max_gap": timedelta(0),
        "poll_interval": 0.001,
        "page_size": 1,
        "cache_dir": None,
    }
    kwargs.update(override)
    return GuideService(FakeConsDb([]), kwargs.pop("instruments"), **kwargs)


@pytest.mark.parametrize(
    ("override", "message"),
    [
        # Names go into the SQL's schema name, so only ConsDB's own shape.
        ({"instruments": ["lsstcam; drop"]}, "instrument name: 'lsstcam; drop'"),
        ({"instruments": ["LSSTCam"]}, "instrument name: 'LSSTCam'"),
        ({"instruments": ["lsstcam\n"]}, "instrument name"),
        ({"instruments": ["lsstcam", ""]}, "instrument name: ''"),
        ({"instruments": []}, "no guide instrument"),
        ({"since_day_obs": "2025/04/01"}, "start day: '2025/04/01'"),
        ({"since_day_obs": "2025-04-01T00:00"}, "start day"),
        ({"since_day_obs": "2025-13-45"}, "start day"),
        ({"since_day_obs": "yesterday"}, "start day"),
        ({"since_day_obs": ""}, "start day: ''"),
        # A poll that never sleeps, or never wakes.
        ({"poll_interval": 0}, "poll interval"),
        ({"poll_interval": -1}, "poll interval"),
        ({"poll_interval": float("inf")}, "poll interval"),
        ({"poll_interval": float("nan")}, "poll interval"),
        # LIMIT 0 never reads a short page, so one poll would never end.
        ({"page_size": 0}, "page size"),
        ({"page_size": -5}, "page size"),
        ({"max_gap": timedelta(minutes=-1)}, "block gap"),
    ],
)
def test_settings_the_guide_cannot_use_are_refused(
    override: dict[str, Any], message: str
) -> None:
    # Each is a ValueError, the one thing the app's lifespan takes to mean
    # "run without the guide" (see test_guide_api).
    with pytest.raises(ValueError, match=message):
        build_service(**override)


def test_the_smallest_usable_settings_are_accepted() -> None:
    svc = build_service()
    assert list(svc.instruments) == ["lsstcam"]


@pytest.mark.parametrize("day", ["2025-04-01", " 2025-04-01\n", "2025-4-1"])
async def test_the_start_day_is_read_as_a_date(day: str) -> None:
    # 2025-4-1 used to become day 202541, above every real night.
    assert parse_since(day) == 20250401
    client = FakeConsDb([on(20250331, 1, "BEFORE"), on(20250401, 1, "P")])
    svc = make_service(client, None, since=day)
    guide = svc.instruments["lsstcam"]
    await svc.poll(guide)
    assert spans(guide) == [("P", 20250401, 1, 1)]
    assert guide.boundary == 20250401  # never before the start day


def test_missing_or_blank_token_file_means_no_token(tmp_path: Path) -> None:
    from lsst.ts.rubintv.data.consdb import read_token

    assert read_token(None) is None
    assert read_token(tmp_path / "absent") is None  # logged, not raised
    blank = tmp_path / "blank"
    blank.write_text("  \n")
    assert read_token(blank) is None
    real = tmp_path / "real"
    real.write_text("gt-secret\n")
    assert read_token(real) == "gt-secret"


def test_a_token_wrapped_over_lines_is_read_as_one(tmp_path: Path) -> None:
    # A line break inside a token would have http.client refuse the header
    # with an error that quotes the token; the breaks are dropped instead.
    from lsst.ts.rubintv.data.consdb import read_token

    wrapped = tmp_path / "wrapped"
    wrapped.write_text("gt-sec\r\nret-\n tail\n")
    assert read_token(wrapped) == "gt-secret-tail"
