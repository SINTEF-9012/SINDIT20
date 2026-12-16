"""Development accounts are not in the repository (plan step B1.7d: BE-09,
owner decision of 2026-12-04).

`src/sindit/environment_and_configuration/user.json` is git-ignored; the
repository ships `user.example.json` with a placeholder account instead. A
local run without the file stops with an error that says how to create it; a
missing file elsewhere (a data folder, as with Docker) is still created empty
(B1.7a, tested in test_docker_defaults.py).

Hashes and passwords are never printed: a failing check names the file and
line, or the account, only.
"""

import json
import re
import subprocess
from pathlib import Path

import pytest
from fastapi import HTTPException
from passlib.context import CryptContext

from sindit.authentication import in_memory
from sindit.authentication.in_memory import InMemoryAuthService, UserFileMissingError
from sindit.common.vault.vault import FsVault

REPO = Path(__file__).resolve().parents[2]
DEV_USER_FILE = "src/sindit/environment_and_configuration/user.json"
EXAMPLE_USER_FILE = REPO / "src/sindit/environment_and_configuration/user.example.json"
# A bcrypt hash in modular crypt format ($2$, $2a$, $2b$, $2x$ or $2y$, cost,
# 53 characters of salt and digest). Written so that it does not match itself.
BCRYPT_HASH = re.compile(rb"\$2[abxy]?\$\d\d\$[./A-Za-z0-9]{53}")


def _git(*args):
    try:
        return subprocess.run(
            ["git", "-C", str(REPO), *args], capture_output=True, timeout=60
        )
    except (OSError, subprocess.TimeoutExpired):
        pytest.skip("git is not available")


def _tracked_files():
    result = _git("ls-files", "-z")
    if result.returncode != 0:
        pytest.skip("not a git checkout")
    return [name for name in result.stdout.decode().split("\0") if name]


def test_no_tracked_file_contains_a_bcrypt_hash():
    found = []
    for name in _tracked_files():
        try:
            data = (REPO / name).read_bytes()
        except (IsADirectoryError, FileNotFoundError):
            # A submodule, or a file deleted in the working tree.
            continue
        for match in BCRYPT_HASH.finditer(data):
            line = data.count(b"\n", 0, match.start()) + 1
            found.append(f"{name}:{line}")
    assert not found, "bcrypt hash in a tracked file at: " + ", ".join(found)


@pytest.mark.parametrize("ident", ["2", "2a", "2b", "2x", "2y"])
def test_bcrypt_matcher_finds_every_bcrypt_form(ident):
    """The scan's pattern, on a hash made now (no hash literal is committed);
    the other identifiers differ only in the prefix."""
    made = CryptContext(schemes=["bcrypt"]).hash("pw-made-by-the-test")
    form = ("$" + ident + made[made.index("$", 1) :]).encode()
    found = BCRYPT_HASH.fullmatch(form) is not None
    assert found, f"${ident}$ hashes are not found"


def test_bcrypt_matcher_ignores_the_placeholder():
    assert BCRYPT_HASH.search(EXAMPLE_USER_FILE.read_bytes()) is None


def test_dev_account_file_is_untracked_and_ignored():
    assert DEV_USER_FILE not in _tracked_files()
    ignored = _git("check-ignore", "-q", "--no-index", DEV_USER_FILE)
    assert ignored.returncode == 0, f"{DEV_USER_FILE} is not git-ignored"


def test_example_accounts_are_placeholders():
    accounts = json.loads(EXAMPLE_USER_FILE.read_text())
    context = CryptContext(schemes=["bcrypt"], deprecated="auto")
    assert accounts
    for username, account in accounts.items():
        assert account["username"] == username
        # Not shown on failure: a usable hash could be someone's real one.
        usable_hash = context.identify(account["hashed_password"]) is not None
        assert not usable_hash, f"account {username} holds a bcrypt hash"
        assert account["email"].endswith("@example.com"), username


@pytest.fixture
def signing_key(monkeypatch, tmp_path):
    """A SECRET_KEY, so that the service does not store a key in the vault."""
    monkeypatch.setenv("SECRET_KEY", "test-signing-key-" + tmp_path.name)


