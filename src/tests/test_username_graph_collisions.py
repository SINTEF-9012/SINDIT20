"""Usernames that map to the same workspace graph name are refused (BE-13,
decision 5).

A workspace graph URI holds the username with every character other than a
letter, a digit or ``-`` replaced by ``-``, while the workspace registry is
keyed by the username itself. Before this fix, "a.b" and "a_b" both got the
graph ``<KG_NS>a-b/DefaultWorkspace`` and read and wrote each other's data.
Now the account that gets a workspace first owns the name and every other
account that maps to it is refused (403 on the API), with no migration:
existing graphs keep their names.

Service tests use a temporary registry file. Route tests import the API
against a stand-in ``sindit.initialize_kg_connectors`` running its SPARQL on an
in-memory rdflib dataset, as test_dataspace_endpoints.py does; Keycloak is
replaced by a fake ``userinfo``.
"""

import importlib
import json
import secrets
import sys
import threading
import types
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from passlib.context import CryptContext
from rdflib import Dataset

import sindit.knowledge_graph.kg_connector as kg_connector_module
from sindit.authentication import in_memory
from sindit.authentication import workspace_service as workspace_module
from sindit.authentication.in_memory import InMemoryAuthService
from sindit.authentication.keycloak import KeycloakAuthService
from sindit.authentication.models import User
from sindit.authentication.workspace_service import (
    UsernameCollisionError,
    WorkspaceService,
    account_ref,
    graph_name,
)
from sindit.common.vault.vault import FsVault
from sindit.knowledge_graph.graph_model import KG_NS, AbstractAsset
from sindit.knowledge_graph.kg_connector import SINDITKGConnector

FIRST, SECOND, UNIQUE = "a.b", "a_b", "carol"
ALIAS = "zed"  # a unique username whose stored workspace is FIRST's graph
PASSWORD = "only-for-this-test"
NODE = "http://example.org/test#first-users-asset"


@pytest.fixture
def registry_path(tmp_path, monkeypatch):
    path = tmp_path / "workspace.json"
    monkeypatch.setenv("WORKSPACE_PATH", str(path))
    return path


def test_graph_name_is_not_injective():
    """The premise: distinct usernames share a graph name."""
    assert graph_name(FIRST) == graph_name(SECOND) == graph_name("a b") == "a-b"
    assert graph_name(UNIQUE) == UNIQUE


# --------------------------------------------------------------- service


def test_second_colliding_username_is_refused(registry_path):
    service = WorkspaceService()
    first = service.get_current_workspace(User(username=FIRST))
    assert first.uri == f"{KG_NS}a-b/DefaultWorkspace"

    second = User(username=SECOND)
    with pytest.raises(UsernameCollisionError):
        service.get_current_workspace(second)
    with pytest.raises(UsernameCollisionError):
        service.create_workspace(second, "Plant")
    with pytest.raises(UsernameCollisionError):
        service.list_workspaces(second)

    stored = json.loads(registry_path.read_text())
    assert list(stored) == [FIRST]
    # The first account keeps working, also after a restart.
    assert service.create_workspace(User(username=FIRST), "Plant").uri == (
        f"{KG_NS}a-b/Plant"
    )
    with pytest.raises(UsernameCollisionError):
        WorkspaceService().get_current_workspace(second)
    assert WorkspaceService().get_current_workspace(User(username=FIRST)).name == (
        "Plant"
    )


def test_unique_username_still_works(registry_path):
    service = WorkspaceService()
    service.get_current_workspace(User(username=FIRST))
    carol = service.get_current_workspace(User(username=UNIQUE))
    assert carol.uri == f"{KG_NS}carol/DefaultWorkspace"
    # A username that is its own graph name and comes second is refused too.
    with pytest.raises(UsernameCollisionError):
        service.get_current_workspace(User(username="a-b"))


def test_refusal_names_no_account(registry_path, caplog):
    service = WorkspaceService()
    service.get_current_workspace(User(username=FIRST))
    with caplog.at_level("WARNING", logger=workspace_module.logger.name):
        for _ in range(3):
            with pytest.raises(UsernameCollisionError) as error:
                service.get_current_workspace(User(username=SECOND))
    for text in (str(error.value), caplog.text):
        assert FIRST not in text and SECOND not in text and "a-b" not in text
    refusals = [r for r in caplog.records if account_ref(SECOND) in r.getMessage()]
    assert len(refusals) == 1  # logged once, not on every request


def _write_registry(path, entries):
    """A registry as an older version wrote it: ``{username: graph name}``,
    each with one default workspace."""
    path.write_text(
        json.dumps(
            {
                username: {
                    "DefaultWorkspace": {
                        "name": "DefaultWorkspace",
                        "uri": f"{KG_NS}{name}/DefaultWorkspace",
                        "is_default": True,
                    }
                }
                for username, name in entries
            }
        )
    )


