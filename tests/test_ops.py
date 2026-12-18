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

"""Phase 7: SPA serving + catch-all, status endpoint, correlation header."""

from __future__ import annotations

import gzip
import json
import os
import re
import shutil
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import boto3
import pytest
import structlog
import yaml
from fastapi.testclient import TestClient
from lsst.ts.rubintv import app as app_mod
from lsst.ts.rubintv import middleware
from lsst.ts.rubintv.api import health
from lsst.ts.rubintv.app import _resolve_models_path, create_app
from lsst.ts.rubintv.config.settings import Settings
from lsst.ts.rubintv.data import cache as cache_mod
from lsst.ts.rubintv.data.cache import (
    CACHE_VERSION,
    CacheInspector,
    DirReport,
    DiskCache,
    encode_slice,
)
from lsst.ts.rubintv.data.dayobs import get_current_day_obs
from lsst.ts.rubintv.data.index import DateIndex
from lsst.ts.rubintv.middleware import (
    CompressionMiddleware,
    CorrelationMiddleware,
    ResponseAborted,
    response_bytes,
)
from lsst.ts.rubintv.spa import render_index
from moto import mock_aws
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Message

from tests.conftest import (
    CONFIG_PATH,
    TEST_BUCKET,
    TEST_PREFIX,
    PrefixedTestClient,
    wait_until,
)


@contextmanager
def run_app(
    objects: Mapping[str, bytes] | None = None, **overrides: object
) -> Iterator[PrefixedTestClient]:
    # cache_dir=None: the setting defaults to the real /scratch PVC mount,
    # which tests must never read or write (hermeticity). ``objects`` seeds
    # the bucket before the app starts, so the first scans see them.
    settings = Settings(
        models_path=CONFIG_PATH,
        poll_interval_seconds=0.05,
        **{"site": "test", "cache_dir": None, **overrides},  # type: ignore[arg-type]
    )
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket=TEST_BUCKET)
        for key, body in (objects or {}).items():
            s3.put_object(Bucket=TEST_BUCKET, Key=key, Body=body)
        with PrefixedTestClient(create_app(settings)) as client:
            yield client


def historical_idle(client: TestClient) -> bool:
    """Whether the first full sweep (and its metadata preload) is done."""
    body = client.get("/api/health/status").json()
    return body["historical_loading"] is False


def test_root_redirects_into_the_prefix() -> None:
    # The deployment chart's readiness probe GETs bare "/", which sits
    # outside the path prefix; it must answer 2xx/3xx, not 404. The absolute
    # URL bypasses PrefixedTestClient's prefixing.
    with run_app() as client:
        resp = client.get("http://testserver/", follow_redirects=False)
        assert resp.status_code == 307
        assert resp.headers["location"] == "/rubintv/"


def test_status_endpoint_reports_loading() -> None:
    with run_app() as client:
        body = client.get("/api/health/status").json()
        # Both are true or false from the start, and settle once the first
        # poll and the first sweep are over.
        assert isinstance(body["ready"], bool)
        assert isinstance(body["historical_loading"], bool)
        assert wait_until(lambda: historical_idle(client))
        body = client.get("/api/health/status").json()
        assert body["ready"] is True
        assert body["historical_loading"] is False
        # S3 connectivity is reported and healthy (fast) on a
        # freshly-polled app.
        assert body["s3_healthy"] is True
        assert body["s3_slow"] is False
        # Last-cycle latency is reported as a number (0.0 if no cycle has run).
        assert isinstance(body["s3_last_cycle_seconds"], (int, float))
        # No cycle has overrun, and the age of the last good one is a number
        # (null if none has finished yet).
        assert body["poll_stalled"] is False
        assert isinstance(body["last_poll_age_seconds"], (int, float, type(None)))
        # The test app has no Redis configured, and says so.
        assert body["redis"] == {
            "configured": False,
            "connected": False,
            "changed_age_seconds": None,
            "read_age_seconds": None,
        }
        # Per-camera readiness is present and well-formed for each camera.
        assert isinstance(body["cameras"], list)
        for cam in body["cameras"]:
            assert {
                "location",
                "camera",
                "recent_ready",
                "full_complete",
                "image_count",
                "location_title",
                "camera_title",
            } <= set(cam)


def test_status_reports_each_locations_own_poll() -> None:
    # Each location is polled on its own; a page on one shows its poll and
    # not the summary of them all at the top of the response.
    with run_app() as client:
        assert wait_until(lambda: historical_idle(client))
        body = client.get("/api/health/status").json()
    (location,) = body["locations"]
    assert location["location"] == "test"
    assert location["location_title"] == "TEST"
    assert location["s3_healthy"] is True
    assert location["s3_slow"] is False
    assert location["poll_stalled"] is False
    assert location["historical_loading"] is False
    assert isinstance(location["s3_last_cycle_seconds"], (int, float))
    assert isinstance(location["last_poll_age_seconds"], (int, float))


def test_a_location_without_its_aws_profile_costs_only_itself(tmp_path: Path) -> None:
    # A profile missing from the deployment's AWS config used to stop the
    # app at startup, for every location. The app starts, the location
    # without one reports its bucket unreachable and answers 503 for what
    # would be read from it, and the other location is served as usual.
    raw = yaml.safe_load(CONFIG_PATH.read_text())
    test = next(loc for loc in raw["locations"] if loc["name"] == "test")
    raw["locations"].append(
        {
            **test,
            "name": "broken",
            "title": "BROKEN",
            "profile_name": "rubintv-test-no-such-profile",
        }
    )
    raw["bucket_configurations"]["test"] = ["test", "broken"]
    models = tmp_path / "models.yaml"
    models.write_text(yaml.safe_dump(raw))
    settings = Settings(
        models_path=models, site="test", cache_dir=None, poll_interval_seconds=0.05
    )
    day = get_current_day_obs()
    frame = f"lsstcam/{day}/witness_detector/000001/lsstcam_{day}_000001.png"

    def polls(client: TestClient) -> dict[str, bool]:
        body = client.get("/api/health/status").json()
        return {loc["location"]: loc["s3_healthy"] for loc in body["locations"]}

    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket=TEST_BUCKET)
        s3.put_object(Bucket=TEST_BUCKET, Key=frame, Body=b"png")
        with PrefixedTestClient(create_app(settings)) as client:
            assert wait_until(
                lambda: client.get("/api/health/ready").status_code == 200
            )
            assert wait_until(lambda: polls(client) == {"test": True, "broken": False})
            media = f"cameras/lsstcam/channels/witness_detector/{day}/000001/a.png"
            plot = f"cameras/lsstcam/nightly-summary/{day}/plot/Coverage/a.png"
            for path in (media, plot):
                resp = client.get(f"/api/locations/broken/{path}")
                assert resp.status_code == 503, path
                assert resp.json() == {"detail": "S3 is not available for broken"}
            resp = client.get(f"/api/locations/test/{media}")
            assert resp.status_code == 200
            assert resp.content == b"png"
            # The date itself still answers: it is read from the index.
            dates = client.get(f"/api/locations/broken/cameras/lsstcam/dates/{day}")
            assert dates.status_code == 200
            assert dates.json()["channels"] == {}


