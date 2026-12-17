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

"""Runtime settings (environment-driven), distinct from the domain models.

``Settings`` covers *how this process runs* — which site, where the config
file and cache live, Redis URL, poll cadence, log format. The *what exists*
(cameras, channels, locations) is the validated model tree loaded separately
by :mod:`rubintv.config.loader`.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Self
from urllib.parse import quote

from pydantic import (
    Field,
    ModelWrapValidatorHandler,
    PrivateAttr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

# The Rapid Analysis environment sets ``RAPID_ANALYSIS_LOCATION`` to its own
# deployment codes (``BTS``, ``TTS``, ``SUMMIT``, ``USDF``). Our config keys
# ``bucket_configurations`` (and the frontend's site labels) by the internal
# site names, so translate at the boundary — otherwise a ``USDF`` pod fails
# startup with ``unknown site 'USDF'``. Any value already in internal form
# (``usdf-k8s``, ``local``, ``gha``, ``test`` …) passes through unchanged.
_RAPID_ANALYSIS_SITE_ALIASES = {
    "BTS": "base",
    "TTS": "tucson",
    "SUMMIT": "summit",
    "USDF": "usdf-k8s",
}


# The observing guide's own settings. The guide is optional, so a value
# among these that can't be read is kept from stopping the app: see
# ``Settings._set_aside_unreadable_guide_settings``.
_GUIDE_SETTINGS = frozenset(
    {
        "guide_instruments",
        "guide_since",
        "guide_poll_interval_seconds",
        "guide_max_gap_minutes",
        "guide_page_size",
        "block_names_refresh_seconds",
    }
)


class Settings(BaseSettings):
    """Process-level configuration, populated from the environment.

    Environment variables are prefixed ``RUBINTV_`` (e.g.
    ``RUBINTV_PATH_PREFIX``). The one exception is the deployment site, which
    the Rapid Analysis environment supplies as ``RAPID_ANALYSIS_LOCATION``.
    """

    model_config = SettingsConfigDict(
        env_prefix="RUBINTV_",
        env_file=".env",
        extra="ignore",
        # Let ``site`` still be set by its field name (e.g.
        # ``Settings(site=…)`` in tests) even though it carries a
        # validation_alias — without this, the alias would be the *only*
        # accepted key and the field name would silently fall back to the
        # default.
        populate_by_name=True,
    )

    site: str = Field("local", validation_alias="RAPID_ANALYSIS_LOCATION")
    """Deployment site name; selects which locations are visible. Read from
    ``RAPID_ANALYSIS_LOCATION`` (set by the Rapid Analysis environment), not
    the ``RUBINTV_`` prefix — a ``validation_alias`` overrides the prefix for
    just this field. The Rapid Analysis codes (``BTS``/``TTS``/``SUMMIT``/
    ``USDF``) are normalised to our internal site names (see
    ``_RAPID_ANALYSIS_SITE_ALIASES``)."""

    @field_validator("site", mode="before")
    @classmethod
    def _normalise_site(cls, value: object) -> object:
        """Map Rapid Analysis location codes to internal site names.

        Runs before validation so it applies whether ``site`` arrives from the
        ``RAPID_ANALYSIS_LOCATION`` env alias or is passed by field name in
        tests. Non-string and already-internal values pass through untouched.
        """
        if isinstance(value, str):
            return _RAPID_ANALYSIS_SITE_ALIASES.get(value, value)
        return value

    path_prefix: str = "/rubintv"
    """URL prefix the whole app is served under (``RUBINTV_PATH_PREFIX``).

    The deployment mounts everything — API, WebSockets, sub-apps, and the SPA
    — beneath this prefix, matching the previous app's ``/rubintv`` root, so
    external deep links resolve. Must start with ``/`` and carry no trailing
    slash (``/rubintv``, not ``rubintv/``); ``""`` serves at the root."""

    models_path: Path | None = None
    """Path to the YAML defining locations, cameras and channels.
    ``None`` (the default) uses the copy packaged inside
    ``lsst.ts.rubintv.models``; set ``RUBINTV_MODELS_PATH`` to override with an
    on-disk file (e.g. a site-specific mount)."""

    s3_endpoint_url: str | None = Field(None, validation_alias="S3_ENDPOINT_URL")
    """Fallback S3 endpoint for any location that declares no
    ``endpoint_url`` of its own. Read from ``S3_ENDPOINT_URL`` (unprefixed:
    the name the Phalanx chart sets per site and the previous app read). A
    location's own endpoint always wins."""

    cache_dir: Path | None = Path("/scratch")
    """PVC cache directory for warm starts. Defaults to /scratch, the PVC
    mount used in deployments; when the directory is missing or unwritable
    (pods without a PVC, local dev) the cache disables itself with a single
    warning. ``None`` disables it explicitly."""

    redis_url: str | None = None
    """Redis connection URL. ``None`` disables detector/admin live updates,
    unless ``RA_REDIS_HOST`` is set (see below)."""

    ra_redis_host: str | None = Field(None, validation_alias="RA_REDIS_HOST")
    """Rapid Analysis Redis host. The Phalanx chart supplies the connection
    as ``RA_REDIS_HOST``/``RA_REDIS_PASSWORD``/``RA_REDIS_PORT`` (unprefixed,
    the names the previous app read) rather than as one URL, because the
    password comes from a secret. When ``RUBINTV_REDIS_URL`` is unset these
    are assembled into ``redis_url``."""

    ra_redis_password: str | None = Field(None, validation_alias="RA_REDIS_PASSWORD")
    """Password for ``ra_redis_host`` (default user). Empty = no auth."""

    ra_redis_port: int = Field(6379, validation_alias="RA_REDIS_PORT")
    """Port for ``ra_redis_host``."""

    @model_validator(mode="after")
    def _redis_url_from_ra_parts(self) -> Settings:
        """Build ``redis_url`` from the ``RA_REDIS_*`` parts when no explicit
        URL is given. An explicit ``RUBINTV_REDIS_URL`` always wins."""
        if not self.redis_url and self.ra_redis_host:
            # The password is a generated secret: quote it so characters
            # like ``@``/``/``/``:`` can't corrupt the URL.
            auth = (
                f":{quote(self.ra_redis_password, safe='')}@"
                if self.ra_redis_password
                else ""
            )
            self.redis_url = f"redis://{auth}{self.ra_redis_host}:{self.ra_redis_port}"
        return self

    spa_dist: Path | None = None
    """Directory of the built SPA (web/dist). ``None`` (dev) skips serving
    static assets; Vite serves the SPA in development."""

    ddv_path: Path | None = None
    """Directory of the built DDV web app (Vite's ``dist``). ``None`` skips
    the /ddv mount."""

    exp_checker_enabled: bool = False
    """Mount the exp_checker sub-app at /exp_checker (must be importable)."""

    exp_checker_module: str = "lsst.ts.exp_checker"
    """Import path of the exp_checker package (must expose ``create_app()``
    or an ``app`` instance)."""

    consdb_url: str | None = None
    """ConsDB query endpoint (``RUBINTV_CONSDB_URL``), e.g. the in-cluster
    ``http://consdb-pq.consdb:8080/consdb/query`` (no auth needed there) or
    an RSP ``https://<host>/consdb/query`` with a token file for local dev.
    ``None`` disables the observing-block guide."""

    consdb_token_file: Path | None = None
    """File holding an RSP bearer token for ``consdb_url``. Only needed when
    the endpoint sits behind Gafaelfawr (i.e. outside the cluster)."""

    guide_instruments: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["lsstcam"]
    )
    """ConsDB instruments (schema ``cdb_<name>``) the guide builds blocks
    for. From the environment this is a comma-separated list or a JSON
    one: ``RUBINTV_GUIDE_INSTRUMENTS=lsstcam,latiss`` or
    ``'["lsstcam","latiss"]'``. Names are lower-cased, as ConsDB's schemas
    are. A name ConsDB could not have is not refused here but when the
    guide is built, where it turns the guide off and nothing else (see
    ``_build_guide`` in :mod:`lsst.ts.rubintv.app`)."""

    @field_validator("guide_instruments", mode="before")
    @classmethod
    def _split_guide_instruments(cls, value: object) -> object:
        """Read the instrument list in either form, without refusing it.

        ``NoDecode`` hands the variable over as written. Left to
        pydantic-settings it is parsed as JSON, and anything else
        (``lsstcam,latiss``, a bare ``lsstcam``, an empty value) raises as
        the module is imported, which stops the whole app over an optional
        feature. Text that is not a JSON list is split on commas instead,
        so a list that makes no sense still arrives as names, for the
        guide to reject.
        """
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except ValueError:
                parsed = None
            value = parsed if isinstance(parsed, list) else value.split(",")
        if isinstance(value, list | tuple):
            names = (str(item).strip().lower() for item in value)
            return [name for name in names if name]
        return value

    guide_since: str = "2025-04-01"
    """Earliest day_obs (``YYYY-MM-DD``) the guide sweeps exposures from.
    Kept as text and read when the guide is built: one that is not a date
    turns the guide off instead of stopping the app."""

    guide_poll_interval_seconds: float = 60.0
    """How often the guide asks ConsDB for exposures newer than its last."""

    guide_max_gap_minutes: float = 15.0
    """Longest pause between exposures of one science program that still
    keeps them in the same observing block (the guide's grouping rule)."""

    guide_page_size: int = 50000
    """Rows per ConsDB query while sweeping: bounds one response's size and
    keeps the first cold sweep from holding a whole year in one payload."""

    zephyr_url: str = "https://api.zephyrscale.smartbear.com/v2"
    """Zephyr Scale Cloud API root. The BLOCK-T test cases that name the
    observing blocks live there, not in Jira's issue API."""

    zephyr_token_file: Path | None = None
    """File holding a Zephyr Scale API access token. Unset = no refresh;
    the guide serves the block names bundled with the package."""

    zephyr_project_key: str = "BLOCK"
    """Jira project whose Zephyr test cases (``BLOCK-T123``) and issues
    (``BLOCK-123``) are the block descriptions."""

    jira_url: str = "https://rubinobs.atlassian.net"
    """Jira Cloud site. The plain ``BLOCK-123`` programs are issues there,
    named by their summaries; the ``BLOCK-T123`` ones are Zephyr's."""

    jira_token_file: Path | None = None
    """File holding Jira Cloud's basic-auth credential: base64 of the
    account's ``email:api-token``, the form nightlydigest's
    ``jira-api-token`` secret (which deployments copy) is kept in. Unset =
    no refresh from Jira; plain ``BLOCK-123`` programs have only the interim
    names."""

    block_names_refresh_seconds: float = 86400.0
    """How often to re-fetch the block names from Zephyr and Jira when
    their tokens are configured."""

    _guide_setting_error: str | None = PrivateAttr(default=None)

    @property
    def guide_setting_error(self) -> str | None:
        """What was wrong with a guide setting that couldn't be read, naming
        the setting and its value; ``None`` when all of them could. The
        setting itself then holds its default, and the guide is not started
        (see ``_build_guide`` in :mod:`lsst.ts.rubintv.app`)."""
        return self._guide_setting_error

    @model_validator(mode="wrap")
    @classmethod
    def _set_aside_unreadable_guide_settings(
        cls, data: Any, handler: ModelWrapValidatorHandler[Self]
    ) -> Self:
        """Keep a guide setting that can't be read from stopping the app.

        Text where a number belongs (``RUBINTV_GUIDE_PAGE_SIZE=50k``) is
        refused here, as the settings are read, which is as the module is
        imported: the pod would restart in a loop, every camera page down,
        over a page the site can do without. When everything refused is
        one of the guide's own settings, they are read again without those
        values and what was wrong is kept in ``guide_setting_error``. A
        setting of anything else still stops the app, guide settings or
        not.
        """
        try:
            return handler(data)
        except ValidationError as exc:
            # An error's place starts with its setting's name; one with no
            # place is the whole model's, and not the guide's.
            refused = {
                str(next(iter(err["loc"]), "")): err["msg"] for err in exc.errors()
            }
            if not isinstance(data, dict) or not refused.keys() <= _GUIDE_SETTINGS:
                raise
            settings = handler({k: v for k, v in data.items() if k not in refused})
            settings._guide_setting_error = "; ".join(
                f"{name}={data.get(name)!r}: {msg}" for name, msg in refused.items()
            )
            return settings

    poll_interval_seconds: float = 1.0
    """Current-day poll cadence."""

    recent_window_days: int = 30
    """On cold start, scan this many recent observing-days per camera before
    the full back-catalogue sweep, so recent history is viewable in seconds.
    ``0`` disables the recent-first phase (full sweep only)."""

    recent_refresh_seconds: float = 2 * 60 * 60
    """How often the recent window is re-scanned between full sweeps. Recent
    dates are mutable (yesterday churns as analysis backlogs clear), so they
    are re-checked far more often than the 12h back-catalogue refresh. ``0``
    disables the periodic recent pass (recent dates then refresh only with
    the full sweep)."""

    reconcile_dry_run: bool = False
    """Log what reconciliation *would* remove from the index, without removing
    it. Deletion is driven by set difference against an S3 listing, so a
    truncated or mis-scoped listing would silently erase live data; running
    dry for a day lets the ``store.reconcile.stale`` logs be checked against
    reality before deletion is trusted. Leaves stale entries in the index
    (and so in the disk cache) while set."""

    metadata_preload_days: int = 3
    """On cold start, pre-fetch metadata.json for this many of the most recent
    dates per camera into the in-memory LRU, so the first table view of a
    recent date is a warm hit instead of a cold S3 stream. Bounded by the
    cache's own LRU size and by the dates actually present. ``0`` disables
    preloading (metadata stays purely on-demand)."""

    allow_admin_wildcard: bool = False
    """Allow the ``admin_for: ["*"]`` wildcard (any authenticated user is
    admin) to take effect. Off by default so a pod that boots with the *wrong*
    (or defaulted) ``RAPID_ANALYSIS_LOCATION`` — which maps ``local`` to the
    real USDF locations with ``admin_for: local: ["*"]`` — grants admin to
    *nobody* rather than everybody. Open dev/test deployments that genuinely
    want the wildcard set ``RUBINTV_ALLOW_ADMIN_WILDCARD=true`` explicitly."""

    witness_detector_key: str = "RUBINTV_CONTROL_WITNESS_DETECTOR"
    """Redis control key the admin 'Witness Detector' box writes to."""

    reset_head_node_key: str = "RUBINTV_CONTROL_RESET_HEAD_NODE"
    """Redis control key the admin 'Reset Head Node' button writes to (the
    value sent is the trigger sentinel ``reset_head_node_value``)."""

    reset_head_node_value: str = "1"
    """Value written to ``reset_head_node_key`` to trigger a head-node
    reset."""

    log_level: str = "INFO"
    json_logs: bool = False
    """Emit JSON logs (production). Off by default for local dev."""


@lru_cache
def get_settings() -> Settings:
    """Return the process settings (cached for the process lifetime)."""
    return Settings()
