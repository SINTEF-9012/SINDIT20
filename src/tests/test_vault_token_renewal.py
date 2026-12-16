"""Background renewal of the HashiCorp Vault token (B9.8a, decision 55).

A fake hvac client stands in for Vault: ``auth.token.lookup_self`` answers
the token's TTL, ``auth.token.renew_self`` records the renewal (or raises).
"""

import json
import logging
import os
import subprocess
import sys
import textwrap
import threading
import time

import hvac
import pytest

from sindit.common.vault import token_renewal
from sindit.common.vault.token_renewal import VaultTokenRenewer

# Stands in for the token's text in Vault's answers and errors; it must
# never reach the log.
TOKEN_TEXT = "hvs.token-text-that-must-not-be-logged"


class FakeToken:
    def __init__(self, ttl=30, renewable=True, period=None):
        self.ttl = ttl
        self.renewable = renewable
        self.period = period if period is not None else ttl
        self.renewals = 0
        self.lookups = 0
        self.renew_errors: list[BaseException] = []
        self.lookup_errors: list[BaseException] = []
        self.renewed = threading.Event()

    def lookup_self(self):
        self.lookups += 1
        if self.lookup_errors:
            raise self.lookup_errors.pop(0)
        return {
            "data": {
                "id": TOKEN_TEXT,
                "accessor": TOKEN_TEXT + "-accessor",
                "ttl": self.ttl,
                "period": self.period,
                "renewable": self.renewable,
            }
        }

    def renew_self(self, increment=None):
        if self.renew_errors:
            raise self.renew_errors.pop(0)
        self.renewals += 1
        self.ttl = self.period
        if self.renewals >= 3:
            self.renewed.set()
        return {
            "auth": {
                "client_token": TOKEN_TEXT,
                "lease_duration": self.ttl,
                "renewable": self.renewable,
            }
        }


class FakeClient:
    def __init__(self, token: FakeToken):
        self.auth = type("Auth", (), {})()
        self.auth.token = token


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _renewer(token, **kwargs):
    return VaultTokenRenewer(FakeClient(token), **kwargs)


def _texts(caplog):
    return [record.getMessage() for record in caplog.records]


def test_first_step_looks_up_and_waits_a_fraction_of_the_ttl():
    token = FakeToken(ttl=30)
    renewer = _renewer(token)

    assert renewer.step() == 30 * token_renewal.RENEW_FRACTION
    assert (token.lookups, token.renewals) == (1, 0)


def test_later_steps_renew_at_a_fraction_of_the_period():
    """A periodic token whose TTL has run down is renewed, and the next wait
    is a fraction of the period it was renewed to."""
    token = FakeToken(ttl=12, period=30)
    renewer = _renewer(token, fraction=0.5)

    assert renewer.step() == 6
    assert renewer.step() == 15
    assert renewer.step() == 15
    assert (token.lookups, token.renewals) == (1, 2)


def test_renewals_go_on_from_their_answers_while_lookups_fail(caplog):
    """The TTL a renewal answers schedules the next one: lookups failing
    after the first do not stop or delay the renewals."""
    token = FakeToken(ttl=30, period=30)
    renewer = _renewer(token)
    assert renewer.step() == 15
    token.lookup_errors = [hvac.exceptions.VaultDown("down")] * 10

    with caplog.at_level(logging.ERROR, logger="sindit"):
        assert [renewer.step() for _ in range(3)] == [15, 15, 15]

    assert token.renewals == 3
    assert not caplog.records


def test_a_renewal_answer_without_ttl_is_followed_by_a_lookup():
    token = FakeToken(ttl=30, period=20)
    renewer = _renewer(token)
    renewer.step()
    token.renew_self = lambda increment=None: {"auth": None}
    token.ttl = 20

    assert renewer.step() == 10
    assert token.lookups == 2


def test_never_waits_less_than_the_minimum():
    token = FakeToken(ttl=12)
    renewer = _renewer(token, min_wait=8)

    assert renewer.step() == 8


@pytest.mark.parametrize("ttl", [1, 1.5, 2, 3, 4, 9])
def test_a_token_with_little_ttl_left_is_renewed_before_it_expires(ttl):
    """Found live: a token started with a few seconds left expired while a
    5 s floor was waited out."""
    assert _renewer(FakeToken(ttl=ttl)).step() < ttl


