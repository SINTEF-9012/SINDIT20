"""Print a bcrypt hash for the hashed_password of an in-memory account.

The password is typed at a prompt (not shown, asked twice); it is never written
to a file or passed on the command line. From the repository root:

    uv run python src/sindit/authentication/password_hash.py

In the Docker container: ``python /app/sindit/authentication/password_hash.py``.
docs/operations.md: "Local account" and "Add a user".
"""

import getpass
import sys
import warnings

from passlib.context import CryptContext

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

# bcrypt uses only the first 72 bytes of a password: a longer one would let any
# password with the same first 72 bytes log in.
MAX_PASSWORD_BYTES = 72


def _prompt(message: str) -> str:
    """Read a password without showing it. Where the terminal cannot hide the
    input (some IDE consoles), getpass would read it visibly: refuse instead."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return getpass.getpass(message)


def main() -> int:
    try:
        password = _prompt("Password: ")
        if not password:
            print("No password given.", file=sys.stderr)
            return 1
        if len(password.encode("utf-8")) > MAX_PASSWORD_BYTES:
            print(
                f"The password is longer than {MAX_PASSWORD_BYTES} bytes, of "
                "which bcrypt would use only the first ones. Choose a shorter one.",
                file=sys.stderr,
            )
            return 1
        if _prompt("Repeat the password: ") != password:
            print("The passwords differ.", file=sys.stderr)
            return 1
    except getpass.GetPassWarning:
        print(
            "This terminal cannot hide the password. Run the script in a "
            "terminal (not an IDE console).",
            file=sys.stderr,
        )
        return 1
    print(pwd_context.hash(password))
    return 0


if __name__ == "__main__":
    sys.exit(main())
