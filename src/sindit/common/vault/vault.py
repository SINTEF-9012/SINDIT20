import io
import logging
import os
import threading
import time
import unicodedata
from urllib.parse import unquote

import hvac
from jproperties import Properties, PropertyError
from sindit.util.log import account_ref, log_error, logger, redact_url
from sindit.util.runtime_registry import KeyLocks
from sindit.util.private_file import (
    NotDurableError,
    read_private_file,
    write_private_file,
)


class InvalidSecretPath(ValueError):
    """A secret path or vault owner name breaks the path rules of
    :func:`check_secret_path`. The message gives the reason, not the path."""


# Percent-decoding passes tried on a segment (one more than any accepted
# segment needs), so checking a segment is linear in its length.
_MAX_PERCENT_DECODES = 3


def _check_segment(segment: str, what: str) -> None:
    if segment == "":
        raise InvalidSecretPath(f"{what} has an empty segment")
    if any(unicodedata.category(c) == "Cc" for c in segment):
        raise InvalidSecretPath(f"{what} contains a control character")
    if "\\" in segment:
        raise InvalidSecretPath(f"{what} contains a backslash")
    # hvac percent-encodes '%', so an encoded segment reaches HashiCorp Vault
    # literally; it is rejected anyway, in case a proxy decodes it once more.
    # Decoding is bounded: a segment still changing after that is rejected.
    decoded = segment
    for _ in range(_MAX_PERCENT_DECODES):
        previous, decoded = decoded, unquote(decoded)
        if decoded == previous:
            break
    else:
        raise InvalidSecretPath(f"{what} is percent-encoded too many times")
    if decoded in (".", ".."):
        raise InvalidSecretPath(f"{what} has a '.' or '..' segment")
    if "/" in decoded or "\\" in decoded:
        raise InvalidSecretPath(f"{what} has an encoded '/' or backslash")
    if any(unicodedata.category(c) == "Cc" for c in decoded):
        raise InvalidSecretPath(f"{what} contains an encoded control character")


def check_secret_path(path) -> str:
    """Return *path* if it is a usable secret path, else raise
    :class:`InvalidSecretPath`.

    A secret path is one or more segments separated by ``/``. It must not be
    absolute or end with ``/``, and no segment may be empty, ``.`` or ``..``
    (also percent-encoded), or contain a backslash or a control character.
    HashiCorp Vault paths are built from it (BE-16): ``..`` would leave the
    user's prefix, and empty or ``.`` segments are normalised away on the way.
    """
    if not isinstance(path, str):
        raise InvalidSecretPath("A secret path must be text")
    for segment in path.split("/"):
        _check_segment(segment, "The secret path")
    return path


def check_vault_owner(username) -> str:
    """Return *username* if it can name a user's vault: a single path
    segment under the rules of :func:`check_secret_path`, so that one user's
    vault never lies inside another's."""
    if not isinstance(username, str):
        raise InvalidSecretPath("A vault owner name must be text")
    _check_segment(username, "The vault owner name")
    if "/" in username:
        raise InvalidSecretPath("The vault owner name contains '/'")
    return username


class SecretNotFound(LookupError):
    """No secret is stored at the path a delete names (B6.13, decision 41).
    The message names neither the path nor the vault's owner."""

    def __init__(self):
        super().__init__("No secret is stored at this path")


class SecretExists(Exception):
    """A create-only store found a secret at the path (B8.1). The message
    names neither the path nor the vault's owner."""

    def __init__(self):
        super().__init__("A secret is already stored at this path")


# What KV v2 answers (400) when a check-and-set write does not match.
_CAS_MISMATCH = "check-and-set parameter did not match the current version"


def _is_cas_mismatch(error: "hvac.exceptions.InvalidRequest") -> bool:
    errors = error.errors
    if isinstance(errors, str):
        errors = [errors]
    return any(_CAS_MISMATCH in str(message) for message in errors or ())


class VaultFileError(RuntimeError):
    """A file vault exists but cannot be read or parsed.

    Raised when the vault is opened, instead of starting with an empty vault
    whose next save would overwrite every stored secret (BE-28). The message
    names the file and the kind of error, never its content."""

    def __init__(self, path: str, error: BaseException):
        where = getattr(error, "line_number", None)
        detail = type(error).__name__ + (f" at line {where}" if where else "")
        super().__init__(
            f"The vault file {path} cannot be read ({detail}). It was left "
            "unchanged: repair it or restore it from a backup, then restart."
        )
        self.path = path


