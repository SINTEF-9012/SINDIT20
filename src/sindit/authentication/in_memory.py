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
import jwt
import os
from passlib.context import CryptContext
from jwt.exceptions import InvalidTokenError
from hvac.exceptions import InvalidPath
from fastapi import HTTPException, status
import json


# Vault path of the token signing key used when SECRET_KEY is not set.
SECRET_KEY_VAULT_PATH = "SECRET_KEY"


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
        _user_path = get_environment_variable(
            "USER_PATH",
            optional=True,
            default="environment_and_configuration/user.json",
        )
        self.USER_PATH = (
            _user_path if os.path.isabs(_user_path) else os.path.join(_base, _user_path)
        )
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
        # read users from file, create file if it does not exist. The file
        # holds password hashes: it is created with mode 0600, and an existing
        # file readable or writable by others is restricted to its owner.
        if os.path.exists(self.USER_PATH):
            try:
                self.users_db = json.loads(read_private_file(self.USER_PATH))
            except json.JSONDecodeError:
                logger.error("Error decoding JSON from %s", self.USER_PATH)
                self.users_db = {}
        else:
            logger.warning(
                "User file %s does not exist, creating empty file", self.USER_PATH
            )
            write_private_file(self.USER_PATH, b"{}")
            self.users_db = {}

    def verify_password(self, plain_password, hashed_password):
        return self.pwd_context.verify(plain_password, hashed_password)

    def get_password_hash(self, password):
        return self.pwd_context.hash(password)

    def get_user(self, db, username: str):
        if username in db:
            user_dict = db[username]
            return UserInDB(**user_dict)

    # TODO: replace by real database
    def authenticate_user(self, fake_db, username: str, password: str):
        user = self.get_user(fake_db, username)
        if not user:
            return False
        if not self.verify_password(password, user.hashed_password):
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

    def create_access_token(self, username: str, password: str) -> str:
        user = self.authenticate_user(self.users_db, username, password)
        if not user:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Incorrect username or password",
                headers={"WWW-Authenticate": "Bearer"},
            )
        access_token_expires = timedelta(minutes=self.ACCESS_TOKEN_EXPIRE_MINUTES)
        access_token = self.create_token(
            data={"sub": user.username}, expires_delta=access_token_expires
        )
        return Token(access_token=access_token, token_type="bearer")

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
