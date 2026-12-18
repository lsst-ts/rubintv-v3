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

"""Night-report text normalisation: new typed array + old object format."""

from __future__ import annotations

from typing import Any

import pytest
from lsst.ts.rubintv.data import nrtext
from lsst.ts.rubintv.data.nrtext import parse_text_items

NEW = "2026-04-10"  # on/after cutoff
OLD = "2025-12-01"  # before cutoff


def _src(day: str) -> str:
    return f"lsstcam/{day}/night_report/summary_md.json"


def test_new_format_all_three_types() -> None:
    raw = [
        {"type": "multiline", "title": "M", "content": "text"},
        {"type": "keyvalues", "title": "K", "content": {"a": "1"}},
        {
            "type": "links",
            "title": "L",
            "content": [{"text": "t", "url": "https://x/t"}],
        },
    ]
    items = parse_text_items(raw, day_obs=NEW, source=_src(NEW))
    assert [i.type for i in items] == ["multiline", "keyvalues", "links"]
    assert items[1].content == {"a": "1"}
    assert items[2].content[0].text == "t"


def test_new_format_drops_invalid_item_but_keeps_rest() -> None:
    raw = [
        {"type": "multiline", "title": "ok", "content": "text"},
        {"type": "keyvalues", "title": "bad", "content": "not-a-dict"},
        {"type": "mystery", "title": "unknown", "content": "x"},
    ]
    items = parse_text_items(raw, day_obs=NEW, source=_src(NEW))
    assert [i.title for i in items] == ["ok"]


def test_keyvalues_with_a_number_or_null_keeps_the_section() -> None:
    # One value that isn't a string used to fail the whole item, and the
    # section vanished from the page. Scalars are shown as JSON spells them;
    # a null is an empty value, so its key still shows.
    content = {"seeing": 0.8, "visits": 412, "closed": False, "note": None, "s": "x"}
    shown = {"seeing": "0.8", "visits": "412", "closed": "false", "note": "", "s": "x"}
    new = [{"type": "keyvalues", "title": "Conditions", "content": content}]
    items = parse_text_items(new, day_obs=NEW, source=_src(NEW))
    assert [i.title for i in items] == ["Conditions"]
    assert items[0].content == shown
    # The old format's sections pass through the same model.
    items = parse_text_items({"Conditions": content}, day_obs=OLD, source=_src(OLD))
    assert [i.title for i in items] == ["Conditions"]
    assert items[0].content == shown


def test_keyvalues_with_a_nested_value_is_still_dropped() -> None:
    # A list or an object has no one string to show for it.
    for nested in ([1, 2], {"a": 1}):
        raw = [{"type": "keyvalues", "title": "K", "content": {"k": nested}}]
        assert parse_text_items(raw, day_obs=NEW, source=_src(NEW)) == []


def test_new_format_links_may_call_their_text_label() -> None:
    # The old format (and the app before this one) names it "label"; a
    # writer that moved to the new format and kept the name loses no links.
    raw = [
        {
            "type": "links",
            "title": "L",
            "content": [
                {"label": "Logbook", "url": "https://x/log"},
                {"text": "Plan", "label": "ignored", "url": "https://x/plan"},
            ],
        },
    ]
    items = parse_text_items(raw, day_obs=NEW, source=_src(NEW))
    assert len(items) == 1
    links = items[0]
    assert isinstance(links, nrtext.LinksText)
    assert [link.text for link in links.content] == ["Logbook", "Plan"]
    # Neither name: still not a link.
    raw = [{"type": "links", "title": "L", "content": [{"url": "https://x/log"}]}]
    assert parse_text_items(raw, day_obs=NEW, source=_src(NEW)) == []


def test_old_format_infers_types_by_value_shape() -> None:
    raw = {
        "Summary": "free text",
        "Conditions": {"seeing": "0.8"},
        "Refs": [{"label": "Logbook", "url": "https://x/log"}],
    }
    items = parse_text_items(raw, day_obs=OLD, source=_src(OLD))
    by_title = {i.title: i for i in items}
    assert by_title["Summary"].type == "multiline"
    assert by_title["Summary"].content == "free text"
    assert by_title["Conditions"].type == "keyvalues"
    assert by_title["Conditions"].content == {"seeing": "0.8"}
    # label -> text rename so old links match the new shape.
    refs = by_title["Refs"]
    assert refs.type == "links"
    assert refs.content[0].text == "Logbook"
    assert refs.content[0].url == "https://x/log"
    # The map key is preserved as both key and title.
    assert refs.key == "Refs"


def test_old_format_numbered_text_becomes_one_efficiency_item() -> None:
    # text_NNN keys are slots, not titles: the strings are joined in key
    # order (not file order) under one title, where the first one stood.
    raw = {
        "Notes": "before",
        "text_020": "gaps\n",
        "Conditions": {"seeing": "0.8"},
        "text_010": "shutter times\n",
    }
    items = parse_text_items(raw, day_obs=OLD, source=_src(OLD))
    assert [i.title for i in items] == ["Notes", "Efficiency", "Conditions"]
    efficiency = items[1]
    assert efficiency.type == "multiline"
    assert efficiency.key == "efficiency"
    assert efficiency.content == "shutter times\n\ngaps"


def test_old_format_empty_numbered_text_makes_no_item() -> None:
    raw = {"text_010": "", "text_020": "\n"}
    assert parse_text_items(raw, day_obs=OLD, source=_src(OLD)) == []
    # One empty slot doesn't leave a gap in the others.
    raw = {"text_010": "", "text_020": "gaps"}
    (item,) = parse_text_items(raw, day_obs=OLD, source=_src(OLD))
    assert (item.title, item.content) == ("Efficiency", "gaps")


