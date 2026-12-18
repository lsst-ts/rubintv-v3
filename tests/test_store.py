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

"""EventStore: insert, reconciliation-based removal, and change publishing."""

from __future__ import annotations

import asyncio

import pytest
from lsst.ts.rubintv.data import store as store_module
from lsst.ts.rubintv.data.bus import EventBus
from lsst.ts.rubintv.data.events import ObjectEvent, ObjectKind, StoreChange
from lsst.ts.rubintv.data.index import DateIndex, ExtInfo, PerDayRef
from lsst.ts.rubintv.data.store import (
    EventStore,
    ScanScope,
    _IndexSlice,
    _stale_entries,
)


def created(key: str, etag: str = "e1", location: str = "local") -> ObjectEvent:
    return ObjectEvent(ObjectKind.CREATED, location, key, etag=etag)


async def test_insert_builds_structured_index() -> None:
    store = EventStore()
    await store.apply(
        [
            created("lsstcam/2026-04-10/witness_detector/000001/a.png"),
            created("lsstcam/2026-04-10/witness_detector/000002/b.png"),
        ]
    )
    idx = store.date_index("local", "lsstcam", "2026-04-10")
    assert idx is not None
    assert idx.channels["witness_detector"] == {1, 2}
    assert store.calendar("local", "lsstcam") == ["2026-04-10"]


async def test_latest_date_returns_newest_day_or_none() -> None:
    store = EventStore()
    # No data yet.
    assert store.latest_date("local", "lsstcam") is None
    await store.apply(
        [
            created("lsstcam/2026-04-09/witness_detector/000001/a.png"),
            created("lsstcam/2026-04-10/witness_detector/000002/b.png"),
        ]
    )
    assert store.latest_date("local", "lsstcam") == "2026-04-10"


async def test_calendar_counts_and_max_seq() -> None:
    store = EventStore()
    await store.apply(
        [
            created("lsstcam/2026-04-10/witness_detector/000001/a.png"),
            created("lsstcam/2026-04-10/witness_detector/000005/b.png"),
            created("lsstcam/2026-04-10/focal_plane/000005/c.png"),
            # A per-day movie (word-sentinel seq) must not affect max seq.
            created("lsstcam/2026-04-10/movies/final/m.mp4"),
        ]
    )
    # Count = distinct seqs across channels {1, 5} = 2; max integer seq = 5.
    assert store.calendar_counts("local", "lsstcam") == {"2026-04-10": 2}
    assert store.calendar_max_seq("local", "lsstcam") == {"2026-04-10": 5}


async def test_image_count_totals_frames_and_per_day_artifacts() -> None:
    store = EventStore()
    assert store.image_count("local", "lsstcam") == 0
    await store.apply(
        [
            created("lsstcam/2026-04-09/witness_detector/000001/a.png"),
            created("lsstcam/2026-04-10/witness_detector/000001/b.png"),
            created("lsstcam/2026-04-10/witness_detector/000002/c.png"),
            # Same seq on another channel is another image.
            created("lsstcam/2026-04-10/focal_plane/000002/d.png"),
            # A re-listed (or renamed) frame fills the same slot: not counted.
            created("lsstcam/2026-04-10/focal_plane/000002/d2.png"),
            created("lsstcam/2026-04-10/movies/final/m.mp4"),
            # Metadata and night reports aren't images.
            created("lsstcam/2026-04-10/metadata.json"),
            created("lsstcam/2026-04-10/night_report/group/plot.png"),
        ]
    )
    assert store.image_count("local", "lsstcam") == 5
    assert store.image_count("local", "nope") == 0


async def test_calendar_channel_latest_picks_newest_date_per_channel() -> None:
    store = EventStore()
    await store.apply(
        [
            # witness_detector last has data on 04-08; focal_plane on 04-10.
            created("lsstcam/2026-04-08/witness_detector/000001/a.png"),
            created("lsstcam/2026-04-10/witness_detector/000002/b.png"),
            created("lsstcam/2026-04-08/witness_detector/000009/x.png"),
            created("lsstcam/2026-04-10/focal_plane/000005/c.png"),
            # A per-day artifact counts as data even with no per-seq channel.
            created("lsstcam/2026-04-09/movies/final/m.mp4"),
        ]
    )
    assert store.calendar_channel_latest("local", "lsstcam") == {
        "witness_detector": "2026-04-10",
        "focal_plane": "2026-04-10",
        "movies": "2026-04-09",
    }


async def test_calendar_per_day_dates_lists_each_channels_nights() -> None:
    store = EventStore()
    await store.apply(
        [
            created("auxtel/2026-04-08/movies/final/a.mp4"),
            created("auxtel/2026-04-10/movies/final/b.mp4"),
            # A night with exposures but no movie isn't one of its nights.
            created("auxtel/2026-04-09/monitor/000001/c.png"),
            created("auxtel/2026-04-09/stills/final/d.jpg"),
        ]
    )
    # Newest first, per channel; per-seq channels aren't listed.
    assert store.calendar_per_day_dates("local", "auxtel") == {
        "movies": ["2026-04-10", "2026-04-08"],
        "stills": ["2026-04-09"],
    }
    assert store.calendar_per_day_dates("local", "nope") == {}


async def test_calendar_channel_latest_empty_for_unknown_camera() -> None:
    store = EventStore()
    assert store.calendar_channel_latest("local", "nope") == {}


async def test_calendar_max_seq_omits_days_without_numeric_seqs() -> None:
    store = EventStore()
    # A day with only a per-day artifact has no numeric channel seqs.
    await store.apply([created("auxtel/2026-04-10/movies/final/m.mp4")])
    assert store.calendar_max_seq("local", "auxtel") == {}
    # ...but it still has data and counts 0.
    assert store.calendar_counts("local", "auxtel") == {"2026-04-10": 0}


async def test_extension_default_and_exception() -> None:
    store = EventStore()
    await store.apply(
        [
            created("lsstcam/2026-04-10/c/000001/a.png"),
            created("lsstcam/2026-04-10/c/000002/b.jpg"),
        ]
    )
    ext = store.date_index("local", "lsstcam", "2026-04-10").extensions["c"]  # type: ignore[union-attr]
    assert ext.default == "png"
    assert ext.for_seq(2) == "jpg"


