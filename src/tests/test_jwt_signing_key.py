"""The in-memory auth service must never log its JWT signing key, and must keep
a generated key across restarts (BE-11).

Before this fix the generated key was logged at INFO and a new one was
generated on every start, so every restart invalidated all tokens.

The tests use a vault file under ``tmp_path`` (never the real vault) and never
put a key into an assertion message, so a failure cannot print one.
"""

import json
import logging
from unittest.mock import MagicMock

import pytest
from passlib.context import CryptContext

from sindit.authentication.in_memory import (
    SECRET_KEY_VAULT_PATH,
    InMemoryAuthService,
)
from sindit.common.vault.vault import FsVault

USERNAME = "tester"
PASSWORD = "only-for-this-test"


@pytest.fixture
def auth_env(tmp_path, monkeypatch):
    """No SECRET_KEY, a temporary user file with one user, a temporary vault."""
    monkeypatch.delenv("SECRET_KEY", raising=False)
    user_path = tmp_path / "user.json"
    hashed = CryptContext(schemes=["bcrypt"], deprecated="auto").hash(PASSWORD)
    user_path.write_text(
        json.dumps({USERNAME: {"username": USERNAME, "hashed_password": hashed}})
    )
    monkeypatch.setenv("USER_PATH", str(user_path))
    return tmp_path / "vault.properties"


def _log_records_containing(caplog, secret: str) -> int:
    return sum(
        1
        for record in caplog.records
        if secret in record.getMessage() or secret in str(record.args)
    )


def test_generated_key_is_never_logged(auth_env, caplog):
    caplog.set_level(logging.DEBUG, logger="sindit")
    service = InMemoryAuthService(vault=FsVault(str(auth_env)))

    leaks = _log_records_containing(caplog, service.SECRET_KEY)
    assert leaks == 0, "the generated signing key appeared in the log"
    assert len(service.SECRET_KEY) >= 32


def test_reused_key_is_never_logged(auth_env, caplog):
    InMemoryAuthService(vault=FsVault(str(auth_env)))
    caplog.clear()
    caplog.set_level(logging.DEBUG, logger="sindit")

    service = InMemoryAuthService(vault=FsVault(str(auth_env)))

    leaks = _log_records_containing(caplog, service.SECRET_KEY)
    assert leaks == 0, "the stored signing key appeared in the log"


def test_generated_key_is_stored_in_the_vault(auth_env):
    service = InMemoryAuthService(vault=FsVault(str(auth_env)))

    stored = FsVault(str(auth_env)).resolveSecret(SECRET_KEY_VAULT_PATH)
    same = stored == service.SECRET_KEY
    assert same, "the generated key was not stored in the vault"


def test_restart_reuses_the_stored_key_so_tokens_stay_valid(auth_env):
    first = InMemoryAuthService(vault=FsVault(str(auth_env)))
    token = first.create_access_token(USERNAME, PASSWORD).access_token

    # A new process: a new vault object reading the same file.
    second = InMemoryAuthService(vault=FsVault(str(auth_env)))

    same = second.SECRET_KEY == first.SECRET_KEY
    assert same, "the second instance generated a new key"
    assert second.verify_token(token).username == USERNAME


def test_secret_key_from_environment_wins_and_vault_is_not_touched(
    auth_env, monkeypatch
):
    configured = "test-only-signing-key-" + "0" * 16
    monkeypatch.setenv("SECRET_KEY", configured)
    vault = MagicMock()

    service = InMemoryAuthService(vault=vault)

    same = service.SECRET_KEY == configured
    assert same, "SECRET_KEY from the environment was not used"
    vault.resolveSecret.assert_not_called()
    vault.storeSecret.assert_not_called()


@pytest.mark.parametrize("stored", [None, ""])
def test_missing_or_empty_stored_key_is_replaced(auth_env, stored):
    vault = MagicMock()
    vault.resolveSecret.return_value = stored
    vault.storeSecret.return_value = True

    service = InMemoryAuthService(vault=vault)

    vault.storeSecret.assert_called_once()
    path, value = vault.storeSecret.call_args.args
    assert path == SECRET_KEY_VAULT_PATH
    same = value == service.SECRET_KEY
    assert same, "the stored key differs from the key in use"
    assert len(service.SECRET_KEY) >= 32


def test_unreadable_vault_generates_a_key_and_logs_no_secret(auth_env, caplog):
    caplog.set_level(logging.DEBUG, logger="sindit")
    vault = MagicMock()
    # Missing paths in HashiCorp Vault raise instead of returning None.
    vault.resolveSecret.side_effect = RuntimeError("detail that must not be logged")
    vault.storeSecret.return_value = True

    service = InMemoryAuthService(vault=vault)

    vault.storeSecret.assert_called_once()
    leaks = _log_records_containing(caplog, service.SECRET_KEY)
    assert leaks == 0, "the generated signing key appeared in the log"
    detail_logged = "detail that must not be logged" in caplog.text
    assert not detail_logged, "the vault error message was logged"
    error_type_logged = "RuntimeError" in caplog.text
    assert error_type_logged, "the vault error type was not logged"
