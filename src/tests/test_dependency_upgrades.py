"""Code adapted to the dependency upgrades of B4.6 (BE-67).

- Starlette 1.x has no app-level startup and shutdown handlers; the dataspace
  startup loading is registered on FastAPI's router and still runs with the
  app's lifespan (the BE-21 tests in test_dataspace_endpoints cover what it
  does).
- FastAPI 0.16x records OpenTelemetry spans, metrics and logs, and adds OTLP
  exporters from environment variables when asked; that stays off, as before.
"""

import tests.test_workspace_isolation as isolation

api = isolation.api  # fixture: the API modules with stand-ins


def test_the_dataspace_startup_runs_with_the_app_lifespan(api):
    from sindit.api import dataspace_endpoints

    assert dataspace_endpoints._start_dataspaces_at_startup in api.app.router.on_startup
    assert dataspace_endpoints._stop_startup_loading in api.app.router.on_shutdown


def test_fastapi_telemetry_stays_off(api):
    telemetry = api.app._telemetry
    for setting in ("tracing", "metrics", "logs", "operation_spans", "auto_configure"):
        assert telemetry[setting] is False, setting
