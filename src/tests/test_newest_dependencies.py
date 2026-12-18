"""The package with the newest dependencies pyproject.toml allows (B11.2).

pip installs the newest versions ``pyproject.toml`` allows, not those of
``uv.lock`` that CI and the Docker image use (B11.1's check got uvicorn 0.58
for the locked 0.40). This test builds the wheel, installs it into a fresh
virtual environment with the newest allowed versions (``uv pip install
--resolution highest``), and runs ``sindit`` as a user does: it starts, signs
in with the accounts file, opens ``/kg/stream``, and stops on SIGINT (Ctrl+C)
and SIGTERM without a traceback.

Marked ``slow`` (it downloads every dependency); CI's ``newest-dependencies``
job runs it. GraphDB is a stand-in: it answers the startup's health check, and
every node read with one streaming property (an empty data folder has no
workspaces, so nothing else is read at startup).
"""

import http.client
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

pytestmark = pytest.mark.slow

REPO = Path(__file__).resolve().parents[2]
USERNAME = "newest-check"
STOP_TIMEOUT = 30

# As test_shutdown.py: SIGTERM ends the process by the signal after the
# shutdown (uvicorn raises it again), SIGINT ends ``sindit`` with status 0.
EXIT_STATUS = {signal.SIGINT: 0, signal.SIGTERM: -signal.SIGTERM}


PROPERTY = "http://example.org/newest-check"
PROPERTY_TRIG = (
    f"<{PROPERTY}> a <urn:samm:sindit.sintef.no:1.0.0#StreamingProperty> ;\n"
    '    <http://www.w3.org/2000/01/rdf-schema#label> "newest check" ;\n'
    # A stream sends a node when its value timestamp changes, from none.
    '    <urn:samm:sindit.sintef.no:1.0.0#propertyValueTimestamp> "1" .\n'
).encode()


class _GraphDB(BaseHTTPRequestHandler):
    """Healthy; a node read (``CONSTRUCT`` as TriG) gets ``PROPERTY``, any
    other query or update an empty answer."""

    def _answer(self, body=b"", content_type="text/plain"):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._answer()

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if "trig" in (self.headers.get("Accept") or ""):
            self._answer(PROPERTY_TRIG, "application/x-trig")
        else:
            self._answer()

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def graphdb():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _GraphDB)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


@pytest.fixture(scope="module")
def newest(tmp_path_factory):
    """A virtual environment with the built wheel and the newest allowed
    versions of its dependencies."""
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not installed")
    root = tmp_path_factory.mktemp("newest")

    def run(*args):
        result = subprocess.run(
            [uv, *args], cwd=root, capture_output=True, text=True, timeout=600
        )
        assert result.returncode == 0, result.stderr[-3000:]
        return result.stdout

    run("build", "--quiet", "--wheel", "--out-dir", str(root / "dist"), str(REPO))
    (wheel,) = (root / "dist").glob("sindit-*.whl")
    venv = root / "venv"
    run("venv", "--quiet", "--python", sys.executable, str(venv))
    python = venv / "bin" / "python"
    run(
        "pip",
        "install",
        "--quiet",
        "--python",
        str(python),
        "--resolution",
        "highest",
        str(wheel),
    )
    # The versions in the test's output, for a failure.
    print(run("pip", "list", "--python", str(python)))
    return venv


def _environment(home: Path, graphdb: int) -> dict:
    """Only what a user would set: none of this run's settings."""
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "LANG": "C.UTF-8",
        # Any free port: read from uvicorn's line once it listens.
        "FAST_API_PORT": "0",
        "GRAPHDB_HOST": "127.0.0.1",
        "GRAPHDB_PORT": str(graphdb),
    }


def _add_account(venv: Path, data: Path, env: dict, password: str) -> None:
    result = subprocess.run(
        [str(venv / "bin" / "python"), "-m", "sindit.authentication.first_account"]
        + ["add"],
        input=f"{USERNAME}\n{password}\n",
        env={**env, "USER_PATH": str(data / "user.json")},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr[-3000:]


def _sign_in(port: int, password: str) -> str:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        connection.request(
            "POST",
            "/token",
            urllib.parse.urlencode({"username": USERNAME, "password": password}),
            {"Content-Type": "application/x-www-form-urlencoded"},
        )
        response = connection.getresponse()
        body = response.read()
        assert response.status == 200, response.status
        return json.loads(body)["access_token"]
    finally:
        connection.close()


@pytest.mark.parametrize("stop", [signal.SIGINT, signal.SIGTERM])
def test_sindit_starts_signs_in_streams_and_stops(newest, graphdb, tmp_path, stop):
    data = tmp_path / "data"
    env = _environment(tmp_path, graphdb)
    password = os.urandom(12).hex()
    data.mkdir(mode=0o700)
    _add_account(newest, data, env, password)

    process = subprocess.Popen(
        [str(newest / "bin" / "sindit"), "--data-dir", str(data)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    lines = []
    reader = threading.Thread(target=lambda: lines.extend(process.stdout))
    reader.daemon = True
    reader.start()
    try:
        deadline = time.monotonic() + 120
        while not (port := _listening_port(lines)):
            assert process.poll() is None, "".join(lines)[-3000:]
            assert time.monotonic() < deadline, "".join(lines)[-3000:]
            time.sleep(0.1)

        token = _sign_in(port, password)
        stream = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        stream.request(
            "GET",
            "/kg/stream?" + urllib.parse.urlencode({"node_uri": PROPERTY}),
            headers={"Authorization": f"Bearer {token}"},
        )
        response = stream.getresponse()
        assert response.status == 200, response.read()[-1000:]
        assert json.loads(_first_chunk(response))["uri"] == PROPERTY

        process.send_signal(stop)
        # The stream ends, then the server.
        response.read()
        stream.close()
        assert process.wait(STOP_TIMEOUT) == EXIT_STATUS[stop]
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    reader.join(5)
    output = "".join(lines)
    assert "Application shutdown complete" in output
    assert "Traceback" not in output
    assert "ERROR" not in output


def _listening_port(lines) -> int | None:
    """The port of uvicorn's line, logged once the socket listens."""
    for line in list(lines):
        if match := re.search(r"Uvicorn running on http://[^:]+:(\d+)", line):
            return int(match[1])
    return None


def _first_chunk(response) -> bytes:
    """The stream's first node (indented JSON, its last line ``}``)."""
    lines = []
    while not lines or lines[-1] != b"}\n":
        line = response.readline()
        assert line, b"".join(lines)
        lines.append(line)
    return b"".join(lines)
