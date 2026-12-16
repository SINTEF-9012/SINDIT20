"""The first in-memory account of ``setup.sh --accounts`` (plan step B9.2-2)."""

import io
import json
import stat

import pytest
from passlib.context import CryptContext

from sindit.authentication import first_account

PASSWORD = "a test password"


def has_accounts(monkeypatch, path, capsys):
    capsys.readouterr()
    assert run(monkeypatch, path, "has-accounts") == 0
    return capsys.readouterr().out


def run(monkeypatch, path, *args, stdin=""):
    monkeypatch.setenv("USER_PATH", str(path))
    return first_account.main(list(args), stdin=io.StringIO(stdin))


@pytest.mark.parametrize("existing", [None, "", "{}"])
def test_adds_the_first_account(tmp_path, monkeypatch, capsys, existing):
    path = tmp_path / "user.json"
    if existing is not None:
        path.write_text(existing)
    assert has_accounts(monkeypatch, path, capsys) == "none\n"

    assert run(monkeypatch, path, "add", stdin=f"alice\n{PASSWORD}\n") == 0

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    accounts = json.loads(path.read_text())
    assert list(accounts) == ["alice"]
    account = accounts["alice"]
    assert account["username"] == "alice"
    assert account["disabled"] is False
    assert PASSWORD not in path.read_text()
    context = CryptContext(schemes=["bcrypt"])
    assert context.verify(PASSWORD, account["hashed_password"])
    assert has_accounts(monkeypatch, path, capsys) == "accounts\n"


def test_never_adds_a_second_account(tmp_path, monkeypatch):
    path = tmp_path / "user.json"
    path.write_text(json.dumps({"bob": {"username": "bob"}}))
    before = path.read_text()
    code = run(monkeypatch, path, "add", stdin=f"alice\n{PASSWORD}\n")
    assert code == first_account.HAS_ACCOUNTS
    assert path.read_text() == before


@pytest.mark.parametrize(
    "stdin",
    [
        f"\n{PASSWORD}\n",
        f" alice\n{PASSWORD}\n",
        "alice\n\n",
        "alice\n" + "x" * 73 + "\n",
        f"al\tice\n{PASSWORD}\n",
        # Names no vault: the account could store no secrets.
        f"a/b\n{PASSWORD}\n",
        f"a\\b\n{PASSWORD}\n",
        f"a%2Fb\n{PASSWORD}\n",
        f"..\n{PASSWORD}\n",
    ],
)
def test_refuses_an_unusable_username_or_password(tmp_path, monkeypatch, stdin):
    path = tmp_path / "user.json"
    assert run(monkeypatch, path, "add", stdin=stdin) == first_account.INVALID
    assert not path.exists()


def test_a_broken_file_is_reported_not_overwritten(tmp_path, monkeypatch, capsys):
    path = tmp_path / "user.json"
    path.write_text('["secret-looking content"')
    assert run(monkeypatch, path, "has-accounts") == first_account.FAILED
    code = run(monkeypatch, path, "add", stdin=f"alice\n{PASSWORD}\n")
    assert code == first_account.FAILED
    assert path.read_text() == '["secret-looking content"'
    assert "secret-looking" not in capsys.readouterr().err


def test_needs_user_path_and_a_command(monkeypatch):
    monkeypatch.delenv("USER_PATH", raising=False)
    assert first_account.main(["add"]) == first_account.FAILED
    monkeypatch.setenv("USER_PATH", "/nonexistent/user.json")
    assert first_account.main(["remove"]) == first_account.FAILED
