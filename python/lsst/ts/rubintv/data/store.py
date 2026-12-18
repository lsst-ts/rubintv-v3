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

"""The EventStore — the single source of truth for indexed data.

It consumes ``ObjectEvent``s (from a listing or a push source), maintains the
per-``(location, camera)`` indexes the API reads, and publishes coarse
``StoreChange``s to the ``EventBus`` so listeners refetch/repush the right
slice. Nothing else mutates the indexes.

Deletion is handled by *reconciliation*, not per-key removal events. A
listing of a prefix is authoritative for that prefix: anything indexed
under it but absent from the listing is gone. ``reconcile`` applies that as
a set difference, which makes deletion detection independent of event
ordering — a rename (put new name, delete old) lands as "the slot still
exists", because presence is keyed by (channel, seq) rather than by
filename. Callers must pass the scope their listing actually covered
(:class:`ScanScope`), so a single-date listing can never prune dates it
didn't examine.

Concurrency: the store belongs to the event loop, and nothing here locks.
Every mutation and every read is made on the loop's thread, and neither
``_mutate`` nor ``reconcile`` awaits, so an event, or a reconcile, is applied
whole before anything else runs. A batch is not: ``apply`` yields between
events, and a reader may see part of one. ``date_index`` and ``snapshot``
hand back the live ``DateIndex`` objects, not copies, so a caller takes what
it needs from one before it next awaits, and passes nothing of it to a
thread: the API handlers that read the store are ``async`` for that reason,
and the cache encodes a slice on the loop before a thread writes it
(``cache.SliceWriter``). The listings and file writes that do run on worker
threads never touch the store from there.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass, replace

from lsst.ts.rubintv.data.bus import EventBus
from lsst.ts.rubintv.data.events import (
    ChangeType,
    ObjectEvent,
    ObjectKind,
    SeqNum,
    StoreChange,
)
from lsst.ts.rubintv.data.index import DateIndex, ExtInfo, PerDayRef
from lsst.ts.rubintv.data.parser import (
    parse_channel_event,
    parse_metadata,
    parse_night_report,
)
from lsst.ts.rubintv.logging import get_logger

log = get_logger(__name__)

# Key into the per-(location, camera) indexes.
LocCam = tuple[str, str]
# (loc_cam, date, channel, seq) — seq is None for the per-day artifact.
_Slot = tuple[LocCam, str, str, SeqNum | None]


@dataclass(frozen=True, slots=True)
class ScanScope:
    """What a listing actually covered, so reconciliation can't over-prune.

    A listing is authoritative only for the prefix it enumerated. The poll
    engine lists one camera-date at a time and names that date in
    ``dates``, so nothing else is touched. ``dates`` of ``None`` puts every
    indexed date in scope: only ``scripts/check_reconcile.py``, which lists
    a whole camera, uses it.

    ``protect`` names dates that survive even when in scope and absent from
    the listing. The engine no longer passes it: the days a faster loop
    lists are left out of the slower loops' listings instead.
    """

    dates: frozenset[str] | None = None
    protect: frozenset[str] = frozenset()

    def covers(self, date: str) -> bool:
        return self.dates is None or date in self.dates


@dataclass(frozen=True, slots=True)
class ReconcileResult:
    """What a reconciliation removed.

    ``dropped`` are dates whose index emptied and was deleted; ``changed``
    are dates that lost entries but survive, so their cache slice is stale
    and must be rewritten by the caller.
    """

    dropped: set[str]
    changed: set[str]


class EventStore:
    """In-memory index of all channel data, keyed by (location, camera)."""

    def __init__(
        self, bus: EventBus | None = None, *, reconcile_dry_run: bool = False
    ) -> None:
        self._bus = bus or EventBus()
        # (loc, cam) -> date -> DateIndex
        self._dates: dict[LocCam, dict[str, DateIndex]] = defaultdict(dict)
        # (loc, cam) -> set of dates (calendar); sorted when read
        self._calendar: dict[LocCam, set[str]] = defaultdict(set)
        # When set, reconcile() computes and logs what it *would* remove but
        # leaves the index untouched. Lets a deployment be observed against a
        # live bucket before deletion is trusted; see reconcile().
        self._dry_run = reconcile_dry_run

    @property
    def bus(self) -> EventBus:
        return self._bus

    # -- warm start ------------------------------------------------------

    def load_snapshot(self, snapshot: dict[LocCam, dict[str, DateIndex]]) -> None:
        """Seed the indexes from a cached snapshot (warm start).

        Replaces any existing slices for the given keys. Reconciliation
        against S3 happens on the next scan — the cache is never trusted as
        truth, only as a head start.
        """
        for loc_cam, dates in snapshot.items():
            self._dates[loc_cam] = dict(dates)
            self._calendar[loc_cam] = set(dates.keys())

    def snapshot(self) -> dict[LocCam, dict[str, DateIndex]]:
        """Return the full index, for persistence. The dicts are copies; the
        ``DateIndex`` objects in them are the live ones."""
        return {loc_cam: dict(dates) for loc_cam, dates in self._dates.items()}

    def clear(self) -> None:
        """Drop every indexed slice and calendar entry.

        Used by the admin 'flush historical cache' action: after this the
        store is empty and a triggered rescan cold-rebuilds it from S3. An
        apply that had yielded part way through a batch carries on into the
        emptied store. Nothing is published here: pages catch up from the
        ``calendarUpdate`` and ``channelData`` the rescan publishes as it
        refills the store.
        """
        self._dates.clear()
        self._calendar.clear()

    # -- ingestion -------------------------------------------------------

    # Yield to the event loop every N events so a large poll batch (the
    # current-day scan can return 6000+ events for a busy camera) doesn't
    # monopolise the loop and starve in-flight API requests.
    _YIELD_EVERY = 200
    # Yield every N publishes too. The bus queue is bounded (1000) and the
    # pump drains it only when it gets the loop, so one apply that changed
    # more slices than that (a push batch across many dates; a listing is
    # one camera-date) would otherwise overflow it, and the bus would drop
    # the rest with a ``bus.subscriber.slow`` warning. Must stay well under
    # the queue size; the pump empties the whole queue each time it runs.
    _PUBLISH_YIELD_EVERY = 100

    async def apply(self, events: list[ObjectEvent]) -> set[tuple[str, str, str]]:
        """Apply a batch of object events and publish resulting changes.

        Batched so one listing's changes publish together, with
        duplicate StoreChanges coalesced first. Each event is applied whole,
        but a long batch yields to the loop as it goes, so a reader may see
        it part-applied. Only an event that actually altered the index
        publishes: the poller re-lists everything every cycle, so an
        unchanged listing must be silent or every subscribed tab would
        refetch each second.

        Returns the set of ``(location, camera, date)`` slices touched, so a
        caller (e.g. the poll engine) can persist exactly those to disk.
        """
        changes: set[StoreChange] = set()
        # The index holds one extension per slot, so a slot listed with two
        # files (legacy data, a sidecar) takes the first and ignores the rest.
        # Recording each in turn would swap the answer back and forth on every
        # re-listing and publish each time. The poller lists in sorted key
        # order, so the first is the file the proxy resolves for the slot.
        claimed: set[_Slot] = set()
        for i, event in enumerate(events):
            parsed = self._classify(event)
            if parsed is None:
                continue  # non-conforming key — safely ignored
            loc_cam, change, slot = parsed
            if slot is not None and event.kind is ObjectKind.CREATED:
                if slot in claimed:
                    continue
                claimed.add(slot)
            # A date the calendar hasn't seen is a calendar change as well as
            # a data change; ``channelData`` alone doesn't make a client
            # refetch the calendar.
            new_date = (
                change is not None
                and change.date is not None
                and change.date not in self._calendar[loc_cam]
            )
            # A date's first night-report object changes what its payload
            # says (``has_night_report``). Pages on the camera topic read
            # that to offer the Nightly Summary tab and don't hear
            # ``nightReport``, so it is a data change for them as well. The
            # last one to go is covered by ``reconcile``.
            first_report = (
                change is not None
                and change.type == "nightReport"
                and change.date is not None
                and not self.has_night_report(*loc_cam, change.date)
            )
            altered = self._mutate(event.kind, loc_cam, event)
            if altered and change is not None:
                changes.add(change)
                if first_report:
                    changes.add(
                        StoreChange("channelData", loc_cam[0], loc_cam[1], change.date)
                    )
                if new_date and change.date in self._calendar[loc_cam]:
                    changes.add(
                        StoreChange(
                            "calendarUpdate", loc_cam[0], loc_cam[1], change.date
                        )
                    )
            if i and i % self._YIELD_EVERY == 0:
                await asyncio.sleep(0)
        if changes:
            # Only an apply that changed something: the current-day poll
            # applies every prefix's whole listing each second, nearly always
            # to no effect, and that was most of a debug log.
            log.debug("store.apply", events=len(events), changes=len(changes))
        for i, change in enumerate(changes):
            self._bus.publish(change)
            if i and i % self._PUBLISH_YIELD_EVERY == 0:
                await asyncio.sleep(0)
        return {(c.location, c.camera, c.date) for c in changes if c.date is not None}

    def _classify(
        self, event: ObjectEvent
    ) -> tuple[LocCam, StoreChange | None, _Slot | None] | None:
        """Route an object event to a (loc, cam) and the change it implies.

        The third item is the index slot a channel object fills, ``None`` for
        night-report objects (indexed by key) and metadata (a flag per date).
        """
        loc = event.location
        if (ev := parse_channel_event(event.key)) is not None:
            loc_cam = (loc, ev.camera)
            if ev.is_per_day:
                # One per-day artifact per channel, whatever its sentinel.
                return (
                    loc_cam,
                    StoreChange("perDay", loc, ev.camera, ev.day_obs),
                    (loc_cam, ev.day_obs, ev.channel, None),
                )
            return (
                loc_cam,
                StoreChange("channelData", loc, ev.camera, ev.day_obs),
                (loc_cam, ev.day_obs, ev.channel, ev.seq_num),
            )
        if (md := parse_metadata(event.key)) is not None:
            return (
                (loc, md.camera),
                StoreChange("metadata", loc, md.camera, md.day_obs),
                None,
            )
        if (nr := parse_night_report(event.key)) is not None:
            return (
                (loc, nr.camera),
                StoreChange("nightReport", loc, nr.camera, nr.day_obs),
                None,
            )
        return None

    def _mutate(self, kind: ObjectKind, loc_cam: LocCam, event: ObjectEvent) -> bool:
        """Insert a single object into the indexes (awaits nothing).

        Only CREATED does anything. Deletion is reconciliation's job (see
        :meth:`reconcile`) — a per-key REMOVED can't be applied safely on its
        own. The index holds a slot's presence, not the file behind it, so
        a rename (CREATED(new), REMOVED(old), both naming one slot) would
        empty a slot that is still filled; and a notification that arrives
        late or twice would remove an object written again since. A source
        that reports removals gives them to ``PollEngine.ingest``, which
        lists the date again and reconciles against that.

        Returns True if the index changed.
        """
        if kind is ObjectKind.CREATED:
            return self._insert(loc_cam, event)
        return False

    def _insert(self, loc_cam: LocCam, event: ObjectEvent) -> bool:
        key = event.key
        if (ev := parse_channel_event(key)) is not None:
            idx = self._date_index(loc_cam, ev.day_obs)
            self._calendar[loc_cam].add(ev.day_obs)
            if ev.is_per_day:
                # Presence + seq + extension is the whole payload: the rest of
                # the key is {camera}/{date}/{channel}/, which every caller
                # already has, and the proxy finds the file under the seq
                # directory (by its conventional name, else by listing it).
                ref = PerDayRef(seq=str(ev.seq_num), ext=ev.ext)
                if idx.per_day.get(ev.channel) == ref:
                    return False
                idx.per_day[ev.channel] = ref
                return True
            seqs = idx.channels.setdefault(ev.channel, set())
            added = ev.seq_num not in seqs
            seqs.add(ev.seq_num)
            ext = idx.extensions.setdefault(ev.channel, ExtInfo())
            return ext.record(ev.seq_num, ev.ext) or added
        if (nr := parse_night_report(key)) is not None:
            idx = self._date_index(loc_cam, nr.day_obs)
            self._calendar[loc_cam].add(nr.day_obs)
            # The key is fetched as it stands, so presence finds the object;
            # the ETag is kept because the producer rewrites the report's
            # text and plots under the same keys after every exposure, and a
            # rewrite has to publish for an open report to follow the night.
            added = key not in idx.night_report_keys
            idx.night_report_keys.add(key)
            etag = event.etag
            if etag is None or _same_etag(etag, idx.night_report_etags.get(key)):
                return added
            idx.night_report_etags[key] = etag
            return True
        if (md := parse_metadata(key)) is not None:
            # metadata.json content is fetched separately; the index keeps
            # its presence, which alone makes the date (the table's rows come
            # from metadata), and its ETag, so the producer rewriting today's
            # file (same key) still publishes. A source that reports no ETag
            # can't signal rewrites at all.
            idx = self._date_index(loc_cam, md.day_obs)
            self._calendar[loc_cam].add(md.day_obs)
            added = not idx.has_metadata
            idx.has_metadata = True
            if event.etag is None or _same_etag(event.etag, idx.metadata_etag):
                return added
            idx.metadata_etag = event.etag
            return True
        return False

    async def reconcile(
        self, loc_cam: LocCam, observed: set[str], scope: ScanScope
    ) -> ReconcileResult:
        """Drop indexed data absent from an authoritative listing.

        ``observed`` is every object key the listing returned. Within
        ``scope``, anything indexed but not present in ``observed`` is gone
        from the bucket and is removed: stale slots inside a date, and whole
        dates that no longer exist at all (e.g. a warm-start cache slice whose
        source keys were deleted while the process was down).

        Set-difference reconciliation is what makes deletion correct without
        per-object bookkeeping. A rename lands as CREATED(new) + REMOVED(old)
        in one batch, but both keys resolve to the same (channel, seq) slot,
        so the slot survives on the strength of the new key alone.

        Every removal is logged (``store.reconcile.stale``), because this is
        the only path that drops entries from the index (``clear`` empties it
        whole) and it acts on the strength of
        a listing: a truncated or mis-scoped listing would otherwise silently
        erase live data with no trace of what went. In ``dry_run`` mode the
        same difference is computed and logged but nothing is mutated, so a
        deployment can be watched before it is trusted.

        A date whose index holds nothing at all is dropped as well: no
        listing puts one there, but a cache slice written empty by an older
        version loads as one, and would stay on the calendar for good.

        Publishes a ``calendarUpdate`` per dropped date and a ``channelData``
        per date that lost entries and survives, so listeners refresh; and
        for either, the change each kind of object lost has when one arrives
        (``StaleEntries.change_types``), since a page that shows only that
        kind hears nothing else. Returns the dropped and
        surviving-but-changed dates so the caller can evict or rewrite their
        cache slices. It awaits nothing, so no reader sees a camera
        part-reconciled.
        """
        wanted = _index_keys(observed)
        dropped: set[str] = set()
        changed: set[str] = set()
        lost: dict[str, list[ChangeType]] = {}
        dates = self._dates.get(loc_cam)
        if not dates:
            return ReconcileResult(dropped=set(), changed=set())
        for date in list(dates):
            if not scope.covers(date) or date in scope.protect:
                continue
            idx = dates[date]
            stale = _stale_entries(idx, wanted.get(date, _EMPTY_SLICE))
            if stale.is_empty:
                if not idx.is_empty:
                    continue
            else:
                # Log before mutating, so a crash mid-apply still leaves a
                # record of what was about to go.
                log.info(
                    "store.reconcile.stale",
                    location=loc_cam[0],
                    camera=loc_cam[1],
                    date=date,
                    entries=stale.total,
                    dry_run=self._dry_run,
                    **stale.summary(),
                )
            if self._dry_run:
                continue
            _apply_stale(idx, stale)
            changed.add(date)
            lost[date] = stale.change_types()
            if idx.is_empty:
                del dates[date]
                self._calendar[loc_cam].discard(date)
                dropped.add(date)
        for date in dropped:
            log.info(
                "store.reconcile.date_dropped",
                location=loc_cam[0],
                camera=loc_cam[1],
                date=date,
            )
            self._bus.publish(
                StoreChange("calendarUpdate", loc_cam[0], loc_cam[1], date)
            )
        # A date that lost slots but still exists needs a data refresh too.
        for date in changed - dropped:
            self._bus.publish(StoreChange("channelData", loc_cam[0], loc_cam[1], date))
        # And each kind of object lost, its own change: an open Nightly
        # Summary hears only ``nightReport``, the per-day date lists are
        # refetched on ``perDay``, and the table's rows on ``metadata``.
        for date, types in lost.items():
            for change_type in types:
                self._bus.publish(
                    StoreChange(change_type, loc_cam[0], loc_cam[1], date)
                )
        return ReconcileResult(dropped=dropped, changed=changed - dropped)

    def _date_index(self, loc_cam: LocCam, date: str) -> DateIndex:
        dates = self._dates[loc_cam]
        if date not in dates:
            dates[date] = DateIndex()
        return dates[date]

    # -- reads (on the event loop: see the module docstring) -------------

    def calendar(self, location: str, camera: str) -> list[str]:
        """Return all dates with data for a camera, newest first."""
        return sorted(self._calendar.get((location, camera), set()), reverse=True)

    def latest_date(self, location: str, camera: str) -> str | None:
        """The most recent date with data for a camera, or None if it has none.

        Drives the fresh/stale dot on the Location page's camera cards
        without materialising the whole calendar.
        """
        dates = self._calendar.get((location, camera))
        return max(dates) if dates else None

    def calendar_counts(self, location: str, camera: str) -> dict[str, int]:
        """Per-date exposure count (distinct seq_nums across all channels).

        Feeds the date picker's activity overview (heatmap tint). A day with
        only per-day artifacts, a night report or metadata (no per-seq
        channels) counts as 0.
        """
        dates = self._dates.get((location, camera), {})
        counts: dict[str, int] = {}
        for date, idx in dates.items():
            seqs: set[object] = set()
            for chan_seqs in idx.channels.values():
                seqs |= chan_seqs
            counts[date] = len(seqs)
        return counts

    def calendar_max_seq(self, location: str, camera: str) -> dict[str, int]:
        """Per-date highest integer seq_num across all channels.

        Shown in the calendar's month-grid cells. Word-sentinel seqs (e.g.
        ``"final"``) and days with no numeric seqs are omitted.
        """
        dates = self._dates.get((location, camera), {})
        max_seq: dict[str, int] = {}
        for date, idx in dates.items():
            highest = -1
            for chan_seqs in idx.channels.values():
                for s in chan_seqs:
                    if isinstance(s, int) and s > highest:
                        highest = s
            if highest >= 0:
                max_seq[date] = highest
        return max_seq

    def calendar_channel_latest(self, location: str, camera: str) -> dict[str, str]:
        """Most recent date with data, per channel, newest first.

        The per-date calendar tells the channel grid which dates the *camera*
        has data on, but not which dates a given *channel* does. A channel that
        is quiet on the newest date (the grid's "no recent frame" state) needs
        its own last-known date so its card can link to that plot instead of a
        live view that would render nothing. Both per-seq channels
        (``idx.channels``) and per-day artifacts (``idx.per_day``) count as
        data. Single in-memory pass over the already-hydrated index — no scan.
        """
        dates = self._dates.get((location, camera), {})
        latest: dict[str, str] = {}
        for date in sorted(dates, reverse=True):
            idx = dates[date]
            for channel in (*idx.channels, *idx.per_day):
                if channel not in latest:
                    latest[channel] = date
        return latest

    def calendar_per_day_dates(
        self, location: str, camera: str
    ) -> dict[str, list[str]]:
        """Every date with a per-day artifact, per channel, newest first.

        A per-day channel (e.g. a night's movie) is browsed night by night,
        and the camera's own date list is no guide to which nights have one:
        a channel can stop producing long before the camera does. Only
        per-day artifacts are listed — per-seq channels would repeat most of
        the calendar for every channel.
        """
        dates = self._dates.get((location, camera), {})
        per_day: dict[str, list[str]] = {}
        for date in sorted(dates, reverse=True):
            for channel in dates[date].per_day:
                per_day.setdefault(channel, []).append(date)
        return per_day

    def image_count(self, location: str, camera: str) -> int:
        """Total channel images indexed for a camera, across every date.

        Each (channel, seq) frame counts once, as does each per-day artifact
        (a night's movie or still); night-report plots and metadata don't.
        Shown per camera on the Status page as the scan's running tally.
        Single in-memory pass that sums set sizes — no per-seq walk.
        """
        dates = self._dates.get((location, camera), {})
        return sum(
            sum(map(len, idx.channels.values())) + len(idx.per_day)
            for idx in dates.values()
        )

    def latest_channel_image(
        self, location: str, camera: str, channel: str
    ) -> tuple[str, int, str] | None:
        """Newest per-seq frame for one channel, as ``(date, seq, ext)``.

        Drives the camera-card thumbnail on location pages: the location
        endpoint turns this into a proxied image URL for the camera's primary
        channel. Walks dates newest-first and, on the first date where the
        channel has an integer seq, returns that date's highest seq with its
        file extension. Per-day artifacts (movies/stills, no comparable seq)
        and word-sentinel seqs are skipped — a card thumbnail needs a concrete
        still frame. ``None`` if the channel has no such frame anywhere.
        """
        dates = self._dates.get((location, camera), {})
        for date in sorted(dates, reverse=True):
            idx = dates[date]
            seqs = [s for s in idx.channels.get(channel, ()) if isinstance(s, int)]
            if not seqs:
                continue
            seq = max(seqs)
            ext = idx.extensions.get(channel)
            file_ext = (ext.for_seq(seq) if ext else None) or "png"
            return date, seq, file_ext
        return None

    def date_index(self, location: str, camera: str, date: str) -> DateIndex | None:
        """Return the index for one date, or ``None`` if absent. It is the
        live object, which later listings go on changing."""
        return self._dates.get((location, camera), {}).get(date)

    def has_night_report(self, location: str, camera: str, date: str) -> bool:
        idx = self.date_index(location, camera, date)
        return bool(idx and idx.night_report_keys)


def _same_etag(reported: str, held: str | None) -> bool:
    """Whether an event's ETag is the one the index holds for the object.

    The quotes are left out of the comparison: a listing gives an ETag in
    them and a bucket notification gives it bare, and the two take turns on
    the same object once a push source runs beside the listings.
    """
    return held is not None and reported.strip('"') == held.strip('"')


@dataclass(frozen=True, slots=True)
class _IndexSlice:
    """The presence an observed listing implies for one date."""

    channels: dict[str, set[SeqNum]]
    per_day: set[str]
    night_report_keys: set[str]
    has_metadata: bool = False


_EMPTY_SLICE = _IndexSlice(channels={}, per_day=set(), night_report_keys=set())


def _index_keys(observed: set[str]) -> dict[str, _IndexSlice]:
    """Project raw object keys onto the shape the index stores.

    Parsing the listing into the same (channel, seq) presence the index holds
    is what lets reconciliation be a plain set difference. A channel file's
    name never enters the comparison, so a renamed frame matches the slot it
    backs; night-report objects are compared by their whole key.
    """
    slices: dict[str, _IndexSlice] = {}

    def slice_for(date: str) -> _IndexSlice:
        if date not in slices:
            slices[date] = _IndexSlice(
                channels={}, per_day=set(), night_report_keys=set()
            )
        return slices[date]

    for key in observed:
        if (ev := parse_channel_event(key)) is not None:
            sl = slice_for(ev.day_obs)
            if ev.is_per_day:
                sl.per_day.add(ev.channel)
            else:
                sl.channels.setdefault(ev.channel, set()).add(ev.seq_num)
        elif (nr := parse_night_report(key)) is not None:
            slice_for(nr.day_obs).night_report_keys.add(key)
        elif (md := parse_metadata(key)) is not None:
            slices[md.day_obs] = replace(slice_for(md.day_obs), has_metadata=True)
    return slices


@dataclass(frozen=True, slots=True)
class StaleEntries:
    """What a reconciliation would remove from one date's index.

    Computed without mutating anything, so the same pass can drive a dry run
    (log what *would* go) and the real application. ``total`` is the count
    used for logging; ``is_empty`` says the index is already consistent with
    the listing.
    """

    seqs: dict[str, set[SeqNum]]
    per_day: set[str]
    night_report_keys: set[str]
    metadata: bool = False

    @property
    def total(self) -> int:
        return (
            sum(len(s) for s in self.seqs.values())
            + len(self.per_day)
            + len(self.night_report_keys)
            + int(self.metadata)
        )

    @property
    def is_empty(self) -> bool:
        return not (
            self.seqs or self.per_day or self.night_report_keys or self.metadata
        )

    def change_types(self) -> list[ChangeType]:
        """The change each kind of object here has to itself, as ``apply``
        publishes it when one arrives. Per-seq frames have none but
        ``channelData``, which ``reconcile`` publishes for any loss."""
        types: list[ChangeType] = []
        if self.per_day:
            types.append("perDay")
        if self.night_report_keys:
            types.append("nightReport")
        if self.metadata:
            types.append("metadata")
        return types

    def summary(self) -> dict[str, object]:
        """Compact, log-friendly description of what would be dropped."""
        return {
            "seqs": {ch: sorted(s, key=str) for ch, s in self.seqs.items()},
            "per_day": sorted(self.per_day),
            "night_report_keys": sorted(self.night_report_keys),
            "metadata": self.metadata,
        }


def _stale_entries(idx: DateIndex, wanted: _IndexSlice) -> StaleEntries:
    """What in ``idx`` is absent from ``wanted``. Pure — mutates nothing."""
    seqs: dict[str, set[SeqNum]] = {}
    for channel, indexed in idx.channels.items():
        stale = indexed - wanted.channels.get(channel, set())
        if stale:
            seqs[channel] = stale
    return StaleEntries(
        seqs=seqs,
        per_day={ch for ch in idx.per_day if ch not in wanted.per_day},
        night_report_keys=idx.night_report_keys - wanted.night_report_keys,
        metadata=idx.has_metadata and not wanted.has_metadata,
    )


def _apply_stale(idx: DateIndex, stale: StaleEntries) -> None:
    """Remove the entries ``_stale_entries`` identified (awaits nothing)."""
    for channel, gone in stale.seqs.items():
        idx.channels[channel] -= gone
        ext = idx.extensions.get(channel)
        if ext is not None:
            for seq in gone:
                ext.exceptions.pop(seq, None)
        if not idx.channels[channel]:
            del idx.channels[channel]
            idx.extensions.pop(channel, None)
    for channel in stale.per_day:
        del idx.per_day[channel]
    idx.night_report_keys -= stale.night_report_keys
    for key in stale.night_report_keys:
        idx.night_report_etags.pop(key, None)
    if stale.metadata:
        idx.has_metadata = False
        idx.metadata_etag = None
