import os

from sindit.common.vault.vault import (
    FsVault,
    FsVaultService,
    HashiCorpVault,
    HashiCorpVaultService,
    Vault,
    VaultService,
    wait_until_unsealed,
)
from sindit.common.vault.token_renewal import VaultTokenRenewer
from sindit.util.environment_and_configuration import (
    get_environment_variable,
    get_environment_variable_bool,
)
from sindit.util.log import LogSafe, logger

logger.info("Initializing vault ...")

use_hashicorp_vault = get_environment_variable_bool(
    "USE_HASHICORP_VAULT", optional=True, default="false"
)
if not use_hashicorp_vault:
    _vault_path = get_environment_variable("FSVAULT_PATH")
    if not os.path.isabs(_vault_path):
        _vault_path = os.path.join(os.path.dirname(__file__), _vault_path)
    secret_vault: Vault = FsVault(_vault_path)
    vault_service: VaultService = FsVaultService(_vault_path)
    # The file vault has no token (B9.8a).
    token_renewer: VaultTokenRenewer | None = None
else:
    # setting up hashicorp vault
    hashicorp_url = get_environment_variable("HASHICORP_URL")
    hashicorp_token = get_environment_variable("HASHICORP_TOKEN")
    secret_vault: Vault = HashiCorpVault(hashicorp_url, hashicorp_token)
    vault_service: VaultService = HashiCorpVaultService(hashicorp_url, hashicorp_token)
    # One token for both clients: renewing it through one renews it for both.
    # The app starts the renewal at startup and stops it at shutdown (B9.8a).
    token_renewer: VaultTokenRenewer | None = VaultTokenRenewer(secret_vault.client)


def wait_for_vault_at_startup() -> None:
    """With HashiCorp Vault, wait until it is unsealed before the API starts
    (run_sindit.py; exit status 1 if it stays sealed or unreachable). The
    file vault needs no wait (B9.8b)."""
    if use_hashicorp_vault:
        wait_until_unsealed(secret_vault.client)


class VaultOwnerRequired(ValueError):
    """A user's secret was looked up without naming the user.

    Raised instead of falling back to the global vault (``secret_vault``),
    which holds server secrets such as the token signing key (BE-06).
    """


class UnresolvedSecret(LogSafe, LookupError):
    """A secret path set on a user's node has no value in that user's vault,
    or the vault could not be read. Its texts name the path and an error
    type, never a value, so they are logged (``LogSafe``)."""


def get_vault_for_username(username: str | None) -> Vault:
    """Return the vault of *username*.

    There is no fallback: without a username this raises
    :class:`VaultOwnerRequired`. ``secret_vault`` is for server secrets only
    and must never resolve a path that a user supplied.
    """
    return vault_service.get_vault(require_vault_owner(username))


def require_vault_owner(username: str | None) -> str:
    """Return *username*, or raise :class:`VaultOwnerRequired` if it is
    missing or blank. Call it before anything is built for a user's node."""
    if not username or not str(username).strip():
        raise VaultOwnerRequired("A user's vault was requested without a username")
    return username


def resolve_user_secret(username: str | None, path: str | None) -> str | None:
    """Resolve *path* in the vault of *username* only.

    Raises :class:`VaultOwnerRequired` without a username. Returns ``None``
    if no path is set (``None`` or empty), without opening a vault. Any other
    path, whitespace included, is looked up literally; if the user's vault
    cannot be opened or read, has no value for it, or holds an empty value,
    this raises :class:`UnresolvedSecret`, so that callers fail instead of
    connecting without the secret. The error names the path and the error
    type, never the value or the vault's own error text.
    """
    owner = require_vault_owner(username)
    if path is None or str(path) == "":
        return None
    try:
        value = vault_service.get_vault(owner).resolveSecret(str(path))
    except Exception as e:  # noqa: BLE001 - vault backends raise various errors
        raise UnresolvedSecret(
            f"Secret path {str(path)!r} could not be read from the user's vault "
            f"({type(e).__name__})"
        ) from None
    if value is None:
        raise UnresolvedSecret(f"Secret path {str(path)!r} is not in the user's vault")
    if str(value) == "":
        raise UnresolvedSecret(
            f"Secret path {str(path)!r} is empty in the user's vault"
        )
    return value
