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

"""Observing-block guide: exposures from ConsDB grouped into blocks.

A port of the data half of Josh Meyers' RubinTV Guide
(https://github.com/jmeyers314/rubintv_guide, BSD-2). There, a cron on
USDF pulled every LSSTCam exposure from ConsDB, grouped consecutive
exposures of the same science program (with no pause longer than 15
minutes) into one block, and published ``blocks.json``. Here the same
grouping runs inside the app:

- the nights before a boundary (the day before the newest night ConsDB
  holds) are read once, in ``day_obs`` order, and folded into a base
  that is kept;
- every poll reads the nights from the boundary on again, whole, and
  regroups them from where the base left off, so a row that arrives
  late, a program corrected afterwards or a row deleted shows at the
  next poll;
- once a day the base is read again from the start and swapped in only
  if the whole read succeeded, so nothing older stays wrong for longer
  than that;
- grouping is a one-pass state machine, so the service holds blocks and
  the place it has reached, never the history's exposures;
- the result is persisted under the cache dir so a restart is warm.

Nothing is kept of how far the reading has got that a later read does
not replace. An earlier version read "every exposure_id above the last
one seen", and saved that id: one row whose id sorted above the rest (a
non-OCS controller's, which ``obs_lsst`` puts a thousand years on) then
stopped the guide for good, restarts included, while it reported itself
healthy. Rows are selected and ordered by ``day_obs`` and ``seq_num``
here, and the id only breaks ties.

guide broke rows at Chilean noon instead.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from lsst.ts.rubintv.data.consdb import ConsDbClient, ConsDbError
from lsst.ts.rubintv.logging import get_logger

log = get_logger(__name__)

# ConsDB's obs_start/obs_end are TAI ISO strings; UTC has trailed TAI by
# 37 s since 2017 and no leap second is scheduled, so a constant is exact
# for every exposure the observatory has taken.
TAI_MINUS_UTC = timedelta(seconds=37)

# Instrument names flow into the SQL schema name, so they are validated
# rather than quoted: ConsDB schemas are ``cdb_<lowercase name>``. Used
# with ``fullmatch``: ``$`` alone lets a trailing line break through.
_INSTRUMENT_RE = re.compile(r"[a-z0-9_]+")

# 2: blocks over the rollover record their range on each night.
# 3: the cache holds the base and the recent nights' blocks apart, and no
# exposure_id to carry on from. An older cache is swept afresh.
_CACHE_VERSION = 3

# How many of the newest nights each poll reads again, whole. Two keeps
# last night in reach until the next noon-UTC rollover, a day after it
# ended, which is when its late rows and corrections arrive.
RECENT_NIGHTS = 2

# How often the nights before those are read again from the start.
FULL_SWEEP_SECONDS = 24 * 60 * 60.0

_COLUMNS = "exposure_id, day_obs, seq_num, science_program, obs_start, obs_end"


@dataclass(frozen=True)
class Exposure:
    """The slice of a ConsDB exposure row the grouping needs."""

    exposure_id: int
    day_obs: int
    seq_num: int
    program: str
    begin: datetime
    end: datetime


@dataclass
class Night:
    """A block's seq range on one of the nights it covers."""

    day_obs: int
    seq_num_0: int
    seq_num_1: int


