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

"""Normalise night-report text items into one typed shape.

A night-report ``*_md.json`` file holds the night's structured text. Two
on-disk formats exist:

*New* (files written on/after 2026-01-08) — a JSON **array** of typed items::

    [
      {"type": "multiline",  "title": "...", "content": "some text"},
      {"type": "keyvalues",  "title": "...", "content": {"k": "v", ...}},
      {"type": "links",      "title": "...",
       "content": [{"text": "...", "url": "..."}, ...]}
    ]

*Old* (before 2026-01-08) — a JSON **object** whose values' Python types
imply the item type: a string is ``multiline``, a plain object is
``keyvalues``, and a list of ``{label, url}`` is ``links``. The map key
doubles as both ``key`` and ``title``, except for the ``text_NNN`` strings,
which are joined under one "Efficiency" item. These are converted to the new
shape here (``label`` is renamed to ``text`` so both paths emit one
consistent links shape).

Format is chosen by JSON *shape* (list -> new, object -> old); the
2026-01-08 cutoff is used only to flag a file whose shape disagrees with
its date, which usually means malformed or hand-edited data.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Literal

from lsst.ts.rubintv.logging import get_logger
from pydantic import BaseModel, Field, TypeAdapter, ValidationError, field_validator

log = get_logger(__name__)

# Files dated on/after this switched from the old object format to the new
# typed-array format.
NEW_FORMAT_CUTOFF = "2026-01-08"

# Link URL schemes the frontend may safely put in an <a href>. Night-report
# text is operator-written and read from the bucket (a source distinct from the
# app's own auth boundary), so a link like ``javascript:...`` would otherwise
# run script in the RubinTV origin on click. Anything else is rejected here so
# the invalid item is dropped rather than rendered.
_SAFE_URL_SCHEMES = ("http://", "https://", "/")

# The old object format numbers its printed text ``text_010``, ``text_020``
# and so on: slots that give an order, not names. They are shown together,
# in that order, under the one title the original app gave them.
_OLD_TEXT_PREFIX = "text_"
_OLD_TEXT_KEY = "efficiency"
_OLD_TEXT_TITLE = "Efficiency"


class LinkItem(BaseModel):
    text: str
    url: str

    @field_validator("url")
    @classmethod
    def _safe_url(cls, value: str) -> str:
        """Reject any URL scheme that isn't http(s) or a site-relative path."""
        stripped = value.strip()
        if not stripped.lower().startswith(_SAFE_URL_SCHEMES):
            raise ValueError(f"unsafe link url scheme: {value!r}")
        # "//host/path" is protocol-relative: browsers resolve it to an
        # *external* origin, so it must not pass as a site-relative path.
        if stripped.startswith("//"):
            raise ValueError(f"protocol-relative link url: {value!r}")
        return value


class MultilineText(BaseModel):
    type: Literal["multiline"]
    title: str
    content: str
    key: str | None = None


class KeyValuesText(BaseModel):
    type: Literal["keyvalues"]
    title: str
    content: dict[str, str]
    key: str | None = None


class LinksText(BaseModel):
    type: Literal["links"]
    title: str
    content: list[LinkItem]
    key: str | None = None


# Discriminated union: ``type`` selects the member, so an unknown/missing
# type or a content shape that doesn't match is a validation error.
NightReportTextItem = Annotated[
    MultilineText | KeyValuesText | LinksText,
    Field(discriminator="type"),
]

_ITEM_ADAPTER: TypeAdapter[NightReportTextItem] = TypeAdapter(NightReportTextItem)


def parse_text_items(
    raw: object, *, day_obs: str, source: str
) -> list[NightReportTextItem]:
    """Parse one ``*_md.json`` payload into typed items.

    ``raw`` is the JSON-decoded body. ``day_obs`` and ``source`` (the object
    key) are used only for diagnostics. Items that fail validation are
    skipped with a warning rather than failing the whole report.
    """
    if isinstance(raw, list):
        if day_obs < NEW_FORMAT_CUTOFF:
            log.warning(
                "nr_text.shape_date_mismatch",
                source=source,
                day_obs=day_obs,
                shape="list",
                expected="object",
            )
        return _validate_items(raw, source=source)
    if isinstance(raw, dict):
        if day_obs >= NEW_FORMAT_CUTOFF:
            log.warning(
                "nr_text.shape_date_mismatch",
                source=source,
                day_obs=day_obs,
                shape="object",
                expected="list",
            )
        return _validate_items(_convert_old(raw, source=source), source=source)
    log.warning("nr_text.unsupported_top_level", source=source, kind=type(raw).__name__)
    return []


def _validate_items(
    items: Sequence[object], *, source: str
) -> list[NightReportTextItem]:
    """Validate each candidate item, skipping (and logging) bad ones."""
    out: list[NightReportTextItem] = []
    for item in items:
        try:
            out.append(_ITEM_ADAPTER.validate_python(item))
        except ValidationError as exc:
            log.warning(
                "nr_text.invalid_item",
                source=source,
                item=item,
                errors=exc.errors(include_url=False, include_input=False),
            )
    return out


def _convert_old(raw: dict[str, object], *, source: str) -> list[dict[str, object]]:
    """Convert the pre-2026-01-08 object format to new-format dicts.

    Item type is inferred from each value's shape; the map key becomes both
    ``key`` and ``title``. Link items rename ``label`` -> ``text`` to match
    the new links shape. Unrecognised values are skipped with a warning.

    The numbered ``text_NNN`` strings are the exception: their keys are not
    titles, so they become one multiline item, joined in key order, where
    the first of them stood.
    """
    numbered = {
        key: value.strip("\n")
        for key, value in raw.items()
        if key.startswith(_OLD_TEXT_PREFIX) and isinstance(value, str)
    }
    joined = "\n\n".join(text for _, text in sorted(numbered.items()) if text)
    converted: list[dict[str, object]] = []
    for key, value in raw.items():
        if key in numbered:
            if joined:
                converted.append(
                    {
                        "type": "multiline",
                        "key": _OLD_TEXT_KEY,
                        "title": _OLD_TEXT_TITLE,
                        "content": joined,
                    }
                )
                joined = ""
        elif isinstance(value, str):
            converted.append(
                {"type": "multiline", "key": key, "title": key, "content": value}
            )
        elif isinstance(value, dict):
            converted.append(
                {"type": "keyvalues", "key": key, "title": key, "content": value}
            )
        elif isinstance(value, list) and all(
            isinstance(item, dict)
            and isinstance(item.get("label"), str)
            and isinstance(item.get("url"), str)
            for item in value
        ):
            converted.append(
                {
                    "type": "links",
                    "key": key,
                    "title": key,
                    "content": [
                        {"text": item["label"], "url": item["url"]} for item in value
                    ],
                }
            )
        else:
            log.warning("nr_text.skip_old_item", source=source, key=key)
    return converted
