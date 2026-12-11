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

"""Load and validate the YAML config into the domain model tree.

This is the one place loose YAML becomes typed, validated models. It fails
loudly — a camera referenced by a location's ``camera_groups`` that has no
definition is a startup error, not a silent ``None`` later.

The YAML supports a top-level ``bucket_configurations`` map keying *sites*
(deployment shapes) to the location names they expose. The loader filters
to the locations belonging to the running site; this is how a `usdf-k8s`
pod sees the four buckets it can reach while a `summit` pod sees only the
summit bucket. An unknown site is a startup error so a typo never silently
yields an empty location list.

What is refused, each with a ``ConfigError`` naming the item at fault:

- a key that nothing reads, at the top level or in any item but an admin
  menu's, whose items keep only their ``label`` (a misspelt key would
  otherwise be dropped and its default used);
- a key written twice in one YAML mapping (YAML keeps the last and says
  nothing);
- two locations, cameras, channels of one camera, cluster-status sets or
  admin menus of the same name;
- a reference to something undefined: a camera in a location's groups, a
  location in a site's list, a camera's ``metadata_from``, a mosaic tile's
  channel, a ``primary_channel``;
- a site that would be left with no locations;
- a name, colour or media type of the wrong form (see ``config.models``).
"""

from __future__ import annotations

from collections.abc import Hashable, Iterable
from pathlib import Path
from typing import Any, TypeVar

import yaml
from lsst.ts.rubintv.config.models import (
    AdminRedisMenu,
    AdminRedisMenuItem,
    Camera,
    Channel,
    ExtraButton,
    Location,
    Models,
    MosaicViewEntry,
    RedisDetector,
    TimeSinceClock,
)
from lsst.ts.rubintv.logging import get_logger
from pydantic import BaseModel, ValidationError

log = get_logger(__name__)

_M = TypeVar("_M", bound=BaseModel)

# Every key the top level may hold. Anything else is a misspelling: left
# alone, "bucket_configuration" would switch off the filtering by site and
# hand a summit pod every location in the file.
_TOP_LEVEL_KEYS = frozenset(
    {
        "bucket_configurations",
        "locations",
        "cameras",
        "metadata_columns",
        "locked_columns",
        "admin_for",
        "redis_detectors",
        "admin_redis_menus",
    }
)


class ConfigError(ValueError):
    """Raised when the YAML config is structurally invalid."""


class _UniqueKeyLoader(yaml.SafeLoader):
    """``SafeLoader`` that refuses a mapping with a key written twice.

    YAML itself keeps the last of them without complaint, so a second
    ``summit:`` under ``admin_for`` would replace the first one's users.
    """

    def construct_mapping(
        self, node: yaml.MappingNode, deep: bool = False
    ) -> dict[Hashable, Any]:
        seen: set[Hashable] = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            if key in seen:
                raise ConfigError(
                    f"key {key!r} is written twice in one mapping "
                    f"(line {key_node.start_mark.line + 1})"
                )
            seen.add(key)
        return super().construct_mapping(node, deep)


def _validate(model: type[_M], body: Any, what: str) -> _M:  # noqa: UP047
    """``model.model_validate(body)``, with a failure reported as a
    ``ConfigError`` that says which item (``what``) and which of its keys."""
    try:
        return model.model_validate(body)
    except ValidationError as exc:
        problems = "; ".join(
            ".".join(str(part) for part in err["loc"]) + ": " + err["msg"]
            if err["loc"]
            else err["msg"]
            for err in exc.errors()
        )
        raise ConfigError(f"{what}: {problems}") from exc


def _rows(raw: Any, section: str) -> list[dict[str, Any]]:
    """A section that must be a list of mappings (``None`` is empty)."""
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(r, dict) for r in raw):
        raise ConfigError(f"{section} must be a list of mappings")
    return raw


