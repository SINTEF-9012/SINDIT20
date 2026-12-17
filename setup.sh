#!/bin/sh
# SINDIT in Docker, from the clone to a signed-in user, in one command:
# creates .env with random secrets, builds and starts docker-compose.yaml,
# sets up HashiCorp Vault, waits until it is healthy and creates the first
# user. ./setup.sh --help
#
# Passwords and secrets never go into a command line (they would show in ps):
# they are read and passed on with shell builtins (read, printf) only, to a
# container's standard input.
set -eu
umask 077
# Typed and generated secrets go into these: never exported, even if the
# calling shell did.
unset PASSWORD REPLY new_secret vault_key vault_root token

cd "$(dirname -- "$0")"
REPO=$(pwd)

FRONTEND_REPO_URL=https://gitlab.sintef.no/sct/sd/sindit/sindit-frontend.git
# Seconds `up` waits for every service to be healthy (the first Keycloak start
# takes minutes).
WAIT_TIMEOUT=900
ALL_PROFILES="--profile vault --profile keycloak --profile backend --profile frontend"
LOCK=.setup.lock
# Vault's unseal key (first line) and root token (second line), written when
# Vault is set up; docker-compose.yaml mounts it into vault-unseal.
VAULT_KEY_FILE=.vault-unseal-key
# The backend's Vault token: renewable for ever, but it expires when not
# renewed for this long, in seconds: 30 days (the backend renews it while it
# runs; setup.sh start gives it a new one after a longer stop).
VAULT_TOKEN_PERIOD=2592000

# On exit (also after Ctrl-C): the terminal's echo back on, no temporary copy
# of .env (it holds the secrets) and no lock left behind.
tmp=
saved=
locked=
# COMPOSE_PROFILES as it was before a move added the vault profile: put back
# on any exit before the move has switched the store.
restore_profiles=
cleanup() {
    [ -z "$saved" ] || stty "$saved" 2>/dev/null || :
    [ -z "$tmp" ] || rm -f "$tmp"
    if [ -n "$restore_profiles" ]; then
        profiles_back=${restore_profiles#x}
        restore_profiles=
        env_set COMPOSE_PROFILES "$profiles_back" 2>/dev/null || :
        [ -z "$tmp" ] || rm -f "$tmp"
    fi
    [ -z "$locked" ] || rmdir "$LOCK" 2>/dev/null || :
}
trap cleanup EXIT
trap 'exit 130' INT TERM

usage() {
    cat <<'EOF'
Usage: ./setup.sh [option...]      set up and start SINDIT in Docker
       ./setup.sh start|stop|status|reset

Set up (needs Docker with Compose 2.20 or later; on Windows, run it in WSL 2):
creates .env from .env.example with random secrets (an existing .env is kept,
only missing values are added), builds and starts the services, sets up
HashiCorp Vault for users' secrets (its unseal key and root token in
.vault-unseal-key), waits until they are healthy, creates the first user
(asked for here, once) and prints the URL to open. Running it again is safe:
secrets, Vault and users stay.

Options (without any, a new .env gets everything with Keycloak, an existing
.env keeps its choice):
  --keycloak            everything, sign-in with Keycloak in Docker (default)
  --accounts            sign-in with the accounts file instead of Keycloak
  --keycloak-url URL    sign-in with your own Keycloak at URL (as the backend
                        container reaches it); no user is created
  --no-frontend         no frontend: for API use, or a frontend run elsewhere
  --services-only       GraphDB (and Keycloak) only; prints how to run the
                        backend and the frontend from the checkouts
  --vault               users' secrets in HashiCorp Vault (a new .env's
                        default): moves those of the file vault there
  --file-vault          users' secrets in the file vault (./data_sindit):
                        moves those of HashiCorp Vault there
  -h, --help            this text

Commands:
  start                 start the services again (after stop, or a reboot) and
                        unseal Vault
  stop                  stop the services; the data stays
  status                show the services and the URLs (or that they are
                        stopped), and whether Vault is sealed
  reset                 delete all data (asks first), Vault's and its key file
                        too; .env is kept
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
        # Quoted: up to the closing quote (a comment may follow).
        \"*) value=${value#\"} value=${value%%\"*} ;;
        \'*) value=${value#\'} value=${value%%\'*} ;;
        *)
            # As Compose reads an unquoted value: a comment after a blank
            # ends it, and blanks around it do not count.
            value=${value%%[[:space:]]#*}
            value=${value%"${value##*[![:space:]]}"}
            ;;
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
    tmp=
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
    tmp=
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

# uses_keycloak: whether the backend signs in with Keycloak (without
# USE_KEYCLOAK, Compose's default: true).
uses_keycloak() {
    case $(env_get USE_KEYCLOAK) in
        '' | true | True | TRUE | t) return 0 ;;
    esac
    return 1
}

# uses_vault: whether the backend keeps users' secrets in HashiCorp Vault
# (without USE_HASHICORP_VAULT, Compose's default: the file vault).
uses_vault() {
    case $(env_get USE_HASHICORP_VAULT) in
        true | True | TRUE | t) return 0 ;;
    esac
    return 1
}