def test_status_counts_each_cameras_found_images() -> None:
    # The full sweep's finds show up as a per-camera image tally: two frames
    # and a per-day movie for lsstcam; metadata isn't an image.
    objects = {
        "lsstcam/2025-01-01/witness_detector/000001/a.png": b"x",
        "lsstcam/2025-01-01/witness_detector/000002/b.png": b"x",
        "lsstcam/2025-01-01/movies/final/m.mp4": b"x",
        "lsstcam/2025-01-01/metadata.json": b"{}",
    }
    with run_app(objects) as client:
        assert wait_until(lambda: historical_idle(client))
        cameras = client.get("/api/health/status").json()["cameras"]
    counts = {(c["location"], c["camera"]): c["image_count"] for c in cameras}
    assert counts[("test", "lsstcam")] == 3
    assert sum(counts.values()) == 3


def test_status_carries_each_cameras_display_titles() -> None:
    # The Status page labels its cards with the models' titles, not names.
    with run_app() as client:
        cameras = client.get("/api/health/status").json()["cameras"]
    titles = {
        (c["location"], c["camera"]): (c["location_title"], c["camera_title"])
        for c in cameras
    }
    assert titles[("test", "lsstcam")] == ("TEST", "LSSTCam")


def test_status_reports_cold_start_when_cache_disabled() -> None:
    # No cache_dir: caching is off and there's nothing to warm-start from.
    with run_app() as client:
        body = client.get("/api/health/status").json()
        assert body["cache_enabled"] is False
        assert body["warm_start"] is False


def test_status_reports_warm_start_from_cached_snapshot(tmp_path: Path) -> None:
    # A populated cache directory: the layout is {cache_dir}/{version}/{loc}/
    # {cam}/{date}.json, and the store warm-starts from it, flipping
    # warm_start.
    slice_dir = tmp_path / CACHE_VERSION / "test" / "auxtel"
    slice_dir.mkdir(parents=True)
    (slice_dir / "2025-01-01.json").write_text(
        f'{{"version": "{CACHE_VERSION}", "channels": {{"monitor": [1]}}, '
        '"extensions": {}, "per_day": {}, "night_report_keys": []}'
    )
    with run_app(cache_dir=tmp_path) as client:
        body = client.get("/api/health/status").json()
        assert body["cache_enabled"] is True
        assert body["warm_start"] is True


def test_status_reports_cold_start_with_empty_cache_dir(tmp_path: Path) -> None:
    # Caching enabled but nothing cached yet (first run): still a cold start.
    with run_app(cache_dir=tmp_path) as client:
        body = client.get("/api/health/status").json()
        assert body["cache_enabled"] is True
        assert body["warm_start"] is False


def test_cache_disabled_gives_the_reason_that_applies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A pod with no volume has a cache directory configured (the default)
    # that can't be created. Its log used to say none was configured.
    reasons: list[object] = []

    class Recorder:
        def __getattr__(self, level: str) -> object:
            def record(event: str, **fields: object) -> None:
                if event == "cache.disabled":
                    reasons.append(fields["reason"])

            return record

    monkeypatch.setattr(app_mod, "log", Recorder())
    with run_app():
        pass
    in_the_way = tmp_path / "a-file"
    in_the_way.write_text("")
    with run_app(cache_dir=in_the_way / "cache") as client:
        assert client.get("/api/health/status").json()["cache_enabled"] is False
    assert reasons == ["no cache_dir configured", "cache_dir could not be created"]


def test_a_shutdown_step_that_fails_does_not_cost_the_rest_their_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The first step to raise used to end the shutdown there: with Redis
    # gone, say, the polls were never stopped, the cache never written and
    # the threads never released. Each step now runs, and a failure is
    # logged. One coroutine step and one plain one fail here.
    ran: list[str] = []
    logged: list[tuple[str, str, object]] = []

    class Recorder:
        def __getattr__(self, level: str) -> object:
            return lambda event, **f: logged.append((level, event, f.get("step")))

    async def redis_gone(self: object) -> None:
        raise ConnectionError("redis gone")

    def no_threads(self: object) -> None:
        raise RuntimeError("already stopped")

    def noting(name: str, real: Callable[..., Any]) -> Callable[..., Any]:
        def step(self: object) -> Any:
            ran.append(name)
            return real(self)

        return step

    with run_app() as client:
        state = client.app.state.app_state  # type: ignore[attr-defined]
        monkeypatch.setattr(type(state.redis), "stop", redis_gone)
        monkeypatch.setattr(type(state.thumbs), "close", no_threads)
        for name, owner in (
            ("websocket", type(state.ws)),
            ("metadata", type(state.metadata)),
            ("s3", type(state.s3)),
        ):
            method = "stop" if name == "websocket" else "close"
            real = getattr(owner, method)
            monkeypatch.setattr(owner, method, noting(name, real))
        monkeypatch.setattr(app_mod, "log", Recorder())
    assert ran == ["websocket", "metadata", "s3"]
    assert logged == [
        ("info", "shutdown.begin", None),
        ("exception", "shutdown.step.failed", "redis"),
        ("exception", "shutdown.step.failed", "thumbnails"),
        ("info", "shutdown.complete", None),
    ]


def test_cache_usage_is_empty_when_cache_disabled() -> None:
    with run_app() as client:
        body = client.get("/api/health/cache").json()
    assert body == {
        "enabled": False,
        "problems": [],
        "dir": None,
        "entries": [],
        "entries_age_seconds": None,
        "volume_total_bytes": None,
        "volume_free_bytes": None,
    }


