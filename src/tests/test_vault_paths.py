"""Secret paths cannot leave a user's vault, and a user lists only their own
secrets (BE-16, BE-29).

Before this fix the HashiCorp user vault built ``<username>/<path>`` without
checking the path: hvac keeps ``..`` segments and urllib3 removes them, so
``../bob/x`` read bob's secret under the shared token. Its listing read only
the top level of the mount and turned the user's folder into one empty path.

HashiCorp Vault is replaced by :class:`FakeKV` (KV version 2 semantics:
one-level LIST with folders ending in ``/``, ``InvalidPath`` for nothing
there), or, where the URL that would be sent matters, by a real hvac client
whose HTTP transport records requests. File vaults are temporary files.
The /vault routes are imported with HashiCorp Vault enabled against a
stand-in ``sindit.initialize_kg_connectors`` (as in test_metamodel_auth.py).
"""

import importlib
import json
import logging
import os
import secrets
import sys
import threading
import types
from unittest import mock

import hvac
import pytest
import requests
from fastapi.testclient import TestClient
from requests.adapters import BaseAdapter

from sindit.common.vault import vault as vault_module
from sindit.common.vault.vault import (
    FsVault,
    FsVaultService,
    HashiCorpVault,
    HashiCorpVaultService,
)

TRAVERSAL_PATHS = [
    "../bob/conn/pass",
    "conn/../../bob/conn/pass",
    "..",
    ".",
    "./conn/pass",
    "conn/./pass",
    "/bob/conn/pass",
    "/",
    "",
    "conn//pass",
    "conn/pass/",
    "conn\\..\\..\\bob",
    "..\\bob",
    "%2e%2e/bob/conn/pass",
    "%2E%2E/bob/conn/pass",
    ".%2e/bob/conn/pass",
    "%252e%252e/bob/conn/pass",
    "..%2fbob/conn/pass",
    "conn%2F..%2F..%2Fbob",
    "conn/pass\x00",
    "conn\n/pass",
    "conn/\x7fpass",
    "conn/%0apass",
    "%2525252e%2525252e/bob/conn/pass",
    "conn/%25252525252525252541",
]

BAD_USERNAMES = ["", ".", "..", "alice/x", "../bob", "a\\b", "%2e%2e", "a\nb"]


class FakeKV:
    """``client.secrets.kv.v2`` of hvac over a dict, recording every call."""

    def __init__(self):
        self.data = {}
        self.calls = []
        # KV checks and writes a check-and-set write as one step.
        self.lock = threading.Lock()

    def read_secret_version(self, path, raise_on_deleted_version=None):
        self.calls.append(("read", path))
        if path not in self.data:
            raise hvac.exceptions.InvalidPath()
        return {"data": {"data": {"value": self.data[path]}}}

    def create_or_update_secret(self, path, secret, cas=None):
        self.calls.append(("write", path) if cas is None else ("write", path, cas))
        with self.lock:
            if cas is not None and cas != (1 if path in self.data else 0):
                raise hvac.exceptions.InvalidRequest(
                    errors=["check-and-set parameter did not match the current version"]
                )
            self.data[path] = secret["value"]

    def read_secret_metadata(self, path):
        self.calls.append(("metadata", path))
        if path not in self.data:
            raise hvac.exceptions.InvalidPath()
        return {"data": {"versions": {"1": {}}}}

    def delete_metadata_and_all_versions(self, path):
        self.calls.append(("delete", path))
        self.data.pop(path, None)

    def list_secrets(self, path):
        self.calls.append(("list", path))
        folder = path.strip("/")
        folder = folder + "/" if folder else ""
        keys = set()
        for key in self.data:
            if key.startswith(folder):
                rest = key[len(folder) :]
                head, sep, _ = rest.partition("/")
                keys.add(head + sep)
        if not keys:
            raise hvac.exceptions.InvalidPath()
        return {"data": {"keys": sorted(keys)}}


@pytest.fixture
def kv(monkeypatch):
    fake = FakeKV()
    client = mock.MagicMock()
    client.secrets.kv.v2 = fake
    monkeypatch.setattr(vault_module.hvac, "Client", lambda **_: client)
    return fake


@pytest.fixture
def hashicorp(kv):
    service = HashiCorpVaultService("http://vault.invalid:8200", "token")
    kv.data.update(
        {
            "alice/conn/pass": "alice-conn",
            "alice/conn/deep/token": "alice-deep",
            "alice/key": "alice-key",
            "bob/conn/pass": "bob-conn",
            "alicex/key": "alicex-key",
            "SECRET_KEY": "server-secret",
        }
    )
    kv.calls.clear()
    return service


# ------------------------------------------------------- HashiCorp: paths


@pytest.mark.parametrize("path", TRAVERSAL_PATHS)
def test_hashicorp_user_vault_rejects_path_and_sends_nothing(hashicorp, kv, path):
    alice = hashicorp.get_vault("alice")
    with pytest.raises(ValueError):
        alice.resolveSecret(path)
    with pytest.raises(ValueError):
        alice.storeSecret(path, "overwritten")
    with pytest.raises(ValueError):
        alice.deleteSecret(path)
    assert kv.calls == []
    assert kv.data["bob/conn/pass"] == "bob-conn"


@pytest.mark.parametrize("path", ["../SECRET_KEY", "%2e%2e/SECRET_KEY"])
def test_hashicorp_user_vault_cannot_reach_server_secrets(hashicorp, kv, path):
    with pytest.raises(ValueError):
        hashicorp.get_vault("alice").resolveSecret(path)
    assert kv.calls == []