def test_stored_collision_keeps_the_earlier_account(registry_path, caplog):
    """A registry written before the fix, where both accounts already share
    the graph: the earlier one (file order is creation order) keeps it."""
    _write_registry(registry_path, [(FIRST, "a-b"), (SECOND, "a-b")])
    before = registry_path.read_text()
    with caplog.at_level("WARNING", logger=workspace_module.logger.name):
        service = WorkspaceService()
    assert account_ref(SECOND) in caplog.text
    assert SECOND not in caplog.text and FIRST not in caplog.text

    assert service.get_current_workspace(User(username=FIRST)).uri == (
        f"{KG_NS}a-b/DefaultWorkspace"
    )
    with pytest.raises(UsernameCollisionError):
        service.get_current_workspace(User(username=SECOND))
    assert registry_path.read_text() == before  # nothing migrated


def test_stored_graph_uri_is_owned_by_its_account(registry_path):
    """An account owns the user part of every workspace URI it has stored,
    also one that is not its own graph name."""
    _write_registry(registry_path, [("x", "y")])
    service = WorkspaceService()
    with pytest.raises(UsernameCollisionError):
        service.get_current_workspace(User(username="y"))


def test_later_account_with_a_stored_uri_of_the_owner_is_refused(registry_path):
    """The owner comes first; a later account whose own graph name is free
    but whose stored workspace selects the owner's graph is refused."""
    _write_registry(registry_path, [("x", "x"), ("z", "x")])
    service = WorkspaceService()
    assert service.get_current_workspace(User(username="x")).uri == (
        f"{KG_NS}x/DefaultWorkspace"
    )
    for call in (
        service.get_current_workspace,
        service.list_workspaces,
        lambda user: service.create_workspace(user, "Plant"),
    ):
        with pytest.raises(UsernameCollisionError):
            call(User(username="z"))


@pytest.mark.parametrize(
    "stored",
    ["plant/DefaultWorkspace", f"  {KG_NS}plant/DefaultWorkspace"],
    ids=["relative", "leading-space"],
)
def test_stored_uri_claims_the_graph_the_api_selects(registry_path, stored):
    """A relative URI is read relative to KG_NS and an absolute one is
    stripped (SINDITKGConnector.for_graph, the API's .strip()), so both
    select <KG_NS>plant/...: an account named "plant" is refused."""
    registry_path.write_text(
        json.dumps({"x": {"W": {"name": "W", "uri": stored, "is_default": True}}})
    )
    service = WorkspaceService()
    service.get_current_workspace(User(username="x"))
    with pytest.raises(UsernameCollisionError):
        service.get_current_workspace(User(username="plant"))


def test_concurrent_first_uses_do_not_both_succeed(registry_path):
    """The first account pauses inside its registry write until the second
    one waits for the lock; the second is then refused."""
    service = WorkspaceService()
    writing, second_waits = threading.Event(), threading.Event()
    real_write = workspace_module.write_private_file
    real_lock = service._lock
    results = {}

    class WatchedLock:
        def __enter__(self):
            if threading.current_thread() is second_thread:
                second_waits.set()
            return real_lock.__enter__()

        def __exit__(self, *exc):
            return real_lock.__exit__(*exc)

    def pausing_write(path, data):
        if threading.current_thread() is first_thread:
            writing.set()
            second_waits.wait(5)
            threading.Event().wait(0.05)  # let the second block on the lock
        real_write(path, data)

    def use(name):
        try:
            results[name] = service.get_current_workspace(User(username=name))
        except UsernameCollisionError as e:
            results[name] = e

    def second():
        writing.wait(5)
        use(SECOND)

    first_thread = threading.Thread(target=use, args=(FIRST,))
    second_thread = threading.Thread(target=second)
    service._lock = WatchedLock()
    workspace_module.write_private_file = pausing_write
    try:
        first_thread.start()
        second_thread.start()
        first_thread.join(10)
        second_thread.join(10)
    finally:
        workspace_module.write_private_file = real_write
    assert writing.is_set() and second_waits.is_set()  # they did overlap
    assert results[FIRST].uri == f"{KG_NS}a-b/DefaultWorkspace"
    assert isinstance(results[SECOND], UsernameCollisionError)
    assert list(json.loads(registry_path.read_text())) == [FIRST]


def test_in_memory_accounts_that_collide_are_reported(tmp_path, monkeypatch, caplog):
    hashed = CryptContext(schemes=["bcrypt"], deprecated="auto").hash(PASSWORD)
    accounts = {
        name: {"username": name, "hashed_password": hashed}
        for name in (FIRST, UNIQUE, SECOND)
    }
    user_file = tmp_path / "user.json"
    user_file.write_text(json.dumps(accounts))
    monkeypatch.setenv("USER_PATH", str(user_file))
    monkeypatch.setenv("SECRET_KEY", secrets.token_hex(32))

    with caplog.at_level("WARNING", logger=in_memory.logger.name):
        InMemoryAuthService(vault=FsVault(str(tmp_path / "vault")))
    assert "Accounts number 1, 3" in caplog.text
    for name in (FIRST, SECOND, "a-b"):
        assert name not in caplog.text


