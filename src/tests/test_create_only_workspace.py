"""Create-only ``POST /ws/switch`` (B8.2, frontend F4.1).

``POST /ws/switch?workspace_name=...`` creates the workspace if the account
has none of that name and switches to it, or switches to the existing one. The
frontend's "Create Workspace" checks the name against ``GET /ws/list`` first,
but another tab of the same account could create it in between, and the user
was then switched into that one instead of a new, empty workspace. With
``create_only=true`` a name the account already uses (as ``create_workspace``
matches names: :func:`workspace_key`) answers 409 with a fixed ``detail``,
creates nothing and does not switch; the check and the creation run under the
registry lock. Without it, nothing changes.

Service tests use a temporary registry file. Route tests import the API with a
stand-in ``sindit.initialize_kg_connectors`` and the caller given by a
dependency override; the dataspace loading after a switch is replaced by a
recorder.
"""

import importlib
import json
import logging
import secrets
import sys
import threading
import types
from unittest import mock

import pytest
from fastapi.testclient import TestClient

from sindit.authentication import workspace_service as workspace_module
from sindit.authentication.models import User
from sindit.authentication.workspace_service import (
    WorkspaceExists,
    WorkspaceService,
)
from sindit.knowledge_graph.graph_model import KG_NS

WORKSPACE_EXISTS = "A workspace with this name already exists"


@pytest.fixture
def registry_path(tmp_path, monkeypatch):
    path = tmp_path / "workspace.json"
    monkeypatch.setenv("WORKSPACE_PATH", str(path))
    return path


def _current(service, username):
    return service.get_current_workspace(User(username=username)).name


def test_service_create_only_creates_a_new_name(registry_path):
    service = WorkspaceService()
    workspace = service.create_workspace(User(username="alice"), "Plant", True)
    assert workspace.uri == f"{KG_NS}alice/Plant"
    assert workspace.is_default
    assert _current(service, "alice") == "Plant"


@pytest.mark.parametrize("name", ["Plant", "Pl.ant", f"{KG_NS}alice/Pl_ant"])
def test_service_create_only_refuses_a_name_in_use(registry_path, name):
    """Names are matched as ``create_workspace`` matches them: ``Pl.ant`` and
    a URI ending in ``Pl_ant`` both name the stored ``Pl-ant``."""
    service = WorkspaceService()
    alice = User(username="alice")
    service.create_workspace(alice, "Pl-ant" if name != "Plant" else "Plant")
    service.create_workspace(alice, "Home")
    stored = registry_path.read_bytes()
    with pytest.raises(WorkspaceExists):
        service.create_workspace(alice, name, create_only=True)
    assert registry_path.read_bytes() == stored  # nothing created or switched
    assert _current(service, "alice") == "Home"


def test_service_create_only_is_per_account(registry_path):
    service = WorkspaceService()
    service.create_workspace(User(username="alice"), "Plant")
    workspace = service.create_workspace(User(username="bob"), "Plant", True)
    assert workspace.uri == f"{KG_NS}bob/Plant"


def test_service_without_create_only_switches_as_before(registry_path):
    service = WorkspaceService()
    alice = User(username="alice")
    service.create_workspace(alice, "Plant")
    service.create_workspace(alice, "Home")
    workspace = service.create_workspace(alice, "Plant")
    assert workspace.uri == f"{KG_NS}alice/Plant"
    assert _current(service, "alice") == "Plant"


class WatchedLock:
    """Wraps the registry lock: tells when a thread other than *owner* asks
    for it."""

    def __init__(self, lock, asked):
        self.lock, self.asked, self.owner = lock, asked, None

    def __enter__(self):
        if self.owner is not None and threading.current_thread() is not self.owner:
            self.asked.set()
        return self.lock.__enter__()

    def __exit__(self, *exc):
        return self.lock.__exit__(*exc)


def test_service_concurrent_create_only_creates_once(registry_path):
    """The first creation holds its registry write until the second has asked
    for the registry lock: with the check under the lock the second then finds
    the name taken; a check outside it finds the name free (the first has not
    saved yet), and both would create."""
    service = WorkspaceService()
    real_write = workspace_module.write_private_file
    writing, asked = threading.Event(), threading.Event()
    overlapped = []
    service._lock = WatchedLock(service._lock, asked)
    outcomes = {}

    def held_write(path, data):
        if threading.current_thread() is service._lock.owner:
            writing.set()
            overlapped.append(asked.wait(5))
        real_write(path, data)

    def create(name):
        try:
            service.create_workspace(User(username="alice"), "Plant", True)
            outcomes[name] = "created"
        except WorkspaceExists:
            outcomes[name] = "exists"

    first = threading.Thread(target=create, args=("first",))
    second = threading.Thread(target=create, args=("second",))
    service._lock.owner = first
    workspace_module.write_private_file = held_write
    try:
        first.start()
        assert writing.wait(5)
        second.start()
        first.join(10)
        second.join(10)
    finally:
        workspace_module.write_private_file = real_write
    assert overlapped == [True]  # the other asked while the write was held
    assert outcomes == {"first": "created", "second": "exists"}
    assert list(json.loads(registry_path.read_text())["alice"]) == ["Plant"]


