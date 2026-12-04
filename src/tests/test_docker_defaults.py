"""Safe Docker defaults (plan step B1.7a: BE-07, BE-09, BE-66).

These tests read the committed Docker files; they need neither Docker nor a
running service. The `docker compose config` check runs only where the Docker
CLI with the Compose plugin is installed (it does not need the daemon).

Secrets are never printed: a failing check names the file and line only.
"""

import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml
from dotenv import dotenv_values
from passlib.context import CryptContext

REPO = Path(__file__).resolve().parents[2]
COMPOSE = REPO / "docker-compose.yaml"
ENV_DIR = REPO / "src" / "sindit" / "environment_and_configuration"
DOCKER_ENV = ENV_DIR / "docker_environment_backend.env"
ENTRYPOINT = REPO / "docker-entrypoint.sh"
DOCKERIGNORE = REPO / ".dockerignore"

LOOPBACK = {"127.0.0.1", "::1", "[::1]", "localhost"}


def _compose():
    return yaml.safe_load(COMPOSE.read_text())


def _host_ips(ports):
    """Host IP of each published port (None = all interfaces)."""
    ips = []
    for entry in ports or []:
        if isinstance(entry, dict):
            ips.append(entry.get("host_ip") or None)
            continue
        entry = str(entry).split("/")[0]
        if entry.startswith("["):  # [::1]:7200:7200
            ips.append(entry[: entry.index("]") + 1])
            continue
        parts = entry.split(":")
        ips.append(parts[0] if len(parts) == 3 else None)
    return ips


# --- BE-07: GraphDB is not published on all interfaces -----------------------


def test_graphdb_port_is_not_published_on_all_interfaces():
    graphdb = _compose()["services"]["graphdb"]
    for ip in _host_ips(graphdb.get("ports")):
        assert ip in LOOPBACK, (
            "docker-compose.yaml publishes GraphDB (security off) on "
            f"{ip or 'all interfaces'}; bind it to 127.0.0.1 or drop the port"
        )


def test_backend_reaches_graphdb_over_the_compose_network():
    env = dotenv_values(DOCKER_ENV)
    assert env["GRAPHDB_HOST"] == "graphdb"
    assert env["GRAPHDB_PORT"] == "7200"


def _docker_compose_config(extra_env):
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("Docker CLI not installed")
    env = {k: v for k, v in os.environ.items() if not k.startswith("KEYCLOAK_")}
    env.update(extra_env)
    try:
        result = subprocess.run(
            [docker, "compose", "-f", str(COMPOSE), "config", "--format", "json"],
            cwd=REPO,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        pytest.skip(f"docker compose config could not run: {type(error).__name__}")
    if result.returncode != 0:
        if "is not a docker command" in result.stderr or "unknown" in result.stderr:
            pytest.skip("Docker Compose plugin not installed")
        pytest.fail("docker compose config failed")
    return json.loads(result.stdout)


def test_docker_compose_config_publishes_graphdb_on_loopback_only():
    config = _docker_compose_config({"KEYCLOAK_CLIENT_SECRET": "from-the-shell"})
    for port in config["services"]["graphdb"].get("ports", []):
        assert port.get("host_ip") in LOOPBACK, "GraphDB port on all interfaces"
    sindit = config["services"]["sindit"]
    # BE-66: the client secret comes from the operator's environment. The
    # value is compared without being shown (a failure must not print it).
    from_shell = sindit["environment"].get("KEYCLOAK_CLIENT_SECRET") == (
        "from-the-shell"
    )
    assert from_shell, "KEYCLOAK_CLIENT_SECRET is not taken from the shell"
    extra_hosts = sindit.get("extra_hosts", [])
    assert (
        "host.docker.internal=host-gateway" in extra_hosts
        or "host.docker.internal:host-gateway" in extra_hosts
    )


# --- BE-09: the image seeds no account and ships no development files --------


@pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None,
    reason="runs the entrypoint with bash on a POSIX file system",
)
def test_entrypoint_copies_no_development_files(tmp_path):
    """The entrypoint, with /app moved under tmp_path, puts nothing into the
    data folder, even if development files are present in the image."""
    app = tmp_path / "app"
    config = app / "sindit" / "environment_and_configuration"
    config.mkdir(parents=True)
    for name in ("user.json", "workspace.json", "vault.properties"):
        (config / name).write_text("{}")
    script = tmp_path / "entrypoint.sh"
    script.write_text(ENTRYPOINT.read_text().replace("/app/", f"{app}/"))

    result = subprocess.run(
        ["bash", str(script), "true"], capture_output=True, text=True, timeout=30
    )

    assert result.returncode == 0, result.stderr
    data = app / "data"
    assert data.is_dir()
    assert stat.S_IMODE(data.stat().st_mode) == 0o700
    assert sorted(p.name for p in data.iterdir()) == []


