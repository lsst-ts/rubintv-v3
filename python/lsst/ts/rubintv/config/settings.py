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
by :mod:`lsst.ts.rubintv.config.loader`.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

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


class Settings(BaseSettings):
    """Process-level configuration, populated from the environment.

    Environment variables are prefixed ``RUBINTV_`` (e.g.
    ``RUBINTV_PATH_PREFIX``). The exceptions are the names the deployment
    already supplies: ``RAPID_ANALYSIS_LOCATION`` for the site,
    ``S3_ENDPOINT_URL``, ``RA_REDIS_HOST``/``_PASSWORD``/``_PORT`` and
    ``SAFIR_PATH_PREFIX`` (read when ``RUBINTV_PATH_PREFIX`` is unset).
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
        # A missing required field (the site) is reported with the whole
        # input, which is every setting the environment did supply, the
        # Redis password among them. Keep values out of the traceback.
        hide_input_in_errors=True,
    )

    site: str = Field(validation_alias="RAPID_ANALYSIS_LOCATION")
    """Deployment site name; selects which locations are visible and whose
    ``admin_for`` list applies. Read from ``RAPID_ANALYSIS_LOCATION`` (set
    by the Rapid Analysis environment); ``RUBINTV_SITE`` is read too when
    that is unset (``populate_by_name`` lets the field name through). The
    Rapid Analysis codes (``BTS``/``TTS``/``SUMMIT``/``USDF``) are
    normalised to our internal site names (see
    ``_RAPID_ANALYSIS_SITE_ALIASES``).

    Required, with no default: a pod whose environment lacks it stops at
    startup instead of running as some other site, with that site's
    buckets and admins. Local development sets ``local`` in ``.env``."""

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

    path_prefix: str = Field(
        "/rubintv",
        validation_alias=AliasChoices("RUBINTV_PATH_PREFIX", "SAFIR_PATH_PREFIX"),
    )
    """URL prefix the whole app is served under (``RUBINTV_PATH_PREFIX``).

    The deployment mounts everything — API, WebSockets, sub-apps, and the SPA
    — beneath this prefix, matching the previous app's ``/rubintv`` root, so
    external deep links resolve. A deployment sharing its host with another
    picks its own (summit dev serves at ``/rubintv-dev``). Normalised to a
    leading ``/`` and no trailing one (``rubintv-dev/`` reads as
    ``/rubintv-dev``); ``""`` or ``/`` serves at the root.

    ``SAFIR_PATH_PREFIX`` is read when ``RUBINTV_PATH_PREFIX`` is not set:
    it is the name the Phalanx chart injects (the previous app read it), so
    a deployment whose values set only the ingress path is served where its
    ingress routes. The app's own variable wins when both are set, an empty
    one included."""

    @field_validator("path_prefix")
    @classmethod
    def _normalise_path_prefix(cls, value: str) -> str:
        """Give the prefix one leading slash and no trailing one.

        Every mount is built as ``f"{prefix}/api"`` and the SPA is handed the
        prefix verbatim, so a stray trailing slash would double up in every
        URL.
        """
        stripped = value.strip().strip("/")
        return f"/{stripped}" if stripped else ""

    instance_env: Literal["prod", "dev"] = "prod"
    """Whether this deployment is production or a development instance
    (``RUBINTV_INSTANCE_ENV``).

    Declared per deployment because nothing else can tell: summit dev runs
    the same site (``RAPID_ANALYSIS_LOCATION``) as summit prod on the same
    host. The SPA receives it in ``index.html`` (see ``spa.py``) and on
    ``dev`` shows the "Development instance" strip and points ``{dev}`` link
    templates at the ``-dev`` services. Local, CI and test runs are flagged
    by their site regardless."""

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
    mount used in deployments. A missing directory is created; when it
    can't be (pods without a PVC, local dev) the cache disables itself with
    a ``cache.disabled`` warning. ``None`` disables it explicitly, and so
    does an empty ``RUBINTV_CACHE_DIR``."""

    @field_validator("cache_dir", mode="before")
    @classmethod
    def _empty_cache_dir_is_none(cls, value: object) -> object:
        """Read an empty value as "no cache".

        As a path the empty string is ``.``: the cache would be written
        into whatever directory the process started in.
        """
        if isinstance(value, str) and not value.strip():
            return None
        return value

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

    guide_instruments: list[str] = Field(default_factory=lambda: ["lsstcam"])
    """ConsDB instruments (schema ``cdb_<name>``) the guide builds blocks
    for. From the environment this is a JSON list, e.g.
    ``RUBINTV_GUIDE_INSTRUMENTS='["lsstcam","latiss"]'``."""

    guide_since: str = "2025-04-01"
    """Earliest day_obs (``YYYY-MM-DD``) the guide sweeps exposures from."""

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

    poll_interval_seconds: float = Field(1.0, gt=0)
    """Seconds the current-day poller sleeps between cycles. A cycle's own
    time comes on top, so cycles start further apart than this. Must be
    above zero: the poll can't be switched off, and with no sleep it would
    list S3 without pause."""

    recent_window_days: int = 30
    """The recent window, in observing-days. Each round of the historical
    scan (at startup, every 12h, after a flush) lists these days per camera
    before the full sweep, so recent history is viewable in seconds, and
    the periodic recent pass re-lists them. ``0`` disables both (full sweep
    only)."""

    previous_day_refresh_seconds: float = Field(2 * 60, ge=0)
    """How often the previous observing day is re-scanned. It goes on
    changing after rollover (final movies, analysis backlogs clearing,
    metadata rewrites), so it has a cadence of its own, between the current
    day's and the recent window's: one listing per camera. ``0`` disables it
    (the previous day is then scanned with the recent window)."""

    recent_refresh_seconds: float = Field(2 * 60 * 60, ge=0)
    """How often the recent window is re-scanned between full sweeps. Recent
    dates are mutable, so they are re-checked far more often than the 12h
    back-catalogue refresh. The window leaves out the days a faster loop
    lists: the current day, and the previous one while
    ``previous_day_refresh_seconds`` is on. ``0`` disables the periodic
    recent pass (recent dates then refresh only with the full sweep)."""

    recent_known_days: int = 5
    """Each recent pass also re-scans this many of a camera's most recent
    dates *with data* that fall outside the window, from its calendar. A
    camera that observes rarely has nothing inside the window, so this is
    what keeps its real data days fresh between full sweeps. ``0`` disables
    it (window only)."""

    reconcile_dry_run: bool = False
    """Log what reconciliation *would* remove from the index, without removing
    it. Deletion is driven by set difference against an S3 listing, so a
    truncated or mis-scoped listing would silently erase live data; running
    dry for a day lets the ``store.reconcile.stale`` logs be checked against
    reality before deletion is trusted. Leaves stale entries in the index
    (and so in the disk cache) while set."""

    metadata_preload_days: int = 3
    """After each camera's recent scan at startup (and again with each 12h
    round), pre-fetch metadata.json for this many of its most recent dates
    into the in-memory LRU, so the first table view of a recent date is a
    warm hit instead of a cold S3 fetch. Bounded by the
    cache's own LRU size and by the dates actually present. ``0`` disables
    preloading (metadata stays purely on-demand)."""

    trusted_origins: str = ""
    """Origins besides the app's own whose pages may post to it and open
    its WebSockets, comma-separated (``https://host[:port]``). Empty in
    every deployment as shipped: the app recognises its own origin from the
    ``Host`` header, which the ingress passes on. It is for a proxy that
    rewrites ``Host``, behind which the app would refuse its own pages (see
    :mod:`lsst.ts.rubintv.cross_site`)."""

    @property
    def trusted_origin_list(self) -> list[str]:
        """``trusted_origins`` split into its entries."""
        return [o.strip() for o in self.trusted_origins.split(",") if o.strip()]

    frame_ancestors: str = ""
    """Origins besides the app's own whose pages may show the app in a
    frame, comma-separated (``https://host[:port]``). Empty wherever the
    embedding page shares the app's hostname, as LOVE does at the summit
    (``summit-lsp.lsst.codes/love``); see :mod:`lsst.ts.rubintv.spa`."""

    @property
    def frame_ancestor_list(self) -> list[str]:
        """``frame_ancestors`` split into its entries. An entry that isn't
        a bare origin is left out: a stray ``;`` would otherwise start
        another directive in the policy it is written into."""
        entries = (o.strip() for o in self.frame_ancestors.split(","))
        return [o for o in entries if re.fullmatch(r"https?://[\w.\-:\[\]*]+", o)]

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
