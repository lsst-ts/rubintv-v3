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

"""Config loader: valid parse, defaults, fail-loud behaviour, site
filtering."""

from __future__ import annotations

import ast
from importlib.resources import files
from pathlib import Path

import pytest
import yaml
from lsst.ts.rubintv.config.loader import ConfigError, load_models
from lsst.ts.rubintv.config.models import Models

# Packaged copy of the models YAML — the single source of truth.
CONFIG_PATH = Path(str(files("lsst.ts.rubintv.models").joinpath("models_data.yaml")))


def test_loads_sample_config() -> None:
    models = load_models(CONFIG_PATH, site="test")

    test_loc = models.location("test")
    assert test_loc is not None
    assert test_loc.bucket == "rubintv-local"
    # camera_groups resolved to Camera objects, de-duplicated, in order.
    assert [c.name for c in test_loc.cameras] == ["lsstcam", "auxtel", "allsky"]


def test_channel_label_defaults_to_title() -> None:
    models = load_models(CONFIG_PATH, site="test")
    lsstcam = models.location("test").camera("lsstcam")  # type: ignore[union-attr]
    assert lsstcam is not None
    witness = lsstcam.channel("witness_detector")
    assert witness is not None
    assert witness.label == "Witness Detector"


def test_per_day_flag_parsed() -> None:
    models = load_models(CONFIG_PATH, site="test")
    lsstcam = models.location("test").camera("lsstcam")  # type: ignore[union-attr]
    assert lsstcam.channel("day_movie").per_day is True  # type: ignore[union-attr]
    assert lsstcam.channel("witness_detector").per_day is False  # type: ignore[union-attr]


def test_live_view_flag_on_allsky() -> None:
    models = load_models(CONFIG_PATH, site="test")
    allsky = models.location("test").camera("allsky")  # type: ignore[union-attr]
    assert allsky is not None
    assert allsky.live_view is True
    lsstcam = models.location("test").camera("lsstcam")  # type: ignore[union-attr]
    assert lsstcam is not None
    assert lsstcam.live_view is False


def test_site_filtering_restricts_locations() -> None:
    # `usdf-k8s` site sees the four buckets it can reach.
    models = load_models(CONFIG_PATH, site="usdf-k8s")
    assert {loc.name for loc in models.locations} == {
        "usdf",
        "base-usdf",
        "tucson-usdf",
        "summit-usdf",
    }
    # `summit` site sees only its own bucket.
    summit = load_models(CONFIG_PATH, site="summit")
    assert {loc.name for loc in summit.locations} == {"summit"}


def test_unknown_site_fails_loud() -> None:
    with pytest.raises(ConfigError, match="unknown site"):
        load_models(CONFIG_PATH, site="not-a-site")


def test_metadata_columns_merged_from_global_map() -> None:
    """Top-level metadata_columns are merged onto the named camera."""
    models = load_models(CONFIG_PATH, site="test")
    lsstcam = models.location("test").camera("lsstcam")  # type: ignore[union-attr]
    assert "Retrieval fails" in lsstcam.metadata_columns  # type: ignore[union-attr]


def test_metadata_from_inheritance() -> None:
    """metadata_from copies columns from a source camera."""
    models = load_models(CONFIG_PATH, site="summit")
    # startracker_wide inherits from startracker_narrow.
    wide = models.location("summit").camera("startracker_wide")  # type: ignore[union-attr]
    assert wide is not None
    # The shared 'narrow' columns are present even though wide doesn't list
    # them.
    assert any("narrow" in c for c in wide.metadata_columns)
    # The metadata_from field is resolved to None after inheritance is applied.
    assert wide.metadata_from is None


def test_locked_columns_merged_from_global_map() -> None:
    """Top-level locked_columns are attached to the named camera."""
    models = load_models(CONFIG_PATH, site="test")
    lsstcam = models.location("test").camera("lsstcam")  # type: ignore[union-attr]
    assert "Retrieval fails" in lsstcam.locked_columns  # type: ignore[union-attr]
    # A camera without an entry has no locked columns.
    auxtel = models.location("test").camera("auxtel")  # type: ignore[union-attr]
    assert auxtel.locked_columns == []  # type: ignore[union-attr]