def _repeated(names: Iterable[str]) -> list[str]:
    """The names that occur more than once, sorted."""
    seen: set[str] = set()
    again: set[str] = set()
    for name in names:
        (again if name in seen else seen).add(name)
    return sorted(again)


def load_models(
    path: Path, *, site: str | None = None, allow_admin_wildcard: bool = False
) -> Models:
    """Parse and validate the config YAML at ``path`` into :class:`Models`.

    Args:
        path: Path to the YAML file.
        site: Optional site name. If the YAML defines a
            ``bucket_configurations`` map, the loaded locations are filtered
            to those exposed to this site. ``None`` means *no filtering*
            (every location in the YAML is loaded); for back-compat with
            configs that don't declare ``bucket_configurations`` this is
            also a no-op.
        allow_admin_wildcard: Whether the ``admin_for: ["*"]`` wildcard (any
            authenticated user is admin) is permitted to take effect. When
            False (the default) a resolved ``["*"]`` admin list is downgraded
            to *no admins* and a warning is logged — so a pod that booted with
            the wrong/defaulted site (``local`` maps to the real USDF
            locations with ``admin_for: local: ["*"]``) fails closed instead of
            granting admin to everyone.

    Raises:
        ConfigError: If the file is missing, malformed, or references a
            camera that is not defined.
    """
    if not path.exists():
        raise ConfigError(f"config file not found: {path}")

    try:
        # _UniqueKeyLoader is a SafeLoader: no arbitrary objects are built.
        raw = yaml.load(path.read_text(), Loader=_UniqueKeyLoader) or {}  # noqa: S506
    except yaml.YAMLError as exc:  # pragma: no cover - passthrough detail
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{path} must hold a mapping at its top level")
    unknown = sorted(str(k) for k in raw.keys() - _TOP_LEVEL_KEYS)
    if unknown:
        raise ConfigError(
            f"unknown top-level key(s) {unknown}; known: {sorted(_TOP_LEVEL_KEYS)}"
        )

    global_metadata = _global_metadata_columns(raw.get("metadata_columns") or {})
    global_locked = _global_locked_columns(raw.get("locked_columns") or {})
    cameras = _parse_cameras(
        _rows(raw.get("cameras"), "cameras"), global_metadata, global_locked
    )

    admin_for = _parse_admin_for(raw.get("admin_for", {}))
    bucket_configurations = _parse_bucket_configurations(
        raw.get("bucket_configurations", {})
    )

    all_location_rows = _rows(raw.get("locations"), "locations")
    _check_location_names(all_location_rows, bucket_configurations)
    allowed = _site_locations(bucket_configurations, site)
    location_rows = _filter_location_rows(all_location_rows, allowed)

    locations = _parse_locations(
        location_rows,
        cameras,
        admin_for,
        site,
        allow_admin_wildcard=allow_admin_wildcard,
    )

    redis_detectors = _parse_redis_detectors(
        _rows(raw.get("redis_detectors"), "redis_detectors")
    )
    admin_redis_menus = _parse_admin_redis_menus(
        _rows(raw.get("admin_redis_menus"), "admin_redis_menus")
    )

    return Models(
        locations=locations,
        redis_detectors=redis_detectors,
        admin_redis_menus=admin_redis_menus,
    )


def _global_metadata_columns(
    raw: dict[str, dict[str, str]],
) -> dict[str, dict[str, str]]:
    """Validate the top-level ``metadata_columns`` map keyed by camera name."""
    out: dict[str, dict[str, str]] = {}
    for camera_name, columns in raw.items():
        if not isinstance(columns, dict):
            raise ConfigError(f"metadata_columns for {camera_name!r} must be a mapping")
        # Accept None-valued entries from the legacy YAML; treat them as empty
        # descriptions rather than failing the load.
        out[camera_name] = {
            str(k): (str(v) if v is not None else "") for k, v in columns.items()
        }
    return out


