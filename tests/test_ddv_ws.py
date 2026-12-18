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

"""The DDV client/worker WebSocket relay."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import boto3
import pytest
import structlog
from fastapi import WebSocketDisconnect
from lsst.ts.rubintv.app import create_app
from lsst.ts.rubintv.config.settings import Settings
from lsst.ts.rubintv.ws import ddv as ddv_mod
from moto import mock_aws

from tests.conftest import CONFIG_PATH, TEST_BUCKET, PrefixedTestClient

CLIENT_WS = "/ws/ddv/client"
WORKER_WS = "/internal/ddv/worker"


@contextmanager
def run_app() -> Iterator[PrefixedTestClient]:
    # cache_dir=None: tests must never touch the real /scratch default.
    settings = Settings(
        models_path=CONFIG_PATH,
        site="test",
        poll_interval_seconds=0.05,
        cache_dir=None,
    )
    with mock_aws():
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket=TEST_BUCKET)
        with PrefixedTestClient(create_app(settings)) as client:
            yield client


class _Log:
    """Stands in for the relay's logger: records (level, event, fields)."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict[str, object]]] = []

    def __getattr__(self, level: str) -> Any:
        def record(event: str, **fields: object) -> None:
            self.events.append((level, event, fields))

        return record


def test_job_relayed_to_worker_and_result_back() -> None:
    with run_app() as app:
        with (
            app.websocket_connect(WORKER_WS) as worker,
            app.websocket_connect(CLIENT_WS) as client,
        ):
            client.send_text("do-work")
            assert worker.receive_text() == "do-work"
            worker.send_text("result")
            assert client.receive_text() == "result"


def test_job_queued_until_a_worker_connects() -> None:
    with run_app() as app:
        with app.websocket_connect(CLIENT_WS) as client:
            client.send_text("queued-job")
            # No worker yet; the job waits. A connecting worker picks it up.
            with app.websocket_connect(WORKER_WS) as worker:
                assert worker.receive_text() == "queued-job"
                worker.send_text("late-result")
                assert client.receive_text() == "late-result"


def test_busy_worker_queues_second_job() -> None:
    with run_app() as app:
        with (
            app.websocket_connect(WORKER_WS) as worker,
            app.websocket_connect(CLIENT_WS) as first,
            app.websocket_connect(CLIENT_WS) as second,
        ):
            first.send_text("job-1")
            assert worker.receive_text() == "job-1"
            # Worker is busy, so the second job queues until it finishes.
            second.send_text("job-2")
            worker.send_text("result-1")
            assert first.receive_text() == "result-1"
            assert worker.receive_text() == "job-2"
            worker.send_text("result-2")
            assert second.receive_text() == "result-2"


def test_jobs_spread_across_idle_workers() -> None:
    with run_app() as app:
        with (
            app.websocket_connect(WORKER_WS) as w1,
            app.websocket_connect(WORKER_WS) as w2,
            app.websocket_connect(CLIENT_WS) as client,
        ):
            client.send_text("job-1")
            client.send_text("job-2")
            # Both workers are idle, so each takes one job.
            got = {w1.receive_text(), w2.receive_text()}
            assert got == {"job-1", "job-2"}


def test_late_reply_for_departed_client_is_not_given_to_next_client() -> None:
    with run_app() as app:
        with app.websocket_connect(WORKER_WS) as worker:
            with app.websocket_connect(CLIENT_WS) as first:
                first.send_text("job-1")
                assert worker.receive_text() == "job-1"
            # `first` is gone while job-1 still runs on the worker. The worker
            # must stay busy: job-2 queues until job-1's (now unwanted) reply
            # arrives, and that reply must not be relayed to `second`.
            with app.websocket_connect(CLIENT_WS) as second:
                second.send_text("job-2")
                worker.send_text("result-1")
                assert worker.receive_text() == "job-2"
                worker.send_text("result-2")
                assert second.receive_text() == "result-2"


def test_client_gone_sentinel_is_not_relayed() -> None:
    with run_app() as app:
        with (
            app.websocket_connect(WORKER_WS) as worker,
            app.websocket_connect(CLIENT_WS) as client,
        ):
            client.send_text("job-1")
            assert worker.receive_text() == "job-1"
            # The worker reports the (v2 wire-contract) client-gone sentinel;
            # it must free the worker without echoing to the client.
            worker.send_text("Client disconnected")
            client.send_text("job-2")
            assert worker.receive_text() == "job-2"


