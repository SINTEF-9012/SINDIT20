"""Refresh tokens instead of a stored password (X-03, decisions 13, 32-35).

``/token`` also returns a refresh token; ``POST /token/refresh`` spends it for
a new pair, and ``POST /token/logout`` ends its sign-in. In-memory
authentication stores only hashes of its refresh tokens; Keycloak's are
passed through.
"""

import hashlib
import json
import logging
import os
import stat
import sys

import pytest
from fastapi import HTTPException
from keycloak.exceptions import (
    KeycloakAuthenticationError,
    KeycloakConnectionError,
    KeycloakPostError,
)
from passlib.context import CryptContext

import tests.test_workspace_isolation as isolation
from sindit.authentication import refresh_tokens as store_module
from sindit.authentication.in_memory import InMemoryAuthService
from sindit.authentication.keycloak import KeycloakAuthService
from sindit.authentication.refresh_tokens import REFRESH_TOKEN_IDLE, SIGN_IN_MAX
from sindit.common.vault.vault import FsVault
from sindit.util.private_file import NotDurableError

# The in-memory API of test_workspace_isolation.py (module-scoped there too).
api = isolation.api
fresh = isolation.fresh

USERNAME = "refresh-tester"


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def service(monkeypatch, tmp_path):
    password = "pw-" + tmp_path.name
    hashed = CryptContext(schemes=["bcrypt"]).hash(password)
    user_file = tmp_path / "user.json"
    user_file.write_text(
        json.dumps({USERNAME: {"username": USERNAME, "hashed_password": hashed}})
    )
    monkeypatch.setenv("USER_PATH", str(user_file))
    monkeypatch.setenv("WORKSPACE_PATH", str(tmp_path / "workspace.json"))
    monkeypatch.setenv("SECRET_KEY", "test-signing-key-" + tmp_path.name)
    clock = Clock()
    service = InMemoryAuthService(vault=FsVault(str(tmp_path / "vault")))
    service.refresh_tokens._clock = clock
    service.test_password = password
    service.clock = clock
    service.token_file = tmp_path / "refresh_tokens.json"
    return service


def _login(service):
    return service.create_access_token(USERNAME, service.test_password)


def _restart(service):
    restarted = InMemoryAuthService(vault=FsVault(str(service.token_file) + ".v"))
    restarted.refresh_tokens._clock = service.clock
    return restarted


def _status(call, *args):
    with pytest.raises(HTTPException) as raised:
        call(*args)
    return raised.value.status_code


# --- in-memory authentication ----------------------------------------------


def test_login_returns_a_refresh_token_and_lifetimes(service):
    token = _login(service)

    assert token.refresh_token
    assert token.expires_in == 30 * 60
    assert token.refresh_expires_in == REFRESH_TOKEN_IDLE


def test_a_refresh_gives_a_new_access_token_and_spends_the_old_one(service):
    first = _login(service)

    second = service.refresh_access_token(first.refresh_token)

    assert service.verify_token(second.access_token).username == USERNAME
    assert second.refresh_token != first.refresh_token
    assert _status(service.refresh_access_token, first.refresh_token) == 401


def test_reusing_a_spent_token_ends_the_whole_sign_in(service):
    first = _login(service)
    second = service.refresh_access_token(first.refresh_token)
    other_sign_in = _login(service)

    assert _status(service.refresh_access_token, first.refresh_token) == 401

    assert _status(service.refresh_access_token, second.refresh_token) == 401
    assert service.refresh_access_token(other_sign_in.refresh_token).access_token


@pytest.mark.parametrize("token", ["", "unknown-token", "x" * 500])
def test_an_unknown_refresh_token_is_401(service, token):
    _login(service)

    assert _status(service.refresh_access_token, token) == 401


def test_an_expired_refresh_token_is_401(service):
    token = _login(service)
    service.clock.now += REFRESH_TOKEN_IDLE + 1

    assert _status(service.refresh_access_token, token.refresh_token) == 401