def test_in_memory_entry_under_another_key_cannot_log_in(tmp_path, monkeypatch, caplog):
    """An entry whose username differs from its key would get a token for
    that other account: it cannot log in and is reported by position."""
    context = CryptContext(schemes=["bcrypt"], deprecated="auto")
    other_password = "another-test-password"
    accounts = {
        UNIQUE: {"username": UNIQUE, "hashed_password": context.hash(PASSWORD)},
        "eve": {"username": UNIQUE, "hashed_password": context.hash(other_password)},
        "frank": {"hashed_password": context.hash(other_password)},
    }
    user_file = tmp_path / "user.json"
    user_file.write_text(json.dumps(accounts))
    monkeypatch.setenv("USER_PATH", str(user_file))
    monkeypatch.setenv("SECRET_KEY", secrets.token_hex(32))

    with caplog.at_level("WARNING", logger=in_memory.logger.name):
        service = InMemoryAuthService(vault=FsVault(str(tmp_path / "vault")))
    assert "Account number 2 " in caplog.text and "Account number 3 " in caplog.text
    assert "Account number 1 " not in caplog.text
    for name in ("eve", "frank"):
        with pytest.raises(HTTPException) as error:
            service.create_access_token(name, other_password)
        assert error.value.status_code == 401
    token = service.create_access_token(UNIQUE, PASSWORD).access_token
    assert service.verify_token(token).username == UNIQUE


# ---------------------------------------------------------------- routes

# Modules imported fresh here, and restored afterwards.
_FRESH = (
    "sindit.api.api",
    "sindit.api.authentication_endpoints",
    "sindit.api.kg_endpoints",
    "sindit.api.workspace_endpoints",
    "sindit.connectors.setup_connectors",
    "sindit.dataspace.setup_dataspace",
    "sindit.initialize_authentication",
    "sindit.initialize_kg_connectors",
    "sindit.initialize_vault",
)


class InMemoryKGService:
    """Stands in for GraphDB: runs the connector's SPARQL on an rdflib
    dataset (named graphs kept apart) and counts the queries."""

    def __init__(self):
        self.dataset = Dataset(default_union=True)
        self.calls = 0

    def graph_query(self, query, accept):
        self.calls += 1
        result = self.dataset.query(query)
        if result.type == "CONSTRUCT":
            return result.graph.serialize(format="turtle")
        return result.serialize(format="csv").decode()

    def graph_update(self, update):
        self.calls += 1
        self.dataset.update(update)
        return types.SimpleNamespace(ok=True, content="")


