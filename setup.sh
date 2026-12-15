#!/bin/sh
# SINDIT in Docker, from the clone to a signed-in user, in one command:
# creates .env with random secrets, builds and starts docker-compose.yaml,
# waits until it is healthy and creates the first user. ./setup.sh --help
#
# Passwords and secrets never go into a command line (they would show in ps):
# they are read and passed on with shell builtins (read, printf) only, to a
# container's standard input.
set -eu
umask 077

cd "$(dirname -- "$0")"
REPO=$(pwd)

FRONTEND_REPO_URL=https://gitlab.sintef.no/sct/sd/sindit/sindit-frontend.git
# Seconds `up` waits for every service to be healthy (the first Keycloak start
# takes minutes).
WAIT_TIMEOUT=900
ALL_PROFILES="--profile keycloak --profile backend --profile frontend"

usage() {
    cat <<'EOF'
Usage: ./setup.sh [option...]      set up and start SINDIT in Docker
       ./setup.sh start|stop|status|reset

Set up (needs Docker with Compose 2.20 or later; on Windows, run it in WSL 2):
creates .env from .env.example with random secrets (an existing .env is kept,
only missing values are added), builds and starts the services, waits until
they are healthy, creates the first user (asked for here, once) and prints
the URL to open. Running it again is safe: secrets and users stay.

Options (without any, a new .env gets everything with Keycloak, an existing
.env keeps its choice):
  --keycloak            everything, sign-in with Keycloak in Docker (default)
  --accounts            sign-in with the accounts file instead of Keycloak
  --keycloak-url URL    sign-in with your own Keycloak at URL (as the backend
                        container reaches it); no user is created
  --no-frontend         no frontend: for API use, or a frontend run elsewhere
  --services-only       GraphDB (and Keycloak) only; prints how to run the
                        backend and the frontend from the checkouts
  -h, --help            this text

Commands:
  start                 start the services again (after stop, or a reboot)
  stop                  stop the services; the data stays
  status                show the services and the URLs
  reset                 delete all data (asks first); .env is kept
EOF
}

say() { printf '%s\n' "$*"; }
warn() { printf '%s\n' "$*" >&2; }
die() {
    warn "Error: $*"
    exit 1
}

# ---- .env ---------------------------------------------------------------

# env_get NAME: the value of NAME in .env (its last NAME= line, without
# surrounding quotes); empty when not set.
env_get() {
    value=
    if [ -f .env ]; then
        while IFS= read -r line || [ -n "$line" ]; do
            case $line in
                "$1="*) value=${line#*=} ;;
            esac
        done <.env
    fi
    case $value in
        \"*\") value=${value#\"} value=${value%\"} ;;
        \'*\') value=${value#\'} value=${value%\'} ;;
    esac
    printf '%s' "$value"
}

# env_set NAME VALUE: sets NAME in .env: replaces its lines, else the first
# commented-out "#NAME=" line, else appends it. Builtins only, so VALUE (a
# secret) never shows in a command line.
env_set() {
    mode=append
    while IFS= read -r line || [ -n "$line" ]; do
        case $line in
            "$1="*) mode=replace ;;
            "#$1="*) [ "$mode" = append ] && mode=uncomment ;;
        esac
    done <.env
    tmp=$(mktemp .env.XXXXXX)
    while IFS= read -r line || [ -n "$line" ]; do
        case $mode:$line in
            replace:"$1="* | uncomment:"#$1="*)
                [ "$mode" = replace ] || mode=replaced
                printf '%s=%s\n' "$1" "$2"
                continue
                ;;
        esac
        printf '%s\n' "$line"
    done <.env >"$tmp"
    [ "$mode" = append ] && printf '%s=%s\n' "$1" "$2" >>"$tmp"
    mv -f "$tmp" .env
}

# env_unset NAME: comments out NAME's lines in .env, as .env.example has them.
env_unset() {
    tmp=$(mktemp .env.XXXXXX)
    while IFS= read -r line || [ -n "$line" ]; do
        case $line in
            "$1="*) line="#$1=" ;;
        esac
        printf '%s\n' "$line"
    done <.env >"$tmp"
    mv -f "$tmp" .env
}