# How long the backend waits at startup for HashiCorp Vault to be unsealed
# (B9.8b): 60 checks 5 s apart, about 5 minutes.
UNSEAL_WAIT_ATTEMPTS = 60
UNSEAL_WAIT_DELAY = 5.0


def wait_until_unsealed(
    client,
    attempts: int = UNSEAL_WAIT_ATTEMPTS,
    delay: float = UNSEAL_WAIT_DELAY,
    sleep=time.sleep,
) -> None:
    """Wait until the HashiCorp Vault of *client* (an ``hvac.Client``) answers
    that it is unsealed (``sys/seal-status``, no token needed), checking up to
    *attempts* times *delay* seconds apart. Called before the API starts, so
    that the connections, dataspaces and signing key read at startup find
    their secrets also when Docker starts the backend before Vault is
    unsealed (after a reboot). Stops the process (exit status 1) when Vault
    stays sealed or unreachable (B9.8b)."""
    error = None
    for attempt in range(1, attempts + 1):
        try:
            sealed = client.sys.is_sealed()
        except Exception as e:  # noqa: BLE001 - any failure to reach Vault
            error = e
        else:
            error = None
            if not sealed:
                if attempt > 1:
                    logger.info("HashiCorp Vault is unsealed.")
                return
        if attempt == 1:
            logger.info(
                "Waiting for HashiCorp Vault to be unsealed (up to %d checks, "
                "%g s apart)...",
                attempts,
                delay,
            )
        if attempt < attempts:
            sleep(delay)
    if error is not None:
        log_error(
            "Startup stopped: HashiCorp Vault cannot be reached",
            error,
            level=logging.CRITICAL,
        )
    else:
        logger.critical("Startup stopped: HashiCorp Vault is still sealed")
    raise SystemExit(1)


class Vault:
    """
    Interface for a vault service
    """

    def resolveSecret(self, secretPath) -> str:
        """
        Resolve a secret from the vault
        :param secretPath: The path to the secret
        :return: The secret value, None if the secret was not found
        """
        pass

    def storeSecret(self, secretPath, secretValue, create_only=False) -> bool:
        """
        Store a secret in the vault
        :param secretPath: The path to the secret
        :param secretValue: The value of the secret
        :param create_only: Store only if nothing is stored at the path; the
            check and the write are one step (B8.1)
        :return: True if the secret was stored successfully, False otherwise
        :raises SecretExists: with *create_only*, if a secret is stored there
        """
        pass

    def deleteSecret(self, secretPath) -> bool:
        """
        Delete a secret from the vault
        :param secretPath: The path to the secret
        :return: True if the secret was deleted
        :raises SecretNotFound: if nothing is stored at the path
        """
        pass

    def listSecretPaths(self):
        """
        List all secret paths in the vault
        :return: A list of secret paths
        """
        pass


class FsVault(Vault):
    """
    Implements a vault backed by a properties file.

    New secrets must have a valid path (:func:`check_secret_path`), as in
    HashiCorp Vault. Reading and deleting look the key up literally, so
    secrets stored before the path rules stay reachable; keys are never
    turned into file paths.

    The file is replaced atomically on every change and is readable by its
    owner only (mode 0600); a wider mode is tightened when the file is
    opened. A file that cannot be read or parsed raises
    :class:`VaultFileError` instead of being treated as empty. A change
    that cannot be saved is undone in memory as well.
    """

    def __init__(self, vaultPath, log_name: str | None = None):
        self.vaultPath = vaultPath
        # How the log names this vault: a user's vault path holds the
        # username, so a user's vault is named by account_ref (B6.2).
        self._log_name = log_name or f"vault from {vaultPath}"
        configs = Properties()
        try:
            content = read_private_file(vaultPath, log_name=self._log_name)
        except FileNotFoundError:
            write_private_file(vaultPath, b"")  # Create an empty file
            content = b""
        except OSError as exc:
            raise VaultFileError(vaultPath, exc) from None
        try:
            configs.load(content, "utf-8")
        except (UnicodeError, PropertyError, EOFError, ValueError) as exc:
            raise VaultFileError(vaultPath, exc) from None
        self.configs = configs
        # Routes read and change the vault from different threads (the
        # listing route runs in FastAPI's thread pool): one lock for all.
        self._lock = threading.Lock()
        logger.info("Loaded %s", self._log_name)

    def _save(self) -> None:
        """Write the vault file atomically, owner-only (BE-28, BE-30)."""
        out = io.BytesIO()
        self.configs.store(out, encoding="utf-8")
        write_private_file(self.vaultPath, out.getvalue())

    def _restore(self, secretPath, previous) -> None:
        """Undo a change that could not be saved."""
        if previous is None:
            if secretPath in self.configs:
                del self.configs[secretPath]
        else:
            self.configs[secretPath] = (previous.data, previous.meta)

    def resolveSecret(self, secretPath) -> str:
        with self._lock:
            secret = self.configs.get(secretPath)
        return secret.data if secret else None

    def storeSecret(self, secretPath, secretValue, create_only=False) -> bool:
        check_secret_path(secretPath)
        with self._lock:
            previous = self.configs.get(secretPath)
            if create_only and previous is not None:
                raise SecretExists()
            self.configs[secretPath] = secretValue
            try:
                self._save()
            except NotDurableError:
                raise  # Saved, but maybe not flushed: memory matches the file.
            except BaseException:
                self._restore(secretPath, previous)
                raise
        return True

    def deleteSecret(self, secretPath) -> bool:
        with self._lock:
            previous = self.configs.get(secretPath)
            if previous is None:
                raise SecretNotFound()
            del self.configs[secretPath]
            try:
                self._save()
            except NotDurableError:
                raise  # Saved, but maybe not flushed: memory matches the file.
            except BaseException:
                self._restore(secretPath, previous)
                raise
        return True

    def listSecretPaths(self):
        with self._lock:
            return list(self.configs.keys())


