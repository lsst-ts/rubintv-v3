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

"""The guide's REST surface, with and without a ConsDB configured."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import boto3
import pytest
from lsst.ts.rubintv.app import create_app
from lsst.ts.rubintv.config.settings import Settings
from lsst.ts.rubintv.data import consdb
from lsst.ts.rubintv.data.consdb import QueryResult
from moto import mock_aws
from pydantic import ValidationError

from tests.conftest import CONFIG_PATH, TEST_BUCKET, PrefixedTestClient
from tests.test_guide import COLUMNS, FakeConsDb, row

# A site admin of the test site, by the header the app reads the user from.
# Both names: this branch reads X-Auth-User and tickets/DM-55435 has moved
# to Gafaelfawr's X-Auth-Request-User, which this will be merged with.
ADMIN = {"X-Auth-User": "testadmin", "X-Auth-Request-User": "testadmin"}


@contextmanager
def run_app(**overrides: object) -> Iterator[PrefixedTestClient]:
    # _env_file=None: a developer's .env (a ConsDB URL, a Zephyr token) must
    # not reach these apps.
    settings = Settings(
        _env_file=None,
        models_path=CONFIG_PATH,
        site="test",
        poll_interval_seconds=0.05,
        cache_dir=None,
        **overrides,  # type: ignore[arg-type]
    )
    with mock_aws():
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket=TEST_BUCKET)
        with PrefixedTestClient(create_app(settings)) as client:
            yield client


def test_guide_is_disabled_without_a_consdb_url() -> None:
    with run_app() as app:
        cfg = app.get("/api/guide").json()
        assert cfg["enabled"] is False and cfg["instruments"] == []
        assert cfg["error"] is None  # never configured, which is no error
        assert app.get("/api/guide/status").json() == []
        assert app.post("/api/guide/rebuild", headers=ADMIN).status_code == 404
        assert cfg["day_start_utc_hour"] == 12
        assert app.get("/api/guide/lsstcam/blocks").status_code == 404
        names = app.get("/api/guide/programs").json()
        assert names["source"] == "snapshot" and "BLOCK-T750" in names["names"]
        # The interim names for plain BLOCK-123 programs, until Jira's arrive.
        assert names["names"]["BLOCK-365"].startswith("Generic survey imaging")
        assert names["aliases"]["BLOCK-487"] == "BLOCK-T487"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('["lsstcam","latiss"]', ["lsstcam", "latiss"]),  # as Phalanx sets it
        ("lsstcam,latiss", ["lsstcam", "latiss"]),
        ("lsstcam", ["lsstcam"]),
        (" LSSTCam , latiss, ", ["lsstcam", "latiss"]),
        ('["LSSTCam"]', ["lsstcam"]),
        ("", []),
        # Not a list the guide can use, but not a reason to stop here: the
        # pieces go on as names, for the guide to refuse.
        ('["lsstcam", "latiss"', ['["lsstcam"', '"latiss"']),
        ('{"lsstcam": 1}', ['{"lsstcam": 1}']),
    ],
)
def test_the_instrument_list_is_read_as_json_or_comma_separated(
    raw: str, expected: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RUBINTV_GUIDE_INSTRUMENTS", raw)
    settings = Settings(_env_file=None, site="test")
    assert settings.guide_instruments == expected


def test_the_instrument_list_defaults_to_lsstcam_and_takes_a_list() -> None:
    assert Settings(_env_file=None, site="test").guide_instruments == ["lsstcam"]
    given = Settings(_env_file=None, site="test", guide_instruments=["LATISS "])
    assert given.guide_instruments == ["latiss"]
    assert given.guide_setting_error is None


@pytest.mark.parametrize(
    ("name", "raw", "field", "default"),
    [
        ("RUBINTV_GUIDE_PAGE_SIZE", "50k", "guide_page_size", 50000),
        ("RUBINTV_GUIDE_PAGE_SIZE", "", "guide_page_size", 50000),
        ("RUBINTV_GUIDE_PAGE_SIZE", "2.5", "guide_page_size", 50000),
        (
            "RUBINTV_GUIDE_POLL_INTERVAL_SECONDS",
            "1m",
            "guide_poll_interval_seconds",
            60.0,
        ),
        ("RUBINTV_GUIDE_MAX_GAP_MINUTES", "15 min", "guide_max_gap_minutes", 15.0),
        (
            "RUBINTV_BLOCK_NAMES_REFRESH_SECONDS",
            "daily",
            "block_names_refresh_seconds",
            86400.0,
        ),
    ],
)
def test_a_guide_setting_that_cannot_be_read_is_set_aside_and_reported(
    name: str, raw: str, field: str, default: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Text where a number belongs is refused as the settings are read,
    # which for the app is as it is imported. For a guide setting that is
    # kept, with the name and the value, for the guide to be left off.
    monkeypatch.setenv(name, raw)
    settings = Settings(_env_file=None, site="test")
    assert getattr(settings, field) == default
    assert settings.guide_setting_error is not None
    assert settings.guide_setting_error.startswith(f"{field}={raw!r}: ")


def test_every_unreadable_guide_setting_is_reported() -> None:
    settings = Settings(
        _env_file=None,
        site="test",
        guide_page_size="50k",
        guide_instruments=5,
        guide_since="2025-06-01",
    )
    error = settings.guide_setting_error
    assert error is not None
    assert "guide_page_size='50k': " in error and "guide_instruments=5: " in error
    # What could be read is kept.
    assert settings.guide_since == "2025-06-01"
    assert settings.guide_instruments == ["lsstcam"]


def test_an_unreadable_setting_of_anything_else_still_stops_the_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Only the guide is optional. A poll interval the app can't read is
    # refused as before, and a guide setting beside it does not hide that.
    monkeypatch.setenv("RUBINTV_POLL_INTERVAL_SECONDS", "fast")
    with pytest.raises(ValidationError, match="poll_interval_seconds"):
        Settings(_env_file=None, site="test")
    monkeypatch.setenv("RUBINTV_GUIDE_PAGE_SIZE", "50k")
    with pytest.raises(ValidationError, match="poll_interval_seconds"):
        Settings(_env_file=None, site="test")


@pytest.mark.parametrize(
    ("env", "reason"),
    [
        ({"RUBINTV_GUIDE_INSTRUMENTS": '["lsst cam"]'}, "instrument name"),
        ({"RUBINTV_GUIDE_INSTRUMENTS": '["lsstcam", "latiss"'}, "instrument name"),
        ({"RUBINTV_GUIDE_INSTRUMENTS": ""}, "no guide instrument"),
        ({"RUBINTV_GUIDE_SINCE": "2025/04/01"}, "start day: '2025/04/01'"),
        ({"RUBINTV_GUIDE_PAGE_SIZE": "0"}, "page size"),
        ({"RUBINTV_GUIDE_POLL_INTERVAL_SECONDS": "0"}, "poll interval"),
        ({"RUBINTV_GUIDE_MAX_GAP_MINUTES": "inf"}, "infinity"),
        # Text where a number belongs: refused as the settings are read.
        ({"RUBINTV_GUIDE_PAGE_SIZE": "50k"}, "guide_page_size='50k'"),
        (
            {"RUBINTV_GUIDE_POLL_INTERVAL_SECONDS": "1m"},
            "guide_poll_interval_seconds='1m'",
        ),
        ({"RUBINTV_GUIDE_MAX_GAP_MINUTES": ""}, "guide_max_gap_minutes=''"),
        (
            {"RUBINTV_BLOCK_NAMES_REFRESH_SECONDS": "daily"},
            "block_names_refresh_seconds='daily'",
        ),
        # No pause between requests to Zephyr and Jira, or none ever due.
        ({"RUBINTV_BLOCK_NAMES_REFRESH_SECONDS": "0"}, "refresh interval: 0.0"),
        ({"RUBINTV_BLOCK_NAMES_REFRESH_SECONDS": "inf"}, "refresh interval: inf"),
    ],
)
def test_a_guide_setting_that_cannot_be_used_turns_off_the_guide_not_the_app(
    env: dict[str, str], reason: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each of these once stopped the app as it started (the instrument list
    # that is not JSON, as the settings were read), so the pod restarted in
    # a loop and every camera page was down over an optional one.
    errors: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        "lsst.ts.rubintv.app.log.error", lambda event, **kw: errors.append((event, kw))
    )
    queries: list[str] = []

    def no_rows(self: consdb.ConsDbClient, sql: str) -> QueryResult:
        queries.append(sql)
        return QueryResult(COLUMNS, [])

    monkeypatch.setattr(consdb.ConsDbClient, "query_sync", no_rows)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    with run_app(consdb_url="http://consdb.test/consdb/query") as app:
        # The lifespan ran, so the app is up; only the guide is missing.
        assert app.get("/api/health/live").status_code == 200
        cfg = app.get("/api/guide").json()
        assert cfg["enabled"] is False and cfg["instruments"] == []
        # The page is told why, to say the guide is off by mistake.
        assert reason in cfg["error"]
        assert app.get("/api/guide/lsstcam/blocks").status_code == 404
        assert app.get("/api/guide/programs").status_code == 200
        # The names are still served, refreshed at an interval that works.
        assert app.app.state.app_state.block_names._interval == 86400.0  # type: ignore[attr-defined]

    disabled = [kw for event, kw in errors if event == "guide.disabled"]
    assert len(disabled) == 1
    assert disabled[0]["reason"] == f"unusable guide setting: {cfg['error']}"
    assert queries == []


def test_two_unusable_guide_settings_are_both_given_as_the_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # One the settings could not read, one the app refuses: correcting the
    # first alone would only bring up the second at the next restart.
    monkeypatch.setenv("RUBINTV_GUIDE_PAGE_SIZE", "50k")
    monkeypatch.setenv("RUBINTV_BLOCK_NAMES_REFRESH_SECONDS", "0")
    with run_app(consdb_url="http://consdb.test/consdb/query") as app:
        error = app.get("/api/guide").json()["error"]
    assert "guide_page_size='50k'" in error
    assert "invalid block names refresh interval: 0.0" in error


@pytest.mark.parametrize(
    ("env", "ignored"),
    [
        ({"RUBINTV_GUIDE_PAGE_SIZE": "50k"}, "guide_page_size='50k'"),
        ({"RUBINTV_BLOCK_NAMES_REFRESH_SECONDS": "-1"}, "refresh interval: -1.0"),
    ],
)
def test_an_unusable_guide_setting_without_a_consdb_is_only_noted(
    env: dict[str, str], ignored: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No guide was asked for, so none is off by mistake: the page stays
    # hidden, as for any deployment without a ConsDB, and the log says
    # which setting was passed over.
    warnings: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        "lsst.ts.rubintv.app.log.warning",
        lambda event, **kw: warnings.append((event, kw)),
    )
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    with run_app() as app:
        cfg = app.get("/api/guide").json()
        assert cfg["enabled"] is False and cfg["error"] is None
        assert app.app.state.app_state.block_names._interval == 86400.0  # type: ignore[attr-defined]

    noted = [kw for event, kw in warnings if event == "guide.disabled"]
    assert len(noted) == 1 and noted[0]["reason"] == "no consdb_url configured"
    assert ignored in str(noted[0]["ignored"])


def test_blocks_are_served_once_the_sweep_completes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rows = [
        row(1, "BLOCK-T1", 0),
        row(2, "BLOCK-T1", 1),
        row(3, "BLOCK-T2", 40),
        row(1, "BLOCK-T2", 41, day_obs=20250412),  # over the rollover
    ]
    # Each instrument reads in its own task, querying from a thread, so the
    # two instruments' queries arrive in any order: each has its own ConsDB.
    fakes = {"cdb_lsstcam.": FakeConsDb(rows), "cdb_latiss.": FakeConsDb([])}

    def fake_query(self: consdb.ConsDbClient, sql: str) -> QueryResult:
        (fake,) = (f for schema, f in fakes.items() if schema in sql)
        return fake.query_sync(sql)

    monkeypatch.setattr(consdb.ConsDbClient, "query_sync", fake_query)
    token = tmp_path / "token"
    token.write_text("secret\n")

    with run_app(
        consdb_url="http://consdb.test/consdb/query",
        consdb_token_file=token,
        guide_instruments=["lsstcam", "latiss"],
        guide_poll_interval_seconds=3600,
    ) as app:
        cfg = app.get("/api/guide").json()
        assert cfg["enabled"] and cfg["error"] is None
        assert [i["name"] for i in cfg["instruments"]] == ["lsstcam", "latiss"]
        lsstcam = cfg["instruments"][0]
        # The test site's one location carries an lsstcam camera.
        assert lsstcam["location"] == "test" and lsstcam["camera"] == "lsstcam"
        assert "{dayObs}" in lsstcam["image_viewer_link"]
        # ConsDB's latiss is RubinTV's auxtel camera.
        latiss = cfg["instruments"][1]
        assert (latiss["location"], latiss["camera"]) == ("test", "auxtel")

        # Generous: the loop leaves as soon as the sweep is done, and the
        # Jenkins box is slow.
        deadline = time.monotonic() + 30
        while True:
            body = app.get("/api/guide/lsstcam/blocks").json()
            if not body["loading"] or time.monotonic() > deadline:
                break
            time.sleep(0.05)

        assert body["loading"] is False and body["error"] is None
        assert [
            (b["program"], b["seq_num_0"], b["seq_num_1"]) for b in body["blocks"]
        ] == [
            ("BLOCK-T1", 1, 2),
            ("BLOCK-T2", 3, 1),
        ]
        assert body["blocks"][0]["begin"].endswith("Z")
        assert body["blocks"][0]["day_obs"] == 20250411
        # Only a block over the rollover lists its range on each night.
        assert body["blocks"][0]["nights"] == []
        assert body["blocks"][1]["nights"] == [
            {"day_obs": 20250411, "seq_num_0": 3, "seq_num_1": 3},
            {"day_obs": 20250412, "seq_num_0": 1, "seq_num_1": 1},
        ]
        assert body["exposures"] == 4
        # When ConsDB was last read, and when that last changed anything.
        assert body["checked_at"] and body["updated_at"]
        assert "last_exposure_id" not in body  # nothing is carried on from
        assert app.get("/api/guide/latiss/blocks").status_code == 200
        assert app.get("/api/guide/nope/blocks").status_code == 404

        # Each instrument's state, for the Status page: the guide's own
        # page can't show that it is alive and current.
        status = app.get("/api/guide/status").json()
        assert [g["instrument"] for g in status] == ["lsstcam", "latiss"]
        assert status[0] == {
            "instrument": "lsstcam",
            "running": True,
            "loading": False,
            "checked_at": body["checked_at"],
            "updated_at": body["updated_at"],
            "swept_at": status[0]["swept_at"],
            "blocks": 2,
            "exposures": 4,
            "error": None,
        }
        assert status[0]["swept_at"] is not None

        # An admin can have it read again; nobody else can.
        swept = status[0]["swept_at"]
        assert app.post("/api/guide/rebuild").status_code == 403
        reply = app.post("/api/guide/rebuild", headers=ADMIN)
        assert reply.status_code == 200 and reply.json()["ok"] is True
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            again = app.get("/api/guide/status").json()[0]
            if again["swept_at"] != swept:
                break
            time.sleep(0.05)
        assert again["swept_at"] != swept and again["blocks"] == 2
    # Each instrument was asked for from its own schema.
    assert fakes["cdb_lsstcam."].queries and fakes["cdb_latiss."].queries


def test_an_instrument_with_no_camera_is_served_without_links(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ConsDB's lsstcomcam has no RubinTV camera of that name (nor an alias),
    # so its blocks are served but there is no camera page to link them to.
    empty = FakeConsDb([])

    def fake_query(self: consdb.ConsDbClient, sql: str) -> QueryResult:
        return empty.query_sync(sql)

    monkeypatch.setattr(consdb.ConsDbClient, "query_sync", fake_query)

    with run_app(
        consdb_url="http://consdb.test/consdb/query",
        guide_instruments=["lsstcam", "lsstcomcam"],
        guide_poll_interval_seconds=3600,
    ) as app:
        instruments = app.get("/api/guide").json()["instruments"]
        assert instruments[1] == {
            "name": "lsstcomcam",
            "location": None,
            "camera": None,
            "image_viewer_link": None,
            "quicklook_viewer_link": None,
        }
        assert instruments[0]["camera"] == "lsstcam"
        assert app.get("/api/guide/lsstcomcam/blocks").status_code == 200