def test_cache_usage_lists_each_entry_and_what_uses_it(tmp_path: Path) -> None:
    # The scan index and the guide are in use; an older cache version's
    # slices are not (so they can be reclaimed). In-use entries come first,
    # and an empty stray dir (like a PVC's lost+found) is left out.
    (tmp_path / "guide").mkdir()
    (tmp_path / "guide" / "latiss.json").write_bytes(os.urandom(8192))
    old = tmp_path / "v1" / "test" / "auxtel"
    old.mkdir(parents=True)
    for date in ("2024-01-01", "2024-01-02"):
        (old / f"{date}.json").write_bytes(os.urandom(8192))
    (tmp_path / "lost+found").mkdir()
    with run_app(cache_dir=tmp_path) as client:
        body = client.get("/api/health/cache").json()
    assert body["enabled"] is True
    assert body["dir"] == str(tmp_path)
    entries = [(Path(e["path"]).name, e["use"], e["files"]) for e in body["entries"]]
    assert entries == [
        ("guide", "guide", 1),
        (CACHE_VERSION, "index", 0),
        ("v1", "unused", 2),
    ]
    assert all(e["path"].startswith(str(tmp_path)) for e in body["entries"])
    assert body["entries"][2]["bytes"] >= 2 * 8192
    assert body["entries_age_seconds"] >= 0.0
    assert body["problems"] == []
    assert not any(e["unreadable"] for e in body["entries"])
    assert 0 <= body["volume_free_bytes"] <= body["volume_total_bytes"]


def test_cache_usage_survives_an_unreadable_volume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def disk_usage(path: object) -> None:
        raise PermissionError(path)

    monkeypatch.setattr(shutil, "disk_usage", disk_usage)
    with run_app(cache_dir=tmp_path) as client:
        body = client.get("/api/health/cache").json()
    assert body["enabled"] is True
    assert body["volume_total_bytes"] is None
    assert body["volume_free_bytes"] is None


def _deny_listing(monkeypatch: pytest.MonkeyPatch, denied: Path) -> None:
    # Not a chmod: that stops nothing when the tests run as root.
    real_scandir = os.scandir

    def scandir(path: object) -> object:
        if Path(str(path)) == denied:
            raise PermissionError(13, "Permission denied", str(path))
        return real_scandir(path)  # type: ignore[call-overload]

    monkeypatch.setattr(os, "scandir", scandir)


def test_cache_usage_says_when_the_index_cannot_be_read_or_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Permissions taken away under a running server. It used to read as an
    # empty cache: 0 B, and nothing said.
    index = tmp_path / CACHE_VERSION
    with run_app(cache_dir=tmp_path) as client:
        _deny_listing(monkeypatch, index)
        real_access = os.access
        monkeypatch.setattr(
            os,
            "access",
            lambda path, mode: Path(path) != index and real_access(path, mode),
        )
        body = client.get("/api/health/cache").json()
        monkeypatch.undo()
    assert [p["kind"] for p in body["problems"]] == ["unreadable", "not_writable"]
    # Paths are given from the cache dir, which the page names once.
    assert [p["detail"] for p in body["problems"]] == [
        f"Permission denied: {CACHE_VERSION}",
        f"No write permission on {CACHE_VERSION}",
    ]
    [entry] = [e for e in body["entries"] if e["use"] == "index"]
    assert entry["unreadable"] is True


def test_cache_usage_ignores_a_stray_it_cannot_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A PVC's lost+found is root's: not the app's to read, and no trouble.
    (tmp_path / "lost+found").mkdir()
    with run_app(cache_dir=tmp_path) as client:
        _deny_listing(monkeypatch, tmp_path / "lost+found")
        body = client.get("/api/health/cache").json()
        monkeypatch.undo()
    assert body["problems"] == []
    assert [Path(e["path"]).name for e in body["entries"]] == [CACHE_VERSION]


def test_cache_usage_says_when_the_whole_dir_cannot_be_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with run_app(cache_dir=tmp_path) as client:
        _deny_listing(monkeypatch, tmp_path)
        body = client.get("/api/health/cache").json()
        monkeypatch.undo()
    assert body["problems"] == [{"kind": "unreadable", "detail": "Permission denied"}]
    assert body["entries"] == [] and body["entries_age_seconds"] is None


def test_cache_usage_says_when_the_entries_are_not_sized_yet(tmp_path: Path) -> None:
    # The first sizing is still running (it stats every cached file, and is
    # slow while a sweep writes to the volume). That is no problem with the
    # cache, and the empty entries aren't its contents.
    class Unsized(CacheInspector):
        async def report(
            self, root: Path, wait: float, sizes_max_age: float
        ) -> DirReport:
            return DirReport([], None, None, True, 100, 40)

    with run_app(cache_dir=tmp_path) as client:
        client.app.state.app_state.cache_inspector = Unsized()  # type: ignore[attr-defined]
        body = client.get("/api/health/cache").json()
    assert body["problems"] == []
    assert body["entries"] == [] and body["entries_age_seconds"] is None
    assert (body["volume_total_bytes"], body["volume_free_bytes"]) == (100, 40)


def test_cache_usage_reports_the_last_failed_write(tmp_path: Path) -> None:
    with run_app(cache_dir=tmp_path) as client:
        state = client.app.state.app_state  # type: ignore[attr-defined]
        state.cache_write_error = lambda: "No space left on device"
        body = client.get("/api/health/cache").json()
    assert body["problems"] == [
        {
            "kind": "not_writable",
            "detail": "The last write failed: No space left on device",
        }
    ]


def test_cache_usage_does_not_touch_a_volume_that_has_stopped_taking_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The scans have given up waiting on a write. A check of the volume now
    # would hang behind it, so none is made.
    def inspect(root: Path) -> None:
        raise AssertionError("looked at a hung volume")

    with run_app(cache_dir=tmp_path) as client:
        state = client.app.state.app_state  # type: ignore[attr-defined]
        state.cache_write_stalled_seconds = lambda: 42.4
        monkeypatch.setattr(cache_mod, "_inspect", inspect)
        body = client.get("/api/health/cache").json()
        monkeypatch.undo()
    assert body["problems"] == [
        {
            "kind": "not_responding",
            "detail": "A write has not returned for 42 s",
        }
    ]
    assert body["dir"] == str(tmp_path)
    assert body["entries"] == [] and body["volume_total_bytes"] is None