def test_locked_columns_inherited_via_metadata_from(tmp_path: Path) -> None:
    """locked_columns follow metadata_from inheritance, deduped with the
    child's."""
    cfg = tmp_path / "models.yaml"
    cfg.write_text(
        "locations:\n"
        "  - {name: loc, title: Loc, bucket_name: b, camera_groups: {G: [src, dst]}}\n"
        "cameras:\n"
        "  - {name: src, title: Src}\n"
        "  - {name: dst, title: Dst, metadata_from: src}\n"
        "locked_columns:\n"
        "  src: [Retrieval fails]\n"
        "  dst: [Retrieval fails, Other]\n"
    )
    models = load_models(cfg, site="here")
    dst = models.location("loc").camera("dst")  # type: ignore[union-attr]
    # Inherited from src, deduped against the child's own list (order
    # preserved).
    assert dst.locked_columns == ["Retrieval fails", "Other"]  # type: ignore[union-attr]


def test_locked_columns_must_be_a_list(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text(
        "locations:\n"
        "  - {name: loc, title: Loc, bucket_name: b, camera_groups: {G: [a]}}\n"
        "cameras:\n"
        "  - {name: a, title: A}\n"
        "locked_columns:\n"
        "  a: {Retrieval fails: nope}\n"
    )
    with pytest.raises(ConfigError, match="locked_columns for 'a' must be a list"):
        load_models(bad, site="here")


def test_admin_users_picked_up_from_admin_for() -> None:
    """admin_users on each location come from the global admin_for[site]
    list."""
    models = load_models(CONFIG_PATH, site="test")
    assert "testadmin" in models.location("test").admin_users  # type: ignore[union-attr]
    assert "*" in models.location("test").admin_users  # type: ignore[union-attr]


@pytest.mark.parametrize("site", ["base", "tucson"])
def test_an_admin_wildcard_is_honoured_as_written(site: str) -> None:
    # An open site is open because its entry says so: no second switch has
    # to agree, so a teststand whose values lack one still has its admins.
    models = load_models(CONFIG_PATH, site=site)
    assert models.locations
    for loc in models.locations:
        assert loc.admin_users == ["*"]


def test_only_the_open_sites_carry_the_admin_wildcard() -> None:
    # The wildcard makes every signed-in user an admin, so a new one in the
    # shipped file has to be a decision. ``local`` in particular sees the
    # real USDF buckets, and names the dev proxy's user instead.
    raw = yaml.safe_load(CONFIG_PATH.read_text())
    open_sites = {site for site, users in raw["admin_for"].items() if "*" in users}
    assert open_sites == {"base", "tucson", "test"}
    models = load_models(CONFIG_PATH, site="local")
    assert models.locations
    for loc in models.locations:
        assert loc.admin_users == ["localdev"]


def test_a_site_with_no_admin_for_entry_has_no_admins() -> None:
    models = load_models(CONFIG_PATH, site="gha")
    assert models.locations
    for loc in models.locations:
        assert loc.admin_users == []


def test_redis_detectors_and_admin_menus_parsed() -> None:
    models = load_models(CONFIG_PATH, site="test")
    assert any(d.name == "sfmSet0" for d in models.redis_detectors)
    menus = {m.title: m for m in models.admin_redis_menus}
    assert "AOS Pipeline" in menus
    # The head node acknowledges an AOS pipeline by its full name, and the
    # FAM menu's DANISH is a different pipeline from the other's.
    assert menus["AOS Pipeline"].readback_prefix == "AOS_"
    assert menus["AOS FAM Pipeline"].readback_prefix == "AOS_FAM_"
    assert menus["Selection strategy"].readback_prefix == ""


def test_every_copy_row_template_fills_to_valid_python() -> None:
    # The button's text is pasted into a notebook. A zero-padded seq
    # (``{seqNum:06}`` -> 000123) is a syntax error in Python 3, and so is
    # a brace too many, so fill each shipped template and parse it.
    # A site loads only its own locations, so go through every site.
    sites = yaml.safe_load(CONFIG_PATH.read_text())["bucket_configurations"]
    templates = {
        cam.name: cam.copy_row_template
        for site in sites
        for loc in load_models(CONFIG_PATH, site=site).locations
        for cam in loc.cameras
        if cam.copy_row_template
    }
    assert templates
    for name, template in templates.items():
        filled = template.replace("{dayObs}", "20260410").replace("{seqNum}", "123")
        try:
            tree = ast.parse(filled)
        except SyntaxError as exc:
            pytest.fail(f"{name}: {filled!r} is not valid Python: {exc}")
        data_id = ast.literal_eval(tree.body[0].value)  # type: ignore[attr-defined]
        assert data_id["day_obs"] == 20260410, name
        assert data_id["seq_num"] == 123, name


def test_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_models(tmp_path / "nope.yaml", site="here")


def test_unknown_camera_reference_fails_loud(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text(
        "cameras: []\n"
        "locations:\n"
        "  - name: local\n"
        "    title: Local\n"
        "    bucket: b\n"
        "    camera_groups:\n"
        "      Main: [ghost_camera]\n"
    )
    with pytest.raises(ConfigError, match="unknown camera 'ghost_camera'"):
        load_models(bad, site="here")


def test_duplicate_camera_fails_loud(tmp_path: Path) -> None:
    bad = tmp_path / "dup.yaml"
    bad.write_text(
        "cameras:\n  - {name: x, title: X}\n  - {name: x, title: X2}\nlocations: []\n"
    )
    with pytest.raises(ConfigError, match="duplicate camera"):
        load_models(bad, site="here")


def test_unknown_metadata_from_fails_loud(tmp_path: Path) -> None:
    bad = tmp_path / "bad_inherit.yaml"
    bad.write_text(
        "cameras:\n  - {name: a, title: A, metadata_from: ghost}\nlocations: []\n"
    )
    with pytest.raises(ConfigError, match="metadata_from unknown camera 'ghost'"):
        load_models(bad, site="here")


def _models_from(tmp_path: Path, text: str, site: str = "here") -> Models:
    cfg = tmp_path / "models.yaml"
    cfg.write_text(text)
    return load_models(cfg, site=site)


ONE_CAMERA = (
    "locations:\n  - {name: loc, title: Loc, bucket_name: b, camera_groups: {G: [a]}}\n"
)


def test_legacy_field_spellings_are_accepted(tmp_path: Path) -> None:
    # The YAML carries the old app's spellings: `color` beside `colour`,
    # camelCase mosaic fields. The modern spellings load
    # too, and either way the models hold the canonical names.
    models = _models_from(
        tmp_path,
        ONE_CAMERA + "cameras:\n"
        "  - name: a\n"
        "    title: A\n"
        "    channels:\n"
        "      - {name: c1, title: C1, color: '#f00'}\n"
        "      - {name: c2, title: C2, colour: '#0f0'}\n"
        "    mosaic_view_meta:\n"
        "      - {channel: c1, mediaType: video, metaColumns: [Exposure]}\n"
        "      - {channel: c2}\n",
    )
    cam = models.location("loc").camera("a")  # type: ignore[union-attr]
    assert cam is not None
    assert [c.colour for c in cam.channels] == ["#f00", "#0f0"]
    assert [(m.media_type, m.meta_columns) for m in cam.mosaic_view_meta] == [
        ("video", ["Exposure"]),
        ("image", []),
    ]


def test_global_column_maps_skip_names_that_are_not_cameras(tmp_path: Path) -> None:
    # The shared metadata/locked column maps may name cameras another site
    # defines; an unknown name is skipped, not an error.
    models = _models_from(
        tmp_path,
        ONE_CAMERA + "cameras:\n  - {name: a, title: A}\n"
        "metadata_columns:\n  a: {Exposure: seconds}\n  ghost: {X: y}\n"
        "locked_columns:\n  a: [Exposure]\n  ghost: [X]\n",
    )
    cam = models.location("loc").camera("a")  # type: ignore[union-attr]
    assert cam is not None
    assert cam.metadata_columns == {"Exposure": "seconds"}
    assert cam.locked_columns == ["Exposure"]


def test_a_camera_in_two_groups_is_listed_once(tmp_path: Path) -> None:
    models = _models_from(
        tmp_path,
        "locations:\n"
        "  - {name: loc, title: Loc, bucket_name: b,"
        " camera_groups: {G1: [a, b], G2: [b]}}\n"
        "cameras:\n  - {name: a, title: A}\n  - {name: b, title: B}\n",
    )
    assert [c.name for c in models.location("loc").cameras] == ["a", "b"]  # type: ignore[union-attr]


def test_a_site_sees_only_its_own_locations(tmp_path: Path) -> None:
    # bucket_configurations filters by site; a file without one is loaded
    # whole, whatever the site.
    locations = (
        "locations:\n"
        "  - {name: one, title: One, bucket_name: b1, camera_groups: {}}\n"
        "  - {name: two, title: Two, bucket_name: b2, camera_groups: {}}\n"
        "cameras: []\n"
    )
    assert {loc.name for loc in _models_from(tmp_path, locations).locations} == {
        "one",
        "two",
    }
    text = locations + "bucket_configurations:\n  here: [one]\n"
    assert [loc.name for loc in _models_from(tmp_path, text, "here").locations] == [
        "one"
    ]


def test_explicit_primary_channel_must_be_one_of_the_cameras(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="primary_channel 'ghost'"):
        _models_from(
            tmp_path,
            ONE_CAMERA + "cameras:\n"
            "  - name: a\n"
            "    title: A\n"
            "    primary_channel: ghost\n"
            "    channels: [{name: c1, title: C1}]\n",
        )


def test_admin_menu_items_accept_strings_or_labels(tmp_path: Path) -> None:
    models = _models_from(
        tmp_path,
        "locations: []\ncameras: []\n"
        "admin_redis_menus:\n"
        "  - {title: T, key: K, items: [PLAIN, {label: LABELLED}]}\n",
    )
    assert [i.label for i in models.admin_redis_menus[0].items] == [
        "PLAIN",
        "LABELLED",
    ]
    with pytest.raises(ValueError, match="invalid admin redis menu item"):
        _models_from(
            tmp_path,
            "locations: []\ncameras: []\n"
            "admin_redis_menus:\n  - {title: T, key: K, items: [{nope: 1}]}\n",
        )


@pytest.mark.parametrize(
    ("section", "message"),
    [
        ("metadata_columns:\n  a: [Exposure]\n", "metadata_columns for 'a' must be"),
        ("bucket_configurations:\n  here: one\n", r"bucket_configurations\['here'\]"),
        ("admin_for: [alice]\n", "admin_for must be a mapping"),
    ],
    ids=["metadata-columns", "bucket-configurations", "admin-for"],
)
def test_malformed_top_level_sections_fail_loud(
    tmp_path: Path, section: str, message: str
) -> None:
    text = ONE_CAMERA + "cameras:\n  - {name: a, title: A}\n" + section
    with pytest.raises(ConfigError, match=message):
        _models_from(tmp_path, text)


# --- What the loader refuses -------------------------------------------------
#
# Each of these loaded without a word before, and the app ran on a config
# other than the one written.

CAMERA_A = "cameras:\n  - {name: a, title: A}\n"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (
            ONE_CAMERA + CAMERA_A + "bucket_configuration:\n  here: [loc]\n",
            r"unknown top-level key\(s\) \['bucket_configuration'\]",
        ),
        (
            "locations:\n"
            "  - {name: loc, title: Loc, bucket_name: b, endpointurl: 'https://s3'}\n"
            "cameras: []\n",
            r"location 'loc': endpointurl: Extra inputs are not permitted",
        ),
        (
            ONE_CAMERA + "cameras:\n  - {name: a, title: A, text_color: '#fff'}\n",
            r"camera 'a': text_color: Extra inputs are not permitted",
        ),
        (
            ONE_CAMERA + "cameras:\n  - name: a\n    title: A\n"
            "    channels: [{name: c1, title: C1, perday: true}]\n",
            r"camera 'a' channel 'c1': perday: Extra inputs are not permitted",
        ),
        (
            ONE_CAMERA + "cameras:\n  - name: a\n    title: A\n"
            "    time_since_clock: {label: Since, colour: '#fff'}\n",
            r"camera 'a' time_since_clock: colour: Extra inputs",
        ),
        (
            # The old app's picture buttons: nothing draws them, so their
            # keys are unknown ones now.
            ONE_CAMERA + "cameras:\n  - name: a\n    title: A\n    logo: A.jpg\n"
            "    extra_buttons: [{title: M, name: m, linkURL: mosaic}]\n",
            r"camera 'a': logo: Extra inputs are not permitted; "
            r"extra_buttons: Extra inputs",
        ),
        (
            "locations: []\ncameras: []\n"
            "redis_detectors: [{key: K, name: n, colour: red}]\n",
            r"redis detector 'n': colour: Extra inputs",
        ),
        (
            "locations: []\ncameras: []\n"
            "admin_redis_menus: [{title: T, key: K, items: [A], default: A}]\n",
            r"admin menu 'T': default: Extra inputs",
        ),
    ],
    ids=[
        "top-level",
        "location",
        "camera",
        "channel",
        "clock",
        "button",
        "detector",
        "menu",
    ],
)
def test_a_key_nothing_reads_is_refused(
    tmp_path: Path, text: str, message: str
) -> None:
    # A misspelt key was dropped and its default used: `endpointurl` left a
    # location polling the default endpoint, and `bucket_configuration`
    # switched off the filter by site.
    with pytest.raises(ConfigError, match=message):
        _models_from(tmp_path, text)


