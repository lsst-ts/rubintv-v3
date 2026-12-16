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
    since_exposure_id,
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
    h = BlockGrouper(MAX_GAP)
    h.load_dict(json.loads(json.dumps(g.to_dict())))
    assert h.blocks() == g.blocks()
    h.add(exp(2, "P", 6, day_obs=20250413))
    assert nights(h.blocks()[1])[-1] == (20250413, 1, 2)


def test_grouper_round_trips_through_its_dict_form() -> None:
    g = BlockGrouper(MAX_GAP)
    for e in [exp(1, "P", 0), exp(2, "Q", 1), exp(3, "Q", 2)]:
        g.add(e)
    h = BlockGrouper(MAX_GAP)
    h.load_dict(json.loads(json.dumps(g.to_dict())))
    assert [b.to_dict() for b in h.blocks()] == [b.to_dict() for b in g.blocks()]
    assert h.last == g.last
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


class FakeConsDb(ConsDbClient):
    """Answers the guide's paged ``exposure_id > N ... LIMIT M`` query from
    an in-memory row list, recording every SQL it sees. ``errors`` maps a
    query's index (0 = the first query) to the exception it raises."""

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
        m = re.search(r"exposure_id > (\d+) ORDER BY exposure_id ASC LIMIT (\d+)", sql)
        assert m, sql
        after, limit = int(m.group(1)), int(m.group(2))
        rows = [r for r in self.rows if r[0] > after][:limit]
        return QueryResult(COLUMNS, rows)