@dataclass
class Block:
    """A run of consecutive exposures of one science program."""

    program: str
    begin: datetime
    end: datetime
    seq_num_0: int
    seq_num_1: int
    day_obs: int
    """day_obs of the first exposure (YYYYMMDD)."""
    day_obs_end: int
    """day_obs of the last exposure; differs from ``day_obs`` when a block
    straddles the noon-UTC rollover."""
    n_exposures: int = 1
    nights: list[Night] = field(default_factory=list)
    """For a block that straddles the rollover, where seq numbers restart,
    its seq range on each night in turn; empty for a block within one
    night, whose own range says it."""

    def to_dict(self) -> dict[str, Any]:
        return {
            "program": self.program,
            "begin": _iso(self.begin),
            "end": _iso(self.end),
            "seq_num_0": self.seq_num_0,
            "seq_num_1": self.seq_num_1,
            "day_obs": self.day_obs,
            "day_obs_end": self.day_obs_end,
            "n_exposures": self.n_exposures,
            "nights": [asdict(n) for n in self.nights],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Block:
        return cls(
            program=str(raw["program"]),
            begin=_parse_iso(raw["begin"]),
            end=_parse_iso(raw["end"]),
            seq_num_0=int(raw["seq_num_0"]),
            seq_num_1=int(raw["seq_num_1"]),
            day_obs=int(raw["day_obs"]),
            day_obs_end=int(raw["day_obs_end"]),
            n_exposures=int(raw.get("n_exposures", 1)),
            nights=[Night(**n) for n in raw.get("nights", [])],
        )


def _iso(t: datetime) -> str:
    return t.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_iso(s: str) -> datetime:
    t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def tai_to_utc(value: str) -> datetime:
    """Parse a ConsDB TAI timestamp (ISO, usually zone-less) as aware UTC."""
    t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if t.tzinfo is None:
        t = t.replace(tzinfo=UTC)
    return t - TAI_MINUS_UTC


def day_obs_str(day_obs: int) -> str:
    """``20250410`` -> ``2025-04-10``."""
    s = f"{day_obs:08d}"
    return f"{s[:4]}-{s[4:6]}-{s[6:]}"


def exposure_from_record(rec: dict[str, Any]) -> Exposure | None:
    """Build an :class:`Exposure` from a ConsDB row, or ``None`` if the row
    lacks the timing the grouping needs (a header without shutter times
    can't be placed on the timeline)."""
    start, end = rec.get("obs_start"), rec.get("obs_end")
    if start is None or end is None:
        return None
    program = rec.get("science_program")
    return Exposure(
        exposure_id=int(rec["exposure_id"]),
        day_obs=int(rec["day_obs"]),
        seq_num=int(rec["seq_num"]),
        program=str(program) if program else "unknown",
        begin=tai_to_utc(start),
        end=tai_to_utc(end),
    )


class BlockGrouper:
    """One-pass grouping of exposures into blocks.

    Same rule as the guide's ``group_into_blocks``: an exposure joins the
    open block when it has the same science program as the previous
    exposure and started less than ``max_gap`` after that one ended;
    otherwise the open block closes and a new one starts. Exposures must
    arrive in time order: ``fold`` puts one night's in order.

    A closed block is never changed again, which is what lets ``mark``
    and ``rewind`` go back to an earlier place cheaply.
    """

    def __init__(self, max_gap: timedelta) -> None:
        self.max_gap = max_gap
        self.closed: list[Block] = []
        self.open: Block | None = None
        self.last: Exposure | None = None
        self.exposures = 0
        """How many exposures have been added."""

    def fold(self, night: list[Exposure]) -> None:
        """Add one night's exposures, in the order they were taken.

        ConsDB hands them over by ``seq_num``, which is time order for one
        controller. Two controllers on the same night number their
        exposures separately, so the start time decides.
        """
        for exp in sorted(night, key=lambda e: (e.begin, e.exposure_id)):
            self.add(exp)

    def mark(self) -> Mark:
        """Where the grouping stands, to come back to with ``rewind``."""
        return Mark(len(self.closed), _copy(self.open), self.last, self.exposures)

    def rewind(self, mark: Mark) -> None:
        """Go back to ``mark``, dropping everything added since. The open
        block is a copy, so the one handed out before this is left as it
        was."""
        del self.closed[mark.closed :]
        self.open = _copy(mark.open)
        self.last = mark.last
        self.exposures = mark.exposures

    def add(self, exp: Exposure) -> None:
        prev, block = self.last, self.open
        self.last = exp
        self.exposures += 1
        if block is not None and prev is not None:
            same_program = exp.program == prev.program
            gap_ok = (exp.begin - prev.end) < self.max_gap
            if same_program and gap_ok:
                block.end = exp.end
                block.seq_num_1 = exp.seq_num
                block.n_exposures += 1
                if exp.day_obs != block.day_obs_end:
                    # Over the rollover: the night so far ends at the
                    # previous exposure and the next starts afresh.
                    if not block.nights:
                        block.nights.append(
                            Night(block.day_obs, block.seq_num_0, prev.seq_num)
                        )
                    block.nights.append(Night(exp.day_obs, exp.seq_num, exp.seq_num))
                    block.day_obs_end = exp.day_obs
                elif block.nights:
                    block.nights[-1].seq_num_1 = exp.seq_num
                return
            self.closed.append(block)
        self.open = Block(
            program=exp.program,
            begin=exp.begin,
            end=exp.end,
            seq_num_0=exp.seq_num,
            seq_num_1=exp.seq_num,
            day_obs=exp.day_obs,
            day_obs_end=exp.day_obs,
        )

    def blocks(self) -> list[Block]:
        """Every block so far, the still-open one last."""
        return self.closed + ([self.open] if self.open is not None else [])

    # -- persistence ---------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        last = self.last
        return {
            "exposures": self.exposures,
            "closed": [b.to_dict() for b in self.closed],
            "open": self.open.to_dict() if self.open else None,
            "last": (
                None
                if last is None
                else {
                    "exposure_id": last.exposure_id,
                    "day_obs": last.day_obs,
                    "seq_num": last.seq_num,
                    "program": last.program,
                    "begin": _iso(last.begin),
                    "end": _iso(last.end),
                }
            ),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any], max_gap: timedelta) -> BlockGrouper:
        """A grouper as ``to_dict`` left it. Built apart and returned whole,
        so a dict that fails partway leaves nothing half-loaded behind."""
        grouper = cls(max_gap)
        grouper.closed = [Block.from_dict(b) for b in raw.get("closed", [])]
        open_raw = raw.get("open")
        grouper.open = Block.from_dict(open_raw) if open_raw else None
        last_raw = raw.get("last")
        grouper.last = (
            None
            if not last_raw
            else Exposure(
                exposure_id=int(last_raw["exposure_id"]),
                day_obs=int(last_raw["day_obs"]),
                seq_num=int(last_raw["seq_num"]),
                program=str(last_raw["program"]),
                begin=_parse_iso(last_raw["begin"]),
                end=_parse_iso(last_raw["end"]),
            )
        )
        grouper.exposures = int(raw.get("exposures", 0))
        return grouper


