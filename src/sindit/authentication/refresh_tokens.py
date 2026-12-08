"""Refresh tokens of in-memory authentication (X-03, decisions 13, 32-34).

A refresh token is a random string, not a JWT, so it can never pass as an
access token. Only its SHA-256 hash is stored, with the account, the sign-in
it belongs to and its expiries, in ``refresh_tokens.json`` beside the
workspace registry (``WORKSPACE_PATH``), written atomically and owner-only
like the registry (B1.6c), so sign-ins survive a restart.

Each refresh spends the token and issues a new one (rotation). A token is
valid for ``REFRESH_TOKEN_IDLE`` after it was issued, and no token of a
sign-in outlives ``SIGN_IN_MAX`` after the password login. A spent token used
again ends its whole sign-in (RFC 9700, refresh-token rotation): if it was
stolen, neither copy works any more. Tokens and usernames are never logged.
"""

import hashlib
import json
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Callable

from sindit.authentication.workspace_service import account_ref
from sindit.util.log import logger
from sindit.util.private_file import (
    NotDurableError,
    read_private_file,
    write_private_file,
)

REFRESH_TOKEN_FILE = "refresh_tokens.json"
# Decision 33: a refresh token lives 8 hours after its issue; a sign-in ends at
# most 7 days after the password login, however often it refreshes.
REFRESH_TOKEN_IDLE = 8 * 60 * 60
SIGN_IN_MAX = 7 * 24 * 60 * 60


class RefreshRefused(Exception):
    """The refresh token is unknown, expired, spent, or its account may no
    longer sign in."""


class RefreshStoreError(Exception):
    """The refresh-token file could not be written: nothing was changed."""


@dataclass(frozen=True)
class IssuedRefreshToken:
    token: str
    username: str
    expires_in: int


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _valid_entry(entry) -> bool:
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("account"), str)
        and isinstance(entry.get("sign_in"), str)
        and isinstance(entry.get("expires"), (int, float))
        and isinstance(entry.get("sign_in_ends", 0), (int, float))
        and isinstance(entry.get("spent", False), bool)
    )


class RefreshTokenStore:
    """The refresh tokens of in-memory authentication, stored as hashes in
    *path*. One backend process uses the file; its threads share one lock."""

    def __init__(self, path: str, clock: Callable[[], float] = time.time):
        self.path = path
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: dict[str, dict] = self._load()

    def _load(self) -> dict[str, dict]:
        try:
            content = read_private_file(self.path)
        except FileNotFoundError:
            return {}
        try:
            stored = json.loads(content.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            stored = None
        if not isinstance(stored, dict):
            # Only sign-ins are lost: their users sign in again.
            logger.error(
                "The refresh-token file %s cannot be read; every sign-in "
                "must sign in again",
                self.path,
            )
            return {}
        return {key: entry for key, entry in stored.items() if _valid_entry(entry)}

    def _save(self, entries: dict[str, dict], revoking: bool = False) -> None:
        """Write *entries* without expired ones, then make them the store.
        If the write fails, neither changes, unless *revoking*: a revocation
        holds in this process even if the file keeps the old tokens (logged).
        Call with the lock held."""
        now = self._clock()
        entries = {k: e for k, e in entries.items() if e["expires"] > now}
        try:
            write_private_file(self.path, json.dumps(entries).encode("utf-8"))
        except NotDurableError:
            # The file has the new content, maybe not yet flushed to disk.
            self._entries = entries
            logger.warning("The refresh-token file may not be flushed to disk")
            return
        except OSError as exc:
            logger.error(
                "Could not write the refresh-token file %s (%s)",
                self.path,
                type(exc).__name__,
            )
            if revoking:
                self._entries = entries
                return
            raise RefreshStoreError() from None
        self._entries = entries

    def _new_entry(self, username: str, sign_in: str, ends: float):
        token = secrets.token_urlsafe(32)
        expires = min(self._clock() + REFRESH_TOKEN_IDLE, ends)
        entry = {
            "account": username,
            "sign_in": sign_in,
            "expires": expires,
            "sign_in_ends": ends,
            "spent": False,
        }
        issued = IssuedRefreshToken(
            token=token,
            username=username,
            expires_in=max(0, int(expires - self._clock())),
        )
        return _hash(token), entry, issued

    def issue(self, username: str) -> IssuedRefreshToken:
        """A refresh token for a new sign-in of *username* (password login).
        Raises :class:`RefreshStoreError` if it cannot be stored."""
        with self._lock:
            ends = self._clock() + SIGN_IN_MAX
            key, entry, issued = self._new_entry(
                username, secrets.token_urlsafe(16), ends
            )
            self._save({**self._entries, key: entry})
            return issued

    def rotate(
        self, token: str, may_sign_in: Callable[[str], bool]
    ) -> IssuedRefreshToken:
        """Spend *token* and return the next token of its sign-in.

        Raises :class:`RefreshRefused` if the token is unknown or expired, or
        its account may no longer sign in (``may_sign_in`` false: that ends
        the sign-in), or it was spent already (that ends the sign-in too).
        Raises :class:`RefreshStoreError` if the new token cannot be stored;
        *token* is then not spent."""
        key = _hash(token)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or entry["expires"] <= self._clock():
                logger.info("Token refresh refused: unknown or expired token")
                raise RefreshRefused()
            if entry["spent"]:
                logger.warning(
                    "A spent refresh token was used again; its sign-in is "
                    "ended (account ref %s)",
                    account_ref(entry["account"]),
                )
                self._end_sign_in(entry["sign_in"])
                raise RefreshRefused()
            if not may_sign_in(entry["account"]):
                logger.info(
                    "Token refresh refused: the account may not sign in "
                    "(account ref %s)",
                    account_ref(entry["account"]),
                )
                self._end_sign_in(entry["sign_in"])
                raise RefreshRefused()
            new_key, new_entry, issued = self._new_entry(
                entry["account"],
                entry["sign_in"],
                entry.get("sign_in_ends", entry["expires"]),
            )
            # The spent token stays until it expires, so a reuse is noticed.
            entries = {**self._entries, key: {**entry, "spent": True}}
            entries[new_key] = new_entry
            self._save(entries)
            return issued

    def revoke(self, token: str) -> None:
        """End the sign-in *token* belongs to (logout). An unknown token does
        nothing."""
        with self._lock:
            entry = self._entries.get(_hash(token))
            if entry is not None:
                self._end_sign_in(entry["sign_in"])

    def _end_sign_in(self, sign_in: str) -> None:
        """Remove every token of *sign_in*. Call with the lock held."""
        self._save(
            {k: e for k, e in self._entries.items() if e["sign_in"] != sign_in},
            revoking=True,
        )