# has_file_vault: whether ./data_sindit has a file vault (or cannot be read,
# so might have one).
has_file_vault() {
    [ -e data_sindit/vault.properties ] ||
        { [ -d data_sindit ] && [ ! -x data_sindit ]; }
}

# current_signin: the sign-in .env has: keycloak, accounts or external.
current_signin() {
    if ! uses_keycloak; then
        echo accounts
    elif [ -n "$(env_get KEYCLOAK_SERVER_URL)" ]; then
        echo external
    else
        echo keycloak
    fi
}

# current_scope: the services COMPOSE_PROFILES in .env has.
current_scope() {
    if ! has_profile backend; then
        echo services-only
    elif ! has_profile frontend; then
        echo no-frontend
    else
        echo all
    fi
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
    # Echo off before the prompt shows, so nothing typed ahead is shown.
    stty -echo
    printf '%s' "$1" >&2
    IFS= read -r REPLY || REPLY=
    stty "$saved"
    saved=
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
# the command line (sign-in, services). Without one, an existing .env keeps its
# choice; settings it lacks get Compose's defaults.
prepare_env() {
    [ -f .env.example ] || die ".env.example is missing: run this from the sindit checkout."
    new_env=
    [ -e .env ] || new_env=1
    old_signin=keycloak old_url=
    # Users' secrets: Vault for a new installation; one with a file vault
    # keeps it, as does an existing .env (docs/install.md, "Secrets").
    storage=vault
    if [ -n "$new_env" ] && has_file_vault; then
        storage=files
        [ "$storage_wanted" = vault ] ||
            say "./data_sindit has a file vault: its secrets stay there (USE_HASHICORP_VAULT=false; ./setup.sh --vault moves them to HashiCorp Vault)."
    fi
    vault_on_before=
    if [ -z "$new_env" ]; then
        chmod 600 .env
        has_profile vault && vault_on_before=1
        old_signin=$(current_signin)
        old_url=$(env_get KEYCLOAK_SERVER_URL)
        uses_vault || storage=files
        if [ -z "$option_given" ]; then
            signin=$old_signin keycloak_url=$old_url
            env_has COMPOSE_PROFILES && scope=$(current_scope)
        fi
    fi
    # --vault or --file-vault: a store with secrets has them moved (once the
    # services run: move_secrets); an empty one is just switched.
    move=
    if [ -n "$storage_wanted" ] && [ -n "$new_env" ]; then
        # Without .env, which store the backend used is unknown: never
        # mirror one over the other.
        volume=$(vault_volume) ||
            die "Docker did not say whether this project has a Vault volume (docker volume ls): nothing changed, run ./setup.sh again."
        if has_file_vault || [ -e "$VAULT_KEY_FILE" ] || [ -L "$VAULT_KEY_FILE" ] || [ -n "$volume" ]; then
            die "this folder has users' secrets (./data_sindit's file vault, or Vault's $VAULT_KEY_FILE) but no .env, so which store the backend used is unknown: restore .env from your backup, then run ./setup.sh $(storage_option "$storage_wanted") again."
        fi
        storage=$storage_wanted
    elif [ -n "$storage_wanted" ]; then
        # The services Compose runs must be those setup reads from
        # COMPOSE_PROFILES (a variable, or export, would differ).
        compose_profiles_match ||
            die "Compose reads COMPOSE_PROFILES in .env differently from setup.sh (write it as NAME=a,b,c, without export, quotes or variables): nothing changed."
        # The store as Compose reads the current .env must be setup's view,
        # before deciding anything: never move from (or skip moving out of)
        # a store the backend does not use.
        effective=$(compose_store) ||
            die "Compose could not read the backend's store from .env (docker compose config): nothing changed. Run ./setup.sh first, then $(storage_option "$storage_wanted")."
        [ "$effective" = "$storage" ] ||
            die "Compose reads USE_HASHICORP_VAULT in .env differently from setup.sh (write it as true or false, without quotes, a comment or a variable): nothing changed."
    fi
    if [ -n "$storage_wanted" ] && [ -z "$new_env" ] && [ "$storage_wanted" != "$storage" ]; then
        move=$storage_wanted
    elif [ -n "$storage_wanted" ] && [ -z "$new_env" ]; then
        say "Users' secrets are in $(storage_name "$storage") already: nothing to move."
    fi
    # Everything that can refuse is asked before .env changes.
    if [ -n "$move" ]; then
        if [ "$scope" = services-only ] || { env_has COMPOSE_PROFILES && ! has_profile backend; }; then
            die "--vault and --file-vault move the secrets of the backend in Docker (./data_sindit), and --services-only runs none: see docs/install.md, Secrets."
        fi
        # The source must exist: never set up an empty Vault to move from.
        if [ "$move" = files ] && [ ! -e "$VAULT_KEY_FILE" ]; then
            die "--file-vault moves the secrets of HashiCorp Vault, but $VAULT_KEY_FILE (its key) is missing: restore it from your backup. Nothing changed."
        fi
    fi
    new_secret=
    [ "$signin" != external ] || ask_client_secret
    # A new .env for existing data: which sign-in made it is unknown.
    if [ -n "$new_env" ] || [ "$signin" != "$old_signin" ] || [ "$keycloak_url" != "$old_url" ]; then
        confirm_signin_change
    fi

    if [ -n "$new_env" ]; then
        cp .env.example .env
        chmod 600 .env
        say "Created .env (mode 0600) with random secrets."
    fi
    # A missing USE_KEYCLOAK alone keeps Compose's default (true).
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
    set_client_secret
}

# storage_name vault|files: how the messages name a store.
storage_name() {
    if [ "$1" = vault ]; then
        printf 'HashiCorp Vault'
    else
        printf 'the file vault'
    fi
}

# compose_store: vault or files, as Compose gives USE_HASHICORP_VAULT to the
# backend with the current .env (the backend's test: True, true, t, TRUE).
compose_store() {
    rendered=$(docker compose --profile backend config sindit 2>/dev/null) || return 1
    value=$(printf '%s\n' "$rendered" |
        sed -n 's/^ *USE_HASHICORP_VAULT: "\{0,1\}\([^"]*\)"\{0,1\}$/\1/p' | head -n 1)
    case $value in
        True | true | t | TRUE) printf vault ;;
        *) printf files ;;
    esac
}