def test_a_key_written_twice_in_one_mapping_is_refused(tmp_path: Path) -> None:
    # YAML keeps the last of them and says nothing: the second list would
    # have replaced the first one's admins.
    text = (
        "locations: []\ncameras: []\n"
        "admin_for:\n  summit: [alice]\n  base: [bob]\n  summit: [carol]\n"
    )
    with pytest.raises(ConfigError, match=r"key 'summit' is written twice .*line 6"):
        _models_from(tmp_path, text)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (
            "locations:\n"
            "  - {name: loc, title: One, bucket_name: b}\n"
            "  - {name: loc, title: Two, bucket_name: c}\n"
            "cameras: []\n",
            r"duplicate location definition: \['loc'\]",
        ),
        (
            ONE_CAMERA + "cameras:\n  - name: a\n    title: A\n"
            "    channels: [{name: c1, title: One}, {name: c1, title: Two}]\n",
            r"camera 'a' defines channel\(s\) \['c1'\] more than once",
        ),
        (
            "locations: []\ncameras: []\n"
            "redis_detectors: [{key: K1, name: n}, {key: K2, name: n}]\n",
            r"redis_detectors repeat the name\(s\) \['n'\]",
        ),
        (
            "locations: []\ncameras: []\n"
            "redis_detectors: [{key: K, name: n1}, {key: K, name: n2}]\n",
            r"redis_detectors repeat the key\(s\) \['K'\]",
        ),
        (
            "locations: []\ncameras: []\n"
            "admin_redis_menus: [{title: T1, key: K}, {title: T2, key: K}]\n",
            r"admin_redis_menus repeat the key\(s\) \['K'\]",
        ),
    ],
    ids=["location", "channel", "detector-name", "detector-key", "menu-key"],
)
def test_two_of_one_name_are_refused(tmp_path: Path, text: str, message: str) -> None:
    # The first used to win and the second was never seen.
    with pytest.raises(ConfigError, match=message):
        _models_from(tmp_path, text)