def _global_locked_columns(
    raw: dict[str, list[str]],
) -> dict[str, list[str]]:
    """Validate the top-level ``locked_columns`` map keyed by camera name."""
    out: dict[str, list[str]] = {}
    for camera_name, columns in raw.items():
        if not isinstance(columns, list):
            raise ConfigError(f"locked_columns for {camera_name!r} must be a list")
        out[camera_name] = [str(c) for c in columns]
    return out


def _dedup(items: list[str]) -> list[str]:
    """Order-preserving de-duplication."""
    return list(dict.fromkeys(items))


def _parse_cameras(
    rows: list[dict[str, Any]],
    global_metadata: dict[str, dict[str, str]],
    global_locked: dict[str, list[str]],
) -> dict[str, Camera]:
    cameras: dict[str, Camera] = {}
    for row in rows:
        what = f"camera {row.get('name')!r}"
        channels = [
            _parse_channel(c, what)
            for c in _rows(row.get("channels"), f"{what} channels")
        ]
        body = _normalise_camera(row, what)
        body["channels"] = channels
        camera = _validate(Camera, body, what)
        if camera.name in cameras:
            raise ConfigError(f"duplicate camera definition: {camera.name}")
        cameras[camera.name] = camera

    # Apply top-level metadata_columns (overlays the camera's own definitions).
    for name, columns in global_metadata.items():
        if name not in cameras:
            # The top-level map may carry entries that don't correspond to a
            # camera — that's fine, just skip.
            continue
        merged = {**cameras[name].metadata_columns, **columns}
        cameras[name] = cameras[name].model_copy(update={"metadata_columns": merged})

    # Apply top-level locked_columns the same way (overlays camera-defined
    # ones). Distinct loop var from the metadata loop above: reusing
    # `columns` would leave mypy joining dict[str, str] with list[str].
    for name, locked in global_locked.items():
        if name not in cameras:
            continue
        merged_locked = _dedup(cameras[name].locked_columns + locked)
        cameras[name] = cameras[name].model_copy(
            update={"locked_columns": merged_locked}
        )

    # Resolve metadata_from inheritance after the global merge so an inheritor
    # picks up the merged columns of its source. A source may itself inherit,
    # so each camera is resolved through its whole chain, whatever order the
    # file lists them in.
    resolved: dict[str, Camera] = {}

    def resolve(name: str, chain: tuple[str, ...]) -> Camera:
        if name in resolved:
            return resolved[name]
        camera = cameras[name]
        if camera.metadata_from is not None:
            if camera.metadata_from not in cameras:
                raise ConfigError(
                    f"camera {name!r} inherits metadata_from unknown camera "
                    f"{camera.metadata_from!r}"
                )
            if camera.metadata_from in (*chain, name):
                raise ConfigError(
                    "metadata_from goes round in a circle: "
                    + " -> ".join((*chain, name, camera.metadata_from))
                )
            source = resolve(camera.metadata_from, (*chain, name))
            camera = camera.model_copy(
                update={
                    "metadata_columns": {
                        **source.metadata_columns,
                        **camera.metadata_columns,
                    },
                    "locked_columns": _dedup(
                        source.locked_columns + camera.locked_columns
                    ),
                    "metadata_from": None,
                }
            )
        resolved[name] = camera
        return camera

    return {name: resolve(name, ()) for name in cameras}


def _parse_channel(row: dict[str, Any], camera: str) -> Channel:
    """Normalise a channel row. Accepts ``color`` as a synonym for
    ``colour``."""
    if "color" in row and "colour" not in row:
        row = {**row, "colour": row["color"]}
        row.pop("color", None)
    return _validate(Channel, row, f"{camera} channel {row.get('name')!r}")


