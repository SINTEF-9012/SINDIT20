# Install SINDIT

Every way to install SINDIT, as numbered steps from a clean machine to a signed-in user. Which one to choose: the table in the [README](../README.md#install-options). The [add-ons](#add-ons) at the end apply to any of them.

- [Run with Docker Compose](#run-with-docker-compose): [D1](#d1-everything-with-keycloak), [D2](#d2-everything-without-keycloak), [D3](#d3-everything-with-your-own-keycloak), [D4](#d4-backend-only), [D5](#d5-services-in-docker-code-from-source), [D6](#d6-frontend-only-in-docker)
- [Without Docker](#without-docker): [L1](#l1-everything-local-without-keycloak), [L2](#l2-everything-local-with-your-own-keycloak)
- [The Python package (PyPI)](#the-python-package-pypi)
- [Load demo data](#load-demo-data)
- [Add-ons](#add-ons): [secrets](#secrets-hashicorp-vault-or-the-file-vault), [dataspace](#dataspace-edc), [server](#running-on-a-server), [private networks](#services-on-private-networks), [updates](#updating-to-a-new-release), [backup and reset](#backup-and-reset)

## Run with Docker Compose
`docker-compose.yaml` builds and starts all of SINDIT from source: GraphDB, HashiCorp Vault (users' secrets, see [Secrets](#secrets-hashicorp-vault-or-the-file-vault)), Keycloak (with its PostgreSQL, the image in `keycloak/`), the backend and the frontend, built from the frontend checkout next to this one. It needs Docker with Docker Compose 2.20 or later (`docker compose version`; tested with 5.8.1) and git. On Windows, use WSL 2 (Docker Desktop with its WSL integration, or Docker in WSL) and run everything in the WSL shell, with both checkouts in the WSL file system.

### D1 Everything, with Keycloak

1. Clone both repositories side by side (the frontend's folder can be another one: `SINDIT_FRONTEND_DIR` in `.env`):
   ```bash
   git clone https://gitlab.sintef.no/sct/sd/sindit/sindit.git sindit
   git clone https://gitlab.sintef.no/sct/sd/sindit/sindit-frontend.git sindit-frontend
   cd sindit
   ```
2. Set up and start:
   ```bash
   ./setup.sh
   ```
   It checks Docker and the frontend checkout, creates `.env` (git-ignored, mode 0600) from `.env.example` with random secrets, builds the images, sets up HashiCorp Vault (its unseal key and root token go to `.vault-unseal-key`, git-ignored, mode 0600: back it up with `.env`, see [Backup and reset](#backup-and-reset)), starts the services and waits until they are healthy (the first time takes several minutes), then asks for the first SINDIT user (username, e-mail, first and last name, and the password twice, not shown) and creates it in Keycloak. The password is passed to Keycloak's admin tool in the container on its standard input: it is not written to a file, a command line or a log.
3. Open the URL it prints, `http://localhost:5173`, and sign in with that user: click *Sign in* at the top right to open the sign-in form. Keycloak's account page (*Manage Account*, to change the password) asks for the username and password again: it has a sign-in of its own.

Running `./setup.sh` again is safe: an existing `.env` is kept (only missing values are added, the secrets stay), Vault is set up once, and no second user is created once the realm has one (with `--accounts`, once the accounts file has one: the first account is asked for and added the same way). After `git pull`, it rebuilds the images. More users: Keycloak's admin console, as in step 4 below. `./setup.sh --help` lists its options; the commands for later:

| Command | What it does |
|---|---|
| `./setup.sh stop` | stops the services; the data stays |
| `./setup.sh start` | starts them again and unseals Vault (they also start with Docker after a reboot, unless stopped; the service `vault-unseal` unseals Vault then) |
| `./setup.sh status` | shows the services and the URLs, or says that SINDIT is stopped; says when Vault is sealed or does not answer |
| `./setup.sh reset` | deletes all data (asks first): GraphDB's repositories, `./data_sindit` (workspaces, vaults, accounts), Vault with users' secrets and its `.vault-unseal-key`, and Keycloak's database with its users; `.env` stays |

**Without the script**, the same by hand:

1. Clone both repositories, as above.
2. Create `.env` (git-ignored) from the example, for your user only (an existing `.env` is kept), and fill in the three empty secrets: `KC_DB_PASSWORD` and `KC_BOOTSTRAP_ADMIN_PASSWORD` (for example `openssl rand -base64 24`) and `KEYCLOAK_CLIENT_SECRET` (for example `openssl rand -hex 32`). Compose stops with an error naming any of them that is empty.
   ```bash
   [ -e .env ] || cp .env.example .env
   chmod 600 .env
   mkdir -p -m 700 data_sindit
   ```
3. Set up Vault, or use the file vault instead. For the file vault, set `USE_HASHICORP_VAULT=false` and remove `vault` from `COMPOSE_PROFILES` in `.env`, and go on with step 4. For Vault (every command that needs a key or token asks for it, not shown):
   1. Start Vault and check that it is new: `vault status` must say `Initialized false`. If it says `true`, Vault was initialised before (its key is in `.vault-unseal-key`): skip steps 2 and 3, and do steps 4 and 5 to finish what is missing (`secrets enable` says so when the mount exists already; skip `token create` and step 5 when `.env` has a `HASHICORP_TOKEN` already, or run `./setup.sh`, which checks all of it):
      ```bash
      docker compose up -d vault
      docker compose exec vault vault status
      ```
   2. Create the key file, for your user only; this fails if it exists, so an earlier key is never overwritten:
      ```bash
      (umask 077 && set -C && : > .vault-unseal-key)
      ```
   3. Initialise Vault with one key share, then, with an editor, write the `Unseal Key 1` it printed on the first line of `.vault-unseal-key` and the `Initial Root Token` on the second. It is the only copy: without the key, Vault's secrets are lost.
      ```bash
      docker compose exec vault vault operator init -key-shares=1 -key-threshold=1
      ```
   4. Unseal it, then open a shell in its container. There, read the root token into a variable of that shell only (nothing is stored), create SINDIT's KV mount, its policy and the backend's token (see [HashiCorp Vault token](configuration.md#hashicorp-vault-token)), and leave the shell:
      ```bash
      docker compose exec vault vault operator unseal
      docker compose exec vault sh
      ```
      ```sh
      stty -echo; read -r VAULT_TOKEN; stty echo; export VAULT_TOKEN   # paste the root token
      vault secrets enable -path=secret -version=2 kv
      vault policy write sindit - <<'EOF'
      path "secret/data/*"     { capabilities = ["create", "read", "update", "delete"] }
      path "secret/metadata/*" { capabilities = ["list", "read", "delete"] }
      EOF
      vault token create -policy=sindit -period=720h -orphan -field=token; echo
      exit
      ```
   5. With an editor, put the token `token create` printed into `.env` as `HASHICORP_TOKEN`.

   From now on the service `vault-unseal` unseals Vault with the key in `.vault-unseal-key` whenever it is sealed (after every start).
4. Build and start; `docker compose ps` shows each service `healthy` once it is ready (GraphDB, Vault and Keycloak first, then the backend once GraphDB and Keycloak answer it, then the frontend; the first build and start take several minutes):
   ```bash
   docker compose up -d --build
   docker compose ps
   ```
5. Add a SINDIT user in Keycloak: open the admin console at `http://localhost:8081/admin`, sign in with `KC_BOOTSTRAP_ADMIN_USERNAME` and `KC_BOOTSTRAP_ADMIN_PASSWORD`, switch to the realm `sindit`, then *Users* → *Add user* (username, e-mail, first and last name) → *Credentials* → *Set password* with *Temporary* off (see [`keycloak/README.md`](../keycloak/README.md#local-development)).
6. Open the frontend at `http://localhost:5173` and sign in with that user.

What runs where (host ports in `.env`; every port is published on `127.0.0.1` only):

| Service | URL on this machine | Data |
|---|---|---|
| Frontend | `http://localhost:5173` | none |
| Keycloak | `http://localhost:8081` (sign-in, account and admin console); management `127.0.0.1:9000` | volume `keycloak_postgres` (realm, users) |
| Backend API | `http://localhost:9017/docs` (for API use; the frontend reaches it on the Compose network) | `./data_sindit` (accounts, workspaces; the file vaults when Vault is not used) |
| Vault | `127.0.0.1:8200` (no UI; for a backend run on this machine, D5) | volume `vault_data` (users' secrets, encrypted), opened with `.vault-unseal-key` |
| GraphDB | `http://localhost:7200` (workbench, see [GraphDB port](configuration.md#graphdb-port)) | `./GraphDB/home/data` |

`docker compose down` and `up -d` keep the data. `docker compose down -v` also deletes Keycloak's volume (its users and realm) and Vault's (every user's secrets); GraphDB's and the backend's data stay in their folders until you delete them (they belong to root: `./setup.sh reset` empties them in a container, after asking; or use `sudo`). After `git pull`, `docker compose up -d --build` rebuilds the images; the frontend image is built from whatever `SINDIT_FRONTEND_DIR` has checked out.

### Other options in `.env`
`./setup.sh` sets up D2 to D5 with the option in the first column; by hand, `COMPOSE_PROFILES` in `.env` says which services run besides GraphDB. Each option keeps users' secrets in Vault (profile `vault`, `USE_HASHICORP_VAULT=true`); without both, in the file vault ([Secrets](#secrets-hashicorp-vault-or-the-file-vault)). The Keycloak secrets are required in every option (Compose checks them also when Keycloak does not run here; any generated value will do, and `setup.sh` generates them). Without an option, `setup.sh` keeps the choice of an existing `.env`; with one, it changes `.env` to that option (`--keycloak` back to the default) and stops the services the new option leaves out.

| Option | `.env` | Sign-in |
|---|---|---|
| Everything, with Keycloak (default; `./setup.sh`) | `COMPOSE_PROFILES=vault,keycloak,backend,frontend` | Keycloak in Docker |
| Everything, without Keycloak (`./setup.sh --accounts`) | `COMPOSE_PROFILES=vault,backend,frontend`, `USE_KEYCLOAK=false` | accounts in `./data_sindit/user.json`: `setup.sh` asks for the first one (username, password twice) and adds it; more as in [Add a user](operations.md#add-a-user) (restart the backend after adding one) |
| Everything, with your own Keycloak (`./setup.sh --keycloak-url <url>`) | `COMPOSE_PROFILES=vault,backend,frontend`; `KEYCLOAK_SERVER_URL` (the URL the backend container reaches it at; `http://host.docker.internal:<port>` for one published on this machine on an address other than `127.0.0.1`); `KC_HOSTNAME` (its public URL, for the account link; `setup.sh` sets the URL given unless one is set); `KEYCLOAK_CLIENT_SECRET` (its `sindit` client's secret: `setup.sh` asks for it, Enter keeps the one in `.env`) | that Keycloak, with the realm of `keycloak/import` or one set up as [`keycloak/README.md`](../keycloak/README.md#realm-import) says; add users there |
| Backend only (`./setup.sh --no-frontend`, with `--accounts` or `--keycloak-url` too) | `COMPOSE_PROFILES=vault,keycloak,backend`, or `vault,backend` with `USE_KEYCLOAK=false` | for API use, or a frontend run from source ([D4](#d4-backend-only) step 4) |
| Services only, development (`./setup.sh --services-only`, prints the commands of [D5](#d5-services-in-docker-code-from-source)) | `COMPOSE_PROFILES=vault,keycloak` | GraphDB and Keycloak in Docker; the backend and the frontend from the checkouts |

### D2 Everything, without Keycloak
Sign-in with the accounts file (in-memory authentication) instead of Keycloak.

1. Clone both repositories, as in [D1](#d1-everything-with-keycloak).
2. Set up and start:
   ```bash
   ./setup.sh --accounts
   ```
   As in D1, then it asks for the first account (username, and the password twice, not shown) and adds it to `./data_sindit/user.json` through the backend container (on its standard input, never a command line), and restarts the backend.
3. Open `http://localhost:5173` and sign in with that account.

More accounts: [Add a user](operations.md#add-a-user) (`./data_sindit/user.json` belongs to root: edit it with `sudo`), then `docker compose restart sindit`.

### D3 Everything, with your own Keycloak
An existing Keycloak server signs users in; no Keycloak container runs here.

1. In that Keycloak, create the realm `sindit` from `keycloak/import` (or set it up by hand), as [`keycloak/README.md`](../keycloak/README.md#realm-import) says, note the `sindit` client's secret, and add a user (realm `sindit` → *Users* → *Add user*, then *Credentials* → *Set password* with *Temporary* off).
2. Clone both repositories, as in [D1](#d1-everything-with-keycloak).
3. Set up and start, with the URL at which the backend container reaches that Keycloak (`http://host.docker.internal:<port>` for one published on this machine on an address other than `127.0.0.1`):
   ```bash
   ./setup.sh --keycloak-url https://auth.example.org
   ```
   It asks for the client secret (not shown; Enter keeps the one in `.env`) and sets `KC_HOSTNAME`, the Keycloak URL the browser opens for the account link, to the URL given unless `.env` has one (set it in `.env` when the browser reaches Keycloak at another URL). It creates no user.
4. Open `http://localhost:5173` and sign in with that Keycloak's user.

### D4 Backend only
GraphDB and the backend, without the frontend: for API use, or a frontend run from source (step 4). Only this checkout is needed.

1. Clone this repository: `git clone https://gitlab.sintef.no/sct/sd/sindit/sindit.git sindit && cd sindit`.
2. Set up and start, with Keycloak in Docker (it asks for the first user, as in D1), or with `--accounts` or `--keycloak-url <url>` as in D2 and D3:
   ```bash
   ./setup.sh --no-frontend
   ```
3. Sign in at the API: `POST http://localhost:9017/token` with the user's name and password returns a token (see [Authentication](api.md#authentication)); `http://localhost:9017/docs` lists the routes.
4. A frontend: the API is published on `127.0.0.1` only (port `SINDIT_API_PORT` of `.env`, default 9017), so programs on this machine reach it, but not a container (with Docker on Linux, also not through `host.docker.internal`): the frontend in Docker on its own ([D6](#d6-frontend-only-in-docker)) cannot use it. Run the frontend from source instead, as the [frontend's README](https://gitlab.sintef.no/sct/sd/sindit/sindit-frontend/-/blob/main/README.md#run-from-source) says in *Run from source*, its `.env` naming `PUBLIC_SINDIT_BACKEND_API=http://localhost:9017` (or that port) and the sign-in settings it gives for D5 (Keycloak in Docker), L1 (`--accounts`) or L2 (`--keycloak-url`). Or let `setup.sh` run the frontend in Docker, as in D1 to D3: with the frontend's checkout beside this one, `./setup.sh --keycloak`, `--accounts` or `--keycloak-url <url>` (the sign-in of this installation, without `--no-frontend`) adds it. A frontend on another machine reaches the API only through a reverse proxy on this one ([Running on a server](#running-on-a-server)).

### D5 Services in Docker, code from source
For development: GraphDB, Vault and Keycloak in Docker, the backend (uv) and the frontend (`npm run dev`) from the checkouts. Besides Docker, it needs [uv](https://docs.astral.sh/uv/) and Node.js (see the frontend's README).

1. Clone both repositories, as in [D1](#d1-everything-with-keycloak).
2. Start the services and create the first user:
   ```bash
   ./setup.sh --services-only
   ```
   It asks for the first Keycloak user, as in D1, and prints the commands of steps 3 and 4 with the settings of `.env`.
3. Run the backend from this checkout with the settings of `.env` (`USE_KEYCLOAK`, the client secret, `USE_HASHICORP_VAULT` and the backend's Vault token; read from the file, so the secrets stay out of your shell history). `dev_environment_backend.env` reaches GraphDB at `localhost:7200`, Vault at `http://127.0.0.1:8200` and Keycloak at `http://localhost:8081`; with other host ports in `.env`, set `GRAPHDB_PORT`, `HASHICORP_URL=http://localhost:<port>` and `KEYCLOAK_SERVER_URL=http://localhost:<port>` in the shell for this command (they take precedence over `.env`; not in `.env`, where `KEYCLOAK_SERVER_URL` is the backend container's).
   ```bash
   uv sync --locked
   uv run --env-file .env --no-sync python src/sindit/run_sindit.py
   ```
4. Run the frontend from its checkout, its `.env` naming `PUBLIC_SINDIT_BACKEND_API=http://localhost:9017`, `PUBLIC_USE_KEYCLOAK=true` and `PUBLIC_KEYCLOAK_ACCOUNT_URL=http://localhost:8081/realms/sindit/account` (see the frontend's README):
   ```bash
   cd ../sindit-frontend
   cp .env.example .env     # then set the three lines above
   npm install
   npm run dev
   ```
5. Open `http://localhost:5173` and sign in with that user.

### D6 Frontend only, in Docker
The frontend on its own, built from its checkout with its own Compose file, against a backend at a URL its container reaches: see the [frontend's README](https://gitlab.sintef.no/sct/sd/sindit/sindit-frontend/-/blob/main/README.md#run-frontend-in-docker), *Run frontend in docker*. Such a backend is a server's (its public URL), or an L1 or L2 backend on this machine at `http://host.docker.internal:9017`: it listens on every address (`FAST_API_HOST=0.0.0.0`, unless you start it with `127.0.0.1`), and the frontend's Compose file maps `host.docker.internal` to this machine; a firewall on this machine must let the container's traffic through. Not a D4 backend on this machine: it publishes its API on `127.0.0.1` only, which the container does not reach; run the frontend from source against it ([D4](#d4-backend-only) step 4).

## Without Docker

### L1 Everything local, without Keycloak
GraphDB from its distribution, the backend with uv, the frontend with npm, sign-in with an accounts file. It needs git, Java 11 or later (for GraphDB 10.2), `curl` and `unzip`, [uv](https://docs.astral.sh/uv/), and Node.js (the frontend's README says which version).

1. Clone both repositories side by side, as in [D1](#d1-everything-with-keycloak).
2. Install, preload and start GraphDB, from the `GraphDB` folder (the install downloads GraphDB 10.2.2 into `GraphDB/dist`; the preload creates the repository `SINDIT` in `GraphDB/home` with the data model of `GraphDB/graph_model`, and erases a repository there: run it once only, see [Updating the data model](#updating-the-data-model)):
   ```bash
   cd GraphDB
   bash graphdb_install.sh
   bash graphdb_preload.sh
   bash graphdb_start.sh
   ```
   GraphDB keeps running in this terminal; its workbench is at `http://localhost:7200`. It runs with security off and listens on all interfaces (ports 7200 and 7300): on a machine that others can reach, block both from outside (see [GraphDB port](configuration.md#graphdb-port)).
3. In another terminal, in the `sindit` folder, create your account in `src/sindit/environment_and_configuration/user.json` as [Local account](operations.md#local-account) says.
4. Install the backend's dependencies and start it (see [Development](../README.md#development) for `uv.lock`):
   ```bash
   uv sync --locked
   uv run --no-sync python src/sindit/run_sindit.py
   ```
   It reads its settings from `src/sindit/environment_and_configuration/dev_environment_backend.env` (in-memory authentication, GraphDB at `localhost:7200`); a variable set in the shell takes precedence. The backend finds its own files (SPARQL query templates, `config.cfg`, the development `.env` file) in the package folder, so it can be started from any working directory. Relative paths you configure (`USER_PATH`, `WORKSPACE_PATH`, `FSVAULT_PATH`) are taken from `src/sindit`, wherever it is started. The API listens on port 9017 of all interfaces (`FAST_API_HOST=0.0.0.0`): on a machine that others can reach, start it with `FAST_API_HOST=127.0.0.1` in the shell. `http://localhost:9017/docs` lists the routes.
5. In a third terminal, run the frontend from its checkout, its `.env` naming `PUBLIC_SINDIT_BACKEND_API=http://localhost:9017` and `PUBLIC_USE_KEYCLOAK=false`:
   ```bash
   cd ../sindit-frontend
   cp .env.example .env     # then set the two lines above
   npm install
   npm run dev
   ```
6. Open `http://localhost:5173` and sign in with your account.

Stop each with Ctrl+C; the data stays in `GraphDB/home` and in `src/sindit/environment_and_configuration` (`workspace.json`, the vault files). Start again with `bash graphdb_start.sh`, the backend's and the frontend's last command.

#### Updating the data model
`graphdb_reload.sh` (in `GraphDB`, with GraphDB running) uploads every `graph_model/*.ttl` file into the repository without erasing it, and exits with status 1 if any upload got no 2xx answer (an error, a redirect) or GraphDB could not be reached; the failed files are named on stderr.

### L2 Everything local, with your own Keycloak
As L1, with sign-in through a Keycloak server.

1. Clone both repositories and start GraphDB, as in L1 steps 1 and 2.
2. A Keycloak with the realm `sindit` and a user: an existing one, set up as in [D3](#d3-everything-with-your-own-keycloak) step 1, or one of your own in Docker, as [`keycloak/README.md`](../keycloak/README.md#local-development) says (Keycloak alone, at `http://localhost:8081`; add the user in its admin console; its `.env.example` publishes Keycloak on all interfaces, `KC_HTTP_BIND=0.0.0.0`: set `127.0.0.1` for a Keycloak only this machine uses). (Keycloak and GraphDB both in Docker, the code from the checkouts: that is [D5](#d5-services-in-docker-code-from-source).)
3. Start the backend as in L1 step 4, with Keycloak's settings in the shell: `USE_KEYCLOAK=True`, `KEYCLOAK_SERVER_URL` (its URL, default `http://localhost:8081`) and the `sindit` client's secret, read without showing it so that it stays out of your shell history (see [Keycloak with Docker Compose](configuration.md#keycloak-with-docker-compose)):
   ```bash
   uv sync --locked
   printf 'Client secret: '; stty -echo; read -r KEYCLOAK_CLIENT_SECRET; stty echo; echo
   export KEYCLOAK_CLIENT_SECRET
   USE_KEYCLOAK=True KEYCLOAK_SERVER_URL=http://localhost:8081 \
       uv run --no-sync python src/sindit/run_sindit.py
   ```
4. Run the frontend as in L1 step 5, its `.env` naming `PUBLIC_SINDIT_BACKEND_API=http://localhost:9017`, `PUBLIC_USE_KEYCLOAK=true` and `PUBLIC_KEYCLOAK_ACCOUNT_URL=<Keycloak URL>/realms/sindit/account`.
5. Open `http://localhost:5173` and sign in with that Keycloak's user.

## The Python package (PyPI)
The backend from PyPI, without a checkout: the package `sindit` (2.4.1 or later) installs the command `sindit`, which starts the backend with its settings from environment variables and its files in a data folder you name. GraphDB runs from its distribution or in Docker, the frontend from its checkout; sign-in with an accounts file, or your own Keycloak as in [L2](#l2-everything-local-with-your-own-keycloak). It needs Python 3.11 or 3.12 and git, and for GraphDB Docker or Java 11 or later. The releases before 2.4.1 (up to 2.0.17, January 2026) are older than the security fixes of the 2026-12 review: don't install them.

1. GraphDB with the repository `SINDIT` and SINDIT's data model, from this repository's `GraphDB` folder: from its distribution as in [L1](#l1-everything-local-without-keycloak) step 2 (clone this repository only), or in Docker, built from that folder (the image holds the data model; the volume `sindit-graphdb-data` keeps the data; the port is on `127.0.0.1` only):
   ```bash
   git clone https://gitlab.sintef.no/sct/sd/sindit/sindit.git sindit
   docker build -t sindit-graphdb sindit/GraphDB
   docker run -d --name sindit-graphdb --restart unless-stopped \
       -p 127.0.0.1:7200:7200 -v sindit-graphdb-data:/opt/graphdb/dist/data sindit-graphdb
   ```
   It is ready, after a minute or so, when `curl -fsS http://localhost:7200/repositories/SINDIT/health` answers.
2. Install the package in a virtual environment of its own:
   ```bash
   python3 -m venv ~/sindit-venv
   ~/sindit-venv/bin/pip install 'sindit>=2.4.1'
   ```
3. Create the data folder, here `~/sindit-data`, and your account in it. The backend keeps its files there: the accounts (`user.json`), the workspaces (`workspace.json`, with the refresh tokens beside it) and the file vault (`vault.properties` with the token signing key unless you set `SECRET_KEY`, and a file per user beside it with that user's secrets). The folder must be yours and writable by you alone (`sindit` refuses one that another user owns or can write to); keep it private and back it up. The commands (bash) ask for the username and the password (not shown), and pass them on standard input, never on a command line:
   ```bash
   mkdir -p -m 700 ~/sindit-data
   IFS= read -rp 'Username: ' SINDIT_USER && IFS= read -rsp 'Password: ' SINDIT_PASSWORD && echo &&
   printf '%s\n%s\n' "$SINDIT_USER" "$SINDIT_PASSWORD" | USER_PATH="$HOME/sindit-data/user.json" \
       ~/sindit-venv/bin/python -m sindit.authentication.first_account add
   unset SINDIT_PASSWORD
   ```
   It adds the first account only (to a file without accounts); more: [Add a user](operations.md#add-a-user), with `~/sindit-venv/bin/python -m sindit.authentication.password_hash` for the hash. With Keycloak, skip this step.
4. Start the backend:
   ```bash
   ~/sindit-venv/bin/sindit --data-dir ~/sindit-data
   ```
   It waits for GraphDB, then serves the API at `http://localhost:9017` (`/docs` lists the routes) until you stop it with Ctrl+C. `SINDIT_DATA_DIR` names the data folder instead of `--data-dir`. Settings come from environment variables only (not from the development `.env` file of a checkout); without one, the backend uses:

   | Variable | Default |
   |---|---|
   | `FAST_API_HOST`, `FAST_API_PORT` | `127.0.0.1` (this machine only; `0.0.0.0` for all interfaces, see step 5), `9017` |
   | `GRAPHDB_HOST`, `GRAPHDB_PORT`, `GRPAPHDB_REPOSITORY` (spelt so) | `localhost`, `7200`, `SINDIT` |
   | `GRAPHDB_USERNAME`, `GRAPHDB_PASSWORD` | empty (GraphDB with security off, as in step 1) |
   | `USER_PATH`, `WORKSPACE_PATH`, `FSVAULT_PATH` | `user.json`, `workspace.json` and `vault.properties` in the data folder; relative paths are taken from it |
   | `USE_KEYCLOAK`, `USE_HASHICORP_VAULT` | off: the accounts file and the file vault |
   | `KEYCLOAK_REALM`, `KEYCLOAK_CLIENT_ID` | `sindit`, `sindit` (with `USE_KEYCLOAK` only) |
   | `LOG_LEVEL` | `INFO` |

   With Keycloak (a realm and a user as in [L2](#l2-everything-local-with-your-own-keycloak) step 2), set `USE_KEYCLOAK=True`, `KEYCLOAK_SERVER_URL` (its URL) and the `sindit` client's secret, read without showing it so that it stays out of your shell history (`KEYCLOAK_REALM` and `KEYCLOAK_CLIENT_ID` if yours are not `sindit`):
   ```bash
   IFS= read -rsp 'Client secret: ' KEYCLOAK_CLIENT_SECRET && echo && export KEYCLOAK_CLIENT_SECRET &&
   USE_KEYCLOAK=True KEYCLOAK_SERVER_URL=http://localhost:8081 \
       ~/sindit-venv/bin/sindit --data-dir ~/sindit-data
   ```
   HashiCorp Vault: [Secrets](#secrets-hashicorp-vault-or-the-file-vault); the other settings: [Configuration](configuration.md).
5. A frontend: run it from its checkout as in [L1](#l1-everything-local-without-keycloak) step 5 (`PUBLIC_SINDIT_BACKEND_API=http://localhost:9017`, and `PUBLIC_USE_KEYCLOAK=false` with the accounts file; with Keycloak, the settings of [L2](#l2-everything-local-with-your-own-keycloak) step 4), open `http://localhost:5173` and sign in. The frontend in Docker ([D6](#d6-frontend-only-in-docker)) reaches the backend only if it listens on every address: start it with `FAST_API_HOST=0.0.0.0`.

To update, `~/sindit-venv/bin/pip install --upgrade 'sindit>=2.4.1'`, read the [changelog](../CHANGELOG.md)'s upgrading notes, and start it again; the data folder and GraphDB's data are kept. Maintainers publish the package from a clean checkout of a release tag (`uv build`, then `uv publish`); `src/tests/test_package_contents.py` checks what it holds.

## Load demo data
`examples/seed_nordic_test_lab.py` loads a small demo (the "Nordic Test Lab": a service, a climate chamber with live MQTT values and an S3 datasheet, a test report, and links between them) into a workspace through the API. It needs only Python 3 and a running SINDIT; it asks for the password:
```bash
python3 examples/seed_nordic_test_lab.py --api http://localhost:9017 \
    --username <user> --workspace NordicTestLab
```
It switches the user's current workspace to that workspace (`NordicTestLab` unless `--workspace` names another); to work in another one afterwards, switch to it in the frontend. With an MQTT broker, add `--mqtt-host <broker>` (the broker as the backend reaches it; allow it in [`OUTBOUND_ALLOWED_NETWORKS`](configuration.md#outbound-destinations) if it is on a private network): the seed then also stores an MQTT connection and the chamber's two live properties, and waits up to 60 s for the connection (a broker it cannot reach is stored as not connected). Without `--mqtt-host` it leaves those out and says so; those an earlier run stored stay as they are (`--reset` deletes them). Running it again replaces the demo nodes; `--reset` deletes them. `--help` lists its other options (an S3 connection for the datasheet).

## Add-ons
For any of the options above.

### Secrets: HashiCorp Vault or the file vault
The secrets of connections, dataspaces and AI deployments (passwords, tokens, API keys) are stored per user in a vault, through the API's `/vault` routes (see [Secret paths](api.md#secret-paths-of-connections-dataspaces-and-ai-deployments)), and so is the token signing key of in-memory authentication. Two stores:

- **HashiCorp Vault**, the default of a new Docker installation (D1 to D5): the service `vault` (profile `vault`, `USE_HASHICORP_VAULT=true` in `.env`), the official image `hashicorp/vault`, pinned. HashiCorp Vault is under the [Business Source License 1.1](https://github.com/hashicorp/vault/blob/main/LICENSE), not an open-source license: check its terms before you deploy SINDIT for others. Vault keeps the secrets encrypted in the volume `vault_data` and listens on the Compose network (its port is published on `127.0.0.1` only, for D5's backend), without TLS.
  - **Set up by `setup.sh`** (by hand: [D1](#d1-everything-with-keycloak), *Without the script*): it initialises Vault with one unseal key, writes the key and the root token to `.vault-unseal-key` next to `.env` (git-ignored, kept out of the image, mode 0600; never in `.env`, a command line or a log), creates the KV version 2 mount `secret`, the policy `sindit` and the backend's own token: an orphan periodic token of that policy (period 30 days), in `.env` as `HASHICORP_TOKEN`. The root token is not revoked: whoever has the unseal key can make a new root token anyway, so the file holds nothing more than the key alone gives, and `setup.sh` needs it for the next steps. Keep `.vault-unseal-key` as you keep `.env`, and back it up: without it, the secrets cannot be read again.
  - **Unsealing:** Vault starts sealed. `./setup.sh start` (and `./setup.sh`) unseals it, and the service `vault-unseal` unseals it whenever it finds it sealed (every 5 s; after a reboot too), with the first line of `.vault-unseal-key`, which Compose mounts into that service only. Compose starts the backend once Vault is unsealed, and the backend waits for an unsealed Vault when it starts (up to 5 minutes; after a reboot, Docker starts every service at once). The service also undoes a seal made on purpose: to seal Vault in an emergency, stop it first (`docker compose stop vault-unseal`), then seal it ([HashiCorp Vault in Docker](operations.md#hashicorp-vault-in-docker)).
  - **The backend's token** is renewed by the backend while it runs (see [HashiCorp Vault token](configuration.md#hashicorp-vault-token)); stopped for more than its period, it expires, and `./setup.sh start` makes a new one (`docker compose up` alone does not: the backend then reads no secret).
  - **Not included:** TLS, high availability and auto-unseal. On a server where Vault should be reached from elsewhere: give its listener a certificate (`tls_cert_file`, `tls_key_file` in `VAULT_LOCAL_CONFIG`, `"tls_disable": false`), set `HASHICORP_URL` to its `https://` URL (the backend container must trust the certificate's authority), and keep its port on a network only the backend reaches; auto-unseal through a cloud KMS replaces the key file.
- **The file vault**, a `.properties` file per user (`FSVAULT_PATH`, in `./data_sindit` with Docker Compose, see [Vault and workspace files](operations.md#vault-and-workspace-files)): the default without Docker (L1, L2), and the store of Docker installations set up before Vault was the default. An existing `.env` keeps its store: without `USE_HASHICORP_VAULT`, Compose uses the file vault, and so does `setup.sh` (also for a new `.env` in a folder whose `./data_sindit` has a file vault). A new Docker installation gets it with `./setup.sh --file-vault`.
- **Moving between them** (Docker, D1 to D4): `./setup.sh --vault` moves the secrets of the file vault into HashiCorp Vault (setting Vault up first, if needed), `./setup.sh --file-vault` moves them back. Each stops the backend, copies every secret (users' and the global vault's, with the token signing key `SECRET_KEY`, so sign-ins and tokens stay valid) in a one-off backend container (`common/vault/migrate.py`, the backend's Vault token on its standard input), reads each one back, and only then switches `USE_HASHICORP_VAULT` (and the `vault` profile) and starts the backend again; on any failure nothing is switched and the backend keeps its store. The target ends up with exactly the source's secrets: a secret deleted since an earlier move is deleted there too (in Vault, with every version). The source is not changed: after `--vault`, the file vault's files (`./data_sindit/vault.properties`, `vault_<username>.properties`) stay as a copy until you delete them (`sudo rm data_sindit/vault*.properties`, once the backend works with Vault: they hold the secrets in plain text); after `--file-vault`, Vault keeps its copy, stopped. A file-vault key that Vault cannot hold (a path from before the path rules, such as one with `..`; a global key with `/`) stops the move with a count: rename or delete it first. The source is the store the running backend uses (asked from its container); a move is refused without `.env` (restore it first: which store was in use is unknown), and `--file-vault` without `.vault-unseal-key`. `--services-only` (D5) has no backend in Docker: its backend from the checkout keeps its own file vault in `src/sindit/environment_and_configuration`, which `setup.sh` does not move (a new D5 installation can still choose its store with either option).

Without Docker, HashiCorp Vault is used when the backend starts with `USE_HASHICORP_VAULT=True`, `HASHICORP_URL` and `HASHICORP_TOKEN` set in the shell (L1, L2); how users' paths map to it and what its token needs: [Secret paths](api.md#secret-paths-of-connections-dataspaces-and-ai-deployments) and [HashiCorp Vault token](configuration.md#hashicorp-vault-token).

### Dataspace (EDC)
An EDC connector (run elsewhere; SINDIT does not include one) calls the backend's API (`GET /dataspace/node`) at the URL a dataspace names as its *SINDIT API Base URL*. In Compose, the frontend reaches the backend at `http://sindit:9017`, which no EDC outside the Compose network reaches, and the API's host port is on `127.0.0.1` only. For a dataspace, put an HTTPS reverse proxy in front of the API (as for the frontend in [Running on a server](#running-on-a-server); set `TRUSTED_PROXIES`, see [Browser origins and reverse proxies](configuration.md#browser-origins-and-reverse-proxies)) and set its public URL in `.env` as `SINDIT_API_PUBLIC_URL` (for example `SINDIT_API_PUBLIC_URL=https://sindit-api.example.org`), then `docker compose up -d` (or `./setup.sh`). The frontend then offers it as the dataspace form's default *SINDIT API Base URL* and links it on its About page (frontend 0.4.2 or later); empty or unset, the form offers `http://sindit:9017` as before. `setup.sh` does not ask for it. The EDC's management endpoint must be a destination the backend may reach ([Services on private networks](#services-on-private-networks)). How offers are published and withdrawn: [Dataspace offers (EDC)](api.md#dataspace-offers-edc).

### Running on a server
The frontend keeps a sign-in in cookies that browsers accept only over HTTPS or from `localhost`, so open it at `http://localhost:<port>` on this machine. On a server, keep `SINDIT_FRONTEND_BIND` and `KC_HTTP_BIND` at `127.0.0.1` and put an HTTPS reverse proxy on the server in front of the frontend and Keycloak (with `KC_HOSTNAME` set to Keycloak's public HTTPS URL and `KC_PROXY_TRUSTED_ADDRESSES` to the proxy's address as the Keycloak container sees it; see [`keycloak/README.md`](../keycloak/README.md#production-deployment), *Production deployment* and *Reverse proxy*). Keycloak builds its URLs and the tokens' issuer from `KC_HOSTNAME` (default `http://localhost:<KC_HTTP_HOST_PORT>`) whichever address a request came to, so the backend's calls on the Compose network (`http://keycloak:8080`) accept the tokens the browser's Keycloak URL stands for. `keycloak/docker-compose.keycloak.yaml` remains for a Keycloak of its own.

Also on a server: keep GraphDB's port on the loopback and the host's firewall in front of the container networks ([GraphDB port](configuration.md#graphdb-port)); set `TRUSTED_PROXIES` to a proxy in front of the API, and `CORS_ALLOWED_ORIGINS` only for a web app that calls the API from the browser ([Browser origins and reverse proxies](configuration.md#browser-origins-and-reverse-proxies)).

### Services on private networks
Connections (MQTT, InfluxDB, PostgreSQL, S3), AI deployments and dataspaces reach only public addresses unless `OUTBOUND_ALLOWED_NETWORKS` lists the hosts or networks they may reach besides (in `.env` for Docker Compose, in the shell for a run outside Docker): see [Outbound destinations](configuration.md#outbound-destinations).

### Updating to a new release
With Docker: `git pull` in both checkouts, then `./setup.sh` (it rebuilds the images; or `docker compose up -d --build`). Without Docker: `git pull`, `uv sync --locked`, restart the backend; `npm install` and restart the frontend. Read [CHANGELOG.md](../CHANGELOG.md) first: entries marked *Upgrading* or *Deploying* say what to do before or after.

**Upgrading from the earlier `docker-compose.yaml`** (GraphDB and backend only): keep your `.env` (client secret, `CORS_ALLOWED_ORIGINS`, `TRUSTED_PROXIES`, `OUTBOUND_ALLOWED_NETWORKS`) and add the settings of `.env.example` it lacks, at least `COMPOSE_PROFILES` and the three secrets of [D1](#d1-everything-with-keycloak)'s step 2 by hand (Compose now requires them); without a `.env`, create one as in that step. The data folders are the same. The backend's API is now published on `127.0.0.1` only (it was on all interfaces), and `USE_KEYCLOAK` and `KEYCLOAK_SERVER_URL` come from `.env` (default: Keycloak in Docker; `docker_environment_backend.env` no longer sets them): to keep the accounts file, set `COMPOSE_PROFILES=backend,frontend` (or `backend`) and `USE_KEYCLOAK=false`; to keep a Keycloak started with `keycloak/docker-compose.keycloak.yaml`, set it up as [D3](#d3-everything-with-your-own-keycloak) (`KEYCLOAK_SERVER_URL=http://host.docker.internal:8081`).

### Backup and reset
What holds data:

| Data | Docker Compose | Without Docker (and D5's backend) |
|---|---|---|
| The knowledge graph (GraphDB's repository) | `./GraphDB/home/data` | `GraphDB/home` |
| Accounts, workspaces, the file vaults, refresh tokens | `./data_sindit` | `src/sindit/environment_and_configuration` (`user.json`, `workspace.json`, `vault*.properties`, `refresh_tokens.json`) |
| Keycloak's realm and users | volume `keycloak_postgres` (named after the Compose project, e.g. `sindit_keycloak_postgres`) | your Keycloak |
| Users' secrets in HashiCorp Vault, and its unseal key and root token | volume `vault_data` (e.g. `sindit_vault_data`) and `.vault-unseal-key` | your Vault |
| Settings and secrets | `.env` | your shell |

Back up while everything is stopped: `./setup.sh stop`, and for D5 and the runs without Docker also the backend (Ctrl+C). The backups hold secrets and password hashes: each goes into a new folder only you can open, outside the checkout, and nothing is archived if that folder cannot be created. From the `sindit` folder, the block of your option (the Docker folders belong to root: `sudo`).

D1 to D4:
```bash
backup=../sindit-backup-$(date +%Y%m%d-%H%M%S)
mkdir -m 700 "$backup" &&
sudo tar -czf "$backup/sindit.tar.gz" .env data_sindit GraphDB/home/data &&
docker run --rm --volumes-from "$(docker compose ps -a -q keycloak)" -v "$(cd "$backup" && pwd)":/backup \
    alpine tar -czf /backup/keycloak.tar.gz -C /var/lib/postgresql/data .
```

D5 (the backend's files are in the checkout):
```bash
backup=../sindit-backup-$(date +%Y%m%d-%H%M%S)
mkdir -m 700 "$backup" &&
sudo tar -czf "$backup/sindit.tar.gz" .env GraphDB/home/data src/sindit/environment_and_configuration &&
docker run --rm --volumes-from "$(docker compose ps -a -q keycloak)" -v "$(cd "$backup" && pwd)":/backup \
    alpine tar -czf /backup/keycloak.tar.gz -C /var/lib/postgresql/data .
```

L1, L2:
```bash
backup=../sindit-backup-$(date +%Y%m%d-%H%M%S)
mkdir -m 700 "$backup" &&
tar -czf "$backup/sindit.tar.gz" GraphDB/home src/sindit/environment_and_configuration
```
The last command of the Docker blocks archives Keycloak's database volume through its stopped container; it fails when this project has no Keycloak container (D2, D3). With HashiCorp Vault (D1 to D5, unless set up with the file vault), also back up its volume and `.vault-unseal-key`, into the same folder; restoring them: [HashiCorp Vault in Docker](operations.md#hashicorp-vault-in-docker):
```bash
cp .vault-unseal-key "$backup/" &&
docker run --rm --volumes-from "$(docker compose ps -a -q vault)" -v "$(cd "$backup" && pwd)":/backup \
    alpine tar -czf /backup/vault.tar.gz -C /vault/file .
```
 `./setup.sh reset` deletes all data of a Docker installation after asking (`.env` stays); see [D1](#d1-everything-with-keycloak). The vault and workspace files must be restored together, and kept private: see [Vault and workspace files](operations.md#vault-and-workspace-files).