@pytest.mark.parametrize(
    ("section", "message"),
    [
        (
            "bucket_configurations:\n  here: [lco]\n",
            r"bucket_configurations\['here'\] names unknown location\(s\) \['lco'\]",
        ),
        (
            "bucket_configurations:\n  here: []\n",
            r"bucket_configurations\['here'\] lists no locations",
        ),
        ("admin_for:\n  here: mfl\n", r"admin_for\['here'\] must be a list"),
        ("cameras: {a: {title: A}}\n", "cameras must be a list of mappings"),
        (
            "admin_redis_menus: [{title: T, key: K, items: A}]\n",
            "admin menu 'T' items must be a list",
        ),
    ],
    ids=[
        "unknown-location",
        "no-locations",
        "admin-scalar",
        "cameras-mapping",
        "menu-items",
    ],
)
def test_a_site_or_section_of_the_wrong_shape_is_refused(
    tmp_path: Path, section: str, message: str
) -> None:
    # A misspelt location in a site's list left that site with no locations
    # at all; `admin_for: mfl` made admins of "m", "f" and "l".
    text = ONE_CAMERA + (CAMERA_A if "cameras" not in section else "") + section
    with pytest.raises(ConfigError, match=message):
        _models_from(tmp_path, text)


def test_a_misspelt_location_is_refused_whichever_site_is_loading(
    tmp_path: Path,
) -> None:
    # The file is checked whole, before the site's filter: a pod for one
    # site says so when another site's list is wrong.
    text = (
        ONE_CAMERA + CAMERA_A + "bucket_configurations:\n  here: [loc]\n"
        "  there: [lco]\n"
    )
    with pytest.raises(ConfigError, match="'there'.*unknown location"):
        _models_from(tmp_path, text, "here")