async def test_per_day_artifact_indexed_separately() -> None:
    store = EventStore()
    await store.apply([created("auxtel/2026-04-10/movies/final/m.mp4")])
    idx = store.date_index("local", "auxtel", "2026-04-10")
    assert idx is not None
    # Presence is recorded as seq + extension, not the object key: the proxy
    # resolves the filename by listing the prefix at request time.
    assert idx.per_day["movies"] == PerDayRef(seq="final", ext="mp4")
    assert "movies" not in idx.channels


async def test_per_day_and_per_seq_extensions_do_not_collide() -> None:
    # A channel can hold both per-seq stills and a per-day movie of them.
    # Their extensions are tracked separately, so neither overwrites the other.
    store = EventStore()
    await store.apply(
        [
            created("auxtel/2026-04-10/movies/000001/a.png"),
            created("auxtel/2026-04-10/movies/final/m.mp4"),
        ]
    )
    idx = store.date_index("local", "auxtel", "2026-04-10")
    assert idx is not None
    assert idx.extensions["movies"].default == "png"
    assert idx.per_day["movies"].ext == "mp4"


async def test_reconcile_drops_a_vanished_seq() -> None:
    store = EventStore()
    await store.apply(
        [
            created("lsstcam/2026-04-10/c/000001/a.png"),
            created("lsstcam/2026-04-10/c/000002/b.png"),
        ]
    )
    # A later listing of that date no longer contains seq 2.
    await store.reconcile(
        ("local", "lsstcam"),
        {"lsstcam/2026-04-10/c/000001/a.png"},
        ScanScope(dates=frozenset({"2026-04-10"})),
    )
    idx = store.date_index("local", "lsstcam", "2026-04-10")
    assert idx is not None
    assert idx.channels["c"] == {1}


async def test_reconcile_prunes_empty_date_from_calendar() -> None:
    store = EventStore()
    await store.apply([created("lsstcam/2026-04-10/c/000001/a.png")])
    assert store.calendar("local", "lsstcam") == ["2026-04-10"]
    outcome = await store.reconcile(
        ("local", "lsstcam"), set(), ScanScope(dates=frozenset({"2026-04-10"}))
    )
    assert outcome.dropped == {"2026-04-10"}
    assert store.calendar("local", "lsstcam") == []
    assert store.date_index("local", "lsstcam", "2026-04-10") is None


async def test_reconcile_ignores_dates_outside_its_scope() -> None:
    # A single-date listing is authoritative only for that date; it must not
    # prune dates it never examined.
    store = EventStore()
    await store.apply(
        [
            created("lsstcam/2026-04-10/c/000001/a.png"),
            created("lsstcam/2026-04-11/c/000002/b.png"),
        ]
    )
    await store.reconcile(
        ("local", "lsstcam"), set(), ScanScope(dates=frozenset({"2026-04-10"}))
    )
    assert store.calendar("local", "lsstcam") == ["2026-04-11"]


async def test_reconcile_survives_a_rename() -> None:
    # A rename is put-new + delete-old. Both keys name the same (channel, seq)
    # slot, so reconciling against a listing that holds only the new filename
    # must leave the slot intact — this is the data-loss hazard that per-key
    # REMOVED handling previously needed backing-file tracking to avoid.
    store = EventStore()
    await store.apply([created("lsstcam/2026-04-10/c/000001/old.png")])
    await store.reconcile(
        ("local", "lsstcam"),
        {"lsstcam/2026-04-10/c/000001/new.png"},
        ScanScope(dates=frozenset({"2026-04-10"})),
    )
    idx = store.date_index("local", "lsstcam", "2026-04-10")
    assert idx is not None
    assert idx.channels["c"] == {1}


async def test_night_report_presence() -> None:
    store = EventStore()
    await store.apply([created("lsstcam/2026-04-10/night_report/summary_md.json")])
    assert store.has_night_report("local", "lsstcam", "2026-04-10")


async def test_apply_returns_touched_slices() -> None:
    store = EventStore()
    touched = await store.apply(
        [
            created("lsstcam/2026-04-10/c/000001/a.png"),
            created("lsstcam/2026-04-11/c/000002/b.png"),
            created("auxtel/2026-04-10/movies/final/m.mp4"),
        ]
    )
    # One (loc, cam, date) per distinct date/camera, so a caller can persist
    # exactly the changed slices.
    assert touched == {
        ("local", "lsstcam", "2026-04-10"),
        ("local", "lsstcam", "2026-04-11"),
        ("local", "auxtel", "2026-04-10"),
    }


async def test_reconcile_drops_unobserved_dates_on_a_full_sweep() -> None:
    store = EventStore()
    await store.apply(
        [
            created("auxtel/1970-01-01/monitor/000001/a.png"),  # stale
            created("auxtel/2026-04-10/monitor/000001/b.png"),  # real
        ]
    )
    # A full {camera}/ sweep is authoritative for every date (unbounded
    # scope); it observed only the real one, so the epoch slice is stale.
    outcome = await store.reconcile(
        ("local", "auxtel"),
        {"auxtel/2026-04-10/monitor/000001/b.png"},
        ScanScope(),
    )
    assert outcome.dropped == {"1970-01-01"}
    assert store.calendar("local", "auxtel") == ["2026-04-10"]
    assert store.date_index("local", "auxtel", "1970-01-01") is None


async def test_reconcile_publishes_calendar_change_per_dropped_date() -> None:
    bus = EventBus()
    store = EventStore(bus)
    received: list[StoreChange] = []
    async with bus.subscribe() as stream:
        await store.apply([created("auxtel/1970-01-01/monitor/000001/a.png")])
        await store.reconcile(("local", "auxtel"), set(), ScanScope())
        # Drain the apply's channelData, then the reconcile's calendar change.
        received.append(await stream.__anext__())
        received.append(await stream.__anext__())
    assert StoreChange("calendarUpdate", "local", "auxtel", "1970-01-01") in received