@dataclass(frozen=True)
class Mark:
    """A place a :class:`BlockGrouper` reached: how many blocks were
    closed, the open block as it then was, the last exposure, the count."""

    closed: int
    open: Block | None
    last: Exposure | None
    exposures: int


def _copy(block: Block | None) -> Block | None:
    if block is None:
        return None
    return replace(block, nights=[replace(n) for n in block.nights])


def parse_since(day_obs: str) -> int:
    """``2025-04-01`` -> ``20250401``, the day_obs ConsDB holds.

    ``day_obs`` is ``YYYY-MM-DD``, and anything else is a ``ValueError``
    that names it. Stripping the hyphens and calling ``int`` was not
    enough: ``2025-4-1`` became day 202541, and ``2025-13-45`` passed as
    a date.
    """
    try:
        day = datetime.strptime(day_obs.strip(), "%Y-%m-%d")
    except ValueError:
        raise ValueError(
            f"invalid guide start day: {day_obs!r} is not a YYYY-MM-DD date"
        ) from None
    return int(day.strftime("%Y%m%d"))


def _days_before(day_obs: int, days: int) -> int:
    """The day_obs ``days`` before ``day_obs``; 20250401, 1 -> 20250331."""
    day = datetime.strptime(f"{day_obs:08d}", "%Y%m%d") - timedelta(days=days)
    return int(day.strftime("%Y%m%d"))


def _current_day_obs(now: datetime) -> int:
    """The observing day ``now`` falls in (noon-UTC rollover)."""
    return int((now - timedelta(hours=12)).strftime("%Y%m%d"))


Key = tuple[int, int, int]
"""A row's place in the order pages are read in: day_obs, seq_num,
exposure_id."""


@dataclass
class _Page:
    """One page of a query, already turned into exposures."""

    exposures: list[Exposure]
    rows: int
    last: Key | None
    """The last row's place, for the next page to start after."""
    rejected: int = 0
    """Rows that could not be read as exposures (not the ones that only
    lack their times, which are simply not yet placeable)."""
    rejected_sample: str | None = None


@dataclass
class _Sweep:
    """A read of the base that is under way.

    Kept on the instrument between polls, so one that ConsDB cut short
    carries on from the last page it read instead of from the start.
    """

    boundary: int
    grouper: BlockGrouper
    after: Key
    night: list[Exposure] = field(default_factory=list)
    """The night being read, folded once a later night's row shows it is
    complete."""