def test_each_refresh_extends_the_idle_time_up_to_the_sign_in_maximum(service):
    token = _login(service)
    ends = service.clock.now + SIGN_IN_MAX
    while service.clock.now + REFRESH_TOKEN_IDLE < ends:
        service.clock.now += REFRESH_TOKEN_IDLE - 60
        token = service.refresh_access_token(token.refresh_token)
        assert token.refresh_expires_in <= ends - service.clock.now

    service.clock.now = ends

    assert _status(service.refresh_access_token, token.refresh_token) == 401


@pytest.mark.parametrize("change", ["disabled", "removed"])
def test_an_account_that_may_no_longer_sign_in_gets_no_refresh(service, change):
    token = _login(service)
    if change == "disabled":
        service.users_db[USERNAME]["disabled"] = True
    else:
        del service.users_db[USERNAME]

    assert _status(service.refresh_access_token, token.refresh_token) == 401

    # The sign-in has ended, also once the account is enabled again.
    service.users_db.setdefault(USERNAME, {})["disabled"] = False
    assert _status(service.refresh_access_token, token.refresh_token) == 401


def test_a_disabled_account_gets_no_refresh_token_at_login(service):
    service.users_db[USERNAME]["disabled"] = True

    assert _status(_login, service) == 401
    assert not service.token_file.exists()


def test_a_refresh_token_is_not_an_access_token(service):
    token = _login(service)

    assert _status(service.verify_token, token.refresh_token) == 401


def test_logout_ends_the_sign_in(service):
    first = _login(service)
    second = service.refresh_access_token(first.refresh_token)

    service.logout(first.refresh_token)

    assert _status(service.refresh_access_token, second.refresh_token) == 401
    service.logout("unknown-token")
    service.logout(second.refresh_token)


def test_only_hashes_are_stored_owner_only_and_kept_across_restarts(service):
    token = _login(service)

    content = service.token_file.read_text()
    assert token.refresh_token not in content
    assert hashlib.sha256(token.refresh_token.encode()).hexdigest() in content
    if os.name == "posix":
        assert stat.S_IMODE(service.token_file.stat().st_mode) == 0o600

    restarted = _restart(service)

    second = restarted.refresh_access_token(token.refresh_token)
    assert second.access_token
    assert _status(restarted.refresh_access_token, token.refresh_token) == 401


def test_expired_tokens_are_removed_from_the_file(service):
    old = _login(service)
    service.clock.now += REFRESH_TOKEN_IDLE + 1

    _login(service)

    stored = json.loads(service.token_file.read_text())
    assert hashlib.sha256(old.refresh_token.encode()).hexdigest() not in stored
    assert len(stored) == 1


def test_an_unwritable_file_keeps_login_and_the_token(service):
    token = _login(service)
    with pytest.MonkeyPatch.context() as mp:
        _unwritable(mp)

        login = _login(service)
        assert login.access_token and login.refresh_token is None
        assert _status(service.refresh_access_token, token.refresh_token) == 503

    assert service.refresh_access_token(token.refresh_token).access_token


def test_an_unreadable_file_starts_without_sign_ins(service, caplog):
    service.token_file.write_text("not json")

    restarted = _restart(service)

    assert _status(restarted.refresh_access_token, "anything") == 401


def _unwritable(monkeypatch):
    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(store_module, "write_private_file", fail)


def test_a_logout_that_cannot_be_written_is_503_until_it_is(service):
    token = _login(service)
    with pytest.MonkeyPatch.context() as mp:
        _unwritable(mp)

        assert _status(service.logout, token.refresh_token) == 503
        # It holds in this process at once; a retry, and any refresh, answer
        # 503 while the file still has the token.
        assert _status(service.refresh_access_token, token.refresh_token) == 503
        assert _status(service.logout, token.refresh_token) == 503

    service.logout(token.refresh_token)

    assert _status(_restart(service).refresh_access_token, token.refresh_token) == 401


