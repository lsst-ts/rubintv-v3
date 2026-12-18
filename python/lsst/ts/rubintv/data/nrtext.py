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

Two things a writer may reasonably do are taken as meant, in either format.
A links item may name its text ``label``, as the old format does. A
key-values value may be a number, a boolean or null where a string is
expected: it is shown as JSON spells it (``0.8``, ``true``), and a null as
an empty value, so the key still shows.

Format is chosen by JSON *shape* (list -> new, object -> old); the
2026-01-08 cutoff is used only to note, at debug level, a file whose shape
disagrees with its date. It is no warning: the old format is still what is
written.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Annotated, Literal

from lsst.ts.rubintv.logging import get_logger
from pydantic import (
    BaseModel,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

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


def _is_control(char: str) -> bool:
    """Whether ``char`` is an ASCII control character (tab and newline
    among them)."""
    return ord(char) < 0x20 or ord(char) == 0x7F


class LinkItem(BaseModel):
    text: str
    url: str

    @model_validator(mode="before")
    @classmethod
    def _label_is_text(cls, data: object) -> object:
        """Take ``label`` for a missing ``text``: the old format's name for
        it, which a writer of the new format may have kept."""
        if isinstance(data, dict) and "text" not in data and "label" in data:
            return {**data, "text": data["label"]}
        return data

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
        # A browser reads "\" as "/" and drops tabs and newlines before it
        # resolves a URL, so "/\host/x" and "/<TAB>/host/x" are "//host/x"
        # to it: another site. No real link holds either.
        if "\\" in stripped or any(_is_control(char) for char in stripped):
            raise ValueError(f"backslash or control character in link url: {value!r}")
        return value


class MultilineText(BaseModel):
    type: Literal["multiline"]
    title: str
    content: str
    key: str | None = None


def _as_text(value: object) -> object:
    """A key-values value as the string to show for it.

    A number or boolean is spelt as in JSON, and a null is the empty
    string. Anything else is returned as it came: a string is what is
    wanted, and a list or an object is left for validation to refuse.
    """
    if value is None:
        return ""
    if isinstance(value, bool | int | float):
        return json.dumps(value)
    return value


class KeyValuesText(BaseModel):
    type: Literal["keyvalues"]
    title: str
    content: dict[str, str]
    key: str | None = None

    @field_validator("content", mode="before")
    @classmethod
    def _values_as_text(cls, value: object) -> object:
        """Make strings of the scalar values, so that one number or null
        among them doesn't cost the whole section."""
        if isinstance(value, dict):
            return {key: _as_text(item) for key, item in value.items()}
        return value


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
            log.debug(
                "nr_text.shape_date_mismatch",
                source=source,
                day_obs=day_obs,
                shape="list",
                expected="object",
            )
        return _validate_items(raw, source=source)
    if isinstance(raw, dict):
        if day_obs >= NEW_FORMAT_CUTOFF:
            log.debug(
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
