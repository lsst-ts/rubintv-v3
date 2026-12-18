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

"""The container entrypoint, scripts/start.sh: the exp_checker install.

The script is run for real, with ``git``, ``sed``, ``uv`` and ``timeout``
replaced by stubs on ``PATH`` that write down how they were called. No
test waits on a clock: the ``timeout`` stub either reports the deadline as
hit or runs the command it was given.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "start.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")

# What the stubs append to the file named by $CALLS, one line a call.
_GIT_CLONES = (
    'echo "git $*" >> "$CALLS"\n'
    # The clone's last argument is its target directory.
    'mkdir -p "${@: -1}" && : > "${@: -1}/requirements.txt"\n'
)
_GIT_FAILS = 'echo "git $*" >> "$CALLS"\nexit 128\n'
_TIMEOUT_RUNS_IT = 'echo "timeout $1" >> "$CALLS"\nshift\nexec "$@"\n'
_TIMEOUT_DEADLINE_HIT = 'echo "timeout $1" >> "$CALLS"\nexit 124\n'

Run = Callable[..., tuple[subprocess.CompletedProcess[str], list[str]]]


@pytest.fixture
def run_start(tmp_path: Path) -> Run:
    """Run start.sh with exp_checker enabled and every tool stubbed."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls.log"

    def stub(name: str, body: str) -> None:
        path = bin_dir / name
        path.write_text("#!/bin/bash\n" + body)
        path.chmod(0o755)

    stub("sed", 'echo "sed $*" >> "$CALLS"\n')
    # Stands in for the install and, last of all, for the app itself.
    stub("uv", 'echo "uv $* PYTHONPATH=$PYTHONPATH" >> "$CALLS"\n')

    def run(
        *, timeout: str, git: str = _GIT_CLONES, **env: str
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        stub("timeout", timeout)
        stub("git", git)
        proc = subprocess.run(
            ["bash", str(SCRIPT)],
            env={
                "PATH": f"{bin_dir}:/usr/bin:/bin",
                "CALLS": str(calls),
                "RUBINTV_EXP_CHECKER_ENABLED": "true",
                "EXP_CHECKER_DIR": str(tmp_path / "src"),
                **env,
            },
            capture_output=True,
            text=True,
            check=False,
        )
        return proc, calls.read_text().splitlines()

    return run


def test_an_install_that_hits_the_deadline_still_starts_the_app(
    run_start: Run,
) -> None:
    proc, calls = run_start(timeout=_TIMEOUT_DEADLINE_HIT)

    assert proc.returncode == 0
    assert calls[0] == "timeout 600"
    assert "exp_checker install timed out after 600s" in proc.stderr
    # The app is launched, without the clone's tree on its import path.
    assert calls[-1] == "uv run --no-sync run_rubintv --port 8080 PYTHONPATH="


def test_the_install_deadline_can_be_set(run_start: Run) -> None:
    proc, calls = run_start(
        timeout=_TIMEOUT_DEADLINE_HIT, EXP_CHECKER_INSTALL_TIMEOUT="45"
    )

    assert calls[0] == "timeout 45"
    assert "exp_checker install timed out after 45s" in proc.stderr


def test_an_install_inside_the_deadline_runs_as_before(
    run_start: Run, tmp_path: Path
) -> None:
    src = tmp_path / "src"

    proc, calls = run_start(timeout=_TIMEOUT_RUNS_IT, EXP_CHECKER_REF="v1.2")

    assert proc.returncode == 0
    assert "exp_checker install" not in proc.stderr
    repo = "https://github.com/lsst-sitcom/rubin_exp_checker.git"
    assert calls == [
        "timeout 600",
        f"git clone --depth 1 --branch v1.2 {repo} {src}",
        f"sed -i s/^psycopg2$/psycopg2-binary/ {src}/requirements.txt",
        f"uv pip install {src} -r {src}/requirements.txt PYTHONPATH=",
        f"uv run --no-sync run_rubintv --port 8080 PYTHONPATH={src}/python",
    ]


def test_a_failed_install_is_not_reported_as_a_timeout(run_start: Run) -> None:
    proc, calls = run_start(timeout=_TIMEOUT_RUNS_IT, git=_GIT_FAILS)

    assert proc.returncode == 0
    assert "exp_checker install failed; continuing without it" in proc.stderr
    assert "timed out" not in proc.stderr
    assert calls[-1] == "uv run --no-sync run_rubintv --port 8080 PYTHONPATH="