def test_a_reuse_that_cannot_be_written_is_503_until_it_is(service):
    first = _login(service)
    second = service.refresh_access_token(first.refresh_token)
    with pytest.MonkeyPatch.context() as mp:
        _unwritable(mp)

        # Ended in this process at once, but not stored: 503, and a retry
        # tries the write again.
        assert _status(service.refresh_access_token, first.refresh_token) == 503
        assert _status(service.refresh_access_token, first.refresh_token) == 503
        assert _status(service.refresh_access_token, second.refresh_token) == 503

    assert _status(service.refresh_access_token, first.refresh_token) == 401
    assert _status(service.refresh_access_token, second.refresh_token) == 401
    assert _status(_restart(service).refresh_access_token, second.refresh_token) == 401


def test_a_reuse_during_another_sign_ins_pending_revocation_is_revoked(service):
    a = _login(service)
    b_first = _login(service)
    b_second = service.refresh_access_token(b_first.refresh_token)
    with pytest.MonkeyPatch.context() as mp:
        _unwritable(mp)
        assert _status(service.logout, a.refresh_token) == 503

        # B's spent token replayed while A's revocation is pending.
        assert _status(service.refresh_access_token, b_first.refresh_token) == 503

    # After recovery, B's successor is refused without retrying the replay.
    assert _status(service.refresh_access_token, b_second.refresh_token) == 401
    assert (
        _status(_restart(service).refresh_access_token, b_second.refresh_token) == 401
    )


def _not_flushed(mp):
    real = store_module.write_private_file

    def written_not_flushed(path, data):
        real(path, data)
        raise NotDurableError(5, "folder not flushed")

    mp.setattr(store_module, "write_private_file", written_not_flushed)


def test_a_logout_not_flushed_to_disk_is_503_until_it_is(service):
    token = _login(service)
    with pytest.MonkeyPatch.context() as mp:
        _not_flushed(mp)

        assert _status(service.logout, token.refresh_token) == 503
        assert _status(service.logout, token.refresh_token) == 503
        assert _status(service.refresh_access_token, token.refresh_token) == 503

    service.logout(token.refresh_token)

    assert _status(service.refresh_access_token, token.refresh_token) == 401


def test_a_reuse_not_flushed_to_disk_is_503_until_it_is(service):
    first = _login(service)
    second = service.refresh_access_token(first.refresh_token)
    with pytest.MonkeyPatch.context() as mp:
        _not_flushed(mp)

        assert _status(service.refresh_access_token, first.refresh_token) == 503
        assert _status(service.refresh_access_token, first.refresh_token) == 503

    assert _status(service.refresh_access_token, first.refresh_token) == 401
    assert _status(service.refresh_access_token, second.refresh_token) == 401


def test_a_refresh_not_flushed_to_disk_still_works(service):
    token = _login(service)
    with pytest.MonkeyPatch.context() as mp:
        _not_flushed(mp)

        assert service.refresh_access_token(token.refresh_token).refresh_token


def test_reuse_of_a_spent_token_past_its_own_expiry_ends_the_sign_in(service):
    first = _login(service)
    service.clock.now += REFRESH_TOKEN_IDLE - 60
    second = service.refresh_access_token(first.refresh_token)
    service.clock.now += 120
    # Kept in the file too, while the sign-in has a valid token.
    restarted = _restart(service)

    for auth in (service, restarted):
        assert _status(auth.refresh_access_token, first.refresh_token) == 401
        assert _status(auth.refresh_access_token, second.refresh_token) == 401


@pytest.mark.parametrize(
    "account",
    [
        {"username": USERNAME},
        {"username": USERNAME, "hashed_password": "not-a-bcrypt-hash"},
        {"username": "another-name"},
        "not an account",
    ],
)
def test_an_account_that_could_not_log_in_gets_no_refresh(service, account):
    token = _login(service)
    service.users_db[USERNAME] = account

    assert _status(service.refresh_access_token, token.refresh_token) == 401