@dataclass
class InstrumentGuide:
    """Per-instrument state: what is served, and what it is built from."""

    instrument: str
    base: BlockGrouper | None = None
    """The grouping of every night before ``boundary``, as last read."""
    base_mark: Mark | None = None
    """Where ``base`` stood after those nights. Each poll rewinds to it
    and folds the recent nights on from there."""
    boundary: int = 0
    """The first day_obs each poll reads again."""
    swept_at: datetime | None = None
    """When ``base`` was last read from ConsDB from the start."""
    published: list[Block] = field(default_factory=list)
    """The blocks the API serves. Replaced whole, never changed in place:
    request handlers read it from other threads."""
    swept: bool = False
    """False until there are blocks to show: after the first full read,
    or a cache loaded in its place. The API shows a loading state while
    it is false."""
    updated_at: datetime | None = None
    """When the blocks last changed."""
    checked_at: datetime | None = None
    """When a poll last succeeded, whether or not it changed anything. A
    quiet day and a guide that has stopped differ only in this."""
    error: str | None = None
    """Why the last poll failed, whatever the failure was; ``None`` once
    one succeeds."""
    exposures_seen: int = 0
    rejected: int = 0
    """Rows of the recent nights that could not be read, at the last poll."""
    sweep: _Sweep | None = None
    sweep_due: bool = False
    """Set to have the next poll read the base again (see ``rebuild``)."""
    base_dirty: bool = False
    recent_dirty: bool = False
    write_failed: bool = False
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None

    def blocks(self) -> list[Block]:
        return self.published


