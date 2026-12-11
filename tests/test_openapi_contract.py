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

"""The committed API contract matches the app.

``openapi.json`` and the frontend's ``web/src/lib/api-types.ts`` are
generated from the app and committed. Nothing regenerates them when a
route or a response model changes, and they have gone stale that way more
than once: the frontend then type-checks against an API that is no longer
the one served. This is the first half of the check; CI regenerates the
types from this file and compares them for the second.
"""

from __future__ import annotations

import json
from pathlib import Path

from lsst.ts.rubintv.app import create_app
from lsst.ts.rubintv.config.settings import Settings

from tests.conftest import CONFIG_PATH

COMMITTED = Path(__file__).parent.parent / "openapi.json"

REGENERATE = (
    "openapi.json is out of date with the app. Regenerate it and the "
    "frontend's types: write create_app(Settings(site='test', path_prefix=''))"
    ".openapi(), with info.version set to the committed one, as "
    "json.dumps(spec, indent=2) and a final newline; then run "
    "`npm run gen:api` in web/."
)


def test_the_committed_openapi_document_is_the_apps() -> None:
    settings = Settings(
        site="test",
        models_path=CONFIG_PATH,
        cache_dir=None,
        redis_url=None,
        path_prefix="",
    )
    spec = create_app(settings).openapi()
    committed = json.loads(COMMITTED.read_text())
    # The app's version comes from the checkout's tags; the committed
    # document pins it, so that a new commit doesn't change the file.
    spec["info"]["version"] = committed["info"]["version"]
    assert spec == committed, REGENERATE
    # Written the one way, so regenerating an unchanged API changes nothing.
    assert COMMITTED.read_text() == json.dumps(spec, indent=2) + "\n", REGENERATE