def test_malformed_stored_entries_are_left_out(service):
    token = _login(service)
    stored = json.loads(service.token_file.read_text())
    for entry in stored.values():
        del entry["spent"]
    service.token_file.write_text(json.dumps(stored))

    assert _status(_restart(service).refresh_access_token, token.refresh_token) == 401


def test_logs_name_no_token_and_no_username(service, caplog):
    with caplog.at_level(logging.DEBUG, logger="sindit"):
        first = _login(service)
        second = service.refresh_access_token(first.refresh_token)
        _status(service.refresh_access_token, first.refresh_token)
        _status(service.refresh_access_token, "unknown-token")
        service.logout(second.refresh_token)

    messages = " ".join(r.getMessage() for r in caplog.records)
    assert first.refresh_token not in messages
    assert second.refresh_token not in messages
    assert USERNAME not in messages
    assert "spent refresh token" in messages


# --- routes ------------------------------------------------------------------


def _password_login(client):
    return client.post(
        "/token", data={"username": "alice", "password": isolation.PASSWORD}
    )


def test_routes_refresh_rotate_and_logout(fresh):
    login = _password_login(fresh.client)
    assert login.status_code == 200
    first = login.json()

    refreshed = fresh.client.post(
        "/token/refresh", json={"refresh_token": first["refresh_token"]}
    )

    assert refreshed.status_code == 200
    second = refreshed.json()
    me = fresh.client.get(
        "/users/me/", headers={"Authorization": f"Bearer {second['access_token']}"}
    )
    assert me.json()["username"] == "alice"
    reused = fresh.client.post(
        "/token/refresh", json={"refresh_token": first["refresh_token"]}
    )
    assert reused.status_code == 401

    other = _password_login(fresh.client).json()
    logout = fresh.client.post(
        "/token/logout", json={"refresh_token": other["refresh_token"]}
    )
    assert logout.status_code == 204
    assert (
        fresh.client.post(
            "/token/refresh", json={"refresh_token": other["refresh_token"]}
        ).status_code
        == 401
    )
    unknown = fresh.client.post("/token/logout", json={"refresh_token": "unknown"})
    assert unknown.status_code == 204


def test_the_refresh_token_is_read_from_the_body_only(fresh):
    token = _password_login(fresh.client).json()["refresh_token"]

    response = fresh.client.post(
        "/token/refresh", params={"refresh_token": token}, json={}
    )

    assert response.status_code == 422
    assert token not in response.text


@pytest.mark.parametrize(
    "body",
    [
        lambda t: {"token": t},
        lambda t: {"refresh_token": [t]},
        lambda t: [t],
        lambda t: t,
    ],
)
@pytest.mark.parametrize("path", ["/token/refresh", "/token/logout"])
def test_a_malformed_body_is_422_without_echoing_it(fresh, body, path):
    token = _password_login(fresh.client).json()["refresh_token"]

    response = fresh.client.post(path, json=body(token))

    assert response.status_code == 422
    assert token not in response.text


