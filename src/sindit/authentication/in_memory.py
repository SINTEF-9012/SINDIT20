from datetime import datetime, timedelta, timezone
from sindit.authentication.models import Token, TokenData, User, UserInDB
from sindit.util.log import logger
from sindit.util.private_file import read_private_file, write_private_file
from sindit.common.vault.vault import Vault
from sindit.util.environment_and_configuration import (
    get_environment_variable,
)
import base64
from sindit.authentication.authentication_service import AuthService
from sindit.authentication.workspace_service import graph_name
from sindit.authentication.refresh_tokens import (
    REFRESH_TOKEN_FILE,
    RefreshRefused,
    RefreshStoreError,
    RefreshTokenStore,
)
import jwt
import os
from passlib.context import CryptContext
from jwt.exceptions import InvalidTokenError
from pydantic import ValidationError
from hvac.exceptions import InvalidPath
from fastapi import HTTPException, status
import json


# Vault path of the token signing key used when SECRET_KEY is not set.
SECRET_KEY_VAULT_PATH = "SECRET_KEY"

# The account file of a local run: USER_PATH's default, relative to the package
# (also the value in dev_environment_backend.env). It is not in the repository;
# each developer creates it from user.example.json next to it
# (docs/operations.md, Local account).
DEFAULT_USER_PATH = "environment_and_configuration/user.json"
PACKAGE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEV_USER_PATH = os.path.join(PACKAGE_DIR, DEFAULT_USER_PATH)


def _store_unavailable() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="The sign-in could not be stored; try again",
    )


class UserFileMissingError(RuntimeError):
    """The account file of a local run does not exist."""


def user_file_path() -> str:
    """The account file in-memory authentication reads: ``USER_PATH``, relative
    paths taken from the package folder."""
    path = get_environment_variable(
        "USER_PATH", optional=True, default=DEFAULT_USER_PATH
    )
    return path if os.path.isabs(path) else os.path.join(PACKAGE_DIR, path)


def _is_dev_user_file(path: str) -> bool:
    return os.path.realpath(path) == os.path.realpath(DEV_USER_PATH)


def _names_its_key(key: str, user) -> bool:
    """Whether the account-file entry *user* has *key* as its ``username``.
    Tokens carry the entry's ``username``, so an entry under another key would
    log in as that other account."""
    return isinstance(user, dict) and user.get("username") == key


class SigningKeyError(RuntimeError):
    """The token signing key could not be read from or stored in the vault."""


def _read_stored_signing_key(vault: Vault) -> str | None:
    """Return the stored key, or None if the vault confirms there is none.

    Any other read error stops startup: generating a key then could overwrite
    a valid stored key and invalidate every issued token.
    """
    try:
        return vault.resolveSecret(SECRET_KEY_VAULT_PATH)
    except InvalidPath:
        # HashiCorp Vault raises this for a path that does not exist.
        return None
    except Exception as e:  # noqa: BLE001 - vault implementations raise various
        # Only the error type: the message is not ours to log.
        raise SigningKeyError(
            "Could not read the token signing key from the vault "
            f"({type(e).__name__}). Set SECRET_KEY or make the vault readable."
        ) from None


def load_or_create_signing_key(vault: Vault) -> str:
    """Return the signing key stored in *vault*, or generate and store one.

    Used when ``SECRET_KEY`` is not set, so that tokens stay valid across
    restarts. The key itself is never logged.
    """
    stored_key = _read_stored_signing_key(vault)
    if stored_key:
        logger.info(
            "SECRET_KEY not set; using the token signing key stored in the vault, "
            "path: %s",
            SECRET_KEY_VAULT_PATH,
        )
        return stored_key

    key = base64.urlsafe_b64encode(os.urandom(32)).decode("utf-8")
    if vault.storeSecret(SECRET_KEY_VAULT_PATH, key) is False:
        # Tokens signed with an unsaved key would stop working after a restart.
        raise SigningKeyError(
            "Could not store the generated token signing key in the vault. "
            "Set SECRET_KEY or make the vault writable."
        )
    logger.warning(
        "SECRET_KEY not set; generated a token signing key and stored it in "
        "the vault, path: %s. Set SECRET_KEY to manage the key yourself",
        SECRET_KEY_VAULT_PATH,
    )
    return key