def test_default_user_path_is_the_dev_file(monkeypatch):
    """USER_PATH unset, or set as in dev_environment_backend.env, is the
    package's development account file."""
    expected = Path(in_memory.DEV_USER_PATH).resolve()
    monkeypatch.delenv("USER_PATH", raising=False)
    assert Path(in_memory.user_file_path()).resolve() == expected
    monkeypatch.setenv("USER_PATH", "environment_and_configuration/user.json")
    assert Path(in_memory.user_file_path()).resolve() == expected
    assert expected == (REPO / DEV_USER_FILE).resolve()


def test_missing_dev_account_file_stops_with_a_clear_error(
    monkeypatch, tmp_path, signing_key
):
    missing = tmp_path / "environment_and_configuration" / "user.json"
    missing.parent.mkdir()
    monkeypatch.setattr(in_memory, "DEV_USER_PATH", str(missing))
    monkeypatch.setenv("USER_PATH", str(missing))

    with pytest.raises(UserFileMissingError) as error:
        InMemoryAuthService(vault=FsVault(str(tmp_path / "vault")))

    message = str(error.value)
    assert str(missing) in message
    assert "user.example.json" in message
    assert "password_hash.py" in message
    assert "USER_PATH" in message
    assert not missing.exists(), "no empty account file is created"


def test_missing_account_file_elsewhere_is_still_created_empty(
    monkeypatch, tmp_path, signing_key
):
    """B1.7a: a new Docker installation (USER_PATH in a data folder) starts
    without accounts."""
    data_file = tmp_path / "data" / "user.json"
    data_file.parent.mkdir()
    monkeypatch.setenv("USER_PATH", str(data_file))

    service = InMemoryAuthService(vault=FsVault(str(tmp_path / "vault")))

    assert service.users_db == {}
    assert json.loads(data_file.read_text()) == {}


def test_unchanged_example_account_cannot_log_in(
    monkeypatch, tmp_path, signing_key, caplog
):
    """A copy of user.example.json whose placeholder was not replaced: the
    account is reported at startup and its login fails with 401, not 500."""
    user_file = tmp_path / "user.json"
    user_file.write_text(EXAMPLE_USER_FILE.read_text())
    monkeypatch.setenv("USER_PATH", str(user_file))
    username = next(iter(json.loads(user_file.read_text())))

    with caplog.at_level("WARNING", logger=in_memory.logger.name):
        service = InMemoryAuthService(vault=FsVault(str(tmp_path / "vault")))
    warnings = [
        r.getMessage()
        for r in caplog.records
        if "no valid password hash" in r.getMessage()
    ]
    assert len(warnings) == 1
    assert "Account number 1 " in warnings[0]
    assert username not in warnings[0], "the warning names the username"

    with pytest.raises(HTTPException) as error:
        service.create_access_token(username, "any-password")
    assert error.value.status_code == 401


_MISSING = object()
# bcrypt's modular crypt format: "$2b$", two cost digits, "$", then 22
# characters of salt (29 in all) and 31 of checksum.
_SETTING_LENGTH = 29


def _damaged_hash(case, made):
    """A damaged value for hashed_password, from a hash *made* by the test."""
    return {
        "truncated": made[:-5],
        "no checksum": made[:_SETTING_LENGTH],
        "missing": _MISSING,
        "null": None,
        "not a string": 12345,
    }[case]


@pytest.mark.parametrize(
    "case", ["truncated", "no checksum", "missing", "null", "not a string"]
)
def test_damaged_hash_is_reported_and_login_gives_401(
    case, monkeypatch, tmp_path, signing_key, caplog
):
    """A truncated hash passes passlib's prefix check but cannot be parsed; one
    without its checksum parses but holds no hash; a missing hash cannot build
    the account model. Both used to answer 500. The
    other account, with a valid hash, still logs in."""
    password = "pw-" + tmp_path.name
    good = CryptContext(schemes=["bcrypt"]).hash(password)
    damaged = {"username": "damaged", "disabled": False}
    value = _damaged_hash(case, good)
    if value is not _MISSING:
        damaged["hashed_password"] = value
    accounts = {
        "damaged": damaged,
        "working": {"username": "working", "hashed_password": good},
    }
    user_file = tmp_path / "user.json"
    user_file.write_text(json.dumps(accounts))
    monkeypatch.setenv("USER_PATH", str(user_file))

    with caplog.at_level("WARNING", logger=in_memory.logger.name):
        service = InMemoryAuthService(vault=FsVault(str(tmp_path / "vault")))
    warnings = [
        r.getMessage()
        for r in caplog.records
        if "no valid password hash" in r.getMessage()
    ]
    assert len(warnings) == 1 and "Account number 1 " in warnings[0]

    with pytest.raises(HTTPException) as error:
        service.create_access_token("damaged", password)
    assert error.value.status_code == 401
    assert service.create_access_token("working", password).token_type == "bearer"


