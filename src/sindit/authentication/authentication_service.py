from sindit.authentication.models import User, Token


class AuthService:
    def create_access_token(self, username: str, password: str) -> Token:
        pass

    def verify_token(self, token: str) -> User:
        pass

    def refresh_access_token(self, refresh_token: str) -> Token:
        """A new token pair for a valid *refresh_token*; 401 otherwise."""
        raise NotImplementedError

    def logout(self, refresh_token: str) -> None:
        """End the sign-in *refresh_token* belongs to. A token that is not
        valid (any more) is not an error."""
        raise NotImplementedError