@pytest.mark.parametrize(
    "ttl, renewable, text",
    [
        (0, True, "HashiCorp Vault token does not expire; it is not renewed"),
        (0, False, "HashiCorp Vault token does not expire; it is not renewed"),
        (60, False, "HashiCorp Vault token is not renewable; it expires in 60 s"),
    ],
)
def test_a_token_that_cannot_or_need_not_be_renewed_is_left_alone(
    caplog, ttl, renewable, text
):
    token = FakeToken(ttl=ttl, renewable=renewable)
    renewer = _renewer(token)

    with caplog.at_level(logging.INFO, logger="sindit"):
        assert renewer.step() is None
        assert renewer.step() is None
        renewer.start()
        renewer.stop()

    assert token.renewals == 0
    infos = [r for r in caplog.records if r.levelno == logging.INFO]
    assert [r.getMessage() for r in infos] == [text]
    assert not [r for r in caplog.records if r.levelno > logging.INFO]


def test_left_alone_ends_the_thread():
    renewer = _renewer(FakeToken(ttl=0))
    renewer.start()
    renewer._thread.join(5)
    assert not renewer.is_running()


@pytest.mark.parametrize(
    "error",
    [
        hvac.exceptions.Forbidden(
            f"permission denied for {TOKEN_TEXT}",
            errors=[f"bad token {TOKEN_TEXT}"],
            url="http://vault.invalid:8200/v1/auth/token/renew-self",
            text=TOKEN_TEXT,
        ),
        hvac.exceptions.VaultDown(TOKEN_TEXT),
        ConnectionError(TOKEN_TEXT),
    ],
)
def test_a_failed_renewal_is_logged_without_token_text_and_retried(caplog, error):
    token = FakeToken(ttl=40, period=40)
    clock = Clock()
    renewer = _renewer(token, clock=clock, retry_delays=(5.0, 15.0))
    renewer.step()
    clock.now += 20
    token.renew_errors.append(error)

    with caplog.at_level(logging.DEBUG, logger="sindit"):
        assert renewer.step() == 5.0
        assert token.renewals == 0
        assert renewer.step() == 20  # retried: renewed, next wait from its TTL

    assert token.renewals == 1
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert (
        errors[0]
        .getMessage()
        .startswith(
            "HashiCorp Vault token renewal failed (attempt 1), retried: "
            + type(error).__name__
        )
    )
    for text in _texts(caplog):
        assert TOKEN_TEXT not in text
        assert "vault.invalid" not in text


def test_a_failed_lookup_is_retried_with_growing_delays(caplog):
    token = FakeToken(ttl=30)
    token.lookup_errors = [hvac.exceptions.VaultDown("down")] * 4
    renewer = _renewer(token, retry_delays=(5.0, 15.0, 30.0))

    with caplog.at_level(logging.ERROR, logger="sindit"):
        delays = [renewer.step() for _ in range(5)]

    assert delays == [5.0, 15.0, 30.0, 30.0, 15.0]
    assert token.renewals == 0  # nothing renewed before the TTL is known
    assert [r.getMessage().split(":")[0] for r in caplog.records] == [
        f"HashiCorp Vault token renewal failed (attempt {n}), retried"
        for n in (1, 2, 3, 4)
    ]


def test_retries_come_sooner_as_the_token_nears_its_expiry():
    token = FakeToken(ttl=40, period=40)
    clock = Clock()
    renewer = _renewer(token, clock=clock, min_wait=2, retry_delays=(30.0, 60.0))
    renewer.step()  # expires at 1040
    clock.now += 30  # 10 s left
    token.renew_errors = [ConnectionError("down")] * 4

    assert renewer.step() == 5.0  # half of the 10 s left, not 30
    clock.now += 5
    assert renewer.step() == 2.5
    clock.now += 4.9  # 0.1 s left: less than the minimum wait
    assert renewer.step() == pytest.approx(0.05)
    clock.now += 2  # expired: the retry delays again
    assert renewer.step() == 60.0


def test_the_thread_renews_until_stopped_and_is_a_daemon():
    token = FakeToken(ttl=0.2, period=0.2)
    renewer = _renewer(token, min_wait=0.01)

    renewer.start()
    thread = renewer._thread
    assert thread.daemon
    assert thread.name == "vault-token-renewal"
    renewer.start()  # already running: no second thread
    assert renewer._thread is thread
    assert token.renewed.wait(5)
    renewer.stop()

    assert not thread.is_alive()
    renewals = token.renewals
    time.sleep(0.3)
    assert token.renewals == renewals


def test_stop_wakes_a_long_wait():
    token = FakeToken(ttl=3600)
    renewer = _renewer(token)
    renewer.start()
    deadline = time.monotonic() + 5
    while token.lookups == 0 and time.monotonic() < deadline:
        time.sleep(0.01)

    started = time.monotonic()
    renewer.stop()
    assert time.monotonic() - started < 2
    assert not renewer.is_running()