class InMemoryAuthService(AuthService):
    def __init__(self, vault: Vault | None = None):
        self.SECRET_KEY = get_environment_variable(
            "SECRET_KEY", optional=True, default=None
        )
        if not self.SECRET_KEY:
            if vault is None:
                # Imported here so that this module can be imported (and
                # tested) without a configured vault.
                from sindit.initialize_vault import secret_vault

                vault = secret_vault
            self.SECRET_KEY = load_or_create_signing_key(vault)

        self.ALGORITHM = "HS256"
        self.ACCESS_TOKEN_EXPIRE_MINUTES = 30

        self.pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

        _base = os.path.dirname(os.path.dirname(__file__))
        self.USER_PATH = user_file_path()
        _workspace_path = get_environment_variable(
            "WORKSPACE_PATH",
            optional=True,
            default="environment_and_configuration/workspace.json",
        )
        self.WORKSPACE_PATH = (
            _workspace_path
            if os.path.isabs(_workspace_path)
            else os.path.join(_base, _workspace_path)
        )
        # Beside the workspace registry: ./data_sindit with Docker (decision 32).
        self.refresh_tokens = RefreshTokenStore(
            os.path.join(os.path.dirname(self.WORKSPACE_PATH), REFRESH_TOKEN_FILE)
        )
        # read users from file, create file if it does not exist. The file
        # holds password hashes: it is created with mode 0600, and an existing
        # file readable or writable by others is restricted to its owner.
        if os.path.exists(self.USER_PATH):
            try:
                self.users_db = json.loads(read_private_file(self.USER_PATH))
            except json.JSONDecodeError:
                logger.error("Error decoding JSON from %s", self.USER_PATH)
                self.users_db = {}
            self._warn_about_unusable_hashes()
            self._warn_about_graph_name_collisions()
        elif _is_dev_user_file(self.USER_PATH):
            # A local run: the development accounts are no longer in the
            # repository, and an empty file would only make every login fail.
            raise UserFileMissingError(
                f"No account file at {self.USER_PATH}. For a local run, copy "
                "user.example.json in that folder to user.json and put your own "
                "account in it, with a password hash made by "
                "src/sindit/authentication/password_hash.py (docs/operations.md: "
                "'Local account'). Or set USER_PATH to another account file."
            )
        else:
            # A data folder, as with Docker: a new installation starts without
            # accounts (docs/operations.md: 'Add a user').
            logger.warning(
                "User file %s does not exist, creating empty file", self.USER_PATH
            )
            write_private_file(self.USER_PATH, b"{}")
            self.users_db = {}

    def _has_usable_hash(self, user) -> bool:
        """Whether *user* (an entry of the account file, as read) holds a
        complete bcrypt hash. ``identify`` only looks at the prefix, so the
        hash is parsed as well: a truncated one would make passlib raise."""
        hashed = user.get("hashed_password") if isinstance(user, dict) else None
        if not isinstance(hashed, str) or self.pwd_context.identify(hashed) is None:
            return False
        try:
            parsed = self.pwd_context.handler("bcrypt").from_string(hashed)
        except (ValueError, TypeError):
            return False
        # Cost and salt alone (no checksum) also parse.
        return parsed.checksum is not None

    def _warn_about_unusable_hashes(self):
        """Report the accounts that cannot log in because their password hash
        is not a complete bcrypt hash (such as the placeholder of
        user.example.json). Accounts are named by their position in the file,
        not by their username, which may be personal data."""
        if not isinstance(self.users_db, dict):
            return
        for position, (key, user) in enumerate(self.users_db.items(), 1):
            if not _names_its_key(key, user):
                logger.warning(
                    "Account number %d in %s has a username that differs from "
                    "its key in the file (or none) and cannot log in. Make "
                    "both the same (docs/operations.md: 'Add a user')",
                    position,
                    self.USER_PATH,
                )
            elif not self._has_usable_hash(user):
                logger.warning(
                    "Account number %d in %s has no valid password hash and "
                    "cannot log in. Put a hash made by password_hash.py in its "
                    "hashed_password (docs/operations.md: 'Add a user')",
                    position,
                    self.USER_PATH,
                )

    def _warn_about_graph_name_collisions(self):
        """Report accounts whose usernames map to the same workspace graph name
        (BE-13): only the one that uses SINDIT first gets workspaces, the
        others are refused (403). Named by position in the file."""
        if not isinstance(self.users_db, dict):
            return
        positions: dict[str, list[int]] = {}
        for position, username in enumerate(self.users_db, 1):
            positions.setdefault(graph_name(username), []).append(position)
        for shared in positions.values():
            if len(shared) > 1:
                logger.warning(
                    "Accounts number %s in %s have usernames that map to the "
                    "same workspace graph name: only the first of them to use "
                    "SINDIT gets workspaces, the others are refused. Give the "
                    "others different usernames (docs/api.md: 'Usernames and "
                    "workspace graphs')",
                    ", ".join(str(position) for position in shared),
                    self.USER_PATH,
                )

    def verify_password(self, plain_password, hashed_password):
        return self.pwd_context.verify(plain_password, hashed_password)

    def get_password_hash(self, password):
        return self.pwd_context.hash(password)

    def get_user(self, db, username: str):
        """The account stored under *username*; None if there is none or its
        ``username`` differs from the key, which would let a login under one
        name get a token for another."""
        if username in db and _names_its_key(username, db[username]):
            return UserInDB(**db[username])

    # TODO: replace by real database
    def authenticate_user(self, fake_db, username: str, password: str):
        if username not in fake_db or not _names_its_key(username, fake_db[username]):
            return False
        if not self._has_usable_hash(fake_db[username]):
            # No hash, a placeholder or a damaged one: checked on the entry as
            # read, before the model or passlib would raise (500).
            return False
        user = self.get_user(fake_db, username)
        try:
            if not self.verify_password(password, user.hashed_password):
                return False
        except ValueError:
            return False
        if user.disabled:
            # Checked after the password, and refused as a wrong password is:
            # the answer does not tell that the account exists or is disabled
            # (BE-74).
            return False
        return user

    def create_token(self, data: dict, expires_delta: timedelta | None = None):
        to_encode = data.copy()
        if expires_delta is not None:
            if expires_delta:
                expire = datetime.now(timezone.utc) + expires_delta
            else:
                expire = datetime.now(timezone.utc) + timedelta(minutes=15)
            to_encode.update({"exp": expire})
        encoded_jwt = jwt.encode(to_encode, self.SECRET_KEY, algorithm=self.ALGORITHM)
        return encoded_jwt

    def create_access_token(self, username: str, password: str) -> Token:
        user = self.authenticate_user(self.users_db, username, password)
        if not user:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Incorrect username or password",
                headers={"WWW-Authenticate": "Bearer"},
            )
        try:
            refresh = self.refresh_tokens.issue(user.username)
        except RefreshStoreError:
            # The password login still works; the client signs in again when
            # the access token expires.
            refresh = None
        return self._token_pair(user.username, refresh)

    def _token_pair(self, username: str, refresh) -> Token:
        access_token_expires = timedelta(minutes=self.ACCESS_TOKEN_EXPIRE_MINUTES)
        access_token = self.create_token(
            data={"sub": username}, expires_delta=access_token_expires
        )
        return Token(
            access_token=access_token,
            token_type="bearer",
            expires_in=int(access_token_expires.total_seconds()),
            refresh_token=refresh.token if refresh else None,
            refresh_expires_in=refresh.expires_in if refresh else None,
        )

    def _may_sign_in(self, username: str) -> bool:
        """Whether *username* may still get tokens: as for a password login,
        but without the password, the account file (as loaded at startup)
        has the account under its own name, with a usable password hash, and
        not disabled (B4.5)."""
        account = (
            self.users_db.get(username) if isinstance(self.users_db, dict) else None
        )
        if not _names_its_key(username, account) or not self._has_usable_hash(account):
            return False
        try:
            return not UserInDB(**account).disabled
        except ValidationError:
            return False

    def refresh_access_token(self, refresh_token: str) -> Token:
        """Spend *refresh_token* and return a new access and refresh token
        (X-03). 401 for an unknown, expired or spent token or an account that
        may no longer sign in; 503 if the new token cannot be stored."""
        try:
            refresh = self.refresh_tokens.rotate(refresh_token, self._may_sign_in)
        except RefreshRefused:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired refresh token",
                headers={"WWW-Authenticate": "Bearer"},
            )
        except RefreshStoreError:
            raise _store_unavailable()
        return self._token_pair(refresh.username, refresh)

    def logout(self, refresh_token: str) -> None:
        """End the sign-in of *refresh_token*; 503 if that, or an earlier
        revocation, is not stored in the file yet (it holds in this process
        already, and a retry stores it)."""
        try:
            self.refresh_tokens.revoke(refresh_token)
        except RefreshStoreError:
            raise _store_unavailable()

    def verify_token(self, token: str) -> User:
        credentials_exception = HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
        try:
            payload = jwt.decode(token, self.SECRET_KEY, algorithms=[self.ALGORITHM])
            username = payload.get("sub")
            if username is None:
                raise credentials_exception
            token_data = TokenData(username=username)
        except InvalidTokenError:
            raise credentials_exception
        user = self.get_user(self.users_db, username=token_data.username)
        if user is None:
            raise credentials_exception
        return user
