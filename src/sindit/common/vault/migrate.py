"""Move users' secrets between the file vault and HashiCorp Vault
(``setup.sh --vault`` and ``--file-vault``; B9.8b, decisions 56 to 58).

setup.sh stops the backend and runs this in a one-off backend container, the
backend's Vault token on standard input (never a command line or a file):

    python /app/sindit/common/vault/migrate.py to-hashicorp|to-files < token

The file vault is ``FSVAULT_PATH`` (the global vault, with the token signing
key ``SECRET_KEY``) and ``<stem>_<username><suffix>`` next to it (one per
user); HashiCorp Vault is ``HASHICORP_URL``, KV version 2 mount ``secret``:
global secrets at the top, a user's under ``<username>/``, as the backend
keeps them.

The target ends up with exactly the source's secrets (decision 58): secrets
it has that the source has not are deleted (in Vault, every version; a
user's file vault without secrets is left empty). Then every secret is read
back from the target and compared, and the target's listing must match the
source's. Only then does this exit 0, and setup.sh switches the backend's
store. The source is not changed.

Exit status: 0 done; 1 refused (a key that the other store cannot hold, or
the read-back differs), nothing switched; 2 a store cannot be read or
written, or a usage error. Output and errors name counts and error types,
never a path, a username or a value.
"""

import io
import os
import sys

import hvac
from jproperties import Properties

from sindit.common.vault.vault import (
    HashiCorpVault,
    InvalidSecretPath,
    _check_segment,
    check_secret_path,
    check_vault_owner,
)
from sindit.util.private_file import read_private_file, write_private_file

REFUSED = 1
FAILED = 2

# A store's secrets: owner (None: the global vault) to path to value.
Secrets = dict[str | None, dict[str, str]]


class Unmappable(Exception):
    """Keys the target store cannot hold (the message has the count)."""


class Mismatch(Exception):
    """The target does not hold what was written (the message says how)."""


# ---- the file vault -------------------------------------------------------


class FileStore:
    """The global file vault at *vault_path* and the users' files next to it."""

    def __init__(self, vault_path: str):
        self.global_path = vault_path
        self.folder = os.path.dirname(vault_path) or "."
        self.stem, self.suffix = os.path.splitext(os.path.basename(vault_path))

    def user_path(self, owner: str) -> str:
        return os.path.join(self.folder, f"{self.stem}_{owner}{self.suffix}")

    def owner_files(self) -> dict[str, str]:
        """The users' files: owner name to path (also names that cannot
        name a vault)."""
        prefix, files = f"{self.stem}_", {}
        for name in os.listdir(self.folder):
            if name.startswith(prefix) and name.endswith(self.suffix):
                owner = name[len(prefix) : len(name) - len(self.suffix)]
                if owner:
                    files[owner] = os.path.join(self.folder, name)
        return files

    @staticmethod
    def _load(path: str) -> dict[str, str]:
        if not os.path.exists(path):
            return {}
        props = Properties()
        props.load(read_private_file(path, log_name="a vault file"), "utf-8")
        return {key: props[key].data for key in props.keys()}

    @staticmethod
    def _store(path: str, values: dict[str, str]) -> None:
        props = Properties()
        for key in sorted(values):
            props[key] = values[key]
        out = io.BytesIO()
        props.store(out, encoding="utf-8")
        write_private_file(path, out.getvalue())

    def read(self) -> Secrets:
        secrets: Secrets = {None: self._load(self.global_path)}
        for owner, path in self.owner_files().items():
            secrets[owner] = self._load(path)
        return secrets

    def mirror(self, source: Secrets) -> int:
        """Write *source* so that the files hold exactly it; return how many
        secrets the files had that *source* has not (deleted)."""
        current = self.read()
        foreign = [o for o in current if o is not None and not _valid_owner(o)]
        if foreign:
            raise Unmappable(
                f"{len(foreign)} file(s) of the file vault are named after no "
                "valid username, so it cannot be made to match (docs/install.md, "
                "Secrets)"
            )
        deleted = 0
        for owner in set(source) | set(current):
            wanted = source.get(owner, {})
            had = current.get(owner, {})
            deleted += len(set(had) - set(wanted))
            path = self.global_path if owner is None else self.user_path(owner)
            if had != wanted or not os.path.exists(path):
                self._store(path, wanted)
        return deleted


# ---- HashiCorp Vault --------------------------------------------------------


