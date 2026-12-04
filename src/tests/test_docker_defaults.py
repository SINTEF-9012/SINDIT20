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


def _docker_compose_config(extra_env, tmp_path):
    """`docker compose config` with KEYCLOAK_* taken from *extra_env* only (not
    from the caller's shell, nor from an operator's `.env` next to the file)."""
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("Docker CLI not installed")
    env = {k: v for k, v in os.environ.items() if not k.startswith("KEYCLOAK_")}
    env.update(extra_env)
    empty_env_file = tmp_path / "empty.env"
    empty_env_file.write_text("")
    command = [docker, "compose", "--env-file", str(empty_env_file), "-f"]
    try:
        result = subprocess.run(
            command + [str(COMPOSE), "config", "--format", "json"],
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


def test_docker_compose_config_publishes_graphdb_on_loopback_only(tmp_path):
    config = _docker_compose_config(
        {"KEYCLOAK_CLIENT_SECRET": "from-the-shell"}, tmp_path
    )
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


def test_docker_compose_config_has_no_client_secret_of_its_own(tmp_path):
    """Without KEYCLOAK_CLIENT_SECRET in the shell or a `.env`, Compose passes an
    empty value (no committed fallback, no value from the env file)."""
    config = _docker_compose_config({}, tmp_path)
    secret = config["services"]["sindit"]["environment"].get("KEYCLOAK_CLIENT_SECRET")
    empty = secret in (None, "")
    assert empty, "Compose sets a client secret without the operator's environment"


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


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_first_start_creates_an_owner_only_user_file(tmp_path, monkeypatch):
    """With nothing seeded, in-memory auth creates the account file itself; it
    holds password hashes once an account is added, so it is mode 0600 even in
    a folder Docker created with mode 0755 under umask 022."""
    from sindit.authentication.in_memory import InMemoryAuthService
    from sindit.common.vault.vault import FsVault

    data = tmp_path / "data"
    data.mkdir(mode=0o755)
    data.chmod(0o755)
    user_path = data / "user.json"
    monkeypatch.setenv("USER_PATH", str(user_path))
    monkeypatch.delenv("SECRET_KEY", raising=False)
    old_umask = os.umask(0o022)
    try:
        service = InMemoryAuthService(vault=FsVault(str(tmp_path / "vault")))
    finally:
        os.umask(old_umask)

    assert service.users_db == {}
    assert json.loads(user_path.read_text()) == {}
    assert stat.S_IMODE(user_path.stat().st_mode) == 0o600


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_existing_user_file_readable_by_others_is_restricted(tmp_path, monkeypatch):
    from sindit.authentication.in_memory import InMemoryAuthService
    from sindit.common.vault.vault import FsVault

    user_path = tmp_path / "user.json"
    user_path.write_text(json.dumps({"tester": {"username": "tester"}}))
    user_path.chmod(0o644)
    monkeypatch.setenv("USER_PATH", str(user_path))
    monkeypatch.delenv("SECRET_KEY", raising=False)

    service = InMemoryAuthService(vault=FsVault(str(tmp_path / "vault")))

    assert list(service.users_db) == ["tester"]
    assert stat.S_IMODE(user_path.stat().st_mode) == 0o600


def _load_upload_script(monkeypatch, password):
    import importlib.util

    if password is None:
        monkeypatch.delenv("SINDIT_PASSWORD", raising=False)
    else:
        monkeypatch.setenv("SINDIT_PASSWORD", password)
    spec = importlib.util.spec_from_file_location(
        "upload_script_under_test", REPO / "test_s3_upload_from_api.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sent_password(module, monkeypatch):
    sent = {}
    prompts = []

    class Response:
        status_code = 401
        text = ""

    def post(url, data=None, **kwargs):
        sent.update(data or {})
        return Response()

    def prompt(message=""):
        prompts.append(message)
        return "typed-at-the-prompt"

    monkeypatch.setattr(module.requests, "post", post)
    monkeypatch.setattr(module.getpass, "getpass", prompt)
    module.get_auth_token()
    return sent.get("password"), prompts


def test_upload_script_prompts_for_the_password_when_unset(monkeypatch):
    module = _load_upload_script(monkeypatch, None)
    password, prompts = _sent_password(module, monkeypatch)
    assert len(prompts) == 1
    sent_expected = (
        password == "typed-at-the-prompt"
    )  # never shown: could be a real one
    assert sent_expected, "the script sent another password"


def test_upload_script_uses_the_password_from_the_environment(monkeypatch):
    module = _load_upload_script(monkeypatch, "from-the-environment")
    password, prompts = _sent_password(module, monkeypatch)
    assert prompts == []
    sent_expected = (
        password == "from-the-environment"
    )  # never shown: could be a real one
    assert sent_expected, "the script sent another password"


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
        ".env",  # the operator's Compose .env with KEYCLOAK_CLIENT_SECRET (README)
        "keycloak/.env",
        "src/sindit/.env",
        "data_sindit/vault.properties",
        "data_sindit/user.json",
        "GraphDB/home/data/repositories/SINDIT/storage",
    ],
)
def test_image_build_context_leaves_out_local_secrets(path):
    assert _excluded_from_context(path), f"{path} would be sent to the build daemon"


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
    # No fallback value: a secret must never be committed as a default. The
    # value is matched without being shown (a failure must not print it).
    from_shell = bool(
        re.fullmatch(
            r"\$\{KEYCLOAK_CLIENT_SECRET(:?-)?\}",
            str(environment.get("KEYCLOAK_CLIENT_SECRET", "")),
        )
    )
    assert from_shell, "Compose must pass KEYCLOAK_CLIENT_SECRET with no fallback"