def _dockerignore_regex(pattern):
    out = ""
    i = 0
    while i < len(pattern):
        if pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        elif pattern[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile(out)


def _excluded_from_context(path):
    """Docker's .dockerignore rule: the last pattern matching the path or one
    of its parent folders decides; `!` patterns put a path back."""
    if not DOCKERIGNORE.exists():
        return False
    excluded = False
    parts = path.split("/")
    for line in DOCKERIGNORE.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        keep = line.startswith("!")
        regex = _dockerignore_regex(line.lstrip("!").strip("/"))
        if any(regex.fullmatch("/".join(parts[:n])) for n in range(1, len(parts) + 1)):
            excluded = not keep
    return excluded


@pytest.mark.parametrize(
    "name",
    [
        "user.json",
        "dev_environment_backend.env",
        "docker_environment_backend.env",
        "workspace.json",
        "vault.properties",
        "vault_alice.properties",
        ".sindit-0123abcd.tmp",
    ],
)
def test_image_build_context_leaves_out_development_files(name):
    path = f"src/sindit/environment_and_configuration/{name}"
    assert _excluded_from_context(path), f"{path} would be copied into the image"


@pytest.mark.parametrize(
    "path",
    [
        "src/sindit/environment_and_configuration/config.cfg",
        "src/sindit/run_sindit.py",
        "src/sindit/api/api.py",
        "pyproject.toml",
        "README.md",
        "docker-entrypoint.sh",
    ],
)
def test_image_build_context_keeps_what_the_image_needs(path):
    assert (REPO / path).exists()
    assert not _excluded_from_context(path)


_PASSWORD_LITERALS = [
    # PASSWORD = "...", "password": "...", password="...", pass_word: '...'
    re.compile(
        r"""(?i)\w*pass(?:word|wd)?\w*["']?\s*[:=]\s*[rbu]?(["'])([^"'\n]{1,128})\1"""
    ),
    # username=...&password=... (form bodies, URLs)
    re.compile(r"(?i)\bpassword=()([^&\s\"'\\]{1,128})"),
]
_SKIPPED_FILES = (
    "src/sindit/environment_and_configuration/user.json",
    "keycloak/import/sindit-realm.json",  # B1.7b
    "uv.lock",
)


def _tracked_text_files():
    try:
        result = subprocess.run(
            ["git", "-C", str(REPO), "ls-files", "-z"],
            capture_output=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        result = None
    if result is None or result.returncode != 0:
        pytest.skip("not a git checkout")
    for name in result.stdout.decode().split("\0"):
        if not name or name in _SKIPPED_FILES:
            continue
        try:
            yield name, (REPO / name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue


def test_no_committed_file_holds_a_seeded_accounts_password():
    """Decision 6: the plaintext password of an account in the committed
    user.json must not appear as a password value in any committed file."""
    users = json.loads((ENV_DIR / "user.json").read_text())
    hashes = {name: user["hashed_password"] for name, user in users.items()}
    context = CryptContext(schemes=["bcrypt"], deprecated="auto")

    candidates = {}
    for name, text in _tracked_text_files():
        for number, line in enumerate(text.splitlines(), 1):
            for regex in _PASSWORD_LITERALS:
                for match in regex.finditer(line):
                    candidates.setdefault(match.group(2), []).append(f"{name}:{number}")

    found = [
        f"{where} (account {account})"
        for literal, places in candidates.items()
        for account, hashed in hashes.items()
        if context.verify(literal, hashed)
        for where in places
    ]
    assert not found, "seeded account password committed at: " + ", ".join(found)


# --- BE-66: Keycloak URL and client secret in Docker --------------------------


def test_docker_keycloak_url_is_not_the_backend_container():
    url = dotenv_values(DOCKER_ENV)["KEYCLOAK_SERVER_URL"]
    host = urlsplit(url).hostname
    assert host not in LOOPBACK | {
        "0.0.0.0"
    }, "KEYCLOAK_SERVER_URL points at the backend container itself"
    if host == "host.docker.internal":
        extra_hosts = _compose()["services"]["sindit"].get("extra_hosts", [])
        if isinstance(extra_hosts, dict):
            extra_hosts = [f"{k}:{v}" for k, v in extra_hosts.items()]
        assert "host.docker.internal:host-gateway" in extra_hosts


def test_docker_keycloak_client_secret_comes_from_the_environment():
    committed = bool(dotenv_values(DOCKER_ENV).get("KEYCLOAK_CLIENT_SECRET"))
    assert not committed, "docker_environment_backend.env holds a client secret"
    environment = _compose()["services"]["sindit"].get("environment", {})
    if isinstance(environment, list):
        environment = dict(item.split("=", 1) for item in environment)
    assert re.fullmatch(
        r"\$\{KEYCLOAK_CLIENT_SECRET(:?-[^}]*)?\}",
        str(environment.get("KEYCLOAK_CLIENT_SECRET", "")),
    ), "docker-compose.yaml does not pass KEYCLOAK_CLIENT_SECRET from the shell"