# env_has NAME: whether .env has a NAME= line (also an empty one).
env_has() {
    [ -f .env ] || return 1
    while IFS= read -r line || [ -n "$line" ]; do
        case $line in
            "$1="*) return 0 ;;
        esac
    done <.env
    return 1
}

# random_hex BYTES: that many random bytes, as hexadecimal.
random_hex() {
    od -An -vtx1 -N"$1" /dev/urandom | tr -d ' \n'
}

# has_profile NAME: whether COMPOSE_PROFILES in .env names it.
has_profile() {
    case ",$(env_get COMPOSE_PROFILES)," in
        *,"$1",*) return 0 ;;
    esac
    return 1
}

uses_keycloak() {
    case $(env_get USE_KEYCLOAK) in
        true | True | TRUE | t) return 0 ;;
    esac
    return 1
}

# ---- prompts ------------------------------------------------------------

interactive() { [ -t 0 ]; }

# ask PROMPT: reads a line into REPLY.
ask() {
    printf '%s' "$1" >&2
    IFS= read -r REPLY || die "no input"
}

# ask_secret PROMPT: as ask, without echo.
ask_secret() {
    saved=$(stty -g)
    trap 'stty "$saved"; exit 130' INT TERM
    # Echo off before the prompt shows, so nothing typed ahead is shown.
    stty -echo
    printf '%s' "$1" >&2
    IFS= read -r REPLY || REPLY=
    stty "$saved"
    trap - INT TERM
    printf '\n' >&2
}

# ask_value PROMPT: a non-empty line without control characters, into REPLY.
ask_value() {
    while :; do
        ask "$1"
        case $REPLY in
            '' | ' '* | *' ') warn "Empty, or spaces around it: again." ;;
            *[[:cntrl:]]*) warn "Control characters are not allowed: again." ;;
            *) return 0 ;;
        esac
    done
}

# ask_password [MAX_BYTES]: a new password, typed twice, into PASSWORD.
ask_password() {
    while :; do
        ask_secret "Password (not shown): "
        PASSWORD=$REPLY
        case $PASSWORD in
            '') warn "No password given: again." && continue ;;
            *[[:cntrl:]]*) warn "Control characters are not allowed: again." && continue ;;
        esac
        if [ -n "${1:-}" ]; then
            bytes=$(printf '%s' "$PASSWORD" | wc -c | tr -d ' ')
            if [ "$bytes" -gt "$1" ]; then
                warn "Longer than $1 bytes (bcrypt uses no more): again."
                continue
            fi
        fi
        ask_secret "The same password again: "
        [ "$REPLY" = "$PASSWORD" ] && return 0
        warn "The passwords differ: again."
    done
}

# ---- checks -------------------------------------------------------------

check_docker() {
    command -v docker >/dev/null 2>&1 ||
        die "Docker is not installed: https://docs.docker.com/engine/install/ (Windows: Docker Desktop with WSL 2; run this script in WSL)."
    version=$(docker compose version --short 2>/dev/null) ||
        die "Docker Compose v2 (docker compose) is missing: https://docs.docker.com/compose/install/"
    version=${version#v}
    major=${version%%.*}
    minor=${version#*.}
    minor=${minor%%.*}
    case $major.$minor in
        *[!0-9.]* | .* | *.) die "Unknown Docker Compose version: $version" ;;
    esac
    if [ "$major" -lt 2 ] || { [ "$major" -eq 2 ] && [ "$minor" -lt 20 ]; }; then
        die "Docker Compose $version is too old: 2.20 or later is needed."
    fi
    docker info >/dev/null 2>&1 ||
        die "Docker does not answer: start it; on Linux, add yourself to the docker group (sudo usermod -aG docker \"\$USER\", then sign in again)."
}

check_frontend() {
    has_profile frontend || return 0
    dir=$(env_get SINDIT_FRONTEND_DIR)
    dir=${dir:-../sindit-frontend}
    [ -f "$dir/package.json" ] && return 0
    say "The frontend checkout is missing at $dir (SINDIT_FRONTEND_DIR in .env). Clone it with:"
    say "  git clone $FRONTEND_REPO_URL $dir"
    if interactive; then
        ask "Clone it now? [y/N] "
        case $REPLY in
            y | Y | yes)
                command -v git >/dev/null 2>&1 || die "git is not installed."
                git clone -- "$FRONTEND_REPO_URL" "$dir"
                return 0
                ;;
        esac
    fi
    die "no frontend checkout (or run ./setup.sh --no-frontend)."
}

