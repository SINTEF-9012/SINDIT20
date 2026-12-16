"""Moving users' secrets between the file vault and HashiCorp Vault
(``setup.sh --vault`` / ``--file-vault``; B9.8b, decisions 56 to 58).

The file vault is real (files in a temporary folder); HashiCorp Vault is the
KV fake of test_vault_paths.py.
"""

import io
import os
from unittest import mock

import hvac
import pytest

from sindit.common.vault import migrate
from sindit.common.vault import vault as vault_module
from sindit.common.vault.vault import FsVault, FsVaultService
from tests.test_vault_paths import FakeKV

SIGNING_KEY = "a-signing-key-that-must-stay-the-same"


@pytest.fixture
def kv(monkeypatch):
    fake = FakeKV()
    client = mock.MagicMock()
    client.secrets.kv.v2 = fake
    monkeypatch.setattr(vault_module.hvac, "Client", lambda **_: client)
    return fake


@pytest.fixture
def folder(tmp_path):
    folder = tmp_path / "data"
    folder.mkdir()
    return folder


def file_vaults(folder, global_secrets, users):
    """Write a file vault as the backend does."""
    path = str(folder / "vault.properties")
    vault = FsVault(path)
    for key, value in global_secrets.items():
        vault.storeSecret(key, value)
    service = FsVaultService(path)
    for user, secrets in users.items():
        for key, value in secrets.items():
            service.get_vault(user).storeSecret(key, value)
    return path


def run(argv, path, token="hvs.backend"):
    out, err = io.StringIO(), io.StringIO()
    env = {"FSVAULT_PATH": path, "HASHICORP_URL": "http://vault:8200"}
    with mock.patch.dict(os.environ, env), mock.patch("sys.stdout", out), mock.patch(
        "sys.stderr", err
    ):
        code = migrate.main(argv, stdin=io.StringIO(token + "\n"))
    return code, out.getvalue(), err.getvalue()


def test_to_hashicorp_copies_every_secret_and_the_signing_key(kv, folder):
    path = file_vaults(
        folder,
        {"SECRET_KEY": SIGNING_KEY},
        {"alice": {"mqtt/pass": "a1", "db": "a2"}, "bob": {"s3": "b1"}},
    )
    before = {p.name: p.read_bytes() for p in folder.iterdir()}

    code, out, err = run(["to-hashicorp"], path)

    assert code == 0, err
    assert kv.data == {
        "SECRET_KEY": SIGNING_KEY,
        "alice/mqtt/pass": "a1",
        "alice/db": "a2",
        "bob/s3": "b1",
    }
    assert "Copied 4 secret(s) to HashiCorp Vault" in out
    # The file vault is kept as it was (decision 56).
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == before
    # Counts only: no username, path or value.
    for text in ("alice", "bob", "mqtt", "a1", SIGNING_KEY):
        assert text not in out + err


def test_to_hashicorp_mirrors_the_file_vault(kv, folder):
    """Decision 58: a secret deleted (or changed) since an earlier copy is
    deleted (changed) in Vault too."""
    kv.data.update(
        {"alice/old": "deleted since", "alice/db": "stale", "carol/x": "gone"}
    )
    path = file_vaults(folder, {}, {"alice": {"db": "new"}})
    code, out, _ = run(["to-hashicorp"], path)
    assert code == 0
    assert kv.data == {"alice/db": "new"}
    assert "deleted 2" in out


@pytest.mark.parametrize(
    "global_secrets, users",
    [
        ({}, {"alice": {"../escape": "x", "ok": "y"}}),  # a legacy key
        ({"nested/key": "x"}, {}),  # a global key would read back as a user's
    ],
)
def test_to_hashicorp_refuses_keys_vault_cannot_hold(kv, folder, global_secrets, users):
    path = str(folder / "vault.properties")
    FsVault(path)
    for name, secrets in [(None, global_secrets)] + list(users.items()):
        target = path if name is None else str(folder / f"vault_{name}.properties")
        vault = FsVault(target)
        for key, value in secrets.items():
            vault.configs[key] = value  # as stored before the path rules
        vault._save()
    code, _, err = run(["to-hashicorp"], path)
    assert code == migrate.REFUSED
    assert "cannot hold" in err and "Nothing switched" in err
    assert kv.data == {}
    assert not [c for c in kv.calls if c[0] in ("write", "delete")]