# Warning: This implementation is not tested against a running Vault.
class HashiCorpVault(Vault):
    """
    Implements a vault backed by HashiCorp Vault (KV version 2).

    Every path is checked with :func:`check_secret_path` before a request is
    made. Warning: This implementation is not tested against a running Vault.
    """

    def __init__(self, vaultUrl, token):
        self.vaultUrl = vaultUrl
        self.token = token
        self.client = hvac.Client(url=vaultUrl, token=token)
        # A delete's check and delete of one path run one at a time, so of
        # two deletes of a secret one answers "not found" (decision 41).
        self._delete_locks = KeyLocks()
        # Without user info, query and fragment: the URL may carry a proxy's
        # credentials (B6.2).
        logger.info("Connected to HashiCorp Vault at %s", redact_url(vaultUrl))

    def resolveSecret(self, secretPath) -> str:
        check_secret_path(secretPath)
        try:
            response = self.client.secrets.kv.v2.read_secret_version(
                path=secretPath, raise_on_deleted_version=True
            )
        except hvac.exceptions.InvalidPath:
            # Nothing stored at this path.
            return None
        return response["data"]["data"]["value"]

    def storeSecret(self, secretPath, secretValue, create_only=False) -> bool:
        """With *create_only*, a check-and-set write with ``cas=0``: KV
        refuses it once a version has been written at the path (also one only
        soft-deleted, which LIST still shows), so the check and the write are
        one step in Vault, for every backend process (B8.1)."""
        check_secret_path(secretPath)
        options = {"cas": 0} if create_only else {}
        try:
            self.client.secrets.kv.v2.create_or_update_secret(
                path=secretPath, secret=dict(value=secretValue), **options
            )
        except hvac.exceptions.InvalidRequest as error:
            if create_only and _is_cas_mismatch(error):
                raise SecretExists() from None
            raise
        return True

    def deleteSecret(self, secretPath) -> bool:
        """Delete every version and the metadata of *secretPath*; a path
        without metadata (what LIST shows) raises :class:`SecretNotFound`,
        as in the file vault, since KV deletes a missing path without error.
        Deletes of one path by this process run one at a time; other backend
        processes are not covered (one backend process per repository)."""
        check_secret_path(secretPath)
        kv = self.client.secrets.kv.v2
        with self._delete_locks.hold(secretPath):
            try:
                kv.read_secret_metadata(path=secretPath)
            except hvac.exceptions.InvalidPath:
                raise SecretNotFound() from None
            kv.delete_metadata_and_all_versions(path=secretPath)
        return True

    def listSecretPaths(self):
        """The keys at the top of the mount (folders end with ``/``)."""
        try:
            response = self.client.secrets.kv.v2.list_secrets(path="")
            return response["data"]["keys"]
        except hvac.exceptions.InvalidPath:
            return []

    def listSecretPathsUnder(self, prefix: str) -> list[str]:
        """Return the secret paths under the folder *prefix*, relative to it,
        sorted.

        A KV LIST returns one level only, with folders ending in ``/``, so
        folders are listed in turn. A returned name that is not a valid path
        segment (stored by other means) is skipped: such a folder is not
        listed and such a secret is not returned, since it could not be read.
        """
        check_secret_path(prefix)
        paths, folders, skipped = [], [""], 0
        while folders:
            folder = folders.pop()
            try:
                response = self.client.secrets.kv.v2.list_secrets(
                    path=f"{prefix}/{folder}"
                )
            except hvac.exceptions.InvalidPath:
                # Nothing under this folder (any more).
                continue
            for key in response["data"]["keys"]:
                is_folder = key.endswith("/")
                name = key[:-1] if is_folder else key
                try:
                    _check_segment(name, "A listed name")
                except InvalidSecretPath:
                    skipped += 1
                    continue
                if is_folder:
                    folders.append(f"{folder}{name}/")
                else:
                    paths.append(folder + name)
        if skipped:
            logger.warning(
                "Skipped %d listed vault names that are not valid path segments",
                skipped,
            )
        return sorted(paths)