@pytest.mark.parametrize(
    ("camera", "message"),
    [
        (
            "    channels: [{name: c1, title: C1}]\n"
            "    mosaic_view_meta: [{channel: c2}]\n",
            "mosaic_view_meta names channel 'c2', which is not one of its channels",
        ),
        (
            "    channels: [{name: c1, title: C1}]\n"
            "    mosaic_view_meta: [{channel: c1, mediaType: vidoe}]\n",
            "camera 'a' mosaic tile 'c1': media_type: Input should be 'image' or",
        ),
        (
            '    channels: [{name: c1, title: C1, colour: "red\'; } body{}"}]\n',
            "camera 'a' channel 'c1': colour: .* is not a colour",
        ),
        (
            "    channels: [{name: mosaic, title: M}]\n",
            "channel name 'mosaic' is a word the app's own URLs use",
        ),
        (
            "    channels: [{name: 'a/b', title: M}]\n",
            "channel name 'a/b' must be lower-case letters",
        ),
        (
            "    channels: [{name: c1, title: C1, prefix: '../other'}]\n",
            "prefix: .*'../other' is not a single path segment",
        ),
    ],
    ids=["mosaic-channel", "media-type", "colour", "reserved", "slash", "prefix"],
)
def test_a_camera_field_of_the_wrong_form_is_refused(
    tmp_path: Path, camera: str, message: str
) -> None:
    text = ONE_CAMERA + "cameras:\n  - name: a\n    title: A\n" + camera
    with pytest.raises(ConfigError, match=message):
        _models_from(tmp_path, text)


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("admin", "location name 'admin' is a word the app's own URLs use"),
        ("''", "location name '' must be lower-case letters"),
        ("'..'", r"location name '\.\.' must be lower-case letters"),
        ("Summit", "location name 'Summit' must be lower-case letters"),
    ],
    ids=["reserved", "empty", "dots", "capital"],
)
def test_a_location_name_that_cannot_be_a_url_segment_is_refused(
    tmp_path: Path, name: str, message: str
) -> None:
    text = f"locations:\n  - {{name: {name}, title: T, bucket_name: b}}\ncameras: []\n"
    with pytest.raises(ConfigError, match=message):
        _models_from(tmp_path, text)


