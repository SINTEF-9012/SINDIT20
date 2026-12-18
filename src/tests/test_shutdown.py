"""Ctrl+C and SIGTERM stop the server while a stream is open (B11.2).

uvicorn waits for every response in progress to end before it runs the app's
shutdown handlers. A ``/kg/stream`` response never ended by itself, so the
server waited for it until a second Ctrl+C forced the exit: the shutdown
handlers (connectors, startup loading, token renewal) did not run, and the
cancelled request and lifespan tasks logged ``CancelledError`` tracebacks.
``run_sindit.Server`` now marks the shutdown when uvicorn begins it
(``api/shutdown.py``), and a stream ends its response then; the generator of
``/kg/stream`` itself is tested in test_workspace_isolation.py.

The server runs in a fresh interpreter, started and stopped by signals as
``sindit`` and ``run_sindit.py`` are; the app is a stand-in with a stream
that waits as ``/kg/stream`` does, so nothing else is needed.
"""

import asyncio
import http.client
import re
import signal
import subprocess
import sys
import textwrap
import threading
import time
import types

import pytest

from sindit import run_sindit
from sindit.api import shutdown

STAND_IN = textwrap.dedent(
    """
    import sys
    import time

    import uvicorn
    from fastapi import FastAPI

    from sindit.api import shutdown
    from sindit.run_sindit import Server, run_server

    app = FastAPI()


    def shutdown_handlers_ran():
        print("shutdown handlers ran", flush=True)


    app.router.add_event_handler("startup", shutdown.reset)
    app.router.add_event_handler("shutdown", shutdown_handlers_ran)
    app.add_middleware(shutdown.KeepPeer)  # as api/api.py


    def held_read():
        # A GraphDB read that does not answer.
        print("read held", flush=True)
        time.sleep(600)


    async def chunks(mode):
        # As /kg/stream: a chunk, then a long wait for the next read (idle),
        # a read that does not answer (read), or writes to a client that
        # reads nothing (stalled).
        yield "chunk\\n"
        while not shutdown.begun():
            if mode == "stalled":
                yield "x" * 1_000_000
            elif mode == "read":
                value = await shutdown.call_unless_shutting_down(held_read)
                if value is shutdown.SHUTTING_DOWN:
                    return
            elif await shutdown.wait_unless_shutting_down(600):
                return


    @app.get("/stream/{mode}")
    def stream(mode: str):
        return shutdown.StreamUntilShutdown(chunks(mode))


    run_server(Server(uvicorn.Config(app, host="127.0.0.1", port=0)))
    """
)

STOP_TIMEOUT = 20

# After its shutdown, uvicorn raises the signal again with the default handler:
# SIGINT then ends ``run_server`` quietly, SIGTERM ends the process by the
# signal (shell status 143), as it did before.
_EXIT_STATUS = {signal.SIGINT: 0, signal.SIGTERM: -signal.SIGTERM}

# What uvicorn logs when a stalled stream is cut (no traceback).
_CUT = "ASGI callable returned without completing response"


class _Output:
    """Collects a process's output lines in a thread."""

    def __init__(self, stream):
        self.lines = []
        self._thread = threading.Thread(target=self._read, args=(stream,))
        self._thread.daemon = True
        self._thread.start()

    def _read(self, stream):
        for line in stream:
            self.lines.append(line)

    def wait_for(self, pattern, timeout):
        deadline = time.monotonic() + timeout
        while True:
            for line in self.lines:
                if match := re.search(pattern, line):
                    return match
            assert time.monotonic() < deadline, "".join(self.lines)[-3000:]
            time.sleep(0.05)

    def text(self):
        self._thread.join(5)
        return "".join(self.lines)


