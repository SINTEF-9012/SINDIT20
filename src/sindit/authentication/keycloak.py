import json
import threading

from fastapi import HTTPException, status
from keycloak.exceptions import KeycloakAuthenticationError

from keycloak import KeycloakOpenID

from sindit.authentication.authentication_service import AuthService
from sindit.authentication.models import Token, User
from sindit.util.environment_and_configuration import get_environment_variable
from sindit.util.log import logger


class KeycloakAuthService(AuthService):
    def __init__(self):
        self._settings = dict(
            server_url=get_environment_variable("KEYCLOAK_SERVER_URL"),
            client_id=get_environment_variable("KEYCLOAK_CLIENT_ID"),
            realm_name=get_environment_variable("KEYCLOAK_REALM"),
            client_secret_key=get_environment_variable("KEYCLOAK_CLIENT_SECRET"),
        )
        self._local = threading.local()

    def _client(self) -> KeycloakOpenID:
        """This thread's Keycloak client. ``KeycloakOpenID`` sets the caller's
        bearer token on its shared connection headers during ``userinfo``, so
        requests in other worker threads must not use the same client
        (BE-24: authentication runs in the thread pool)."""
        client = getattr(self._local, "client", None)
        if client is None:
            client = self._local.client = KeycloakOpenID(**self._settings)
        return client

    def create_access_token(self, username: str, password: str) -> Token:
        """
        Authenticate the user using Keycloak and return an access token.
        """
        try:
            answer = self._client().token(username, password)
        except Exception as e:
            raise _keycloak_error(e, "Login", "Incorrect username or password")
        return _token(answer, "Login")

    def refresh_access_token(self, refresh_token: str) -> Token:
        """A new token pair from Keycloak for *refresh_token* (X-03): 401 if
        Keycloak refuses it (expired, revoked, already used with rotation),
        503 if Keycloak is not available."""
        try:
            answer = self._client().refresh_token(refresh_token)
        except Exception as e:
            raise _keycloak_error(e, "Token refresh", REFRESH_REFUSED)
        # The client replaces the spent token with this answer's: without
        # one it could not refresh again.
        return _token(answer, "Token refresh", refresh_required=True)

    def logout(self, refresh_token: str) -> None:
        """End the Keycloak session of *refresh_token*. A token Keycloak
        refuses (the session has ended already) is not an error; Keycloak
        not available is (503)."""
        try:
            self._client().logout(refresh_token)
        except Exception as e:
            error = _keycloak_error(e, "Logout", REFRESH_REFUSED)
            if error.status_code != status.HTTP_401_UNAUTHORIZED:
                raise error

    def verify_token(self, token: str) -> User:
        """
        Verify the given token and return user information.
        """
        try:
            user_info = self._client().userinfo(token)
        except Exception as e:
            raise _keycloak_error(e, "Token check", "Could not validate credentials")
        try:
            username = user_info["preferred_username"]
            if not isinstance(username, str) or not username.strip():
                raise ValueError("no username")
            return User(
                username=username,
                email=user_info.get("email"),
                full_name=user_info.get("name"),
            )
        except (KeyError, TypeError, AttributeError, ValueError):
            # Keycloak accepted the token but answered without a usable
            # username: its configuration (client scopes), not the token.
            logger.error("Token check failed: Keycloak answered without a username")
            raise _unavailable()


UNAVAILABLE = "The authentication service is not available"
REFRESH_REFUSED = "Invalid or expired refresh token"


def _seconds(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _token(answer, what: str, refresh_required: bool = False) -> Token:
    """The ``Token`` of Keycloak's token answer, with its refresh token and
    lifetimes passed through (X-03); 503 if the answer has no access token,
    or no refresh token when *refresh_required*."""
    try:
        access_token = answer["access_token"]
        if not isinstance(access_token, str) or not access_token:
            raise ValueError("no access token")
        refresh_token = answer.get("refresh_token")
        if refresh_required and not (
            isinstance(refresh_token, str) and refresh_token.strip()
        ):
            raise ValueError("no refresh token")
        return Token(
            access_token=access_token,
            token_type="bearer",
            refresh_token=(
                refresh_token
                if isinstance(refresh_token, str) and refresh_token.strip()
                else None
            ),
            expires_in=_seconds(answer.get("expires_in")),
            refresh_expires_in=_seconds(answer.get("refresh_expires_in")),
        )
    except (KeyError, TypeError, AttributeError, ValueError):
        logger.error("%s failed: Keycloak answered without the tokens", what)
        raise _unavailable()


def _refused(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


def _unavailable() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=UNAVAILABLE
    )


# OAuth error codes (RFC 6749, 5.2) that refuse the backend's client, not the
# user's credentials or token: the backend's configuration is at fault.
_CLIENT_ERRORS = frozenset(
    {"invalid_client", "unauthorized_client", "unsupported_grant_type", "invalid_scope"}
)


def _oauth_error(error: Exception) -> str | None:
    """The OAuth ``error`` code of Keycloak's answer, if it has one."""
    body = getattr(error, "response_body", None)
    try:
        code = json.loads(body).get("error")
    except (TypeError, ValueError, AttributeError):
        return None
    return code if isinstance(code, str) else None


def _keycloak_error(error: Exception, what: str, refused: str) -> HTTPException:
    """The answer when Keycloak did not accept or answer a call (BE-33).

    Keycloak refusing the user's credentials or token (HTTP 400, 401 or 403):
    401 with ``refused``. Keycloak refusing the backend's client
    (``invalid_client`` ...), not reachable, failing (5xx) or answering in an
    unexpected way: 503, so a client does not take an outage or a server
    misconfiguration for a logout. Neither the username nor Keycloak's text
    is logged or sent."""
    code = getattr(error, "response_code", None)
    oauth_error = _oauth_error(error)
    if oauth_error in _CLIENT_ERRORS:
        logger.error("%s failed: Keycloak refused the backend's client", what)
        return _unavailable()
    if isinstance(error, KeycloakAuthenticationError) or code in (400, 401, 403):
        logger.info("%s refused by Keycloak (HTTP %s)", what, code)
        return _refused(refused)
    reason = f"HTTP {code}" if code is not None else type(error).__name__
    logger.error("%s failed: Keycloak is not available (%s)", what, reason)
    return _unavailable()