# compose_profiles_match: whether the services Compose runs with the current
# .env are those of the profiles setup.sh reads there.
compose_profiles_match() {
    services=$(docker compose config --services 2>/dev/null) || return 1
    services=$(printf '%s\n' "$services" | sort | tr '\n' ' ')
    expected=graphdb
    ! has_profile vault || expected="$expected vault vault-unseal"
    ! has_profile keycloak || expected="$expected keycloak"
    ! has_profile backend || expected="$expected sindit"
    ! has_profile frontend || expected="$expected frontend"
    # shellcheck disable=SC2086 # a list of service names
    expected=$(printf '%s\n' $expected | sort | tr '\n' ' ')
    [ "$services" = "$expected" ]
}

# storage_option vault|files: the option that chooses a store.
storage_option() {
    if [ "$1" = vault ]; then
        printf -- '--vault'
    else
        printf -- '--file-vault'
    fi
}

# set_profile NAME on|off: adds NAME to COMPOSE_PROFILES in .env, or removes it.
set_profile() {
    rest=
    old_ifs=$IFS
    IFS=,
    for name in $(env_get COMPOSE_PROFILES); do
        [ -z "$name" ] || [ "$name" = "$1" ] || rest=${rest:+$rest,}$name
    done
    IFS=$old_ifs
    [ "$2" = off ] || rest=$1${rest:+,$rest}
    env_set COMPOSE_PROFILES "$rest"
}

apply_option() {
    profiles=
    # Vault runs with its store; one that ran before keeps running (a move
    # back to it, or one that failed, finds it).
    if [ "$storage" = vault ] || [ -n "$vault_on_before" ]; then
        profiles=vault
    fi
    [ "$signin" != keycloak ] || profiles=${profiles:+$profiles,}keycloak
    case $scope in
        all) profiles=${profiles:+$profiles,}backend,frontend ;;
        no-frontend) profiles=${profiles:+$profiles,}backend ;;
    esac
    old_profiles=$(env_get COMPOSE_PROFILES)
    env_set COMPOSE_PROFILES "$profiles"
    if [ "$signin" = accounts ]; then
        env_set USE_KEYCLOAK false
    else
        env_set USE_KEYCLOAK true
    fi
    if [ "$storage" = vault ]; then
        env_set USE_HASHICORP_VAULT true
    else
        env_set USE_HASHICORP_VAULT false
    fi
    kc_hostname=$(env_get KC_HOSTNAME)
    if [ "$signin" = external ]; then
        env_set KEYCLOAK_SERVER_URL "$keycloak_url"
        # Its public URL: the one given, unless you set another.
        if [ -z "$kc_hostname" ] || [ "$kc_hostname" = "$old_url" ]; then
            env_set KC_HOSTNAME "$keycloak_url"
        fi
    elif [ -n "$old_url" ]; then
        env_unset KEYCLOAK_SERVER_URL
        # The public URL setup set for that Keycloak (not one of your own).
        [ "$kc_hostname" != "$old_url" ] || env_unset KC_HOSTNAME
    fi
    if [ -z "$new_env" ] && [ "$old_profiles" != "$profiles" ]; then
        say "Changed COMPOSE_PROFILES in .env from '$old_profiles' to '$profiles'."
    fi
}

# Workspaces, graphs and vaults belong to usernames, whichever sign-in made
# them: a user of the new sign-in with an old username would get that data.
confirm_signin_change() {
    if [ ! -e data_sindit/workspace.json ] && { [ ! -d data_sindit ] || [ -x data_sindit ]; }; then
        return 0
    fi
    warn "This sets the sign-in anew, and this installation has data: workspaces, graphs"
    warn "and vaults belong to usernames, so a user of the new sign-in with the username"
    warn "of an earlier user gets that user's data. Check the usernames of both first."
    interactive || die "a sign-in change asks first: run ./setup.sh in a terminal."
    ask "Type switch to go on: "
    [ "$REPLY" = switch ] || die "nothing changed."
}

