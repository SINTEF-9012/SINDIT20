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

    def create_access_token(self, username: str, password: str) -> str:
        """
        Authenticate the user using Keycloak and return an access token.
        """
        try:
            token = self._client().token(username, password)
            return Token(access_token=token["access_token"], token_type="bearer")
        except Exception as e:
            raise _keycloak_error(e, "Login", "Incorrect username or password")

    def verify_token(self, token: str) -> User:
        """
        Verify the given token and return user information.
        """
        try:
            user_info = self._client().userinfo(token)
        except Exception as e:
            raise _keycloak_error(e, "Token check", "Could not validate credentials")
        try:
            return User(
                username=user_info["preferred_username"],
                email=user_info.get("email"),
                full_name=user_info.get("name"),
            )
        except (KeyError, TypeError, AttributeError, ValueError):
            # No user information for the token (or not a usable one).
            raise _refused("Could not validate credentials")


UNAVAILABLE = "The authentication service is not available"


def _refused(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


def _keycloak_error(error: Exception, what: str, refused: str) -> HTTPException:
    """The answer when Keycloak did not accept or answer a call (BE-33).

    Keycloak refusing the credentials or the token (HTTP 400, 401 or 403):
    401 with ``refused``. Keycloak not reachable, failing (5xx) or answering
    in an unexpected way: 503, so a client does not take an outage for a
    logout. Neither the username nor Keycloak's text is logged or sent."""
    code = getattr(error, "response_code", None)
    if isinstance(error, KeycloakAuthenticationError) or code in (400, 401, 403):
        logger.info("%s refused by Keycloak (HTTP %s)", what, code)
        return _refused(refused)
    reason = f"HTTP {code}" if code is not None else type(error).__name__
    logger.error("%s failed: Keycloak is not available (%s)", what, reason)
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=UNAVAILABLE
    )