def test_a_camera_named_for_a_legacy_path_is_refused(tmp_path: Path) -> None:
    text = "locations: []\ncameras:\n  - {name: cluster-status, title: C}\n"
    with pytest.raises(ConfigError, match="camera name 'cluster-status' is a word"):
        _models_from(tmp_path, text)


@pytest.mark.parametrize("order", ["wide fast narrow", "narrow fast wide"])
def test_metadata_from_is_followed_through_a_chain_in_any_order(
    tmp_path: Path, order: str
) -> None:
    # wide inherits from fast, which inherits from narrow. Resolved one step
    # at a time in file order, wide got fast's columns before fast had any.
    rows = {
        "wide": "  - {name: wide, title: W, metadata_from: fast}\n",
        "fast": "  - {name: fast, title: F, metadata_from: narrow}\n",
        "narrow": "  - {name: narrow, title: N}\n",
    }
    text = (
        "locations:\n  - {name: loc, title: L, bucket_name: b,"
        " camera_groups: {G: [wide, fast, narrow]}}\n"
        "cameras:\n" + "".join(rows[name] for name in order.split()) + ""
        "metadata_columns:\n  narrow: {Exposure: seconds}\n  fast: {Rate: Hz}\n"
        "locked_columns:\n  narrow: [Exposure]\n"
    )
    loc = _models_from(tmp_path, text).location("loc")
    assert loc is not None
    columns = {c.name: sorted(c.metadata_columns) for c in loc.cameras}
    assert columns == {
        "wide": ["Exposure", "Rate"],
        "fast": ["Exposure", "Rate"],
        "narrow": ["Exposure"],
    }
    assert {c.name: c.locked_columns for c in loc.cameras}["wide"] == ["Exposure"]