# ask_client_secret: your own Keycloak's sindit client secret into new_secret
# (empty: keep the one in .env). The secret in .env is that Keycloak's only if
# .env was set up for it; else it is the bundled Keycloak's, and kept apart.
ask_client_secret() {
    current=$(env_get KEYCLOAK_CLIENT_SECRET)
    keep=
    # Only the same Keycloak's: a secret is never sent to another server.
    if [ "$old_signin" = external ] && [ "$old_url" = "$keycloak_url" ] && [ -n "$current" ]; then
        keep=1
    fi
    if ! interactive; then
        [ -n "$keep" ] || die "--keycloak-url needs the secret of that Keycloak's sindit client: run ./setup.sh in a terminal (it asks for it)."
        return 0
    fi
    while :; do
        if [ -n "$keep" ]; then
            ask_secret "Secret of the sindit client in your Keycloak (not shown; Enter keeps the one in .env): "
            [ -n "$REPLY" ] || return 0
        else
            ask_secret "Secret of the sindit client in your Keycloak (not shown): "
        fi
        # Characters .env takes literally (Compose expands $ in values).
        case $REPLY in
            '' | *[!A-Za-z0-9._~+/=-]*) warn "Empty, or a character other than letters, digits and ._~+/=-: again." ;;
            *)
                new_secret=$REPLY
                return 0
                ;;
        esac
    done
}

# set_client_secret: the sindit client secret for the chosen Keycloak. The
# bundled Keycloak's is kept in SETUP_BUNDLED_CLIENT_SECRET while your own
# Keycloak's is in use, and comes back with --keycloak.
set_client_secret() {
    current=$(env_get KEYCLOAK_CLIENT_SECRET)
    saved_secret=$(env_get SETUP_BUNDLED_CLIENT_SECRET)
    if [ -n "$new_secret" ]; then
        if [ "$old_signin" != external ] && [ -n "$current" ] && [ -z "$saved_secret" ]; then
            env_set SETUP_BUNDLED_CLIENT_SECRET "$current"
        fi
        env_set KEYCLOAK_CLIENT_SECRET "$new_secret"
        new_secret=
    elif [ "$signin" = keycloak ] && [ -n "$saved_secret" ]; then
        env_set KEYCLOAK_CLIENT_SECRET "$saved_secret"
        env_unset SETUP_BUNDLED_CLIENT_SECRET
        say "Restored the bundled Keycloak's client secret in .env."
    elif [ -z "$current" ]; then
        env_set KEYCLOAK_CLIENT_SECRET "$(random_hex 32)"
        [ -n "$new_env" ] || say "Added a random KEYCLOAK_CLIENT_SECRET to .env."
    fi
}

# check_no_overrides: Compose takes a variable from the shell before .env, so
# setup's choices (made from .env) would not be what runs.
check_no_overrides() {
    for name in COMPOSE_FILE COMPOSE_ENV_FILES; do
        if eval "[ -n \"\${$name+set}\" ]"; then
            die "$name is set in your shell: setup.sh runs docker-compose.yaml with .env only. Unset it."
        fi
    done
    # shellcheck disable=SC2013 # variable names, one word each
    for name in $(sed -n 's/^#\{0,1\}\([A-Z_][A-Z0-9_]*\)=.*/\1/p' .env.example) \
        $(compose_variables); do
        if eval "[ -n \"\${$name+set}\" ]"; then
            die "$name is set in your shell, and Compose would take it instead of .env: unset it (setup.sh keeps every setting in .env)."
        fi
    done
}

# compose_variables: the variables docker-compose.yaml reads (${NAME...}), also
# those .env.example does not name.
# shellcheck disable=SC2016 # a literal ${, not an expansion
compose_variables() {
    tr -c 'A-Za-z0-9_${' '\n' <docker-compose.yaml |
        sed -n 's/^\${\([A-Za-z_][A-Za-z0-9_]*\)$/\1/p' | sort -u
}

# lock: one setup.sh at a time in this folder.
lock() {
    mkdir "$LOCK" 2>/dev/null ||
        die "another ./setup.sh runs in this folder (if not, remove $LOCK)."
    locked=1
}

# ---- Docker --------------------------------------------------------------

start_services() {
    if has_profile backend && [ ! -d data_sindit ]; then
        mkdir -m 700 data_sindit
    fi
    # Services of profiles no longer chosen (an earlier option) are stopped.
    inactive=
    has_profile vault || inactive="$inactive vault vault-unseal"
    has_profile keycloak || inactive="$inactive keycloak"
    has_profile backend || inactive="$inactive sindit"
    has_profile frontend || inactive="$inactive frontend"
    if [ -n "$inactive" ]; then
        # shellcheck disable=SC2086 # a list of service names
        if ! out=$(docker compose $ALL_PROFILES stop $inactive 2>&1); then
            warn "$out"
            die "could not stop the services this option leaves out:$inactive"
        fi
    fi
    if [ "${1:-}" = build ]; then
        say "Building the images (the first time takes several minutes)..."
        docker compose build ||
            die "the images did not build (see above). .env is kept: fix the cause, then run ./setup.sh again."
    fi
    prepare_vault
    say "Starting; waiting until every service is healthy..."
    if ! docker compose up -d --wait --wait-timeout "$WAIT_TIMEOUT"; then
        docker compose ps
        die "a service did not become healthy: see docker compose logs <service>."
    fi
}

