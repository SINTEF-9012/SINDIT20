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


class FakeSeedAPI:
    """The seeder's Api over a dict of stored nodes: records each call; a
    stored node reads as connected, a missing one answers 404."""

    def __init__(self, module, nodes=None):
        self.module = module
        self.nodes = {} if nodes is None else nodes
        self.calls = []

    def login(self, username, password):
        self.calls.append(("LOGIN", username))

    def post(self, path, body=None, **params):
        self.calls.append(("POST", path))
        if path == "/ws/switch":
            return {"uri": PREFIX + params["workspace_name"]}
        if body and "uri" in body:
            self.nodes[body["uri"]] = body

    def get(self, path, **params):
        self.calls.append(("GET", path))
        if params.get("node_uri") not in self.nodes:
            raise self.module.ApiError("GET /kg/node -> HTTP 404", 404)
        return {**self.nodes[params["node_uri"]], "isConnected": "true"}

    def delete(self, path, **params):
        self.calls.append(("DELETE", path))


PREFIX = "http://example.org/ws/"
CHAMBER = PREFIX + "ntl-climate-chamber-cc01"
MQTT_WRITES = {"/kg/connection", "/kg/streaming_property"}


def _seed_main(module, monkeypatch, api, *argv):
    monkeypatch.delenv("SINDIT_MQTT_HOST", raising=False)
    monkeypatch.setattr(module, "Api", lambda base: api)
    monkeypatch.setattr("sys.argv", ["seed", "--username", "tester", *argv])
    return module.main()


def test_seed_options_all_have_help(monkeypatch):
    module = _load("seed_nordic_test_lab", monkeypatch)
    actions = module.parser()._actions
    assert len(actions) > 5
    for action in actions:
        assert action.help, action.option_strings


@pytest.mark.parametrize(
    "argv", [["--password", "PW-VALUE"], ["--password=PW-VALUE"], ["--pass=PW-VALUE"]]
)
def test_seed_refuses_a_password_option_without_echoing_it(monkeypatch, capsys, argv):
    module = _load("seed_nordic_test_lab", monkeypatch)
    api = FakeSeedAPI(module)
    with pytest.raises(SystemExit) as exit_:
        _seed_main(module, monkeypatch, api, *argv)
    assert exit_.value.code == 2
    printed = _printed(capsys)
    assert "PW-VALUE" not in printed
    assert "no --password option" in printed and "SINDIT_PASSWORD" in printed
    assert api.calls == []


def test_seed_without_mqtt_host_leaves_out_mqtt(monkeypatch, capsys):
    module = _load("seed_nordic_test_lab", monkeypatch)
    api = FakeSeedAPI(module)
    assert _seed_main(module, monkeypatch, api) == 0
    paths = [path for method, path in api.calls if method == "POST"]
    assert not MQTT_WRITES & set(paths)
    assert paths.count("/kg/asset") == 3
    assert "no --mqtt-host: no new MQTT connection" in capsys.readouterr().out


def test_seed_without_a_broker_keeps_an_earlier_runs_live_properties(
    monkeypatch, capsys
):
    module = _load("seed_nordic_test_lab", monkeypatch)
    api = FakeSeedAPI(module)
    assert _seed_main(module, monkeypatch, api, "--mqtt-host", "broker") == 0
    linked = api.nodes[CHAMBER]["assetProperties"]
    assert len(linked) == 3
    capsys.readouterr()

    again = FakeSeedAPI(module, api.nodes)
    assert _seed_main(module, monkeypatch, again) == 0
    assert again.nodes[CHAMBER]["assetProperties"] == linked
    assert not MQTT_WRITES & {path for _, path in again.calls}
    assert "kept 2 live properties" in capsys.readouterr().out