@pytest.mark.parametrize("path", TRAVERSAL_PATHS)
def test_hashicorp_global_vault_rejects_path_and_sends_nothing(kv, path):
    vault = HashiCorpVault("http://vault.invalid:8200", "token")
    with pytest.raises(ValueError):
        vault.resolveSecret(path)
    with pytest.raises(ValueError):
        vault.storeSecret(path, "x")
    with pytest.raises(ValueError):
        vault.deleteSecret(path)
    assert kv.calls == []


def test_hashicorp_user_vault_keeps_valid_paths_under_its_prefix(hashicorp, kv):
    alice = hashicorp.get_vault("alice")
    assert alice.resolveSecret("conn/pass") == "alice-conn"
    assert alice.resolveSecret("conn/deep/token") == "alice-deep"
    assert alice.storeSecret("new secret/with spaces.and-dots..x", "v") is True
    assert kv.data["alice/new secret/with spaces.and-dots..x"] == "v"
    assert alice.deleteSecret("key") is True
    assert "alice/key" not in kv.data
    assert all(path.startswith("alice/") for _, path in kv.calls)


def test_hashicorp_missing_secret_resolves_to_none(hashicorp):
    # The Vault interface: None if the secret was not found (B1.4 follow-up).
    assert hashicorp.get_vault("alice").resolveSecret("no/such/secret") is None
    assert HashiCorpVault("http://vault.invalid", "t").resolveSecret("none") is None


@pytest.mark.parametrize("username", BAD_USERNAMES)
def test_hashicorp_vault_needs_a_single_segment_username(hashicorp, kv, username):
    with pytest.raises(ValueError):
        hashicorp.get_vault(username)
    assert kv.calls == []


# ----------------------------------------------------- HashiCorp: listing


def test_hashicorp_listing_returns_own_paths_relative_to_the_prefix(hashicorp, kv):
    assert hashicorp.get_vault("alice").listSecretPaths() == [
        "conn/deep/token",
        "conn/pass",
        "key",
    ]
    assert hashicorp.get_vault("bob").listSecretPaths() == ["conn/pass"]
    assert hashicorp.get_vault("alicex").listSecretPaths() == ["key"]
    listed = [path for op, path in kv.calls if op == "list"]
    assert listed and all(
        path.split("/")[0] in ("alice", "bob", "alicex") for path in listed
    )


def test_hashicorp_listing_reads_only_the_users_folder(hashicorp, kv):
    hashicorp.get_vault("alice").listSecretPaths()
    assert kv.calls and all(
        op == "list" and path.startswith("alice/") for op, path in kv.calls
    )


def test_hashicorp_listing_skips_names_that_are_not_valid_segments(hashicorp, kv):
    """Names stored by other means are not listed further or returned: a
    folder with an encoded separator would otherwise be sent back to hvac."""
    kv.data.update(
        {
            "alice/..%2fbob/pass": "x",
            "alice/%2e%2e/pass": "x",
            "alice/odd\\name": "x",
            "alice/conn/%2e%2e": "x",
        }
    )
    assert hashicorp.get_vault("alice").listSecretPaths() == [
        "conn/deep/token",
        "conn/pass",
        "key",
    ]
    listed = [path for op, path in kv.calls if op == "list"]
    assert sorted(listed) == ["alice/", "alice/conn/", "alice/conn/deep/"]


def test_hashicorp_global_listing_keeps_its_top_level_contract(kv):
    """Only the user vault lists recursively; the global vault still returns
    the keys at the top of the mount, folders ending with '/'."""
    kv.data.update({"SECRET_KEY": "s", "alice/conn/pass": "p", "bob/k": "k"})
    vault = HashiCorpVault("http://vault.invalid:8200", "token")
    assert vault.listSecretPaths() == ["SECRET_KEY", "alice/", "bob/"]
    assert kv.calls == [("list", "")]
    kv.data.clear()
    assert vault.listSecretPaths() == []


def test_hashicorp_listing_of_a_user_without_secrets_is_empty(hashicorp):
    assert hashicorp.get_vault("carol").listSecretPaths() == []


def test_hashicorp_listed_paths_resolve(hashicorp):
    alice = hashicorp.get_vault("alice")
    values = {path: alice.resolveSecret(path) for path in alice.listSecretPaths()}
    assert values == {
        "conn/deep/token": "alice-deep",
        "conn/pass": "alice-conn",
        "key": "alice-key",
    }


# ------------------------------------- HashiCorp: what reaches the server


class RecordingTransport(BaseAdapter):
    """Records each HTTP request hvac would send and answers it with an empty
    secret, so no server is contacted."""

    def __init__(self):
        super().__init__()
        self.urls = []

    def send(self, request, **_):
        self.urls.append(request.url)
        response = requests.Response()
        response.status_code = 200
        response.headers["Content-Type"] = "application/json"
        response._content = json.dumps(
            {"data": {"data": {"value": "v"}, "keys": []}}
        ).encode()
        response.request, response.url = request, request.url
        return response

    def close(self):
        pass


@pytest.fixture
def transport():
    recorder = RecordingTransport()
    service = HashiCorpVaultService("http://vault.invalid:8200", "token")
    service._base_vault.client.adapter.session.mount("http://", recorder)
    return service, recorder


