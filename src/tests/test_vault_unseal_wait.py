"""The backend waits at startup for HashiCorp Vault to be unsealed (B9.8b).

After a reboot Docker starts every container at once, without Compose's
start order: the backend must not read its startup secrets (connections,
dataspaces, the signing key) from a Vault still sealed. A fake hvac client
answers ``sys.is_sealed`` from a script.
"""

import logging
from pathlib import Path

import pytest
import requests

from sindit.common.vault.vault import wait_until_unsealed

REPO = Path(__file__).resolve().parents[2]


class FakeSys:
    def __init__(self, answers):
        self.answers = list(answers)
        self.checks = 0

    def is_sealed(self):
        self.checks += 1
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


class FakeClient:
    def __init__(self, answers):
        self.sys = FakeSys(answers)


def test_an_unsealed_vault_needs_no_wait():
    client, sleeps = FakeClient([False]), []
    wait_until_unsealed(client, sleep=sleeps.append)
    assert client.sys.checks == 1 and sleeps == []


def test_waits_while_sealed_or_unreachable(caplog):
    caplog.set_level(logging.INFO)
    client = FakeClient([requests.ConnectionError("refused"), True, True, False])
    sleeps = []
    wait_until_unsealed(client, attempts=10, delay=2.5, sleep=sleeps.append)
    assert client.sys.checks == 4
    assert sleeps == [2.5, 2.5, 2.5]
    assert "Waiting for HashiCorp Vault to be unsealed" in caplog.text
    assert "HashiCorp Vault is unsealed." in caplog.text


def test_a_vault_that_stays_sealed_stops_the_start(caplog):
    client, sleeps = FakeClient([True] * 3), []
    with pytest.raises(SystemExit) as stopped:
        wait_until_unsealed(client, attempts=3, delay=1, sleep=sleeps.append)
    assert stopped.value.code == 1
    assert len(sleeps) == 2
    assert "still sealed" in caplog.text


def test_an_unreachable_vault_stops_the_start_without_its_error_text(caplog):
    secret = "http://user:hvs.do-not-log@vault:8200"
    client = FakeClient([requests.ConnectionError(secret)] * 2)
    with pytest.raises(SystemExit):
        wait_until_unsealed(client, attempts=2, delay=0, sleep=lambda _: None)
    assert "cannot be reached" in caplog.text
    assert "ConnectionError" in caplog.text
    assert "hvs.do-not-log" not in caplog.text


def test_run_sindit_waits_for_vault_before_the_api_starts():
    """After GraphDB (connect_at_startup), before the API modules import."""
    source = (REPO / "src/sindit/run_sindit.py").read_text()
    graphdb = source.index("connect_at_startup()")
    vault = source.index("wait_for_vault_at_startup()")
    api = source.index("from sindit.api import")
    assert graphdb < vault < api
