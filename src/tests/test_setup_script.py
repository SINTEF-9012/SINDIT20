"""The setup script, ./setup.sh (plan step B9.2).

The script runs here with a fake `docker` on PATH (it logs its arguments and
answers the version and the user checks), in a copy of the repository's
setup.sh and .env.example, with no terminal: what needs Docker or a person
(building, starting, the first user's password) is checked by hand (the merge
request says how). Secret values are never printed by a failing check.
"""

import json
import os
import pty
import re
import select
import signal
import shutil
import stat
import subprocess
import time
from pathlib import Path

import pytest
from dotenv import dotenv_values

REPO = Path(__file__).resolve().parents[2]
SETUP = REPO / "setup.sh"
ENV_EXAMPLE = REPO / ".env.example"
COMPOSE = REPO / "docker-compose.yaml"

SECRETS = {
    "KC_DB_PASSWORD": 48,
    "KC_BOOTSTRAP_ADMIN_PASSWORD": 48,
    "KEYCLOAK_CLIENT_SECRET": 64,
}

# What the fake Vault's init answers.
VAULT_UNSEAL_KEY = "a-fake-unseal-key"
VAULT_ROOT_TOKEN = "hvs.a-fake-root-token"

FAKE_DOCKER = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_DOCKER_LOG"
case "$*" in
    "compose version --short") echo "${FAKE_COMPOSE_VERSION:-2.29.1}" ;;
    # Vault (B9.8b): its state in $FAKE_VAULT; what the admin script read on
    # its standard input appended to $FAKE_VAULT.stdin.
    *"vault-admin state"*)
        cat >/dev/null; cat "$FAKE_VAULT" 2>/dev/null || echo uninitialized ;;
    *"vault-admin init"*)
        cat >/dev/null
        case ${FAKE_VAULT_INIT:-} in
            fails) exit 2 ;;
            lost) echo sealed > "$FAKE_VAULT"; exit 2 ;;
        esac
        echo sealed > "$FAKE_VAULT"
        printf '%s\\n' "$FAKE_UNSEAL_KEY" "$FAKE_ROOT_TOKEN" ;;
    *"vault-admin unseal"*)
        cat >> "$FAKE_VAULT.stdin"; echo unsealed > "$FAKE_VAULT" ;;
    *"vault-admin root-ok"*)
        IFS= read -r root; printf '%s\\n' "$root" >> "$FAKE_VAULT.stdin"
        [ "$root" = "$FAKE_ROOT_TOKEN" ] || exit 4 ;;
    *"vault-admin configure"*)
        IFS= read -r root; IFS= read -r current
        printf '%s\\n' "$root" "$current" >> "$FAKE_VAULT.stdin"
        [ "$root" = "$FAKE_ROOT_TOKEN" ] || exit 4
        case $current in
            hvs.backend-*) echo "$current" ;;
            *) echo "hvs.backend-$(od -An -tx1 -N4 /dev/urandom | tr -d ' ')" ;;
        esac ;;
    # Vault's volume exists while the fake Vault has a state.
    *"config --format json"*) printf '{\\n  "name": "sindit",\\n  "x": 1\\n}\\n' ;;
    "volume ls -q"*) [ ! -e "$FAKE_VAULT" ] || echo sindit_vault_data ;;
    *" down --volumes"*) rm -f "$FAKE_VAULT" ;;
    *"config --services"*)
        if [ -n "${FAKE_COMPOSE_SERVICES:-}" ]; then
            printf '%s\\n' $FAKE_COMPOSE_SERVICES
        else
            echo graphdb
            profiles=$(sed -n 's/^COMPOSE_PROFILES=//p' .env | tail -n 1)
            for p in $(echo "$profiles" | tr , ' '); do
                case $p in
                    vault) printf 'vault\\nvault-unseal\\n' ;;
                    keycloak) echo keycloak ;;
                    backend) echo sindit ;;
                    frontend) echo frontend ;;
                esac
            done
        fi ;;
    *"config sindit"*)
        v=${FAKE_COMPOSE_STORE:-$(sed -n 's/^USE_HASHICORP_VAULT=//p' .env | tail -n 1 |
            sed 's/[[:space:]]*#.*//; s/"//g')}
        echo "      USE_HASHICORP_VAULT: \\"${v:-false}\\"" ;;
    *"printenv USE_HASHICORP_VAULT"*)
        if [ -n "${FAKE_BACKEND_STORE:-}" ]; then echo "$FAKE_BACKEND_STORE"
        else sed -n 's/^USE_HASHICORP_VAULT=//p' .env | tail -n 1; fi ;;
    *"migrate.py"*)
        cat >> "$FAKE_VAULT.migrate"; exit "${FAKE_MIGRATE_EXIT:-0}" ;;
    *"exec -T keycloak"*) [ -t 0 ] || cat >/dev/null; echo 1 ;;
    *"first_account.py has-accounts"*)
        if [ -e "$FAKE_ACCOUNTS" ]; then echo accounts; else echo none; fi ;;
    *"first_account.py add"*) cat > "$FAKE_ACCOUNTS"; env > "$FAKE_ACCOUNTS.env" ;;