def test_hvac_would_send_dot_segments_outside_the_prefix(transport):
    """Why '..' must be rejected before hvac: the URL it sends has the dot
    segments removed, while percent-encoded ones stay literal (hvac encodes
    '%'). The real client and HTTP stack, with a recording transport."""
    service, recorder = transport
    client = service._base_vault.client
    client.secrets.kv.v2.read_secret_version(
        path="alice/../bob/x", raise_on_deleted_version=True
    )
    assert recorder.urls[-1].endswith("/v1/secret/data/bob/x")
    client.secrets.kv.v2.read_secret_version(
        path="alice/%2e%2e/bob/x", raise_on_deleted_version=True
    )
    assert recorder.urls[-1].endswith("/v1/secret/data/alice/%252e%252e/bob/x")


@pytest.mark.parametrize("path", TRAVERSAL_PATHS)
def test_rejected_paths_send_no_request(transport, path):
    service, recorder = transport
    with pytest.raises(ValueError):
        service.get_vault("alice").resolveSecret(path)
    assert recorder.urls == []


def test_valid_path_is_sent_under_the_prefix(transport):
    service, recorder = transport
    assert service.get_vault("alice").resolveSecret("conn/pass") == "v"
    assert recorder.urls == ["http://vault.invalid:8200/v1/secret/data/alice/conn/pass"]


# ------------------------------------------------------------- file vault


@pytest.fixture
def fs(tmp_path):
    return FsVaultService(str(tmp_path / "vault.properties"))


@pytest.mark.parametrize("path", TRAVERSAL_PATHS)
def test_file_vault_rejects_storing_an_invalid_path(fs, tmp_path, path):
    alice = fs.get_vault("alice")
    alice.storeSecret("conn/pass", "kept")
    before = (tmp_path / "vault_alice.properties").read_bytes()
    with pytest.raises(ValueError):
        alice.storeSecret(path, "x")
    assert (tmp_path / "vault_alice.properties").read_bytes() == before
    assert alice.listSecretPaths() == ["conn/pass"]


def test_file_vault_still_reads_secrets_stored_before_the_rules(tmp_path):
    """Keys are looked up literally and never become file paths, so a secret
    stored under an old-style path stays readable and deletable (the stored
    layout does not change)."""
    path = tmp_path / "vault_alice.properties"
    legacy = FsVault(str(path))
    legacy.configs["/old/path"] = "legacy"
    with open(path, "wb") as f:
        legacy.configs.store(f, encoding="utf-8")

    alice = FsVaultService(str(tmp_path / "vault.properties")).get_vault("alice")
    assert alice.resolveSecret("/old/path") == "legacy"
    assert alice.listSecretPaths() == ["/old/path"]
    assert alice.deleteSecret("/old/path") is True
    assert alice.listSecretPaths() == []


def test_file_vault_listing_returns_only_own_paths(fs):
    fs.get_vault("alice").storeSecret("conn/pass", secrets.token_hex(8))
    fs.get_vault("bob").storeSecret("bob/only", secrets.token_hex(8))
    assert fs.get_vault("alice").listSecretPaths() == ["conn/pass"]
    assert fs.get_vault("bob").listSecretPaths() == ["bob/only"]


def test_file_vault_listing_is_not_broken_by_a_concurrent_store(fs):
    """The listing route runs in a worker thread while a store can run on the
    event loop: a store waits until the listing has its snapshot.

    The listing pauses after its first key until the writer is trying to take
    the vault's lock; without that handshake (no lock, or the writer never
    got there) the test fails instead of passing without concurrency."""
    alice = fs.get_vault("alice")
    alice.storeSecret("a", "1")
    alice.storeSecret("b", "2")
    paused, writer_waits, stored = (threading.Event() for _ in range(3))
    seen = {}

    class SignallingLock:
        """The vault's lock; tells when the writer thread tries to take it."""

        def __init__(self, lock):
            self._lock = lock

        def __enter__(self):
            if threading.current_thread() is writer:
                writer_waits.set()
            return self._lock.__enter__()

        def __exit__(self, *exc):
            return self._lock.__exit__(*exc)

    class PausingKeys(dict):
        def __iter__(self):
            for index, key in enumerate(super().__iter__()):
                yield key
                if index == 0:
                    paused.set()
                    seen["handshake"] = writer_waits.wait(5)
                    seen["stored while listing"] = stored.is_set()

    alice._lock = SignallingLock(getattr(alice, "_lock", threading.Lock()))
    alice.configs._properties = PausingKeys(alice.configs._properties)

    def store():
        paused.wait(5)
        alice.storeSecret("c", "3")
        stored.set()

    writer = threading.Thread(target=store)
    writer.start()
    try:
        assert alice.listSecretPaths() == ["a", "b"]
    finally:
        writer.join(5)
    assert seen == {"handshake": True, "stored while listing": False}
    assert stored.is_set()
    assert alice.listSecretPaths() == ["a", "b", "c"]


@pytest.mark.parametrize("username", BAD_USERNAMES)
def test_file_vault_needs_a_single_segment_username(fs, tmp_path, username):
    with pytest.raises(ValueError):
        fs.get_vault(username)
    assert sorted(p.name for p in tmp_path.iterdir()) == []


# ------------------------------------------- /vault routes, HashiCorp backend

# Modules imported fresh here, and restored afterwards.
_FRESH = (
    "sindit.api.api",
    "sindit.api.authentication_endpoints",
    "sindit.api.vault_endpoints",
    "sindit.initialize_authentication",
    "sindit.initialize_kg_connectors",
    "sindit.initialize_vault",
)