# ---- set up .env ---------------------------------------------------------

# prepare_env: creates .env or adds what it lacks, and applies the option of
# the command line (sign-in, services), if one was given.
prepare_env() {
    [ -f .env.example ] || die ".env.example is missing: run this from the sindit checkout."
    if [ ! -e .env ]; then
        cp .env.example .env
        say "Created .env (mode 0600) with random secrets."
        new_env=1
    else
        new_env=
    fi
    chmod 600 .env

    if [ -n "$new_env" ] || [ -n "$option_given" ] || ! env_has COMPOSE_PROFILES; then
        apply_option
    fi

    [ -n "$(env_get KC_BOOTSTRAP_ADMIN_USERNAME)" ] || env_set KC_BOOTSTRAP_ADMIN_USERNAME admin
    for name in KC_DB_PASSWORD KC_BOOTSTRAP_ADMIN_PASSWORD; do
        if [ -z "$(env_get "$name")" ]; then
            env_set "$name" "$(random_hex 24)"
            [ -n "$new_env" ] || say "Added a random $name to .env."
        fi
    done
    if [ -n "$(env_get KEYCLOAK_SERVER_URL)" ] && uses_keycloak; then
        ask_client_secret
    elif [ -z "$(env_get KEYCLOAK_CLIENT_SECRET)" ]; then
        env_set KEYCLOAK_CLIENT_SECRET "$(random_hex 32)"
        [ -n "$new_env" ] || say "Added a random KEYCLOAK_CLIENT_SECRET to .env."
    fi
}

apply_option() {
    case $signin in
        keycloak) profiles=keycloak ;;
        *) profiles= ;;
    esac
    case $scope in
        all) profiles=${profiles:+$profiles,}backend,frontend ;;
        no-frontend) profiles=${profiles:+$profiles,}backend ;;
    esac
    old_profiles=$(env_get COMPOSE_PROFILES)
    old_url=$(env_get KEYCLOAK_SERVER_URL)
    env_set COMPOSE_PROFILES "$profiles"
    if [ "$signin" = accounts ]; then
        env_set USE_KEYCLOAK false
    else
        env_set USE_KEYCLOAK true
    fi
    if [ "$signin" = external ]; then
        env_set KEYCLOAK_SERVER_URL "$keycloak_url"
        [ -n "$(env_get KC_HOSTNAME)" ] || env_set KC_HOSTNAME "$keycloak_url"
    elif [ -n "$old_url" ]; then
        env_unset KEYCLOAK_SERVER_URL
        # The public URL setup set for that Keycloak (not one of your own).
        [ "$(env_get KC_HOSTNAME)" = "$old_url" ] && env_unset KC_HOSTNAME
    fi
    if [ -z "$new_env" ] && [ "$old_profiles" != "$profiles" ]; then
        say "Changed COMPOSE_PROFILES in .env from '$old_profiles' to '$profiles'."
    fi
}

# Your own Keycloak: its sindit client's secret, asked (Enter keeps the one in
# .env), never generated.
ask_client_secret() {
    current=$(env_get KEYCLOAK_CLIENT_SECRET)
    if ! interactive; then
        [ -n "$current" ] || die "KEYCLOAK_CLIENT_SECRET (your Keycloak's sindit client secret) is not in .env: run ./setup.sh in a terminal, or set it there."
        return 0
    fi
    while :; do
        if [ -n "$current" ]; then
            ask_secret "Secret of the sindit client in your Keycloak (not shown; Enter keeps the one in .env): "
            [ -z "$REPLY" ] && return 0
        else
            ask_secret "Secret of the sindit client in your Keycloak (not shown): "
        fi
        case $REPLY in
            '' | *[[:cntrl:]]* | *' '*) warn "Empty, or with spaces or control characters: again." ;;
            *)
                env_set KEYCLOAK_CLIENT_SECRET "$REPLY"
                return 0
                ;;
        esac
    done
}

# ---- Docker --------------------------------------------------------------

