"""Print a bcrypt hash for the hashed_password of an in-memory account.

The password is typed at a prompt (not shown, asked twice); it is never written
to a file or passed on the command line. From the repository root:

    uv run python src/sindit/authentication/password_hash.py

README: "Local account" and "Add a user".
"""

import getpass
import sys

from passlib.context import CryptContext

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


def main() -> int:
    password = getpass.getpass("Password: ")
    if not password:
        print("No password given.", file=sys.stderr)
        return 1
    if getpass.getpass("Repeat the password: ") != password:
        print("The passwords differ.", file=sys.stderr)
        return 1
    print(pwd_context.hash(password))
    return 0


if __name__ == "__main__":
    sys.exit(main())
