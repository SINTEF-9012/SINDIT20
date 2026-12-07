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

        except (KeycloakAuthenticationError, Exception) as e:
            logger.error("Authentication failed for user '%s': %s", username, e)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication failed: " + str(e),
            )

    def verify_token(self, token: str) -> User:
        """
        Verify the given token and return user information.
        """
        try:
            user_info = self._client().userinfo(token)
            # print(user_info)
            if not user_info:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token"
                )
            return User(
                username=user_info["preferred_username"],
                email=user_info.get("email"),
                full_name=user_info.get("name"),
            )
        except (KeycloakAuthenticationError, Exception) as e:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Could not validate credentials: " + str(e),
            )
