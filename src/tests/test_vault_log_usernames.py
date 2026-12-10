"""The log names no username, also not inside a user's vault path (B6.2).

A user's file vault is ``vault_<username>.properties``; opening it logged
``Loaded vault from <that path>`` at INFO. A user's vault is now named by its
account reference (``account_ref``); the global vault keeps its path. The
other vault and workspace log lines are checked the same way.
"""

import logging
import os
import stat

import pytest

from sindit.authentication.models import User
from sindit.authentication.refresh_tokens import RefreshRefused, RefreshTokenStore
from sindit.authentication.workspace_service import WorkspaceService
from sindit.common.vault.vault import FsVault, FsVaultService, HashiCorpVaultService
from sindit.util.log import account_ref

USERNAME = "dora.username-in-the-log"


def sindit_messages(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "sindit"]


def test_loading_a_user_file_vault_logs_no_username(tmp_path, caplog):
    service = FsVaultService(str(tmp_path / "vault.properties"))
    with caplog.at_level(logging.DEBUG, logger="sindit"):
        service.get_vault(USERNAME).storeSecret("conn/pass", "value")
    messages = sindit_messages(caplog)
    assert any(account_ref(USERNAME) in m for m in messages)
    assert not any(USERNAME in m for m in messages)
    assert (tmp_path / f"vault_{USERNAME}.properties").exists()


def test_the_global_vault_logs_its_path(tmp_path, caplog):
    path = str(tmp_path / "vault.properties")
    with caplog.at_level(logging.INFO, logger="sindit"):
        FsVault(path)
    assert f"Loaded vault from {path}" in sindit_messages(caplog)


@pytest.mark.skipif(os.name != "posix", reason="file modes are POSIX only")
def test_a_user_vault_permission_warning_logs_no_username(
    tmp_path, caplog, monkeypatch
):
    path = tmp_path / f"vault_{USERNAME}.properties"
    path.write_bytes(b"")
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH)

    def refuse(*args):
        raise PermissionError(1, "not the owner")

    monkeypatch.setattr(os, "fchmod", refuse)
    service = FsVaultService(str(tmp_path / "vault.properties"))
    with caplog.at_level(logging.DEBUG, logger="sindit"):
        service.get_vault(USERNAME)
    warnings = [
        r.getMessage()
        for r in caplog.records
        if r.name == "sindit" and r.levelno == logging.WARNING
    ]
    assert any(account_ref(USERNAME) in m for m in warnings)
    assert not any(USERNAME in m for m in sindit_messages(caplog))


def test_a_user_hashicorp_vault_logs_no_username(caplog):
    with caplog.at_level(logging.DEBUG, logger="sindit"):
        HashiCorpVaultService("http://vault.invalid:8200", "token").get_vault(USERNAME)
    assert not any(USERNAME in m for m in sindit_messages(caplog))


def test_the_hashicorp_url_is_logged_without_credentials(caplog):
    url = "https://proxy-user:proxy-secret@vault.invalid:8200/?key=query-secret"
    with caplog.at_level(logging.DEBUG, logger="sindit"):
        HashiCorpVaultService(url, "token")
    text = "\n".join(sindit_messages(caplog))
    assert "https://vault.invalid:8200/" in text
    for secret in ("proxy-user", "proxy-secret", "query-secret"):
        assert secret not in text


def test_workspaces_and_refresh_tokens_log_no_username(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("WORKSPACE_PATH", str(tmp_path / "workspace.json"))
    with caplog.at_level(logging.DEBUG, logger="sindit"):
        WorkspaceService().create_workspace(User(username=USERNAME), "first")
        store = RefreshTokenStore(str(tmp_path / "refresh_tokens.json"))
        first = store.issue(USERNAME)
        store.rotate(first.token, lambda account: True)
        with pytest.raises(RefreshRefused):
            store.rotate(first.token, lambda account: True)  # reused
        with pytest.raises(RefreshRefused):
            store.rotate(store.issue(USERNAME).token, lambda account: False)
    messages = sindit_messages(caplog)
    assert any(account_ref(USERNAME) in m for m in messages)
    assert not any(USERNAME in m for m in messages)
