"""What the dependency upgrades of B4.6 (BE-67) change, or keep, for clients.

- Starlette 1.x has no app-level startup and shutdown handlers; the dataspace
  startup loading is registered on FastAPI's router (the BE-21 tests in
  test_dataspace_endpoints run it through the app's lifespan).
- FastAPI 0.16x records OpenTelemetry spans, metrics and logs, and adds OTLP
  exporters from environment variables when asked; that stays off, as before.
- Seen by clients: a ``grant_type`` other than ``password`` is a 422 (the
  pattern is anchored now), validation errors carry no pydantic ``url``, and
  CORS answers echo the ``Origin`` with ``Vary: Origin`` (credentials are
  allowed for every origin, as before for preflights and cookie requests).
"""

import pytest
from fastapi.testclient import TestClient

import tests.test_workspace_isolation as isolation

api = isolation.api  # fixture: the API modules with stand-ins

ORIGIN = "https://frontend.example"


@pytest.fixture
def client(api):
    return TestClient(api.app)


def test_fastapi_telemetry_stays_off(api):
    telemetry = api.app._telemetry
    for setting in ("tracing", "metrics", "logs", "operation_spans", "auto_configure"):
        assert telemetry[setting] is False, setting


def test_a_grant_type_other_than_password_is_a_validation_error(client):
    form = {"username": isolation.USERS[0], "password": isolation.PASSWORD}

    refused = client.post("/token", data={**form, "grant_type": "password-x"})
    accepted = client.post("/token", data={**form, "grant_type": "password"})

    assert refused.status_code == 422
    assert refused.json()["detail"][0]["loc"] == ["body", "grant_type"]
    assert accepted.status_code == 200


def test_validation_errors_carry_no_pydantic_url(client):
    response = client.post("/token", data={})

    assert response.status_code == 422
    errors = response.json()["detail"]
    assert {tuple(e["loc"]) for e in errors} == {
        ("body", "username"),
        ("body", "password"),
    }
    assert all("url" not in e for e in errors)


def test_cors_echoes_the_origin_without_a_cookie(client):
    response = client.get("/users/me/", headers={"Origin": ORIGIN})

    assert response.headers["access-control-allow-origin"] == ORIGIN
    assert response.headers["access-control-allow-credentials"] == "true"
    assert "Origin" in response.headers["vary"]
