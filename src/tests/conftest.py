"""Shared test setup.

The outbound destination policy (``sindit.util.outbound``, BE-69) looks up
every configured host and refuses non-public addresses. Tests of other
behaviour use made-up hosts (``*.invalid``, ``localhost``) with stand-in
clients, so for them the lookup and the policy are off: a host is passed on
as it is, as before the policy. The policy's own tests turn it back on
(``outbound_policy`` fixture in test_outbound_policy.py).
"""

import socket

import pytest

from sindit.util import outbound


def _unchecked_addresses(host, port=None):
    return [(socket.AF_UNSPEC, socket.SOCK_STREAM, 0, "", (str(host), port))]


@pytest.fixture(autouse=True)
def _outbound_policy_off(monkeypatch):
    monkeypatch.setattr(outbound, "checked_addresses", _unchecked_addresses)
