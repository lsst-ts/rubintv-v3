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

"""run_rubintv entry point: host/port are flags only, never environment."""

from __future__ import annotations

from typing import Any

import pytest
import uvicorn
from lsst.ts.rubintv import run_rubintv
from lsst.ts.rubintv.run_rubintv import parse_args


def test_port_defaults_to_8000() -> None:
    assert parse_args([]).port == 8000


def test_env_rubintv_port_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    # RUBINTV_PORT belongs to Kubernetes: a Service named "rubintv" makes
    # the kubelet inject RUBINTV_PORT=tcp://<cluster-ip>:<port> into every
    # pod in the namespace, so the app must never read it — numeric or not.
    monkeypatch.setenv("RUBINTV_PORT", "tcp://10.106.28.210:8080")
    assert parse_args([]).port == 8000
    monkeypatch.setenv("RUBINTV_PORT", "9001")
    assert parse_args([]).port == 8000


def test_env_rubintv_host_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RUBINTV_HOST", "10.0.0.7")
    assert parse_args([]).host == "0.0.0.0"


def test_port_and_host_flags_win(monkeypatch: pytest.MonkeyPatch) -> None:
    # The container entrypoint passes --port explicitly (start.sh); the
    # injected environment must not matter.
    monkeypatch.setenv("RUBINTV_PORT", "tcp://10.106.28.210:8080")
    args = parse_args(["--port", "8080", "--host", "127.0.0.1"])
    assert args.port == 8080
    assert args.host == "127.0.0.1"


def test_main_serves_the_app_with_the_parsed_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The console script hands uvicorn the app by import string (so it is
    # built in the server process) along with the parsed host/port/level.
    calls: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: calls.append((app, kw)))
    monkeypatch.setattr("sys.argv", ["run_rubintv", "--port", "8080", "-l", "debug"])
    run_rubintv.main()
    assert calls == [
        (
            "lsst.ts.rubintv.main:app",
            {
                "host": "0.0.0.0",
                "port": 8080,
                "log_level": "debug",
                "workers": 1,
                "timeout_graceful_shutdown": 20,
            },
        )
    ]


def test_the_server_is_one_process_with_a_bounded_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The index, the pollers and the WebSocket registry are one process's:
    # WEB_CONCURRENCY, which uvicorn reads when not told a number, must not
    # start several. And uvicorn waits without limit for requests in flight
    # unless told otherwise: a slow download could outlast the pod's 30 s
    # grace period, and the kill that follows skips the app's cleanup.
    calls: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: calls.append((app, kw)))
    monkeypatch.setenv("WEB_CONCURRENCY", "4")
    run_rubintv.run_rubintv()
    ((app, kwargs),) = calls
    config = uvicorn.Config(app, **kwargs)
    assert config.workers == 1
    assert config.timeout_graceful_shutdown == 20


def test_env_log_level_trace_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    # "trace" is an advertised choice (uvicorn accepts it); it must parse.
    monkeypatch.setenv("RUBINTV_LOG_LEVEL", "trace")
    assert parse_args([]).log_level == "trace"


@pytest.mark.parametrize(
    ("asked", "level"),
    [
        ("WARN", "warning"),
        ("warn", "warning"),
        ("FATAL", "critical"),
        (" Info ", "info"),
    ],
)
def test_env_log_level_takes_the_stdlibs_other_names(
    monkeypatch: pytest.MonkeyPatch, asked: str, level: str
) -> None:
    # WARN and FATAL are level names to Python's logging (and to the app's
    # own log setup, which reads the same variable) but not to uvicorn:
    # they reach it as the names it knows.
    monkeypatch.setenv("RUBINTV_LOG_LEVEL", asked)
    assert parse_args([]).log_level == level
    assert parse_args(["-l", asked.strip()]).log_level == level


@pytest.mark.parametrize("asked", ["verbose", ""])
def test_env_log_level_invalid_falls_back_to_info(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], asked: str
) -> None:
    # argparse never validates defaults against choices, so a typo'd env
    # level must be caught explicitly, not left to a KeyError deep inside
    # uvicorn. Caught, it must not stop the pod either (it would restart
    # for ever): the server runs at "info" and says why.
    monkeypatch.setenv("RUBINTV_LOG_LEVEL", asked)
    assert parse_args([]).log_level == "info"
    said = capsys.readouterr().err
    assert f"$RUBINTV_LOG_LEVEL: unknown level {asked!r}, using 'info'" in said