@pytest.mark.parametrize(
    "headers",
    [
        # What the ingress controller adds to everything it forwards.
        {"x-forwarded-for": "198.51.100.7"},
        {"x-real-ip": "198.51.100.7", "x-forwarded-host": "rubintv.example"},
        {"forwarded": "for=198.51.100.7"},
        # What Gafaelfawr adds for a logged-in user.
        {"x-auth-request-user": "someone"},
    ],
)
def test_worker_connection_through_a_proxy_is_refused(
    headers: dict[str, str],
) -> None:
    # The worker path is under the prefix the public ingress routes, so a
    # logged-in browser can ask for it. It must not become a worker: it
    # would be handed other people's jobs and could answer them.
    with run_app() as app:
        with app.websocket_connect(CLIENT_WS) as client:
            client.send_text("someone's job")
            with pytest.raises(WebSocketDisconnect) as refused:
                with app.websocket_connect(WORKER_WS, headers=headers):
                    pass  # pragma: no cover - the handshake is refused
            assert refused.value.code == 1008
            bridge = app.app.state.ddv_bridge
            assert bridge._workers == {}
            # The job is still waiting, and a real worker gets it.
            with app.websocket_connect(WORKER_WS) as worker:
                assert worker.receive_text() == "someone's job"
                worker.send_text("result")
                assert client.receive_text() == "result"


def test_refused_worker_is_logged_with_its_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = _Log()
    monkeypatch.setattr(ddv_mod, "log", log)
    with run_app() as app:
        with pytest.raises(WebSocketDisconnect):
            with app.websocket_connect(
                WORKER_WS,
                headers={
                    "x-forwarded-for": "198.51.100.7",
                    "x-auth-request-user": "someone",
                },
            ):
                pass  # pragma: no cover - the handshake is refused
    assert log.events == [
        (
            "warning",
            "ddv.worker.refused",
            {
                "reason": "proxied",
                "headers": ["x-forwarded-for", "x-auth-request-user"],
                "user": "someone",
            },
        )
    ]


def test_lines_logged_for_a_browser_carry_its_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The login the ingress passes on is bound for as long as the browser's
    # socket is served, so the relay's lines about it say whose it is.
    seen: list[tuple[str, object]] = []

    class Recorder:
        def __getattr__(self, level: str) -> Any:
            def record(event: str, **_fields: object) -> None:
                bound = structlog.contextvars.get_contextvars()
                seen.append((event, bound.get("user", "not bound")))

            return record

    monkeypatch.setattr(ddv_mod, "log", Recorder())
    with run_app() as app:
        headers = {"X-Auth-Request-User": "merlin"}
        with app.websocket_connect(CLIENT_WS, headers=headers) as client:
            client.send_text("a job")
        with app.websocket_connect(CLIENT_WS):
            pass
    assert seen == [
        ("ddv.client.connected", "merlin"),
        ("ddv.job.queued", "merlin"),
        ("ddv.client.disconnected", "merlin"),
        ("ddv.client.connected", None),
        ("ddv.client.disconnected", None),
    ]


# --- Unit tests on DdvBridge internals (fake sockets) -----------------------


class _FakeSocket:
    """Minimal WebSocket stand-in: records sent frames; feeds queued inbound
    frames then raises the configured error (default WebSocketDisconnect)."""

    def __init__(
        self, inbound: list[str] | None = None, error: Exception | None = None
    ):
        self.sent: list[str] = []
        self._inbound = list(inbound or [])
        self._error = error or WebSocketDisconnect()
        self.accepted = False
        self.headers: dict[str, str] = {}

    async def accept(self) -> None:
        self.accepted = True

    async def receive_text(self) -> str:
        if self._inbound:
            return self._inbound.pop(0)
        raise self._error

    async def send_text(self, text: str) -> None:
        self.sent.append(text)


async def test_dispatch_bounds_the_queue() -> None:
    # The public client endpoint must not let a flood of jobs (no idle worker)
    # grow the queue without bound. At the cap the oldest job is dropped.
    bridge = ddv_mod.DdvBridge()
    client = ddv_mod._Client("c", _FakeSocket())
    for i in range(ddv_mod._MAX_QUEUE_DEPTH + 5):
        await bridge._dispatch(f"job-{i}", client)
    assert len(bridge._queue) == ddv_mod._MAX_QUEUE_DEPTH
    # Oldest were dropped; newest retained.
    assert bridge._queue[-1].message == f"job-{ddv_mod._MAX_QUEUE_DEPTH + 4}"


async def test_dispatch_bounds_the_queue_in_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A few very large frames hold more memory than hundreds of small ones,
    # so the queue is capped in bytes too. Sizes are UTF-8 bytes, not
    # characters: "é" counts two.
    monkeypatch.setattr(ddv_mod, "_MAX_QUEUE_BYTES", 10)
    bridge = ddv_mod.DdvBridge()
    client = ddv_mod._Client("c", _FakeSocket())
    for message in ("aaaa", "éé", "cccc"):
        await bridge._dispatch(message, client)
    # 4 + 4 + 4 bytes is over the cap of 10: the oldest goes.
    assert [job.message for job in bridge._queue] == ["éé", "cccc"]
    # A job larger than the whole cap can't be kept at all.
    await bridge._dispatch("x" * 11, client)
    assert sum(job.size for job in bridge._queue) <= 10


