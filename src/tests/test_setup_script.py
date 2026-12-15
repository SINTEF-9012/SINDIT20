"""The setup script, ./setup.sh (plan step B9.2).

The script runs here with a fake `docker` on PATH (it logs its arguments and
answers the version and the user checks), in a copy of the repository's
setup.sh and .env.example, with no terminal: what needs Docker or a person
(building, starting, the first user's password) is checked by hand (the merge
request says how). Secret values are never printed by a failing check.
"""

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
from dotenv import dotenv_values

REPO = Path(__file__).resolve().parents[2]
SETUP = REPO / "setup.sh"
ENV_EXAMPLE = REPO / ".env.example"

SECRETS = {
    "KC_DB_PASSWORD": 48,
    "KC_BOOTSTRAP_ADMIN_PASSWORD": 48,
    "KEYCLOAK_CLIENT_SECRET": 64,
}

FAKE_DOCKER = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_DOCKER_LOG"
case "$*" in
    "compose version --short") echo "${FAKE_COMPOSE_VERSION:-2.29.1}" ;;
    *"exec -T keycloak"*) cat >/dev/null; echo 1 ;;
    *"exec -T sindit"*) cat >/dev/null ;;
esac
exit 0
"""


@pytest.fixture
def checkout(tmp_path):
    """A repository copy with setup.sh and .env.example, a frontend checkout
    next to it, and a fake docker."""
    repo = tmp_path / "sindit"
    repo.mkdir()
    shutil.copy(SETUP, repo / "setup.sh")
    shutil.copy(ENV_EXAMPLE, repo / ".env.example")
    frontend = tmp_path / "sindit-frontend"
    frontend.mkdir()
    (frontend / "package.json").write_text("{}")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(0o755)
    return repo


def run(repo, *args, compose_version=None):
    env = {
        "PATH": f"{repo.parent / 'bin'}:/usr/bin:/bin",
        "HOME": str(repo.parent),
        "FAKE_DOCKER_LOG": str(repo.parent / "docker.log"),
    }
    if compose_version:
        env["FAKE_COMPOSE_VERSION"] = compose_version
    return subprocess.run(
        ["sh", str(repo / "setup.sh"), *args],
        cwd=repo.parent,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )


def env_of(repo):
    return dotenv_values(repo / ".env")


def docker_calls(repo):
    log = repo.parent / "docker.log"
    return log.read_text().splitlines() if log.exists() else []


def test_new_env_has_random_secrets_and_mode_0600(checkout):
    result = run(checkout)
    assert result.returncode == 0, result.stderr
    mode = stat.S_IMODE((checkout / ".env").stat().st_mode)
    assert mode == 0o600
    env = env_of(checkout)
    for name, length in SECRETS.items():
        assert re.fullmatch(f"[0-9a-f]{{{length}}}", env[name] or ""), name
    assert env["KC_BOOTSTRAP_ADMIN_USERNAME"] == "admin"
    assert env["COMPOSE_PROFILES"] == "keycloak,backend,frontend"
    assert env["USE_KEYCLOAK"] == "true"
    # Everything else is .env.example's.
    example = dotenv_values(ENV_EXAMPLE)
    for name, value in example.items():
        if name not in SECRETS:
            assert env[name] == value, name


def test_two_installations_get_different_secrets(checkout, tmp_path):
    assert run(checkout).returncode == 0
    first = env_of(checkout)
    (checkout / ".env").unlink()
    assert run(checkout).returncode == 0
    second = env_of(checkout)
    for name in SECRETS:
        assert first[name] != second[name], name


def test_running_again_changes_nothing(checkout):
    assert run(checkout).returncode == 0
    before = (checkout / ".env").read_bytes()
    result = run(checkout)
    assert result.returncode == 0, result.stderr
    assert (checkout / ".env").read_bytes() == before
    assert "has users already" in result.stdout


def test_existing_env_is_kept_and_only_missing_values_added(checkout):
    lines = ENV_EXAMPLE.read_text().splitlines()
    kept = []
    for line in lines:
        if line.startswith("KC_DB_PASSWORD="):
            line = "KC_DB_PASSWORD=my-own-db-password"
        elif line.startswith("SINDIT_FRONTEND_PORT="):
            line = "SINDIT_FRONTEND_PORT=15173"
        elif line.startswith("KC_BOOTSTRAP_ADMIN_USERNAME="):
            continue  # missing: added
        kept.append(line)
    kept.append("# my own comment")
    (checkout / ".env").write_text("\n".join(kept) + "\n")
    (checkout / ".env").chmod(0o644)

    result = run(checkout)

    assert result.returncode == 0, result.stderr
    assert stat.S_IMODE((checkout / ".env").stat().st_mode) == 0o600
    env = env_of(checkout)
    assert env["KC_DB_PASSWORD"] == "my-own-db-password"
    assert env["SINDIT_FRONTEND_PORT"] == "15173"
    assert env["KC_BOOTSTRAP_ADMIN_USERNAME"] == "admin"
    assert len(env["KC_BOOTSTRAP_ADMIN_PASSWORD"]) == 48
    assert len(env["KEYCLOAK_CLIENT_SECRET"]) == 64
    text = (checkout / ".env").read_text()
    assert "# my own comment" in text
    # Every line it had is still there, but the empty secrets it filled in.
    after = text.splitlines()
    for line in kept:
        if line not in ("KC_BOOTSTRAP_ADMIN_PASSWORD=", "KEYCLOAK_CLIENT_SECRET="):
            assert line in after
    assert "Added a random KC_BOOTSTRAP_ADMIN_PASSWORD" in result.stdout


def test_an_existing_env_keeps_its_option_without_flags(checkout):
    assert run(checkout, "--accounts", "--no-frontend").returncode == 0
    assert run(checkout).returncode == 0
    env = env_of(checkout)
    assert env["COMPOSE_PROFILES"] == "backend"
    assert env["USE_KEYCLOAK"] == "false"


@pytest.mark.parametrize(
    "flags, profiles, use_keycloak",
    [
        ([], "keycloak,backend,frontend", "true"),
        (["--keycloak"], "keycloak,backend,frontend", "true"),
        (["--accounts"], "backend,frontend", "false"),
        (["--no-frontend"], "keycloak,backend", "true"),
        (["--accounts", "--no-frontend"], "backend", "false"),
        (["--services-only"], "keycloak", "true"),
        (["--services-only", "--accounts"], "", "false"),
    ],
)
def test_options_choose_the_services(checkout, flags, profiles, use_keycloak):
    result = run(checkout, *flags)
    assert result.returncode == 0, result.stderr
    env = env_of(checkout)
    assert env["COMPOSE_PROFILES"] == profiles
    assert env["USE_KEYCLOAK"] == use_keycloak
    # Services of other options are stopped, the chosen ones started.
    calls = docker_calls(checkout)
    assert any(c.startswith("compose up -d --wait") for c in calls)
    stopped = set()
    for call in calls:
        if call.startswith("compose --profile") and " stop " in call:
            stopped.update(call.split(" stop ", 1)[1].split())
    chosen = profiles.split(",")
    expected = {"keycloak": "keycloak", "sindit": "backend", "frontend": "frontend"}
    assert stopped == {s for s, profile in expected.items() if profile not in chosen}


def test_services_only_prints_the_host_commands(checkout):
    result = run(checkout, "--services-only")
    assert result.returncode == 0, result.stderr
    assert "uv run --env-file .env --no-sync python src/sindit/run_sindit.py" in (
        result.stdout
    )
    assert (
        "PUBLIC_KEYCLOAK_ACCOUNT_URL=http://localhost:8081/realms/sindit/account"
        in (result.stdout)
    )
    assert "npm run dev" in result.stdout


def test_own_keycloak_takes_the_client_secret_from_env(checkout):
    # No terminal and no secret: nothing to generate it from.
    result = run(checkout, "--keycloak-url", "https://auth.example.org/")
    assert result.returncode == 1
    assert "KEYCLOAK_CLIENT_SECRET" in result.stderr
    assert not docker_calls(checkout)[2:]  # version and info only

    text = (checkout / ".env").read_text()
    (checkout / ".env").write_text(
        text.replace("KEYCLOAK_CLIENT_SECRET=\n", "KEYCLOAK_CLIENT_SECRET=from-kc\n")
    )
    result = run(checkout, "--keycloak-url", "https://auth.example.org/")
    assert result.returncode == 0, result.stderr
    env = env_of(checkout)
    assert env["KEYCLOAK_CLIENT_SECRET"] == "from-kc"
    assert env["KEYCLOAK_SERVER_URL"] == "https://auth.example.org"
    assert env["KC_HOSTNAME"] == "https://auth.example.org"
    assert env["COMPOSE_PROFILES"] == "backend,frontend"
    assert "add users there" in result.stdout
    assert not any("exec" in c for c in docker_calls(checkout))

    # Back to Keycloak in Docker: the URLs setup set are commented out again.
    result = run(checkout, "--keycloak")
    assert result.returncode == 0, result.stderr
    env = env_of(checkout)
    assert "KEYCLOAK_SERVER_URL" not in env and "KC_HOSTNAME" not in env
    assert env["KEYCLOAK_CLIENT_SECRET"] == "from-kc"


def test_secrets_never_reach_a_command_line(checkout):
    assert run(checkout).returncode == 0
    assert run(checkout, "--accounts").returncode == 0
    env = env_of(checkout)
    calls = "\n".join(docker_calls(checkout))
    assert "exec -T keycloak" in calls and "exec -T sindit" in calls
    for name in SECRETS:
        assert env[name] not in calls, name


def test_help_lists_options_and_commands(checkout):
    result = run(checkout, "--help")
    assert result.returncode == 0
    for word in [
        "--keycloak ",
        "--accounts",
        "--keycloak-url URL",
        "--no-frontend",
        "--services-only",
        "start",
        "stop",
        "status",
        "reset",
        "WSL",
    ]:
        assert word in result.stdout, word
    assert not (checkout / ".env").exists()
    assert not docker_calls(checkout)


@pytest.mark.parametrize(
    "args, message",
    [
        (["--accounts", "--keycloak-url", "https://a.example"], "exclude each other"),
        (["--no-frontend", "--services-only"], "exclude each other"),
        (["--keycloak-url", "auth.example.org"], "http:// or https://"),
        (["stop", "--accounts"], "options are for the set-up only"),
    ],
)
def test_conflicting_arguments_are_refused(checkout, args, message):
    result = run(checkout, *args)
    assert result.returncode == 1
    assert message in result.stderr
    assert not (checkout / ".env").exists()


def test_old_compose_is_refused(checkout):
    result = run(checkout, compose_version="2.19.0")
    assert result.returncode == 1
    assert "2.20 or later" in result.stderr
    assert not (checkout / ".env").exists()


def test_missing_frontend_checkout_names_the_clone_command(checkout):
    shutil.rmtree(checkout.parent / "sindit-frontend")
    result = run(checkout)
    assert result.returncode == 1
    assert "git clone https://" in result.stdout
    assert "--no-frontend" in result.stderr
    assert run(checkout, "--no-frontend").returncode == 0


def test_without_a_terminal_no_user_is_created_and_reset_refuses(checkout):
    fake = checkout.parent / "bin" / "docker"
    fake.write_text(FAKE_DOCKER.replace("echo 1 ;;", "echo 0 ;;"))
    result = run(checkout)
    assert result.returncode == 0, result.stderr
    assert "No user created (no terminal)" in result.stdout
    assert not any("keycloak-admin create" in c for c in docker_calls(checkout))

    result = run(checkout, "reset")
    assert result.returncode == 1
    assert "run it in a terminal" in result.stderr
    assert not any("down" in c for c in docker_calls(checkout))


def test_setup_is_executable_and_posix():
    assert os.access(SETUP, os.X_OK)
    assert SETUP.read_text().startswith("#!/bin/sh\n")


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="no shellcheck")
def test_shellcheck_is_clean():
    result = subprocess.run(
        ["shellcheck", str(SETUP)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stdout
