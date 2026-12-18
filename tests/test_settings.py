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

"""Settings normalisation, esp. the RAPID_ANALYSIS_LOCATION site alias.

The Rapid Analysis environment sets ``RAPID_ANALYSIS_LOCATION`` to its own
codes (``BTS``/``TTS``/``SUMMIT``/``USDF``); the config keys sites by the
internal names (``base``/``tucson``/``summit``/``usdf-k8s``). ``Settings``
translates at the boundary so a ``USDF`` pod doesn't crash on startup with
``unknown site 'USDF'`` when the loader filters ``bucket_configurations``.
"""

from __future__ import annotations

from pathlib import Path

import lsst.ts.rubintv.models as models_pkg
import pytest
from lsst.ts.rubintv.app import create_app
from lsst.ts.rubintv.config.loader import load_models
from lsst.ts.rubintv.config.settings import Settings, get_settings
from pydantic import ValidationError

CONFIG_PATH = Path(models_pkg.__file__).parent / "models_data.yaml"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("BTS", "base"),
        ("TTS", "tucson"),
        ("SUMMIT", "summit"),
        ("USDF", "usdf-k8s"),
    ],
)
def test_rapid_analysis_codes_map_to_internal_site(
    raw: str, expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Via the RAPID_ANALYSIS_LOCATION env alias (the deployed path)...
    monkeypatch.setenv("RAPID_ANALYSIS_LOCATION", raw)
    assert Settings(_env_file=None).site == expected
    # ...and via the field name (the path tests use).
    assert Settings(site=raw).site == expected


@pytest.mark.parametrize("site", ["usdf-k8s", "summit", "base", "local", "gha", "test"])
def test_internal_site_names_pass_through(site: str) -> None:
    assert Settings(site=site).site == site


def test_a_missing_site_stops_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    # No default: a pod whose environment names no site must not start as
    # some other one, with that site's buckets and admins. The error names
    # the variable to set, and none of the settings that were supplied: it
    # ends up in the pod's log.
    monkeypatch.setenv("RA_REDIS_HOST", "redis.example")
    monkeypatch.setenv("RA_REDIS_PASSWORD", "not-for-the-log")
    with pytest.raises(ValidationError, match="RAPID_ANALYSIS_LOCATION") as excinfo:
        Settings(_env_file=None)
    assert "not-for-the-log" not in str(excinfo.value)
    get_settings.cache_clear()
    try:
        with pytest.raises(ValidationError, match="RAPID_ANALYSIS_LOCATION"):
            create_app()
    finally:
        get_settings.cache_clear()


def test_the_site_is_also_read_from_its_prefixed_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RUBINTV_SITE", "summit")
    assert Settings(_env_file=None).site == "summit"


def test_usdf_pod_loads_its_locations_without_crashing() -> None:
    # Regression: RAPID_ANALYSIS_LOCATION=USDF once reached the loader raw and
    # raised ConfigError("unknown site 'USDF'"), borking startup.
    site = Settings(site="USDF").site
    models = load_models(CONFIG_PATH, site=site)
    assert {loc.name for loc in models.locations} == {
        "summit-usdf",
        "usdf",
        "base-usdf",
        "tucson-usdf",
    }


def test_redis_url_is_built_from_the_chart_ra_redis_parts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The Phalanx chart passes host + secret password separately (the names
    # the previous app read), not a URL; without this Redis stayed disabled.
    monkeypatch.setenv("RA_REDIS_HOST", "redis-service.rapid-analysis.svc")
    assert (
        Settings(_env_file=None, site="test").redis_url
        == "redis://redis-service.rapid-analysis.svc:6379"
    )
    monkeypatch.setenv("RA_REDIS_PASSWORD", "p@ss/w:rd")
    monkeypatch.setenv("RA_REDIS_PORT", "6380")
    assert (
        Settings(_env_file=None, site="test").redis_url
        == "redis://:p%40ss%2Fw%3Ard@redis-service.rapid-analysis.svc:6380"
    )


def test_explicit_redis_url_beats_the_ra_redis_parts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RA_REDIS_HOST", "ignored")
    monkeypatch.setenv("RUBINTV_REDIS_URL", "redis://explicit:6379/2")
    assert Settings(_env_file=None, site="test").redis_url == "redis://explicit:6379/2"


def test_redis_stays_disabled_without_a_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RA_REDIS_HOST", raising=False)
    monkeypatch.delenv("RUBINTV_REDIS_URL", raising=False)
    monkeypatch.setenv("RA_REDIS_PASSWORD", "orphan")
    assert Settings(_env_file=None, site="test").redis_url is None


def test_s3_endpoint_url_is_read_unprefixed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("S3_ENDPOINT_URL", "https://s3.ls.lsst.org")
    assert (
        Settings(_env_file=None, site="test").s3_endpoint_url
        == "https://s3.ls.lsst.org"
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("/rubintv", "/rubintv"),
        ("/rubintv-dev", "/rubintv-dev"),
        ("rubintv-dev/", "/rubintv-dev"),
        ("/rubintv-dev/", "/rubintv-dev"),
        ("", ""),
        ("/", ""),
    ],
)
def test_path_prefix_is_normalised(raw: str, expected: str) -> None:
    # Every mount is built as f"{prefix}/api" and the SPA is handed the prefix
    # verbatim, so a stray slash would double up in every URL.
    assert Settings(site="test", path_prefix=raw).path_prefix == expected


def test_path_prefix_falls_back_to_the_charts_safir_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The Phalanx chart injects SAFIR_PATH_PREFIX (the ingress path, which
    # the previous app read). A deployment that sets only that, summit dev
    # at /rubintv-dev for one, was served at the default /rubintv, where
    # its ingress sends nothing.
    monkeypatch.delenv("RUBINTV_PATH_PREFIX", raising=False)
    assert Settings(_env_file=None, site="test").path_prefix == "/rubintv"
    monkeypatch.setenv("SAFIR_PATH_PREFIX", "/rubintv-dev/")
    assert Settings(_env_file=None, site="test").path_prefix == "/rubintv-dev"
    # A value passed in (as tests do) is not overridden by the environment.
    passed = Settings(_env_file=None, site="test", path_prefix="/given")
    assert passed.path_prefix == "/given"


@pytest.mark.parametrize(("own", "expected"), [("/own", "/own"), ("", "")])
def test_the_apps_own_path_prefix_beats_the_safir_name(
    monkeypatch: pytest.MonkeyPatch, own: str, expected: str
) -> None:
    # Empty included: it means "serve at the root", not "unset".
    monkeypatch.setenv("SAFIR_PATH_PREFIX", "/rubintv-dev")
    monkeypatch.setenv("RUBINTV_PATH_PREFIX", own)
    assert Settings(_env_file=None, site="test").path_prefix == expected


@pytest.mark.parametrize("empty", ["", "  "])
def test_an_empty_cache_dir_means_no_cache(
    monkeypatch: pytest.MonkeyPatch, empty: str
) -> None:
    # As a path "" is ".", so the cache was written into the directory the
    # process happened to start in.
    monkeypatch.setenv("RUBINTV_CACHE_DIR", empty)
    assert Settings(_env_file=None, site="test").cache_dir is None
    monkeypatch.setenv("RUBINTV_CACHE_DIR", "/scratch/v3")
    assert Settings(_env_file=None, site="test").cache_dir == Path("/scratch/v3")
    assert Settings(_env_file=None, site="test", cache_dir=None).cache_dir is None


@pytest.mark.parametrize(
    ("name", "value", "accepted"),
    [
        # The current-day poll has no "off": zero would be a loop that lists
        # S3 without pause.
        ("RUBINTV_POLL_INTERVAL_SECONDS", "0", False),
        ("RUBINTV_POLL_INTERVAL_SECONDS", "-1", False),
        ("RUBINTV_POLL_INTERVAL_SECONDS", "0.5", True),
        # Zero switches these two off; below zero means nothing.
        ("RUBINTV_PREVIOUS_DAY_REFRESH_SECONDS", "0", True),
        ("RUBINTV_PREVIOUS_DAY_REFRESH_SECONDS", "-1", False),
        ("RUBINTV_RECENT_REFRESH_SECONDS", "0", True),
        ("RUBINTV_RECENT_REFRESH_SECONDS", "-0.5", False),
    ],
)
def test_intervals_must_make_sense(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str, accepted: bool
) -> None:
    monkeypatch.setenv(name, value)
    field = name.removeprefix("RUBINTV_").lower()
    if accepted:
        settings = Settings(_env_file=None, site="test")
        assert getattr(settings, field) == float(value)
    else:
        with pytest.raises(ValidationError, match=field):
            Settings(_env_file=None, site="test")


def test_instance_env_defaults_to_prod_and_reads_the_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("RUBINTV_INSTANCE_ENV", raising=False)
    assert Settings(_env_file=None, site="test").instance_env == "prod"
    monkeypatch.setenv("RUBINTV_INSTANCE_ENV", "dev")
    assert Settings(_env_file=None, site="test").instance_env == "dev"


def test_instance_env_rejects_unknown_values(monkeypatch: pytest.MonkeyPatch) -> None:
    # A typo fails startup loudly rather than silently serving as prod.
    monkeypatch.setenv("RUBINTV_INSTANCE_ENV", "staging")
    with pytest.raises(ValueError, match="instance_env"):
        Settings(_env_file=None, site="test")


def test_the_suite_ignores_a_dotenv_in_the_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The app reads .env from where it starts; conftest's no_dotenv keeps a
    # developer's local one (real cache dir, ConsDB, tokens) out of tests.
    (tmp_path / ".env").write_text("RUBINTV_CACHE_DIR=/from/dotenv\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("RUBINTV_CACHE_DIR", raising=False)
    assert Settings(_env_file=".env", site="test").cache_dir == Path("/from/dotenv")
    assert Settings(site="test").cache_dir != Path("/from/dotenv")


def test_a_non_string_site_is_a_validation_error() -> None:
    # Only strings go through the alias map, so anything else gets
    # pydantic's own message instead of a TypeError from the lookup.
    with pytest.raises(ValidationError, match="site"):
        Settings(_env_file=None, site=["summit"])


def test_process_settings_are_read_once(monkeypatch: pytest.MonkeyPatch) -> None:
    # Every request handler reaches the same Settings; the environment is
    # read at first use, not per call.
    monkeypatch.setenv("RAPID_ANALYSIS_LOCATION", "SUMMIT")
    get_settings.cache_clear()
    try:
        first = get_settings()
        monkeypatch.setenv("RAPID_ANALYSIS_LOCATION", "USDF")
        assert get_settings() is first
        assert first.site == "summit"
    finally:
        get_settings.cache_clear()