def test_seed_stops_when_a_node_cannot_be_read(monkeypatch):
    module = _load("seed_nordic_test_lab", monkeypatch)
    api = FakeSeedAPI(module)

    def unavailable(path, **params):
        raise module.ApiError("GET /kg/node -> HTTP 503", 503)

    api.get = unavailable
    with pytest.raises(module.ApiError):
        _seed_main(module, monkeypatch, api)
    assert ("POST", "/kg/asset") not in api.calls


def test_seed_says_it_waits_for_the_broker(monkeypatch, capsys):
    module = _load("seed_nordic_test_lab", monkeypatch)
    api = FakeSeedAPI(module)
    assert _seed_main(module, monkeypatch, api, "--mqtt-host", "broker") == 0
    out = capsys.readouterr().out
    assert out.index("waiting up to 60 s") < out.index("connected=True")
    assert ("POST", "/kg/connection") in api.calls
    assert ("POST", "/kg/streaming_property") in api.calls


class FakeResetAPI(FakeSeedAPI):
    """Deletes as the backend does: each route takes its own query parameter
    (any other is 422); `DELETE /kg/node` answers 404 for a relationship
    (BE-34) and `DELETE /kg/relationship` 422 for a stored node of another
    class; an unknown URI is 404 on both; `failing` answers 503."""

    ROUTES = {"/kg/relationship": "relationship_uri", "/kg/node": "node_uri"}

    def __init__(self, module, relationships, nodes, failing=()):
        super().__init__(module)
        self.relationships = set(relationships)
        self.stored = set(nodes)
        self.failing = set(failing)

    def delete(self, path, **params):
        if set(params) != {self.ROUTES[path]}:
            raise self.module.ApiError(f"DELETE {path} -> HTTP 422", 422)
        uri = params[self.ROUTES[path]]
        self.calls.append(("DELETE", path, uri))
        if uri in self.failing:
            raise self.module.ApiError(f"DELETE {path} -> HTTP 503", 503)
        own, other = (self.relationships, self.stored)
        if path == "/kg/node":
            own, other = other, own
        elif uri in other:
            raise self.module.ApiError(f"DELETE {path} -> HTTP 422", 422)
        if uri not in own:
            raise self.module.ApiError(f"DELETE {path} -> HTTP 404", 404)
        own.discard(uri)


def _relationship_uris(module):
    return [f"{PREFIX}ntl-rel-{t}-{s}-{g}" for t, s, g, _ in module.RELATIONSHIPS]


def test_reset_deletes_relationships_through_their_route(monkeypatch, capsys):
    module = _load("seed_nordic_test_lab", monkeypatch)
    relationships = _relationship_uris(module)
    nodes = [CHAMBER, PREFIX + "ntl-demo-mqtt"]
    api = FakeResetAPI(module, relationships, nodes)
    assert _seed_main(module, monkeypatch, api, "--reset") == 0
    assert api.relationships == set() and api.stored == set()
    for uri in relationships:
        assert ("DELETE", "/kg/relationship", uri) in api.calls
        assert ("DELETE", "/kg/node", uri) not in api.calls
    out = capsys.readouterr().out
    assert not any(uri in out for uri in relationships)


def test_reset_takes_a_missing_relationship_as_gone(monkeypatch, capsys):
    module = _load("seed_nordic_test_lab", monkeypatch)
    relationships = _relationship_uris(module)
    api = FakeResetAPI(module, relationships[1:], [])
    assert _seed_main(module, monkeypatch, api, "--reset") == 0
    assert api.relationships == set()
    assert relationships[0] not in capsys.readouterr().out


def test_reset_reports_a_failed_relationship_delete(monkeypatch, capsys):
    module = _load("seed_nordic_test_lab", monkeypatch)
    relationships = _relationship_uris(module)
    api = FakeResetAPI(module, relationships, [], failing=relationships[:1])
    assert _seed_main(module, monkeypatch, api, "--reset") == 0
    assert api.relationships == {relationships[0]}
    out = capsys.readouterr().out
    assert f"skip {relationships[0]}: DELETE /kg/relationship -> HTTP 503" in out
