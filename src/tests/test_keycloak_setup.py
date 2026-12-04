"""Keycloak image and realm import (plan step B1.7b: BE-08, BE-10, BE-65, BE-68).

These tests read the committed files in `keycloak/`; they need neither Docker
nor a running Keycloak. The `docker compose config` checks run only where the
Docker CLI with the Compose plugin is installed (it does not need the daemon).
The entrypoint runs under bash with stand-ins for PostgreSQL, `su` and
Keycloak.

Secrets and personal data are never printed: a failing check names the place
(JSON path, file) only, never the value.
"""

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml
from dotenv import dotenv_values

REPO = Path(__file__).resolve().parents[2]
KEYCLOAK = REPO / "keycloak"
REALM = KEYCLOAK / "import" / "sindit-realm.json"
COMPOSE = KEYCLOAK / "docker-compose.keycloak.yaml"
ENTRYPOINT = KEYCLOAK / "entrypoint.sh"
DOCKERFILE = KEYCLOAK / "Dockerfile"
ENV_EXAMPLE = KEYCLOAK / ".env.example"
README = KEYCLOAK / "README.md"
DEV_ENV = (
    REPO
    / "src"
    / "sindit"
    / "environment_and_configuration"
    / "dev_environment_backend.env"
)

LOOPBACK = {"127.0.0.1", "::1", "[::1]", "localhost"}
PLACEHOLDER = re.compile(r"\$\{([A-Z][A-Z0-9_]*)\}")

# Realm fields that hold key material, secrets or credentials. Each one must be
# absent, empty, or an environment placeholder (`${VARIABLE}`).
SECRET_FIELDS = {
    "privateKey",
    "certificate",
    "secret",
    "secretData",
    "credentialData",
    "hashedSaltedValue",
    "salt",
    "password",
    "credentials",
    "kid",
}
# Personal data of user accounts.
PERSONAL_FIELDS = {"email", "firstName", "lastName"}
EMAIL = re.compile(r"[^\s\"'@]+@[^\s\"'@]+\.[A-Za-z]{2,}")
PEM = re.compile(r"-----BEGIN [A-Z ]+-----")
BASE64_BLOB = re.compile(r"[A-Za-z0-9+/]{64,}={0,2}")
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
TOKEN_LIKE = re.compile(r"[A-Za-z0-9_\-]{20,}")


def _realm():
    return json.loads(REALM.read_text(encoding="utf-8"))


def _walk(node, path="$"):
    """Yields (json path, key, value) for every object member, depth first."""
    if isinstance(node, dict):
        for key, value in node.items():
            child = f"{path}.{key}"
            yield child, key, value
            yield from _walk(value, child)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _walk(value, f"{path}[{index}]")