@pytest.fixture(scope="module")
def api(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("vault_paths")
    (tmp / "user.json").write_text("{}")
    kv = FakeKV()
    client = mock.MagicMock()
    client.secrets.kv.v2 = kv
    stand_in = types.ModuleType("sindit.initialize_kg_connectors")
    stand_in.sindit_kg_connector = mock.MagicMock()
    saved = {name: sys.modules.pop(name) for name in _FRESH if name in sys.modules}
    missing = object()
    saved_attrs = {}
    for name in _FRESH:
        parent, child = name.rsplit(".", 1)
        saved_attrs[name] = getattr(importlib.import_module(parent), child, missing)

    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("USE_KEYCLOAK", "False")
        mp.setenv("USE_HASHICORP_VAULT", "True")
        mp.setenv("HASHICORP_URL", "http://vault.invalid:8200")
        mp.setenv("HASHICORP_TOKEN", "not-a-token")
        mp.setenv("SECRET_KEY", secrets.token_hex(32))
        mp.setenv("USER_PATH", str(tmp / "user.json"))
        mp.setenv("WORKSPACE_PATH", str(tmp / "workspace.json"))
        mp.setattr(vault_module.hvac, "Client", lambda **_: client)
        sys.modules["sindit.initialize_kg_connectors"] = stand_in
        try:
            from sindit.api.api import app
            from sindit.api.authentication_endpoints import get_current_active_user
            import sindit.api.vault_endpoints  # noqa: F401 - registers the routes
            import sindit.initialize_vault as initialize_vault
            from sindit.authentication.models import User

            user = {"name": "alice"}
            app.dependency_overrides[get_current_active_user] = lambda: User(
                username=user["name"]
            )
            yield types.SimpleNamespace(
                client=TestClient(app), kv=kv, user=user, vault=initialize_vault
            )
        finally:
            app.dependency_overrides.clear()
            for name in _FRESH:
                sys.modules.pop(name, None)
            sys.modules.update(saved)
            # Imports also bind each module on its parent package; undo that too.
            for name, value in saved_attrs.items():
                parent, child = name.rsplit(".", 1)
                if value is missing:
                    if hasattr(sys.modules[parent], child):
                        delattr(sys.modules[parent], child)
                else:
                    setattr(sys.modules[parent], child, value)


@pytest.fixture
def routes(api):
    api.kv.data.clear()
    api.kv.data.update(
        {
            "alice/conn/pass": "alice-conn",
            "alice/key": "alice-key",
            "bob/conn/pass": "bob-conn",
            "SECRET_KEY": "server-secret",
        }
    )
    api.kv.calls.clear()
    api.user["name"] = "alice"
    return api


@pytest.mark.parametrize("path", TRAVERSAL_PATHS)
def test_store_route_rejects_path_and_sends_nothing(routes, path):
    response = routes.client.post(
        "/vault/secret", json={"secret_path": path, "secret_value": "overwritten"}
    )
    assert response.status_code == 400
    assert routes.kv.calls == []
    assert routes.kv.data["bob/conn/pass"] == "bob-conn"


def test_store_route_stores_under_the_users_prefix(routes):
    response = routes.client.post(
        "/vault/secret", json={"secret_path": "new/secret", "secret_value": "v"}
    )
    assert response.status_code == 200
    assert routes.kv.data["alice/new/secret"] == "v"


def test_store_route_no_longer_takes_the_secret_in_the_query_string(routes):
    # BE-71, decision 9: the deprecated query-parameter form is gone, so a
    # secret sent in the URL (which access logs record) is never stored.
    response = routes.client.post(
        "/vault/secret", params={"secret_path": "new/secret", "secret_value": "v"}
    )
    assert response.status_code == 422
    assert routes.kv.calls == []
    assert "alice/new/secret" not in routes.kv.data


def test_store_route_ignores_query_parameters_next_to_a_body(routes):
    response = routes.client.post(
        "/vault/secret",
        params={"secret_path": "from/query", "secret_value": "q"},
        json={"secret_path": "from/body", "secret_value": "b"},
    )
    assert response.status_code == 200
    assert routes.kv.data["alice/from/body"] == "b"
    assert "alice/from/query" not in routes.kv.data


def test_store_route_documents_no_query_parameters(routes):
    operation = routes.client.get("/openapi.json").json()["paths"]["/vault/secret"]
    assert "parameters" not in operation["post"] or not [
        p for p in operation["post"]["parameters"] if p["in"] == "query"
    ]
    body = operation["post"]["requestBody"]
    assert body["required"] is True
    schema = body["content"]["application/json"]["schema"]
    assert schema == {"$ref": "#/components/schemas/StoreSecretRequest"}


@pytest.mark.parametrize("body", [None, "null"])
def test_store_route_without_a_body_is_422(routes, body):
    response = routes.client.post(
        "/vault/secret",
        content=body,
        headers={"Content-Type": "application/json"} if body else {},
    )
    assert response.status_code == 422
    assert routes.kv.calls == []


@pytest.mark.parametrize(
    "error",
    [
        vault_module.VaultFileError("/srv/data/vault_alice.properties", OSError()),
        OSError(28, "No space left on device", "/srv/data/vault_alice.properties"),
    ],
)
def test_vault_storage_errors_are_server_errors_without_detail(
    routes, monkeypatch, error
):
    """A user vault file that cannot be read or written is the server's
    fault (B1.6c): 500, and the body names no server file."""

    def broken(username):
        raise error

    monkeypatch.setattr(routes.vault.vault_service, "get_vault", broken)
    stored = routes.client.post(
        "/vault/secret", json={"secret_path": "new/secret", "secret_value": "v"}
    )
    listed = routes.client.get("/vault/path")
    for response in (stored, listed):
        assert response.status_code == 500
        assert response.json() == {"detail": "Vault storage error"}


@pytest.mark.parametrize(
    "error", [requests.ConnectionError("vault.internal:8200"), requests.Timeout()]
)
def test_an_unreachable_hashicorp_vault_is_503(routes, monkeypatch, error):
    """A transport error is an ``OSError`` too: it answered as a storage
    error, 500 (B4.1, review of !41). Now 503 without detail."""

    def unreachable(username):
        raise error

    monkeypatch.setattr(routes.vault.vault_service, "get_vault", unreachable)
    stored = routes.client.post(
        "/vault/secret", json={"secret_path": "new/secret", "secret_value": "v"}
    )
    listed = routes.client.get("/vault/path")
    for response in (stored, listed):
        assert response.status_code == 503
        assert "vault.internal" not in response.text


def test_the_list_route_rejects_an_invalid_owner_with_400(routes, monkeypatch):
    def invalid(username):
        raise vault_module.InvalidSecretPath("The vault owner name contains '/'")

    monkeypatch.setattr(routes.vault.vault_service, "get_vault", invalid)
    response = routes.client.get("/vault/path")

    assert response.status_code == 400


def test_list_route_returns_only_the_users_paths(routes):
    response = routes.client.get("/vault/path")
    assert response.status_code == 200
    assert response.json() == {"secret_paths": ["conn/pass", "key"]}
    routes.user["name"] = "bob"
    assert routes.client.get("/vault/path").json() == {"secret_paths": ["conn/pass"]}
    routes.user["name"] = "carol"
    assert routes.client.get("/vault/path").json() == {"secret_paths": []}
    assert all(path.split("/")[0] != "SECRET_KEY" for _, path in routes.kv.calls)


@pytest.mark.parametrize(
    "path", ["../bob/conn/pass", "../SECRET_KEY", "%2e%2e/SECRET_KEY", "/x"]
)
def test_resolve_user_secret_rejects_path_and_sends_nothing(routes, path):
    with pytest.raises(routes.vault.UnresolvedSecret) as raised:
        routes.vault.resolve_user_secret("alice", path)
    assert "bob-conn" not in str(raised.value)
    assert "server-secret" not in str(raised.value)
    assert routes.kv.calls == []
    assert routes.vault.resolve_user_secret("alice", "conn/pass") == "alice-conn"


def test_store_route_never_logs_the_path(routes, caplog):
    path = "../bob\nforged log line"
    with caplog.at_level(logging.DEBUG, logger="sindit"):
        response = routes.client.post(
            "/vault/secret", json={"secret_path": path, "secret_value": "v"}
        )
    assert response.status_code == 400
    assert routes.kv.calls == []
    messages = [r.getMessage() for r in caplog.records if r.name == "sindit"]
    assert any("Error storing a secret" in m for m in messages)
    assert all("forged log line" not in m and "\n" not in m for m in messages)


# ------------------------------------- DELETE /vault/secret (B6.13, 40-42)


def delete(routes, path=None, **kwargs):
    if path is not None:
        kwargs["json"] = {"secret_path": path}
    return routes.client.request("DELETE", "/vault/secret", **kwargs)


def test_file_vault_delete_of_a_missing_path_raises_secret_not_found(tmp_path):
    vault = FsVault(str(tmp_path / "vault.properties"))
    vault.storeSecret("conn/pass", "kept")
    before = (tmp_path / "vault.properties").read_bytes()
    with pytest.raises(vault_module.SecretNotFound) as raised:
        vault.deleteSecret("no/such")
    assert not isinstance(raised.value, KeyError)
    assert "no/such" not in str(raised.value)
    assert (tmp_path / "vault.properties").read_bytes() == before


def test_hashicorp_delete_of_a_missing_path_raises_and_deletes_nothing(hashicorp, kv):
    with pytest.raises(vault_module.SecretNotFound):
        hashicorp.get_vault("alice").deleteSecret("no/such")
    assert kv.calls == [("metadata", "alice/no/such")]


def test_delete_route_deletes_only_the_callers_secret(routes):
    response = delete(routes, "conn/pass")
    assert response.status_code == 200
    assert response.json() == {"result": True}
    assert routes.client.get("/vault/path").json() == {"secret_paths": ["key"]}
    with pytest.raises(routes.vault.UnresolvedSecret):
        routes.vault.resolve_user_secret("alice", "conn/pass")
    assert routes.kv.data["bob/conn/pass"] == "bob-conn"
    assert routes.kv.data["SECRET_KEY"] == "server-secret"
    assert all(path.startswith("alice/") for _, path in routes.kv.calls)


def test_delete_route_answers_404_for_a_missing_path(routes):
    response = delete(routes, "no/such")
    assert response.status_code == 404
    assert ("delete", "alice/no/such") not in routes.kv.calls
    routes.user["name"] = "carol"
    assert delete(routes, "conn/pass").status_code == 404
    assert routes.kv.data["alice/conn/pass"] == "alice-conn"
    assert routes.kv.data["bob/conn/pass"] == "bob-conn"


@pytest.mark.parametrize("path", TRAVERSAL_PATHS)
def test_delete_route_rejects_path_and_sends_nothing(routes, path):
    response = delete(routes, path)
    assert response.status_code == 400
    assert routes.kv.calls == []
    assert routes.kv.data["bob/conn/pass"] == "bob-conn"


def test_delete_route_does_not_take_the_path_in_the_query_string(routes):
    response = delete(routes, params={"secret_path": "conn/pass"})
    assert response.status_code == 422
    assert routes.kv.calls == []
    assert routes.kv.data["alice/conn/pass"] == "alice-conn"


def test_delete_route_ignores_query_parameters_next_to_a_body(routes):
    response = delete(routes, "key", params={"secret_path": "conn/pass"})
    assert response.status_code == 200
    assert "alice/key" not in routes.kv.data
    assert routes.kv.data["alice/conn/pass"] == "alice-conn"


@pytest.mark.parametrize("body", [None, "null", "{}"])
def test_delete_route_without_a_path_is_422(routes, body):
    response = routes.client.request(
        "DELETE",
        "/vault/secret",
        content=body,
        headers={"Content-Type": "application/json"} if body else {},
    )
    assert response.status_code == 422
    assert routes.kv.calls == []


def test_delete_route_documents_a_body_and_no_query_parameters(routes):
    operation = routes.client.get("/openapi.json").json()["paths"]["/vault/secret"]
    assert not [
        p for p in operation["delete"].get("parameters", []) if p["in"] == "query"
    ]
    body = operation["delete"]["requestBody"]
    assert body["required"] is True
    schema = body["content"]["application/json"]["schema"]
    assert schema == {"$ref": "#/components/schemas/DeleteSecretRequest"}
    responses = set(operation["delete"]["responses"])
    assert {"200", "400", "404", "422", "500", "503"} <= responses


def test_hashicorp_concurrent_deletes_of_one_secret_answer_one_not_found(
    hashicorp, kv, monkeypatch
):
    """Both deletes could read the metadata before either deleted it, and KV
    deletes a missing path without error: both succeeded (review of !65)."""
    read = kv.read_secret_metadata
    both_read = threading.Event()
    readers = []

    def slow_read(path):
        result = read(path)
        readers.append(path)
        if len(readers) == 2:
            both_read.set()
        both_read.wait(timeout=0.5)  # Long enough for the other to read too.
        return result

    monkeypatch.setattr(kv, "read_secret_metadata", slow_read)
    alice = hashicorp.get_vault("alice")
    outcomes = []

    def delete_key():
        try:
            outcomes.append(alice.deleteSecret("key"))
        except vault_module.SecretNotFound:
            outcomes.append("not found")

    threads = [threading.Thread(target=delete_key) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert sorted(outcomes, key=str) == [True, "not found"]
    assert "alice/key" not in kv.data


@pytest.fixture
def fs_routes(routes, tmp_path, monkeypatch):
    """The routes with a file vault service in place of HashiCorp Vault."""
    service = FsVaultService(str(tmp_path / "vault.properties"))
    monkeypatch.setattr(
        sys.modules["sindit.api.vault_endpoints"], "vault_service", service
    )
    for user in ("alice", "bob"):
        service.get_vault(user).storeSecret("conn/pass", f"{user}-conn")
    service.get_vault("alice").storeSecret("key", "alice-key")
    routes.fs = service
    return routes


def test_file_vault_delete_route_deletes_only_the_callers_secret(fs_routes, tmp_path):
    response = delete(fs_routes, "conn/pass")
    assert response.status_code == 200
    assert response.json() == {"result": True}
    assert fs_routes.client.get("/vault/path").json() == {"secret_paths": ["key"]}
    assert fs_routes.fs.get_vault("alice").resolveSecret("conn/pass") is None
    # Read from the file again: the delete was saved.
    assert FsVault(str(tmp_path / "vault_alice.properties")).listSecretPaths() == [
        "key"
    ]
    assert fs_routes.fs.get_vault("bob").resolveSecret("conn/pass") == "bob-conn"
    assert fs_routes.kv.calls == []


def test_file_vault_delete_route_answers_404_for_a_missing_path(fs_routes):
    assert delete(fs_routes, "no/such").status_code == 404
    fs_routes.user["name"] = "carol"
    assert delete(fs_routes, "conn/pass").status_code == 404
    assert fs_routes.fs.get_vault("alice").resolveSecret("conn/pass") == "alice-conn"
    assert fs_routes.fs.get_vault("bob").resolveSecret("conn/pass") == "bob-conn"


def test_file_vault_delete_route_keeps_the_secret_when_the_file_cannot_be_written(
    fs_routes, monkeypatch, tmp_path
):
    before = (tmp_path / "vault_alice.properties").read_bytes()

    def refuse(path, content):
        raise OSError(28, "No space left on device", path)

    monkeypatch.setattr(vault_module, "write_private_file", refuse)
    response = delete(fs_routes, "conn/pass")
    assert response.status_code == 500
    assert response.json() == {"detail": "Vault storage error"}
    assert fs_routes.fs.get_vault("alice").resolveSecret("conn/pass") == "alice-conn"
    assert (tmp_path / "vault_alice.properties").read_bytes() == before


@pytest.mark.parametrize(
    "error",
    [
        vault_module.VaultFileError("/srv/data/vault_alice.properties", OSError()),
        OSError(28, "No space left on device", "/srv/data/vault_alice.properties"),
    ],
)
def test_delete_route_storage_errors_are_server_errors_without_detail(
    routes, monkeypatch, error
):
    def broken(username):
        raise error

    monkeypatch.setattr(routes.vault.vault_service, "get_vault", broken)
    response = delete(routes, "conn/pass")
    assert response.status_code == 500
    assert response.json() == {"detail": "Vault storage error"}


@pytest.mark.parametrize(
    "error", [requests.ConnectionError("vault.internal:8200"), requests.Timeout()]
)
def test_delete_route_with_an_unreachable_hashicorp_vault_is_503(
    routes, monkeypatch, error
):
    def unreachable(path):
        raise error

    monkeypatch.setattr(routes.kv, "read_secret_metadata", unreachable)
    response = delete(routes, "conn/pass")
    assert response.status_code == 503
    assert "vault.internal" not in response.text
    assert routes.kv.data["alice/conn/pass"] == "alice-conn"


@pytest.mark.parametrize(
    "path, status",
    [("conn/pass", 200), ("no/such-secret", 404), ("../bob\nforged", 400)],
)
def test_delete_route_never_logs_the_path_or_the_username(routes, caplog, path, status):
    routes.user["name"] = "alice"
    with caplog.at_level(logging.DEBUG, logger="sindit"):
        response = delete(routes, path)
    assert response.status_code == status
    messages = [r.getMessage() for r in caplog.records if r.name.startswith("sindit")]
    for text in (path, "such-secret", "forged", "alice"):
        assert all(text not in m for m in messages)


# ------------------------------------- create-only POST /vault/secret (B8.1)

EXISTS = {"detail": "A secret is already stored at this path"}


def store(routes, path, value, **body):
    return routes.client.post(
        "/vault/secret", json={"secret_path": path, "secret_value": value, **body}
    )


def test_file_vault_create_only_stores_a_free_path_and_keeps_a_stored_one(tmp_path):
    vault = FsVault(str(tmp_path / "vault.properties"))
    assert vault.storeSecret("conn/pass", "first", create_only=True) is True
    before = (tmp_path / "vault.properties").read_bytes()
    with pytest.raises(vault_module.SecretExists) as raised:
        vault.storeSecret("conn/pass", "second", create_only=True)
    assert "conn/pass" not in str(raised.value)
    assert vault.resolveSecret("conn/pass") == "first"
    assert (tmp_path / "vault.properties").read_bytes() == before
    assert FsVault(str(tmp_path / "vault.properties")).resolveSecret("conn/pass") == (
        "first"
    )
    vault.storeSecret("conn/pass", "replaced")
    assert vault.resolveSecret("conn/pass") == "replaced"


def test_file_vault_concurrent_create_only_stores_one(tmp_path):
    """Each store's look-up waits until the other store has looked up too (or
    0.5 s): with the check inside the vault's lock, the second store waits for
    the lock and finds the first one's secret; a check outside it would let
    both find the path free and both store."""
    vault = FsVault(str(tmp_path / "vault.properties"))
    get = vault.configs.get
    both_looked, lookups = threading.Event(), []

    def slow_get(key, *args):
        result = get(key, *args)
        lookups.append(key)
        if len(lookups) == 2:
            both_looked.set()
        both_looked.wait(timeout=0.5)
        return result

    vault.configs.get = slow_get
    outcomes = []

    def create(value):
        try:
            vault.storeSecret("conn/pass", value, create_only=True)
            outcomes.append(("stored", value))
        except vault_module.SecretExists:
            outcomes.append(("exists", value))

    threads = [threading.Thread(target=create, args=(v,)) for v in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert sorted(outcome for outcome, _ in outcomes) == ["exists", "stored"]
    stored = next(value for outcome, value in outcomes if outcome == "stored")
    reopened = FsVault(str(tmp_path / "vault.properties"))
    assert reopened.resolveSecret("conn/pass") == stored


def test_hashicorp_create_only_is_a_check_and_set_write(hashicorp, kv):
    alice = hashicorp.get_vault("alice")
    assert alice.storeSecret("new/secret", "v", create_only=True) is True
    with pytest.raises(vault_module.SecretExists):
        alice.storeSecret("key", "other", create_only=True)
    assert kv.data["alice/key"] == "alice-key"
    alice.storeSecret("key", "replaced")
    assert kv.data["alice/key"] == "replaced"
    # One request each, no read before the write; cas only with create_only.
    assert kv.calls == [
        ("write", "alice/new/secret", 0),
        ("write", "alice/key", 0),
        ("write", "alice/key"),
    ]


def test_hashicorp_create_only_passes_other_invalid_requests_on(
    hashicorp, kv, monkeypatch
):
    def refuse(path, secret, cas=None):
        raise hvac.exceptions.InvalidRequest(errors=["invalid data"])

    monkeypatch.setattr(kv, "create_or_update_secret", refuse)
    with pytest.raises(hvac.exceptions.InvalidRequest):
        hashicorp.get_vault("alice").storeSecret("new/secret", "v", create_only=True)


@pytest.fixture(params=["hashicorp", "file"])
def both_vaults(request):
    """The routes with HashiCorp Vault, then with the file vault; each with
    ``alice``'s ``conn/pass`` stored. ``stored(path)`` reads her secret."""
    if request.param == "file":
        routes = request.getfixturevalue("fs_routes")
        routes.stored = routes.fs.get_vault("alice").resolveSecret
    else:
        routes = request.getfixturevalue("routes")
        routes.stored = lambda path: routes.kv.data.get(f"alice/{path}")
    return routes


def test_store_route_create_only_stores_a_free_path(both_vaults):
    response = store(both_vaults, "new/secret", "v", create_only=True)
    assert response.status_code == 200
    assert response.json() == {"result": True}
    assert both_vaults.stored("new/secret") == "v"


def test_store_route_create_only_keeps_a_stored_secret_with_409(both_vaults):
    response = store(both_vaults, "conn/pass", "other", create_only=True)
    assert response.status_code == 409
    assert response.json() == EXISTS
    assert both_vaults.stored("conn/pass") == "alice-conn"


@pytest.mark.parametrize("body", [{}, {"create_only": False}])
def test_store_route_without_create_only_still_replaces(both_vaults, body):
    response = store(both_vaults, "conn/pass", "replaced", **body)
    assert response.status_code == 200
    assert both_vaults.stored("conn/pass") == "replaced"


def test_store_route_concurrent_create_only_gives_one_200_and_one_409(both_vaults):
    barrier = threading.Barrier(2)
    statuses = []

    def create(value):
        barrier.wait(timeout=5)
        response = store(both_vaults, "race/secret", value, create_only=True)
        statuses.append((response.status_code, value))

    threads = [threading.Thread(target=create, args=(v,)) for v in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert sorted(status for status, _ in statuses) == [200, 409]
    stored = next(value for status, value in statuses if status == 200)
    assert both_vaults.stored("race/secret") == stored


def test_store_route_create_only_keeps_the_other_answers(routes, monkeypatch):
    assert store(routes, "../bob/conn/pass", "v", create_only=True).status_code == (400)
    assert routes.kv.calls == []

    def unreachable(path, secret, cas=None):
        raise requests.ConnectionError("vault.internal:8200")

    monkeypatch.setattr(routes.kv, "create_or_update_secret", unreachable)
    response = store(routes, "new/secret", "v", create_only=True)
    assert response.status_code == 503
    assert "vault.internal" not in response.text


def test_file_vault_store_route_create_only_write_error_is_500(
    fs_routes, monkeypatch, tmp_path
):
    def refuse(path, content):
        raise OSError(28, "No space left on device", path)

    monkeypatch.setattr(vault_module, "write_private_file", refuse)
    response = store(fs_routes, "new/secret", "v", create_only=True)
    assert response.status_code == 500
    assert response.json() == {"detail": "Vault storage error"}
    assert fs_routes.fs.get_vault("alice").resolveSecret("new/secret") is None


def test_store_route_409_logs_neither_the_path_nor_the_username(both_vaults, caplog):
    with caplog.at_level(logging.DEBUG, logger="sindit"):
        response = store(both_vaults, "conn/pass", "other-value", create_only=True)
    assert response.status_code == 409
    messages = [r.getMessage() for r in caplog.records if r.name.startswith("sindit")]
    for text in ("conn/pass", "other-value", "alice"):
        assert all(text not in m for m in messages)


def test_store_route_documents_create_only_and_the_409(routes):
    spec = routes.client.get("/openapi.json").json()
    store_spec = spec["paths"]["/vault/secret"]["post"]
    example = store_spec["responses"]["409"]["content"]["application/json"]
    assert example["example"] == EXISTS
    fields = spec["components"]["schemas"]["StoreSecretRequest"]["properties"]
    assert fields["create_only"]["default"] is False


# ------------------------------------------------- opt-in: a dev Vault server

DEV_VAULT_URL = os.environ.get("SINDIT_TEST_VAULT_URL")
DEV_VAULT_TOKEN = os.environ.get("SINDIT_TEST_VAULT_TOKEN")


@pytest.mark.gitlab_exempt
@pytest.mark.skipif(
    not (DEV_VAULT_URL and DEV_VAULT_TOKEN),
    reason="set SINDIT_TEST_VAULT_URL and SINDIT_TEST_VAULT_TOKEN (a dev Vault)",
)
def test_listing_against_a_dev_vault():
    """Against a throwaway dev Vault (``vault server -dev``, KV v2 at
    ``secret/``), with a token that may list, read, write and delete
    ``secret/metadata/*`` and ``secret/data/*``. Uses random usernames and
    deletes what it stored."""
    service = HashiCorpVaultService(DEV_VAULT_URL, DEV_VAULT_TOKEN)
    owner = f"b16-{secrets.token_hex(4)}"
    neighbour, empty = f"{owner}x", f"{owner}-empty"
    stored = {
        owner: ["conn/pass", "conn/deep/token", "key"],
        neighbour: ["key"],
    }
    try:
        for user, paths in stored.items():
            for path in paths:
                service.get_vault(user).storeSecret(path, secrets.token_hex(8))
        assert service.get_vault(owner).listSecretPaths() == sorted(stored[owner])
        assert service.get_vault(neighbour).listSecretPaths() == ["key"]
        assert service.get_vault(empty).listSecretPaths() == []
        with pytest.raises(ValueError):
            service.get_vault(owner).resolveSecret(f"../{neighbour}/key")
        assert service.get_vault(owner).resolveSecret("no/such") is None
        with pytest.raises(vault_module.SecretExists):
            service.get_vault(owner).storeSecret("key", "other", create_only=True)
    finally:
        for user, paths in stored.items():
            for path in paths:
                service.get_vault(user).deleteSecret(path)
