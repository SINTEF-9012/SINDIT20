"""Add the first in-memory account to the account file (``setup.sh --accounts``).

setup.sh asks for the username and the password (without echo) and runs this
in the backend container, the two lines on standard input, so the password is
never in a command line, a file or a log:

    python /app/sindit/authentication/first_account.py has-accounts
    python /app/sindit/authentication/first_account.py add < username, password

The account file is ``USER_PATH``. ``has-accounts`` prints ``accounts`` when the
file holds an account, ``none`` when it does not (exit 0 for both). ``add``
adds the account only to a file without accounts (exit 0), else changes nothing
(exit 3); an invalid username or password exits 1. A file that cannot be read
or written, or a usage error, exits 2. The backend reads the file when it
starts: restart it afterwards.
"""

import json
import os
import sys

from sindit.authentication.password_hash import MAX_PASSWORD_BYTES, pwd_context
from sindit.common.vault.vault import InvalidSecretPath, check_vault_owner
from sindit.util.private_file import read_private_file, write_private_file

INVALID = 1
FAILED = 2
HAS_ACCOUNTS = 3


class InvalidAccount(ValueError):
    """The username or password cannot be used (the message says why)."""


def _accounts(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    content = read_private_file(path).strip()
    if not content:
        return {}
    accounts = json.loads(content)
    if not isinstance(accounts, dict):
        raise ValueError("not an account object")
    return accounts


def has_accounts(path: str) -> bool:
    return bool(_accounts(path))


def check(username: str, password: str) -> None:
    if not username or username != username.strip():
        raise InvalidAccount("The username is empty or has spaces around it.")
    if any(ord(c) < 32 or ord(c) == 127 for c in username + password):
        raise InvalidAccount("The username or password has a control character.")
    try:
        check_vault_owner(username)
    except InvalidSecretPath:
        # Its vault could not be named: no secrets, no connections needing one.
        raise InvalidAccount(
            "The username cannot name the account's vault: no '/' or '\\' "
            "(also percent-encoded), not '.' or '..'."
        ) from None
    if not password:
        raise InvalidAccount("No password given.")
    if len(password.encode("utf-8")) > MAX_PASSWORD_BYTES:
        raise InvalidAccount(
            f"The password is longer than {MAX_PASSWORD_BYTES} bytes, of which "
            "bcrypt would use only the first ones. Choose a shorter one."
        )


def add_first_account(path: str, username: str, password: str) -> bool:
    """Add *username* with a bcrypt hash of *password* to the account file at
    *path* if it holds no account; return whether it was added."""
    check(username, password)
    if has_accounts(path):
        return False
    account = {
        "username": username,
        "full_name": None,
        "email": None,
        "hashed_password": pwd_context.hash(password),
        "disabled": False,
    }
    data = json.dumps({username: account}, indent=4) + "\n"
    write_private_file(path, data.encode("utf-8"))
    return True


def main(argv: list[str], stdin=sys.stdin) -> int:
    path = os.environ.get("USER_PATH", "")
    if len(argv) != 1 or argv[0] not in ("has-accounts", "add") or not path:
        print(
            "Usage: USER_PATH=<file> first_account.py has-accounts|add", file=sys.stderr
        )
        return FAILED
    try:
        if argv[0] == "has-accounts":
            print("accounts" if has_accounts(path) else "none")
            return 0
        username = stdin.readline().rstrip("\n")
        password = stdin.readline().rstrip("\n")
        if not add_first_account(path, username, password):
            print("The account file holds accounts already.", file=sys.stderr)
            return HAS_ACCOUNTS
    except InvalidAccount as e:
        print(e, file=sys.stderr)
        return INVALID
    except (OSError, ValueError) as e:
        # Never the exception's text: it could quote the file's content.
        print(f"The account file cannot be used ({type(e).__name__}).", file=sys.stderr)
        return FAILED
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