def _normalise_camera(row: dict[str, Any], what: str) -> dict[str, Any]:
    """Translate legacy field names to the model's canonical names."""
    body = dict(row)
    body.pop("channels", None)
    if "time_since_clock" in body and isinstance(body["time_since_clock"], dict):
        body["time_since_clock"] = _validate(
            TimeSinceClock, body["time_since_clock"], f"{what} time_since_clock"
        )
    if "extra_buttons" in body:
        body["extra_buttons"] = [
            _normalise_extra_button(b, what)
            for b in _rows(body["extra_buttons"], f"{what} extra_buttons")
        ]
    if "mosaic_view_meta" in body:
        body["mosaic_view_meta"] = [
            _normalise_mosaic_entry(m, what)
            for m in _rows(body["mosaic_view_meta"], f"{what} mosaic_view_meta")
        ]
    return body


def _normalise_extra_button(row: dict[str, Any], camera: str) -> ExtraButton:
    body = {**row}
    if "linkURL" in body:
        body["link_url"] = body.pop("linkURL")
    return _validate(ExtraButton, body, f"{camera} extra button {row.get('name')!r}")


def _normalise_mosaic_entry(row: dict[str, Any], camera: str) -> MosaicViewEntry:
    body = {**row}
    if "mediaType" in body:
        body["media_type"] = body.pop("mediaType")
    if "metaColumns" in body:
        body["meta_columns"] = body.pop("metaColumns")
    return _validate(
        MosaicViewEntry, body, f"{camera} mosaic tile {row.get('channel')!r}"
    )


def _parse_bucket_configurations(
    raw: dict[str, Any],
) -> dict[str, list[str]]:
    if not raw:
        return {}
    out: dict[str, list[str]] = {}
    for site, names in raw.items():
        if not isinstance(names, list):
            raise ConfigError(
                f"bucket_configurations[{site!r}] must be a list of location names"
            )
        if not names:
            raise ConfigError(
                f"bucket_configurations[{site!r}] lists no locations: a pod "
                "started for that site would have nothing to show"
            )
        out[str(site)] = [str(n) for n in names]
    return out


def _check_location_names(
    rows: list[dict[str, Any]], bucket_configurations: dict[str, list[str]]
) -> None:
    """Refuse two locations of one name, and a site that lists a location
    the file doesn't define.

    Checked over every location in the file, before the site's filter: a
    misspelt name in a site's list would otherwise only show as that site
    coming up with a location missing, or with none at all.
    """
    names = [str(r.get("name")) for r in rows]
    repeated = _repeated(names)
    if repeated:
        raise ConfigError(f"duplicate location definition: {repeated}")
    for site, listed in bucket_configurations.items():
        missing = sorted(set(listed) - set(names))
        if missing:
            raise ConfigError(
                f"bucket_configurations[{site!r}] names unknown location(s) {missing}"
            )


def _site_locations(
    bucket_configurations: dict[str, list[str]], site: str | None
) -> set[str] | None:
    """Return the set of location names visible to ``site``.

    ``None`` means 'no filter' — used when the YAML doesn't declare
    ``bucket_configurations`` at all (back-compat) or when no site is given.
    """
    if not bucket_configurations:
        return None
    if site is None:
        return None
    if site not in bucket_configurations:
        raise ConfigError(
            f"unknown site {site!r}; declared sites: {sorted(bucket_configurations)}"
        )
    return set(bucket_configurations[site])


def _filter_location_rows(
    rows: list[dict[str, Any]], allowed: set[str] | None
) -> list[dict[str, Any]]:
    if allowed is None:
        return rows
    return [r for r in rows if r.get("name") in allowed]