@pytest.mark.parametrize("path", ["/token/refresh", "/token/logout"])
def test_a_token_with_an_unpaired_surrogate_is_422(fresh, path):
    response = fresh.client.post(
        path,
        content=b'{"refresh_token": "abc\\ud800def"}',
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 422


def test_token_answers_are_not_cached(fresh):
    login = _password_login(fresh.client)
    refreshed = fresh.client.post(
        "/token/refresh", json={"refresh_token": login.json()["refresh_token"]}
    )

    for response in (login, refreshed):
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["pragma"] == "no-cache"


def test_the_openapi_schema_documents_the_body(fresh):
    schema = fresh.client.get("/openapi.json").json()

    for path in ("/token/refresh", "/token/logout"):
        body = schema["paths"][path]["post"]["requestBody"]
        properties = body["content"]["application/json"]["schema"]["properties"]
        assert "refresh_token" in properties


def test_the_password_flow_is_unchanged(fresh):
    login = _password_login(fresh.client)
    wrong = fresh.client.post("/token", data={"username": "alice", "password": "wrong"})
    other_grant = fresh.client.post(
        "/token",
        data={
            "grant_type": "refresh_token",
            "username": "alice",
            "password": isolation.PASSWORD,
        },
    )

    assert login.status_code == 200
    assert login.json()["token_type"] == "bearer"
    assert wrong.status_code == 401
    assert other_grant.status_code == 422


def test_keycloak_outage_on_the_routes_is_503(fresh, monkeypatch):
    auth_endpoints = sys.modules["sindit.api.authentication_endpoints"]
    monkeypatch.setattr(
        auth_endpoints, "authService", _keycloak(KeycloakConnectionError("down"))
    )

    for path in ("/token/refresh", "/token/logout"):
        response = fresh.client.post(path, json={"refresh_token": "a-token"})
        assert response.status_code == 503


# --- Keycloak ------------------------------------------------------------------

KEYCLOAK_ANSWER = {
    "access_token": "kc-access",
    "refresh_token": "kc-refresh",
    "expires_in": 300,
    "refresh_expires_in": 1800,
    "token_type": "Bearer",
}


class FakeKeycloak:
    def __init__(self, error=None, answer=None):
        self.error, self.answer, self.calls = error, answer, []

    def _call(self, name):
        def call(*args):
            self.calls.append((name, args))
            if self.error is not None:
                raise self.error
            return self.answer

        return call

    def __getattr__(self, name):
        return self._call(name)


def _keycloak(error=None, answer=None):
    service = object.__new__(KeycloakAuthService)
    service.fake = FakeKeycloak(error, answer)
    service._client = lambda: service.fake
    return service


def test_keycloak_login_passes_the_refresh_token_through():
    token = _keycloak(answer=KEYCLOAK_ANSWER).create_access_token("a", "b")

    assert token.access_token == "kc-access"
    assert token.refresh_token == "kc-refresh"
    assert (token.expires_in, token.refresh_expires_in) == (300, 1800)


def test_keycloak_refresh_returns_keycloaks_new_pair():
    service = _keycloak(answer=KEYCLOAK_ANSWER)

    token = service.refresh_access_token("old-refresh")

    assert token.refresh_token == "kc-refresh"
    assert service.fake.calls == [("refresh_token", ("old-refresh",))]


REFUSED = KeycloakPostError(
    "refused", response_code=400, response_body=b'{"error": "invalid_grant"}'
)


@pytest.mark.parametrize(
    "error, expected",
    [
        (REFUSED, 401),
        (KeycloakAuthenticationError("refused", response_code=401), 401),
        (KeycloakConnectionError("down"), 503),
        (KeycloakPostError("down", response_code=502), 503),
    ],
)
def test_keycloak_refresh_errors(error, expected):
    assert _status(_keycloak(error).refresh_access_token, "a-token") == expected


def test_keycloak_refresh_without_an_access_token_is_503():
    service = _keycloak(answer={"refresh_token": "x"})

    assert _status(service.refresh_access_token, "a-token") == 503


@pytest.mark.parametrize("refresh", [None, "", "  "])
def test_keycloak_refresh_without_a_new_refresh_token_is_503(refresh):
    answer = {**KEYCLOAK_ANSWER, "refresh_token": refresh}

    assert _status(_keycloak(answer=answer).refresh_access_token, "t") == 503


def test_keycloak_login_without_a_refresh_token_still_works():
    answer = {"access_token": "kc-access", "refresh_token": " "}

    token = _keycloak(answer=answer).create_access_token("a", "b")

    assert token.access_token == "kc-access" and token.refresh_token is None


def test_keycloak_logout_ends_the_session():
    service = _keycloak(answer={})

    service.logout("a-token")

    assert service.fake.calls == [("logout", ("a-token",))]


def test_keycloak_logout_of_an_ended_session_is_no_error():
    _keycloak(REFUSED).logout("a-token")


def test_keycloak_logout_while_keycloak_is_down_is_503():
    assert _status(_keycloak(KeycloakConnectionError("down")).logout, "t") == 503