def row(seq: int, program: str, begin_min: float, day_obs: int = 20250411) -> list[Any]:
    e = exp(seq, program, begin_min, day_obs=day_obs)
    tai = lambda t: (t + TAI_MINUS_UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")  # noqa: E731
    return [e.exposure_id, e.day_obs, e.seq_num, program, tai(e.begin), tai(e.end)]


def make_service(
    client: ConsDbClient,
    cache_dir: Path | None,
    page_size: int = 2,
    poll_interval: float = 3600,
) -> GuideService:
    return GuideService(
        client,
        ["lsstcam"],
        since_day_obs="2025-04-01",
        max_gap=MAX_GAP,
        poll_interval=poll_interval,
        page_size=page_size,
        cache_dir=cache_dir,
    )


async def test_programs_are_every_one_a_block_was_recorded_under() -> None:
    client = FakeConsDb([row(1, "P", 0), row(2, "E8024", 1), row(3, "P", 2)])
    svc = make_service(client, None, page_size=10)
    assert svc.programs() == set()

    await svc.poll(svc.instruments["lsstcam"])

    assert svc.programs() == {"P", "E8024"}


async def test_poll_pages_until_caught_up_and_persists(tmp_path: Path) -> None:
    client = FakeConsDb([row(1, "P", 0), row(2, "P", 1), row(3, "Q", 2)])
    svc = make_service(client, tmp_path)
    guide = svc.get("lsstcam")
    assert guide is not None and not guide.swept

    n = await svc.poll(guide)

    assert n == 3
    assert len(client.queries) == 2  # a full page of 2, then a short page of 1
    assert guide.swept and guide.error is None
    assert [(b.program, b.seq_num_0, b.seq_num_1) for b in guide.blocks()] == [
        ("P", 1, 2),
        ("Q", 3, 3),
    ]
    assert guide.last_exposure_id == 2025041100003
    cached = json.loads((tmp_path / "guide" / "lsstcam.json").read_text())
    assert cached["last_exposure_id"] == 2025041100003
    assert len(cached["grouper"]["closed"]) == 1 and cached["grouper"]["open"]


async def test_warm_start_only_fetches_newer_exposures(tmp_path: Path) -> None:
    client = FakeConsDb([row(1, "P", 0), row(2, "P", 1)])
    svc = make_service(client, tmp_path, page_size=10)
    await svc.poll(svc.instruments["lsstcam"])

    client.rows.append(row(3, "P", 2))
    client.queries.clear()
    fresh = make_service(client, tmp_path, page_size=10)
    guide = fresh.instruments["lsstcam"]
    fresh._load_cache(guide)
    assert guide.last_exposure_id == 2025041100002
    await fresh.poll(guide)

    assert "exposure_id > 2025041100002" in client.queries[0]
    (block,) = guide.blocks()
    assert (block.seq_num_0, block.seq_num_1, block.n_exposures) == (1, 3, 3)


async def test_stale_cache_is_ignored(tmp_path: Path) -> None:
    client = FakeConsDb([row(1, "P", 0)])
    svc = make_service(client, tmp_path)
    await svc.poll(svc.instruments["lsstcam"])
    path = tmp_path / "guide" / "lsstcam.json"
    raw = json.loads(path.read_text())
    raw["version"] = 99
    path.write_text(json.dumps(raw))

    fresh = make_service(client, tmp_path)
    guide = fresh.instruments["lsstcam"]
    fresh._load_cache(guide)
    assert guide.blocks() == [] and guide.last_exposure_id == 2025040100000 - 1


async def test_consdb_failure_keeps_blocks_and_reports_error(tmp_path: Path) -> None:
    client = FakeConsDb([row(1, "P", 0)])
    svc = make_service(client, None)
    guide = svc.instruments["lsstcam"]
    await svc.poll(guide)
    client.fail = True
    await svc.poll(guide)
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
    assert await svc.poll(guide) == 0
    assert guide.error == "ConsDB returned an unexpected reply"
    assert not guide.swept


async def test_a_sweep_that_fails_partway_persists_the_pages_it_read(
    tmp_path: Path,
) -> None:
    # Page 1 lands, then ConsDB drops out on page 2: the error is reported,
    # the sweep isn't marked done, and the cache records page 1 so a restart
    # resumes after it instead of re-reading from the start.
    client = FakeConsDb(
        [row(1, "P", 0), row(2, "P", 1), row(3, "P", 2)],
        errors={1: ConsDbError("ConsDB unreachable: connection reset")},
    )
    svc = make_service(client, tmp_path)
    guide = svc.instruments["lsstcam"]

    assert await svc.poll(guide) == 2

    assert guide.error == "ConsDB unreachable: connection reset"
    assert not guide.swept and not guide.dirty
    fresh = make_service(client, tmp_path)
    resumed = fresh.instruments["lsstcam"]
    fresh._load_cache(resumed)
    assert resumed.last_exposure_id == 2025041100002
    await fresh.poll(resumed)
    assert "exposure_id > 2025041100002" in client.queries[-1]
    assert resumed.swept
    assert [(b.seq_num_0, b.seq_num_1) for b in resumed.blocks()] == [(1, 3)]


async def test_a_failed_cache_write_is_logged_and_retried_next_poll(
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

    # The poll still succeeds: the blocks are served, only persistence lags.
    assert guide.swept and guide.error is None and len(guide.blocks()) == 1
    assert warnings == ["guide.cache.write_failed"]
    assert guide.dirty  # the write is still owed

    blocker.unlink()
    await svc.poll(guide)  # no new rows, but the owed write goes out
    assert not guide.dirty
    cached = json.loads((blocker / "lsstcam.json").read_text())
    assert cached["last_exposure_id"] == 2025041100001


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
    assert not guide.dirty


async def test_run_loop_survives_a_corrupt_cache_and_a_crashing_poll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    logged: list[str] = []
    monkeypatch.setattr(
        "lsst.ts.rubintv.data.guide.log.exception",
        lambda event, **kw: logged.append(event),
    )
    cache = tmp_path / "guide" / "lsstcam.json"
    cache.parent.mkdir()
    cache.write_text('{"version": 1, "grouper": {"clo')  # a torn write
    # The first query fails with something other than a ConsDbError (a bug
    # rather than an outage), which poll() lets out and the loop must absorb.
    client = FakeConsDb([row(1, "P", 0)], errors={0: KeyError("exposure_id")})
    svc = make_service(client, tmp_path, poll_interval=30)
    guide = svc.instruments["lsstcam"]
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)
        if len(sleeps) == 2:
            raise asyncio.CancelledError  # as stop() would, mid-sleep

    with monkeypatch.context() as m:
        m.setattr(asyncio, "sleep", fake_sleep)
        with pytest.raises(asyncio.CancelledError):
            await svc._run(guide)

    assert logged == ["guide.cache.load_failed", "guide.poll.error"]
    assert sleeps == [30, 30]  # the poll interval after each tick, failed or not
    # A cold start: the second tick swept from the beginning and the good
    # state replaced the corrupt cache.
    assert all("exposure_id > 2025040099999" in q for q in client.queries)
    assert guide.swept
    assert [(b.seq_num_0, b.seq_num_1) for b in guide.blocks()] == [(1, 1)]
    assert json.loads(cache.read_text())["last_exposure_id"] == 2025041100001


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

    async def hanging_poll(guide: Any) -> int:
        polling.set()
        await asyncio.Event().wait()  # a query that never returns
        return 0

    monkeypatch.setattr(svc, "poll", hanging_poll)
    svc.start()
    (task,) = svc._tasks
    await polling.wait()

    await svc.stop()

    assert task.cancelled() and svc._tasks == []
    assert logged == []  # a shutdown is not a failed poll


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
def test_the_sweep_starts_just_below_the_start_days_first_exposure(day: str) -> None:
    # exposure_id is day_obs * 100000 + seq_num. 2025-4-1 used to become
    # day 202541, an id above every real exposure.
    assert since_exposure_id(day) == 2025040099999
    guide = build_service(since_day_obs=day).instruments["lsstcam"]
    assert guide.last_exposure_id == 2025040099999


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