esac
exit 0
"""


@pytest.fixture
def checkout(tmp_path):
    """A repository copy with setup.sh, .env.example and docker-compose.yaml, a
    frontend checkout next to it, and a fake docker."""
    repo = tmp_path / "sindit"
    repo.mkdir()
    shutil.copy(SETUP, repo / "setup.sh")
    shutil.copy(ENV_EXAMPLE, repo / ".env.example")
    shutil.copy(COMPOSE, repo / "docker-compose.yaml")
    frontend = tmp_path / "sindit-frontend"
    frontend.mkdir()
    (frontend / "package.json").write_text("{}")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(0o755)
    return repo


def _env(repo, compose_version=None, extra_env=None):
    env = {
        "PATH": f"{repo.parent / 'bin'}:/usr/bin:/bin",
        "HOME": str(repo.parent),
        "FAKE_DOCKER_LOG": str(repo.parent / "docker.log"),
        # What the backend container's first_account.py add read.
        "FAKE_ACCOUNTS": str(repo.parent / "accounts.stdin"),
        "FAKE_VAULT": str(repo.parent / "vault.state"),
        "FAKE_UNSEAL_KEY": VAULT_UNSEAL_KEY,
        "FAKE_ROOT_TOKEN": VAULT_ROOT_TOKEN,
    }
    if compose_version:
        env["FAKE_COMPOSE_VERSION"] = compose_version
    env.update(extra_env or {})
    return env


def run(repo, *args, compose_version=None, extra_env=None):
    env = _env(repo, compose_version, extra_env)
    return subprocess.run(
        ["sh", str(repo / "setup.sh"), *args],
        cwd=repo.parent,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )


def run_tty(repo, args, answers, extra_env=None):
    """Run setup.sh in a pseudo-terminal, answering each prompt in turn
    (prompt suffix, reply); returns what the terminal showed."""
    env = _env(repo, extra_env=extra_env)
    pid, fd = pty.fork()
    if pid == 0:  # pragma: no cover - the child
        os.chdir(repo.parent)
        os.execve("/bin/sh", ["sh", str(repo / "setup.sh"), *args], env)
    shown = b""
    pending = list(answers)
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        ready, _, _ = select.select([fd], [], [], 1)
        if not ready:
            continue
        try:
            data = os.read(fd, 4096)
        except OSError:
            break
        if not data:
            break
        shown += data
        if pending and shown.decode(errors="replace").endswith(pending[0][0]):
            os.write(fd, pending.pop(0)[1].encode() + b"\n")
    # A prompt nobody answers fails the test instead of hanging it.
    # (Its terminal closes as it exits: a moment for it to finish.)
    end = time.monotonic() + 5
    while (timed_out := os.waitpid(pid, os.WNOHANG) == (0, 0)) and (
        time.monotonic() < end
    ):
        time.sleep(0.05)
    if timed_out:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
    os.close(fd)
    assert not timed_out, "setup.sh did not end: " + shown.decode(errors="replace")
    return shown.decode(errors="replace")


def env_of(repo):
    return dotenv_values(repo / ".env")


def compose_down(call):
    """Whether a logged docker call is a `docker compose ... down`."""
    return re.match(r"compose( --profile \S+)* down", call) is not None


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
    assert env["COMPOSE_PROFILES"] == "vault,keycloak,backend,frontend"
    assert env["USE_KEYCLOAK"] == "true"
    # Vault (B9.8b): set up, its key file owner-only, the backend's own token.
    assert env["USE_HASHICORP_VAULT"] == "true"
    assert env["HASHICORP_TOKEN"].startswith("hvs.backend-")
    keys = checkout / ".vault-unseal-key"
    assert stat.S_IMODE(keys.stat().st_mode) == 0o600
    assert keys.read_text() == f"{VAULT_UNSEAL_KEY}\n{VAULT_ROOT_TOKEN}\n"
    # Everything else is .env.example's.
    example = dotenv_values(ENV_EXAMPLE)
    for name, value in example.items():
        if name not in SECRETS and name != "HASHICORP_TOKEN":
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
        if line not in (
            "KC_BOOTSTRAP_ADMIN_PASSWORD=",
            "KEYCLOAK_CLIENT_SECRET=",
            "HASHICORP_TOKEN=",
        ):
            assert line in after
    assert "Added a random KC_BOOTSTRAP_ADMIN_PASSWORD" in result.stdout


def test_an_existing_env_keeps_its_option_without_flags(checkout):
    assert run(checkout, "--accounts", "--no-frontend").returncode == 0
    assert run(checkout).returncode == 0
    env = env_of(checkout)
    assert env["COMPOSE_PROFILES"] == "vault,backend"
    assert env["USE_KEYCLOAK"] == "false"


@pytest.mark.parametrize(
    "flags, profiles, use_keycloak",
    [
        ([], "vault,keycloak,backend,frontend", "true"),
        (["--keycloak"], "vault,keycloak,backend,frontend", "true"),
        (["--accounts"], "vault,backend,frontend", "false"),
        (["--no-frontend"], "vault,keycloak,backend", "true"),
        (["--accounts", "--no-frontend"], "vault,backend", "false"),
        (["--services-only"], "vault,keycloak", "true"),
        (["--services-only", "--accounts"], "vault", "false"),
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
    expected = {
        "vault": "vault",
        "vault-unseal": "vault",
        "keycloak": "keycloak",
        "sindit": "backend",
        "frontend": "frontend",
    }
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


def external_env(repo, secret="from-kc", url="https://auth.example.org"):
    """A .env set up for your own Keycloak."""
    text = ENV_EXAMPLE.read_text()
    text = text.replace(
        "KEYCLOAK_CLIENT_SECRET=\n", f"KEYCLOAK_CLIENT_SECRET={secret}\n"
    )
    text = text.replace("COMPOSE_PROFILES=vault,keycloak,", "COMPOSE_PROFILES=vault,")
    text = text.replace("#KEYCLOAK_SERVER_URL=\n", f"KEYCLOAK_SERVER_URL={url}\n")
    text = text.replace("#KC_HOSTNAME=\n", f"KC_HOSTNAME={url}\n")
    (repo / ".env").write_text(text)


def test_own_keycloak_needs_its_client_secret(checkout):
    # No terminal to ask for it: refused before .env is written.
    result = run(checkout, "--keycloak-url", "https://auth.example.org/")
    assert result.returncode == 1
    assert "secret of that Keycloak's sindit client" in result.stderr
    assert not (checkout / ".env").exists()
    # Nor is the bundled Keycloak's secret taken for it.
    assert run(checkout).returncode == 0
    before = (checkout / ".env").read_bytes()
    result = run(checkout, "--keycloak-url", "https://auth.example.org/")
    assert result.returncode == 1
    assert (checkout / ".env").read_bytes() == before


def test_own_keycloak_keeps_its_secret_from_env(checkout):
    external_env(checkout)
    result = run(checkout, "--keycloak-url", "https://auth.example.org/")
    assert result.returncode == 0, result.stderr
    env = env_of(checkout)
    assert env["KEYCLOAK_CLIENT_SECRET"] == "from-kc"
    assert env["KEYCLOAK_SERVER_URL"] == "https://auth.example.org"
    assert env["KC_HOSTNAME"] == "https://auth.example.org"
    assert env["COMPOSE_PROFILES"] == "vault,backend,frontend"
    assert "add users there" in result.stdout
    assert not any("exec -T keycloak" in c for c in docker_calls(checkout))

    # Another Keycloak: never with the first one's secret.
    before = (checkout / ".env").read_bytes()
    result = run(checkout, "--keycloak-url", "https://other.example.org")
    assert result.returncode == 1
    assert (checkout / ".env").read_bytes() == before
    # Its secret typed in: the public URL setup set follows it.
    run_tty(
        checkout,
        ["--keycloak-url", "https://other.example.org"],
        [("(not shown): ", "other-secret")],
    )
    env = env_of(checkout)
    assert env["KC_HOSTNAME"] == "https://other.example.org"
    assert env["KEYCLOAK_CLIENT_SECRET"] == "other-secret"


def test_bundled_and_own_keycloak_keep_their_secrets_apart(checkout):
    assert run(checkout).returncode == 0
    bundled = env_of(checkout)["KEYCLOAK_CLIENT_SECRET"]

    # A $ would be expanded by Compose: asked again.
    output = run_tty(
        checkout,
        ["--keycloak-url", "https://auth.example.org"],
        [("(not shown): ", "a$b"), ("(not shown): ", "own-secret")],
    )
    assert "a character other than" in output
    env = env_of(checkout)
    assert env["KEYCLOAK_CLIENT_SECRET"] == "own-secret"
    assert env["SETUP_BUNDLED_CLIENT_SECRET"] == bundled
    assert "own-secret" not in output and bundled not in output

    assert run(checkout, "--keycloak").returncode == 0
    env = env_of(checkout)
    assert env["KEYCLOAK_CLIENT_SECRET"] == bundled
    assert "SETUP_BUNDLED_CLIENT_SECRET" not in env
    assert "KEYCLOAK_SERVER_URL" not in env and "KC_HOSTNAME" not in env


@pytest.mark.parametrize(
    "lines, profiles, use_keycloak, url",
    [
        # Older .env files: the sign-in they have is kept.
        (["USE_KEYCLOAK=false"], "backend,frontend", "false", None),
        (
            [
                "KEYCLOAK_SERVER_URL=https://auth.example.org",
                "KEYCLOAK_CLIENT_SECRET=x",
            ],
            "backend,frontend",
            "true",
            "https://auth.example.org",
        ),
        # Without USE_KEYCLOAK (Compose's default: true), profiles stay.
        (["COMPOSE_PROFILES=keycloak,backend"], "keycloak,backend", None, None),
        (["COMPOSE_PROFILES=backend"], "backend", None, None),
    ],
)
def test_a_partial_env_keeps_its_choice(checkout, lines, profiles, use_keycloak, url):
    (checkout / ".env").write_text("\n".join(lines) + "\n")
    result = run(checkout)
    assert result.returncode == 0, result.stderr
    env = env_of(checkout)
    assert env["COMPOSE_PROFILES"] == profiles
    assert env.get("USE_KEYCLOAK") == use_keycloak
    assert env.get("KEYCLOAK_SERVER_URL") == url


def test_profiles_without_use_keycloak_create_a_keycloak_user(checkout):
    # Compose's default for USE_KEYCLOAK is true: so is setup's.
    (checkout / ".env").write_text("COMPOSE_PROFILES=keycloak,backend,frontend\n")
    assert run(checkout).returncode == 0
    calls = docker_calls(checkout)
    assert any("exec -T keycloak" in c for c in calls)
    assert not any("exec -T sindit" in c for c in calls)


@pytest.mark.parametrize(
    "name",
    [
        "USE_KEYCLOAK",
        "COMPOSE_PROFILES",
        "COMPOSE_ENV_FILES",
        "COMPOSE_FILE",
        # Commented out in .env.example.
        "SINDIT_API_PUBLIC_URL",
        # Read by docker-compose.yaml, not named in .env.example.
        "KC_DB_USERNAME",
    ],
)
def test_settings_exported_in_the_shell_are_refused(checkout, name):
    result = run(checkout, extra_env={name: "x"})
    assert result.returncode == 1
    assert f"{name} is set in your shell" in result.stderr
    assert not (checkout / ".env").exists()


def test_a_sign_in_change_with_data_asks_first(checkout):
    assert run(checkout).returncode == 0
    (checkout / "data_sindit" / "workspace.json").write_text("{}")
    before = (checkout / ".env").read_bytes()
    result = run(checkout, "--accounts")
    assert result.returncode == 1
    assert "gets that user's data" in result.stderr
    assert (checkout / ".env").read_bytes() == before
    # Same sign-in, other services: no question.
    assert run(checkout, "--no-frontend").returncode == 0

    (checkout.parent / "accounts.stdin").write_text("an account\n")
    output = run_tty(checkout, ["--accounts"], [("Type switch to go on: ", "switch")])
    assert env_of(checkout)["USE_KEYCLOAK"] == "false", output

    # A new .env for that data: which sign-in made it is not known.
    (checkout / ".env").unlink()
    result = run(checkout)
    assert result.returncode == 1
    assert "gets that user's data" in result.stderr
    assert not (checkout / ".env").exists()


def test_a_failed_stop_is_reported(checkout):
    fake = checkout.parent / "bin" / "docker"
    fake.write_text(
        FAKE_DOCKER.replace("exit 0", 'case "$*" in *" stop "*) exit 1 ;; esac')
    )
    result = run(checkout, "--no-frontend")
    assert result.returncode == 1
    assert "could not stop" in result.stderr
    assert not any(c.startswith("compose up") for c in docker_calls(checkout))


def test_a_failed_build_ends_with_what_to_do(checkout):
    fake = checkout.parent / "bin" / "docker"
    fake.write_text(
        FAKE_DOCKER.replace("exit 0", 'case "$*" in "compose build") exit 1 ;; esac')
    )
    result = run(checkout)
    assert result.returncode == 1
    last = result.stderr.strip().splitlines()[-1]
    assert "did not build" in last and "./setup.sh again" in last
    assert ".env is kept" in last
    assert (checkout / ".env").exists()
    assert not any(c.startswith("compose up") for c in docker_calls(checkout))


def test_status_when_stopped_says_so(checkout):
    assert run(checkout).returncode == 0
    result = run(checkout, "status")
    assert result.returncode == 0
    assert result.stdout.strip() == "SINDIT is stopped: ./setup.sh start starts it."
    assert "compose ps" not in docker_calls(checkout)


def test_status_when_running_shows_the_services_and_urls(checkout):
    fake = checkout.parent / "bin" / "docker"
    fake.write_text(
        FAKE_DOCKER.replace(
            'case "$*" in', 'case "$*" in\n    "compose ps --quiet") echo c0ffee ;;'
        )
    )
    assert run(checkout).returncode == 0
    result = run(checkout, "status")
    assert result.returncode == 0
    assert "stopped" not in result.stdout
    assert "Open SINDIT:" in result.stdout
    assert "compose ps" in docker_calls(checkout)


def test_status_reports_a_failing_docker(checkout):
    assert run(checkout).returncode == 0
    fake = checkout.parent / "bin" / "docker"
    fake.write_text(
        FAKE_DOCKER.replace("exit 0", 'case "$*" in "compose ps"*) exit 1 ;; esac')
    )
    result = run(checkout, "status")
    assert result.returncode == 1
    assert "docker compose ps failed" in result.stderr
    assert "stopped" not in result.stdout


@pytest.mark.parametrize("vault", ["uninitialized", "other-root"])
def test_reset_refuses_a_key_file_that_does_not_open_this_vault(checkout, vault):
    """A key file of another project's Vault (a renamed folder: this project
    has an empty one, or none): its Vault's data may still exist elsewhere,
    so nothing is deleted."""
    assert run(checkout).returncode == 0
    keys = (checkout / ".vault-unseal-key").read_text()
    state = checkout.parent / "vault.state"
    if vault == "uninitialized":
        state.write_text("uninitialized\n")
    (checkout.parent / "docker.log").unlink()
    extra = {"FAKE_ROOT_TOKEN": "hvs.another-root"} if vault == "other-root" else {}
    output = run_tty(
        checkout, ["reset"], [("Type delete to go on: ", "delete")], extra_env=extra
    )
    assert "does not open this project's Vault" in output
    assert "Nothing deleted" in output
    assert (checkout / ".vault-unseal-key").read_text() == keys
    calls = docker_calls(checkout)
    assert not any(compose_down(c) or "compose run" in c for c in calls)


def test_reset_ends_with_how_to_set_up_again(checkout):
    assert run(checkout).returncode == 0
    output = run_tty(checkout, ["reset"], [("Type delete to go on: ", "delete")])
    assert (
        output.strip()
        .splitlines()[-1]
        .startswith("Deleted. ./setup.sh sets SINDIT up again")
    )
    assert any(
        "--profile vault" in c and "down --volumes" in c
        for c in (docker_calls(checkout))
    )
    # Vault's volume is gone: so are its key file and the backend's token.
    assert not (checkout / ".vault-unseal-key").exists()
    assert env_of(checkout)["HASHICORP_TOKEN"] == ""


def test_one_setup_at_a_time(checkout):
    (checkout / ".setup.lock").mkdir()
    result = run(checkout)
    assert result.returncode == 1
    assert "another ./setup.sh runs" in result.stderr
    (checkout / ".setup.lock").rmdir()
    assert run(checkout).returncode == 0
    assert not (checkout / ".setup.lock").exists()
    assert not list(checkout.glob(".env.*"))[1:]  # .env.example only


def test_reset_never_follows_a_link(checkout, tmp_path):
    assert run(checkout).returncode == 0
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (checkout / "data_sindit").rmdir()
    (checkout / "data_sindit").symlink_to(elsewhere)
    output = run_tty(checkout, ["reset"], [])
    assert "symbolic link" in output
    assert not any(compose_down(c) for c in docker_calls(checkout))


def test_secrets_never_reach_a_command_line(checkout):
    assert run(checkout).returncode == 0
    assert run(checkout, "--accounts").returncode == 0
    env = env_of(checkout)
    calls = "\n".join(docker_calls(checkout))
    assert "exec -T keycloak" in calls and "exec -T sindit" in calls
    for name in SECRETS:
        assert env[name] not in calls, name
    # Vault's key, root token and the backend's token: on standard input.
    assert "exec -T vault" in calls
    vault_secrets = [VAULT_UNSEAL_KEY, VAULT_ROOT_TOKEN, env["HASHICORP_TOKEN"]]
    stdin = (checkout.parent / "vault.state.stdin").read_text()
    for secret in vault_secrets:
        assert secret not in calls
        assert secret in stdin


def test_vault_is_set_up_once_and_unsealed_on_every_start(checkout):
    assert run(checkout).returncode == 0
    token = env_of(checkout)["HASHICORP_TOKEN"]
    keys = (checkout / ".vault-unseal-key").read_text()

    # Running again: the same key and token.
    assert run(checkout).returncode == 0
    assert env_of(checkout)["HASHICORP_TOKEN"] == token
    assert (checkout / ".vault-unseal-key").read_text() == keys
    assert sum("vault-admin init" in c for c in docker_calls(checkout)) == 1

    # Stopped, Vault is sealed: start unseals it before the rest starts.
    (checkout.parent / "vault.state").write_text("sealed\n")
    (checkout.parent / "docker.log").unlink()
    result = run(checkout, "start")
    assert result.returncode == 0, result.stderr
    assert (checkout.parent / "vault.state").read_text() == "unsealed\n"
    calls = docker_calls(checkout)
    assert "compose up -d vault" in calls
    started = calls.index("compose up -d vault")
    unseal = next(i for i, c in enumerate(calls) if "vault-admin unseal" in c)
    configure = next(i for i, c in enumerate(calls) if "vault-admin configure" in c)
    up = next(i for i, c in enumerate(calls) if c.startswith("compose up -d --wait"))
    assert started < unseal < configure < up
    assert env_of(checkout)["HASHICORP_TOKEN"] == token


def _set_env(repo, name, value):
    lines = (repo / ".env").read_text().splitlines()
    lines = [
        f"{name}={value}" if line.startswith(f"{name}=") else line for line in lines
    ]
    (repo / ".env").write_text("\n".join(lines) + "\n")


def test_an_expired_backend_token_is_replaced(checkout):
    assert run(checkout).returncode == 0
    _set_env(checkout, "HASHICORP_TOKEN", "hvs.expired")
    result = run(checkout, "start")
    assert result.returncode == 0, result.stderr
    assert "new Vault token" in result.stdout
    token = env_of(checkout)["HASHICORP_TOKEN"]
    assert token.startswith("hvs.backend-") and token not in result.stdout


def test_vault_and_its_key_file_must_belong_together(checkout):
    assert run(checkout).returncode == 0
    keys = checkout / ".vault-unseal-key"
    saved = keys.read_text()

    # Vault set up, its key file gone: refused, nothing changed.
    keys.unlink()
    before = (checkout / ".env").read_bytes()
    result = run(checkout)
    assert result.returncode == 1
    assert "is missing: restore it" in result.stderr
    assert not keys.exists()
    assert (checkout / ".env").read_bytes() == before

    # A key file, but no Vault volume (deleted, or another project's): refused
    # before an empty Vault starts next to it.
    keys.write_text(saved)
    keys.chmod(0o600)
    (checkout.parent / "vault.state").unlink()
    (checkout.parent / "docker.log").unlink()
    result = run(checkout)
    assert result.returncode == 1
    assert "has no Vault volume" in result.stderr
    assert keys.read_text() == saved
    calls = docker_calls(checkout)
    assert "compose up -d vault" not in calls
    assert not any("vault-admin init" in c for c in calls)

    # Docker cannot say: refused as well.
    fake = checkout.parent / "bin" / "docker"
    fake.write_text(
        FAKE_DOCKER.replace('case "$*" in', 'case "$*" in\n    "volume ls"*) exit 1 ;;')
    )
    result = run(checkout)
    assert result.returncode == 1
    assert "did not say whether this project has a Vault volume" in result.stderr
    assert "compose up -d vault" not in docker_calls(checkout)
    fake.write_text(FAKE_DOCKER)

    # A volume, but a Vault without data: refused too, never set up anew.
    (checkout.parent / "vault.state").write_text("uninitialized\n")
    result = run(checkout)
    assert result.returncode == 1
    assert "Vault has no data" in result.stderr
    assert keys.read_text() == saved
    assert not any("vault-admin init" in c for c in docker_calls(checkout))


def test_an_existing_installation_keeps_its_file_vault(checkout):
    # A .env from before Vault was the default: unchanged, no Vault.
    (checkout / ".env").write_text("COMPOSE_PROFILES=keycloak,backend,frontend\n")
    assert run(checkout).returncode == 0
    env = env_of(checkout)
    assert env["COMPOSE_PROFILES"] == "keycloak,backend,frontend"
    assert "USE_HASHICORP_VAULT" not in env
    assert not any("exec -T vault" in c for c in docker_calls(checkout))
    assert not (checkout / ".vault-unseal-key").exists()
    # An option keeps the file vault too, and says so in .env.
    assert run(checkout, "--no-frontend").returncode == 0
    env = env_of(checkout)
    assert env["COMPOSE_PROFILES"] == "keycloak,backend"
    assert env["USE_HASHICORP_VAULT"] == "false"

    # A new .env for a folder with a file vault: its secrets stay there.
    (checkout / ".env").unlink()
    (checkout / "data_sindit" / "vault.properties").write_text("")
    result = run(checkout)
    assert result.returncode == 0, result.stderr
    assert "has a file vault" in result.stdout
    env = env_of(checkout)
    assert env["COMPOSE_PROFILES"] == "keycloak,backend,frontend"
    assert env["USE_HASHICORP_VAULT"] == "false"
    assert not (checkout / ".vault-unseal-key").exists()


def test_status_reports_a_sealed_vault(checkout):
    fake = checkout.parent / "bin" / "docker"
    fake.write_text(
        FAKE_DOCKER.replace(
            'case "$*" in', 'case "$*" in\n    "compose ps --quiet") echo c0ffee ;;'
        )
    )
    assert run(checkout).returncode == 0
    result = run(checkout, "status")
    assert result.returncode == 0
    assert "Vault" not in result.stderr
    (checkout.parent / "vault.state").write_text("sealed\n")
    result = run(checkout, "status")
    assert result.returncode == 0
    assert "Vault is sealed: ./setup.sh start unseals it." in result.stderr


ACCOUNT_PASSWORD = "a test password"


def test_accounts_file_option_creates_the_first_account(checkout):
    output = run_tty(
        checkout,
        ["--accounts"],
        [
            ("Username: ", "alice"),
            ("(not shown): ", "x" * 73),
            ("(not shown): ", ACCOUNT_PASSWORD),
            ("again: ", "another"),
            ("(not shown): ", ACCOUNT_PASSWORD),
            ("again: ", ACCOUNT_PASSWORD),
        ],
        # Exported by the calling shell: still never passed on.
        extra_env={"PASSWORD": "exported", "REPLY": "exported"},
    )
    assert "Longer than 72 bytes" in output and "differ" in output
    assert "Added the account alice" in output
    assert ACCOUNT_PASSWORD not in output
    assert ACCOUNT_PASSWORD not in (checkout.parent / "accounts.stdin.env").read_text()
    # Username and password on the container's standard input only.
    stdin = (checkout.parent / "accounts.stdin").read_text()
    assert stdin == f"alice\n{ACCOUNT_PASSWORD}\n"
    calls = docker_calls(checkout)
    assert not any(ACCOUNT_PASSWORD in c for c in calls)
    add = next(i for i, c in enumerate(calls) if "first_account.py add" in c)
    assert "compose restart sindit" in calls[add + 1 :]
    assert calls[-1].startswith("compose up -d --wait")
    assert ACCOUNT_PASSWORD not in (checkout / ".env").read_text()

    # Again: an account exists, nothing asked or added.
    (checkout.parent / "docker.log").unlink()
    result = run(checkout, "--accounts")
    assert result.returncode == 0, result.stderr
    assert "has accounts already" in result.stdout
    calls = docker_calls(checkout)
    assert not any("first_account.py add" in c or "restart" in c for c in calls)


def test_accounts_file_without_a_terminal_creates_no_account(checkout):
    result = run(checkout, "--accounts")
    assert result.returncode == 0, result.stderr
    assert "No account created (no terminal)" in result.stdout
    assert "docs/operations.md, Add a user" in result.stdout
    assert not any("first_account.py add" in c for c in docker_calls(checkout))


@pytest.mark.parametrize(
    "answer",
    [
        "exit 1",  # docker itself failed (e.g. the container stopped)
        "exit 2",  # the helper could not read the file
        "echo other",
    ],
)
def test_an_unreadable_accounts_file_stops_setup(checkout, answer):
    fake = checkout.parent / "bin" / "docker"
    # The first matching pattern wins.
    probe = f'case "$*" in\n    *"first_account.py has-accounts"*) {answer} ;;'
    fake.write_text(FAKE_DOCKER.replace('case "$*" in', probe))
    result = run(checkout, "--accounts")
    assert result.returncode == 1
    assert "could not read the accounts file" in result.stderr
    assert not any("first_account.py add" in c for c in docker_calls(checkout))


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
    assert not any(compose_down(c) for c in docker_calls(checkout))


def test_setup_is_executable_and_posix():
    assert os.access(SETUP, os.X_OK)
    assert SETUP.read_text().startswith("#!/bin/sh\n")


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="no shellcheck")
def test_shellcheck_is_clean():
    result = subprocess.run(
        ["shellcheck", str(SETUP)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stdout


def test_the_key_file_is_a_private_regular_file(checkout, tmp_path):
    assert run(checkout).returncode == 0
    keys = checkout / ".vault-unseal-key"
    # Restored with a wider mode: made owner-only before it is used.
    keys.chmod(0o644)
    assert run(checkout, "start").returncode == 0
    assert stat.S_IMODE(keys.stat().st_mode) == 0o600
    # A link (also one to nowhere) is refused.
    elsewhere = tmp_path / "elsewhere-key"
    elsewhere.write_text(keys.read_text())
    keys.unlink()
    keys.symlink_to(elsewhere)
    result = run(checkout, "start")
    assert result.returncode == 1
    assert "is a link or not a file" in result.stderr
    keys.unlink()
    keys.symlink_to(tmp_path / "nowhere")
    (checkout.parent / "vault.state").unlink()
    result = run(checkout, "start")
    assert result.returncode == 1
    assert "is a link or not a file" in result.stderr
    assert not (tmp_path / "nowhere").exists()


def test_a_failed_vault_set_up_says_what_to_undo(checkout):
    # Vault refused: nothing to undo, run again.
    result = run(checkout, extra_env={"FAKE_VAULT_INIT": "fails"})
    assert result.returncode == 1
    assert "run ./setup.sh again" in result.stderr
    assert not (checkout / ".vault-unseal-key").exists()
    assert "reset" not in result.stderr
    # Vault set up, but its key lost on the way: only Vault's data to delete.
    result = run(checkout, extra_env={"FAKE_VAULT_INIT": "lost"})
    assert result.returncode == 1
    assert "docker volume rm sindit_vault_data" in result.stderr
    assert "reset" not in result.stderr
    # Now set up: a key file is never written over.
    (checkout / ".vault-unseal-key").unlink()
    (checkout.parent / "vault.state").unlink()
    assert run(checkout).returncode == 0


# ---- The Vault admin script itself, with a fake vault CLI (B9.8b) ----------

FAKE_VAULT_CLI = r'''#!/usr/bin/env python3
"""A fake vault CLI: its state (tokens, mounts, policies) in $FAKE_VAULT_DB."""
import json, os, sys

db_path = os.environ["FAKE_VAULT_DB"]
db = json.load(open(db_path))
args = sys.argv[1:]
token = db["tokens"].get(os.environ.get("VAULT_TOKEN", ""))


def save():
    json.dump(db, open(db_path, "w"))


def field(name):
    for arg in args:
        if arg.startswith("-field="):
            return arg.split("=", 1)[1]
    return None


if args[:2] == ["token", "lookup"]:
    sys.exit(0 if token else 2)
if args[:1] == ["read"] and args[-1] == "auth/token/lookup-self":
    if not token:
        sys.exit(2)
    value = token[field(args[1])]
    print(f"[{' '.join(value)}]" if isinstance(value, list) else str(value).lower())
    sys.exit(0)
if args[:1] == ["read"] and args[-1] == "sys/mounts/secret":
    mount = db["mounts"].get("secret")
    if not mount:
        sys.exit(2)
    print(mount[field(args[1])])
    sys.exit(0)
if args[:2] == ["secrets", "enable"]:
    db["mounts"]["secret"] = {"type": "kv", "options": "map[version:2]"}
    save()
    sys.exit(0)
if args[:2] == ["policy", "write"]:
    db["policies"][args[2]] = sys.stdin.read()
    save()
    sys.exit(0)
if args[:2] == ["token", "renew"]:
    if not token or not token.get("renewable", True):
        sys.exit(2)
    token["renewals"] = token.get("renewals", 0) + 1
    save()
    sys.exit(0)
if args[:2] == ["token", "create"]:
    new = f"hvs.new-{len(db['tokens'])}"
    db["tokens"][new] = {"policies": ["default", "sindit"], "orphan": True,
        "explicit_max_ttl": 0, "period": 2592000, "created_with": args[2:]}
    save()
    sys.stdout.write(new)
    sys.exit(0)
if args[:1] == ["operator"] and args[1] == "init":
    print(json.dumps({"unseal_keys_b64": ["a2V5PQ=="], "unseal_keys_hex": ["6b"],
        "unseal_shares": 1, "root_token": "hvs.root-from-init"}, indent=2))
    sys.exit(0)
sys.exit(f"fake vault: unexpected {args}")
'''

ROOT = "hvs.the-root"
SINDIT_TOKEN = {
    "policies": ["default", "sindit"],
    "orphan": True,
    "explicit_max_ttl": 0,
    "period": 2592000,
}


def admin_script():
    """VAULT_ADMIN_SCRIPT as setup.sh has it."""
    text = SETUP.read_text()
    return re.search(r"\nVAULT_ADMIN_SCRIPT='\n(.*?)\n'\n", text, re.S).group(1)


def run_admin(tmp_path, action, stdin, tokens=None, mounts=None):
    bin_dir = tmp_path / "vault-bin"
    bin_dir.mkdir(exist_ok=True)
    cli = bin_dir / "vault"
    cli.write_text(FAKE_VAULT_CLI)
    cli.chmod(0o755)
    db = tmp_path / "vault-db.json"
    if not db.exists():
        db.write_text(
            json.dumps(
                {
                    "tokens": {ROOT: {"policies": ["root"]}, **(tokens or {})},
                    "mounts": mounts if mounts is not None else {},
                    "policies": {},
                }
            )
        )
    result = subprocess.run(
        ["sh", "-c", admin_script(), "vault-admin", action, "2592000"],
        input=stdin,
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "FAKE_VAULT_DB": str(db),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result, json.loads(db.read_text())


def test_admin_script_creates_the_mount_policy_and_token(tmp_path):
    result, db = run_admin(tmp_path, "configure", f"{ROOT}\n\n")
    assert result.returncode == 0, result.stderr
    token = result.stdout.strip()
    assert token.startswith("hvs.new-")
    assert db["mounts"]["secret"]["options"] == "map[version:2]"
    assert 'path "secret/data/*"' in db["policies"]["sindit"]
    assert db["tokens"][token]["created_with"] == [
        "-policy=sindit",
        "-period=2592000",
        "-orphan",
        "-field=token",
    ]


def test_admin_script_keeps_and_renews_a_valid_backend_token(tmp_path):
    tokens = {"hvs.backend": dict(SINDIT_TOKEN)}
    result, db = run_admin(tmp_path, "configure", f"{ROOT}\nhvs.backend\n", tokens)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "hvs.backend"
    assert db["tokens"]["hvs.backend"]["renewals"] == 1


@pytest.mark.parametrize(
    "token",
    [
        None,  # expired or revoked: unknown to Vault
        {**SINDIT_TOKEN, "policies": ["default", "sindit", "admin"]},
        {**SINDIT_TOKEN, "policies": ["root"]},
        {**SINDIT_TOKEN, "orphan": False},
        {**SINDIT_TOKEN, "period": 0},
        {**SINDIT_TOKEN, "period": 30},
        {**SINDIT_TOKEN, "explicit_max_ttl": 86400},
        {**SINDIT_TOKEN, "renewable": False},
    ],
)
def test_admin_script_replaces_any_other_backend_token(tmp_path, token):
    tokens = {"hvs.backend": token} if token else {}
    result, db = run_admin(tmp_path, "configure", f"{ROOT}\nhvs.backend\n", tokens)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().startswith("hvs.new-")


def test_admin_script_refuses_a_secret_mount_other_than_kv2(tmp_path):
    mounts = {"secret": {"type": "kv", "options": "map[version:1]"}}
    result, db = run_admin(tmp_path, "configure", f"{ROOT}\n\n", mounts=mounts)
    assert result.returncode != 0
    assert "not KV version 2" in result.stderr
    assert db["mounts"] == mounts and db["policies"] == {}
    assert result.stdout == ""


def test_admin_script_reads_the_keys_from_vaults_init_answer(tmp_path):
    result, _ = run_admin(tmp_path, "init", "\n")
    assert result.returncode == 0, result.stderr
    assert result.stdout == "a2V5PQ==\nhvs.root-from-init\n"


# ---- Moving secrets: --vault and --file-vault (B9.8b, decisions 56-58) ----

FILE_VAULT_ENV = "COMPOSE_PROFILES=keycloak,backend,frontend\n"


def _index(calls, text):
    return next(i for i, c in enumerate(calls) if text in c)


def test_vault_moves_the_file_vaults_secrets_then_switches(checkout):
    (checkout / ".env").write_text(FILE_VAULT_ENV)
    result = run(checkout, "--vault")
    assert result.returncode == 0, result.stderr
    env = env_of(checkout)
    assert env["COMPOSE_PROFILES"] == "vault,keycloak,backend,frontend"
    assert env["USE_HASHICORP_VAULT"] == "true"
    assert "USE_KEYCLOAK" not in env  # the sign-in is left as it was
    calls = docker_calls(checkout)
    stop = _index(calls, "compose stop sindit")
    move = _index(calls, "migrate.py to-hashicorp")
    assert "run --rm --no-deps -T sindit" in calls[move]
    up = max(i for i, c in enumerate(calls) if c.startswith("compose up -d --wait"))
    assert _index(calls, "vault-admin configure") < stop < move < up
    # The backend's token on the helper's standard input, never its command.
    token = env["HASHICORP_TOKEN"]
    assert (checkout.parent / "vault.state.migrate").read_text() == token + "\n"
    assert token not in "\n".join(calls)
    assert "stay in ./data_sindit until you delete them" in result.stdout


def test_a_failed_move_switches_nothing(checkout):
    (checkout / ".env").write_text(FILE_VAULT_ENV)
    result = run(checkout, "--vault", extra_env={"FAKE_MIGRATE_EXIT": "1"})
    assert result.returncode == 1
    assert "Nothing switched: the backend keeps the file vault" in result.stderr
    env = env_of(checkout)
    assert env["COMPOSE_PROFILES"] == "keycloak,backend,frontend"
    assert env.get("USE_HASHICORP_VAULT", "false") == "false"
    # The backend runs again, on the file vault; Vault stopped.
    calls = docker_calls(checkout)
    move = _index(calls, "migrate.py")
    assert any(c.startswith("compose up -d --wait") for c in calls[move:])
    assert any(" stop vault vault-unseal" in c for c in calls[move:])


def test_file_vault_moves_vaults_secrets_back(checkout):
    assert run(checkout).returncode == 0
    keys = (checkout / ".vault-unseal-key").read_text()
    result = run(checkout, "--file-vault")
    assert result.returncode == 0, result.stderr
    env = env_of(checkout)
    assert env["USE_HASHICORP_VAULT"] == "false"
    assert env["COMPOSE_PROFILES"] == "keycloak,backend,frontend"
    calls = docker_calls(checkout)
    move = _index(calls, "migrate.py to-files")
    assert any(" stop vault vault-unseal" in c for c in calls[move:])
    # Vault's data and key file are kept (a later --vault mirrors into it).
    assert (checkout / ".vault-unseal-key").read_text() == keys
    # Back again: Vault set up before, nothing initialised anew.
    result = run(checkout, "--vault")
    assert result.returncode == 0, result.stderr
    assert env_of(checkout)["USE_HASHICORP_VAULT"] == "true"
    assert sum("vault-admin init" in c for c in docker_calls(checkout)) == 1
    assert sum("migrate.py to-hashicorp" in c for c in docker_calls(checkout)) == 1


def test_switching_to_the_store_in_use_moves_nothing(checkout):
    assert run(checkout).returncode == 0
    result = run(checkout, "--vault")
    assert result.returncode == 0
    assert "in HashiCorp Vault already" in result.stdout
    assert not any("migrate.py" in c for c in docker_calls(checkout))


def test_a_new_installation_with_the_file_vault_moves_nothing(checkout):
    result = run(checkout, "--file-vault")
    assert result.returncode == 0, result.stderr
    env = env_of(checkout)
    assert env["USE_HASHICORP_VAULT"] == "false"
    assert env["COMPOSE_PROFILES"] == "keycloak,backend,frontend"
    calls = docker_calls(checkout)
    assert not any("migrate.py" in c or "exec -T vault" in c for c in calls)
    assert not (checkout / ".vault-unseal-key").exists()


@pytest.mark.parametrize(
    "args, message",
    [
        (["--vault", "--file-vault"], "exclude each other"),
        (["start", "--vault"], "options are for the set-up only"),
        (["--vault", "--services-only"], "runs none"),
    ],
)
def test_store_options_that_are_refused(checkout, args, message):
    (checkout / ".env").write_text(FILE_VAULT_ENV)
    before = (checkout / ".env").read_bytes()
    result = run(checkout, *args)
    assert result.returncode == 1
    assert message in result.stderr
    assert (checkout / ".env").read_bytes() == before
    assert not any("migrate.py" in c for c in docker_calls(checkout))


def test_a_commented_setting_is_read_as_compose_reads_it(checkout):
    """USE_HASHICORP_VAULT=true with a comment is true for Compose: --vault
    must not mirror the (stale) file vault over the Vault in use."""
    assert run(checkout).returncode == 0
    _set_env(checkout, "USE_HASHICORP_VAULT", "true   # the current store")
    result = run(checkout, "--vault")
    assert result.returncode == 0, result.stderr
    assert "in HashiCorp Vault already" in result.stdout
    assert not any("migrate.py" in c for c in docker_calls(checkout))


def test_the_backends_own_store_must_be_the_source(checkout):
    (checkout / ".env").write_text(FILE_VAULT_ENV)
    result = run(checkout, "--vault", extra_env={"FAKE_BACKEND_STORE": "True"})
    assert result.returncode == 1
    assert "the backend uses HashiCorp Vault" in result.stderr
    calls = docker_calls(checkout)
    assert not any("migrate.py" in c or "stop sindit" in c for c in calls)
    # The vault profile added for the move is taken out again.
    assert env_of(checkout)["COMPOSE_PROFILES"] == "keycloak,backend,frontend"


def test_a_failed_build_puts_the_profiles_back(checkout):
    (checkout / ".env").write_text(FILE_VAULT_ENV)
    fake = checkout.parent / "bin" / "docker"
    fake.write_text(
        FAKE_DOCKER.replace("exit 0", 'case "$*" in "compose build") exit 1 ;; esac')
    )
    result = run(checkout, "--vault")
    assert result.returncode == 1
    assert env_of(checkout)["COMPOSE_PROFILES"] == "keycloak,backend,frontend"


@pytest.mark.parametrize("data", ["file-vault", "key-file"])
def test_without_env_a_store_option_never_guesses_the_source(checkout, data):
    if data == "file-vault":
        (checkout / "data_sindit").mkdir()
        (checkout / "data_sindit" / "vault.properties").write_text("")
    else:
        (checkout / ".vault-unseal-key").write_text("k\nr\n")
    for option in ("--vault", "--file-vault"):
        result = run(checkout, option)
        assert result.returncode == 1
        assert "which store the backend used is unknown" in result.stderr
        assert not (checkout / ".env").exists()


def test_file_vault_needs_the_vault_to_move_from(checkout):
    """An .env on Vault, but no Vault set up here: never set up an empty
    Vault and mirror it over the file vault."""
    text = ENV_EXAMPLE.read_text()
    (checkout / ".env").write_text(text)
    before = (checkout / ".env").read_bytes()
    result = run(checkout, "--file-vault")
    assert result.returncode == 1
    assert ".vault-unseal-key (its key) is missing" in result.stderr
    assert (checkout / ".env").read_bytes() == before
    assert not any("vault-admin" in c for c in docker_calls(checkout))


def test_a_services_only_installation_moves_nothing(checkout):
    (checkout / ".env").write_text("COMPOSE_PROFILES=keycloak\n")
    result = run(checkout, "--no-frontend", "--vault")
    assert result.returncode == 1
    assert "--services-only runs none" in result.stderr
    assert not any("migrate.py" in c for c in docker_calls(checkout))


def test_a_quoted_commented_setting_is_read_as_compose_reads_it(checkout):
    assert run(checkout).returncode == 0
    _set_env(checkout, "USE_HASHICORP_VAULT", '"true" # the current store')
    result = run(checkout, "--no-frontend", "--vault")
    assert result.returncode == 0, result.stderr
    assert "in HashiCorp Vault already" in result.stdout
    assert not any("migrate.py" in c for c in docker_calls(checkout))


def test_setup_and_compose_must_read_the_store_alike(checkout):
    """Before .env changes: if Compose gives the backend another store than
    setup.sh reads, nothing is moved (nor .env rewritten)."""
    (checkout / ".env").write_text(FILE_VAULT_ENV)
    before = (checkout / ".env").read_bytes()
    result = run(
        checkout, "--no-frontend", "--vault", extra_env={"FAKE_COMPOSE_STORE": "true"}
    )
    assert result.returncode == 1
    assert "reads USE_HASHICORP_VAULT in .env differently" in result.stderr
    assert (checkout / ".env").read_bytes() == before
    assert not any("compose up" in c for c in docker_calls(checkout))


def test_without_env_a_vault_volume_counts_as_secrets(checkout):
    (checkout.parent / "vault.state").write_text("sealed\n")
    result = run(checkout, "--file-vault")
    assert result.returncode == 1
    assert "which store the backend used is unknown" in result.stderr
    assert not (checkout / ".env").exists()


def test_a_failed_move_keeps_a_vault_that_ran_before(checkout):
    (checkout / ".env").write_text(
        "COMPOSE_PROFILES=vault,keycloak,backend,frontend\nUSE_HASHICORP_VAULT=false\n"
    )
    result = run(checkout, "--vault", extra_env={"FAKE_MIGRATE_EXIT": "1"})
    assert result.returncode == 1
    env = env_of(checkout)
    assert env["COMPOSE_PROFILES"] == "vault,keycloak,backend,frontend"
    assert env["USE_HASHICORP_VAULT"] == "false"
    calls = docker_calls(checkout)
    move = _index(calls, "migrate.py")
    assert not any(" stop vault vault-unseal" in c for c in calls[move:])


def test_a_store_setup_cannot_read_stops_also_without_a_move(checkout):
    """Compose takes USE_HASHICORP_VAULT=${USE_KEYCLOAK} as true; setup
    reads it as false: --file-vault must not switch without moving."""
    assert run(checkout).returncode == 0
    _set_env(checkout, "USE_HASHICORP_VAULT", "${USE_KEYCLOAK}")
    before = (checkout / ".env").read_bytes()
    result = run(
        checkout,
        "--no-frontend",
        "--file-vault",
        extra_env={"FAKE_COMPOSE_STORE": "true"},
    )
    assert result.returncode == 1
    assert "reads USE_HASHICORP_VAULT in .env differently" in result.stderr
    assert (checkout / ".env").read_bytes() == before


def test_a_failed_move_with_other_options_keeps_a_running_vault(checkout):
    (checkout / ".env").write_text(
        "COMPOSE_PROFILES=vault,keycloak,backend,frontend\nUSE_HASHICORP_VAULT=false\n"
    )
    result = run(
        checkout, "--no-frontend", "--vault", extra_env={"FAKE_MIGRATE_EXIT": "1"}
    )
    assert result.returncode == 1
    env = env_of(checkout)
    assert env["COMPOSE_PROFILES"] == "vault,keycloak,backend"
    assert env["USE_HASHICORP_VAULT"] == "false"
    calls = docker_calls(checkout)
    move = _index(calls, "migrate.py")
    assert not any(" stop vault vault-unseal" in c for c in calls[move:])


def test_profiles_with_a_variable_are_refused_for_a_move(checkout):
    """Compose expands ${...} in COMPOSE_PROFILES; setup reads it literally,
    so its rollback could not keep a Vault the expansion runs."""
    (checkout / ".env").write_text(
        "COMPOSE_PROFILES=backend,${EXTRA_PROFILE:-vault}\nUSE_HASHICORP_VAULT=false\n"
    )
    before = (checkout / ".env").read_bytes()
    compose_runs = {"FAKE_COMPOSE_SERVICES": "graphdb sindit vault vault-unseal"}
    result = run(checkout, "--no-frontend", "--vault", extra_env=compose_runs)
    assert result.returncode == 1
    assert "reads COMPOSE_PROFILES in .env differently" in result.stderr
    assert (checkout / ".env").read_bytes() == before
    # So is an exported assignment, which setup.sh does not read.
    (checkout / ".env").write_text(
        "export COMPOSE_PROFILES=vault,backend\nUSE_HASHICORP_VAULT=false\n"
    )
    result = run(checkout, "--no-frontend", "--vault", extra_env=compose_runs)
    assert result.returncode == 1
    assert "reads COMPOSE_PROFILES in .env differently" in result.stderr
    assert not any(
        "compose up" in c or "migrate.py" in c for c in docker_calls(checkout)
    )