@pytest.fixture(scope="module")
def api(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("username_graph_collisions")
    hashed = CryptContext(schemes=["bcrypt"], deprecated="auto").hash(PASSWORD)
    (tmp / "user.json").write_text(
        json.dumps(
            {
                u: {"username": u, "hashed_password": hashed}
                for u in (FIRST, SECOND, UNIQUE, ALIAS)
            }
        )
    )

    kg_service = InMemoryKGService()
    stand_in = types.ModuleType("sindit.initialize_kg_connectors")
    stand_in.sindit_kg_connector = SINDITKGConnector(kg_service)
    saved = {name: sys.modules.pop(name) for name in _FRESH if name in sys.modules}
    missing = object()
    saved_attrs = {}
    for name in _FRESH:
        parent, child = name.rsplit(".", 1)
        package = importlib.import_module(parent)
        saved_attrs[name] = getattr(package, child, missing)

    with pytest.MonkeyPatch.context() as mp:
        # Query files are read relative to the package directory.
        mp.chdir(Path(kg_connector_module.__file__).parents[1])
        mp.setenv("USE_KEYCLOAK", "False")
        mp.setenv("USE_HASHICORP_VAULT", "False")
        mp.setenv("SECRET_KEY", secrets.token_hex(32))
        mp.setenv("USER_PATH", str(tmp / "user.json"))
        mp.setenv("WORKSPACE_PATH", str(tmp / "workspace.json"))
        mp.setenv("FSVAULT_PATH", str(tmp / "vault.properties"))
        sys.modules["sindit.initialize_kg_connectors"] = stand_in
        try:
            from sindit.api.api import app
            import sindit.api.authentication_endpoints as auth_endpoints
            import sindit.api.kg_endpoints  # noqa: F401 - GET /kg/node
            import sindit.api.workspace_endpoints  # noqa: F401 - /ws routes
            from sindit.initialize_authentication import workspaceService

            client = TestClient(app)
            tokens = {}
            for user in (FIRST, SECOND, UNIQUE, ALIAS):
                response = client.post(
                    "/token", data={"username": user, "password": PASSWORD}
                )
                assert response.status_code == 200
                tokens[user] = response.json()["access_token"]

            yield types.SimpleNamespace(
                client=client,
                kg=stand_in.sindit_kg_connector,
                kg_service=kg_service,
                auth_endpoints=auth_endpoints,
                workspaces=workspaceService,
                tokens=tokens,
                registry=tmp / "workspace.json",
            )
        finally:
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


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(scope="module")
def first_users_node(api):
    """The first account's workspace, with one asset in it."""
    response = api.client.get("/ws/get", headers=_auth(api.tokens[FIRST]))
    assert response.status_code == 200
    graph = response.json()["uri"]
    assert graph == f"{KG_NS}a-b/DefaultWorkspace"
    api.kg.for_graph(graph).save_node(AbstractAsset(uri=NODE, label="first"))
    return graph


def test_route_second_account_cannot_read_first_accounts_graph(api, first_users_node):
    calls = api.kg_service.calls
    headers = _auth(api.tokens[SECOND])
    response = api.client.get("/kg/node", params={"node_uri": NODE}, headers=headers)
    assert response.status_code == 403
    assert "different username" in response.json()["detail"]
    for method, path, params in (
        ("get", "/ws/get", {}),
        ("get", "/ws/list", {}),
        ("post", "/ws/switch", {"workspace_name": "Plant"}),
        ("get", "/users/me/", {}),
    ):
        response = api.client.request(method, path, params=params, headers=headers)
        assert response.status_code == 403, path
    assert api.kg_service.calls == calls  # no query reached the graph store
    assert SECOND not in json.loads(api.registry.read_text())


def test_route_first_and_unique_accounts_keep_working(api, first_users_node):
    response = api.client.get(
        "/kg/node", params={"node_uri": NODE}, headers=_auth(api.tokens[FIRST])
    )
    assert response.status_code == 200
    assert response.json()["label"] == "first"

    response = api.client.get("/ws/get", headers=_auth(api.tokens[UNIQUE]))
    assert response.status_code == 200
    assert response.json()["uri"] == f"{KG_NS}carol/DefaultWorkspace"
    response = api.client.get(
        "/kg/node", params={"node_uri": NODE}, headers=_auth(api.tokens[UNIQUE])
    )
    assert response.status_code == 404  # not in carol's graph


def test_route_alias_with_a_stored_uri_of_the_owner_is_refused(
    api, first_users_node, monkeypatch
):
    """A later account whose stored default workspace is the first account's
    graph (a registry written before the fix) gets 403, and no query reaches
    the graph store."""
    registry = dict(api.workspaces.workspaces)
    registry[ALIAS] = {
        "Shared": {"name": "Shared", "uri": first_users_node, "is_default": True}
    }
    monkeypatch.setattr(api.workspaces, "workspaces", registry)
    calls = api.kg_service.calls
    response = api.client.get(
        "/kg/node", params={"node_uri": NODE}, headers=_auth(api.tokens[ALIAS])
    )
    assert response.status_code == 403
    assert api.kg_service.calls == calls


class FakeKeycloak:
    """``userinfo`` of a Keycloak whose tokens are the usernames."""

    def userinfo(self, token):
        return {"preferred_username": token}


def test_route_keycloak_user_on_first_login(api, first_users_node, monkeypatch):
    """Keycloak cannot be told to refuse a username: SINDIT refuses it on the
    user's first request, and a unique Keycloak user gets a workspace."""
    keycloak = object.__new__(KeycloakAuthService)
    keycloak.keycloak_openid = FakeKeycloak()
    monkeypatch.setattr(api.auth_endpoints, "authService", keycloak)

    response = api.client.get(
        "/kg/node", params={"node_uri": NODE}, headers=_auth("a+b")
    )
    assert response.status_code == 403
    response = api.client.get("/ws/get", headers=_auth("dave"))
    assert response.status_code == 200
    assert response.json()["uri"] == f"{KG_NS}dave/DefaultWorkspace"
    stored = json.loads(api.registry.read_text())
    assert "dave" in stored and "a+b" not in stored


def test_stored_workspaces_leave_out_refused_accounts(registry_path):
    """The backend starts the dataspaces of these workspaces at startup
    (BE-21); a refused account's workspaces are not among them."""
    _write_registry(registry_path, [(FIRST, "a-b"), (SECOND, "a-b"), ("c", "c")])
    assert WorkspaceService().stored_workspaces() == [
        (FIRST, f"{KG_NS}a-b/DefaultWorkspace"),
        ("c", f"{KG_NS}c/DefaultWorkspace"),
    ]