class UserScopedHashiCorpVault(Vault):
    """Wraps a HashiCorpVault and transparently prefixes all paths with the username.

    This ensures secrets stored by user ``alice`` at path ``myConn/pass``
    live under ``alice/myConn/pass`` in HashiCorp Vault, isolated from
    other users. The username must be a single path segment and every path
    is checked (:func:`check_secret_path`) before it is prefixed, so no path
    leaves the user's prefix (BE-16).
    """

    def __init__(self, base_vault: "HashiCorpVault", username: str):
        self._base = base_vault
        self._prefix = check_vault_owner(username)

    def _scoped(self, path: str) -> str:
        return f"{self._prefix}/{check_secret_path(path)}"

    def resolveSecret(self, secretPath) -> str:
        return self._base.resolveSecret(self._scoped(secretPath))

    def storeSecret(self, secretPath, secretValue, create_only=False) -> bool:
        return self._base.storeSecret(
            self._scoped(secretPath), secretValue, create_only=create_only
        )

    def deleteSecret(self, secretPath) -> bool:
        return self._base.deleteSecret(self._scoped(secretPath))

    def listSecretPaths(self):
        """The user's secret paths, relative to the user's prefix (BE-29)."""
        return self._base.listSecretPathsUnder(self._prefix)


class VaultService:
    """Manages a pool of per-user :class:`Vault` instances.

    Subclasses implement :meth:`_create_vault` to build the appropriate vault
    type for a given username.
    """

    def __init__(self):
        self._vaults: dict[str, Vault] = {}
        self._lock = threading.Lock()

    def get_vault(self, username: str) -> Vault:
        """Return (lazily creating) the vault scoped to *username*.

        Raises :class:`InvalidSecretPath` if *username* is not a single path
        segment (:func:`check_vault_owner`)."""
        check_vault_owner(username)
        with self._lock:
            if username not in self._vaults:
                self._vaults[username] = self._create_vault(username)
            return self._vaults[username]

    def _create_vault(self, username: str) -> Vault:
        raise NotImplementedError


class FsVaultService(VaultService):
    """Per-user file-system vault.

    Each user gets their own ``.properties`` file named
    ``<stem>_<username><suffix>`` placed next to the base vault file.
    For example, if the base vault is ``vault.properties`` and the user is
    ``alice``, her vault is stored in ``vault_alice.properties``.
    """

    def __init__(self, vault_path: str):
        super().__init__()
        base_dir = os.path.dirname(vault_path)
        base_name = os.path.basename(vault_path)
        stem, suffix = os.path.splitext(base_name)
        self._base_dir = base_dir
        self._stem = stem
        self._suffix = suffix

    def _create_vault(self, username: str) -> FsVault:
        user_vault_path = os.path.join(
            self._base_dir, f"{self._stem}_{username}{self._suffix}"
        )
        # The path holds the username: the log names the account by its
        # reference only (B6.2).
        return FsVault(
            user_vault_path, log_name=f"user vault of account {account_ref(username)}"
        )


class HashiCorpVaultService(VaultService):
    """Per-user HashiCorp Vault.

    A single :class:`HashiCorpVault` client is shared; each user's secrets
    are transparently prefixed with ``<username>/`` via
    :class:`UserScopedHashiCorpVault`.
    """

    def __init__(self, vault_url: str, token: str):
        super().__init__()
        self._base_vault = HashiCorpVault(vault_url, token)

    def _create_vault(self, username: str) -> UserScopedHashiCorpVault:
        return UserScopedHashiCorpVault(self._base_vault, username)
