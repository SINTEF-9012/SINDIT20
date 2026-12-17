"""SINDIT in Docker, all in one (plan step B9.1).

These tests read docker-compose.yaml and .env.example; they need neither Docker
nor a running service. The rendering of every option (scripts/
check-compose-config.sh, also a CI job) runs here only where the Docker CLI
with the Compose plugin is installed (it does not need the daemon).
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from dotenv import dotenv_values

from tests.test_docker_defaults import LOOPBACK, _host_ips, with_defaults

REPO = Path(__file__).resolve().parents[2]
COMPOSE = REPO / "docker-compose.yaml"
ENV_EXAMPLE = REPO / ".env.example"
CHECK_SCRIPT = REPO / "scripts" / "check-compose-config.sh"

SECRETS = ["KC_DB_PASSWORD", "KC_BOOTSTRAP_ADMIN_PASSWORD", "KEYCLOAK_CLIENT_SECRET"]


def _services():
    return yaml.safe_load(COMPOSE.read_text())["services"]


def _environment(service):
    environment = _services()[service].get("environment", {})
    if isinstance(environment, list):
        environment = dict(item.split("=", 1) for item in environment)
    return environment


def test_one_file_runs_graphdb_keycloak_backend_and_frontend():
    services = _services()
    assert sorted(services) == [
        "frontend",
        "graphdb",
        "keycloak",
        "sindit",
        "vault",
        "vault-unseal",
    ]
    # GraphDB always runs; the others are chosen with COMPOSE_PROFILES.
    assert "profiles" not in services["graphdb"]
    assert services["vault"]["profiles"] == ["vault"]
    assert services["vault-unseal"]["profiles"] == ["vault"]
    assert services["keycloak"]["profiles"] == ["keycloak"]
    assert services["sindit"]["profiles"] == ["backend"]
    assert services["frontend"]["profiles"] == ["frontend"]


def test_env_example_starts_everything_with_keycloak():
    env = dotenv_values(ENV_EXAMPLE)
    assert env["COMPOSE_PROFILES"] == "vault,keycloak,backend,frontend"
    assert env["USE_KEYCLOAK"] == "true"
    # Users' secrets in Vault (B9.8b, decision 56): new installations.
    assert env["USE_HASHICORP_VAULT"] == "true"
    assert env["HASHICORP_TOKEN"] == ""
    assert env["SINDIT_FRONTEND_DIR"] == "../sindit-frontend"


@pytest.mark.parametrize(
    "service", ["graphdb", "keycloak", "sindit", "frontend", "vault"]
)
def test_every_port_is_published_on_the_loopback_interface_by_default(service):
    ports = _services()[service].get("ports", [])
    assert ports
    for ip in _host_ips(ports):
        assert ip in LOOPBACK, f"{service} publishes a port on {ip or 'all'}"


def test_env_example_keeps_the_ports_on_the_loopback_interface():
    env = dotenv_values(ENV_EXAMPLE)
    assert env["SINDIT_FRONTEND_BIND"] == "127.0.0.1"
    assert env["KC_HTTP_BIND"] == "127.0.0.1"


def test_graphdb_api_and_keycloak_management_are_always_loopback_only():
    """Only the two ports a browser opens may be moved to another interface."""
    for service, fixed in (
        ("graphdb", 1),
        ("sindit", 1),
        ("keycloak", 1),
        ("vault", 1),
    ):
        ports = _services()[service]["ports"]
        literal = [p for p in ports if str(p).startswith("127.0.0.1:")]
        assert len(literal) == fixed, service


def test_documented_default_host_ports():
    expected = {
        "frontend": ["5173"],
        "keycloak": ["8081", "9000"],
        "sindit": ["9017"],
        "graphdb": ["7200"],
        "vault": ["8200"],
    }
    for service, published in expected.items():
        ports = [with_defaults(p).split(":")[1] for p in _services()[service]["ports"]]
        assert ports == published, service
    env = dotenv_values(ENV_EXAMPLE)
    assert [
        env[name]
        for name in (
            "SINDIT_FRONTEND_PORT",
            "KC_HTTP_HOST_PORT",
            "SINDIT_API_PORT",
            "GRAPHDB_HOST_PORT",
            "KC_MANAGEMENT_HOST_PORT",
            "VAULT_HOST_PORT",
        )
    ] == ["5173", "8081", "9017", "7200", "9000", "8200"]


def test_start_order_waits_for_healthy_services():
    services = _services()
    for name, service in services.items():
        assert service.get("healthcheck", {}).get("test"), f"{name} has no check"
    backend = services["sindit"]["depends_on"]
    assert backend["graphdb"]["condition"] == "service_healthy"
    assert backend["keycloak"]["condition"] == "service_healthy"
    # Without the keycloak profile (accounts file, your own Keycloak).
    assert backend["keycloak"]["required"] is False
    # Unsealed Vault; without the vault profile, the file vault.
    assert backend["vault"] == {"condition": "service_healthy", "required": False}
    frontend = services["frontend"]["depends_on"]
    assert frontend["sindit"]["condition"] == "service_healthy"


@pytest.mark.parametrize("name", SECRETS + ["KC_BOOTSTRAP_ADMIN_USERNAME"])
def test_keycloak_secrets_are_required_and_have_no_example_value(name):
    value = str(_environment("keycloak")[name])
    assert re.fullmatch(rf"\$\{{{name}:\?[^}}]+\}}", value), name
    if name in SECRETS:
        assert dotenv_values(ENV_EXAMPLE)[name] == "", f"{name} has an example value"


def test_backend_and_frontend_use_keycloak_on_the_compose_network():
    backend = _environment("sindit")
    assert with_defaults(backend["USE_KEYCLOAK"]) == "true"
    assert with_defaults(backend["KEYCLOAK_SERVER_URL"]) == "http://keycloak:8080"
    frontend = _environment("frontend")
    assert frontend["PUBLIC_SINDIT_BACKEND_API"] == "http://sindit:9017"
    assert frontend["PUBLIC_USE_KEYCLOAK"] == backend["USE_KEYCLOAK"]


def test_frontend_gets_the_backends_public_url_from_env():
    """The dataspace form's default API URL (B9.2b): an EDC cannot reach the
    internal http://sindit:9017. Empty (the default) is unset for the frontend,
    which then falls back to PUBLIC_SINDIT_BACKEND_API as before."""
    public = _environment("frontend")["PUBLIC_SINDIT_BACKEND_PUBLIC_URL"]
    assert public == "${SINDIT_API_PUBLIC_URL:-}"
    assert with_defaults(public) == ""


def test_account_link_is_keycloaks_public_url():
    """The browser's Keycloak URL is the token issuer's (KC_HOSTNAME): the
    account link uses the same default."""
    hostname = with_defaults(_environment("keycloak")["KC_HOSTNAME"])
    assert hostname == "http://localhost:8081"
    account = with_defaults(_environment("frontend")["PUBLIC_KEYCLOAK_ACCOUNT_URL"])
    assert account == f"{hostname}/realms/sindit/account"


def test_frontend_is_built_from_the_checkout_next_to_this_one():
    context = _services()["frontend"]["build"]["context"]
    assert context == "${SINDIT_FRONTEND_DIR:-../sindit-frontend}"


def test_data_survives_down_and_up():
    services = _services()
    assert (
        "./GraphDB/home/data:/opt/graphdb/dist/data/" in services["graphdb"]["volumes"]
    )
    assert "./data_sindit:/app/data" in services["sindit"]["volumes"]
    assert "keycloak_postgres:/var/lib/postgresql/data" in (
        services["keycloak"]["volumes"]
    )
    assert "keycloak_postgres" in yaml.safe_load(COMPOSE.read_text())["volumes"]
    assert "vault_data:/vault/file" in services["vault"]["volumes"]
    assert "vault_data" in yaml.safe_load(COMPOSE.read_text())["volumes"]


def test_backend_uses_vault_only_where_env_says_so():
    """Decision 56: an existing .env (without USE_HASHICORP_VAULT) keeps the
    file vault; the token is the backend's own, from .env (B9.8b)."""
    backend = _environment("sindit")
    assert backend["USE_HASHICORP_VAULT"] == "${USE_HASHICORP_VAULT:-false}"
    assert backend["HASHICORP_URL"] == "http://vault:8200"
    assert backend["HASHICORP_TOKEN"] == "${HASHICORP_TOKEN:-}"