def test_old_format_numbered_key_that_is_not_text_keeps_its_key() -> None:
    # Only strings are joined; another shape under a text_ key is converted
    # by its shape, as any other key is.
    raw = {"text_010": "shutter times", "text_020": {"open": "80%"}}
    items = parse_text_items(raw, day_obs=OLD, source=_src(OLD))
    assert [(i.title, i.type) for i in items] == [
        ("Efficiency", "multiline"),
        ("text_020", "keyvalues"),
    ]


def test_old_format_skips_unrecognised_value() -> None:
    raw = {"weird": 42, "ok": "text"}
    items = parse_text_items(raw, day_obs=OLD, source=_src(OLD))
    assert [i.title for i in items] == ["ok"]


def test_old_format_links_require_label_and_url() -> None:
    # A list whose items lack label/url is not links; it's skipped.
    raw = {"bad": [{"text": "t", "url": "u"}]}
    items = parse_text_items(raw, day_obs=OLD, source=_src(OLD))
    assert items == []


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "JavaScript:alert(1)",
        "  javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "vbscript:msgbox(1)",
        "file:///etc/passwd",
        "//elsewhere.example/x",
        "elsewhere.example/x",
        "",
    ],
)
def test_links_with_unsafe_url_scheme_are_rejected(url: str) -> None:
    # Night-report text is operator-authored; a javascript: (or data:) URL
    # must not survive parsing, or it would reach an <a href> and run in this
    # origin. What passes is a short list of schemes, so one nobody thought
    # to name is refused with the rest.
    raw = [
        {
            "type": "links",
            "title": "L",
            "content": [{"text": "x", "url": url}],
        },
    ]
    # The whole links item fails validation (one bad url) and is dropped.
    assert parse_text_items(raw, day_obs=NEW, source=_src(NEW)) == []


def test_links_allow_http_https_and_relative() -> None:
    raw = [
        {
            "type": "links",
            "title": "L",
            "content": [
                {"text": "a", "url": "https://example.org/x"},
                {"text": "b", "url": "http://example.org/y"},
                {"text": "c", "url": "/rubintv/local/lsstcam"},
            ],
        },
    ]
    items = parse_text_items(raw, day_obs=NEW, source=_src(NEW))
    assert len(items) == 1
    assert [link.url for link in items[0].content] == [
        "https://example.org/x",
        "http://example.org/y",
        "/rubintv/local/lsstcam",
    ]


def test_unsupported_top_level_returns_empty() -> None:
    assert parse_text_items("just a string", day_obs=NEW, source=_src(NEW)) == []
    assert parse_text_items(42, day_obs=NEW, source=_src(NEW)) == []


def test_shape_date_mismatch_still_parses() -> None:
    # Shape drives parsing; the date only flags an anomaly. A list dated
    # before the cutoff is still parsed as new-format.
    raw = [{"type": "multiline", "title": "M", "content": "text"}]
    items = parse_text_items(raw, day_obs=OLD, source=_src(OLD))
    assert [i.type for i in items] == ["multiline"]
    # An object dated after the cutoff is still converted as old-format.
    items2 = parse_text_items({"S": "v"}, day_obs=NEW, source=_src(NEW))
    assert items2[0].type == "multiline"
    assert items2[0].content == "v"


def test_shape_date_mismatch_is_not_a_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The old (object) format is what is written today, so every current
    # report is "mismatched": at warning level that was a line per text file
    # per fetch, burying the warnings that mean something.
    logged: list[tuple[str, str]] = []

    class Recorder:
        def __getattr__(self, level: str) -> Any:
            return lambda event, **_fields: logged.append((level, event))

    monkeypatch.setattr(nrtext, "log", Recorder())
    parse_text_items({"text_010": "v"}, day_obs=NEW, source=_src(NEW))
    parse_text_items(
        [{"type": "multiline", "title": "M", "content": "text"}],
        day_obs=OLD,
        source=_src(OLD),
    )
    assert logged == [("debug", "nr_text.shape_date_mismatch")] * 2


def test_links_reject_protocol_relative_urls() -> None:
    # "//host/path" passes the "/" prefix check textually but browsers
    # resolve it to an *external* origin — it must not pass as site-relative.
    raw = [
        {
            "type": "links",
            "title": "L",
            "content": [{"text": "x", "url": "//evil.example/login"}],
        },
    ]
    assert parse_text_items(raw, day_obs=NEW, source=_src(NEW)) == []


@pytest.mark.parametrize(
    "url",
    [
        "/\\evil.example/login",
        "\\/evil.example/login",
        "/\t/evil.example/login",
        "/\n/evil.example/login",
        "/\r/evil.example/login",
        "https:\\\\evil.example/login",
        "/rubintv/local\x00/lsstcam",
        "/rubintv/local\x7f/lsstcam",
    ],
)
def test_links_reject_urls_a_browser_would_read_as_another_site(url: str) -> None:
    # A browser takes a backslash for a slash and drops tabs and newlines
    # before resolving, so each of the first five is "//evil.example/login"
    # to it though none starts with "//". No real link holds a backslash or
    # a control character, so any is refused.
    raw = [
        {
            "type": "links",
            "title": "L",
            "content": [{"text": "x", "url": url}],
        },
    ]
    assert parse_text_items(raw, day_obs=NEW, source=_src(NEW)) == []
