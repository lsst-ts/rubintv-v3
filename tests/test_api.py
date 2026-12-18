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

"""REST API endpoints over a moto-seeded store."""

from __future__ import annotations

import gzip
import io
import json
import subprocess
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import anyio.to_thread
import boto3
import pytest
import yaml
from botocore.exceptions import (
    ClientError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
)
from fastapi.testclient import TestClient
from lsst.ts.rubintv.app import create_app
from lsst.ts.rubintv.config.settings import Settings
from lsst.ts.rubintv.data.source import S3Poller, ScanResult
from lsst.ts.rubintv.s3.threads import ProxyThreads
from moto import mock_aws

from tests.conftest import (
    CONFIG_PATH,
    TEST_BUCKET,
    TEST_SITE,
    PrefixedTestClient,
    wait_until,
)

DATE = "2026-04-10"


@pytest.fixture
def seeded_client(settings: Settings) -> Iterator[TestClient]:
    """A client whose bucket is pre-seeded, then polled into the store."""
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket=TEST_BUCKET)
        for key in [
            f"lsstcam/{DATE}/witness_detector/000001/a.png",
            f"lsstcam/{DATE}/witness_detector/000002/b.jpg",
            f"lsstcam/{DATE}/day_movie/final/m.mp4",
            f"lsstcam/{DATE}/night_report/summary_md.json",
            f"lsstcam/{DATE}/night_report/Coverage/elana_coverage.png",
        ]:
            s3.put_object(Bucket=TEST_BUCKET, Key=key, Body=b"x")
        s3.put_object(
            Bucket=TEST_BUCKET,
            Key=f"lsstcam/{DATE}/metadata.json",
            Body=json.dumps({"1": {"Exposure time": 30.0}}).encode(),
        )
        s3.put_object(
            Bucket=TEST_BUCKET,
            Key=f"lsstcam/{DATE}/night_report/summary_md.json",
            Body=json.dumps(
                [
                    {"type": "multiline", "key": "s", "title": "S", "content": "hi"},
                    {
                        "type": "keyvalues",
                        "title": "Conditions",
                        "content": {"seeing": "0.8"},
                    },
                    {
                        "type": "links",
                        "title": "Refs",
                        "content": [{"text": "Logbook", "url": "https://x/log"}],
                    },
                ]
            ).encode(),
        )
        app = create_app(settings)
        with PrefixedTestClient(app) as client:
            calendar = "/api/locations/test/cameras/lsstcam/calendar"
            seeded = wait_until(lambda: bool(client.get(calendar).json()["dates"]))
            assert seeded, "the seeded date never reached the calendar"
            yield client


def sweep_done(client: TestClient) -> None:
    """Wait out the startup sweep, so that what a test seeds afterwards can
    only reach the store the way the test means it to, not by a background
    scan that happened to be passing."""
    state = client.app.state.app_state  # type: ignore[attr-defined]
    assert wait_until(
        lambda: bool(state.camera_status()[("test", "lsstcam")].full_complete)
    ), "the startup sweep never finished"


def test_list_locations(seeded_client: TestClient) -> None:
    resp = seeded_client.get("/api/locations")
    assert resp.status_code == 200
    assert {loc["name"] for loc in resp.json()} == {"test"}


def test_location_detail_groups(seeded_client: TestClient) -> None:
    resp = seeded_client.get("/api/locations/test")
    assert resp.status_code == 200
    labels = {g["label"] for g in resp.json()["camera_groups"]}
    assert labels == {"Main", "Auxiliary"}


def test_location_detail_includes_camera_latest_date(
    seeded_client: TestClient,
) -> None:
    cams = {
        c["name"]: c
        for g in seeded_client.get("/api/locations/test").json()["camera_groups"]
        for c in g["cameras"]
    }
    # lsstcam was seeded with data at DATE; an un-seeded camera has none.
    assert cams["lsstcam"]["latest_date"] == DATE
    assert cams["auxtel"]["latest_date"] is None


def test_unknown_location_404(seeded_client: TestClient) -> None:
    assert seeded_client.get("/api/locations/nope").status_code == 404


def test_unknown_camera_404(seeded_client: TestClient) -> None:
    resp = seeded_client.get("/api/locations/test/cameras/ghost")
    assert resp.status_code == 404


def test_camera_detail(seeded_client: TestClient) -> None:
    resp = seeded_client.get("/api/locations/test/cameras/lsstcam")
    body = resp.json()
    assert {c["name"] for c in body["channels"]} >= {"witness_detector", "day_movie"}


def test_admin_menus_lists_configured_menus(seeded_client: TestClient) -> None:
    resp = seeded_client.get("/api/admin/menus")
    assert resp.status_code == 200
    titles = {m["title"] for m in resp.json()["menus"]}
    assert "AOS Pipeline" in titles
    aos = next(m for m in resp.json()["menus"] if m["title"] == "AOS Pipeline")
    assert {item["label"] for item in aos["items"]} >= {"DANISH", "TIE"}
    # What the page takes off a readback to match it to an item.
    assert aos["readback_prefix"] == "AOS_"
    by_title = {m["title"]: m for m in resp.json()["menus"]}
    assert by_title["Selection strategy"]["readback_prefix"] == ""


def test_site_controls_readback(seeded_client: TestClient) -> None:
    state = seeded_client.app.state.app_state  # type: ignore[attr-defined]
    state.controls.set("AOS_READBACK", "danish")
    resp = seeded_client.get("/api/admin/controls")
    assert resp.status_code == 200
    assert resp.json()["values"]["AOS_READBACK"] == "danish"