class VaultStore:
    """The KV version 2 mount ``secret`` as the backend uses it."""

    def __init__(self, url: str, token: str):
        self.vault = HashiCorpVault(url, token)
        self.kv = self.vault.client.secrets.kv.v2

    def _list(self, path: str) -> list[str]:
        try:
            return self.kv.list_secrets(path=path)["data"]["keys"]
        except hvac.exceptions.InvalidPath:
            return []

    def paths(self) -> tuple[list[str], int]:
        """Every secret path in the mount, and how many listed names are not
        valid path segments (they cannot be moved)."""
        paths, folders, invalid = [], [""], 0
        while folders:
            folder = folders.pop()
            for key in self._list(folder):
                is_folder = key.endswith("/")
                name = key[:-1] if is_folder else key
                try:
                    _check_segment(name, "A listed name")
                except InvalidSecretPath:
                    invalid += 1
                    continue
                if is_folder:
                    folders.append(f"{folder}{name}/")
                else:
                    paths.append(folder + name)
        return paths, invalid

    def read(self) -> tuple[Secrets, int]:
        """The secrets (global: top-level paths; a user's: under its
        folder), and how many cannot be moved to the file vault."""
        paths, unmappable = self.paths()
        secrets: Secrets = {None: {}}
        for path in paths:
            value = self.vault.resolveSecret(path)
            if value is None:
                continue  # Only deleted versions left: no secret.
            owner, _, rest = path.partition("/")
            if not rest:
                secrets[None][path] = value
            elif _valid_owner(owner):
                secrets.setdefault(owner, {})[rest] = value
            else:
                unmappable += 1
        return secrets, unmappable

    def mirror(self, source: Secrets) -> int:
        """Write *source* so that Vault holds exactly it; return how many
        secrets Vault had that *source* has not (deleted, every version)."""
        wanted = _flatten(source)
        _, invalid = self.paths()
        if invalid:
            raise Unmappable(
                f"{invalid} name(s) in HashiCorp Vault are no valid path segment, "
                "so it cannot be made to match (docs/install.md, Secrets)"
            )
        for path, value in wanted.items():
            if self.vault.resolveSecret(path) != value:
                self.vault.storeSecret(path, value)
        paths, _ = self.paths()
        extra = [path for path in paths if path not in wanted]
        for path in extra:
            self.kv.delete_metadata_and_all_versions(path=path)
        return len(extra)

    def holds_exactly(self, source: Secrets) -> bool:
        """Whether Vault lists exactly the paths of *source* (also none only
        deleted, and none of an invalid name) with its values."""
        wanted = _flatten(source)
        paths, invalid = self.paths()
        if invalid or sorted(paths) != sorted(wanted):
            return False
        return all(self.vault.resolveSecret(p) == v for p, v in wanted.items())


# ---- moving ----------------------------------------------------------------


def _valid_owner(owner: str) -> bool:
    try:
        check_vault_owner(owner)
    except InvalidSecretPath:
        return False
    return True


def _flatten(secrets: Secrets) -> dict[str, str]:
    """Vault paths: a global secret at its path, a user's under its name."""
    flat = {}
    for owner, values in secrets.items():
        for path, value in values.items():
            flat[path if owner is None else f"{owner}/{path}"] = value
    return flat


def check_for_vault(secrets: Secrets) -> None:
    """Raise :class:`Unmappable` unless HashiCorp Vault can hold every key:
    a valid path, a global one a single segment (a deeper one would read
    back as a user's), a valid owner name."""
    bad = 0
    for owner, values in secrets.items():
        if owner is not None and not _valid_owner(owner):
            bad += len(values) or 1
            continue
        for path in values:
            try:
                check_secret_path(path)
            except InvalidSecretPath:
                bad += 1
                continue
            if owner is None and "/" in path:
                bad += 1
    if bad:
        raise Unmappable(
            f"{bad} secret(s) or vault file(s) of the file vault have a path or "
            "username HashiCorp Vault cannot hold (docs/install.md, Secrets)"
        )


def _nonempty(secrets: Secrets) -> Secrets:
    return {owner: values for owner, values in secrets.items() if values}


def to_hashicorp(files: FileStore, vault: VaultStore) -> tuple[int, int]:
    source = files.read()
    check_for_vault(source)
    deleted = vault.mirror(source)
    if not vault.holds_exactly(source):
        raise Mismatch("HashiCorp Vault does not hold exactly the file vault's secrets")
    return len(_flatten(source)), deleted


def to_files(vault: VaultStore, files: FileStore) -> tuple[int, int]:
    source, unmappable = vault.read()
    if unmappable:
        raise Unmappable(
            f"{unmappable} secret(s) in HashiCorp Vault have a path the file "
            "vault cannot hold (docs/install.md, Secrets)"
        )
    deleted = files.mirror(source)
    if _nonempty(files.read()) != _nonempty(source):
        raise Mismatch("The file vault does not hold exactly HashiCorp Vault's secrets")
    return len(_flatten(source)), deleted


def main(argv: list[str], stdin=sys.stdin) -> int:
    vault_path = os.environ.get("FSVAULT_PATH", "")
    url = os.environ.get("HASHICORP_URL", "")
    if (
        len(argv) != 1
        or argv[0] not in ("to-hashicorp", "to-files")
        or not (vault_path and url)
    ):
        print(
            "Usage: FSVAULT_PATH=<file> HASHICORP_URL=<url> migrate.py "
            "to-hashicorp|to-files < token",
            file=sys.stderr,
        )
        return FAILED
    token = stdin.readline().strip()
    if not token:
        print("No HashiCorp Vault token on standard input.", file=sys.stderr)
        return FAILED
    files, vault = FileStore(vault_path), VaultStore(url, token)
    try:
        if argv[0] == "to-hashicorp":
            moved, deleted = to_hashicorp(files, vault)
            target = "HashiCorp Vault"
        else:
            moved, deleted = to_files(vault, files)
            target = "the file vault"
    except (Unmappable, Mismatch) as e:
        print(f"Nothing switched: {e}.", file=sys.stderr)
        return REFUSED
    except Exception as e:  # noqa: BLE001 - files, hvac and requests raise various
        # Never the exception's text: it could quote a path, a URL or a value.
        print(
            f"Nothing switched: a vault could not be read or written "
            f"({type(e).__name__}).",
            file=sys.stderr,
        )
        return FAILED
    print(
        f"Copied {moved} secret(s) to {target} and read each back; deleted "
        f"{deleted} it held that the source does not."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