def test_metadata_from_in_a_circle_is_refused(tmp_path: Path) -> None:
    text = (
        "locations: []\ncameras:\n"
        "  - {name: a, title: A, metadata_from: b}\n"
        "  - {name: b, title: B, metadata_from: a}\n"
    )
    with pytest.raises(
        ConfigError, match="metadata_from goes round in a circle: a -> b -> a"
    ):
        _models_from(tmp_path, text)


def test_the_reserved_names_cover_the_apps_own_paths() -> None:
    # The words a location, camera or channel may not be called are listed in
    # config/models.py, away from the routes that own them. A route added
    # without its word would let a config hide it; this reads the routes.
    import re

    from lsst.ts.rubintv.config.models import (
        RESERVED_CAMERA_NAMES,
        RESERVED_CHANNEL_NAMES,
        RESERVED_LOCATION_NAMES,
    )
    from lsst.ts.rubintv.spa import BACKEND_MOUNTS

    root = Path(__file__).resolve().parents[1]
    package = root / "python" / "lsst" / "ts" / "rubintv"
    fixed: dict[int, set[str]] = {0: set(), 1: set(), 2: set()}

    def note(path: str) -> None:
        for depth, part in enumerate(path.strip("/").split("/")[:3]):
            if part and not part.startswith((":", "{", "*")):
                fixed[depth].add(part)

    for path in re.findall(
        r'path: "([^"]+)"', (root / "web/src/routes.tsx").read_text()
    ):
        note(path)
    legacy = (package / "legacy_redirects.py").read_text()
    for path in re.findall(r'@router\.get\("([^"]+)"\)', legacy):
        note(path)
    assert BACKEND_MOUNTS
    fixed[0] |= BACKEND_MOUNTS
    fixed[0].add("assets")

    assert fixed[0] and fixed[2]
    assert fixed[0] <= RESERVED_LOCATION_NAMES
    assert fixed[1] <= RESERVED_CAMERA_NAMES
    assert fixed[2] <= RESERVED_CHANNEL_NAMES


def test_a_file_that_is_not_a_mapping_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="must hold a mapping at its top level"):
        _models_from(tmp_path, "- locations\n- cameras\n")


def test_camera_groups_of_the_wrong_shape_are_refused(tmp_path: Path) -> None:
    # `G: a` is a string, and iterating it would look for a camera per letter.
    text = (
        "locations:\n  - {name: loc, title: L, bucket_name: b,"
        " camera_groups: {G: abc}}\n" + CAMERA_A
    )
    with pytest.raises(ConfigError, match="location 'loc' camera_groups must map"):
        _models_from(tmp_path, text)