async def test_reconcile_noop_for_unknown_camera() -> None:
    store = EventStore()
    outcome = await store.reconcile(("local", "nope"), set(), ScanScope())
    assert outcome.dropped == set()
    assert outcome.changed == set()


async def test_reconcile_keeps_protected_dates() -> None:
    # A protected date (e.g. today, just added by the current-day loop after
    # the sweep listed the prefix) must survive even when the sweep's listing
    # doesn't include it.
    store = EventStore()
    await store.apply([created("auxtel/1970-01-01/monitor/000001/a.png")])
    await store.apply([created("auxtel/2026-04-10/monitor/000001/b.png")])
    outcome = await store.reconcile(
        ("local", "auxtel"), set(), ScanScope(protect=frozenset({"2026-04-10"}))
    )
    assert outcome.dropped == {"1970-01-01"}
    assert store.calendar("local", "auxtel") == ["2026-04-10"]


@pytest.mark.asyncio
async def test_apply_publishes_coalesced_changes() -> None:
    bus = EventBus()
    store = EventStore(bus)
    received: list[StoreChange] = []

    async with bus.subscribe() as stream:
        await store.apply(
            [
                created("lsstcam/2026-04-10/c/000001/a.png"),
                created("lsstcam/2026-04-10/c/000002/b.png"),
            ]
        )
        # Two events, same (loc, cam, date, type) -> one coalesced change,
        # plus the calendar announcing its new date.
        for _ in range(2):
            received.append(await stream.__anext__())

    types = {c.type for c in received}
    assert types == {"channelData", "calendarUpdate"}
    assert all(c.camera == "lsstcam" and c.date == "2026-04-10" for c in received)


async def test_non_conforming_keys_are_ignored() -> None:
    store = EventStore()
    await store.apply(
        [
            created("garbage.txt"),
            created("lsstcam/not-a-date/c/000001/a.png"),
        ]
    )
    assert store.snapshot() == {}
    assert store.calendar("local", "lsstcam") == []


async def test_apply_yields_during_large_batches() -> None:
    # A busy night's listing is thousands of events. Applied in one go they
    # would hold the loop, and every request in flight, until the last; the
    # loop is given a turn every _YIELD_EVERY events, and everything still
    # lands in the index.
    store = EventStore()
    turns = 0

    async def something_else() -> None:
        nonlocal turns
        while True:
            turns += 1
            await asyncio.sleep(0)

    other = asyncio.create_task(something_else())
    try:
        await store.apply(
            [
                created(f"lsstcam/2026-04-10/c/{n:06d}/a.png")
                for n in range(1, 3 * EventStore._YIELD_EVERY + 2)  # noqa: SLF001
            ]
        )
        assert turns >= 3
    finally:
        other.cancel()
    idx = store.date_index("local", "lsstcam", "2026-04-10")
    assert idx is not None
    assert len(idx.channels["c"]) == 3 * EventStore._YIELD_EVERY + 1  # noqa: SLF001


async def test_reconcile_removes_a_vanished_per_day_artifact() -> None:
    store = EventStore()
    await store.apply([created("auxtel/2026-04-10/movies/final/m.mp4")])
    await store.reconcile(
        ("local", "auxtel"), set(), ScanScope(dates=frozenset({"2026-04-10"}))
    )
    assert store.date_index("local", "auxtel", "2026-04-10") is None
    assert store.calendar("local", "auxtel") == []


async def test_reconcile_removes_a_vanished_night_report() -> None:
    store = EventStore()
    key = "lsstcam/2026-04-10/night_report/summary_md.json"
    await store.apply([created(key)])
    assert store.has_night_report("local", "lsstcam", "2026-04-10")
    await store.reconcile(
        ("local", "lsstcam"), set(), ScanScope(dates=frozenset({"2026-04-10"}))
    )
    assert not store.has_night_report("local", "lsstcam", "2026-04-10")


async def test_reconcile_forgets_a_vanished_night_report_plots_etag() -> None:
    # A plot that goes and comes back is an arrival, whatever its ETag: a
    # remembered one would make an identical re-upload look like no change.
    store = EventStore()
    text = "lsstcam/2026-04-10/night_report/summary_md.json"
    plot = "lsstcam/2026-04-10/night_report/Coverage/airmass.png"
    await store.apply([created(text, etag="t1"), created(plot, etag="p1")])
    await store.reconcile(
        ("local", "lsstcam"), {text}, ScanScope(dates=frozenset({"2026-04-10"}))
    )
    idx = store.date_index("local", "lsstcam", "2026-04-10")
    assert idx is not None
    assert idx.night_report_keys == {text}
    assert idx.night_report_etags == {text: "t1"}
    assert await store.apply([created(plot, etag="p1")]) == {
        ("local", "lsstcam", "2026-04-10")
    }


async def test_reconcile_drops_a_date_whose_metadata_vanished() -> None:
    store = EventStore()
    await store.apply([created("lsstcam/2026-04-10/metadata.json", etag="m1")])
    outcome = await store.reconcile(
        ("local", "lsstcam"), set(), ScanScope(dates=frozenset({"2026-04-10"}))
    )
    assert outcome.dropped == {"2026-04-10"}
    assert store.calendar("local", "lsstcam") == []


async def test_reconcile_keeps_a_metadata_only_date_still_listed() -> None:
    store = EventStore()
    key = "lsstcam/2026-04-10/metadata.json"
    await store.apply([created(key, etag="m1")])
    outcome = await store.reconcile(
        ("local", "lsstcam"), {key}, ScanScope(dates=frozenset({"2026-04-10"}))
    )
    assert outcome.dropped == set() and outcome.changed == set()
    assert store.calendar("local", "lsstcam") == ["2026-04-10"]


