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
import signal
import socket
import subprocess
import sys
import textwrap
import threading
import time

import pytest

from sindit import run_sindit
from sindit.api import shutdown

STAND_IN = textwrap.dedent(
    """
    import sys

    import uvicorn
    from fastapi import FastAPI
    from fastapi.responses import StreamingResponse

    from sindit.api import shutdown
    from sindit.run_sindit import Server, run_server

    app = FastAPI()


    def shutdown_handlers_ran():
        print("shutdown handlers ran", flush=True)


    app.router.add_event_handler("startup", shutdown.reset)
    app.router.add_event_handler("shutdown", shutdown_handlers_ran)


    async def chunks():
        # As /kg/stream: a chunk, then a long wait for the next read.
        while not shutdown.begun():
            yield "chunk\\n"
            if await shutdown.wait_unless_shutting_down(600):
                return


    @app.get("/stream")
    def stream():
        return StreamingResponse(chunks(), media_type="application/json")


    run_server(
        Server(uvicorn.Config(app, host="127.0.0.1", port=int(sys.argv[1])))
    )
    """
)

STOP_TIMEOUT = 20

# After its shutdown, uvicorn raises the signal again with the default handler:
# SIGINT then ends ``run_server`` quietly, SIGTERM ends the process by the
# signal (shell status 143), as it did before.
_EXIT_STATUS = {signal.SIGINT: 0, signal.SIGTERM: -signal.SIGTERM}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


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

    def wait_for(self, text, timeout):
        deadline = time.monotonic() + timeout
        while not any(text in line for line in self.lines):
            assert time.monotonic() < deadline, "".join(self.lines)[-3000:]
            time.sleep(0.05)

    def text(self):
        self._thread.join(5)
        return "".join(self.lines)


@pytest.mark.parametrize("stop", [signal.SIGINT, signal.SIGTERM])
def test_a_signal_stops_the_server_with_an_open_stream(tmp_path, stop):
    script = tmp_path / "stand_in.py"
    script.write_text(STAND_IN)
    port = _free_port()
    process = subprocess.Popen(
        [sys.executable, str(script), str(port)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    output = _Output(process.stdout)
    try:
        output.wait_for("Application startup complete", 30)
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        connection.request("GET", "/stream")
        response = connection.getresponse()
        assert response.status == 200
        assert response.readline() == b"chunk\n"

        process.send_signal(stop)

        # The stream ends (its last chunk), and so does the server.
        assert response.read() == b""
        connection.close()
        assert process.wait(STOP_TIMEOUT) == _EXIT_STATUS[stop]
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    text = output.text()
    assert "shutdown handlers ran" in text
    assert "Application shutdown complete" in text
    assert "Traceback" not in text
    assert "ERROR" not in text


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
