from pydantic import BaseModel, Field


class Token(BaseModel):
    access_token: str
    token_type: str
    # Optional (X-03): clients that read only access_token keep working.
    refresh_token: str | None = None
    expires_in: int | None = None
    refresh_expires_in: int | None = None


class RefreshTokenRequest(BaseModel):
    """The body of POST /token/refresh and /token/logout (documentation: the
    routes read it with ``refresh_token_of_body``): the refresh token goes in
    the body, never in the URL (the access log records URLs)."""

    refresh_token: str = Field(max_length=16384)


class TokenData(BaseModel):
    username: str | None = None


class User(BaseModel):
    username: str
    email: str | None = None
    full_name: str | None = None
    disabled: bool | None = False


class UserInDB(User):
    hashed_password: str


class Workspace(BaseModel):
    name: str
    uri: str
    is_default: bool = False