# ---- Vault ----------------------------------------------------------------

# The Vault admin script, run in the vault container (busybox sh). Secrets
# reach it on its standard input only, one per line, and leave it on its
# standard output: state (none; prints uninitialized, sealed, unsealed or
# down), init (none; prints the unseal key and the root token), unseal (the
# key), configure (the root token and the backend's token, maybe empty: the
# KV version 2 mount secret and the policy sindit, then prints the backend's
# token: the one given, renewed, while it is an orphan token of the policy
# sindit alone with the period setup.sh gives, else a new one).
# shellcheck disable=SC2016 # expanded by sh in the container
VAULT_ADMIN_SCRIPT='
set -eu
# field TOKEN NAME: a field of the lookup of TOKEN.
field() { VAULT_TOKEN=$1 vault read -field="$2" auth/token/lookup-self 2>/dev/null; }
# usable TOKEN PERIOD: whether TOKEN is a token as setup.sh makes them (that
# PERIOD, in seconds), renewed now (one that cannot be renewed is not).
usable() {
    [ "$(field "$1" policies)" = "[default sindit]" ] &&
        [ "$(field "$1" orphan)" = true ] &&
        [ "$(field "$1" explicit_max_ttl)" = 0 ] &&
        [ "$(field "$1" period)" = "$2" ] &&
        VAULT_TOKEN=$1 vault token renew >/dev/null 2>&1
}
case $1 in
state)
    rc=0
    out=$(vault status -format=json 2>/dev/null) || rc=$?
    case $rc:$out in
        [02]:*"\"initialized\": false"*) echo uninitialized ;;
        [02]:*"\"sealed\": true"*) echo sealed ;;
        0:*"\"sealed\": false"*) echo unsealed ;;
        *) echo down ;;
    esac
    ;;
init)
    out=$(vault operator init -key-shares=1 -key-threshold=1 -format=json)
    key=$(printf "%s\n" "$out" | sed -n "/\"unseal_keys_b64\"/{n;s/[] \",[]//g;p;}")
    root=$(printf "%s\n" "$out" | sed -n "s/^ *\"root_token\": \"\([^\"]*\)\".*/\1/p")
    [ -n "$key" ] && [ -n "$root" ] || { echo "Vault answered init without keys." >&2; exit 4; }
    printf "%s\n%s\n" "$key" "$root"
    ;;
unseal)
    IFS= read -r key
    printf "%s" "$key" | vault write sys/unseal key=- >/dev/null
    ;;
root-ok)
    # Whether the root token is valid in this Vault (just unsealed, it takes
    # a moment to become active).
    IFS= read -r VAULT_TOKEN
    export VAULT_TOKEN
    tries=0
    until vault token lookup >/dev/null 2>&1; do
        tries=$((tries + 1))
        [ "$tries" -lt 15 ] || exit 4
        sleep 1
    done
    ;;
configure)
    IFS= read -r VAULT_TOKEN
    IFS= read -r current || current=
    export VAULT_TOKEN
    # Just unsealed, Vault takes a moment to become active.
    tries=0
    until vault token lookup >/dev/null 2>&1; do
        tries=$((tries + 1))
        if [ "$tries" -ge 30 ]; then
            echo "Vault refused the root token in .vault-unseal-key, or is not active." >&2
            exit 4
        fi
        sleep 1
    done
    if type=$(vault read -field=type sys/mounts/secret 2>/dev/null); then
        options=$(vault read -field=options sys/mounts/secret 2>/dev/null) || options=
        case $type:$options in
            kv:*version:2*) ;;
            *)
                echo "Vault has a mount secret/ that is not KV version 2: SINDIT needs KV version 2 there. Nothing changed." >&2
                exit 4
                ;;
        esac
    else
        vault secrets enable -path=secret -version=2 kv >/dev/null
    fi
    printf "%s\n" "path \"secret/data/*\" { capabilities = [\"create\", \"read\", \"update\", \"delete\"] }" \
        "path \"secret/metadata/*\" { capabilities = [\"list\", \"read\", \"delete\"] }" |
        vault policy write sindit - >/dev/null
    if [ -n "$current" ] && usable "$current" "$2"; then
        printf "%s\n" "$current"
        exit 0
    fi
    vault token create -policy=sindit -period="$2" -orphan -field=token
    echo
    ;;
esac
'

# vault_admin ACTION [LINE...]: runs the script with the LINEs on its standard
# input.
vault_admin() {
    action=$1
    shift
    printf '%s\n' "$@" |
        docker compose exec -T vault sh -c "$VAULT_ADMIN_SCRIPT" vault-admin "$action" "$VAULT_TOKEN_PERIOD"
}

# vault_state: uninitialized, sealed, unsealed or down.
vault_state() {
    state=$(vault_admin state 2>/dev/null) || state=down
    case $state in
        uninitialized | sealed | unsealed) printf '%s' "$state" ;;
        *) printf down ;;
    esac
}

