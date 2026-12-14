"""Shared test setup.

The outbound destination policy (``sindit.util.outbound``, BE-69) looks up
every configured host and refuses non-public addresses. Tests of other
behaviour use made-up hosts (``*.invalid``, ``localhost``) with stand-in
clients, so for them the lookup and the policy are off: a host is passed on
as it is, as before the policy. The policy's own tests turn it back on
(``outbound_policy`` fixture in test_outbound_policy.py).
"""

import os
import socket
import sys

import pytest

from sindit.util import outbound


def _unchecked_addresses(host, port=None):
    return [(socket.AF_UNSPEC, socket.SOCK_STREAM, 0, "", (str(host), port))]


@pytest.fixture(autouse=True)
def _outbound_policy_off(monkeypatch):
    monkeypatch.setattr(outbound, "checked_addresses", _unchecked_addresses)


# In-memory authentication stores refresh tokens beside the workspace registry
# (X-03): a WORKSPACE_PATH of the shell running the tests (a deployment's)
# is never used.
os.environ.pop("WORKSPACE_PATH", None)


@pytest.fixture(autouse=True)
def _workspace_files_in_tmp(monkeypatch, tmp_path):
    """A test whose fixtures set no ``WORKSPACE_PATH`` (a module fixture may
    have set its own) gets a temporary folder, not the package's."""
    if "WORKSPACE_PATH" not in os.environ:
        monkeypatch.setenv("WORKSPACE_PATH", str(tmp_path / "workspace.json"))


@pytest.fixture(autouse=True)
def _connector_starts_allowed():
    """An app shutdown in an earlier test (leaving a ``TestClient`` block)
    stops connector starts until the next app startup (B7.3): each test
    starts with them allowed."""
    setup = sys.modules.get("sindit.connectors.setup_connectors")
    if setup is not None:
        setup.allow_connector_starts()
