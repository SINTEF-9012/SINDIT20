"""No query strings in the access log (B8.4).

uvicorn's access log wrote each request line with its query, such as
``POST /ws/switch?workspace_name=...`` (a workspace graph name derives from
the username) or ``GET /dataspace/node?workspace_uri=...&node_uri=...``.
The lines keep the client address, method, path, HTTP version and status,
without the query.

The requests go through a real uvicorn server (its HTTP protocol builds the
access-log record) on a free port of 127.0.0.1; the app is a stand-in that
answers 204, so nothing else is needed. uvicorn's default logging config
(``dictConfig``, as ``run_sindit.py`` runs it) closes every handler of the
process, so it runs in a fresh interpreter only.
"""

import http.client
import logging
import subprocess
import sys
import threading
import time

import pytest
import uvicorn
from uvicorn.logging import AccessFormatter

import sindit.util.log  # noqa: F401  (installs the filter, as the app does)

UVICORN_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")
LINE = '%(client_addr)s - "%(request_line)s" %(status_code)s'


async def _no_content(scope, receive, send):
    if scope["type"] != "http":
        return
    await send({"type": "http.response.start", "status": 204, "headers": []})
    await send({"type": "http.response.body", "body": b""})


class _Lines(logging.Handler):
    def __init__(self):
        super().__init__()
        self.setFormatter(AccessFormatter(LINE, use_colors=False))
        self.lines = []

    def emit(self, record):
        self.lines.append(self.format(record))


@pytest.fixture
def access_lines():
    """Starts uvicorn on a free port, without its logging config (which
    would close pytest's handlers), and yields ``request(method, target) ->
    line``; restores the loggers afterwards."""
    saved = {
        name: (
            logging.getLogger(name).handlers[:],
            logging.getLogger(name).filters[:],
            logging.getLogger(name).level,
            logging.getLogger(name).propagate,
        )
        for name in UVICORN_LOGGERS
    }
    config = uvicorn.Config(
        _no_content,
        host="127.0.0.1",
        port=0,
        http="h11",
        lifespan="off",
        access_log=True,
        log_config=None,
    )
    lines = _Lines()
    access = logging.getLogger("uvicorn.access")
    access.addHandler(lines)
    access.setLevel(logging.INFO)
    access.propagate = False
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "uvicorn did not start"
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]

    def request(method, target):
        before = len(lines.lines)
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            connection.request(method, target)
            assert connection.getresponse().status == 204
        finally:
            connection.close()
        assert len(lines.lines) == before + 1
        return lines.lines[-1]

    try:
        yield request
    finally:
        server.should_exit = True
        thread.join(10)
        for name, (handlers, filters, level, propagate) in saved.items():
            logger = logging.getLogger(name)
            logger.handlers[:] = handlers
            logger.filters[:] = filters
            logger.setLevel(level)
            logger.propagate = propagate


@pytest.mark.parametrize(
    "method, target, path",
    [
        ("POST", "/ws/switch?workspace_name=a-user-name-ws", "/ws/switch"),
        (
            "GET",
            "/dataspace/node?workspace_uri=http%3A%2F%2Fsindit.sintef.no%2F2.0%23"
            "a-user-name%2Fws&node_uri=http%3A%2F%2Fexample.org%2Fn1",
            "/dataspace/node",
        ),
        ("GET", "/kg/node?node_uri=http%3A%2F%2Fexample.org%2Fn1&depth=2", "/kg/node"),
        ("DELETE", "/kg/node?node_uri=http%3A%2F%2Fexample.org%2Fn1", "/kg/node"),
        ("GET", "/kg/nodes?skip=0&limit=10", "/kg/nodes"),
        # An empty query and an absolute-form request target.
        ("GET", "/kg/nodes?", "/kg/nodes"),
        # uvicorn up to 0.4x percent-encodes its ":", later ones do not.
        (
            "POST",
            "http://127.0.0.1/ws/switch?workspace_name=a-user-name-ws",
            ("http%3A//127.0.0.1/ws/switch", "http://127.0.0.1/ws/switch"),
        ),
    ],
)
def test_a_request_with_a_query_is_logged_without_it(
    access_lines, method, target, path
):
    line = access_lines(method, target)
    paths = path if isinstance(path, tuple) else (path,)
    assert line.endswith(
        tuple(f' - "{method} {p} HTTP/1.1" 204 No Content' for p in paths)
    ), line
    assert "?" not in line
    for value in ("a-user-name", "example.org", "skip", "depth"):
        assert value not in line


@pytest.mark.parametrize(
    "method, target",
    [
        ("GET", "/health/live"),
        ("POST", "/kg/asset"),
        # A '?' in the path itself is percent-encoded: the path stays whole.
        ("GET", "/kg/a%3Fb"),
    ],
)
def test_a_request_without_a_query_is_logged_as_before(access_lines, method, target):
    line = access_lines(method, target)
    assert line.startswith("127.0.0.1:")
    assert line.endswith(f' - "{method} {target} HTTP/1.1" 204 No Content'), line


def test_the_app_module_installs_the_filter():
    """Importing the app installs it, so it holds however the app is served
    (``run_sindit.py`` or ``uvicorn sindit.api.api:app``), only once, and
    uvicorn's default logging config keeps it: the line written to stdout
    has no query. In a fresh interpreter, where nothing has installed it."""
    script = (
        "import logging, sys, uvicorn\n"
        "import sindit.api.api\n"
        "from sindit.util.log import AccessLogWithoutQuery,"
        " install_access_log_filter\n"
        "access = logging.getLogger('uvicorn.access')\n"
        "def count():\n"
        "    return sum(isinstance(f, AccessLogWithoutQuery)"
        " for f in access.filters)\n"
        "print('imported', count())\n"
        "install_access_log_filter()\n"
        "print('installed', count())\n"
        "uvicorn.Config(sindit.api.api.app)  # applies uvicorn's LOGGING_CONFIG\n"
        "print('configured', count())\n"
        "sys.stdout.flush()\n"
        "access.info('%s - \"%s %s HTTP/%s\" %d', '127.0.0.1:1', 'POST',"
        " '/ws/switch?workspace_name=a-user-name-ws', '1.1', 204)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=120
    )
    assert result.returncode == 0, result.stderr[-2000:]
    lines = result.stdout.strip().splitlines()
    assert lines[-4:-1] == ["imported 1", "installed 1", "configured 1"], lines
    assert lines[-1].endswith(
        '127.0.0.1:1 - "POST /ws/switch HTTP/1.1" 204 No Content'
    ), lines[-1]