def test_log_level_flag_invalid_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A flag is typed by whoever is watching the command fail.
    monkeypatch.delenv("RUBINTV_LOG_LEVEL", raising=False)
    with pytest.raises(SystemExit):
        parse_args(["-l", "verbose"])


def test_log_level_flag_beats_bad_env(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("RUBINTV_LOG_LEVEL", "verbose")
    assert parse_args(["-l", "debug"]).log_level == "debug"
    assert capsys.readouterr().err == ""


def test_configure_logging_accepts_trace(monkeypatch: pytest.MonkeyPatch) -> None:
    # The stdlib has no TRACE level; configure_logging must map it to DEBUG
    # rather than KeyError-ing app startup (CrashLoopBackOff when an operator
    # turns logging up). A name it doesn't know gets INFO, and says so.
    import io

    from lsst.ts.rubintv.logging import configure_logging, get_logger

    def lines_at(level: str) -> str:
        # Swapped only while configured this way (see the test below).
        out = io.StringIO()
        with monkeypatch.context() as patched:
            patched.setattr("sys.stdout", out)
            configure_logging(json_logs=True, level=level)
            get_logger("test").debug("a.debug.line")
            get_logger("test").info("an.info.line")
        return out.getvalue()

    try:
        trace = lines_at("trace")
        assert "a.debug.line" in trace and "an.info.line" in trace
        unknown = lines_at("unknown-level")
        assert "a.debug.line" not in unknown and "an.info.line" in unknown
        assert "logging.level.unknown" in unknown
    finally:
        configure_logging(json_logs=False, level="INFO")  # restore default


def test_json_logs_render_the_traceback(monkeypatch: pytest.MonkeyPatch) -> None:
    # JSONRenderer leaves exc_info as a bare ``true`` unless a processor
    # formats it first — which hid the reason for every poll failure in
    # production logs.
    import io
    import json

    from lsst.ts.rubintv.logging import configure_logging, get_logger

    # The logger factory binds sys.stdout at configure time, so swap it only
    # for the JSON configuration and restore before reconfiguring: a logger
    # left bound to a per-test stream breaks later tests when it is closed.
    out = io.StringIO()
    with monkeypatch.context() as patched:
        patched.setattr("sys.stdout", out)
        configure_logging(json_logs=True)
        try:
            raise ConnectionError("endpoint unreachable")
        except ConnectionError:
            get_logger("test").exception("poll.current.error")
    configure_logging(json_logs=False, level="INFO")  # restore default
    record = json.loads(out.getvalue())
    assert "exc_info" not in record
    assert "ConnectionError: endpoint unreachable" in record["exception"]


def test_configure_logging_silences_uvicorns_access_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # CorrelationMiddleware's http.request is the access log; uvicorn's own
    # plain-text line would log every request a second time.
    import logging

    from lsst.ts.rubintv.logging import configure_logging

    access = logging.getLogger("uvicorn.access")
    monkeypatch.setattr(access, "disabled", False)
    configure_logging(json_logs=False, level="INFO")
    assert access.disabled


def test_debug_leaves_websockets_frame_chatter_to_trace() -> None:
    # At debug, websockets (through uvicorn.error) logged every frame and
    # every keepalive ping and pong; ws.frame.sent already counts the frames.
    # Connection state and failures still pass, and "trace" keeps the lot.
    import logging

    from lsst.ts.rubintv.logging import configure_logging

    errors = logging.getLogger("uvicorn.error")

    def passes(msg: str) -> bool:
        record = errors.makeRecord(
            errors.name, logging.DEBUG, __file__, 0, msg, (), None
        )
        return bool(errors.filter(record))

    try:
        configure_logging(json_logs=False, level="DEBUG")
        assert not passes("% sending keepalive ping")
        assert not passes("> %s")
        assert not passes("< %s")
        assert passes("! failing connection with code %d")
        assert passes("= connection is OPEN")
        configure_logging(json_logs=False, level="trace")
        assert passes("% sending keepalive ping")
        assert passes("> %s")
    finally:
        configure_logging(json_logs=False, level="INFO")  # restore default