def _strings(node, path="$"):
    if isinstance(node, str):
        yield path, node
    elif isinstance(node, dict):
        for key, value in node.items():
            yield from _strings(value, f"{path}.{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _strings(value, f"{path}[{index}]")


def _is_empty_or_placeholder(value):
    if value in (None, "", [], {}):
        return True
    if isinstance(value, list):
        return all(_is_empty_or_placeholder(item) for item in value)
    return isinstance(value, str) and PLACEHOLDER.fullmatch(value) is not None


def _looks_like_key_material(text):
    if PEM.search(text) or BASE64_BLOB.search(text):
        return True
    for match in TOKEN_LIKE.finditer(text):
        token = match.group(0)
        if UUID.fullmatch(token.lower()):
            continue
        classes = sum(
            bool(re.search(pattern, token)) for pattern in ("[a-z]", "[A-Z]", "[0-9]")
        )
        if classes == 3:
            return True
    return False


# --- BE-08: no keys, secrets, users or credentials in the realm import -------

# Every file in import/, not only the one the image copies: a second realm or a
# user export placed there must not hold secrets or personal data either.
IMPORT_FILES = sorted((KEYCLOAK / "import").glob("*.json"))
import_files = pytest.mark.parametrize(
    "path", IMPORT_FILES, ids=[path.name for path in IMPORT_FILES]
)


def _load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _realms(data):
    """A realm export holds one realm or a list of realms."""
    return data if isinstance(data, list) else [data]


def test_import_folder_holds_the_realm_file():
    assert REALM in IMPORT_FILES


@import_files
def test_import_has_no_users(path):
    for realm in _realms(_load(path)):
        for field in ("users", "federatedUsers"):
            present = bool(realm.get(field))  # never shown: personal data
            assert not present, f"{path.name} contains {field}"


@import_files
def test_import_has_no_secret_or_credential_values(path):
    found = [
        json_path
        for json_path, key, value in _walk(_load(path))
        if key in SECRET_FIELDS and not _is_empty_or_placeholder(value)
    ]
    assert not found, "secret or credential values at: " + ", ".join(found)


@import_files
def test_import_has_no_realm_keys(path):
    """Keycloak generates the realm keys itself; none are imported."""
    for realm in _realms(_load(path)):
        components = realm.get("components") or {}
        present = bool(components.get("org.keycloak.keys.KeyProvider"))
        assert not present, f"{path.name} contains key providers"


@import_files
def test_import_has_no_key_material_anywhere(path):
    found = [
        json_path
        for json_path, text in _strings(_load(path))
        if _looks_like_key_material(text)
    ]
    assert not found, "values that look like key material at: " + ", ".join(found)


@import_files
def test_import_has_no_personal_data(path):
    data = _load(path)
    found = [json_path for json_path, key, _ in _walk(data) if key in PERSONAL_FIELDS]
    found += [json_path for json_path, text in _strings(data) if EMAIL.search(text)]
    assert not found, "personal data at: " + ", ".join(found)


def test_image_copies_only_the_reviewed_realm_file():
    copies = [
        line.split()
        for line in DOCKERFILE.read_text().splitlines()
        if line.strip().startswith(("COPY", "ADD"))
    ]
    sources = [word for words in copies for word in words[1:-1]]
    from_import = [source for source in sources if source.startswith("import")]
    assert from_import == ["import/sindit-realm.json"]


def test_key_material_check_catches_what_it_must():
    """The checks above find an exported key, client secret and account."""
    assert _looks_like_key_material("MIIEowIBAAKCAQEA" + "x" * 60)
    assert _looks_like_key_material("Ab3dEf6hIj9kLm2nOp5qRs8t")
    assert not _looks_like_key_material("f3603caa-a47c-46d5-890d-936abdb3c882")
    assert not _looks_like_key_material("${role_default-roles}")
    assert not _looks_like_key_material("require.password.update.after.registration")
    assert not _is_empty_or_placeholder(["ab"])
    assert _is_empty_or_placeholder("${KEYCLOAK_CLIENT_SECRET}")
    assert EMAIL.search("someone@example.org")


def test_sindit_client_secret_comes_from_the_environment():
    clients = {client["clientId"]: client for client in _realm()["clients"]}
    sindit = clients["sindit"]
    assert sindit["publicClient"] is False
    # Compared without being shown: a failure must not print a secret.
    from_environment = sindit.get("secret") == "${KEYCLOAK_CLIENT_SECRET}"
    assert (
        from_environment
    ), "the sindit client's secret is not ${KEYCLOAK_CLIENT_SECRET}"
    assert "client.secret.creation.time" not in sindit.get("attributes", {})


def _compose():
    return yaml.safe_load(COMPOSE.read_text())


def _compose_environment():
    environment = _compose()["services"]["keycloak"].get("environment", {})
    if isinstance(environment, list):
        environment = dict(item.split("=", 1) for item in environment)
    return {key: str(value) for key, value in environment.items()}


def _required(expression, name):
    """True if *expression* is `${name:?...}` (Compose stops when it is empty)."""
    return re.fullmatch(r"\$\{" + name + r":\?[^}]*\}", expression) is not None


def _entrypoint_requires(name):
    return re.search(
        r"^:\s+\"\$\{" + name + r":\?[^}]*\}\"", ENTRYPOINT.read_text(), re.MULTILINE
    )


def test_every_realm_placeholder_is_required_by_compose_and_entrypoint():
    """Keycloak fills `${VARIABLE}` in the import from its environment; an unset
    one must stop the start instead of becoming a known client secret."""
    names = {
        match.group(1)
        for path, key, value in _walk(_realm())
        if key in SECRET_FIELDS and isinstance(value, str)
        for match in [PLACEHOLDER.fullmatch(value)]
        if match
    }
    assert names == {"KEYCLOAK_CLIENT_SECRET"}
    environment = _compose_environment()
    for name in names:
        assert _required(environment.get(name, ""), name), f"{name} not required"
        assert _entrypoint_requires(name), f"entrypoint does not require {name}"


def test_backend_dev_env_holds_no_client_secret():
    """The realm's former client secret was also in the backend's dev env file;
    a developer sets the value of their own Keycloak locally instead."""
    committed = bool(dotenv_values(DEV_ENV).get("KEYCLOAK_CLIENT_SECRET"))
    assert not committed, "dev_environment_backend.env holds a client secret"


# --- BE-65: TLS outside local development, brute-force protection ------------


def test_realm_requires_tls_for_external_requests():
    assert _realm()["sslRequired"] in ("external", "all")


def test_realm_has_brute_force_protection():
    assert _realm()["bruteForceProtected"] is True


def test_entrypoint_does_not_switch_off_tls():
    text = ENTRYPOINT.read_text()
    assert not re.search(r"sslRequired\s*=\s*NONE", text, re.IGNORECASE)


def _host_ips(ports):
    ips = []
    for entry in ports or []:
        if isinstance(entry, dict):
            ips.append((entry.get("host_ip") or None, str(entry.get("target"))))
            continue
        entry = str(entry).split("/")[0]
        parts = entry.rsplit(":", 2)
        ips.append((parts[0] if len(parts) == 3 else None, parts[-1]))
    return ips


def test_management_port_is_published_on_loopback_only():
    ports = _compose()["services"]["keycloak"].get("ports")
    for host_ip, target in _host_ips(ports):
        if target == "9000":
            assert host_ip in LOOPBACK, "management port 9000 on all interfaces"


# --- BE-10: one set of variable names, no example admin password -------------


def test_compose_passes_the_hostname_and_keeps_it_strict():
    environment = _compose_environment()
    assert _required(environment.get("KC_HOSTNAME", ""), "KC_HOSTNAME")
    assert environment.get("KC_HOSTNAME_STRICT", "true").lower() != "false"


def test_admin_password_has_no_example_value():
    example = dotenv_values(ENV_EXAMPLE)
    for name in ("KC_BOOTSTRAP_ADMIN_PASSWORD", "KEYCLOAK_CLIENT_SECRET"):
        assert name in example, f".env.example does not name {name}"
        has_value = bool(example[name])  # never shown
        assert not has_value, f".env.example sets an example {name}"


def _variables_in(text):
    return set(re.findall(r"\b(?:KC|KEYCLOAK)_[A-Z0-9_]*[A-Z0-9]\b", text))


def test_readme_names_only_variables_the_setup_reads():
    known = set()
    for path in (COMPOSE, ENTRYPOINT, DOCKERFILE, ENV_EXAMPLE):
        known |= _variables_in(path.read_text())
    unknown = sorted(_variables_in(README.read_text()) - known)
    assert not unknown, "README names variables nothing reads: " + ", ".join(unknown)


def _docker_compose_config(env_file, tmp_path):
    """`docker compose config` for the Keycloak compose, with variables taken
    only from *env_file* (not from the caller's shell, nor a local `.env`)."""
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("Docker CLI not installed")
    # Variables the compose file reads come from env_file only.
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("KC_", "KEYCLOAK_"))
        and key not in ("STARTUP_TIMEOUT", "STOP_GRACE")
    }
    try:
        result = subprocess.run(
            [docker, "compose", "--env-file", str(env_file), "-f", str(COMPOSE)]
            + ["config", "--format", "json"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        pytest.skip(f"docker compose config could not run: {type(error).__name__}")
    if result.returncode != 0 and (
        "is not a docker command" in result.stderr or "unknown command" in result.stderr
    ):
        pytest.skip("Docker Compose plugin not installed")
    return result


def _env_file(tmp_path, **overrides):
    values = dict(dotenv_values(ENV_EXAMPLE))
    values.update(overrides)
    path = tmp_path / "test.env"
    path.write_text("".join(f"{key}={value or ''}\n" for key, value in values.items()))
    return path


def _failure(result):
    """Exit code and error text only: the output can hold the values."""
    return result.returncode, result.stderr if result.returncode else ""


def test_compose_stops_when_env_example_is_copied_unchanged(tmp_path):
    code, stderr = _failure(_docker_compose_config(_env_file(tmp_path), tmp_path))
    assert code != 0, "docker compose config accepts .env.example unchanged"
    # Two values are missing; Compose may name either one first.
    assert "KC_BOOTSTRAP_ADMIN_PASSWORD" in stderr or "KEYCLOAK_CLIENT_SECRET" in stderr


def test_compose_stops_when_the_admin_password_is_unset(tmp_path):
    env_file = _env_file(
        tmp_path, KEYCLOAK_CLIENT_SECRET="set-in-test", KC_BOOTSTRAP_ADMIN_PASSWORD=""
    )
    code, stderr = _failure(_docker_compose_config(env_file, tmp_path))
    assert code != 0, "docker compose config accepts an empty admin password"
    assert "KC_BOOTSTRAP_ADMIN_PASSWORD" in stderr


def test_compose_stops_when_the_client_secret_is_unset(tmp_path):
    env_file = _env_file(
        tmp_path, KC_BOOTSTRAP_ADMIN_PASSWORD="set-in-test", KEYCLOAK_CLIENT_SECRET=""
    )
    code, stderr = _failure(_docker_compose_config(env_file, tmp_path))
    assert code != 0, "docker compose config accepts an empty client secret"
    assert "KEYCLOAK_CLIENT_SECRET" in stderr


def test_compose_config_with_the_required_values(tmp_path):
    env_file = _env_file(
        tmp_path,
        KC_BOOTSTRAP_ADMIN_PASSWORD="set-in-test",
        KEYCLOAK_CLIENT_SECRET="set-in-test",
    )
    result = _docker_compose_config(env_file, tmp_path)
    succeeded = result.returncode == 0
    assert succeeded, "docker compose config failed"
    service = json.loads(result.stdout)["services"]["keycloak"]
    environment = service["environment"]
    hostname = environment.get("KC_HOSTNAME")
    assert hostname == dotenv_values(ENV_EXAMPLE)["KC_HOSTNAME"]
    assert environment.get("KC_HOSTNAME_STRICT", "true") != "false"
    passed = environment.get("KEYCLOAK_CLIENT_SECRET") == "set-in-test"
    assert passed, "KEYCLOAK_CLIENT_SECRET is not passed to Keycloak"
    for port in service["ports"]:
        if str(port["target"]) == "9000":
            assert port.get("host_ip") in LOOPBACK


# --- BE-68: the entrypoint gives up after a bounded time ----------------------

posix_bash = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None,
    reason="runs the entrypoint with bash on a POSIX system",
)
READY_SCRIPT = KEYCLOAK / "keycloak-ready.sh"

# A stand-in for Keycloak's management interface: answers every request with
# the given status, for the given number of seconds (0: until killed). With
# status "silent" it accepts connections but never answers.
HTTP_STAND_IN = r"""
import socket, sys, time
port, status, lifetime = int(sys.argv[1]), sys.argv[2], float(sys.argv[3])
delay = float(sys.argv[4]) if len(sys.argv) > 4 else 0
server = socket.socket()
server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
server.bind(("127.0.0.1", port))
server.listen()
server.settimeout(0.2)
end = time.monotonic() + lifetime if lifetime else None
held = []
while end is None or time.monotonic() < end:
    try:
        conn, _ = server.accept()
    except socket.timeout:
        continue
    if status == "silent":
        held.append(conn)
        continue
    with conn:
        conn.settimeout(2)
        try:
            request = conn.recv(4096).decode("latin-1")
        except OSError:
            request = ""
        time.sleep(delay)
        # Only Keycloak's readiness endpoint answers with the given status.
        ready_path = request.startswith("GET /health/ready ")
        reply = "HTTP/1.1 %s X\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        conn.sendall((reply % (status if ready_path else "404")).encode())
"""


# The environment variables the Keycloak stand-in records.
RECORDED = ("KC_PROXY_HEADERS", "KC_PROXY_TRUSTED_ADDRESSES")


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _stub(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(0o755)


@pytest.fixture
def http_stand_in(tmp_path):
    script = tmp_path / "http_stand_in.py"
    script.write_text(HTTP_STAND_IN)

    def command(status, lifetime=0, delay=0):
        """Shell words that run the stand-in on $KC_HTTP_MANAGEMENT_PORT."""
        return (
            f'"{sys.executable}" "{script}" "$KC_HTTP_MANAGEMENT_PORT" '
            f"{status} {lifetime} {delay}"
        )

    return command


@pytest.fixture
def stand_in(tmp_path):
    """The entrypoint with PostgreSQL, `su`, `chown`, `install` and Keycloak
    replaced by scripts under tmp_path. Returns a function that runs it."""
    root = tmp_path / "root"
    bin_dir = tmp_path / "bin"
    pg_bin = root / "usr/lib/postgresql/16/bin"
    kc_bin = root / "opt/keycloak/bin"
    state = tmp_path / "state"
    state.mkdir()
    # `su -s /bin/bash postgres -c "<command>"` runs <command> as the caller.
    # Like util-linux su, it stays in between: it forwards TERM to the command
    # and kills it two seconds later.
    _stub(
        bin_dir / "su",
        'while [ "$1" != "-c" ]; do shift; done\n'
        'bash -c "$2" &\n'
        "child=$!\n"
        "trap 'kill -TERM $child 2>/dev/null; sleep 2; "
        "kill -KILL $child 2>/dev/null; exit 143' TERM\n"
        "wait $child\n",
    )
    # `setpriv --reuid=... <command...>` execs the command.
    _stub(
        bin_dir / "setpriv",
        'while [ "${1#--}" != "$1" ]; do shift; done\nexec "$@"\n',
    )
    _stub(bin_dir / "install", 'mkdir -p "${@: -1}"\n')
    _stub(pg_bin / "initdb", "exit 0\n")
    _stub(
        pg_bin / "pg_isready",
        f'[ -f "{state}/pg-never-ready" ] && exit 2\n[ -f "{state}/postgres.pid" ]\n',
    )
    _stub(pg_bin / "createdb", "exit 0\n")
    script = tmp_path / "entrypoint.sh"
    script.write_text(
        ENTRYPOINT.read_text()
        .replace("/usr/lib/postgresql", str(root / "usr/lib/postgresql"))
        .replace("/opt/keycloak", str(root / "opt/keycloak"))
        .replace("/usr/local/bin/keycloak-ready", str(READY_SCRIPT))
    )

    def run(
        keycloak_body,
        timeout_seconds=3,
        pg_ready=True,
        postgres_body="exec sleep 300\n",
        psql_body="exit 0\n",
        chown_body="exit 0\n",
        stop_grace=20,
        extra_env=None,
        wait=60,
    ):
        if not pg_ready:
            (state / "pg-never-ready").touch()
        _stub(
            pg_bin / "postgres", f'echo $$ > "{state}/postgres.pid"\n' + postgres_body
        )
        _stub(pg_bin / "psql", psql_body)
        _stub(bin_dir / "chown", chown_body)
        _stub(
            kc_bin / "kc.sh",
            f'echo $$ > "{state}/keycloak.pid"\n'
            # Only the variables under test, never the whole environment.
            f'for name in {" ".join(RECORDED)}; do\n'
            f'    [ -n "${{!name+set}}" ] && echo "$name=${{!name}}"\n'
            f'done > "{state}/keycloak.env"\n' + keycloak_body,
        )
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("KC_", "KEYCLOAK_"))
        }
        env.update(
            PATH=f"{bin_dir}:{env.get('PATH', '/usr/bin:/bin')}",
            PGDATA=str(tmp_path / "pgdata"),
            KC_DB_USERNAME="keycloak",
            KC_DB_PASSWORD="set-in-test",
            KC_BOOTSTRAP_ADMIN_USERNAME="admin",
            KC_BOOTSTRAP_ADMIN_PASSWORD="set-in-test",
            KEYCLOAK_CLIENT_SECRET="set-in-test",
            KC_HOSTNAME="http://localhost:8081",
            KC_HTTP_MANAGEMENT_PORT=str(_free_port()),
            STARTUP_TIMEOUT=str(timeout_seconds),
            STOP_GRACE=str(stop_grace),
        )
        env.update(extra_env or {})
        started = time.monotonic()
        result = subprocess.run(
            ["bash", str(script)],
            env=env,
            capture_output=True,
            text=True,
            timeout=wait,
        )
        return result, time.monotonic() - started

    def pid_alive(name):
        pid_file = state / f"{name}.pid"
        if not pid_file.exists():
            return False
        try:
            os.kill(int(pid_file.read_text()), 0)
        except ProcessLookupError:
            return False
        return True

    def keycloak_env():
        """The environment Keycloak was started with (None: not started)."""
        env_file = state / "keycloak.env"
        if not env_file.exists():
            return None
        return dict(
            line.split("=", 1)
            for line in env_file.read_text().splitlines()
            if "=" in line
        )

    run.pid_alive = pid_alive
    run.keycloak_env = keycloak_env
    run.state = state
    yield run
    for name in ("postgres", "keycloak"):
        pid_file = state / f"{name}.pid"
        if pid_file.exists():
            try:
                os.kill(int(pid_file.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


def _assert_both_stopped(stand_in):
    assert not stand_in.pid_alive("keycloak"), "Keycloak left running"
    assert not stand_in.pid_alive("postgres"), "PostgreSQL left running"


@posix_bash
def test_entrypoint_gives_up_when_keycloak_never_listens(stand_in):
    result, elapsed = stand_in("exec sleep 300\n", timeout_seconds=3)
    assert result.returncode != 0
    assert "Keycloak not ready after 3 s" in result.stderr
    assert elapsed < 30
    _assert_both_stopped(stand_in)


@posix_bash
def test_entrypoint_gives_up_when_keycloak_listens_but_is_not_ready(
    stand_in, http_stand_in
):
    """An open management port is not readiness: /health/ready must say 200."""
    result, elapsed = stand_in(f"exec {http_stand_in(503)}\n", timeout_seconds=4)
    assert "Keycloak ready" not in result.stdout
    assert result.returncode != 0
    assert "Keycloak not ready after 4 s" in result.stderr
    assert elapsed < 30
    _assert_both_stopped(stand_in)


@posix_bash
def test_entrypoint_gives_up_when_postgres_never_gets_ready(stand_in):
    result, elapsed = stand_in("exec sleep 300\n", pg_ready=False)
    assert result.returncode != 0
    assert "PostgreSQL not ready after 3 s" in result.stderr
    assert elapsed < 30
    _assert_both_stopped(stand_in)


@posix_bash
def test_entrypoint_gives_up_when_a_setup_command_hangs(stand_in):
    result, elapsed = stand_in("exec sleep 300\n", psql_body="exec sleep 300\n")
    assert result.returncode != 0
    assert "Creating the database user failed or took longer" in result.stderr
    assert elapsed < 30
    assert not stand_in.pid_alive("keycloak"), "Keycloak was started"
    assert not stand_in.pid_alive("postgres"), "PostgreSQL left running"


@posix_bash
def test_entrypoint_stops_when_keycloak_exits_during_startup(stand_in):
    result, elapsed = stand_in("exit 3\n", timeout_seconds=60)
    assert result.returncode != 0
    assert "Keycloak exited during startup" in result.stderr
    assert elapsed < 30, "waited for the timeout although Keycloak had exited"
    _assert_both_stopped(stand_in)


@posix_bash
def test_entrypoint_stops_when_postgres_exits_while_keycloak_starts(stand_in):
    result, elapsed = stand_in(
        "exec sleep 300\n", timeout_seconds=60, postgres_body="sleep 3\nexit 1\n"
    )
    assert result.returncode != 0
    assert "PostgreSQL exited during startup" in result.stderr
    assert elapsed < 30, "waited for the timeout although PostgreSQL had exited"
    _assert_both_stopped(stand_in)


@posix_bash
def test_entrypoint_kills_a_keycloak_that_ignores_term(stand_in):
    result, elapsed = stand_in(
        "trap '' TERM\nexec sleep 300\n", timeout_seconds=3, stop_grace=2
    )
    assert result.returncode != 0
    assert "Still running after 2 s; killing" in result.stderr
    assert elapsed < 30
    _assert_both_stopped(stand_in)


@posix_bash
def test_entrypoint_runs_until_keycloak_exits_after_startup(stand_in, http_stand_in):
    """Once ready, the entrypoint supervises both processes; when one exits,
    it stops the other and exits non-zero, so the restart policy applies."""
    result, _ = stand_in(f"exec {http_stand_in(200, lifetime=3)}\n", timeout_seconds=20)
    assert "Keycloak ready" in result.stdout
    assert result.returncode != 0
    assert "PostgreSQL or Keycloak exited" in result.stderr
    _assert_both_stopped(stand_in)


@posix_bash
def test_entrypoint_gives_up_when_setting_the_owner_hangs(stand_in):
    result, elapsed = stand_in("exec sleep 300\n", chown_body="exec sleep 300\n")
    assert result.returncode != 0
    assert "Setting the data folder's owner failed or took longer" in result.stderr
    assert elapsed < 30
    assert stand_in.keycloak_env() is None, "Keycloak was started"
    assert not stand_in.pid_alive("postgres"), "PostgreSQL was started"


@posix_bash
def test_entrypoint_does_not_accept_a_ready_answer_after_the_deadline(
    stand_in, http_stand_in
):
    """A probe that is still running at the deadline is cut off: a 200 that
    arrives later does not count."""
    result, elapsed = stand_in(
        f"exec {http_stand_in(200, delay=4)}\n", timeout_seconds=2, wait=40
    )
    assert "Keycloak ready" not in result.stdout
    assert result.returncode != 0
    assert "Keycloak not ready after 2 s" in result.stderr
    _assert_both_stopped(stand_in)


@posix_bash
def test_entrypoint_gives_postgres_the_whole_grace_period(stand_in):
    """TERM reaches the postmaster itself (not su, which would kill it two
    seconds later), so a slow but clean shutdown completes."""
    clean = stand_in.state / "postgres-clean"
    postgres = (
        f"trap 'sleep 4; touch \"{clean}\"; kill $!; exit 0' TERM\n"
        "sleep 300 &\nwait $!\n"
    )
    result, _ = stand_in("exec sleep 300\n", postgres_body=postgres, stop_grace=20)
    assert result.returncode != 0
    assert clean.exists(), "PostgreSQL was killed before it finished shutting down"
    _assert_both_stopped(stand_in)


def test_compose_stop_period_is_longer_than_the_grace(tmp_path):
    env_file = _env_file(
        tmp_path,
        KC_BOOTSTRAP_ADMIN_PASSWORD="set-in-test",
        KEYCLOAK_CLIENT_SECRET="set-in-test",
        STOP_GRACE="17",
    )
    result = _docker_compose_config(env_file, tmp_path)
    succeeded = result.returncode == 0
    assert succeeded, "docker compose config failed"
    service = json.loads(result.stdout)["services"]["keycloak"]
    assert service["environment"]["STOP_GRACE"] == "17", "STOP_GRACE not passed"
    grace = int(service["environment"]["STOP_GRACE"])
    period = service["stop_grace_period"]
    seconds = int(period[:-1]) if period.endswith("s") else None
    assert seconds is not None and seconds > grace


def _ready_check(port):
    env = dict(os.environ, KC_HTTP_MANAGEMENT_PORT=str(port))
    started = time.monotonic()
    result = subprocess.run(
        ["bash", str(READY_SCRIPT)], env=env, capture_output=True, timeout=30
    )
    return result.returncode, time.monotonic() - started


@posix_bash
@pytest.mark.parametrize(
    "status, ready", [("200", True), ("503", False), ("silent", False)]
)
def test_ready_check_needs_a_200_from_health_ready(tmp_path, status, ready):
    port = _free_port()
    script = tmp_path / "http_stand_in.py"
    script.write_text(HTTP_STAND_IN)
    server = subprocess.Popen([sys.executable, str(script), str(port), status, "0"])
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.1)
        code, elapsed = _ready_check(port)
    finally:
        server.kill()
        server.wait()
    assert (code == 0) is ready
    assert elapsed < 10, "the ready check is not time-limited"


@posix_bash
def test_ready_check_fails_without_a_listener():
    code, _ = _ready_check(_free_port())
    assert code != 0


def test_image_and_compose_use_the_ready_check():
    dockerfile = DOCKERFILE.read_text()
    assert "COPY keycloak-ready.sh /usr/local/bin/keycloak-ready" in dockerfile
    assert "/usr/local/bin/keycloak-ready" in ENTRYPOINT.read_text()
    healthcheck = _compose()["services"]["keycloak"]["healthcheck"]["test"]
    assert healthcheck == ["CMD", "/usr/local/bin/keycloak-ready"]


def test_entrypoint_requires_the_admin_and_hostname_variables():
    text = ENTRYPOINT.read_text()
    for name in (
        "KC_DB_USERNAME",
        "KC_DB_PASSWORD",
        "KC_BOOTSTRAP_ADMIN_USERNAME",
        "KC_BOOTSTRAP_ADMIN_PASSWORD",
    ):
        assert _entrypoint_requires(name), f"entrypoint does not require {name}"
    assert "KC_HOSTNAME" in text


# --- Build context: the operator's .env stays out (review of !15) ------------


@pytest.mark.parametrize("path", [".env", ".env.local", "import/extra-realm.json"])
def test_keycloak_build_context_leaves_out_local_files(path):
    from .test_docker_defaults import _excluded_from_context

    excluded = _excluded_from_context(path, KEYCLOAK / ".dockerignore")
    assert excluded, f"keycloak/{path} would be sent to the build daemon"


@pytest.mark.parametrize(
    "path",
    ["Dockerfile", "entrypoint.sh", "keycloak-ready.sh", "import/sindit-realm.json"],
)
def test_keycloak_build_context_keeps_what_the_image_needs(path):
    from .test_docker_defaults import _excluded_from_context

    assert (KEYCLOAK / path).exists()
    assert not _excluded_from_context(path, KEYCLOAK / ".dockerignore")


# --- Forwarded headers only from the proxy (review of !15) --------------------


def test_compose_reads_no_forwarded_headers_by_default():
    trusted = _compose_environment().get("KC_PROXY_TRUSTED_ADDRESSES", "")
    assert trusted == "${KC_PROXY_TRUSTED_ADDRESSES:-}"
    assert "KC_PROXY_HEADERS" not in _compose_environment()
    for line in DOCKERFILE.read_text().splitlines():
        assert not line.startswith("ENV KC_PROXY_HEADERS"), "image trusts headers"


@posix_bash
def test_entrypoint_ignores_forwarded_headers_without_a_proxy_address(stand_in):
    stand_in("exit 3\n", extra_env={"KC_PROXY_TRUSTED_ADDRESSES": ""})
    env = stand_in.keycloak_env()
    assert env is not None, "Keycloak was not started"
    assert "KC_PROXY_HEADERS" not in env
    assert "KC_PROXY_TRUSTED_ADDRESSES" not in env


@posix_bash
def test_entrypoint_reads_forwarded_headers_from_the_proxy_only(stand_in):
    stand_in("exit 3\n", extra_env={"KC_PROXY_TRUSTED_ADDRESSES": "172.18.0.1"})
    env = stand_in.keycloak_env()
    assert env["KC_PROXY_HEADERS"] == "xforwarded"
    assert env["KC_PROXY_TRUSTED_ADDRESSES"] == "172.18.0.1"


@posix_bash
def test_entrypoint_refuses_forwarded_headers_from_anyone(stand_in):
    result, _ = stand_in("exit 3\n", extra_env={"KC_PROXY_HEADERS": "xforwarded"})
    assert result.returncode != 0
    assert "KC_PROXY_HEADERS needs KC_PROXY_TRUSTED_ADDRESSES" in result.stderr
    assert stand_in.keycloak_env() is None, "Keycloak was started"


def test_readme_proxy_overwrites_x_forwarded_for():
    text = README.read_text()
    assert "$proxy_add_x_forwarded_for" not in text
    assert re.search(r"X-Forwarded-For\s+\$remote_addr;", text)