def _parse_locations(
    rows: list[dict[str, Any]],
    cameras: dict[str, Camera],
    admin_for: dict[str, list[str]],
    site: str | None,
    *,
    allow_admin_wildcard: bool = False,
) -> list[Location]:
    locations: list[Location] = []
    site_admins = admin_for.get(site, []) if site else []
    # Fail closed on the "any authenticated user is admin" wildcard unless it
    # was explicitly allowed: a pod that booted with the wrong/defaulted site
    # (local -> real USDF locations, admin_for: ["*"]) must not silently grant
    # admin to everyone. Strip only the wildcard entry — any explicitly named
    # admins for the site are still honoured — and warn loudly.
    if "*" in site_admins and not allow_admin_wildcard:
        log.warning(
            "config.admin_wildcard_disabled",
            site=site,
            detail=(
                "admin_for contains '*' but RUBINTV_ALLOW_ADMIN_WILDCARD is "
                "not set; the wildcard is ignored (named admins still apply). "
                "Set the flag to enable open admin, or set the correct site."
            ),
        )
        site_admins = [u for u in site_admins if u != "*"]
    for row in rows:
        body = _normalise_location(row)
        what = f"location {body.get('name')!r}"
        groups: dict[str, list[str]] = body.get("camera_groups", {}) or {}
        if not isinstance(groups, dict) or not all(
            isinstance(names, list) for names in groups.values()
        ):
            raise ConfigError(
                f"{what} camera_groups must map a group to a list of cameras"
            )
        resolved: list[Camera] = []
        seen: set[str] = set()
        for group, names in groups.items():
            for name in names:
                if name not in cameras:
                    raise ConfigError(
                        f"location {body.get('name')!r} group {group!r} "
                        f"references unknown camera {name!r}"
                    )
                if name not in seen:
                    resolved.append(cameras[name])
                    seen.add(name)
        body["cameras"] = resolved

        # admin_users: the per-site list from admin_for, less the "*"
        # wildcard unless it was allowed above. A "*" that is left means
        # 'any authenticated user' to the admin gate.
        body["admin_users"] = list(site_admins)

        locations.append(_validate(Location, body, what))
    return locations


def _normalise_location(row: dict[str, Any]) -> dict[str, Any]:
    """Map legacy location field names to the model's canonical names."""
    body = dict(row)
    if "profile_name" in body:
        body["profile"] = body.pop("profile_name")
    if "bucket_name" in body:
        body["bucket"] = body.pop("bucket_name")
    if "endpoint_url" in body:
        body["endpoint"] = body.pop("endpoint_url")
    return body


def _parse_admin_for(raw: Any) -> dict[str, list[str]]:
    if not raw:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError("admin_for must be a mapping of site -> list of users")
    out: dict[str, list[str]] = {}
    for site, users in raw.items():
        # A bare name is a string, and a string is a sequence: "mfl" would
        # make admins of "m", "f" and "l".
        if not isinstance(users, list):
            raise ConfigError(f"admin_for[{site!r}] must be a list of users")
        out[str(site)] = [str(u) for u in users]
    return out


def _parse_redis_detectors(rows: list[dict[str, Any]]) -> list[RedisDetector]:
    detectors = [
        _validate(RedisDetector, row, f"redis detector {row.get('name')!r}")
        for row in rows
    ]
    for field in ("name", "key"):
        repeated = _repeated(getattr(d, field) for d in detectors)
        if repeated:
            raise ConfigError(f"redis_detectors repeat the {field}(s) {repeated}")
    return detectors


def _parse_admin_redis_menus(rows: list[dict[str, Any]]) -> list[AdminRedisMenu]:
    out: list[AdminRedisMenu] = []
    for row in rows:
        what = f"admin menu {row.get('title')!r}"
        raw_items = row.get("items") or []
        if not isinstance(raw_items, list):
            raise ConfigError(f"{what} items must be a list")
        try:
            items = [AdminRedisMenuItem.from_raw(item) for item in raw_items]
        except ValueError as exc:
            raise ConfigError(f"{what}: {exc}") from exc
        out.append(_validate(AdminRedisMenu, {**row, "items": items}, what))
    repeated = _repeated(menu.key for menu in out)
    if repeated:
        raise ConfigError(f"admin_redis_menus repeat the key(s) {repeated}")
    return out