@pytest.mark.parametrize("mode", ["idle", "read", "stalled"])
@pytest.mark.parametrize("stop", [signal.SIGINT, signal.SIGTERM])
def test_a_signal_stops_the_server_with_an_open_stream(tmp_path, stop, mode):
    """One signal reaches the app's shutdown handlers while a stream waits for
    its next read, waits for a read that does not answer, or writes to a client
    that reads nothing."""
    script = tmp_path / "stand_in.py"
    script.write_text(STAND_IN)
    process = subprocess.Popen(
        [sys.executable, str(script)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    output = _Output(process.stdout)
    try:
        # Logged once the socket listens.
        port = int(output.wait_for(r"Uvicorn running on http://[^:]+:(\d+)", 30)[1])
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        connection.request("GET", f"/stream/{mode}")
        response = connection.getresponse()
        assert response.status == 200
        if mode == "stalled":
            time.sleep(1)  # the writes fill the buffers
        else:
            assert response.readline() == b"chunk\n"
        if mode == "read":
            output.wait_for("read held", 10)

        process.send_signal(stop)

        if mode != "stalled":
            # The stream ends (its last chunk).
            assert response.read() == b""
        assert process.wait(STOP_TIMEOUT) == _EXIT_STATUS[stop]
        connection.close()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    text = output.text()
    assert "shutdown handlers ran" in text
    assert "Application shutdown complete" in text
    assert "Traceback" not in text
    errors = [line for line in text.splitlines() if "ERROR" in line]
    # Only a stalled stream is cut, which uvicorn logs in one line.
    assert all(mode == "stalled" and _CUT in line for line in errors), errors


def test_the_wait_returns_early_once_the_shutdown_begins():
    async def waits():
        started = time.monotonic()
        threading.Timer(0.2, shutdown.begin).start()
        begun = await shutdown.wait_unless_shutting_down(60)
        return begun, time.monotonic() - started

    try:
        begun, waited = asyncio.run(waits())
        assert begun is True
        assert waited < 5
        # Once begun, at once.
        assert asyncio.run(shutdown.wait_unless_shutting_down(60)) is True
    finally:
        shutdown.reset()
    assert asyncio.run(shutdown.wait_unless_shutting_down(0.01)) is False


class _FakeServer:
    def __init__(self, started, interrupt=False):
        self.started = started
        self.interrupt = interrupt

    def run(self):
        if self.interrupt:
            raise KeyboardInterrupt


def test_run_server_ends_quietly_on_ctrl_c():
    run_sindit.run_server(_FakeServer(started=True, interrupt=True))


def test_run_server_exits_with_3_when_the_server_did_not_start():
    with pytest.raises(SystemExit) as exited:
        run_sindit.run_server(_FakeServer(started=False))
    assert exited.value.code == run_sindit.STARTUP_FAILURE == 3


def test_the_server_marks_the_shutdown_when_it_begins(monkeypatch):
    calls = []

    async def shutdown_of_uvicorn(self, sockets=None):
        calls.append(shutdown.begun())

    monkeypatch.setattr("uvicorn.Server.shutdown", shutdown_of_uvicorn)
    server = run_sindit.Server.__new__(run_sindit.Server)
    try:
        asyncio.run(server.shutdown())
    finally:
        began = shutdown.begun()
        shutdown.reset()
    assert calls == [True]
    assert began


def test_the_mark_is_cleared_when_the_app_starts_again():
    """A server started again in the same process serves streams again."""
    from sindit.api.api import app

    assert any(
        getattr(handler, "__module__", None) == "sindit.api.shutdown"
        and handler.__name__ == "reset"
        for handler in app.router.on_startup
    )


class _Transport:
    def __init__(self, closing, port, sizes=(4096,)):
        self.closing = closing
        self.peername = ("127.0.0.1", port)
        self.sizes = iter(sizes)
        self.size = 0
        self.aborted = False

    def is_closing(self):
        return self.closing

    def get_extra_info(self, name):
        return self.peername if name == "peername" else None

    def get_write_buffer_size(self):
        self.size = next(self.sizes, self.size)
        return self.size

    def abort(self):
        self.aborted = True


class _Connection:
    def __init__(self, transport):
        self.transport = transport


def test_the_server_drops_only_stalled_connections_of_streams_ended_at_shutdown(
    monkeypatch,
):
    """A stream cut, or finished, at the shutdown whose client reads nothing
    keeps its connection closing for ever. A download whose client pauses is
    closing too, a request in progress is not closing, and a stream whose
    client still takes its data is left to end."""
    cut = _Transport(closing=True, port=40001)
    finished = _Transport(closing=True, port=40002)
    paused_download = _Transport(closing=True, port=40003)
    in_progress = _Transport(closing=False, port=40004)
    taken = _Transport(closing=True, port=40005, sizes=range(100_000, 0, -64))
    server = run_sindit.Server.__new__(run_sindit.Server)
    transports = (cut, finished, paused_download, in_progress, taken)
    server.server_state = types.SimpleNamespace(
        connections={_Connection(t) for t in transports}
    )
    monkeypatch.setattr(run_sindit.Server, "STALL_CHECK_INTERVAL", 0.01)
    monkeypatch.setattr(
        shutdown,
        "_ended_peers",
        {("127.0.0.1", port) for port in (40001, 40002, 40004, 40005)},
    )

    async def a_while():
        dropping = asyncio.ensure_future(server._drop_stalled_connections())
        await asyncio.sleep(0.1)
        dropping.cancel()

    asyncio.run(a_while())

    assert cut.aborted
    assert finished.aborted
    assert not paused_download.aborted
    assert not in_progress.aborted
    assert not taken.aborted


@pytest.mark.parametrize("during_shutdown", [True, False])
def test_a_stream_that_ends_at_shutdown_notes_its_peer(during_shutdown):
    """Also one that finished (its last write fitted in the buffer): its
    connection closes and may wait for a client that reads nothing."""
    peer = ("127.0.0.1", 40100)
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/stream",
        "headers": [],
        shutdown.PEER: peer,
    }

    async def chunks():
        yield "chunk\n"

    async def receive():
        await asyncio.sleep(60)
        return {"type": "http.disconnect"}

    async def send(message):
        pass

    if during_shutdown:
        shutdown.begin()
    try:
        asyncio.run(shutdown.StreamUntilShutdown(chunks())(scope, receive, send))
        noted = shutdown.ended_at_shutdown(peer + (0, 0))
    finally:
        shutdown.reset()
    assert noted is during_shutdown


def test_the_peer_middleware_is_the_outermost():
    """It keeps the address before proxy headers replace the client."""
    from sindit.api.api import app

    assert app.user_middleware[0].cls.__name__ == "KeepPeer"


def test_stream_reads_are_bounded_and_free_their_slot_when_they_return(
    monkeypatch,
):
    """A read nobody waits for any more (shutdown, client gone) keeps its slot
    until it returns; a read waiting for a slot gives up at the shutdown."""
    monkeypatch.setattr(shutdown, "_read_slots", threading.BoundedSemaphore(1))
    monkeypatch.setattr(shutdown, "CHECK_INTERVAL", 0.01)
    answer = threading.Event()
    started = []

    def held():
        started.append("held")
        answer.wait(10)
        return "late"

    def quick():
        started.append("quick")
        return "value"

    async def run():
        first = asyncio.ensure_future(shutdown.call_unless_shutting_down(held))
        await asyncio.sleep(0.05)
        second = asyncio.ensure_future(shutdown.call_unless_shutting_down(quick))
        await asyncio.sleep(0.1)
        assert started == ["held"]  # the second waits for the slot
        shutdown.begin()
        assert await first is shutdown.SHUTTING_DOWN
        assert await second is shutdown.SHUTTING_DOWN
        assert started == ["held"]
        shutdown.reset()
        # The held read still has the slot.
        third = asyncio.ensure_future(shutdown.call_unless_shutting_down(quick))
        await asyncio.sleep(0.1)
        assert not third.done()
        answer.set()
        return await asyncio.wait_for(third, 5)

    try:
        assert asyncio.run(run()) == "value"
    finally:
        answer.set()
        shutdown.reset()
    assert started == ["held", "quick"]