def test_cache_usage_gives_up_on_a_check_that_does_not_return(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()

    def inspect(root: Path) -> None:
        release.wait()

    with run_app(cache_dir=tmp_path) as client:
        monkeypatch.setattr(cache_mod, "_inspect", inspect)
        monkeypatch.setattr(health, "CACHE_LOOK_WAIT_SECONDS", 0.01)
        try:
            body = client.get("/api/health/cache").json()
        finally:
            release.set()
            monkeypatch.undo()
    [problem] = body["problems"]
    assert problem["kind"] == "not_responding"
    assert problem["detail"].startswith("A read has not returned for ")


def test_models_path_defaults_to_the_packaged_copy(tmp_path: Path) -> None:
    # An installed app finds its models YAML inside the package, from any
    # working directory; RUBINTV_MODELS_PATH still wins when a site sets it.
    assert _resolve_models_path(None).read_text() == CONFIG_PATH.read_text()
    mounted = tmp_path / "site.yaml"
    assert _resolve_models_path(mounted) == mounted


def test_scans_keep_the_cache_in_step_with_the_bucket(tmp_path: Path) -> None:
    # Frames found by the current-day loop are persisted as they land, not
    # only by the full snapshot (every 12h and at shutdown), so a restart
    # mid-night warm-starts with tonight's data. A date whose objects are
    # all deleted loses its slice the same way, so it can't seed the next
    # warm start.
    today = get_current_day_obs()
    key = f"lsstcam/{today}/witness_detector/000001/a.png"
    cached = tmp_path / CACHE_VERSION / "test" / "lsstcam" / f"{today}.json"
    with run_app(cache_dir=tmp_path, recent_window_days=0) as client:
        s3 = boto3.client("s3", region_name="us-east-1")
        assert wait_until(lambda: historical_idle(client))
        assert not cached.exists()
        s3.put_object(Bucket=TEST_BUCKET, Key=key, Body=b"x")
        assert wait_until(cached.exists)
        assert json.loads(cached.read_text())["channels"] == {"witness_detector": [1]}
        s3.delete_object(Bucket=TEST_BUCKET, Key=key)
        assert wait_until(lambda: not cached.exists())


@pytest.mark.parametrize("dry_run", [False, True])
def test_full_sweep_evicts_cached_dates_the_bucket_lost(
    tmp_path: Path, dry_run: bool
) -> None:
    # A slice cached for a date whose objects were deleted while the app was
    # down: the warm start seeds it, the full sweep finds nothing there, and
    # both the store and the cache file drop it, or the next warm start would
    # offer it again. Dry-run reconciliation only reports what it would drop.
    DiskCache(tmp_path).write(
        "test",
        "lsstcam",
        "2025-01-01",
        encode_slice(DateIndex(channels={"witness_detector": {1}})),
    )
    stale = tmp_path / CACHE_VERSION / "test" / "lsstcam" / "2025-01-01.json"
    with run_app(
        cache_dir=tmp_path, recent_window_days=0, reconcile_dry_run=dry_run
    ) as client:
        assert wait_until(lambda: historical_idle(client))
        calendar = client.get("/api/locations/test/cameras/lsstcam/calendar").json()
    if dry_run:
        assert calendar["dates"] == ["2025-01-01"]
        assert stale.exists()
    else:
        assert calendar["dates"] == []
        assert not stale.exists()


@pytest.mark.parametrize("preload_days", [3, 0])
def test_full_sweep_preloads_recent_metadata(preload_days: int) -> None:
    # After a camera's scan its most recent dates' metadata is fetched into
    # memory, so the first table view is a warm hit. Proven by taking the
    # file away afterwards: only a copy fetched during the scan can answer.
    # A preload window of 0 turns it off.
    date = "2026-04-10"
    rows = {"1": {"Exposure time": 30.0}}
    objects = {
        f"lsstcam/{date}/witness_detector/000001/a.png": b"x",
        f"lsstcam/{date}/metadata.json": json.dumps(rows).encode(),
    }
    with run_app(
        objects, recent_window_days=0, metadata_preload_days=preload_days
    ) as client:
        assert wait_until(lambda: historical_idle(client))
        # Compressed too, ready for the first page that opens the date.
        cache = client.app.state.app_state.metadata  # type: ignore[attr-defined]
        assert [key[2] for key in cache._gzipped] == [date] * bool(preload_days)
        boto3.client("s3", region_name="us-east-1").delete_object(
            Bucket=TEST_BUCKET, Key=f"lsstcam/{date}/metadata.json"
        )
        got = client.get(f"/api/locations/test/cameras/lsstcam/metadata/{date}")
    assert got.json() == (rows if preload_days else {})


def test_preload_carries_on_past_a_date_it_cannot_read() -> None:
    # The newest date's file is cut short (caught mid-rewrite, say). The
    # preload must still reach the date after it, proven as above.
    rows = {"1": {"Exposure time": 30.0}}
    objects = {
        "lsstcam/2026-04-11/witness_detector/000001/a.png": b"x",
        "lsstcam/2026-04-11/metadata.json": b'{"1": {"Exposure ti',
        "lsstcam/2026-04-10/witness_detector/000001/a.png": b"x",
        "lsstcam/2026-04-10/metadata.json": json.dumps(rows).encode(),
    }
    with run_app(objects, recent_window_days=0) as client:
        assert wait_until(lambda: historical_idle(client))
        boto3.client("s3", region_name="us-east-1").delete_object(
            Bucket=TEST_BUCKET, Key="lsstcam/2026-04-10/metadata.json"
        )
        base = "/api/locations/test/cameras/lsstcam/metadata"
        assert client.get(f"{base}/2026-04-10").json() == rows
        assert client.get(f"{base}/2026-04-11").status_code == 503


def test_correlation_header_echoed() -> None:
    with run_app() as client:
        resp = client.get("/api/health/live", headers={"X-Request-ID": "abc-123"})
        assert resp.headers["X-Request-ID"] == "abc-123"


def test_correlation_header_generated() -> None:
    with run_app() as client:
        resp = client.get("/api/health/live")
        assert resp.headers.get("X-Request-ID")


def test_spa_page_may_only_be_framed_by_its_own_origin(tmp_path: Path) -> None:
    # Every way the shell is served carries the policy: a page elsewhere
    # can't frame the app (and so can't lay Admin under its own content).
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html><div id=root></div>")

    with run_app(spa_dist=dist) as client:
        for path in ("http://testserver/rubintv", "/", "/summit/lsstcam?headerless"):
            policy = client.get(path).headers["Content-Security-Policy"]
            assert policy == "frame-ancestors 'self'", path


def test_spa_page_lists_the_extra_origins_allowed_to_frame_it(tmp_path: Path) -> None:
    # RUBINTV_FRAME_ANCESTORS adds embedders on other hostnames. An entry
    # that isn't a bare origin is left out, so it can't add a directive.
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html><div id=root></div>")
    listed = "https://love.example, http://display.example:8080 ,'none'; script-src *"

    with run_app(spa_dist=dist, frame_ancestors=listed) as client:
        assert client.get("/").headers["Content-Security-Policy"] == (
            "frame-ancestors 'self' https://love.example http://display.example:8080"
        )


def test_spa_served_with_catch_all(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><div id=root></div>")
    (dist / "assets" / "app.js").write_text("console.log(1)")

    with run_app(spa_dist=dist) as client:
        # The prefix root ({prefix}/) serves index.html.
        assert "id=root" in client.get("/").text
        # A deep link (no matching API route) also serves index.html, so a
        # hard reload of an SPA route works.
        assert "id=root" in client.get("/summit/lsstcam/witness_detector").text
        # Hashed asset is served (under the prefix).
        assert client.get("/assets/app.js").status_code == 200
        # Nothing is served off-prefix: a bare path outside {prefix} is a 404,
        # not the SPA index — the whole app lives under the prefix.
        off_prefix = client.get(
            "http://testserver/summit/lsstcam", follow_redirects=False
        )
        assert off_prefix.status_code == 404


def test_spa_index_needs_no_worker_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Every page load needs the index, and the chart's readiness probe ends
    # at it (bare "/" redirects into the prefix), so it must not wait for one
    # of the shared pool's worker threads (see test_api).
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html><div id=root></div>")

    def no_threads(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("handed to the worker-thread pool")

    with run_app(spa_dist=dist) as client:
        monkeypatch.setattr("fastapi.routing.run_in_threadpool", no_threads)
        probe = client.get("http://testserver/")
        assert probe.status_code == 200
        assert probe.url.path == f"{TEST_PREFIX}/"
        assert "id=root" in probe.text
        # The bare prefix, and a deep link.
        assert "id=root" in client.get(f"http://testserver{TEST_PREFIX}").text
        assert "id=root" in client.get("/summit/lsstcam").text


def test_spa_serves_public_assets_from_dist_root(tmp_path: Path) -> None:
    # Vite copies web/public/* verbatim into dist/ (the icons, licenses/).
    # These must come back as the actual files — the catch-all previously
    # answered them with index.html, which broke every image among them.
    dist = tmp_path / "dist"
    (dist / "images").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><div id=root></div>")
    (dist / "images" / "mark.jpg").write_bytes(b"\xff\xd8jpegbytes")

    with run_app(spa_dist=dist) as client:
        resp = client.get("/images/mark.jpg")
        assert resp.status_code == 200
        assert resp.content == b"\xff\xd8jpegbytes"
        # A path that names no real file still falls back to the SPA index.
        assert "id=root" in client.get("/images/missing.jpg").text


def test_spa_serves_nothing_from_outside_the_build(tmp_path: Path) -> None:
    # Only files inside the build directory go out as files. A path that
    # climbs out of it (".." written with escapes reaches the handler, where
    # a bare "../" is resolved away before routing) or a link inside it that
    # points elsewhere gets the page, as any unknown path does.
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html><div id=root></div>")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("not for serving")
    (tmp_path / "secret.txt").write_text("not for serving")
    (dist / "link.txt").symlink_to(outside / "secret.txt")
    (dist / "linked").symlink_to(outside, target_is_directory=True)

    with run_app(spa_dist=dist) as client:
        for path in (
            "/%2e%2e/secret.txt",
            "/%2E%2E/outside/secret.txt",
            "/images/%2e%2e/%2e%2e/secret.txt",
            "/link.txt",
            "/linked/secret.txt",
        ):
            resp = client.get(path)
            assert "not for serving" not in resp.text, path
            assert "id=root" in resp.text, path


def test_spa_path_with_a_nul_is_not_found(tmp_path: Path) -> None:
    # No file can be looked up under such a name (the lookup raises), and no
    # page has one: a 404, not an unhandled error.
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html><div id=root></div>")

    with run_app(spa_dist=dist) as client:
        assert client.get("/summit%00").status_code == 404
        assert client.get("/images/a%00.jpg").status_code == 404


def test_spa_index_html_by_name_is_the_rendered_page(tmp_path: Path) -> None:
    # The file as built has "./" URLs and no deployment block, and sent as a
    # file it would carry neither no-cache nor the frame policy. Asked for
    # by name it is the same response as any page.
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text(VITE_INDEX)

    with run_app(spa_dist=dist) as client:
        page = client.get("/summit/lsstcam")
        for path in ("/index.html", "/%2e/index.html"):
            named = client.get(path)
            assert named.text == page.text, path
            assert deployment_block(named.text)["prefix"] == "/rubintv"
            assert named.headers["Cache-Control"] == "no-cache"
            assert named.headers["Content-Security-Policy"] == "frame-ancestors 'self'"


# The shape of Vite's index.html with the relative base the build uses: every
# URL is page-relative ("./").
VITE_INDEX = (
    "<!doctype html><html><head>"
    '<link rel="icon" href="./favicon.ico" />'
    '<script type="module" crossorigin src="./assets/index-Ab12.js"></script>'
    '<link rel="stylesheet" crossorigin href="./assets/index-Cd34.css">'
    "</head><body><div id=root></div></body></html>"
)


def deployment_block(page: str) -> dict[str, str]:
    match = re.search(
        r'<script id="rubintv-deployment" type="application/json">(.*?)</script>',
        page,
    )
    assert match, "no deployment block in the page"
    return json.loads(match.group(1))  # type: ignore[no-any-return]


def test_spa_under_a_dev_prefix_gets_its_prefix_and_env(tmp_path: Path) -> None:
    # One image serves every deployment, so the build's "./" URLs are pointed
    # at the deployment's prefix as index.html is served, and the SPA is told
    # its prefix (router basename, fetch/WS roots) and declared env. Summit
    # dev is the case: /rubintv-dev on the same host as prod.
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text(VITE_INDEX)
    (dist / "assets" / "index-Ab12.js").write_text("console.log(1)")

    with run_app(spa_dist=dist, path_prefix="/rubintv-dev", instance_env="dev") as c:
        # Absolute URLs: the client's own prefixing assumes /rubintv.
        root = "http://testserver/rubintv-dev"
        for path in (root, f"{root}/", f"{root}/summit/lsstcam/witness_detector"):
            page = c.get(path).text
            assert 'src="/rubintv-dev/assets/index-Ab12.js"' in page, path
            assert 'href="/rubintv-dev/assets/index-Cd34.css"' in page
            assert 'href="/rubintv-dev/favicon.ico"' in page
            assert "./" not in page
            assert deployment_block(page) == {"prefix": "/rubintv-dev", "env": "dev"}
        # The rewritten asset URL is the one actually served.
        assert c.get(f"{root}/assets/index-Ab12.js").status_code == 200
        assert c.get("http://testserver/rubintv/summit/lsstcam").status_code == 404


def test_spa_defaults_to_prod_under_the_default_prefix(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text(VITE_INDEX)

    with run_app(spa_dist=dist) as client:
        page = client.get("/summit/lsstcam").text
        assert 'src="/rubintv/assets/index-Ab12.js"' in page
        assert deployment_block(page) == {"prefix": "/rubintv", "env": "prod"}


def test_render_index_at_the_root_and_escapes_the_prefix() -> None:
    # An empty prefix serves at the root: "./" becomes "/".
    page = render_index(VITE_INDEX, "", "prod")
    assert 'src="/assets/index-Ab12.js"' in page
    assert deployment_block(page) == {"prefix": "", "env": "prod"}
    # The prefix is operator-set, but still never breaks out of the attribute
    # or the data block.
    page = render_index(VITE_INDEX, '/a"</script>', "prod")
    assert 'src="/a&quot;&lt;/script&gt;/assets/index-Ab12.js"' in page
    assert deployment_block(page)["prefix"] == '/a"</script>'


def test_spa_catch_all_does_not_shadow_api(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html>SPA")

    with run_app(spa_dist=dist) as client:
        # An unknown API path is a real 404, not the SPA index.
        resp = client.get("/api/locations/ghost")
        assert resp.status_code == 404
        assert "SPA" not in resp.text
        # So is an API path no router claims, which only the catch-all sees.
        resp = client.get("/api/no-such-route")
        assert resp.status_code == 404
        assert "SPA" not in resp.text
        # A real API path still works.
        assert client.get("/api/locations").status_code == 200


def test_spa_refuses_only_the_backends_own_first_segments(tmp_path: Path) -> None:
    # The config loader reserves these words as whole names, so a location
    # may be called "wstest" or "internal2": its pages must load. The words
    # themselves, alone or leading a longer path, are never a page.
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html>SPA")

    with run_app(spa_dist=dist) as client:
        for path in (
            "/wstest",
            "/wstest/lsstcam",
            "/internal2",
            "/apiary/auxtel",
            "/ddv2",
            "/exp_checker_notes",
        ):
            resp = client.get(path)
            assert resp.status_code == 200, path
            assert "SPA" in resp.text, path
        for path in (
            "/api",
            "/api/no-such-route",
            "/ws",
            "/ws/anything",
            "/ddv/index.html",
            "/exp_checker",
            "/internal/ddv/worker",
        ):
            resp = client.get(path)
            assert resp.status_code == 404, path
            assert "SPA" not in resp.text, path


def test_empty_prefix_serves_everything_from_the_root(tmp_path: Path) -> None:
    # With no prefix the SPA owns "/" itself: no redirect into a prefix, and
    # the API sits at /api.
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html>SPA")

    with run_app(spa_dist=dist, path_prefix="") as client:
        root = client.get("http://testserver/", follow_redirects=False)
        assert root.status_code == 200
        assert "SPA" in root.text
        live = client.get("http://testserver/api/health/live")
        assert live.status_code == 200


def test_response_bytes_reads_content_length_or_none() -> None:
    assert response_bytes(Headers({"content-length": "3"})) == 3
    # A response that declares no length is reported as unknown, not 0.
    assert response_bytes(Headers({"transfer-encoding": "chunked"})) is None


def _stream_app(fail: Exception | None, before_headers: bool = False) -> Starlette:
    """A one-route app streaming b"ab" and then raising ``fail`` (if any),
    behind the real app's middleware in its order: compression outermost, then
    correlation (Starlette's error middleware sits outside both)."""

    async def endpoint(request: Request) -> StreamingResponse:
        if before_headers and fail is not None:
            raise fail

        def body() -> Iterator[bytes]:
            yield b"ab"
            if fail is not None:
                raise fail

        return StreamingResponse(body(), media_type="video/mp4")

    return Starlette(
        routes=[Route("/", endpoint)],
        middleware=[
            Middleware(CompressionMiddleware),
            Middleware(CorrelationMiddleware),
        ],
    )


async def _drive(
    app: ASGIApp,
    accept_encoding: str = "identity",
    sent: list[Message] | None = None,
) -> list[Message]:
    """Run one GET through ``app`` at the ASGI level; return what it sent.

    A test client can't tell a finished response from one left unfinished,
    which is the whole difference here, so the messages are read directly.
    A caller expecting the app to raise passes its own ``sent`` to read.
    """
    if sent is None:
        sent = []
    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/",
        "raw_path": b"/",
        "root_path": "",
        "query_string": b"",
        "headers": [(b"accept-encoding", accept_encoding.encode())],
        "client": ("test", 1),
        "server": ("test", 80),
    }

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    await app(scope, receive, send)
    return sent


def _finished(sent: list[Message]) -> bool:
    return any(
        m["type"] == "http.response.body" and not m.get("more_body", False)
        for m in sent
    )


async def test_a_stream_completes_with_its_request_id() -> None:
    sent = await _drive(_stream_app(fail=None))
    assert sent[0]["status"] == 200
    assert Headers(raw=sent[0]["headers"]).get("x-request-id")
    assert _finished(sent)


async def test_an_aborted_stream_is_left_unfinished() -> None:
    # Mid-body, ResponseAborted must leave the response unfinished (no final
    # body message), so the server closes the connection and the client sees
    # a failed transfer. The old BaseHTTPMiddleware sent that final message
    # itself, passing the short body off as whole. Nothing escapes either, so
    # the server logs no traceback.
    sent = await _drive(_stream_app(fail=ResponseAborted("k")))
    assert sent[0]["status"] == 200
    assert [m.get("body") for m in sent[1:]] == [b"ab"]
    assert not _finished(sent)


async def test_an_abort_before_the_headers_is_an_ordinary_error() -> None:
    # Nothing sent yet: it's re-raised and becomes a 500 like any error.
    app = _stream_app(fail=ResponseAborted("k"), before_headers=True)
    sent: list[Message] = []
    with pytest.raises(ResponseAborted):
        sent = await _drive(app)
    assert not sent or sent[0]["status"] == 500


async def test_a_request_no_handler_answered_is_still_logged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An exception nothing catches was answered 500 by Starlette's error
    # middleware, outside this one, so the request had no http.request line:
    # the log undercounted failures just when there were most. It gets one,
    # with the exception's type, and then a line of its own for the
    # traceback.
    logged: list[dict[str, Any]] = []

    class Recorder:
        def __getattr__(self, level: str) -> object:
            return lambda event, **f: logged.append(
                {"level": level, "event": event, **f}
            )

    monkeypatch.setattr(middleware, "log", Recorder())
    app = _stream_app(fail=RuntimeError("boom"), before_headers=True)
    with pytest.raises(RuntimeError):
        await _drive(app)
    line, traceback = logged
    assert (line["level"], line["status"], line["error"]) == (
        "info",
        500,
        "RuntimeError",
    )
    assert (line["path"], line["bytes"]) == ("/", None)
    # ``exception`` is the level that logs the traceback of the error being
    # handled.
    assert traceback == {
        "level": "exception",
        "event": "http.request.unhandled",
        "method": "GET",
        "path": "/",
    }

    # Once the headers are out the request is already logged, with the
    # status it began with; the error still reaches the server.
    logged.clear()
    with pytest.raises(RuntimeError):
        await _drive(_stream_app(fail=RuntimeError("boom")))
    assert [line["status"] for line in logged] == [200]


async def test_an_unhandled_error_is_answered_and_logged_with_the_request_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The user who meets a 500 can quote its X-Request-ID, and the traceback
    # in the log carries the same id: it is logged while the id is bound.
    # The reply is otherwise the one Starlette's error middleware sends.
    bound_when_logged: list[object] = []

    class Recorder:
        def __getattr__(self, level: str) -> object:
            def record(event: str, **_fields: object) -> None:
                if event == "http.request.unhandled":
                    bound = structlog.contextvars.get_contextvars()
                    bound_when_logged.append(bound.get("request_id"))

            return record

    monkeypatch.setattr(middleware, "log", Recorder())
    app = _stream_app(fail=RuntimeError("boom"), before_headers=True)
    sent: list[Message] = []
    with pytest.raises(RuntimeError, match="boom"):
        await _drive(app, sent=sent)
    start, body = sent
    assert start["status"] == 500
    headers = Headers(raw=start["headers"])
    assert headers["content-type"] == "text/plain; charset=utf-8"
    assert (body["body"], body.get("more_body", False)) == (
        b"Internal Server Error",
        False,
    )
    assert headers["content-length"] == str(len(body["body"]))
    request_id = headers["x-request-id"]
    assert request_id and bound_when_logged == [request_id]
    # Nothing stays bound for whatever the task serves next.
    assert "request_id" not in structlog.contextvars.get_contextvars()


async def test_an_unhandled_error_stays_the_one_raised_when_the_client_has_gone() -> (
    None
):
    # The 500 can't be delivered to a peer that has left; what reaches the
    # server is still the handler's exception, not the failed send.
    app = CorrelationMiddleware(_stream_app(RuntimeError("boom"), before_headers=True))

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def gone(message: Message) -> None:
        raise OSError("client disconnected")

    scope: dict[str, Any] = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "query_string": b"",
        "headers": [],
    }
    with pytest.raises(RuntimeError, match="boom"):
        await app(scope, receive, gone)


def _compressing_app(response: Callable[[], Response]) -> Starlette:
    """A one-route app answering with ``response()`` behind the compression
    middleware."""

    async def endpoint(request: Request) -> Response:
        return response()

    return Starlette(
        routes=[Route("/", endpoint)],
        middleware=[Middleware(CompressionMiddleware)],
    )


# Past the size where a body is compressed on a worker thread; and one
# compressed where it is.
_LARGE = b'{"seq": 1234, "airmass": 1.05}' * 5000
_MEDIUM = _LARGE[:3000]


def _json_app(body: bytes) -> Starlette:
    return _compressing_app(lambda: Response(body, media_type="application/json"))


@pytest.mark.parametrize("body", [_MEDIUM, _LARGE], ids=["medium", "large"])
def test_json_is_gzipped(body: bytes) -> None:
    with TestClient(_json_app(body)) as client:
        resp = client.get("/")
    assert resp.headers["content-encoding"] == "gzip"
    assert resp.headers["vary"] == "Accept-Encoding"
    # The length is the compressed body's, and it decodes to the original.
    assert int(resp.headers["content-length"]) < len(body) // 5
    assert resp.content == body


def test_only_a_large_body_is_compressed_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    threads: dict[int, str] = {}
    real = gzip.compress

    def compress(data: bytes, level: int) -> bytes:
        threads[len(data)] = threading.current_thread().name
        return real(data, level)

    monkeypatch.setattr(gzip, "compress", compress)
    for body in (_MEDIUM, _LARGE):
        with TestClient(_json_app(body)) as client:
            assert client.get("/").content == body
    assert threads[len(_LARGE)].startswith("gzip")
    assert not threads[len(_MEDIUM)].startswith("gzip")


@pytest.mark.parametrize(
    ("response", "body"),
    [
        pytest.param(
            lambda: Response(b"{}", media_type="application/json"),
            b"{}",
            id="too-short-to-be-worth-it",
        ),
        pytest.param(
            lambda: Response(_LARGE, media_type="image/png"),
            _LARGE,
            id="image",
        ),
        pytest.param(
            lambda: StreamingResponse(iter([_LARGE]), media_type="video/mp4"),
            _LARGE,
            id="streamed-video",
        ),
        # A range's Content-Range counts the uncompressed bytes.
        pytest.param(
            lambda: Response(_LARGE, status_code=206, media_type="text/plain"),
            _LARGE,
            id="range",
        ),
        pytest.param(
            lambda: Response(
                _LARGE, media_type="text/plain", headers={"Content-Encoding": "br"}
            ),
            _LARGE,
            id="encoded-by-the-handler",
        ),
        # An event stream must not sit in a compressor's buffer.
        pytest.param(
            lambda: StreamingResponse(iter([_LARGE]), media_type="text/event-stream"),
            _LARGE,
            id="event-stream",
        ),
    ],
)
async def test_what_is_not_text_worth_compressing_passes_untouched(
    response: Callable[[], Response], body: bytes
) -> None:
    sent = await _drive(_compressing_app(response), accept_encoding="gzip")
    headers = Headers(raw=sent[0]["headers"])
    assert headers.get("content-encoding") in (None, "br")
    assert "vary" not in headers
    assert b"".join(m.get("body", b"") for m in sent[1:]) == body


def test_a_client_that_does_not_take_gzip_gets_the_body_as_is() -> None:
    with TestClient(_json_app(_LARGE)) as client:
        resp = client.get("/", headers={"Accept-Encoding": "identity"})
    assert "content-encoding" not in resp.headers
    assert resp.content == _LARGE
    # Still marked as varying, so a cache can't hand it to one that does.
    assert resp.headers["vary"] == "Accept-Encoding"


async def test_a_text_stream_is_gzipped_chunk_by_chunk() -> None:
    chunks = [_LARGE, b"", _MEDIUM]
    app = _compressing_app(
        lambda: StreamingResponse(
            iter(chunks),
            media_type="text/javascript",
            headers={"Content-Length": str(len(_LARGE) + len(_MEDIUM))},
        )
    )
    sent = await _drive(app, accept_encoding="gzip")
    headers = Headers(raw=sent[0]["headers"])
    assert headers["content-encoding"] == "gzip"
    # The length it was given was the uncompressed one.
    assert "content-length" not in headers
    assert _finished(sent)
    body = b"".join(m.get("body", b"") for m in sent[1:])
    assert gzip.decompress(body) == _LARGE + _MEDIUM


async def test_a_file_sent_by_path_goes_as_it_is() -> None:
    # Where the server takes a file by path (http.response.pathsend), there
    # is no body to compress: the held start message must still go first.
    async def app(scope: Any, receive: Any, send: Any) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/css")],
            }
        )
        await send({"type": "http.response.pathsend", "path": "/site.css"})

    sent = await _drive(CompressionMiddleware(app), accept_encoding="gzip")
    assert [m["type"] for m in sent] == [
        "http.response.start",
        "http.response.pathsend",
    ]
    assert "content-encoding" not in Headers(raw=sent[0]["headers"])


def test_the_app_gzips_its_json_and_leaves_proxied_media_alone() -> None:
    date = "2026-01-01"
    key = (
        f"lsstcam/{date}/witness_detector/000001/"
        f"lsstcam_witness_detector_{date}_000001.png"
    )
    url = (
        f"/api/locations/test/cameras/lsstcam/channels/witness_detector/"
        f"{date}/000001/image.png"
    )
    with run_app({key: b"\x89PNG" * 1000}) as client:
        spec = client.get("http://testserver/openapi.json")
        assert spec.headers["content-encoding"] == "gzip"
        image = client.get(url)
        assert image.status_code == 200
        assert "content-encoding" not in image.headers
        part = client.get(url, headers={"Range": "bytes=0-2047"})
        assert part.status_code == 206
        assert "content-encoding" not in part.headers
        assert len(part.content) == 2048


def test_requests_still_carry_the_correlation_id_when_timed() -> None:
    with run_app(log_level="DEBUG") as client:
        resp = client.get("/api/health/live", headers={"X-Request-ID": "t-1"})
        assert resp.status_code == 200
        assert resp.headers["X-Request-ID"] == "t-1"


def test_requests_log_at_info_and_routine_traffic_at_debug(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # http.request is the pod's access log. The kubelet's probes and the S3
    # pill's 5 s status poll were nearly every line of it, so they drop to
    # debug; anything that fails stays at info, probe or not.
    logged: list[tuple[str, str, int]] = []

    class Recorder:
        def __getattr__(self, level: str) -> object:
            return lambda event, **f: logged.append((level, f["path"], f["status"]))

    monkeypatch.setattr(middleware, "log", Recorder())
    probe = {"User-Agent": "kube-probe/1.30"}
    with run_app() as client:
        client.get("/api/health/live")
        client.get("/api/health/status")
        client.get("http://testserver/", headers=probe, follow_redirects=False)
        client.get("/api/health/live", headers=probe)
        client.get("/api/no-such-route", headers=probe)
    assert logged == [
        ("info", "/rubintv/api/health/live", 200),
        ("debug", "/rubintv/api/health/status", 200),
        ("debug", "/", 307),
        ("debug", "/rubintv/api/health/live", 200),
        ("info", "/rubintv/api/no-such-route", 404),
    ]


def test_a_request_is_logged_with_who_sent_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # In the cluster the peer is the ingress (or an in-cluster caller), so a
    # burst of requests couldn't be traced to its sender: the line also
    # carries the forwarded-for address and the user agent.
    logged: list[dict[str, Any]] = []

    class Recorder:
        def __getattr__(self, level: str) -> object:
            return lambda event, **fields: logged.append(fields)

    monkeypatch.setattr(middleware, "log", Recorder())
    sender = {"X-Forwarded-For": "10.0.0.7", "User-Agent": "python-requests/2.32"}
    with run_app() as client:
        client.get("/api/health/live", headers=sender)
    (fields,) = logged
    assert fields["client"] == "testclient"
    assert fields["forwarded_for"] == "10.0.0.7"
    assert fields["user_agent"] == "python-requests/2.32"