# vault_volume: the volume of this Compose project that Vault keeps its data
# in, if it exists (empty otherwise). Fails when Docker cannot say.
vault_volume() {
    # Placeholders for the secrets Compose requires (only the project name is
    # read), so that this works before .env exists too.
    # shellcheck disable=SC2086 # the profile options
    config=$(KC_DB_PASSWORD=x KC_BOOTSTRAP_ADMIN_USERNAME=x \
        KC_BOOTSTRAP_ADMIN_PASSWORD=x KEYCLOAK_CLIENT_SECRET=x \
        docker compose $ALL_PROFILES config --format json 2>/dev/null) || return 1
    project=$(printf '%s\n' "$config" | sed -n 's/^  "name": "\([^"]*\)",$/\1/p' | head -n 1)
    [ -n "$project" ] || return 1
    docker volume ls -q --filter "label=com.docker.compose.project=$project" \
        --filter label=com.docker.compose.volume=vault_data
}

# key_opens_vault: whether the key file opens this project's Vault: its
# unseal key unseals it (if sealed) and its root token is valid there. Starts
# Vault if needed.
key_opens_vault() {
    docker compose up -d vault >/dev/null 2>&1 || return 1
    tries=0
    while state=$(vault_state) && [ "$state" = down ]; do
        tries=$((tries + 1))
        [ "$tries" -lt 60 ] || return 1
        sleep 1
    done
    [ "$state" != uninitialized ] || return 1
    read_vault_keys
    if [ "$state" = sealed ]; then
        vault_admin unseal "$vault_key" >/dev/null 2>&1 || return 1
    fi
    vault_admin root-ok "$vault_root" >/dev/null 2>&1 || return 1
    vault_key='' vault_root=''
}

# check_key_file: the key file is a regular file (not a link), for its owner
# only, before anything reads or mounts it.
check_key_file() {
    if [ -L "$VAULT_KEY_FILE" ] || { [ -e "$VAULT_KEY_FILE" ] && [ ! -f "$VAULT_KEY_FILE" ]; }; then
        die "$VAULT_KEY_FILE is a link or not a file: it must be the file with Vault's unseal key and root token."
    fi
    [ ! -e "$VAULT_KEY_FILE" ] || chmod 600 "$VAULT_KEY_FILE" ||
        die "could not make $VAULT_KEY_FILE readable by you only (chmod 600)."
}

# read_vault_keys: the key file's two lines into vault_key and vault_root.
read_vault_keys() {
    vault_key='' vault_root=''
    { IFS= read -r vault_key && IFS= read -r vault_root; } <"$VAULT_KEY_FILE" || :
    [ -n "$vault_key" ] && [ -n "$vault_root" ] ||
        die "$VAULT_KEY_FILE does not have Vault's unseal key and root token (two lines): restore it from your backup. (Empty because its first set-up was interrupted? Then Vault holds no secrets yet: delete its data, docker compose rm -sf vault vault-unseal and docker volume rm on its volume, then the file, and run ./setup.sh again.)"
}

# init_vault: initialises Vault (one key share) into a new key file, created
# exclusively (umask 077: mode 0600): the key exists nowhere else.
init_vault() {
    say "Setting up Vault (its unseal key and root token go to $VAULT_KEY_FILE, mode 0600: back it up with .env)..."
    if (set -C && vault_admin init >"$VAULT_KEY_FILE"); then
        return 0
    fi
    # Nothing to lose yet: Vault holds no secrets. Find out what to undo.
    case $(vault_state) in
        uninitialized)
            [ -s "$VAULT_KEY_FILE" ] || rm -f -- "$VAULT_KEY_FILE"
            die "Vault was not set up (see above): run ./setup.sh again."
            ;;
        down)
            die "Vault did not answer after its set-up (see above). Nothing was deleted: run ./setup.sh again once it answers (docker compose logs vault)."
            ;;
    esac
    volume=$(vault_volume) || volume=
    die "Vault was set up, but its unseal key did not reach $VAULT_KEY_FILE, so it can never be unsealed. It holds no secrets yet: delete its data (docker compose rm -sf vault vault-unseal, then docker volume rm ${volume:-<its volume>}), delete $VAULT_KEY_FILE, and run ./setup.sh again."
}