async def test_reconcile_clears_vanished_metadata_on_a_date_with_data() -> None:
    # The date survives on its channel data, but a later metadata.json must
    # register as new, so its presence and ETag go.
    store = EventStore()
    image = "lsstcam/2026-04-10/c/000001/a.png"
    await store.apply([created(image), created("lsstcam/2026-04-10/metadata.json")])
    outcome = await store.reconcile(
        ("local", "lsstcam"), {image}, ScanScope(dates=frozenset({"2026-04-10"}))
    )
    assert outcome.changed == {"2026-04-10"}
    idx = store.date_index("local", "lsstcam", "2026-04-10")
    assert idx is not None
    assert not idx.has_metadata and idx.metadata_etag is None


async def test_reconcile_for_unknown_camera_creates_nothing() -> None:
    # Reconciling a camera that was never indexed must not create empty
    # structures or raise.
    store = EventStore()
    await store.reconcile(
        ("local", "lsstcam"), set(), ScanScope(dates=frozenset({"2026-04-10"}))
    )
    assert store.snapshot() == {}


async def test_reconcile_keeps_a_channel_that_still_has_seqs() -> None:
    store = EventStore()
    await store.apply(
        [
            created("lsstcam/2026-04-10/c/000001/a.png"),
            created("lsstcam/2026-04-10/c/000002/b.png"),
        ]
    )
    await store.reconcile(
        ("local", "lsstcam"),
        {"lsstcam/2026-04-10/c/000001/a.png"},
        ScanScope(dates=frozenset({"2026-04-10"})),
    )
    idx = store.date_index("local", "lsstcam", "2026-04-10")
    assert idx is not None
    assert idx.channels["c"] == {1}