def test_starts_again_after_a_stop():
    token = FakeToken(ttl=0.2, period=0.2)
    renewer = _renewer(token, min_wait=0.01)
    renewer.start()
    renewer.stop()
    token.renewed.clear()
    token.renewals = 0

    renewer.start()
    assert token.renewed.wait(5)
    renewer.stop()
    assert not renewer.is_running()


def test_a_restart_while_a_stopped_thread_is_in_a_request_gets_a_new_thread():
    """stop() gives up waiting for a thread blocked in a request to Vault;
    the next start() starts a new thread, which renews once the old one has
    finished its step, and the old one then ends."""
    token = FakeToken(ttl=0.2, period=0.2)
    entered, release = threading.Event(), threading.Event()
    real_renew = token.renew_self

    def blocked_once(increment=None):
        if not release.is_set():
            entered.set()
            assert release.wait(10)
        return real_renew(increment)

    token.renew_self = blocked_once
    renewer = _renewer(token, min_wait=0.01)
    renewer.start()
    assert entered.wait(5)
    old = renewer._thread

    renewer.stop(timeout=0.05)
    assert old.is_alive()
    renewer.start()
    new = renewer._thread
    assert new is not old and new.is_alive()
    release.set()

    old.join(5)
    assert not old.is_alive()
    assert token.renewed.wait(5)
    assert new.is_alive()
    renewer.stop()
    assert not new.is_alive()


_APP_LIFESPAN = textwrap.dedent(
    """
    import json, sys, threading, time
    import hvac

    class Token:
        renewals = 0
        def lookup_self(self):
            return {"data": {"ttl": 0.2, "period": 0.2, "renewable": True}}
        def renew_self(self, increment=None):
            Token.renewals += 1

    class Client:
        def __init__(self, url=None, token=None, **kwargs):
            self.auth = type("Auth", (), {})()
            self.auth.token = Token()

    hvac.Client = Client

    from fastapi.testclient import TestClient
    from sindit.api.api import app
    import sindit.api.vault_endpoints  # noqa: F401 - registers the handlers
    import sindit.initialize_vault as initialize_vault

    renewer = initialize_vault.token_renewer
    result = {"renewer": type(renewer).__name__}
    if renewer is not None:
        shared = renewer._client is initialize_vault.secret_vault.client
        result["shared_client"] = shared
        renewer._min_wait = 0.01
    with TestClient(app):
        if renewer is not None:
            deadline = time.monotonic() + 5
            while Token.renewals < 3 and time.monotonic() < deadline:
                time.sleep(0.01)
            result["running"] = renewer.is_running()
    if renewer is not None:
        result["stopped"] = not renewer.is_running()
        result["daemon"] = renewer._thread.daemon
    result["renewals"] = Token.renewals
    result["threads"] = sorted(
        t.name for t in threading.enumerate() if t.name == "vault-token-renewal"
    )
    print(json.dumps(result))
    """
)


def _run_app_lifespan(tmp_path, use_hashicorp: bool) -> dict:
    (tmp_path / "user.json").write_text("{}")
    env = {
        **os.environ,
        "GRAPHDB_HOST": "graphdb.invalid",
        "GRAPHDB_PORT": "7200",
        "GRPAPHDB_REPOSITORY": "sindit",
        "GRAPHDB_USERNAME": "",
        "GRAPHDB_PASSWORD": "",
        "USE_KEYCLOAK": "False",
        "USE_HASHICORP_VAULT": "True" if use_hashicorp else "False",
        "HASHICORP_URL": "http://vault.invalid:8200",
        "HASHICORP_TOKEN": "not-a-token",
        "SECRET_KEY": "0" * 64,
        "USER_PATH": str(tmp_path / "user.json"),
        "WORKSPACE_PATH": str(tmp_path / "workspace.json"),
        "FSVAULT_PATH": str(tmp_path / "vault.properties"),
    }
    result = subprocess.run(
        [sys.executable, "-c", _APP_LIFESPAN],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_the_app_renews_the_hashicorp_token_from_startup_to_shutdown(tmp_path):
    """Run in a fresh interpreter: the other tests use the file vault."""
    result = _run_app_lifespan(tmp_path, use_hashicorp=True)

    assert result["renewer"] == "VaultTokenRenewer"
    assert result["shared_client"]
    assert result["running"]
    assert result["renewals"] >= 3
    assert result["stopped"]
    assert result["daemon"]
    assert result["threads"] == []


def test_the_file_vault_has_no_renewal(tmp_path):
    result = _run_app_lifespan(tmp_path, use_hashicorp=False)

    assert result == {"renewer": "NoneType", "renewals": 0, "threads": []}