# prepare_vault: starts Vault and sets it up the first time (one unseal key,
# kept with the root token in .vault-unseal-key), unseals it, and makes sure
# that it has SINDIT's KV mount and policy and that .env has a valid token of
# the backend's own (a new one after the old one expired).
prepare_vault() {
    has_profile vault || return 0
    check_key_file
    # A key file, but no Vault volume in this project (a renamed folder, or
    # one deleted): never start an empty Vault next to it.
    if [ -e "$VAULT_KEY_FILE" ]; then
        volume=$(vault_volume) ||
            die "Docker did not say whether this project has a Vault volume (docker volume ls): run ./setup.sh again."
        [ -n "$volume" ] ||
            die "$VAULT_KEY_FILE exists, but this Compose project has no Vault volume: Vault's data was deleted, or is another project's (a renamed folder, COMPOSE_PROJECT_NAME). Restore the volume, or move $VAULT_KEY_FILE away (it opens nothing here) and run ./setup.sh again for an empty Vault."
    fi
    if ! out=$(docker compose up -d vault 2>&1); then
        warn "$out"
        die "Vault did not start (see above)."
    fi
    tries=0
    while state=$(vault_state) && [ "$state" = down ]; do
        tries=$((tries + 1))
        [ "$tries" -lt 60 ] || die "Vault does not answer: see docker compose logs vault."
        sleep 1
    done
    if [ "$state" = uninitialized ]; then
        if [ -e "$VAULT_KEY_FILE" ]; then
            die "Vault has no data, but $VAULT_KEY_FILE exists: Vault's volume was deleted or replaced. Restore the volume from your backup, or move $VAULT_KEY_FILE away (it opens nothing now) and run ./setup.sh again for an empty Vault."
        fi
        init_vault
        state=sealed
    elif [ ! -e "$VAULT_KEY_FILE" ]; then
        die "Vault is set up, but $VAULT_KEY_FILE (its unseal key and root token) is missing: restore it from your backup (docs/operations.md, HashiCorp Vault in Docker)."
    fi
    read_vault_keys
    if [ "$state" != unsealed ]; then
        vault_admin unseal "$vault_key" ||
            die "Vault did not unseal with the key in $VAULT_KEY_FILE (see above)."
    fi
    current=$(env_get HASHICORP_TOKEN)
    token=$(vault_admin configure "$vault_root" "$current") ||
        die "Vault could not be set up for SINDIT (see above)."
    vault_key='' vault_root=''
    case $token in
        '' | *[!A-Za-z0-9._-]*) die "Vault answered an unexpected token." ;;
    esac
    if [ "$token" != "$current" ]; then
        env_set HASHICORP_TOKEN "$token"
        say "Wrote the backend's new Vault token to .env (HASHICORP_TOKEN)."
    fi
    token='' current=''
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
    count=$(keycloak_admin count) || die "could not read Keycloak's users: KC_BOOTSTRAP_ADMIN_PASSWORD in .env counts on Keycloak's first start only. Add a user in the admin console (docs/install.md, D1)."
    case $count in
        *[!0-9]* | '') die "unexpected answer from Keycloak: $count" ;;
    esac
    if [ "$count" -gt 0 ]; then
        say "Keycloak's realm sindit has users already: none created."
        return 0
    fi
    if ! interactive; then
        say "No user created (no terminal): run ./setup.sh again in a terminal, or add one in Keycloak's admin console (docs/install.md, D1)."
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
    # Any failure, of the helper or of docker itself, stops: never "no account".
    state=$(docker compose exec -T sindit python /app/sindit/authentication/first_account.py has-accounts) ||
        state=
    case $state in
        accounts)
            say "The accounts file has accounts already: none created (after adding one by hand: docker compose restart sindit)."
            return 0
            ;;
        none) ;;
        *) die "could not read the accounts file (./data_sindit/user.json)." ;;
    esac
    if ! interactive; then
        say "No account created (no terminal): run ./setup.sh again in a terminal, or add one as docs/operations.md, Add a user, says."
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
    docker compose restart sindit >/dev/null ||
        die "the backend did not restart: run docker compose restart sindit, it reads the account then."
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
    if has_profile vault; then
        say "Vault:            users' secrets; its unseal key and root token are in $VAULT_KEY_FILE (back it up with .env)"
    fi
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
    vault_port=$(env_get VAULT_HOST_PORT)
    if has_profile vault && [ "${vault_port:-8200}" != 8200 ]; then
        settings="${settings}HASHICORP_URL=http://localhost:$vault_port "
    fi
    if uses_keycloak && [ -z "$(env_get KEYCLOAK_SERVER_URL)" ] && [ "${kc_port:-8081}" != 8081 ]; then
        settings="${settings}KEYCLOAK_SERVER_URL=http://localhost:$kc_port "
    fi
    say ""
    say "Run the backend from this folder (needs uv):"
    say "  uv sync --locked"
    say "  ${settings}uv run --env-file .env --no-sync python src/sindit/run_sindit.py"
    if ! uses_keycloak; then
        say "  with your account in src/sindit/environment_and_configuration/user.json (docs/operations.md, Local account)."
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

