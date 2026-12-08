"""In-memory login of a disabled account (BE-74).

A disabled account used to get a token, and then every request failed with
400. Its login now answers as a wrong password does: the same status, message
and headers, so the answer does not tell that the account exists or is
disabled.
"""

import json

import pytest
from fastapi import HTTPException
from passlib.context import CryptContext

from sindit.authentication.in_memory import InMemoryAuthService
from sindit.common.vault.vault import FsVault

PASSWORD_HASHER = CryptContext(schemes=["bcrypt"])


@pytest.fixture
def service(monkeypatch, tmp_path):
    """An in-memory service with a disabled, an enabled and a legacy account
    (no ``disabled`` field)."""
    password = "pw-" + tmp_path.name
    hashed = PASSWORD_HASHER.hash(password)
    accounts = {
        name: {"username": name, "hashed_password": hashed, **extra}
        for name, extra in [
            ("off", {"disabled": True}),
            ("on", {"disabled": False}),
            ("legacy", {}),
            ("unset", {"disabled": None}),
        ]
    }
    user_file = tmp_path / "user.json"
    user_file.write_text(json.dumps(accounts))
    monkeypatch.setenv("USER_PATH", str(user_file))
    monkeypatch.setenv("SECRET_KEY", "test-signing-key-" + tmp_path.name)
    service = InMemoryAuthService(vault=FsVault(str(tmp_path / "vault")))
    service.test_password = password
    return service


def _refusal(service, username, password):
    with pytest.raises(HTTPException) as raised:
        service.create_access_token(username, password)
    error = raised.value
    return error.status_code, error.detail, error.headers


def test_disabled_account_gets_no_token(service):
    status, _, _ = _refusal(service, "off", service.test_password)

    assert status == 401


def test_disabled_account_is_refused_like_a_wrong_password(service):
    disabled = _refusal(service, "off", service.test_password)

    assert disabled == _refusal(service, "on", "wrong-" + service.test_password)
    assert disabled == _refusal(service, "off", "wrong-" + service.test_password)
    assert disabled == _refusal(service, "nobody", service.test_password)


@pytest.mark.parametrize("username", ["on", "legacy", "unset"])
def test_enabled_accounts_still_log_in(service, username):
    token = service.create_access_token(username, service.test_password)

    assert token.token_type == "bearer"
    assert service.verify_token(token.access_token).username == username