class GuideService:
    """Keep per-instrument block lists current against ConsDB.

    One background task per instrument: load the cached state, then loop
    "read the base if it is due; read the recent nights again and regroup
    them; persist; sleep". A failed poll is reported in ``error`` and
    retried next tick; the blocks already built stay served.
    """

    def __init__(
        self,
        client: ConsDbClient,
        instruments: list[str],
        *,
        since_day_obs: str,
        max_gap: timedelta,
        poll_interval: float,
        page_size: int,
        cache_dir: Path | None,
        recent_nights: int = RECENT_NIGHTS,
        full_sweep_interval: float = FULL_SWEEP_SECONDS,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        # Every refusal here is a ValueError, which the app's lifespan turns
        # into "no guide" instead of a failed start (see app._build_guide).
        if not instruments:
            raise ValueError("no guide instrument is named")
        for name in instruments:
            if not _INSTRUMENT_RE.fullmatch(name):
                raise ValueError(f"invalid guide instrument name: {name!r}")
        if not 0 < poll_interval < math.inf:
            raise ValueError(f"invalid guide poll interval: {poll_interval!r}")
        if page_size < 1:
            raise ValueError(f"invalid guide page size: {page_size!r}")
        if max_gap < timedelta(0):
            raise ValueError(f"invalid guide block gap: {max_gap!r}")
        self._client = client
        self._since = parse_since(since_day_obs)
        self._poll_interval = poll_interval
        self._page_size = page_size
        self._recent_nights = max(1, recent_nights)
        self._full_sweep_interval = full_sweep_interval
        self._now = now or (lambda: datetime.now(UTC))
        self._cache_dir = cache_dir / "guide" if cache_dir else None
        # Probe the cache dir once up front, as the S3 disk cache does:
        # cache_dir defaults to the PVC mount (/scratch), which not every pod
        # (or dev machine) has, and an unusable one means "no cache", not a
        # write retried and warned about on every poll.
        if self._cache_dir is not None:
            try:
                self._cache_dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                log.warning(
                    "guide.cache.disabled", dir=str(self._cache_dir), error=str(exc)
                )
                self._cache_dir = None
        self._max_gap = max_gap
        self.instruments: dict[str, InstrumentGuide] = {
            name: InstrumentGuide(name) for name in instruments
        }

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        for guide in self.instruments.values():
            guide.task = asyncio.create_task(
                self._run(guide), name=f"guide-{guide.instrument}"
            )

    async def stop(self) -> None:
        tasks = [g.task for g in self.instruments.values() if g.task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for guide in self.instruments.values():
            guide.task = None

    def get(self, instrument: str) -> InstrumentGuide | None:
        return self.instruments.get(instrument)

    def programs(self) -> set[str]:
        """Every science program a block has been recorded under so far."""
        return {b.program for g in self.instruments.values() for b in g.blocks()}

    def running(self, guide: InstrumentGuide) -> bool:
        """Whether the instrument's task is alive. One that has ended, which
        only a fault in the loop itself could cause, updates nothing and
        reports nothing, so health asks."""
        return guide.task is not None and not guide.task.done()

    async def rebuild(self) -> None:
        """Drop every instrument's cache and have its base read again now.

        For an operator who doubts what the guide shows. The blocks stay
        served until the new read has succeeded.
        """
        for guide in self.instruments.values():
            await asyncio.to_thread(self._drop_cache, guide)
            guide.sweep = None
            guide.sweep_due = True
            guide.wake.set()
        log.warning("guide.rebuild", instruments=list(self.instruments))

    # -- the loop ------------------------------------------------------------

    async def _run(self, guide: InstrumentGuide) -> None:
        try:
            await asyncio.to_thread(self._load_cache, guide)
        except Exception:  # noqa: BLE001 - a bad cache file is a cold start
            log.exception("guide.cache.load_failed", instrument=guide.instrument)
        while True:
            await self.poll(guide)
            # The poll interval, cut short when a rebuild is asked for.
            try:
                await asyncio.wait_for(guide.wake.wait(), self._poll_interval)
            except TimeoutError:
                pass
            guide.wake.clear()

    async def poll(self, guide: InstrumentGuide) -> bool:
        """Bring the instrument's blocks up to date; return whether it
        worked. Sets ``error`` on any failure instead of raising, so the
        API can show why the guide is stale and the loop carries on."""
        try:
            if self._sweep_is_due(guide):
                await self._sweep(guide)
            await self._refresh(guide)
        except ConsDbError as exc:
            guide.error = str(exc)
            log.warning(
                "guide.consdb.error", instrument=guide.instrument, error=str(exc)
            )
        except Exception as exc:  # noqa: BLE001 - reported, and retried
            # Not an outage but a fault, here or in what ConsDB sent. The
            # page is told as much as is safe to show; the log has the rest.
            guide.error = f"the guide could not be updated ({type(exc).__name__})"
            log.exception("guide.poll.error", instrument=guide.instrument)
        else:
            guide.error = None
            guide.checked_at = self._now()
            if not guide.swept:
                guide.swept = True
        await self._persist(guide)
        return guide.error is None

    def _sweep_is_due(self, guide: InstrumentGuide) -> bool:
        if guide.base is None or guide.swept_at is None or guide.sweep_due:
            return True
        age = (self._now() - guide.swept_at).total_seconds()
        return age >= self._full_sweep_interval

    async def _sweep(self, guide: InstrumentGuide) -> None:
        """Read every night before the boundary and make it the base.

        The boundary is the newest night ConsDB holds, less the recent
        nights. It follows the data and not the clock, so that a test
        stand replaying older nights still has its newest ones re-read on
        every poll; the clock only caps it, against a row dated ahead.
        """
        today = _current_day_obs(self._now())
        newest = await self._newest_day_obs(guide, today)
        boundary = max(
            self._since,
            _days_before(newest if newest else today, self._recent_nights - 1),
        )
        sweep = guide.sweep
        if sweep is None or sweep.boundary != boundary:
            sweep = _Sweep(
                boundary, BlockGrouper(self._max_gap), after=(self._since, -1, -1)
            )
            guide.sweep = sweep
        while boundary > self._since:
            page = await self._read_page(guide, self._since, boundary, sweep.after)
            for exp in page.exposures:
                if sweep.night and exp.day_obs != sweep.night[0].day_obs:
                    sweep.grouper.fold(sweep.night)
                    sweep.night = []
                sweep.night.append(exp)
            if page.last is not None:
                sweep.after = page.last
            if not guide.swept:  # the first read: let the page show it filling
                guide.exposures_seen = sweep.grouper.exposures + len(sweep.night)
            if page.rows < self._page_size:
                break
        sweep.grouper.fold(sweep.night)
        guide.base = sweep.grouper
        guide.base_mark = sweep.grouper.mark()
        guide.boundary = boundary
        guide.swept_at = self._now()
        guide.sweep = None
        guide.sweep_due = False
        guide.base_dirty = True
        log.info(
            "guide.swept",
            instrument=guide.instrument,
            blocks=len(sweep.grouper.blocks()),
            exposures=sweep.grouper.exposures,
            before=boundary,
        )

    async def _refresh(self, guide: InstrumentGuide) -> None:
        """Read the recent nights again and regroup them onto the base."""
        base, mark = guide.base, guide.base_mark
        assert base is not None and mark is not None  # _sweep ran, or a cache
        nights: dict[int, list[Exposure]] = {}
        after: Key = (guide.boundary, -1, -1)
        rejected, sample = 0, None
        while True:
            page = await self._read_page(guide, guide.boundary, None, after)
            for exp in page.exposures:
                nights.setdefault(exp.day_obs, []).append(exp)
            rejected += page.rejected
            sample = sample or page.rejected_sample
            if page.last is not None:
                after = page.last
            if page.rows < self._page_size:
                break

        # The boundary moves on with the newest night (never past today's,
        # whatever a row claims), and the nights it leaves join the base.
        today = _current_day_obs(self._now())
        held = [day for day in nights if day <= today]
        boundary = guide.boundary
        if held:
            boundary = max(boundary, _days_before(max(held), self._recent_nights - 1))
        # No awaits from here to the end: the regrouping is one step for
        # everything else on the loop.
        base.rewind(mark)
        for day in sorted(nights):
            # The boundary only moves up to a night that was read, so when
            # it has moved this is reached, at that night at the latest.
            if day >= boundary and guide.boundary != boundary:
                guide.base_mark = base.mark()
                guide.boundary = boundary
                guide.base_dirty = True
            base.fold(nights[day])

        blocks = base.blocks()
        if blocks != guide.published:
            guide.published = blocks
            guide.updated_at = self._now()
            guide.recent_dirty = True
        guide.exposures_seen = base.exposures
        if rejected != guide.rejected:
            # Said when it changes, not on every poll: the row is read
            # again each time for as long as its night is recent.
            guide.rejected = rejected
            if rejected:
                log.warning(
                    "guide.rows.rejected",
                    instrument=guide.instrument,
                    rows=rejected,
                    first=sample,
                )

    # -- ConsDB --------------------------------------------------------------

    async def _newest_day_obs(self, guide: InstrumentGuide, today: int) -> int | None:
        sql = (
            "SELECT MAX(day_obs) AS day_obs "
            f"FROM cdb_{guide.instrument}.exposure "
            f"WHERE day_obs >= {self._since} AND day_obs <= {today}"
        )
        records = (await self._client.query(sql)).records()
        value = records[0].get("day_obs") if records else None
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            raise ConsDbError("ConsDB's newest day_obs is not a number") from None

    async def _read_page(
        self, guide: InstrumentGuide, first: int, before: int | None, after: Key
    ) -> _Page:
        """One page of the nights from ``first`` up to (not including)
        ``before``, starting after the row at ``after``.

        Selected and ordered by day_obs and seq_num, with the exposure_id
        only to tell two controllers' rows apart: nothing here depends on
        ids rising with time. Only whole numbers go into the SQL.
        """
        upper = f"AND day_obs < {before} " if before is not None else ""
        sql = (
            f"SELECT {_COLUMNS} "
            f"FROM cdb_{guide.instrument}.exposure "
            f"WHERE day_obs >= {first} {upper}"
            "AND seq_num IS NOT NULL "
            "AND (day_obs, seq_num, exposure_id) "
            f"> ({after[0]}, {after[1]}, {after[2]}) "
            f"ORDER BY day_obs, seq_num, exposure_id LIMIT {self._page_size}"
        )
        page = await asyncio.to_thread(self._read_page_sync, sql)
        if page.rows:
            log.debug("guide.page", instrument=guide.instrument, rows=page.rows)
        return page

    def _read_page_sync(self, sql: str) -> _Page:
        """Run the query and turn its rows into exposures, off the loop: a
        page is tens of thousands of rows during a sweep."""
        records = self._client.query_sync(sql).records()
        page = _Page([], len(records), None)
        for rec in records:
            try:
                exp = exposure_from_record(rec)
            except (KeyError, TypeError, ValueError) as exc:
                # One row ConsDB holds in a form this can't read. Left out
                # and counted; the rows after it are still read.
                page.rejected += 1
                if page.rejected_sample is None:
                    row_id = rec.get("exposure_id")
                    page.rejected_sample = f"{row_id}: {type(exc).__name__}: {exc}"
                continue
            if exp is not None:
                page.exposures.append(exp)
        if records:
            last = records[-1]
            try:
                page.last = (
                    int(last["day_obs"]),
                    int(last["seq_num"]),
                    int(last["exposure_id"]),
                )
            except (KeyError, TypeError, ValueError):
                # Without it the next page can't be asked for.
                raise ConsDbError(
                    "ConsDB returned a row without day_obs, seq_num and exposure_id"
                ) from None
        return page

    # -- cache ---------------------------------------------------------------

    def _cache_paths(self, instrument: str) -> tuple[Path, Path] | None:
        """The base's file and the recent nights' file. Apart, so that a
        night's observing rewrites the small one each minute and the
        history's only when the boundary moves."""
        if self._cache_dir is None:
            return None
        return (
            self._cache_dir / f"{instrument}.json",
            self._cache_dir / f"{instrument}.recent.json",
        )

    def _cache_key(self, guide: InstrumentGuide) -> dict[str, Any]:
        """What a cache must match to be used: what the blocks were built
        with, and which base the recent nights' file goes with."""
        return {
            "version": _CACHE_VERSION,
            "since": self._since,
            "max_gap_seconds": self._max_gap.total_seconds(),
            "boundary": guide.boundary,
            "swept_at": _iso(guide.swept_at) if guide.swept_at else None,
        }

    def _load_cache(self, guide: InstrumentGuide) -> None:
        paths = self._cache_paths(guide.instrument)
        if paths is None or not paths[0].is_file():
            return
        raw = json.loads(paths[0].read_text())
        key = raw.get("key") or {}
        if (
            key.get("version") != _CACHE_VERSION
            or key.get("since") != self._since
            or key.get("max_gap_seconds") != self._max_gap.total_seconds()
        ):
            log.info("guide.cache.skipped", instrument=guide.instrument, reason="stale")
            return
        # Everything is read before anything is kept, so a file that fails
        # partway leaves a cold start and not half a history.
        base = BlockGrouper.from_dict(raw["base"], self._max_gap)
        swept_at = _parse_iso(key["swept_at"])
        boundary = int(key["boundary"])
        published = base.blocks()
        exposures = base.exposures
        updated_at: datetime | None = None
        if paths[1].is_file():
            recent = json.loads(paths[1].read_text())
            if recent.get("key") == key:
                tail = [Block.from_dict(b) for b in recent["blocks"]]
                published = base.closed + tail
                exposures = int(recent["exposures"])
                updated = recent.get("updated_at")
                updated_at = _parse_iso(updated) if updated else None
        guide.base, guide.base_mark = base, base.mark()
        guide.boundary, guide.swept_at = boundary, swept_at
        guide.published, guide.exposures_seen = published, exposures
        guide.updated_at = updated_at
        # A loaded cache is something to show: "last known", not "loading".
        guide.swept = True
        log.info(
            "guide.cache.loaded",
            instrument=guide.instrument,
            blocks=len(published),
            swept_at=key["swept_at"],
        )

    async def _persist(self, guide: InstrumentGuide) -> None:
        if guide.base_dirty or guide.recent_dirty:
            await asyncio.to_thread(self._write_cache, guide)

    def _write_cache(self, guide: InstrumentGuide) -> None:
        paths = self._cache_paths(guide.instrument)
        base, mark = guide.base, guide.base_mark
        if paths is None or base is None or mark is None:
            guide.base_dirty = guide.recent_dirty = False
            return
        key = self._cache_key(guide)
        try:
            if guide.base_dirty:
                # The base as it stood at the boundary: the blocks closed by
                # then, and the open block and last exposure of the mark.
                at_mark = BlockGrouper(self._max_gap)
                at_mark.closed = base.closed[: mark.closed]
                at_mark.open, at_mark.last = mark.open, mark.last
                at_mark.exposures = mark.exposures
                _write_json(paths[0], {"key": key, "base": at_mark.to_dict()})
                guide.base_dirty = False
            # The recent nights' file either way: it changed, or the base it
            # names in its key did.
            _write_json(
                paths[1],
                {
                    "key": key,
                    "exposures": guide.exposures_seen,
                    "updated_at": _iso(guide.updated_at) if guide.updated_at else None,
                    "blocks": [b.to_dict() for b in guide.published[mark.closed :]],
                },
            )
            guide.recent_dirty = False
            guide.write_failed = False
        except OSError as exc:  # best-effort, like the S3 disk cache
            # Owed, and tried again at the next poll, but said once: a
            # directory that stays unwritable would otherwise warn a minute.
            if not guide.write_failed:
                log.warning(
                    "guide.cache.write_failed", path=str(paths[0]), error=str(exc)
                )
            guide.write_failed = True

    def _drop_cache(self, guide: InstrumentGuide) -> None:
        for path in self._cache_paths(guide.instrument) or ():
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                log.warning("guide.cache.drop_failed", path=str(path), error=str(exc))


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload))
    tmp.replace(path)