async def test_bus_drops_changes_for_slow_subscriber(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A subscriber whose queue is full loses the overflow (logged) instead of
    # stalling the publisher; the queued change still arrives.
    import lsst.ts.rubintv.data.bus as bus_mod

    monkeypatch.setattr(bus_mod, "_QUEUE_MAXSIZE", 1)
    bus = EventBus()
    async with bus.subscribe() as stream:
        assert bus.subscriber_count == 1
        bus.publish(StoreChange("channelData", "lsstcam", "2026-04-10"))
        bus.publish(StoreChange("perDay", "lsstcam", "2026-04-10"))  # dropped
        change = await stream.__anext__()
        assert change.type == "channelData"
        # What comes next is the change published after there was room
        # again, not the one that found the queue full.
        bus.publish(StoreChange("nightReport", "lsstcam", "2026-04-10"))
        change = await stream.__anext__()
        assert change.type == "nightReport"
    assert bus.subscriber_count == 0


async def test_clear_empties_store_and_calendar() -> None:
    store = EventStore()
    await store.apply(
        [
            created("lsstcam/2026-04-10/witness_detector/000001/a.png"),
            created("auxtel/2026-04-09/monitor/000001/m.png"),
        ]
    )
    assert store.calendar("local", "lsstcam") == ["2026-04-10"]

    store.clear()
    assert store.calendar("local", "lsstcam") == []
    assert store.calendar("local", "auxtel") == []
    assert store.date_index("local", "lsstcam", "2026-04-10") is None
    assert store.snapshot() == {}


async def test_rename_within_seq_keeps_the_seq() -> None:
    # A rename is put-new + delete-old under the same seq directory. Because
    # the index records (channel, seq) presence rather than filenames, both
    # keys denote the same slot, so reconciling against a listing holding only
    # the new name leaves the slot intact. This is the data-loss hazard that
    # per-key REMOVED handling needed backing-file tracking to avoid.
    store = EventStore()
    new = "lsstcam/2026-04-10/witness_detector/000001/new.png"
    await store.apply([created("lsstcam/2026-04-10/witness_detector/000001/old.png")])
    await store.apply([created(new)])
    await store.reconcile(
        ("local", "lsstcam"), {new}, ScanScope(dates=frozenset({"2026-04-10"}))
    )
    idx = store.date_index("local", "lsstcam", "2026-04-10")
    assert idx is not None
    assert idx.channels["witness_detector"] == {1}
    # The seq going away entirely does drop it (and the now-empty date).
    await store.reconcile(
        ("local", "lsstcam"), set(), ScanScope(dates=frozenset({"2026-04-10"}))
    )
    assert store.date_index("local", "lsstcam", "2026-04-10") is None


async def test_rename_per_day_artifact_keeps_the_channel() -> None:
    # Same rename scenario for a per-day artifact: the channel entry survives,
    # since presence is keyed by channel rather than by object key.
    store = EventStore()
    new = "auxtel/2026-04-10/movies/final/new.mp4"
    await store.apply([created("auxtel/2026-04-10/movies/final/old.mp4")])
    await store.apply([created(new)])
    await store.reconcile(
        ("local", "auxtel"), {new}, ScanScope(dates=frozenset({"2026-04-10"}))
    )
    idx = store.date_index("local", "auxtel", "2026-04-10")
    assert idx is not None
    assert idx.per_day["movies"] == PerDayRef(seq="final", ext="mp4")
    await store.reconcile(
        ("local", "auxtel"), set(), ScanScope(dates=frozenset({"2026-04-10"}))
    )
    assert store.date_index("local", "auxtel", "2026-04-10") is None


async def test_dry_run_logs_but_keeps_the_index_intact() -> None:
    # Deletion acts on the strength of a listing, so a deployment can run dry
    # first: the difference is computed and logged, but nothing is removed.
    store = EventStore(reconcile_dry_run=True)
    await store.apply(
        [
            created("lsstcam/2026-04-10/c/000001/a.png"),
            created("lsstcam/2026-04-10/c/000002/b.png"),
        ]
    )
    outcome = await store.reconcile(
        ("local", "lsstcam"), set(), ScanScope(dates=frozenset({"2026-04-10"}))
    )
    assert outcome.dropped == set()
    idx = store.date_index("local", "lsstcam", "2026-04-10")
    assert idx is not None
    assert idx.channels["c"] == {1, 2}
    assert store.calendar("local", "lsstcam") == ["2026-04-10"]


async def test_stale_entries_reports_what_would_go() -> None:
    # The pure pass underpinning both the dry run and the real apply.
    idx = DateIndex(
        channels={"c": {1, 2, 3}},
        per_day={"movies": PerDayRef(seq="final", ext="mp4")},
        night_report_keys={"lsstcam/2026-04-10/night_report/s_md.json"},
    )
    wanted = _IndexSlice(channels={"c": {1}}, per_day=set(), night_report_keys=set())
    stale = _stale_entries(idx, wanted)
    assert stale.seqs == {"c": {2, 3}}
    assert stale.per_day == {"movies"}
    assert stale.night_report_keys == {"lsstcam/2026-04-10/night_report/s_md.json"}
    assert stale.total == 4
    # Computing it must not have mutated the index.
    assert idx.channels["c"] == {1, 2, 3}
    assert "movies" in idx.per_day


async def test_stale_entries_empty_when_consistent() -> None:
    idx = DateIndex(channels={"c": {1}})
    wanted = _IndexSlice(channels={"c": {1}}, per_day=set(), night_report_keys=set())
    assert _stale_entries(idx, wanted).is_empty


# -- change gating: an unchanged listing must publish nothing -----------------


async def _collect(bus: EventBus, n: int, stream: object) -> list[StoreChange]:
    out: list[StoreChange] = []
    for _ in range(n):
        out.append(await stream.__anext__())  # type: ignore[attr-defined]
    return out


async def test_reapplying_an_unchanged_listing_publishes_nothing() -> None:
    # The poller re-lists every prefix each cycle; only the first apply of a
    # key is a change. Otherwise every subscribed tab refetches per second.
    bus = EventBus()
    store = EventStore(bus)
    events = [
        created("lsstcam/2026-04-10/c/000001/a.png"),
        created("lsstcam/2026-04-10/movies/final/m.mp4"),
        created("lsstcam/2026-04-10/night_report/s_md.json"),
        created("lsstcam/2026-04-10/metadata.json", etag="m1"),
    ]
    async with bus.subscribe() as stream:
        touched = await store.apply(events)
        assert touched == {("local", "lsstcam", "2026-04-10")}
        first = await _collect(bus, 5, stream)
        assert {c.type for c in first} == {
            "channelData",
            "perDay",
            "nightReport",
            "metadata",
            "calendarUpdate",
        }
        # Same listing again: nothing touched, nothing published.
        assert await store.apply(events) == set()
        assert bus._queues and next(iter(bus._queues)).empty()  # noqa: SLF001


async def test_two_files_in_one_seq_directory_do_not_flip_the_index() -> None:
    # The index holds one extension per slot. Recording both files in turn
    # swapped it on every re-listing, which published a change each second.
    bus = EventBus()
    store = EventStore(bus)
    events = [
        created("lsstcam/2026-04-10/c/000001/a.png"),
        created("lsstcam/2026-04-10/c/000002/f1.png"),
        created("lsstcam/2026-04-10/c/000002/f2.jpg"),
    ]
    async with bus.subscribe() as stream:
        await store.apply(events)
        await _collect(bus, 2, stream)  # channelData + calendarUpdate
        assert await store.apply(events) == set()
        assert next(iter(bus._queues)).empty()  # noqa: SLF001
    # The first listed is the one the proxy resolves for the directory.
    ext = store.date_index("local", "lsstcam", "2026-04-10").extensions["c"]  # type: ignore[union-attr]
    assert ext.for_seq(2) == "png"


async def test_two_per_day_artifacts_on_a_channel_do_not_flip_the_index() -> None:
    # The same for the per-day slot, which is one per channel: two files
    # under one sentinel, or two sentinels.
    bus = EventBus()
    store = EventStore(bus)
    events = [
        created("lsstcam/2026-04-10/movies/final/f1.gif"),
        created("lsstcam/2026-04-10/movies/final/f2.mp4"),
        created("lsstcam/2026-04-10/movies/partial/f3.mp4"),
    ]
    async with bus.subscribe() as stream:
        await store.apply(events)
        await _collect(bus, 2, stream)  # perDay + calendarUpdate
        assert await store.apply(events) == set()
        assert next(iter(bus._queues)).empty()  # noqa: SLF001
    idx = store.date_index("local", "lsstcam", "2026-04-10")
    assert idx is not None
    assert idx.per_day["movies"] == PerDayRef(seq="final", ext="gif")


async def test_the_file_left_in_a_seq_directory_takes_over_its_extension() -> None:
    store = EventStore()
    await store.apply(
        [
            created("lsstcam/2026-04-10/c/000001/a.png"),
            created("lsstcam/2026-04-10/c/000002/f1.png"),
            created("lsstcam/2026-04-10/c/000002/f2.jpg"),
        ]
    )
    # f1.png is deleted; the next listing has only the jpg for seq 2.
    touched = await store.apply(
        [
            created("lsstcam/2026-04-10/c/000001/a.png"),
            created("lsstcam/2026-04-10/c/000002/f2.jpg"),
        ]
    )
    assert touched == {("local", "lsstcam", "2026-04-10")}
    ext = store.date_index("local", "lsstcam", "2026-04-10").extensions["c"]  # type: ignore[union-attr]
    assert ext.for_seq(2) == "jpg"


async def test_a_removed_file_does_not_claim_its_slot_from_a_created_one() -> None:
    # Only a CREATED is ever recorded, so only a CREATED may stand for the
    # slot: a REMOVED listed ahead of the file that replaced it must not
    # shadow it.
    store = EventStore()
    await store.apply(
        [
            ObjectEvent(
                ObjectKind.REMOVED, "local", "lsstcam/2026-04-10/c/000001/a.png"
            ),
            created("lsstcam/2026-04-10/c/000001/b.jpg"),
        ]
    )
    idx = store.date_index("local", "lsstcam", "2026-04-10")
    assert idx is not None
    assert idx.channels["c"] == {1}


async def test_metadata_publishes_only_when_its_etag_changes() -> None:
    bus = EventBus()
    store = EventStore(bus)
    await store.apply([created("lsstcam/2026-04-10/c/000001/a.png")])
    async with bus.subscribe() as stream:
        await store.apply(
            [
                created("lsstcam/2026-04-11/metadata.json", etag="m1"),
                created("lsstcam/2026-04-11/c/000001/a.png"),
            ]
        )
        types = {c.type for c in await _collect(bus, 3, stream)}
        assert types == {"channelData", "metadata", "calendarUpdate"}
        # Re-listed with the same ETag: silent.
        await store.apply([created("lsstcam/2026-04-11/metadata.json", etag="m1")])
        assert next(iter(bus._queues)).empty()  # noqa: SLF001
        # The producer rewrote the file: the key is unchanged, the ETag isn't.
        touched = await store.apply(
            [created("lsstcam/2026-04-11/metadata.json", etag="m2")]
        )
        assert touched == {("local", "lsstcam", "2026-04-11")}
        (change,) = await _collect(bus, 1, stream)
        assert change.type == "metadata"
        idx = store.date_index("local", "lsstcam", "2026-04-11")
        assert idx is not None and idx.metadata_etag == "m2"


async def test_night_report_publishes_when_an_objects_etag_changes() -> None:
    # The producer rebuilds the report after every exposure and uploads its
    # text and plots under the same keys. An open Nightly Summary refetches
    # only on ``nightReport``, so each rewrite has to publish one.
    bus = EventBus()
    store = EventStore(bus)
    text = "auxtel/2026-04-10/night_report/auxtel_night_report_2026-04-10_md.json"
    plot = "auxtel/2026-04-10/night_report/Coverage/airmass.png"
    async with bus.subscribe() as stream:
        await store.apply([created(text, etag="t1"), created(plot, etag="p1")])
        types = {c.type for c in await _collect(bus, 3, stream)}
        assert types == {"nightReport", "channelData", "calendarUpdate"}
        # Re-listed with the same ETags: silent.
        assert (
            await store.apply([created(text, etag="t1"), created(plot, etag="p1")])
            == set()
        )
        assert next(iter(bus._queues)).empty()  # noqa: SLF001
        # Text and plot rewritten in one cycle: one change between them.
        touched = await store.apply(
            [created(text, etag="t2"), created(plot, etag="p2")]
        )
        assert touched == {("local", "auxtel", "2026-04-10")}
        (change,) = await _collect(bus, 1, stream)
        assert change == StoreChange("nightReport", "local", "auxtel", "2026-04-10")
        assert next(iter(bus._queues)).empty()  # noqa: SLF001
        # A plot alone.
        await store.apply([created(text, etag="t2"), created(plot, etag="p3")])
        (change,) = await _collect(bus, 1, stream)
        assert change.type == "nightReport"
    idx = store.date_index("local", "auxtel", "2026-04-10")
    assert idx is not None
    assert idx.night_report_etags == {text: "t2", plot: "p3"}


async def test_a_dates_first_night_report_object_is_a_data_change_too() -> None:
    # Pages on the camera topic offer the Nightly Summary tab from the date
    # payload's ``has_night_report`` and don't hear ``nightReport``, so a
    # report's arrival has to reach them as a change to the date's data.
    bus = EventBus()
    store = EventStore(bus)
    text = "auxtel/2026-04-10/night_report/auxtel_night_report_2026-04-10_md.json"
    plot = "auxtel/2026-04-10/night_report/Coverage/airmass.png"
    async with bus.subscribe() as stream:
        await store.apply([created("auxtel/2026-04-10/monitor/000001/a.png")])
        await _collect(bus, 2, stream)  # the frame, and its date
        await store.apply([created(text, etag="t1")])
        assert set(await _collect(bus, 2, stream)) == {
            StoreChange("nightReport", "local", "auxtel", "2026-04-10"),
            StoreChange("channelData", "local", "auxtel", "2026-04-10"),
        }
        # The rest of the report, and a rewrite: the payload says nothing new.
        await store.apply([created(text, etag="t2"), created(plot, etag="p1")])
        (change,) = await _collect(bus, 1, stream)
        assert change.type == "nightReport"
        assert next(iter(bus._queues)).empty()  # noqa: SLF001


async def test_night_report_without_an_etag_publishes_only_its_arrival() -> None:
    # As for metadata: no ETag, no way to tell a rewrite from a re-listing.
    store = EventStore()
    key = "auxtel/2026-04-10/night_report/Coverage/airmass.png"
    event = ObjectEvent(ObjectKind.CREATED, "local", key)
    assert await store.apply([event]) == {("local", "auxtel", "2026-04-10")}
    assert await store.apply([event]) == set()
    idx = store.date_index("local", "auxtel", "2026-04-10")
    assert idx is not None and idx.night_report_etags == {}


async def test_night_report_from_a_slice_without_etags_is_announced_once() -> None:
    # A warm start from a slice written before the ETags were kept knows the
    # keys but not their versions. The first listing fills them in and counts
    # as a change (so the slice is written back with them); the next is quiet.
    store = EventStore()
    key = "auxtel/2026-04-10/night_report/Coverage/airmass.png"
    store.load_snapshot(
        {("local", "auxtel"): {"2026-04-10": DateIndex(night_report_keys={key})}}
    )
    assert await store.apply([created(key, etag="p1")]) == {
        ("local", "auxtel", "2026-04-10")
    }
    assert await store.apply([created(key, etag="p1")]) == set()


async def test_metadata_alone_makes_a_date() -> None:
    # The producer writes metadata.json before any channel image (daytime
    # calibrations, the start of a night). The table builds its rows from
    # metadata, so the date must reach the calendar on the strength of it.
    bus = EventBus()
    store = EventStore(bus)
    async with bus.subscribe() as stream:
        touched = await store.apply(
            [created("lsstcam/2026-04-10/metadata.json", etag="m1")]
        )
        types = {c.type for c in await _collect(bus, 2, stream)}
    assert types == {"metadata", "calendarUpdate"}
    assert touched == {("local", "lsstcam", "2026-04-10")}
    idx = store.date_index("local", "lsstcam", "2026-04-10")
    assert idx is not None and idx.has_metadata and not idx.is_empty
    assert store.calendar("local", "lsstcam") == ["2026-04-10"]


async def test_metadata_without_an_etag_publishes_only_its_arrival() -> None:
    # A source that reports no ETag can't tell a rewrite from a re-listing,
    # so only the file's first appearance is a change.
    store = EventStore()
    await store.apply([created("lsstcam/2026-04-10/c/000001/a.png")])
    event = ObjectEvent(ObjectKind.CREATED, "local", "lsstcam/2026-04-10/metadata.json")
    assert await store.apply([event]) == {("local", "lsstcam", "2026-04-10")}
    assert await store.apply([event]) == set()


async def test_reconcile_reports_surviving_changed_dates() -> None:
    # A date that lost a slot but still exists is `changed`, not `dropped`,
    # so the engine rewrites its cache slice instead of evicting it.
    store = EventStore()
    await store.apply(
        [
            created("lsstcam/2026-04-10/c/000001/a.png"),
            created("lsstcam/2026-04-10/c/000002/b.png"),
        ]
    )
    outcome = await store.reconcile(
        ("local", "lsstcam"),
        {"lsstcam/2026-04-10/c/000001/a.png"},
        ScanScope(dates=frozenset({"2026-04-10"})),
    )
    assert outcome.dropped == set()
    assert outcome.changed == {"2026-04-10"}
    # Consistent listing: neither.
    again = await store.reconcile(
        ("local", "lsstcam"),
        {"lsstcam/2026-04-10/c/000001/a.png"},
        ScanScope(dates=frozenset({"2026-04-10"})),
    )
    assert again.dropped == set() and again.changed == set()


def _drain(bus: EventBus) -> set[StoreChange]:
    """Everything published and not yet read by the bus's one subscriber."""
    (queue,) = bus._queues  # noqa: SLF001
    return {queue.get_nowait() for _ in range(queue.qsize())}


_FRAME = "auxtel/2026-04-10/monitor/000001/a.png"
_FRAME_2 = "auxtel/2026-04-10/monitor/000002/a.png"
_MOVIE = "auxtel/2026-04-10/movies/final/m.mp4"
_REPORT = "auxtel/2026-04-10/night_report/auxtel_night_report_2026-04-10_md.json"
_PLOT = "auxtel/2026-04-10/night_report/Coverage/airmass.png"
_METADATA = "auxtel/2026-04-10/metadata.json"


@pytest.mark.parametrize(
    ("gone", "expected"),
    [
        ({_FRAME_2}, {"channelData"}),
        ({_MOVIE}, {"channelData", "perDay"}),
        ({_PLOT}, {"channelData", "nightReport"}),
        ({_REPORT, _PLOT}, {"channelData", "nightReport"}),
        ({_METADATA}, {"channelData", "metadata"}),
        (
            {_FRAME_2, _MOVIE, _PLOT, _METADATA},
            {"channelData", "perDay", "nightReport", "metadata"},
        ),
    ],
    ids=["frame", "movie", "plot", "report", "metadata", "one-of-each"],
)
async def test_reconcile_publishes_the_change_of_each_kind_a_surviving_date_lost(
    gone: set[str], expected: set[str]
) -> None:
    # Whatever went, the date's pages were told ``channelData`` and nothing
    # else. An open Nightly Summary hears only ``nightReport``, so it kept a
    # removed plot; the per-day date lists are refetched only on ``perDay``,
    # so a removed movie's night stayed; and the table's rows only on
    # ``metadata``.
    bus = EventBus()
    store = EventStore(bus)
    keys = {_FRAME, _FRAME_2, _MOVIE, _REPORT, _PLOT, _METADATA}
    async with bus.subscribe():
        await store.apply([created(key) for key in sorted(keys)])
        _drain(bus)
        outcome = await store.reconcile(
            ("local", "auxtel"), keys - gone, ScanScope(dates=frozenset({"2026-04-10"}))
        )
        published = _drain(bus)
    assert outcome.changed == {"2026-04-10"}
    assert published == {
        StoreChange(kind, "local", "auxtel", "2026-04-10")  # type: ignore[arg-type]
        for kind in expected
    }


async def test_reconcile_publishes_the_kinds_a_dropped_date_held() -> None:
    # A date that goes whole is a calendar change, which the camera's pages
    # hear. A Nightly Summary open on it hears only ``nightReport``.
    bus = EventBus()
    store = EventStore(bus)
    async with bus.subscribe():
        await store.apply([created(_FRAME), created(_REPORT)])
        _drain(bus)
        outcome = await store.reconcile(
            ("local", "auxtel"), set(), ScanScope(dates=frozenset({"2026-04-10"}))
        )
        published = _drain(bus)
    assert outcome.dropped == {"2026-04-10"}
    assert published == {
        StoreChange("calendarUpdate", "local", "auxtel", "2026-04-10"),
        StoreChange("nightReport", "local", "auxtel", "2026-04-10"),
    }


async def test_reconcile_drops_a_date_that_holds_nothing() -> None:
    # No listing leaves one, but a cache slice written empty by an older
    # version loads as one. With nothing in it to find stale, it was passed
    # over, and stayed on the calendar for good.
    bus = EventBus()
    store = EventStore(bus)
    store.load_snapshot(
        {("local", "auxtel"): {"2026-04-09": DateIndex(), "2026-04-10": DateIndex()}}
    )
    async with bus.subscribe():
        outcome = await store.reconcile(
            ("local", "auxtel"), set(), ScanScope(dates=frozenset({"2026-04-10"}))
        )
        published = _drain(bus)
    assert outcome.dropped == {"2026-04-10"} and outcome.changed == set()
    # The date the listing didn't cover is left for its own.
    assert store.calendar("local", "auxtel") == ["2026-04-09"]
    assert published == {StoreChange("calendarUpdate", "local", "auxtel", "2026-04-10")}


async def test_dry_run_keeps_a_date_that_holds_nothing() -> None:
    store = EventStore(reconcile_dry_run=True)
    store.load_snapshot({("local", "auxtel"): {"2026-04-10": DateIndex()}})
    outcome = await store.reconcile(
        ("local", "auxtel"), set(), ScanScope(dates=frozenset({"2026-04-10"}))
    )
    assert outcome.dropped == set()
    assert store.calendar("local", "auxtel") == ["2026-04-10"]


def test_ext_info_record_reports_changes() -> None:
    ext = ExtInfo()
    assert ext.record(1, "png") is True  # sets the default
    assert ext.record(2, "png") is False  # matches the default
    assert ext.record(3, "jpg") is True  # new exception
    assert ext.record(3, "jpg") is False  # same exception again
    assert ext.record(3, "png") is True  # reverted to the default
    assert ext.for_seq(3) == "png"


async def test_large_apply_does_not_overflow_a_draining_subscriber(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A cold full sweep publishes one change per camera-date in one apply,
    # more than the bus queue holds. apply yields while publishing so the
    # pump can drain between bursts; nothing is dropped.
    import lsst.ts.rubintv.data.bus as bus_mod

    monkeypatch.setattr(bus_mod, "_QUEUE_MAXSIZE", 150)
    bus = EventBus()
    store = EventStore(bus)
    received: list[StoreChange] = []

    async def drain(stream: object) -> None:
        async for change in stream:  # type: ignore[attr-defined]
            received.append(change)

    events = [
        created(f"lsstcam/2026-{m:02d}-{d:02d}/c/000001/a.png")
        for m in range(1, 13)
        for d in range(1, 29)
    ]
    async with bus.subscribe() as stream:
        task = asyncio.create_task(drain(stream))
        await store.apply(events)
        await asyncio.sleep(0)
        task.cancel()
    # Every date is new: one channelData plus one calendarUpdate each.
    assert len(events) == 336
    assert len(received) == 2 * len(events)


async def test_new_date_publishes_calendar_update_once() -> None:
    # Clients refresh the calendar only on calendarUpdate (not on every
    # channelData), so a date's first key must announce it — and only once.
    bus = EventBus()
    store = EventStore(bus)
    async with bus.subscribe() as stream:
        await store.apply([created("lsstcam/2026-04-10/c/000001/a.png")])
        first = {c.type for c in await _collect(bus, 2, stream)}
        assert first == {"channelData", "calendarUpdate"}
        await store.apply([created("lsstcam/2026-04-10/c/000002/b.png")])
        (second,) = await _collect(bus, 1, stream)
        assert second.type == "channelData"
        assert next(iter(bus._queues)).empty()  # noqa: SLF001


async def test_an_etag_is_the_same_with_or_without_its_quotes() -> None:
    # A listing gives an ETag in quotes and a bucket notification gives it
    # bare. Told apart, every turn from one source to the other would pass
    # for a rewrite and have each open page fetch the file again.
    store = EventStore()
    metadata = "lsstcam/2026-04-10/metadata.json"
    report = "lsstcam/2026-04-10/night_report/summary_md.json"
    await store.apply([created(metadata, etag='"m1"'), created(report, etag='"r1"')])
    assert await store.apply([created(metadata, etag="m1")]) == set()
    assert await store.apply([created(report, etag="r1")]) == set()
    assert await store.apply([created(metadata, etag='"m1"')]) == set()
    slice_ = {("local", "lsstcam", "2026-04-10")}
    assert await store.apply([created(metadata, etag="m2")]) == slice_
    assert await store.apply([created(report, etag="r2")]) == slice_
    idx = store.date_index("local", "lsstcam", "2026-04-10")
    assert idx is not None
    assert idx.metadata_etag == "m2" and idx.night_report_etags == {report: "r2"}


async def test_removed_events_are_left_to_reconciliation() -> None:
    # Within one diff a rename emits CREATED(new) then REMOVED(old) for the
    # same slot, so a REMOVED can't be applied on its own: apply ignores it
    # and reconciliation against the next listing does the deleting.
    store = EventStore()
    key = "lsstcam/2026-04-10/c/000001/a.png"
    await store.apply([created(key)])
    removed = ObjectEvent(ObjectKind.REMOVED, "local", key)
    assert await store.apply([removed]) == set()
    assert await store.apply([]) == set()
    idx = store.date_index("local", "lsstcam", "2026-04-10")
    assert idx is not None
    assert idx.channels["c"] == {1}


async def test_latest_channel_image_falls_back_to_an_older_night() -> None:
    # The camera card's thumbnail is the newest still frame of the primary
    # channel: a newer night with only other channels so far doesn't count.
    store = EventStore()
    await store.apply(
        [
            created("lsstcam/2026-04-09/witness_detector/000003/a.jpg"),
            created("lsstcam/2026-04-10/focal_plane/000004/b.png"),
        ]
    )
    assert store.latest_channel_image("local", "lsstcam", "witness_detector") == (
        "2026-04-09",
        3,
        "jpg",
    )


async def test_reconcile_a_cached_slice_without_extension_info() -> None:
    # A warm-start slice can hold a channel's seqs with no extension entry
    # (the cache stores each field separately); reconciling it must still
    # drop the vanished seq.
    store = EventStore()
    store.load_snapshot(
        {("local", "lsstcam"): {"2026-04-10": DateIndex(channels={"c": {1, 2}})}}
    )
    await store.reconcile(
        ("local", "lsstcam"),
        {"lsstcam/2026-04-10/c/000001/a.png"},
        ScanScope(dates=frozenset({"2026-04-10"})),
    )
    idx = store.date_index("local", "lsstcam", "2026-04-10")
    assert idx is not None
    assert idx.channels == {"c": {1}}


async def test_an_apply_that_changes_nothing_logs_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The current-day poll applies every prefix's whole listing each second,
    # nearly always to no effect; a debug line for each was most of the log.
    logged: list[tuple[str, int, int]] = []

    class Recorder:
        def __getattr__(self, level: str) -> object:
            return lambda event, **f: logged.append((event, f["events"], f["changes"]))

    monkeypatch.setattr(store_module, "log", Recorder())
    store = EventStore()
    events = [created("lsstcam/2026-04-10/c/000001/a.png")]
    await store.apply(events)
    await store.apply(events)
    # The first apply adds the slot and the date: channelData, calendarUpdate.
    assert logged == [("store.apply", 1, 2)]