def test_admin_status_reports_version_and_flags(seeded_client: TestClient) -> None:
    resp = seeded_client.get("/api/admin/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["version"]
    # Build provenance for the Admin page. In the test tree git resolves live;
    # both are non-empty (real value or the "unknown" fallback), never blank.
    assert body["git_sha"]
    assert body["commit_date"]
    # Tests run in a live checkout, not a built image (RUBINTV_GIT_SHA unset),
    # so this is not a release build. The Admin header uses this to drop the
    # noisy setuptools-scm version locally.
    assert body["is_release"] is False
    # The seeded client has no Redis and no cache dir configured.
    assert body["redis_enabled"] is False
    assert body["redis_connected"] is False
    assert body["cache_enabled"] is False
    assert body["witness_detector_key"]
    # No X-Auth-Request-User header -> not an admin (the frontend hides admin
    # controls) and nobody signed in.
    assert body["is_admin"] is False
    assert body["user"] is None


def test_is_release_tracks_baked_in_git_sha(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # is_release() keys off RUBINTV_GIT_SHA, which the Dockerfile bakes into
    # deployed images and a local checkout leaves unset. The lru_cache must be
    # cleared around each read since other tests resolve it live.
    from lsst.ts.rubintv import build_info

    build_info.is_release.cache_clear()
    monkeypatch.setenv("RUBINTV_GIT_SHA", "deadbeef")
    assert build_info.is_release() is True

    build_info.is_release.cache_clear()
    monkeypatch.delenv("RUBINTV_GIT_SHA", raising=False)
    assert build_info.is_release() is False
    build_info.is_release.cache_clear()


@pytest.mark.parametrize(
    "outcome",
    [
        FileNotFoundError("no git on PATH"),
        subprocess.TimeoutExpired("git", 2),
        subprocess.CompletedProcess(["git"], 128, stdout="", stderr="not a repo"),
        subprocess.CompletedProcess(["git"], 0, stdout="\n", stderr=""),
    ],
    ids=["no-git", "timeout", "not-a-repo", "empty"],
)
def test_build_provenance_is_unknown_without_a_usable_git(
    monkeypatch: pytest.MonkeyPatch, outcome: object
) -> None:
    # An image built without the git build args, or a checkout without git,
    # reports "unknown" rather than failing: provenance is cosmetic and must
    # never keep the app from starting.
    from lsst.ts.rubintv import build_info

    def run(*args: object, **kwargs: object) -> object:
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.delenv("RUBINTV_GIT_SHA", raising=False)
    monkeypatch.delenv("RUBINTV_GIT_DATE", raising=False)
    monkeypatch.setattr(subprocess, "run", run)
    build_info.git_sha.cache_clear()
    build_info.commit_date.cache_clear()
    try:
        assert build_info.git_sha() == "unknown"
        assert build_info.commit_date() == "unknown"
    finally:
        build_info.git_sha.cache_clear()
        build_info.commit_date.cache_clear()


def test_admin_status_reports_is_admin_for_authed_user(
    seeded_client: TestClient,
) -> None:
    # The test site's admin_for is "*", so any authenticated user is a site
    # admin; is_admin should flip true once the reverse-proxy header is
    # present.
    resp = seeded_client.get(
        "/api/admin/status", headers={"X-Auth-Request-User": "tester"}
    )
    assert resp.status_code == 200
    assert resp.json()["is_admin"] is True
    # The login is echoed back so the Admin page can say who is signed in.
    assert resp.json()["user"] == "tester"


def test_admin_write_requires_auth(seeded_client: TestClient) -> None:
    # No X-Auth-Request-User header -> 403, regardless of Redis state.
    resp = seeded_client.post(
        "/api/admin/controls/set", json={"key": "K", "value": "V"}
    )
    assert resp.status_code == 403


def test_admin_gate_ignores_x_auth_user(seeded_client: TestClient) -> None:
    # Gafaelfawr names the user in X-Auth-Request-User. Nothing in the
    # deployment sets or vouches for X-Auth-User, so it must not count as a
    # login.
    headers = {"X-Auth-User": "tester"}
    resp = seeded_client.get("/api/admin/status", headers=headers)
    assert resp.json()["is_admin"] is False
    resp = seeded_client.post(
        "/api/admin/controls/set",
        json={"key": "RUBINTV_CONTROL_AOS_PIPELINE", "value": "V"},
        headers=headers,
    )
    assert resp.status_code == 403


def test_a_site_that_names_its_admins_admits_only_them(
    s3_bucket: None, tmp_path: Path
) -> None:
    # The shipped test site's admin_for holds "*", so every other test here
    # runs with every signed-in user an admin. This one gives the site a
    # list of names, as summit and USDF have, and goes through the app: the
    # site's own list is the one that reaches the gate, and a user it
    # doesn't name is refused.
    raw = yaml.safe_load(CONFIG_PATH.read_text())
    raw["admin_for"][TEST_SITE] = ["testadmin"]
    models = tmp_path / "models.yaml"
    models.write_text(yaml.safe_dump(raw))
    settings = Settings(
        site=TEST_SITE,
        models_path=models,
        cache_dir=None,
        redis_url=None,
        poll_interval_seconds=0.05,
    )
    anyone = {"X-Auth-Request-User": "someone"}
    named = {"X-Auth-Request-User": "testadmin"}
    with PrefixedTestClient(create_app(settings)) as client:
        status = client.get("/api/admin/status", headers=anyone).json()
        assert status["is_admin"] is False
        for action in ("flush-redis", "reset-head-node", "flush-historical"):
            resp = client.post(f"/api/admin/{action}", headers=anyone)
            assert resp.status_code == 403, action
        # The admin the site names is still one: past the gate, and stopped
        # only by there being no Redis.
        status = client.get("/api/admin/status", headers=named).json()
        assert status["is_admin"] is True
        resp = client.post("/api/admin/flush-redis", headers=named)
        assert resp.status_code == 503


def test_admin_control_set_503_without_redis(seeded_client: TestClient) -> None:
    # Authed (test site admin_for is "*"), permitted key, but no Redis -> 503.
    resp = seeded_client.post(
        "/api/admin/controls/set",
        json={"key": "RUBINTV_CONTROL_AOS_PIPELINE", "value": "V"},
        headers={"X-Auth-Request-User": "tester"},
    )
    assert resp.status_code == 503


def test_admin_control_set_rejects_unknown_key(seeded_client: TestClient) -> None:
    # A key outside the RUBINTV_CONTROL_ namespace (here one of the cluster's
    # status streams) is rejected 400 before any Redis write.
    resp = seeded_client.post(
        "/api/admin/controls/set",
        json={"key": "CLUSTER_STATUS_INJECTED", "value": "x"},
        headers={"X-Auth-Request-User": "tester"},
    )
    assert resp.status_code == 400


def test_control_key_allowed_covers_the_namespace_and_configured_keys() -> None:
    from types import SimpleNamespace
    from typing import cast

    from lsst.ts.rubintv.api.admin import control_key_allowed
    from lsst.ts.rubintv.state import AppState

    state = cast(
        "AppState",
        SimpleNamespace(
            models=SimpleNamespace(
                admin_redis_menus=[SimpleNamespace(key="SITE_AOS")],
                redis_detectors=[],
            ),
            settings=SimpleNamespace(
                witness_detector_key="RUBINTV_CONTROL_WITNESS_DETECTOR",
                reset_head_node_key="RUBINTV_CONTROL_RESET_HEAD_NODE",
            ),
        ),
    )
    # Anything under the namespace, as V2's free-form box allowed.
    assert control_key_allowed(state, "RUBINTV_CONTROL_ANYTHING") is True
    # A configured key outside it stays writable.
    assert control_key_allowed(state, "SITE_AOS") is True
    assert control_key_allowed(state, "CLUSTER_STATUS_SFMSET0") is False
    # A readback is the analysis side's to write, wherever its control sits.
    assert control_key_allowed(state, "RUBINTV_CONTROL_AOS_PIPELINE_READBACK") is False
    assert control_key_allowed(state, "SITE_AOS_READBACK") is False


def test_admin_control_set_rejects_a_readback_key(seeded_client: TestClient) -> None:
    # Writing a control's readback would forge the cluster's acknowledgement
    # of it on the Admin page; refused 400 like any key outside the bound.
    resp = seeded_client.post(
        "/api/admin/controls/set",
        json={"key": "RUBINTV_CONTROL_AOS_PIPELINE_READBACK", "value": "TIE"},
        headers={"X-Auth-Request-User": "tester"},
    )
    assert resp.status_code == 400


def test_admin_reset_head_node_503_without_redis(seeded_client: TestClient) -> None:
    resp = seeded_client.post(
        "/api/admin/reset-head-node", headers={"X-Auth-Request-User": "tester"}
    )
    assert resp.status_code == 503


def test_admin_flush_redis_503_without_redis(seeded_client: TestClient) -> None:
    resp = seeded_client.post(
        "/api/admin/flush-redis", headers={"X-Auth-Request-User": "tester"}
    )
    assert resp.status_code == 503


def test_restart_workers_unknown_set_404(seeded_client: TestClient) -> None:
    resp = seeded_client.post(
        "/api/detectors/nope/restart", headers={"X-Auth-Request-User": "tester"}
    )
    assert resp.status_code == 404


def test_restart_workers_requires_auth(seeded_client: TestClient) -> None:
    resp = seeded_client.post("/api/detectors/sfmSet0/restart")
    assert resp.status_code == 403


def test_restart_workers_503_without_redis(seeded_client: TestClient) -> None:
    # Known set (from config), authed, but no Redis -> 503 from the write.
    resp = seeded_client.post(
        "/api/detectors/sfmSet0/restart", headers={"X-Auth-Request-User": "tester"}
    )
    assert resp.status_code == 503


def test_admin_flush_historical_empties_the_store_and_lists_again(
    seeded_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def dates() -> list[str]:
        url = "/api/locations/test/cameras/lsstcam/calendar"
        return seeded_client.get(url).json()["dates"]  # type: ignore[no-any-return]

    assert dates() == [DATE]

    # Every listing from here on is held, so what the flush left behind is
    # seen before the rescan it starts can put anything back. Without that
    # the date is there before and after whether or not anything was
    # cleared.
    release = threading.Event()
    scan, list_dates = S3Poller.scan, S3Poller.list_dates

    def held_scan(self: S3Poller, location: str, prefix: str) -> ScanResult:
        release.wait(60)
        return scan(self, location, prefix)

    def held_dates(self: S3Poller, location: str, camera: str) -> set[str]:
        release.wait(60)
        return list_dates(self, location, camera)

    monkeypatch.setattr(S3Poller, "scan", held_scan)
    monkeypatch.setattr(S3Poller, "list_dates", held_dates)
    try:
        resp = seeded_client.post(
            "/api/admin/flush-historical", headers={"X-Auth-Request-User": "tester"}
        )
        assert resp.status_code == 200
        assert resp.json()["ok"] is True
        assert dates() == []
    finally:
        release.set()

    # The rescan the flush started lists the bucket again and refills the
    # store.
    assert wait_until(lambda: dates() == [DATE])


def test_admin_flush_historical_reads_as_loading_and_is_not_repeated_meanwhile(
    seeded_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # After a flush the Status page went on reading "all history loaded"
    # over the emptied index, and a second click while the rescan ran
    # emptied whatever it had put back and started the cold load again.
    logged = _record_admin_log(monkeypatch)
    state = seeded_client.app.state.app_state  # type: ignore[attr-defined]
    clears: list[None] = []
    clear = state.store.clear
    monkeypatch.setattr(state.store, "clear", lambda: clears.append(clear()))
    headers = {"X-Auth-Request-User": "tester"}

    def status() -> dict[str, Any]:
        return seeded_client.get("/api/health/status").json()  # type: ignore[no-any-return]

    def loaded() -> bool:
        body = status()
        return not body["historical_loading"] and all(
            cam["recent_ready"] and cam["full_complete"] for cam in body["cameras"]
        )

    def flush() -> dict[str, Any]:
        resp = seeded_client.post("/api/admin/flush-historical", headers=headers)
        assert resp.status_code == 200
        return resp.json()  # type: ignore[no-any-return]

    assert wait_until(loaded), "the first load never finished"

    # Every listing from here on is held, so the rescan can't finish until
    # the test lets it.
    release = threading.Event()
    scan, list_dates = S3Poller.scan, S3Poller.list_dates

    def held_scan(self: S3Poller, location: str, prefix: str) -> ScanResult:
        release.wait(60)
        return scan(self, location, prefix)

    def held_dates(self: S3Poller, location: str, camera: str) -> set[str]:
        release.wait(60)
        return list_dates(self, location, camera)

    monkeypatch.setattr(S3Poller, "scan", held_scan)
    monkeypatch.setattr(S3Poller, "list_dates", held_dates)
    try:
        assert flush() == {"ok": True, "detail": "cleared 0 cached slices"}
        body = status()
        assert body["historical_loading"] is True
        assert [loc["historical_loading"] for loc in body["locations"]] == [True]
        assert body["cameras"]
        assert not any(
            cam["recent_ready"] or cam["full_complete"] for cam in body["cameras"]
        )

        assert flush() == {
            "ok": False,
            "detail": "not flushed: the rescan from the last flush is still running",
        }
        assert len(clears) == 1
    finally:
        release.set()

    # The rescan finishes, the page says so, and a flush is taken again.
    assert wait_until(loaded), "the rescan never finished"
    assert flush()["ok"] is True
    assert len(clears) == 2
    user = {"user": "tester"}
    assert logged == [
        ("admin.flush_historical.request", user),
        ("admin.flush_historical", {**user, "slices_removed": 0}),
        ("admin.flush_historical.request", user),
        ("admin.flush_historical.skipped", user),
        ("admin.flush_historical.request", user),
        ("admin.flush_historical", {**user, "slices_removed": 0}),
    ]


def test_calendar(seeded_client: TestClient) -> None:
    resp = seeded_client.get("/api/locations/test/cameras/lsstcam/calendar")
    body = resp.json()
    assert body["dates"] == [DATE]
    # Per-date exposure count = distinct seq_nums across channels. The seeded
    # witness_detector channel has seqs {1, 2}, so the day counts 2 and its
    # highest integer seq is 2.
    assert body["counts"][DATE] == 2
    assert body["max_seq"][DATE] == 2
    # The seeded witness_detector channel's most recent date, so a card with no
    # current frame can link straight to its last known plot.
    assert body["channel_latest"]["witness_detector"] == DATE
    # The seeded day_movie is the only per-day artifact, on the one date.
    assert body["per_day_dates"] == {"day_movie": [DATE]}


def test_date_payload(seeded_client: TestClient) -> None:
    resp = seeded_client.get(f"/api/locations/test/cameras/lsstcam/dates/{DATE}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["channels"]["witness_detector"] == [1, 2]
    assert body["extensions"]["witness_detector"]["default"] == "png"
    assert body["extensions"]["witness_detector"]["exceptions"] == {"2": "jpg"}
    # Per-day artifacts carry seq + extension, not the object key: the client
    # rebuilds the proxy URL from {camera}/{date}/{channel}/ plus these.
    assert body["per_day"]["day_movie"] == {"seq": "final", "ext": "mp4"}
    assert body["has_night_report"] is True
    # Metadata is no longer bundled here — it's fetched separately so the grid
    # never waits on the (slow, live-from-S3) metadata download.
    assert "metadata" not in body


def test_date_payload_backfills_unindexed_date(seeded_client: TestClient) -> None:
    # The key seeded below can then only reach the store via the on-demand
    # backfill.
    sweep_done(seeded_client)
    other = "2026-02-02"
    boto3.client("s3", region_name="us-east-1").put_object(
        Bucket=TEST_BUCKET,
        Key=f"lsstcam/{other}/witness_detector/000001/a.png",
        Body=b"x",
    )
    resp = seeded_client.get(f"/api/locations/test/cameras/lsstcam/dates/{other}")
    assert resp.status_code == 200
    assert resp.json()["channels"]["witness_detector"] == [1]
    # The backfilled date is now indexed: it appears in the calendar and a
    # second request is served straight from the store.
    cal = seeded_client.get("/api/locations/test/cameras/lsstcam/calendar")
    assert other in cal.json()["dates"]


def test_date_payload_empty_for_truly_absent_date(seeded_client: TestClient) -> None:
    # A date with no objects still returns the empty-but-valid payload (the
    # backfill scan finds nothing), so the table can render metadata rows.
    resp = seeded_client.get("/api/locations/test/cameras/lsstcam/dates/2026-03-03")
    assert resp.status_code == 200
    body = resp.json()
    assert body["channels"] == {}
    assert body["has_night_report"] is False


def test_metadata_endpoint(seeded_client: TestClient) -> None:
    resp = seeded_client.get(f"/api/locations/test/cameras/lsstcam/metadata/{DATE}")
    assert resp.status_code == 200
    assert resp.json()["1"]["Exposure time"] == 30.0


CHANGES = f"/api/locations/test/cameras/lsstcam/metadata/{DATE}/changes"


def _rewrite_metadata(rows: dict[str, dict[str, object]]) -> None:
    boto3.client("s3", region_name="us-east-1").put_object(
        Bucket=TEST_BUCKET,
        Key=f"lsstcam/{DATE}/metadata.json",
        Body=json.dumps(rows).encode(),
    )


def test_metadata_changes_without_a_version_are_the_whole_document(
    seeded_client: TestClient,
) -> None:
    resp = seeded_client.get(CHANGES)
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/json"
    body = resp.json()
    assert body == {
        "etag": body["etag"],
        "since": None,
        "rows": {"1": {"Exposure time": 30.0}},
        "removed": [],
    }
    # The version is the one the plain document carries in its header.
    plain = seeded_client.get(f"/api/locations/test/cameras/lsstcam/metadata/{DATE}")
    assert body["etag"] == plain.headers["ETag"]


def test_a_whole_metadata_document_is_sent_from_its_compressed_copy(
    seeded_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Every page that opens a night asks for it whole. Compressed afresh for
    # each one, a 12 MB night cost 0.15 s a time, more than fetching it.
    compressed: list[int] = []
    real = gzip.compress

    def counted(data: bytes, level: int) -> bytes:
        compressed.append(len(data))
        return real(data, level)

    monkeypatch.setattr(gzip, "compress", counted)
    replies = [seeded_client.get(CHANGES) for _ in range(3)]
    for reply in replies:
        assert reply.headers["content-encoding"] == "gzip"
        assert reply.headers["vary"] == "Accept-Encoding"
        assert reply.json()["rows"] == {"1": {"Exposure time": 30.0}}
    assert len(compressed) == 1

    # A client that doesn't take gzip gets the same document as it is.
    plain = seeded_client.get(CHANGES, headers={"Accept-Encoding": "identity"})
    assert "content-encoding" not in plain.headers
    assert plain.json() == replies[0].json()
    assert len(compressed) == 1


def test_metadata_changes_since_a_version_are_the_difference(
    seeded_client: TestClient,
) -> None:
    v1 = seeded_client.get(CHANGES).json()["etag"]
    # Nothing has changed: an empty delta, not the document again.
    assert seeded_client.get(CHANGES, params={"since": v1}).json() == {
        "etag": v1,
        "since": v1,
        "rows": {},
        "removed": [],
    }
    # The producer rewrites the file with the next exposure's row.
    _rewrite_metadata({"2": {"Exposure time": 15.0}, "3": {"Exposure time": 30.0}})
    body = seeded_client.get(CHANGES, params={"since": v1}).json()
    assert body["since"] == v1 and body["etag"] != v1
    assert body["rows"] == {
        "2": {"Exposure time": 15.0},
        "3": {"Exposure time": 30.0},
    }
    assert body["removed"] == ["1"]


def test_metadata_changes_since_an_unknown_version_are_the_whole_document(
    seeded_client: TestClient,
) -> None:
    body = seeded_client.get(CHANGES, params={"since": '"never-seen"'}).json()
    assert body["since"] is None
    assert body["rows"] == {"1": {"Exposure time": 30.0}}


def test_metadata_changes_for_a_date_without_metadata_are_empty(
    seeded_client: TestClient,
) -> None:
    resp = seeded_client.get(
        "/api/locations/test/cameras/lsstcam/metadata/2026-03-03/changes",
        params={"since": '"v1"'},
    )
    assert resp.json() == {"etag": None, "since": None, "rows": {}, "removed": []}


def test_metadata_with_nan_reaches_the_page_as_strict_json(
    seeded_client: TestClient,
) -> None:
    # Python's json.dump writes NaN and Infinity; JSON.parse in a browser
    # throws on either, and the whole table's metadata would be lost.
    boto3.client("s3", region_name="us-east-1").put_object(
        Bucket=TEST_BUCKET,
        Key=f"lsstcam/{DATE}/metadata.json",
        Body=b'{"1": {"psf": NaN, "sky": Infinity, "exp": 30.0}}',
    )
    for url in (CHANGES, CHANGES.removesuffix("/changes")):
        text = seeded_client.get(url).text
        assert "NaN" not in text and "Infinity" not in text
        rows = json.loads(text)
        assert rows.get("rows", rows) == {"1": {"psf": None, "sky": None, "exp": 30.0}}


@pytest.mark.parametrize("suffix", ["", "/changes"])
def test_metadata_that_cannot_be_read_is_a_503(
    seeded_client: TestClient, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    # Not an empty 200: the page would show a night without metadata and
    # call it loaded. A 503 is retried, and reported if it persists.
    state = seeded_client.app.state.app_state  # type: ignore[attr-defined]

    def unreachable(*_args: object) -> None:
        raise EndpointConnectionError(endpoint_url="https://s3.example")

    monkeypatch.setattr(state.metadata, "_fetch", unreachable)
    resp = seeded_client.get(
        f"/api/locations/test/cameras/lsstcam/metadata/{DATE}{suffix}"
    )
    assert resp.status_code == 503
    assert "unavailable" in resp.json()["detail"]


def test_bad_date_422(seeded_client: TestClient) -> None:
    resp = seeded_client.get("/api/locations/test/cameras/lsstcam/dates/2026-13")
    assert resp.status_code == 422


def test_impossible_date_422(seeded_client: TestClient) -> None:
    # Shape-valid but calendar-impossible: every distinct unindexed date can
    # trigger an on-demand S3 listing, so 2026-99-99 (and its 9800 siblings)
    # must be rejected before reaching the backfill path.
    resp = seeded_client.get("/api/locations/test/cameras/lsstcam/dates/2026-99-99")
    assert resp.status_code == 422


@pytest.mark.parametrize(
    "spelling",
    [
        f"{DATE}%0A",  # a trailing newline
        "%EF%BC%92%EF%BC%90%EF%BC%92%EF%BC%96-04-10",  # full-width 2026
        "%D9%A2%D9%A0%D9%A2%D9%A6-04-10",  # Arabic-Indic 2026
    ],
)
def test_date_has_one_spelling(seeded_client: TestClient, spelling: str) -> None:
    # Each of these is a real date to ``int()`` and to ``\d``, so it would be
    # a second name for a day that already has one: its own S3 listing, its
    # own memo slot, and a payload echoing a date no key is stored under.
    resp = seeded_client.get(f"/api/locations/test/cameras/lsstcam/dates/{spelling}")
    assert resp.status_code == 422


def test_page_data_needs_no_worker_thread(
    seeded_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # FastAPI runs a sync handler or dependency on Starlette's shared
    # worker-thread pool, which slow work can fill. The JSON a page needs on
    # arrival must not wait for one of its threads, nor may the health
    # endpoints: these endpoints *and* their dependencies are async. Make the
    # pool unusable and check every one still answers.
    def no_threads(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("handed to the worker-thread pool")

    monkeypatch.setattr("fastapi.routing.run_in_threadpool", no_threads)
    monkeypatch.setattr("fastapi.dependencies.utils.run_in_threadpool", no_threads)

    base = "/api/locations/test/cameras/lsstcam"
    for path in [
        "/api/health/live",
        "/api/health/ready",
        "/api/config",
        "/api/subapps",
        "/api/locations",
        "/api/locations/test",
        base,
        f"{base}/calendar",
        f"{base}/dates/{DATE}",
        f"{base}/metadata/{DATE}",
        f"{base}/metadata/{DATE}/changes",
    ]:
        assert seeded_client.get(path).status_code == 200, path

    # The guard bites: the admin routes are sync.
    with pytest.raises(AssertionError, match="worker-thread pool"):
        seeded_client.get("/api/admin/controls")


def test_media_proxy_needs_no_shared_worker_thread(
    seeded_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The proxy's S3 reads block, so they need threads, but a hung endpoint
    # must not take the shared pool's with it: every call, the reads of a
    # streamed body and its close included, runs on the location's own
    # (``ProxyThreads``). Refuse the shared pool and check the proxy's
    # answers still come back.
    real_run_sync = anyio.to_thread.run_sync

    async def own_threads_only(
        func: Any, *args: Any, limiter: Any = None, **kwargs: Any
    ) -> Any:
        assert limiter is not None, "handed to the shared worker-thread pool"
        return await real_run_sync(func, *args, limiter=limiter, **kwargs)

    monkeypatch.setattr(anyio.to_thread, "run_sync", own_threads_only)

    base = "/api/locations/test/cameras/lsstcam"
    frame = f"{base}/channels/witness_detector/{DATE}/000001/a.png"
    resp = seeded_client.get(frame)
    assert (resp.status_code, resp.content) == (200, b"x")
    # Resolved by listing (no extension), a range, and a revalidation.
    assert seeded_client.get(frame.removesuffix(".png")).content == b"x"
    assert seeded_client.get(frame, headers={"Range": "bytes=0-0"}).status_code == 206
    revalidated = seeded_client.get(
        frame, headers={"If-None-Match": resp.headers["etag"]}
    )
    assert revalidated.status_code == 304
    assert (
        seeded_client.get(
            f"{base}/channels/witness_detector/{DATE}/000009/a.png"
        ).status_code
        == 404
    )
    plot = seeded_client.get(
        f"{base}/nightly-summary/{DATE}/plot/Coverage/elana_coverage.png"
    )
    assert (plot.status_code, plot.content) == (200, b"x")

    # The guard bites: the admin routes are sync, so they use the shared pool.
    with pytest.raises(AssertionError, match="shared worker-thread pool"):
        seeded_client.get("/api/admin/controls")


def test_proxy_reads_a_location_only_so_many_at_once(
    seeded_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A location's S3 calls wait their turn for its own threads, so however
    # many images are asked of an endpoint that has hung, only its allowance
    # of threads waits on it, and what uses the shared pool is answered.
    state = seeded_client.app.state.app_state  # type: ignore[attr-defined]
    state.proxy_threads = ProxyThreads(per_location=2)
    client = state.s3.client_for("test")
    real_get = client.get_object
    answer = threading.Event()
    lock = threading.Lock()
    waiting = 0
    most = 0

    def _get(**kwargs: Any) -> Any:
        nonlocal waiting, most
        with lock:
            waiting += 1
            most = max(most, waiting)
        answer.wait(60)
        with lock:
            waiting -= 1
        return real_get(**kwargs)

    monkeypatch.setattr(client, "get_object", _get)

    frame = (
        f"/api/locations/test/cameras/lsstcam/channels/witness_detector/{DATE}"
        "/000001/a.png"
    )
    with ThreadPoolExecutor(max_workers=5) as browser:
        asked = [browser.submit(seeded_client.get, frame) for _ in range(5)]
        try:
            deadline = time.monotonic() + 30
            while waiting < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            assert waiting == 2
            # Sync routes, on the shared pool, are answered meanwhile.
            controls = seeded_client.get("/api/admin/controls")
            assert controls.status_code == 200
        finally:
            answer.set()
        assert [f.result().status_code for f in asked] == [200] * 5
    assert most == 2


def test_night_report_text_is_read_a_location_only_so_many_at_once(
    seeded_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A report's text files are read from S3 as it is asked for, each read
    # blocking a thread. They take the location's own threads, as the
    # media proxy's reads do, so reports asked of an endpoint that has hung
    # hold only that allowance and not a thread apiece of the executor the
    # pollers list with.
    state = seeded_client.app.state.app_state  # type: ignore[attr-defined]
    state.proxy_threads = ProxyThreads(per_location=2)
    client = state.s3.client_for("test")
    real_get = client.get_object
    answer = threading.Event()
    lock = threading.Lock()
    waiting = 0
    most = 0

    def _get(**kwargs: Any) -> Any:
        nonlocal waiting, most
        with lock:
            waiting += 1
            most = max(most, waiting)
        answer.wait(60)
        with lock:
            waiting -= 1
        return real_get(**kwargs)

    monkeypatch.setattr(client, "get_object", _get)

    report = f"/api/locations/test/cameras/lsstcam/nightly-summary/{DATE}"
    with ThreadPoolExecutor(max_workers=5) as browser:
        asked = [browser.submit(seeded_client.get, report) for _ in range(5)]
        try:
            deadline = time.monotonic() + 30
            while waiting < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            assert waiting == 2
        finally:
            answer.set()
        bodies = [f.result().json() for f in asked]
    assert [len(body["text"]) for body in bodies] == [3] * 5
    assert most == 2


def test_night_report(seeded_client: TestClient) -> None:
    resp = seeded_client.get(
        f"/api/locations/test/cameras/lsstcam/nightly-summary/{DATE}"
    )
    body = resp.json()
    assert body["exists"] is True
    by_type = {item["type"]: item for item in body["text"]}
    assert by_type["multiline"]["content"] == "hi"
    assert by_type["keyvalues"]["content"] == {"seeing": "0.8"}
    assert by_type["links"]["content"] == [{"text": "Logbook", "url": "https://x/log"}]
    plot = next(p for p in body["plots"] if p["filename"] == "elana_coverage.png")
    assert plot["group"] == "Coverage"
    # The plot's version is its ETag as the poll listed it, for its URL.
    head = boto3.client("s3", region_name="us-east-1").head_object(
        Bucket=TEST_BUCKET, Key=plot["key"]
    )
    assert plot["version"] == head["ETag"].strip('"') != ""


def test_night_report_backfills_unindexed_date(seeded_client: TestClient) -> None:
    # The report seeded below can then only reach the store via the
    # on-demand backfill.
    sweep_done(seeded_client)
    # A deep-linked historical date, with an old-format (object) report, that
    # the sweep never indexed. The night-report handler must backfill it.
    other = "2025-08-23"
    boto3.client("s3", region_name="us-east-1").put_object(
        Bucket=TEST_BUCKET,
        Key=f"lsstcam/{other}/night_report/auxtel_night_report_{other}_md.json",
        Body=json.dumps({"text_010": "started at seqNum 94"}).encode(),
    )
    resp = seeded_client.get(
        f"/api/locations/test/cameras/lsstcam/nightly-summary/{other}"
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["exists"] is True
    # Old object format converted to a multiline item keyed by the map key.
    assert body["text"][0]["type"] == "multiline"
    assert body["text"][0]["title"] == "Efficiency"
    assert body["text"][0]["content"] == "started at seqNum 94"


def test_night_report_absent_after_backfill(seeded_client: TestClient) -> None:
    # A date with no report stays exists=False after the (empty) backfill scan.
    resp = seeded_client.get(
        "/api/locations/test/cameras/lsstcam/nightly-summary/2025-09-09"
    )
    assert resp.status_code == 200
    assert resp.json()["exists"] is False


def test_night_report_plot_streams_object(seeded_client: TestClient) -> None:
    # The plot key is fully known, so the dedicated route GETs it directly
    # (no prefix listing) and streams it back.
    resp = seeded_client.get(
        f"/api/locations/test/cameras/lsstcam/nightly-summary/{DATE}"
        "/plot/Coverage/elana_coverage.png"
    )
    assert resp.status_code == 200
    assert resp.content == b"x"
    assert "Cache-Control" in resp.headers
    assert (
        resp.headers["Content-Disposition"] == 'inline; filename="elana_coverage.png"'
    )


def test_night_report_plot_404_when_missing(seeded_client: TestClient) -> None:
    resp = seeded_client.get(
        f"/api/locations/test/cameras/lsstcam/nightly-summary/{DATE}"
        "/plot/Coverage/nope.png"
    )
    assert resp.status_code == 404


def test_proxy_streams_object(seeded_client: TestClient) -> None:
    # The seeded object (a.png) does NOT follow the filename convention, so
    # the proxy's direct-key GET misses and it falls back to listing the seq
    # prefix. This exercises the fallback path and confirms it still serves
    # correctly.
    resp = seeded_client.get(
        f"/api/locations/test/cameras/lsstcam/channels/witness_detector/{DATE}/000001/image.png"
    )
    assert resp.status_code == 200
    assert resp.content == b"x"
    # Kept for an hour, and by the user's own browser only: the media is
    # behind the login, so no cache shared between users may store it.
    assert resp.headers["Cache-Control"] == (
        "private, max-age=3600, stale-while-revalidate=86400"
    )
    # The object's length is declared, so a server won't end a body that
    # stops short of it as if it were whole.
    assert resp.headers["Content-Length"] == "1"
    # The download name is the canonical convention name regardless of the real
    # key, so saved files identify camera/channel/date/seq.
    assert (
        resp.headers["Content-Disposition"]
        == f'inline; filename="lsstcam_witness_detector_{DATE}_000001.png"'
    )
    # The seeded object has no stored ContentType (moto defaults it to a
    # generic octet-stream), which would make a browser download rather than
    # render it. The proxy guesses image/png from the .png name so it opens
    # inline.
    assert resp.headers["Content-Type"] == "image/png"


def test_proxy_fast_path_skips_listing(
    seeded_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A convention-named object is served by a direct GET without any LIST.
    # We seed the convention key into the already-mocked bucket, then make
    # _resolve_key explode so any fallback to listing fails the test.
    import lsst.ts.rubintv.api.proxy as proxy

    s3 = boto3.client("s3", region_name="us-east-1")
    conv_key = (
        f"lsstcam/{DATE}/witness_detector/000003/"
        f"lsstcam_witness_detector_{DATE}_000003.png"
    )
    s3.put_object(Bucket=TEST_BUCKET, Key=conv_key, Body=b"direct")

    def _no_list(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("fast path must not list the prefix")

    monkeypatch.setattr(proxy, "_resolve_key", _no_list)

    resp = seeded_client.get(
        f"/api/locations/test/cameras/lsstcam/channels/witness_detector/{DATE}/000003/image.png"
    )
    assert resp.status_code == 200
    assert resp.content == b"direct"


def test_proxy_404_when_seq_missing(seeded_client: TestClient) -> None:
    resp = seeded_client.get(
        f"/api/locations/test/cameras/lsstcam/channels/witness_detector/{DATE}/999999/image.png"
    )
    assert resp.status_code == 404


def test_proxy_etag_revalidation_304_on_fallback_path(
    seeded_client: TestClient,
) -> None:
    # The seeded a.png is non-convention, so this exercises the listed-key GET:
    # a matching If-None-Match comes back as 304 with no body.
    url = (
        f"/api/locations/test/cameras/lsstcam/channels/witness_detector/"
        f"{DATE}/000001/image.png"
    )
    first = seeded_client.get(url)
    etag = first.headers["ETag"]
    assert etag
    resp = seeded_client.get(url, headers={"If-None-Match": etag})
    assert resp.status_code == 304
    assert resp.content == b""


def test_proxy_etag_revalidation_304_on_fast_path(
    seeded_client: TestClient,
) -> None:
    # A convention-named object revalidates on the direct-key GET (no LIST).
    s3 = boto3.client("s3", region_name="us-east-1")
    conv_key = (
        f"lsstcam/{DATE}/witness_detector/000004/"
        f"lsstcam_witness_detector_{DATE}_000004.png"
    )
    s3.put_object(Bucket=TEST_BUCKET, Key=conv_key, Body=b"direct")
    url = (
        f"/api/locations/test/cameras/lsstcam/channels/witness_detector/"
        f"{DATE}/000004/image.png"
    )
    etag = seeded_client.get(url).headers["ETag"]
    resp = seeded_client.get(url, headers={"If-None-Match": etag})
    assert resp.status_code == 304


def test_proxy_range_request_returns_partial_content(
    seeded_client: TestClient,
) -> None:
    s3 = boto3.client("s3", region_name="us-east-1")
    conv_key = (
        f"lsstcam/{DATE}/witness_detector/000005/"
        f"lsstcam_witness_detector_{DATE}_000005.mp4"
    )
    s3.put_object(Bucket=TEST_BUCKET, Key=conv_key, Body=b"0123456789")
    resp = seeded_client.get(
        f"/api/locations/test/cameras/lsstcam/channels/witness_detector/"
        f"{DATE}/000005/video.mp4",
        headers={"Range": "bytes=0-3"},
    )
    assert resp.status_code == 206
    assert resp.content == b"0123"
    assert resp.headers["Content-Range"] == "bytes 0-3/10"
    # The length of the part, not of the object.
    assert resp.headers["Content-Length"] == "4"


class _BreakingBody:
    """An S3 body whose read breaks after ``keep`` bytes, as botocore's does
    when the connection drops mid-stream (ResponseStreamingError wrapping
    urllib3's IncompleteRead)."""

    def __init__(self, real: Any, keep: int) -> None:
        self._real = real
        self._keep = keep
        self.closed = False

    def iter_chunks(self, chunk_size: int = 1024) -> Iterator[bytes]:
        from botocore.exceptions import ResponseStreamingError

        yield self._real.read(self._keep)
        raise ResponseStreamingError(error="Connection broken: IncompleteRead")

    def close(self) -> None:
        self.closed = True
        self._real.close()


def _break_first_get(
    seeded_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    keep: int,
    resume_error: Exception | None = None,
) -> tuple[list[dict[str, Any]], list[_BreakingBody]]:
    """Make the proxy's first GET return a body that breaks after ``keep``
    bytes; later GETs (the resumes) hit moto, or raise ``resume_error``.
    Returns the recorded GET kwargs and the breaking bodies handed out."""
    state = seeded_client.app.state.app_state  # type: ignore[attr-defined]
    client = state.s3.client_for("test")
    real_get = client.get_object
    calls: list[dict[str, Any]] = []
    broken: list[_BreakingBody] = []

    def _get(**kwargs: Any) -> Any:
        calls.append(kwargs)
        if len(calls) > 1 and resume_error is not None:
            raise resume_error
        obj = real_get(**kwargs)
        if len(calls) == 1:
            obj["Body"] = _BreakingBody(obj["Body"], keep)
            broken.append(obj["Body"])
        return obj

    monkeypatch.setattr(client, "get_object", _get)
    return calls, broken


def _seed_movie(seq: str, data: bytes) -> None:
    s3 = boto3.client("s3", region_name="us-east-1")
    s3.put_object(
        Bucket=TEST_BUCKET,
        Key=(
            f"lsstcam/{DATE}/witness_detector/{seq}/"
            f"lsstcam_witness_detector_{DATE}_{seq}.mp4"
        ),
        Body=data,
    )


def test_proxy_resumes_a_stream_that_breaks_mid_body(
    seeded_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The S3 read breaks after 4 bytes. Raising would end the response early
    # but cleanly (BaseHTTPMiddleware), handing the client a truncated file;
    # instead the proxy fetches the rest from that offset, pinned to the ETag.
    _seed_movie("000006", b"0123456789")
    calls, broken = _break_first_get(seeded_client, monkeypatch, keep=4)
    resp = seeded_client.get(
        f"/api/locations/test/cameras/lsstcam/channels/witness_detector/"
        f"{DATE}/000006/video.mp4"
    )
    assert resp.status_code == 200
    assert resp.content == b"0123456789"
    assert len(calls) == 2
    assert calls[1]["Range"] == "bytes=4-9"
    assert calls[1]["IfMatch"]
    assert broken[0].closed


def test_proxy_resumes_a_broken_range_within_the_range(
    seeded_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A range stream resumes inside the requested range, not from the start
    # of the object.
    _seed_movie("000007", b"0123456789")
    calls, _ = _break_first_get(seeded_client, monkeypatch, keep=2)
    resp = seeded_client.get(
        f"/api/locations/test/cameras/lsstcam/channels/witness_detector/"
        f"{DATE}/000007/video.mp4",
        headers={"Range": "bytes=3-7"},
    )
    assert resp.status_code == 206
    assert resp.content == b"34567"
    assert calls[1]["Range"] == "bytes=5-7"


def test_proxy_aborts_a_stream_it_cannot_resume_without_a_traceback(
    seeded_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The resume fails (here the object changed: IfMatch -> 412). The proxy
    # raises ResponseAborted, which the correlation middleware swallows once
    # the response is under way — TestClient re-raises server exceptions, so
    # reaching the asserts proves nothing escapes to log a traceback. The
    # response is left unfinished, so a server cuts the connection rather
    # than pass the 4 bytes off as the whole file. A TestClient can't show
    # that (test_ops checks the ASGI messages): before starlette 1.9 it
    # buffered the body and read an unfinished response back empty; from 1.9
    # it streams the body, so it returns the 4 bytes that were sent. The
    # headers had already promised all 10, so the 4 can't be taken for the
    # whole file by anything that counts them.
    from botocore.exceptions import ClientError

    _seed_movie("000008", b"0123456789")
    changed = ClientError({"Error": {"Code": "PreconditionFailed"}}, "GetObject")
    calls, broken = _break_first_get(
        seeded_client, monkeypatch, keep=4, resume_error=changed
    )
    resp = seeded_client.get(
        f"/api/locations/test/cameras/lsstcam/channels/witness_detector/"
        f"{DATE}/000008/video.mp4"
    )
    assert resp.content in (b"", b"0123")
    assert resp.headers["Content-Length"] == "10"
    assert len(calls) == 2
    assert broken[0].closed


class _ResumeClient:
    """Stands in for the S3 client on a resume: each GET raises ``error``
    or hands back the rest of ``data`` in a body that breaks after one
    byte."""

    def __init__(self, data: bytes, error: Exception | None = None) -> None:
        self._data = data
        self._error = error
        self.ranges: list[str] = []

    def get_object(self, **kwargs: Any) -> dict[str, Any]:
        self.ranges.append(kwargs["Range"])
        if self._error is not None:
            raise self._error
        first = int(kwargs["Range"].split("=")[1].split("-")[0])
        return {"Body": _BreakingBody(io.BytesIO(self._data[first:]), keep=1)}


def _stream(client: _ResumeClient, data: bytes, keep: int, sent: list[bytes]) -> None:
    """Iterate the proxy's body stream over ``data`` (breaking after
    ``keep`` bytes) into ``sent`` until it ends or aborts."""
    from lsst.ts.rubintv.api.proxy import _iter_body

    obj: Any = {
        "Body": _BreakingBody(io.BytesIO(data), keep=keep),
        "ContentLength": len(data),
        "ETag": '"etag"',
    }
    try:
        for chunk in _iter_body(client, "bucket", "key", obj):  # type: ignore[arg-type]
            sent.append(chunk)
    finally:
        assert obj["Body"].closed


def test_iter_body_aborts_when_the_object_changed() -> None:
    from botocore.exceptions import ClientError
    from lsst.ts.rubintv.middleware import ResponseAborted

    changed = ClientError({"Error": {"Code": "PreconditionFailed"}}, "GetObject")
    client = _ResumeClient(b"0123456789", error=changed)
    sent: list[bytes] = []
    with pytest.raises(ResponseAborted):
        _stream(client, b"0123456789", keep=4, sent=sent)
    assert b"".join(sent) == b"0123"
    assert client.ranges == ["bytes=4-9"]


def test_iter_body_aborts_once_its_resumes_run_out() -> None:
    # Every resumed body breaks again after a byte: two resumes, then abort.
    from lsst.ts.rubintv.middleware import ResponseAborted

    client = _ResumeClient(b"0123456789")
    sent: list[bytes] = []
    with pytest.raises(ResponseAborted):
        _stream(client, b"0123456789", keep=4, sent=sent)
    # 4 bytes, then one from each resume before it broke again.
    assert b"".join(sent) == b"012345"
    assert client.ranges == ["bytes=4-9", "bytes=5-9"]


def test_proxy_unsatisfiable_range_returns_416(seeded_client: TestClient) -> None:
    # A Range past EOF must clamp to 416, not surface as an opaque 502.
    s3 = boto3.client("s3", region_name="us-east-1")
    conv_key = (
        f"lsstcam/{DATE}/witness_detector/000005/"
        f"lsstcam_witness_detector_{DATE}_000005.mp4"
    )
    s3.put_object(Bucket=TEST_BUCKET, Key=conv_key, Body=b"0123456789")
    resp = seeded_client.get(
        f"/api/locations/test/cameras/lsstcam/channels/witness_detector/"
        f"{DATE}/000005/video.mp4",
        headers={"Range": "bytes=9999-10000"},
    )
    assert resp.status_code == 416


def test_proxy_rejects_unsafe_seq_segment(seeded_client: TestClient) -> None:
    # A seq segment carrying a quote (header-injection attempt) reaches the
    # handler and is rejected 422 before any S3 key or Content-Disposition is
    # built. (A "/"-bearing traversal is already stopped earlier by routing.)
    resp = seeded_client.get(
        f"/api/locations/test/cameras/lsstcam/channels/witness_detector/"
        f"{DATE}/0%2200/x.jpg"
    )
    assert resp.status_code == 422


def test_proxy_rejects_a_segment_ending_in_a_newline(
    seeded_client: TestClient,
) -> None:
    # "$" in a pattern also matches before a final newline, so the allow-list
    # has to match the whole segment for a control character to stay out of
    # the key and the headers.
    base = "/api/locations/test/cameras/lsstcam"
    for path in (
        f"channels/witness_detector%0A/{DATE}/000001/a.png",
        f"channels/witness_detector/{DATE}/000001%0A/a.png",
        f"channels/witness_detector/{DATE}/000001/a.png%0A",
        f"nightly-summary/{DATE}/plot/Coverage%0A/x.png",
    ):
        resp = seeded_client.get(f"{base}/{path}")
        assert resp.status_code == 422, path


def test_night_report_plot_rejects_unsafe_segment(seeded_client: TestClient) -> None:
    # group flows into the S3 key directly; a quote-bearing group is 422.
    resp = seeded_client.get(
        f"/api/locations/test/cameras/lsstcam/nightly-summary/{DATE}"
        "/plot/gr%22oup/x.png"
    )
    assert resp.status_code == 422


@pytest.mark.parametrize("dots", ["%2E%2E", "%2e%2e"])
def test_proxy_rejects_a_parent_directory_segment(
    seeded_client: TestClient, dots: str
) -> None:
    # ".." is made of characters real keys use, so the allow-list alone lets
    # it through, and written with escapes it reaches the handler as a
    # segment where a bare "../" is resolved away before routing. It would
    # put another prefix's object behind this one's URL.
    base = "/api/locations/test/cameras/lsstcam"
    for path, field in (
        (f"channels/{dots}/{DATE}/000001/a.png", "channel"),
        (f"channels/witness_detector/{DATE}/{dots}/a.png", "seq"),
        (f"channels/witness_detector/{DATE}/000001/{dots}", "filename"),
        (f"nightly-summary/{DATE}/plot/{dots}/x.png", "group"),
        (f"nightly-summary/{DATE}/plot/Coverage/{dots}", "filename"),
    ):
        resp = seeded_client.get(f"{base}/{path}")
        assert resp.status_code == 422, path
        assert resp.json()["detail"] == f"invalid {field}: '..'"


def test_proxy_no_extension_resolves_by_listing(
    seeded_client: TestClient,
) -> None:
    # Without an extension the convention fast path is skipped entirely; the
    # object is found by listing and the download name takes the real key's
    # extension.
    resp = seeded_client.get(
        f"/api/locations/test/cameras/lsstcam/channels/witness_detector/"
        f"{DATE}/000001/download"
    )
    assert resp.status_code == 200
    assert resp.content == b"x"
    assert (
        resp.headers["Content-Disposition"]
        == f'inline; filename="lsstcam_witness_detector_{DATE}_000001.png"'
    )


@pytest.mark.parametrize(
    "stored_name",
    [
        'weird.png"; foo=bar',  # would close the quoted name and add a parameter
        "weird.pńg",  # not Latin-1: can't be encoded into a header at all
        "weird.tar gz",
    ],
)
def test_proxy_download_name_never_takes_an_odd_extension_from_the_key(
    seeded_client: TestClient, stored_name: str
) -> None:
    # A frame found by listing is named after the key it was stored under,
    # and a key is whatever was uploaded. The name sent stays well-formed.
    s3 = boto3.client("s3", region_name="us-east-1")
    s3.put_object(
        Bucket=TEST_BUCKET,
        Key=f"lsstcam/{DATE}/witness_detector/000031/{stored_name}",
        Body=b"odd",
    )
    for filename in ("download", "image.png"):
        resp = seeded_client.get(
            f"/api/locations/test/cameras/lsstcam/channels/witness_detector/"
            f"{DATE}/000031/{filename}"
        )
        assert resp.status_code == 200
        assert resp.content == b"odd"
        assert (
            resp.headers["Content-Disposition"]
            == f'attachment; filename="lsstcam_witness_detector_{DATE}_000031.bin"'
        )


def test_proxy_serves_configured_channels_only(seeded_client: TestClient) -> None:
    # The channel is a segment of the prefix that gets listed, so a name the
    # camera doesn't define would reach any object four levels deep under
    # the camera and date: here, a night-report plot through the frame
    # route. Refused like the thumbnail of such a channel.
    base = "/api/locations/test/cameras/lsstcam/channels"
    for filename in ("elana_coverage.png", "download"):
        resp = seeded_client.get(f"{base}/night_report/{DATE}/Coverage/{filename}")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "unknown channel: night_report"
    # A per-day channel is one of the camera's, word seq and all.
    movie = seeded_client.get(f"{base}/day_movie/{DATE}/final/day_movie.mp4")
    assert movie.status_code == 200


def test_proxy_listing_stays_inside_the_seq_it_was_asked_for(
    seeded_client: TestClient,
) -> None:
    # The listing is of the seq's own directory, slash and all. Without the
    # slash seq 7 would also find what is under 70, 700 and so on, and one
    # frame would be served as another.
    s3 = boto3.client("s3", region_name="us-east-1")
    s3.put_object(
        Bucket=TEST_BUCKET,
        Key=f"lsstcam/{DATE}/witness_detector/0000070/frame.png",
        Body=b"seq seventy",
    )
    base = f"/api/locations/test/cameras/lsstcam/channels/witness_detector/{DATE}"
    # With an extension (the conventional key is tried first) and without.
    for filename in ("a.png", "download"):
        assert seeded_client.get(f"{base}/000007/{filename}").status_code == 404
        resp = seeded_client.get(f"{base}/0000070/{filename}")
        assert resp.status_code == 200
        assert resp.content == b"seq seventy"


def test_proxy_404_when_listed_key_vanishes(
    seeded_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The LIST finds a key but the GET misses (object deleted in between):
    # that's a 404, not a crash.
    import lsst.ts.rubintv.api.proxy as proxy

    monkeypatch.setattr(
        proxy, "_resolve_key", lambda *_a, **_k: "lsstcam/gone/nothing.png"
    )
    resp = seeded_client.get(
        f"/api/locations/test/cameras/lsstcam/channels/witness_detector/"
        f"{DATE}/000001/download"
    )
    assert resp.status_code == 404


def _gate_request(path: str) -> Any:
    """A bare request for calling the admin gates directly."""
    from starlette.requests import Request

    return Request({"type": "http", "method": "POST", "path": path, "headers": []})


def _record_admin_log(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[str, dict[str, Any]]]:
    """Capture the admin module's log calls as (event, fields)."""
    from lsst.ts.rubintv.api import admin

    logged: list[tuple[str, dict[str, Any]]] = []

    class Recorder:
        def __getattr__(self, level: str) -> object:
            return lambda event, **fields: logged.append((event, fields))

    monkeypatch.setattr(admin, "log", Recorder())
    return logged


def test_site_admin_gate_rejects_unlisted_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from typing import cast

    from fastapi import HTTPException
    from lsst.ts.rubintv.api.admin import is_site_admin, require_site_admin
    from lsst.ts.rubintv.config.models import Location
    from lsst.ts.rubintv.state import AppState

    logged = _record_admin_log(monkeypatch)
    req = _gate_request("/api/admin/flush-redis")
    loc = Location(name="x", title="X", bucket="b", admin_users=["alice"])
    state = cast("AppState", SimpleNamespace(models=SimpleNamespace(locations=[loc])))
    assert require_site_admin(req, state=state, x_auth_request_user="alice") == "alice"
    with pytest.raises(HTTPException) as excinfo:
        require_site_admin(req, state=state, x_auth_request_user="bob")
    assert excinfo.value.status_code == 403
    assert logged == [
        (
            "admin.denied",
            {"user": "bob", "reason": "not_admin", "path": "/api/admin/flush-redis"},
        )
    ]
    # The non-raising helper backing /admin/status agrees with the gate.
    assert is_site_admin(state, "alice") is True
    assert is_site_admin(state, "bob") is False
    assert is_site_admin(state, None) is False


def test_admin_gates_treat_an_empty_header_as_no_user(
    seeded_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The test site's admin_for is "*" (any authenticated user). An empty
    # header is not an authenticated user, so it must not ride the wildcard.
    logged = _record_admin_log(monkeypatch)
    headers = {"X-Auth-Request-User": ""}
    status = seeded_client.get("/api/admin/status", headers=headers).json()
    assert status["is_admin"] is False
    assert status["user"] is None
    resp = seeded_client.post("/api/admin/flush-redis", headers=headers)
    assert resp.status_code == 403
    ((event, fields),) = logged
    assert event == "admin.denied"
    assert fields["user"] is None
    assert fields["reason"] == "no_user"
    assert fields["path"].endswith("/api/admin/flush-redis")


class _FakeAdminRedis:
    """The two coroutines RedisInputs calls on a live connection."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.flushed = False

    async def set(self, key: str, value: str) -> None:
        self.store[key] = value

    async def flushdb(self) -> None:
        self.flushed = True

    async def aclose(self) -> None:  # called by RedisInputs.stop at shutdown
        pass


def test_admin_actions_write_through_redis(seeded_client: TestClient) -> None:
    # Enable the (normally unconfigured) Redis with a fake connection, then
    # drive the site-wide admin actions end to end.
    state = seeded_client.app.state.app_state  # type: ignore[attr-defined]
    fake = _FakeAdminRedis()
    state.redis._redis = fake  # noqa: SLF001 - test injection
    headers = {"X-Auth-Request-User": "testadmin"}

    resp = seeded_client.post(
        "/api/admin/controls/set",
        json={"key": "RUBINTV_CONTROL_AOS_PIPELINE", "value": "danish"},
        headers=headers,
    )
    assert resp.status_code == 200
    assert fake.store["RUBINTV_CONTROL_AOS_PIPELINE"] == "danish"

    # The free-form box's keys: anything in the control namespace, not just
    # the menus'.
    resp = seeded_client.post(
        "/api/admin/controls/set",
        json={"key": "RUBINTV_CONTROL_NEW_THING", "value": "ON"},
        headers=headers,
    )
    assert resp.status_code == 200
    assert fake.store["RUBINTV_CONTROL_NEW_THING"] == "ON"

    resp = seeded_client.post(
        "/api/admin/witness-detector",
        json={"key": "", "value": "203"},
        headers=headers,
    )
    assert resp.status_code == 200
    assert fake.store[state.settings.witness_detector_key] == "203"

    resp = seeded_client.post("/api/admin/flush-redis", headers=headers)
    assert resp.status_code == 200
    assert fake.flushed is True


def test_status_tells_a_redis_that_is_configured_from_one_that_answers(
    seeded_client: TestClient,
) -> None:
    # "redis_enabled" used to mean "answered once, at startup": a Redis that
    # was down then read as not configured, and one lost since as fine.
    state = seeded_client.app.state.app_state  # type: ignore[attr-defined]
    state.redis._redis = _FakeAdminRedis()  # noqa: SLF001 - test injection
    link = state.redis.link
    link.configured = True

    body = seeded_client.get("/api/admin/status").json()
    assert body["redis_enabled"] is True
    assert body["redis_connected"] is False
    redis = seeded_client.get("/api/health/status").json()["redis"]
    assert redis["configured"] is True
    assert redis["connected"] is False
    assert redis["read_age_seconds"] is None

    link.connected = True
    link.read_at = link.changed_at = time.monotonic()
    assert seeded_client.get("/api/admin/status").json()["redis_connected"] is True
    redis = seeded_client.get("/api/health/status").json()["redis"]
    assert redis["connected"] is True
    assert 0 <= redis["read_age_seconds"] < 60


def test_admin_action_503_when_redis_drops_mid_request(
    seeded_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lsst.ts.rubintv.data.redis_inputs import RedisUnavailable

    state = seeded_client.app.state.app_state  # type: ignore[attr-defined]
    state.redis._redis = _FakeAdminRedis()  # noqa: SLF001 - enables the gate

    async def _gone(_key: str, _value: str) -> None:
        raise RedisUnavailable("connection lost")

    monkeypatch.setattr(state.redis, "set_value", _gone)
    resp = seeded_client.post(
        "/api/admin/controls/set",
        json={"key": "RUBINTV_CONTROL_AOS_PIPELINE", "value": "V"},
        headers={"X-Auth-Request-User": "testadmin"},
    )
    assert resp.status_code == 503


def _record_proxy_log(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Capture the proxy module's log calls, each as its fields and event."""
    from lsst.ts.rubintv.api import proxy

    logged: list[dict[str, Any]] = []

    class Recorder:
        def __getattr__(self, level: str) -> object:
            return lambda event, **f: logged.append({"event": event, **f})

    monkeypatch.setattr(proxy, "log", Recorder())
    return logged


_S3_ENDPOINT = "https://s3.example"


@pytest.mark.parametrize(
    ("failure", "answer", "error"),
    [
        # S3 answered with an error: 502, and its code is logged.
        (
            ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject"),
            502,
            "AccessDenied",
        ),
        (ClientError({"Error": {"Code": "SlowDown"}}, "GetObject"), 502, "SlowDown"),
        # It couldn't be reached at all.
        (
            EndpointConnectionError(endpoint_url=_S3_ENDPOINT),
            502,
            "EndpointConnectionError",
        ),
        # It didn't connect, or answer, in time.
        (
            ConnectTimeoutError(endpoint_url=_S3_ENDPOINT),
            504,
            "ConnectTimeoutError",
        ),
        (ReadTimeoutError(endpoint_url=_S3_ENDPOINT), 504, "ReadTimeoutError"),
    ],
)
def test_proxy_answers_an_s3_failure_as_a_gateway_error(
    seeded_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
    answer: int,
    error: str,
) -> None:
    # A GET that fails is the bucket's fault, not the app's: 502, or 504 for
    # a timeout, with one warning line naming what S3 said. Uncaught, a
    # timeout was a 500 and a traceback for every image on a page. (The
    # test client would re-raise anything the handler let through.)
    # TestClient types .app as a bare ASGIApp; FastAPI's .state is real.
    state = seeded_client.app.state.app_state  # type: ignore[attr-defined]
    client = state.s3.client_for("test")

    def _boom(*_a: object, **_k: object) -> None:
        raise failure

    monkeypatch.setattr(client, "get_object", _boom)
    logged = _record_proxy_log(monkeypatch)
    base = "/api/locations/test/cameras/lsstcam"
    key = (
        f"lsstcam/{DATE}/witness_detector/000001/"
        f"lsstcam_witness_detector_{DATE}_000001.png"
    )
    resp = seeded_client.get(
        f"{base}/channels/witness_detector/{DATE}/000001/image.png"
    )
    assert resp.status_code == answer
    (line,) = logged
    assert line["event"] == "proxy.s3.failed"
    assert (line["call"], line["key"], line["bucket"]) == (
        "get_object",
        key,
        TEST_BUCKET,
    )
    assert (line["error"], line["status"]) == (error, answer)

    # A night-report plot is fetched the same way.
    plot = seeded_client.get(
        f"{base}/nightly-summary/{DATE}/plot/Coverage/elana_coverage.png"
    )
    assert plot.status_code == answer


def test_proxy_answers_a_failed_listing_as_a_gateway_error(
    seeded_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The listing that finds a frame by its directory went uncaught
    # whatever the failure.
    state = seeded_client.app.state.app_state  # type: ignore[attr-defined]
    client = state.s3.client_for("test")

    def _boom(*_a: object, **_k: object) -> None:
        raise ReadTimeoutError(endpoint_url=_S3_ENDPOINT)

    monkeypatch.setattr(client, "list_objects_v2", _boom)
    logged = _record_proxy_log(monkeypatch)
    resp = seeded_client.get(
        f"/api/locations/test/cameras/lsstcam/channels/witness_detector/"
        f"{DATE}/000001/image"
    )
    assert resp.status_code == 504
    (line,) = logged
    assert (line["call"], line["key"], line["error"]) == (
        "list_objects_v2",
        f"lsstcam/{DATE}/witness_detector/000001/",
        "ReadTimeoutError",
    )


def test_metadata_revalidates_by_etag(seeded_client: TestClient) -> None:
    # A table polling a date's metadata gets a bodyless 304 while the file
    # is unchanged; a date with no metadata.json has no version to offer.
    url = f"/api/locations/test/cameras/lsstcam/metadata/{DATE}"
    etag = seeded_client.get(url).headers["ETag"]
    resp = seeded_client.get(url, headers={"If-None-Match": etag})
    assert resp.status_code == 304
    assert resp.content == b""
    empty = seeded_client.get("/api/locations/test/cameras/lsstcam/metadata/2026-03-03")
    assert empty.json() == {}
    assert "ETag" not in empty.headers


def test_camera_without_channels_has_no_card_image() -> None:
    from lsst.ts.rubintv.api.data import _primary_image_path
    from lsst.ts.rubintv.config.models import Camera

    camera = Camera(name="bare", title="Bare")
    assert camera.primary_channel is None
    assert _primary_image_path(None, "test", camera) is None  # type: ignore[arg-type]


def test_night_report_skips_text_it_cannot_read(seeded_client: TestClient) -> None:
    # Tonight's report is rewritten through the night, so one text object can
    # hold partial JSON when fetched: that section is skipped, the rest of
    # the report (other text, the plots) still comes back.
    sweep_done(seeded_client)
    other = "2025-08-24"
    s3 = boto3.client("s3", region_name="us-east-1")
    base = f"lsstcam/{other}/night_report"
    good = [{"type": "multiline", "key": "s", "title": "S", "content": "ok"}]
    s3.put_object(
        Bucket=TEST_BUCKET, Key=f"{base}/good_md.json", Body=json.dumps(good).encode()
    )
    s3.put_object(Bucket=TEST_BUCKET, Key=f"{base}/torn_md.json", Body=b'[{"type": ')
    s3.put_object(Bucket=TEST_BUCKET, Key=f"{base}/Coverage/c.png", Body=b"x")
    resp = seeded_client.get(
        f"/api/locations/test/cameras/lsstcam/nightly-summary/{other}"
    )
    assert resp.status_code == 200
    body = resp.json()
    assert [item["content"] for item in body["text"]] == ["ok"]
    assert [plot["filename"] for plot in body["plots"]] == ["c.png"]


def test_night_report_plot_revalidates_and_serves_ranges(
    seeded_client: TestClient,
) -> None:
    s3 = boto3.client("s3", region_name="us-east-1")
    key = f"lsstcam/{DATE}/night_report/Coverage/range.png"
    s3.put_object(Bucket=TEST_BUCKET, Key=key, Body=b"0123456789")
    url = (
        f"/api/locations/test/cameras/lsstcam/nightly-summary/{DATE}"
        "/plot/Coverage/range.png"
    )
    etag = seeded_client.get(url).headers["ETag"]
    assert seeded_client.get(url, headers={"If-None-Match": etag}).status_code == 304
    part = seeded_client.get(url, headers={"Range": "bytes=2-5"})
    assert part.status_code == 206
    assert part.content == b"2345"


def test_proxy_keeps_a_meaningful_stored_content_type(
    seeded_client: TestClient,
) -> None:
    # The filename guess is only a fallback for objects stored as a generic
    # octet-stream; a real stored type is the producer's word and wins.
    s3 = boto3.client("s3", region_name="us-east-1")
    s3.put_object(
        Bucket=TEST_BUCKET,
        Key=(
            f"lsstcam/{DATE}/witness_detector/000009/"
            f"lsstcam_witness_detector_{DATE}_000009.png"
        ),
        Body=b"x",
        ContentType="image/webp",
    )
    resp = seeded_client.get(
        f"/api/locations/test/cameras/lsstcam/channels/witness_detector/"
        f"{DATE}/000009/image.png"
    )
    assert resp.headers["Content-Type"] == "image/webp"


def test_proxy_takes_the_type_from_the_object_not_the_url(
    seeded_client: TestClient,
) -> None:
    # The URL's extension only steers the lookup. Asking for the seeded PNG
    # as "x.html" must not have it served as a page of this app.
    resp = seeded_client.get(
        f"/api/locations/test/cameras/lsstcam/channels/witness_detector/"
        f"{DATE}/000001/x.html"
    )
    assert resp.status_code == 200
    assert resp.headers["Content-Type"] == "image/png"
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert (
        resp.headers["Content-Disposition"]
        == f'inline; filename="lsstcam_witness_detector_{DATE}_000001.png"'
    )


def test_proxy_never_serves_a_stored_page_type(seeded_client: TestClient) -> None:
    # A stored ContentType wins only when it is a media type. An object
    # stored as text/html is served by its key's extension instead.
    s3 = boto3.client("s3", region_name="us-east-1")
    s3.put_object(
        Bucket=TEST_BUCKET,
        Key=(
            f"lsstcam/{DATE}/witness_detector/000010/"
            f"lsstcam_witness_detector_{DATE}_000010.png"
        ),
        Body=b"<script>alert(1)</script>",
        ContentType="text/html; charset=utf-8",
    )
    resp = seeded_client.get(
        f"/api/locations/test/cameras/lsstcam/channels/witness_detector/"
        f"{DATE}/000010/image.png"
    )
    assert resp.headers["Content-Type"] == "image/png"
    assert resp.headers["X-Content-Type-Options"] == "nosniff"


@pytest.mark.parametrize("name", ["page.html", "page.xhtml", "feed.xml", "noext"])
def test_proxy_sends_other_kinds_of_file_as_a_download(
    seeded_client: TestClient, name: str
) -> None:
    # Whatever isn't one of the listed media types is handed over as a file
    # to save, never shown in the app's origin.
    s3 = boto3.client("s3", region_name="us-east-1")
    s3.put_object(
        Bucket=TEST_BUCKET,
        Key=f"lsstcam/{DATE}/night_report/Coverage/{name}",
        Body=b"<html><script>alert(1)</script></html>",
    )
    resp = seeded_client.get(
        f"/api/locations/test/cameras/lsstcam/nightly-summary/{DATE}"
        f"/plot/Coverage/{name}"
    )
    assert resp.status_code == 200
    assert resp.headers["Content-Type"] == "application/octet-stream"
    assert resp.headers["Content-Disposition"] == f'attachment; filename="{name}"'
    assert resp.headers["X-Content-Type-Options"] == "nosniff"


def test_proxy_serves_an_svg_with_its_scripts_switched_off(
    seeded_client: TestClient,
) -> None:
    # An SVG still shows, in an <img> or its own tab, but the policy sent
    # with it stops the browser running anything inside it. Other media
    # carry no policy (it would break the browser's own video and PDF
    # viewers).
    s3 = boto3.client("s3", region_name="us-east-1")
    s3.put_object(
        Bucket=TEST_BUCKET,
        Key=f"lsstcam/{DATE}/night_report/Coverage/plot.SVG",
        Body=b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>",
    )
    base = f"/api/locations/test/cameras/lsstcam/nightly-summary/{DATE}/plot/Coverage"
    svg = seeded_client.get(f"{base}/plot.SVG")
    assert svg.headers["Content-Type"] == "image/svg+xml"
    assert svg.headers["Content-Disposition"] == 'inline; filename="plot.SVG"'
    policy = svg.headers["Content-Security-Policy"]
    assert "default-src 'none'" in policy and "sandbox" in policy
    png = seeded_client.get(f"{base}/elana_coverage.png")
    assert png.headers["Content-Type"] == "image/png"
    assert "Content-Security-Policy" not in png.headers


def test_proxy_sends_a_gzipped_text_object_without_a_length(
    seeded_client: TestClient,
) -> None:
    # A text type is gzipped as it streams, so its length on the wire isn't
    # known when the headers go: it is the one kind of proxied object sent
    # chunked. Asked for as it is, it carries the object's length like any
    # other.
    svg = b"<svg xmlns='http://www.w3.org/2000/svg'>" + b"<g/>" * 2000 + b"</svg>"
    s3 = boto3.client("s3", region_name="us-east-1")
    s3.put_object(
        Bucket=TEST_BUCKET,
        Key=f"lsstcam/{DATE}/night_report/Coverage/big.svg",
        Body=svg,
    )
    url = (
        f"/api/locations/test/cameras/lsstcam/nightly-summary/{DATE}"
        "/plot/Coverage/big.svg"
    )
    gzipped = seeded_client.get(url, headers={"Accept-Encoding": "gzip"})
    assert gzipped.headers["Content-Encoding"] == "gzip"
    assert "Content-Length" not in gzipped.headers
    assert gzipped.content == svg
    plain = seeded_client.get(url, headers={"Accept-Encoding": "identity"})
    assert "Content-Encoding" not in plain.headers
    assert plain.headers["Content-Length"] == str(len(svg))
    assert plain.content == svg


def test_proxy_treats_a_bare_404_from_s3_as_missing(
    seeded_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Some S3 gateways report a missing key as a generic ClientError with
    # code 404 rather than NoSuchKey: that is a 404 here, not a 502.
    from botocore.exceptions import ClientError

    state = seeded_client.app.state.app_state  # type: ignore[attr-defined]
    client = state.s3.client_for("test")

    def _missing(*_a: object, **_k: object) -> None:
        raise ClientError({"Error": {"Code": "404"}}, "GetObject")

    monkeypatch.setattr(client, "get_object", _missing)
    resp = seeded_client.get(
        f"/api/locations/test/cameras/lsstcam/nightly-summary/{DATE}"
        "/plot/Coverage/elana_coverage.png"
    )
    assert resp.status_code == 404


def test_iter_body_ends_cleanly_when_the_break_follows_the_last_byte() -> None:
    # A read that fails only after the final byte has nothing left to fetch:
    # the stream ends whole, with no resume and no abort.
    client = _ResumeClient(b"0123456789")
    sent: list[bytes] = []
    _stream(client, b"0123456789", keep=10, sent=sent)
    assert b"".join(sent) == b"0123456789"
    assert client.ranges == []


def test_admin_flush_redis_503_when_redis_drops_mid_request(
    seeded_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lsst.ts.rubintv.data.redis_inputs import RedisUnavailable

    state = seeded_client.app.state.app_state  # type: ignore[attr-defined]
    state.redis._redis = _FakeAdminRedis()  # noqa: SLF001 - enables the gate

    async def _gone() -> None:
        raise RedisUnavailable("connection lost")

    monkeypatch.setattr(state.redis, "flushdb", _gone)
    resp = seeded_client.post(
        "/api/admin/flush-redis", headers={"X-Auth-Request-User": "testadmin"}
    )
    assert resp.status_code == 503