async def test_a_flooding_client_loses_its_own_jobs_not_other_peoples(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Past the cap, the job dropped is the oldest of the client with the most
    # waiting, so one browser can't push another's queued work out.
    monkeypatch.setattr(ddv_mod, "_MAX_QUEUE_BYTES", 10)
    bridge = ddv_mod.DdvBridge()
    modest = ddv_mod._Client("modest", _FakeSocket())
    flooder = ddv_mod._Client("flooder", _FakeSocket())
    await bridge._dispatch("mm", modest)
    for i in range(6):
        await bridge._dispatch(f"f{i}--", flooder)
    kept = [(job.client.conn_id, job.message) for job in bridge._queue]
    assert kept == [("modest", "mm"), ("flooder", "f4--"), ("flooder", "f5--")]


async def test_handle_client_cleans_up_on_non_disconnect_error() -> None:
    # A binary frame makes Starlette's receive_text raise KeyError (not
    # WebSocketDisconnect). Cleanup must still run (finally) even though the
    # error then propagates, or the client leaks into the registry forever.
    bridge = ddv_mod.DdvBridge()
    sock = _FakeSocket(inbound=[], error=KeyError("bytes"))
    with pytest.raises(KeyError):
        await bridge.handle_client(sock)
    assert bridge._clients == {}


async def test_handle_worker_cleans_up_on_non_disconnect_error() -> None:
    bridge = ddv_mod.DdvBridge()
    sock = _FakeSocket(inbound=[], error=RuntimeError("teardown"))
    with pytest.raises(RuntimeError):
        await bridge.handle_worker(sock)
    assert bridge._workers == {}


class _DeadSocket(_FakeSocket):
    """A socket whose sends fail: the peer has gone."""

    async def send_text(self, text: str) -> None:
        raise RuntimeError("socket closed")


async def test_job_sent_to_a_dead_worker_goes_to_the_next() -> None:
    # A worker can vanish between connecting and being handed a job; the job
    # must not be lost with it.
    bridge = ddv_mod.DdvBridge()
    dead = ddv_mod._Worker("dead", _DeadSocket())  # type: ignore[arg-type]
    live_socket = _FakeSocket()
    live = ddv_mod._Worker("live", live_socket)  # type: ignore[arg-type]
    bridge._workers = {"dead": dead, "live": live}
    client = ddv_mod._Client("c", _FakeSocket())  # type: ignore[arg-type]
    bridge._clients = {"c": client}
    await bridge._dispatch("job", client)
    assert list(bridge._workers) == ["live"]
    assert live_socket.sent == ["job"]
    assert live.client is client
    assert not dead.busy


async def test_job_a_dead_worker_never_got_keeps_its_place_in_the_queue() -> None:
    # The send to the only idle worker fails while older and newer jobs
    # wait: the job goes back to the head of the queue, not the tail.
    bridge = ddv_mod.DdvBridge()
    dead = ddv_mod._Worker("dead", _DeadSocket())  # type: ignore[arg-type]
    bridge._workers = {"dead": dead}
    client = ddv_mod._Client("c", _FakeSocket())  # type: ignore[arg-type]
    bridge._clients = {"c": client}
    bridge._queue.extend(ddv_mod._Job(m, client) for m in ("first", "second"))
    await bridge._assign()
    assert bridge._workers == {}
    assert [job.message for job in bridge._queue] == ["first", "second"]


async def test_job_for_a_client_that_left_during_a_failed_send_is_dropped() -> None:
    bridge = ddv_mod.DdvBridge()
    dead = ddv_mod._Worker("dead", _DeadSocket())  # type: ignore[arg-type]
    bridge._workers = {"dead": dead}
    # Not in the registry: the client went while its job was being sent.
    gone = ddv_mod._Client("gone", _FakeSocket())  # type: ignore[arg-type]
    bridge._queue.append(ddv_mod._Job("job", gone))
    await bridge._assign()
    assert not bridge._queue


async def test_worker_dropped_twice_is_logged_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A failed send drops the worker, and then its own handler's exit
    # drops it again.
    log = _Log()
    monkeypatch.setattr(ddv_mod, "log", log)
    bridge = ddv_mod.DdvBridge()
    worker = ddv_mod._Worker("w", _FakeSocket())  # type: ignore[arg-type]
    bridge._workers = {"w": worker}
    bridge._drop_worker(worker)
    bridge._drop_worker(worker)
    assert [event for _, event, _ in log.events] == ["ddv.worker.disconnected"]


async def test_result_for_a_vanished_client_frees_the_worker() -> None:
    # The client left before its result arrived: the send fails quietly and
    # the worker moves straight on to the next queued job.
    bridge = ddv_mod.DdvBridge()
    gone = ddv_mod._Client("gone", _DeadSocket())  # type: ignore[arg-type]
    waiting_socket = _FakeSocket()
    waiting = ddv_mod._Client("waiting", waiting_socket)  # type: ignore[arg-type]
    worker_socket = _FakeSocket()
    worker = ddv_mod._Worker("w", worker_socket, busy=True, client=gone)  # type: ignore[arg-type]
    bridge._workers = {"w": worker}
    bridge._queue.append(ddv_mod._Job("next-job", waiting))
    await bridge._finish(worker, "result")
    assert worker_socket.sent == ["next-job"]
    assert worker.client is waiting


class _GatedSocket(_FakeSocket):
    """A socket whose sends wait for a gate: a peer slow to read."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()

    async def send_text(self, text: str) -> None:
        await self.gate.wait()
        await super().send_text(text)


async def test_job_arriving_during_a_relay_does_not_double_book_the_worker() -> None:
    # While one result is on its way to a slow browser, another browser
    # sends a job. The worker, free by then, must get one job, not two:
    # with two, the second's reply is taken for the first's and every
    # later reply goes to the wrong browser.
    bridge = ddv_mod.DdvBridge()
    worker_socket = _FakeSocket()
    worker = ddv_mod._Worker("w", worker_socket)  # type: ignore[arg-type]
    bridge._workers = {"w": worker}
    slow_socket = _GatedSocket()
    sockets = {"c1": slow_socket, "c2": _FakeSocket(), "c3": _FakeSocket()}
    clients = {
        name: ddv_mod._Client(name, sock)  # type: ignore[arg-type]
        for name, sock in sockets.items()
    }
    bridge._clients = dict(clients)

    await bridge._dispatch("job-1", clients["c1"])
    await bridge._dispatch("job-3", clients["c3"])  # waits: the worker is busy
    relay = asyncio.create_task(bridge._finish(worker, "result-1"))
    await asyncio.sleep(0)  # the relay to c1 is now held at the gate
    await bridge._dispatch("job-2", clients["c2"])
    slow_socket.gate.set()
    await relay

    # One job at a time, and the one that had waited longest went first.
    assert worker_socket.sent == ["job-1", "job-3"]
    assert worker.client is clients["c3"]
    await bridge._finish(worker, "result-3")
    assert worker_socket.sent == ["job-1", "job-3", "job-2"]
    await bridge._finish(worker, "result-2")
    assert {name: sock.sent for name, sock in sockets.items()} == {
        "c1": ["result-1"],
        "c2": ["result-2"],
        "c3": ["result-3"],
    }
    assert not worker.busy


async def test_queued_work_does_not_wait_on_a_slow_relay() -> None:
    # A browser slow to take its result must not keep the next job from
    # the worker that has just come free.
    bridge = ddv_mod.DdvBridge()
    worker_socket = _FakeSocket()
    worker = ddv_mod._Worker("w", worker_socket)  # type: ignore[arg-type]
    bridge._workers = {"w": worker}
    slow_socket = _GatedSocket()
    slow = ddv_mod._Client("slow", slow_socket)  # type: ignore[arg-type]
    waiting = ddv_mod._Client("waiting", _FakeSocket())  # type: ignore[arg-type]
    bridge._clients = {"slow": slow, "waiting": waiting}

    await bridge._dispatch("job-1", slow)
    await bridge._dispatch("job-2", waiting)
    relay = asyncio.create_task(bridge._finish(worker, "result-1"))
    await asyncio.sleep(0)
    assert worker_socket.sent == ["job-1", "job-2"]
    assert slow_socket.sent == []
    slow_socket.gate.set()
    await relay
    assert slow_socket.sent == ["result-1"]


async def test_new_job_does_not_overtake_queued_ones() -> None:
    # A job that arrives while a worker is idle but older jobs are still
    # queued (the worker has only just connected) goes behind them.
    bridge = ddv_mod.DdvBridge()
    client = ddv_mod._Client("c", _FakeSocket())  # type: ignore[arg-type]
    bridge._clients = {"c": client}
    await bridge._dispatch("old-1", client)
    await bridge._dispatch("old-2", client)
    worker_socket = _FakeSocket()
    worker = ddv_mod._Worker("w", worker_socket)  # type: ignore[arg-type]
    bridge._workers = {"w": worker}
    await bridge._dispatch("new", client)
    assert worker_socket.sent == ["old-1"]
    assert [job.message for job in bridge._queue] == ["old-2", "new"]