_FRESH = (
    "sindit.api.api",
    "sindit.api.authentication_endpoints",
    "sindit.api.workspace_endpoints",
    "sindit.dataspace.setup_dataspace",
    "sindit.initialize_authentication",
    "sindit.initialize_kg_connectors",
    "sindit.initialize_vault",
)


@pytest.fixture(scope="module")
def api(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("create_only_workspace")
    (tmp / "user.json").write_text("{}")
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
        mp.setenv("USE_HASHICORP_VAULT", "False")
        mp.setenv("SECRET_KEY", secrets.token_hex(32))
        mp.setenv("USER_PATH", str(tmp / "user.json"))
        mp.setenv("WORKSPACE_PATH", str(tmp / "workspace.json"))
        mp.setenv("FSVAULT_PATH", str(tmp / "vault.properties"))
        sys.modules["sindit.initialize_kg_connectors"] = stand_in
        try:
            from sindit.api.api import app
            from sindit.api.authentication_endpoints import get_current_user
            import sindit.api.workspace_endpoints as workspace_endpoints
            from sindit.initialize_authentication import workspaceService

            loads = []
            mp.setattr(
                workspace_endpoints,
                "load_dataspaces_for_current_graph",
                lambda **kwargs: loads.append(kwargs),
            )
            user = {"name": "alice"}
            # The token check only: the workspace dependencies run as deployed.
            app.dependency_overrides[get_current_user] = lambda: User(
                username=user["name"]
            )
            yield types.SimpleNamespace(
                client=TestClient(app),
                user=user,
                loads=loads,
                workspaces=workspaceService,
                registry=tmp / "workspace.json",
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


_user_count = iter(range(1000))


@pytest.fixture
def routes(api):
    """A new account for each test, whose current workspace is ``Home``."""
    api.user["name"] = f"user{next(_user_count)}"
    api.workspaces.create_workspace(User(username=api.user["name"]), "Home")
    api.loads.clear()
    return api


def switch(routes, name, **params):
    return routes.client.post("/ws/switch", params={"workspace_name": name, **params})


def _stored(routes):
    return json.loads(routes.registry.read_text())[routes.user["name"]]


def test_route_create_only_creates_and_switches(routes):
    response = switch(routes, "Plant", create_only="true")
    assert response.status_code == 200
    assert response.json()["uri"] == f"{KG_NS}{routes.user['name']}/Plant"
    assert _current(routes.workspaces, routes.user["name"]) == "Plant"
    assert len(routes.loads) == 1  # the new workspace's dataspaces are loaded


@pytest.mark.parametrize("name", ["Plant", "Pl@nt"])
def test_route_create_only_with_a_name_in_use_is_409(routes, name):
    """``Pl@nt`` names the stored ``Pl-nt`` (``create_workspace``'s rule)."""
    routes.workspaces.create_workspace(
        User(username=routes.user["name"]), "Plant" if name == "Plant" else "Pl-nt"
    )
    switch(routes, "Home")
    stored = routes.registry.read_bytes()
    routes.loads.clear()
    response = switch(routes, name, create_only="true")
    assert response.status_code == 409
    assert response.json() == {"detail": WORKSPACE_EXISTS}
    assert routes.registry.read_bytes() == stored  # nothing created
    assert _current(routes.workspaces, routes.user["name"]) == "Home"  # no switch
    assert routes.loads == []


@pytest.fixture
def new_account(api):
    """A new account without workspaces."""
    api.user["name"] = f"user{next(_user_count)}"
    api.loads.clear()
    return api


def _registry(routes):
    return json.loads(routes.registry.read_text()).get(routes.user["name"])


def test_route_create_only_on_a_new_account_creates_only_that_one(new_account):
    """The login dependency of /ws/switch creates no DefaultWorkspace, so a
    create-only request creates the workspace it names and no other."""
    response = switch(new_account, "DefaultWorkspace", create_only="true")
    assert response.status_code == 200
    assert list(_registry(new_account)) == ["DefaultWorkspace"]
    stored = new_account.registry.read_bytes()
    response = switch(new_account, "DefaultWorkspace", create_only="true")
    assert response.status_code == 409
    assert new_account.registry.read_bytes() == stored


def test_route_create_only_plant_on_a_new_account(new_account):
    assert switch(new_account, "Plant", create_only="true").status_code == 200
    assert list(_registry(new_account)) == ["Plant"]


def test_route_without_create_only_on_a_new_account_as_before(new_account):
    """As before B8.2: the account gets DefaultWorkspace too."""
    assert switch(new_account, "Plant").status_code == 200
    assert list(_registry(new_account)) == ["DefaultWorkspace", "Plant"]
    assert _current(new_account.workspaces, new_account.user["name"]) == "Plant"


@pytest.mark.parametrize("create_only", ["true", "false"])
def test_route_unknown_x_workspace_is_403_and_creates_nothing(new_account, create_only):
    response = new_account.client.post(
        "/ws/switch",
        params={"workspace_name": "Plant", "create_only": create_only},
        headers={"X-Workspace": "Elsewhere"},
    )
    assert response.status_code == 403
    assert _registry(new_account) is None
    assert new_account.loads == []


@pytest.mark.parametrize("create_only", ["true", "false"])
def test_route_refused_account_is_403_and_creates_nothing(new_account, create_only):
    owner = new_account.user["name"] + ".x"  # maps to the same graph name
    new_account.workspaces.create_workspace(User(username=owner), "Home")
    new_account.user["name"] += "_x"
    response = switch(new_account, "Plant", create_only=create_only)
    assert response.status_code == 403
    assert _registry(new_account) is None
    assert new_account.loads == []


@pytest.mark.parametrize("create_only", ["true", "false"])
def test_route_account_refused_after_the_login_check_is_403(
    new_account, monkeypatch, create_only
):
    """Concurrent first requests of two accounts with one graph name: the
    other account's first workspace is stored after this request's login
    check passed, so the registry refuses it when it creates; 403, not 500."""
    owner = new_account.user["name"] + ".x"  # maps to the same graph name
    new_account.user["name"] += "_x"
    check = new_account.workspaces.check_account

    def check_then_other_account_first(user):
        check(user)
        new_account.workspaces.create_workspace(User(username=owner), "Home")

    monkeypatch.setattr(
        new_account.workspaces, "check_account", check_then_other_account_first
    )
    response = switch(new_account, "Plant", create_only=create_only)
    assert response.status_code == 403
    assert "different username" in response.json()["detail"]
    assert _registry(new_account) is None
    assert new_account.loads == []


@pytest.mark.parametrize("params", [{}, {"create_only": "false"}])
def test_route_without_create_only_switches_as_before(routes, params):
    switch(routes, "Plant")
    switch(routes, "Home")
    response = switch(routes, "Plant", **params)
    assert response.status_code == 200
    assert response.json()["uri"] == f"{KG_NS}{routes.user['name']}/Plant"
    assert _current(routes.workspaces, routes.user["name"]) == "Plant"
    assert list(_stored(routes)) == ["Home", "Plant"]


def test_route_concurrent_create_only_gives_one_200_and_one_409(routes, monkeypatch):
    """The first registry write is held until the other request has asked for
    the registry lock, so the two overlap."""
    real_write = workspace_module.write_private_file
    asked, overlapped = threading.Event(), []
    lock = WatchedLock(routes.workspaces._lock, asked)

    def held_write(path, data):
        if lock.owner is None:
            lock.owner = threading.current_thread()
            overlapped.append(asked.wait(5))
        real_write(path, data)

    monkeypatch.setattr(routes.workspaces, "_lock", lock)
    monkeypatch.setattr(workspace_module, "write_private_file", held_write)
    barrier = threading.Barrier(2)
    statuses = []

    def create():
        barrier.wait(timeout=5)
        statuses.append(switch(routes, "Plant", create_only="true").status_code)

    threads = [threading.Thread(target=create) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert overlapped == [True]  # the other asked while the write was held
    assert sorted(statuses) == [200, 409]
    assert list(_stored(routes)) == ["Home", "Plant"]
    assert _current(routes.workspaces, routes.user["name"]) == "Plant"


def test_route_409_logs_neither_the_name_nor_the_username(routes, caplog):
    switch(routes, "Secret-Plant")
    with caplog.at_level(logging.DEBUG):
        response = switch(routes, "Secret-Plant", create_only="true")
    assert response.status_code == 409
    # The backend's records (the test client logs the request URL itself).
    text = " ".join(
        r.getMessage() for r in caplog.records if not r.name.startswith("httpx")
    )
    assert "Secret-Plant" not in text
    assert routes.user["name"] not in text


def test_route_documents_create_only_and_the_409(routes):
    spec = routes.client.get("/openapi.json").json()["paths"]["/ws/switch"]["post"]
    parameter = next(p for p in spec["parameters"] if p["name"] == "create_only")
    assert parameter["schema"]["default"] is False
    assert not parameter.get("required", False)
    example = spec["responses"]["409"]["content"]["application/json"]["example"]
    assert example == {"detail": WORKSPACE_EXISTS}