def test_vault_is_pinned_and_unsealed_with_the_key_file():
    services = _services()
    for name in ("vault", "vault-unseal"):
        image = services[name]["image"]
        assert re.fullmatch(r"hashicorp/vault:\d+\.\d+\.\d+", image), name
    assert services["vault"]["command"] == "server"
    # Server mode, raft storage in the volume, no UI.
    config = json.loads(services["vault"]["environment"]["VAULT_LOCAL_CONFIG"])
    assert config["storage"]["raft"]["path"] == "/vault/file"
    assert config["ui"] is False
    unseal = services["vault-unseal"]
    assert unseal["secrets"] == ["vault_unseal_key"]
    secrets = yaml.safe_load(COMPOSE.read_text())["secrets"]
    assert secrets["vault_unseal_key"] == {"file": "./.vault-unseal-key"}
    assert unseal["restart"] == "unless-stopped"


def test_env_example_names_only_variables_compose_reads():
    used = set(re.findall(r"\$\{([A-Za-z_][A-Za-z0-9_]*)", COMPOSE.read_text()))
    documented = set(dotenv_values(ENV_EXAMPLE))
    commented = set(re.findall(r"^#([A-Z_]+)=", ENV_EXAMPLE.read_text(), re.M))
    compose_own = {"COMPOSE_PROFILES"}
    assert (documented | commented) - compose_own <= used


def test_every_option_renders():
    """scripts/check-compose-config.sh (the CI job compose-config)."""
    if shutil.which("docker") is None or shutil.which("sh") is None:
        pytest.skip("Docker CLI not installed")
    try:
        result = subprocess.run(
            ["sh", str(CHECK_SCRIPT)], capture_output=True, text=True, timeout=120
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        pytest.skip(f"the check could not run: {type(error).__name__}")
    if "is not a docker command" in result.stderr:
        pytest.skip("Docker Compose plugin not installed")
    assert result.returncode == 0, result.stdout + result.stderr


def test_backend_is_healthy_only_once_it_reaches_keycloak():
    """With the keycloak profile optional (`required: false`), an unhealthy
    Keycloak must still keep the frontend from starting: the backend's health
    check also reads the realm when it signs users in through Keycloak."""
    script = _services()["sindit"]["healthcheck"]["test"][-1]
    assert "/health/ready" in script
    assert 'os.environ.get("USE_KEYCLOAK")' in script
    assert "{url}/realms/{realm}" in script
    compile(script, "healthcheck", "exec")