start_services() {
    if has_profile backend && [ ! -d data_sindit ]; then
        mkdir -m 700 data_sindit
    fi
    # Services of profiles no longer chosen (an earlier option) are stopped.
    inactive=
    has_profile keycloak || inactive="$inactive keycloak"
    has_profile backend || inactive="$inactive sindit"
    has_profile frontend || inactive="$inactive frontend"
    if [ -n "$inactive" ]; then
        # shellcheck disable=SC2086 # a list of service names
        docker compose $ALL_PROFILES stop $inactive >/dev/null 2>&1 || true
    fi
    if [ "${1:-}" = build ]; then
        say "Building the images (the first time takes several minutes)..."
        docker compose build
    fi
    say "Starting; waiting until every service is healthy..."
    if ! docker compose up -d --wait --wait-timeout "$WAIT_TIMEOUT"; then
        docker compose ps
        die "a service did not become healthy: see docker compose logs <service>."
    fi
}

# The Keycloak admin script, run in the keycloak container with bash. It signs
# in as the bootstrap admin, whose username and password the container has in
# its environment (from .env), handing the password to kcadm as KC_CLI_PASSWORD
# (kcadm reads no password from a pipe); kcadm's token goes to a temporary
# config file, deleted on exit. For create, its standard input has the new
# user's username, e-mail, first and last name and password, one per line.
# shellcheck disable=SC2016 # expanded by bash in the container
KEYCLOAK_ADMIN_SCRIPT='
set -eu
cfg=$(mktemp)
trap "rm -f \"\$cfg\"" EXIT
kcadm() { /opt/keycloak/bin/kcadm.sh "$@" --config "$cfg"; }
if ! KC_CLI_PASSWORD=$KC_BOOTSTRAP_ADMIN_PASSWORD /opt/keycloak/bin/kcadm.sh \
    config credentials --config "$cfg" --server http://localhost:8080 \
    --realm master --user "$KC_BOOTSTRAP_ADMIN_USERNAME" >/dev/null 2>&1; then
    echo "Keycloak refused its bootstrap admin." >&2
    exit 4
fi
json() { local s=${1//\\/\\\\}; s=${s//\"/\\\"}; printf "\"%s\"" "$s"; }
case $1 in
count) kcadm get users/count -r sindit ;;
create)
    IFS= read -r username; IFS= read -r email; IFS= read -r first
    IFS= read -r last; IFS= read -r password
    printf "{\"username\":%s,\"email\":%s,\"firstName\":%s,\"lastName\":%s,\"enabled\":true,\"credentials\":[{\"type\":\"password\",\"value\":%s,\"temporary\":false}]}" \
        "$(json "$username")" "$(json "$email")" "$(json "$first")" "$(json "$last")" "$(json "$password")" |
        kcadm create users -r sindit -f - >/dev/null
    ;;
esac
'

# keycloak_admin count|create [LINE...]: runs the script with the LINEs on its
# standard input.
keycloak_admin() {
    action=$1
    shift
    printf '%s\n' "$@" |
        docker compose exec -T keycloak bash -c "$KEYCLOAK_ADMIN_SCRIPT" keycloak-admin "$action"
}

create_keycloak_user() {
    count=$(keycloak_admin count) || die "could not read Keycloak's users: KC_BOOTSTRAP_ADMIN_PASSWORD in .env counts on Keycloak's first start only. Add a user in the admin console (README)."
    case $count in
        *[!0-9]* | '') die "unexpected answer from Keycloak: $count" ;;
    esac
    if [ "$count" -gt 0 ]; then
        say "Keycloak's realm sindit has users already: none created."
        return 0
    fi
    if ! interactive; then
        say "No user created (no terminal): run ./setup.sh again in a terminal, or add one in Keycloak's admin console (README)."
        return 0
    fi
    say ""
    say "Create the first SINDIT user (in Keycloak):"
    ask_value "Username: "
    username=$REPLY
    ask_value "E-mail: "
    email=$REPLY
    ask_value "First name: "
    first=$REPLY
    ask_value "Last name: "
    last=$REPLY
    ask_password
    keycloak_admin create "$username" "$email" "$first" "$last" "$PASSWORD" ||
        die "Keycloak did not create the user (see above)."
    PASSWORD=
    say "Created the user $username."
}