def test_account_with_a_real_hash_logs_in(monkeypatch, tmp_path, signing_key):
    """The steps of docs/operations.md: copy the example, put in a hash made like
    password_hash.py makes it."""
    password = "pw-" + tmp_path.name
    accounts = json.loads(EXAMPLE_USER_FILE.read_text())
    username = next(iter(accounts))
    accounts[username]["hashed_password"] = CryptContext(schemes=["bcrypt"]).hash(
        password
    )
    user_file = tmp_path / "user.json"
    user_file.write_text(json.dumps(accounts))
    monkeypatch.setenv("USER_PATH", str(user_file))

    service = InMemoryAuthService(vault=FsVault(str(tmp_path / "vault")))

    assert service.create_access_token(username, password).token_type == "bearer"


def test_password_hash_script_prompts_and_prints_a_bcrypt_hash(monkeypatch, capsys):
    from sindit.authentication import password_hash

    typed = "typed-" + "x" * 8
    prompts = []

    def prompt(message=""):
        prompts.append(message)
        return typed

    monkeypatch.setattr(password_hash.getpass, "getpass", prompt)
    assert password_hash.main() == 0
    printed = capsys.readouterr().out.strip()
    matches = password_hash.pwd_context.verify(typed, printed)
    assert matches, "the printed value is not a hash of the typed password"
    assert len(prompts) == 2


def test_password_hash_script_refuses_a_password_over_72_bytes(monkeypatch, capsys):
    """bcrypt uses only the first 72 bytes; 25 three-byte characters are 75."""
    from sindit.authentication import password_hash

    typed = "\u20ac" * 25
    assert len(typed) < 72 < len(typed.encode("utf-8"))
    prompts = []

    def prompt(message=""):
        prompts.append(message)
        return typed

    monkeypatch.setattr(password_hash.getpass, "getpass", prompt)
    assert password_hash.main() == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "72 bytes" in captured.err
    assert len(prompts) == 1


def test_password_hash_script_accepts_exactly_72_bytes(monkeypatch, capsys):
    from sindit.authentication import password_hash

    typed = "\u20ac" * 24
    assert len(typed.encode("utf-8")) == 72
    monkeypatch.setattr(password_hash.getpass, "getpass", lambda _="": typed)
    assert password_hash.main() == 0
    printed = capsys.readouterr().out.strip()
    matches = password_hash.pwd_context.verify(typed, printed)
    assert matches, "the printed value is not a hash of the typed password"


def test_password_hash_script_refuses_a_terminal_that_shows_the_input(
    monkeypatch, capsys
):
    """getpass warns (GetPassWarning) before it would read the password
    visibly; the script stops there and reads nothing."""
    import getpass
    import warnings

    from sindit.authentication import password_hash

    read = []

    def fallback(message=""):
        warnings.warn("Can not control echo on the terminal.", getpass.GetPassWarning)
        read.append(message)
        return "would-be-visible"

    monkeypatch.setattr(password_hash.getpass, "getpass", fallback)
    assert password_hash.main() == 1
    captured = capsys.readouterr()
    assert read == []
    assert captured.out == ""
    assert "cannot hide" in captured.err


def test_password_hash_script_rejects_differing_passwords(monkeypatch, capsys):
    from sindit.authentication import password_hash

    answers = iter(["first-typed", "second-typed"])
    monkeypatch.setattr(password_hash.getpass, "getpass", lambda _="": next(answers))
    assert password_hash.main() == 1
    assert capsys.readouterr().out == ""
