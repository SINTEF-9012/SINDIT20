"""The package's command ``sindit`` (decision 61): starts the backend as
``run_sindit.py`` does, without a checkout.

Its settings come from environment variables only (never the checkout's
``dev_environment_backend.env``); those without one get the defaults below. The
files the backend writes (accounts ``USER_PATH``, workspaces ``WORKSPACE_PATH``
with the refresh tokens beside it, the file vault ``FSVAULT_PATH``) are in a
data folder the user names (``--data-dir`` or ``SINDIT_DATA_DIR``), never in the
installed package: unset, they are ``user.json``, ``workspace.json`` and
``vault.properties`` there, and relative paths are taken from it.
docs/install.md, "The Python package (PyPI)".
"""

import argparse
import os
import sys
from importlib.metadata import PackageNotFoundError, version

DATA_DIR_VARIABLE = "SINDIT_DATA_DIR"

# Each file's variable and its name in the data folder.
DATA_FILES = {
    "USER_PATH": "user.json",
    "WORKSPACE_PATH": "workspace.json",
    "FSVAULT_PATH": "vault.properties",
}

# The settings run_sindit.py requires, for a GraphDB and an API on this
# machine. The API listens on the loopback interface only.
DEFAULTS = {
    "FAST_API_HOST": "127.0.0.1",
    "FAST_API_PORT": "9017",
    "GRAPHDB_HOST": "localhost",
    "GRAPHDB_PORT": "7200",
    "GRPAPHDB_REPOSITORY": "SINDIT",
    "GRAPHDB_USERNAME": "",
    "GRAPHDB_PASSWORD": "",
    # Used only with USE_KEYCLOAK (the realm and client of keycloak/).
    "KEYCLOAK_REALM": "sindit",
    "KEYCLOAK_CLIENT_ID": "sindit",
    "LOG_LEVEL": "INFO",
}

USAGE_ERROR = 2


class NoDataFolder(ValueError):
    """A file of the backend has no absolute path and no data folder is named."""


class UnsafeDataFolder(ValueError):
    """Another user owns the data folder or can write to it, so they could
    replace the accounts or vault files in it, whatever the files' own modes."""


def configure(data_dir: str | None, environ=os.environ) -> None:
    """Fill in the defaults and the data files' paths in *environ*. Creates the
    data folder (mode 0700) if it does not exist, and refuses one that another
    user owns or can write to."""
    for key, value in DEFAULTS.items():
        environ.setdefault(key, value)
    unplaced = [key for key in DATA_FILES if not os.path.isabs(environ.get(key) or "")]
    if not unplaced:
        return
    if not data_dir:
        raise NoDataFolder(
            "Name a data folder for the backend's files (accounts, workspaces, "
            f"the file vault): --data-dir <folder> or {DATA_DIR_VARIABLE}. "
            f"Without one, {', '.join(unplaced)} must be absolute paths."
        )
    data_dir = os.path.abspath(os.path.expanduser(data_dir))
    os.makedirs(data_dir, mode=0o700, exist_ok=True)
    if os.name == "posix":
        folder = os.stat(data_dir)
        if folder.st_uid != os.geteuid() or folder.st_mode & 0o022:
            raise UnsafeDataFolder(
                "The data folder must be yours, and other users must not be "
                "able to write to it (chown it to you, chmod 700) before the "
                "backend starts."
            )
    for key in unplaced:
        environ[key] = os.path.join(data_dir, environ.get(key) or DATA_FILES[key])


def _version() -> str:
    try:
        return version("sindit")
    except PackageNotFoundError:
        return "unknown"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sindit",
        description=(
            "Start the SINDIT backend. Its settings come from environment "
            "variables (docs/install.md, 'The Python package (PyPI)')."
        ),
    )
    parser.add_argument(
        "--data-dir",
        default=os.environ.get(DATA_DIR_VARIABLE),
        help=(
            "folder of the accounts, workspaces and file vault (created if "
            f"missing; default: {DATA_DIR_VARIABLE})"
        ),
    )
    parser.add_argument("--version", action="version", version=_version())
    args = parser.parse_args(argv)
    try:
        configure(args.data_dir)
    except (NoDataFolder, UnsafeDataFolder, OSError) as e:
        message = (
            f"The data folder cannot be created ({type(e).__name__})."
            if isinstance(e, OSError)
            else str(e)
        )
        print(f"sindit: {message}", file=sys.stderr)
        return USAGE_ERROR

    from sindit.run_sindit import serve, set_log_level

    set_log_level()
    serve()
    return 0


if __name__ == "__main__":
    sys.exit(main())