create_account() {
    rc=0
    docker compose exec -T sindit python /app/sindit/authentication/first_account.py has-accounts || rc=$?
    case $rc in
        0)
            say "The accounts file has accounts already: none created."
            return 0
            ;;
        1) ;;
        *) die "could not read the accounts file (./data_sindit/user.json)." ;;
    esac
    if ! interactive; then
        say "No account created (no terminal): run ./setup.sh again in a terminal, or add one as README, Add a user, says."
        return 0
    fi
    say ""
    say "Create the first SINDIT account (in ./data_sindit/user.json):"
    ask_value "Username: "
    username=$REPLY
    ask_password 72
    printf '%s\n' "$username" "$PASSWORD" |
        docker compose exec -T sindit python /app/sindit/authentication/first_account.py add ||
        die "the account was not added (see above)."
    PASSWORD=
    say "Added the account $username; restarting the backend to read it..."
    docker compose restart sindit >/dev/null
    docker compose up -d --wait --wait-timeout "$WAIT_TIMEOUT" ||
        die "the backend did not become healthy again: see docker compose logs sindit."
}

create_first_user() {
    if uses_keycloak; then
        if [ -n "$(env_get KEYCLOAK_SERVER_URL)" ]; then
            say "Sign-in with your Keycloak: add users there (realm sindit, Users, Add user; then Credentials, Set password with Temporary off)."
            say "KC_HOSTNAME in .env is its URL for the browser (the account link): $(env_get KC_HOSTNAME)"
        elif has_profile keycloak; then
            create_keycloak_user
        fi
    elif has_profile backend; then
        create_account
    fi
}

# ---- output --------------------------------------------------------------

# url BIND PORT: the URL of a port published on BIND.
url() {
    case $1 in
        '' | 127.0.0.1 | 0.0.0.0) printf 'http://localhost:%s' "$2" ;;
        *:*) printf 'http://[%s]:%s' "$1" "$2" ;;
        *) printf 'http://%s:%s' "$1" "$2" ;;
    esac
}

print_urls() {
    frontend=$(url "$(env_get SINDIT_FRONTEND_BIND)" "$(env_get SINDIT_FRONTEND_PORT)")
    keycloak=$(url "$(env_get KC_HTTP_BIND)" "$(env_get KC_HTTP_HOST_PORT)")
    api_port=$(env_get SINDIT_API_PORT)
    graphdb_port=$(env_get GRAPHDB_HOST_PORT)
    say ""
    has_profile frontend && say "Open SINDIT:      $frontend"
    has_profile backend && say "API (Swagger):    http://localhost:${api_port:-9017}/docs"
    if has_profile keycloak; then
        say "Keycloak admin:   $keycloak/admin (user and password: KC_BOOTSTRAP_ADMIN_USERNAME, KC_BOOTSTRAP_ADMIN_PASSWORD in .env)"
    fi
    say "GraphDB:          http://localhost:${graphdb_port:-7200}"
    if ! has_profile backend; then
        print_host_commands
    fi
}

# Services only: how to run the backend and the frontend from the checkouts.
print_host_commands() {
    graphdb_port=$(env_get GRAPHDB_HOST_PORT)
    kc_port=$(env_get KC_HTTP_HOST_PORT)
    settings=
    [ "${graphdb_port:-7200}" = 7200 ] || settings="GRAPHDB_PORT=$graphdb_port "
    if uses_keycloak && [ -z "$(env_get KEYCLOAK_SERVER_URL)" ] && [ "${kc_port:-8081}" != 8081 ]; then
        settings="${settings}KEYCLOAK_SERVER_URL=http://localhost:$kc_port "
    fi
    say ""
    say "Run the backend from this folder (needs uv):"
    say "  uv sync --locked"
    say "  ${settings}uv run --env-file .env --no-sync python src/sindit/run_sindit.py"
    if ! uses_keycloak; then
        say "  with your account in src/sindit/environment_and_configuration/user.json (README, Local account)."
    fi
    dir=$(env_get SINDIT_FRONTEND_DIR)
    say "Run the frontend from ${dir:-../sindit-frontend} (needs Node.js), with these lines in its .env:"
    say "  PUBLIC_SINDIT_BACKEND_API=http://localhost:9017"
    if uses_keycloak; then
        account=$(env_get KC_HOSTNAME)
        [ -n "$account" ] || account=$(url "$(env_get KC_HTTP_BIND)" "${kc_port:-8081}")
        say "  PUBLIC_USE_KEYCLOAK=true"
        say "  PUBLIC_KEYCLOAK_ACCOUNT_URL=$account/realms/sindit/account"
    else
        say "  PUBLIC_USE_KEYCLOAK=false"
    fi
    say "  npm install && npm run dev"
}