def test_a_read_back_that_differs_refuses(kv, folder, monkeypatch):
    path = file_vaults(folder, {"SECRET_KEY": SIGNING_KEY}, {"alice": {"a": "1"}})
    write = kv.create_or_update_secret

    def lossy(path, secret, cas=None):
        if path != "alice/a":
            write(path, secret, cas)

    monkeypatch.setattr(kv, "create_or_update_secret", lossy)
    code, _, err = run(["to-hashicorp"], path)
    assert code == migrate.REFUSED
    assert "does not hold exactly" in err


def test_an_unreadable_store_fails_without_its_error_text(kv, folder, monkeypatch):
    path = file_vaults(folder, {}, {"alice": {"a": "secret-value"}})

    def refused(path, secret, cas=None):
        raise hvac.exceptions.Forbidden("permission denied for alice/a")

    monkeypatch.setattr(kv, "create_or_update_secret", refused)
    code, _, err = run(["to-hashicorp"], path)
    assert code == migrate.FAILED
    assert "Forbidden" in err
    assert "alice" not in err and "secret-value" not in err


def test_to_files_copies_back_and_mirrors(kv, folder):
    """Decision 57: secrets changed while on Vault come back; decision 58:
    what the files had that Vault has not is deleted."""
    path = file_vaults(
        folder,
        {"SECRET_KEY": SIGNING_KEY, "stale-global": "x"},
        {"alice": {"db": "before", "old": "deleted since"}, "carol": {"c": "1"}},
    )
    kv.data.update(
        {
            "SECRET_KEY": SIGNING_KEY,
            "alice/db": "changed on Vault",
            "alice/mqtt/pass": "added on Vault",
            "dave/d": "new user",
        }
    )

    code, out, err = run(["to-files"], path)

    assert code == 0, err
    service = FsVaultService(path)
    assert FsVault(path).configs.properties == {"SECRET_KEY": SIGNING_KEY}
    assert dict(service.get_vault("alice").configs.properties) == {
        "db": "changed on Vault",
        "mqtt/pass": "added on Vault",
    }
    assert dict(service.get_vault("carol").configs.properties) == {}
    assert dict(service.get_vault("dave").configs.properties) == {"d": "new user"}
    assert "deleted 3" in out
    for name in os.listdir(folder):
        assert os.stat(folder / name).st_mode & 0o077 == 0, name


def test_a_round_trip_keeps_every_secret(kv, folder):
    secrets = {"alice": {"a": "1", "b/c": "2"}}
    path = file_vaults(folder, {"SECRET_KEY": SIGNING_KEY}, secrets)
    assert run(["to-hashicorp"], path)[0] == 0
    kv.data["alice/a"] = "changed"
    assert run(["to-files"], path)[0] == 0
    assert FsVault(path).resolveSecret("SECRET_KEY") == SIGNING_KEY
    alice = FsVaultService(path).get_vault("alice")
    assert alice.resolveSecret("a") == "changed"
    assert alice.resolveSecret("b/c") == "2"


@pytest.mark.parametrize(
    "argv, token", [([], "t"), (["sideways"], "t"), (["to-files"], "")]
)
def test_usage_errors(kv, folder, argv, token):
    path = file_vaults(folder, {}, {})
    assert run(argv, path, token=token)[0] == migrate.FAILED


def test_a_vault_name_that_cannot_be_mirrored_refuses_before_writing(kv, folder):
    kv.data["alice/%2e%2e"] = "legacy"
    path = file_vaults(folder, {}, {"alice": {"a": "1"}})
    code, _, err = run(["to-hashicorp"], path)
    assert code == migrate.REFUSED and "no valid path segment" in err
    assert not [c for c in kv.calls if c[0] in ("write", "delete")]


def test_a_file_of_no_valid_username_refuses_before_writing(kv, folder):
    path = file_vaults(folder, {}, {})
    stray = FsVault(str(folder / "vault_%2e%2e.properties"))
    stray.configs["x"] = "1"
    stray._save()
    kv.data["alice/a"] = "1"
    code, _, err = run(["to-files"], path)
    assert code == migrate.REFUSED and "named after no valid username" in err
    assert not (folder / "vault_alice.properties").exists()


def test_a_leftover_in_vault_fails_the_check(kv, folder, monkeypatch):
    """The listing must match too: a delete that left the path is caught."""
    kv.data["alice/old"] = "deleted since"
    path = file_vaults(folder, {}, {"alice": {"a": "1"}})
    monkeypatch.setattr(kv, "delete_metadata_and_all_versions", lambda path: None)
    code, _, err = run(["to-hashicorp"], path)
    assert code == migrate.REFUSED and "does not hold exactly" in err