# move_secrets: with --vault or --file-vault on a store with secrets, moves
# them (the backend stopped) in a one-off backend container, the backend's
# Vault token on its standard input: the target ends up with exactly the
# source's secrets, each read back (common/vault/migrate.py). Only then is
# USE_HASHICORP_VAULT switched; the source stays as it is.
move_secrets() {
    [ -n "$move" ] || return 0
    if [ "$move" = vault ]; then
        direction=to-hashicorp from=files
    else
        direction=to-files from=vault
    fi
    # The store the running backend uses, as Compose read .env: the source.
    in_use=$(docker compose exec -T sindit printenv USE_HASHICORP_VAULT 2>/dev/null) ||
        die "could not ask the backend which store it uses (docker compose exec sindit): nothing moved."
    case $in_use in
        True | true | t | TRUE) in_use=vault ;;
        *) in_use=files ;;
    esac
    [ "$in_use" = "$from" ] ||
        die "the backend uses $(storage_name "$in_use"), not $(storage_name "$from") as .env seemed to say (check USE_HASHICORP_VAULT in .env): nothing moved."
    say "Moving users' secrets from $(storage_name "$from") to $(storage_name "$move"); the backend stops meanwhile..."
    docker compose stop sindit >/dev/null 2>&1 || die "the backend did not stop: nothing moved."
    if printf '%s\n' "$(env_get HASHICORP_TOKEN)" |
        docker compose run --rm --no-deps -T sindit python /app/sindit/common/vault/migrate.py "$direction"; then
        if [ "$move" = vault ]; then
            env_set USE_HASHICORP_VAULT true
            restore_profiles=
        else
            env_set USE_HASHICORP_VAULT false
            set_profile vault off
        fi
        say "The backend now uses $(storage_name "$move")."
        if [ "$move" = vault ]; then
            say "The file vault's files stay in ./data_sindit until you delete them (docs/install.md, Secrets)."
        else
            say "Vault keeps its copy (and .vault-unseal-key) until ./setup.sh reset; it is stopped."
        fi
    else
        if [ "$move" = vault ]; then
            # The profiles as they were (Vault may have run before).
            env_set COMPOSE_PROFILES "${restore_profiles#x}"
            restore_profiles=
        fi
        warn "Nothing switched: the backend keeps $(storage_name "$from") (see above)."
        start_services
        die "the secrets were not moved: see above, then run ./setup.sh $(storage_option "$move") again."
    fi
    start_services
}

cmd_setup() {
    [ -f .env.example ] || die ".env.example is missing: run this from the sindit checkout."
    check_no_overrides
    lock
    check_docker
    prepare_env
    check_frontend
    # Vault runs, with the backend still on the file vault, until the move;
    # any exit before it switches puts COMPOSE_PROFILES back.
    if [ "$move" = vault ]; then
        restore_profiles=x$(env_get COMPOSE_PROFILES)
        set_profile vault on
    fi
    start_services build
    move_secrets
    create_first_user
    print_urls
    print_commands
}

cmd_start() {
    need_env
    check_no_overrides
    lock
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
    check_no_overrides
    running=$(docker compose ps --quiet) || die "docker compose ps failed (see above)."
    if [ -z "$running" ]; then
        say "SINDIT is stopped: ./setup.sh start starts it."
        return
    fi
    docker compose ps
    if has_profile vault; then
        case $(vault_state) in
            unsealed) ;;
            sealed) warn "Vault is sealed: ./setup.sh start unseals it." ;;
            uninitialized) warn "Vault is not set up: ./setup.sh sets it up." ;;
            *) warn "Vault does not answer: see docker compose logs vault." ;;
        esac
    fi
    print_urls
}

cmd_reset() {
    need_env
    interactive || die "reset asks before it deletes data: run it in a terminal."
    lock
    # The folders are emptied as Docker resolves them: never through a link.
    for path in data_sindit GraphDB GraphDB/home GraphDB/home/data; do
        [ ! -L "$path" ] || die "$path is a symbolic link: reset empties folders of this checkout only. Nothing deleted."
    done
    say "This deletes all SINDIT data of this folder: GraphDB's repositories"
    say "(./GraphDB/home/data), workspaces, vaults and accounts (./data_sindit),"
    say "Vault with users' secrets and its key file ($VAULT_KEY_FILE), and"
    say "Keycloak's database with its users. .env (the secrets) is kept."
    ask "Type delete to go on: "
    [ "$REPLY" = delete ] || die "nothing deleted."
    # The key file goes only with the Vault it opens: this project's, checked
    # before anything is deleted.
    if [ -e "$VAULT_KEY_FILE" ] || [ -L "$VAULT_KEY_FILE" ]; then
        check_key_file
        if ! key_opens_vault; then
            die "$VAULT_KEY_FILE does not open this project's Vault (or Vault does not answer): it may open another project's (a renamed folder, COMPOSE_PROJECT_NAME). Nothing deleted. Move it away (or restore its Vault), then run ./setup.sh reset again."
        fi
    fi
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
    if [ -e "$VAULT_KEY_FILE" ] || [ -L "$VAULT_KEY_FILE" ]; then
        if volume=$(vault_volume) && [ -z "$volume" ]; then
            # Vault's volume is gone: its key and the backend's token open
            # nothing.
            rm -f -- "$VAULT_KEY_FILE"
            if env_has HASHICORP_TOKEN; then
                env_set HASHICORP_TOKEN ""
            fi
        else
            warn "Kept $VAULT_KEY_FILE: Docker did not confirm that Vault's volume is gone (docker volume ls). Delete the file once it is."
        fi
    fi
    say ""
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
storage_wanted=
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
        --vault | --file-vault)
            wanted=vault
            [ "$1" = --vault ] || wanted=files
            [ -z "$storage_wanted" ] || [ "$storage_wanted" = "$wanted" ] ||
                die "--vault and --file-vault exclude each other."
            storage_wanted=$wanted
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
[ "$command" = setup ] || [ -z "$option_given$storage_wanted" ] ||
    die "options are for the set-up only (./setup.sh [option...])."
case $command in
    setup) cmd_setup ;;
    start) cmd_start ;;
    stop) cmd_stop ;;
    status) cmd_status ;;
    reset) cmd_reset ;;
esac