print_commands() {
    say ""
    say "Stop: ./setup.sh stop    Start again: ./setup.sh start    Status: ./setup.sh status"
    say "Delete all data: ./setup.sh reset    After git pull: ./setup.sh (rebuilds)"
}

# ---- commands --------------------------------------------------------------

need_env() {
    [ -f .env ] || die "no .env here: run ./setup.sh first."
}

cmd_setup() {
    check_docker
    prepare_env
    check_frontend
    start_services build
    create_first_user
    print_urls
    print_commands
}

cmd_start() {
    need_env
    check_docker
    start_services
    print_urls
}

cmd_stop() {
    need_env
    # shellcheck disable=SC2086 # the profile options
    docker compose $ALL_PROFILES stop
}

cmd_status() {
    need_env
    docker compose ps
    print_urls
}

cmd_reset() {
    need_env
    interactive || die "reset asks before it deletes data: run it in a terminal."
    say "This deletes all SINDIT data of this folder: GraphDB's repositories"
    say "(./GraphDB/home/data), workspaces, vaults and accounts (./data_sindit),"
    say "and Keycloak's database with its users. .env (the secrets) is kept."
    ask "Type delete to go on: "
    [ "$REPLY" = delete ] || die "nothing deleted."
    # shellcheck disable=SC2086 # the profile options
    docker compose $ALL_PROFILES down --volumes --remove-orphans
    # The folders belong to root (the containers write them): emptied in a
    # throwaway container of the GraphDB image, which mounts GraphDB's.
    [ -d data_sindit ] || mkdir -m 700 data_sindit
    docker compose run --rm --no-deps --entrypoint bash \
        -v "$REPO/data_sindit:/sindit-data" graphdb \
        -c 'shopt -s dotglob nullglob; rm -rf -- /opt/graphdb/dist/data/* /sindit-data/*'
    # The network that run created.
    docker compose down >/dev/null 2>&1 || true
    say "Deleted. ./setup.sh sets SINDIT up again (with a new first user)."
}

# ---- main ------------------------------------------------------------------

# set_signin keycloak|accounts|external: one sign-in option per run.
set_signin() {
    [ -z "$signin_given" ] || [ "$signin" = "$1" ] ||
        die "--keycloak, --accounts and --keycloak-url exclude each other."
    signin=$1 signin_given=1 option_given=1
}

command=setup
signin_given=
signin=keycloak
scope=all
keycloak_url=
option_given=
while [ $# -gt 0 ]; do
    case $1 in
        -h | --help)
            usage
            exit 0
            ;;
        --keycloak) set_signin keycloak ;;
        --accounts) set_signin accounts ;;
        --keycloak-url)
            [ $# -ge 2 ] || die "--keycloak-url needs a URL."
            set_signin external
            keycloak_url=$2
            shift
            ;;
        --keycloak-url=*)
            set_signin external
            keycloak_url=${1#*=}
            ;;
        --no-frontend | --services-only)
            [ "$scope" = all ] || [ "$scope" = "${1#--}" ] ||
                die "--no-frontend and --services-only exclude each other."
            scope=${1#--} option_given=1
            ;;
        start | stop | status | reset)
            [ "$command" = setup ] || die "one command at a time."
            command=$1
            ;;
        *)
            usage >&2
            exit 2
            ;;
    esac
    shift
done
if [ "$signin" = external ]; then
    case $keycloak_url in
        http://?* | https://?*) ;;
        *) die "--keycloak-url needs an http:// or https:// URL." ;;
    esac
    case $keycloak_url in
        *[[:space:]]* | *[[:cntrl:]]*) die "--keycloak-url has spaces or control characters." ;;
    esac
    keycloak_url=${keycloak_url%/}
fi
[ "$command" = setup ] || [ -z "$option_given" ] ||
    die "options are for the set-up only (./setup.sh [option...])."
case $command in
    setup) cmd_setup ;;
    start) cmd_start ;;
    stop) cmd_stop ;;
    status) cmd_status ;;
    reset) cmd_reset ;;
esac
