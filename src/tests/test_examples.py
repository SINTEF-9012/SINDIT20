"""The API scripts in examples/ (plan item B9.3, decision 52).

They run against a mocked API: no request leaves the test. Settings come from
options or SINDIT_* variables, never from the file; a presigned URL, its form
fields, a token or a response body is never printed.
"""

import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SIGNATURE = "made-up-signature-value"
TOKEN = "made-up-access-token-value"
UPLOAD_URL = "http://minio.invalid/b/k?X-Amz-Signature=" + SIGNATURE
DOWNLOAD_URL = "http://minio.invalid/b/k?X-Amz-Credential=" + SIGNATURE
NODE = "http://example.org/node/s3"


def _load(name, monkeypatch):
    for variable in ("SINDIT_API", "SINDIT_USERNAME", "SINDIT_NODE_URI"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("SINDIT_PASSWORD", "from-the-environment")
    spec = importlib.util.spec_from_file_location(
        f"example_{name}_under_test", REPO / "examples" / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.time, "sleep", lambda seconds: None)
    return module


class Response:
    def __init__(self, status_code, body=None):
        self.status_code = status_code
        self._body = body
        self.text = f"body with {SIGNATURE}"

    def json(self):
        return self._body


class FakeAPI:
    """/token, then the nodes in `nodes` one per GET (the last repeated), then
    the upload's answer."""

    def __init__(self, nodes, upload=None):
        self.nodes = list(nodes)
        self.upload = upload or Response(204)
        self.calls = []

    def post(self, url, data=None, **kwargs):
        self.calls.append(("POST", url))
        if url.endswith("/token"):
            return Response(200, {"access_token": TOKEN})
        if isinstance(self.upload, Exception):
            raise self.upload
        return self.upload

    def get(self, url, params=None, **kwargs):
        self.calls.append(("GET", url))
        body = self.nodes.pop(0) if len(self.nodes) > 1 else self.nodes[0]
        return Response(200, body)

    def put(self, url, data=None, **kwargs):
        self.calls.append(("PUT", url))
        return self.upload


def _run(module, monkeypatch, api, argv):
    monkeypatch.setattr(module.requests, "post", api.post)
    monkeypatch.setattr(module.requests, "get", api.get)
    monkeypatch.setattr(module.requests, "put", api.put)
    return module.main(argv)


ARGS = ["--api", "http://sindit.invalid", "--username", "tester", "--node-uri", NODE]
UPLOAD_POST = {
    "urlMode": "upload",
    "propertyValue": {"url": UPLOAD_URL, "fields": {"signature": SIGNATURE}},
}
UPLOAD_PUT = {"urlMode": "upload", "propertyValue": UPLOAD_URL}
DOWNLOAD = {"urlMode": "download", "propertyValue": DOWNLOAD_URL}


def _printed(capsys):
    out, err = capsys.readouterr()
    return out + err


def test_upload_settings_from_the_environment(monkeypatch):
    module = _load("s3_upload_via_api", monkeypatch)
    monkeypatch.setenv("SINDIT_API", "http://from-env.invalid/")
    monkeypatch.setenv("SINDIT_USERNAME", "env-user")
    monkeypatch.setenv("SINDIT_NODE_URI", NODE)
    args = module.parse_args([])
    assert (args.api, args.username, args.node_uri) == (
        "http://from-env.invalid",
        "env-user",
        NODE,
    )


def test_upload_options_win_over_the_environment(monkeypatch):
    module = _load("s3_upload_via_api", monkeypatch)
    monkeypatch.setenv("SINDIT_API", "http://from-env.invalid")
    monkeypatch.setenv("SINDIT_USERNAME", "env-user")
    monkeypatch.setenv("SINDIT_NODE_URI", "http://example.org/node/env")
    args = module.parse_args(ARGS)
    assert (args.api, args.username, args.node_uri) == (
        "http://sindit.invalid",
        "tester",
        NODE,
    )


def test_upload_without_node_uri_sends_nothing(monkeypatch):
    module = _load("s3_upload_via_api", monkeypatch)
    api = FakeAPI([UPLOAD_PUT])
    with pytest.raises(SystemExit):
        _run(module, monkeypatch, api, ARGS[:4])
    assert api.calls == []


@pytest.mark.parametrize("node", [UPLOAD_POST, UPLOAD_PUT])
def test_upload_prints_no_signed_value(monkeypatch, capsys, node):
    module = _load("s3_upload_via_api", monkeypatch)
    api = FakeAPI([node, DOWNLOAD])
    assert _run(module, monkeypatch, api, ARGS) == 0
    printed = _printed(capsys)
    assert SIGNATURE not in printed and TOKEN[:20] not in printed
    method = "POST" if node is UPLOAD_POST else "PUT"
    assert (method, UPLOAD_URL) in api.calls


@pytest.mark.parametrize("failure", ["status", "exception"])
def test_failed_upload_prints_no_signed_value(monkeypatch, capsys, failure):
    module = _load("s3_upload_via_api", monkeypatch)
    upload = Response(403)
    if failure == "exception":
        upload = module.requests.ConnectionError(f"failed: {UPLOAD_URL}")
    api = FakeAPI([UPLOAD_POST], upload=upload)
    assert _run(module, monkeypatch, api, ARGS) == 1
    printed = _printed(capsys)
    assert SIGNATURE not in printed and TOKEN[:20] not in printed


def test_download_mode_is_not_uploaded_to(monkeypatch):
    module = _load("s3_upload_via_api", monkeypatch)
    api = FakeAPI([DOWNLOAD])
    assert _run(module, monkeypatch, api, ARGS) == 1
    assert [method for method, _ in api.calls] == ["POST", "GET"]


def test_upload_mode_url_is_not_a_verified_upload(monkeypatch):
    module = _load("s3_upload_via_api", monkeypatch)
    # A SigV4 upload URL has no AWSAccessKeyId; only urlMode tells.
    api = FakeAPI([UPLOAD_PUT])
    assert _run(module, monkeypatch, api, ARGS) == 1


def test_seed_without_mqtt_host_sends_nothing(monkeypatch):
    module = _load("seed_nordic_test_lab", monkeypatch)
    monkeypatch.delenv("SINDIT_MQTT_HOST", raising=False)
    monkeypatch.setattr(
        module.urllib.request,
        "urlopen",
        lambda *a, **k: pytest.fail("a request was sent"),
    )
    monkeypatch.setattr("sys.argv", ["seed", "--username", "tester"])
    with pytest.raises(SystemExit):
        module.main()
