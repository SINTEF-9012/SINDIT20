<div align="center">
    <img src="https://img.shields.io/badge/code%20style-black-black" alt="Code Style Black">
    <img src="https://img.shields.io/badge/python-3.11-blue" alt="Python Version">
    <a href="https://pypi.org/project/sindit/">
        <img src="https://img.shields.io/pypi/v/sindit.svg" alt="PyPI version">
    </a>
</div>

<div align="center">
    <img src="https://raw.githubusercontent.com/SINTEF-9012/SINDIT20/refs/heads/main/src/sindit/docs/img/sindit_logo.png" alt="SINDIT Logo" width="350">
</div>

## Run backend using Docker Compose
To start the backend run (add the --build flag to build images before starting containers (build from scratch)):
```bash
docker-compose up
docker-compose up --build
```

This will build the GraphDB docker image and the FastAPI docker image.

The FastAPI documentation will be exposed at: `http://0.0.0.0:9017`

### GraphDB port
GraphDB runs with security off, so anyone who can reach its port can read and delete every user's data. The backend reaches it over the internal Compose network (`graphdb:7200`). For local development (the workbench, or a backend run outside Docker), Compose also publishes it on the Docker host's loopback interface only: `http://localhost:7200` on that machine. Do not change the binding to all interfaces. To open the workbench of a GraphDB on a server, use an SSH tunnel (`ssh -L 7200:localhost:7200 <server>`, then `http://localhost:7200`). Docker Engine before 28.0.0 does not stop other machines on the same local network from reaching containers directly (also ports published on `127.0.0.1`): on a server, use Docker 28.0.0 or later, or a host firewall that drops traffic to the container networks from outside.

### Browser origins and reverse proxies
Two comma-separated variables say who may call the API from a browser and whose forwarded headers it uses. Compose passes both from the shell or the `.env` file next to `docker-compose.yaml`; a run outside Docker reads them from the shell or `dev_environment_backend.env`. Both are empty by default.

- `CORS_ALLOWED_ORIGINS`: the web origins (`https://host[:port]` or `http://...`, no path) whose pages may call the API with CORS, for example `https://sindit.example.org`. Other origins get no `Access-Control-Allow-Origin` header (and a preflight from them answers 400), so a browser does not let their pages read the answers. The bundled frontend needs none: the browser calls the frontend's own `/api/proxy` route, and the frontend's server calls the API. Set it only for a web app that calls the API from the browser.
- `TRUSTED_PROXIES`: the IP addresses or networks (CIDR) of reverse proxies in front of the backend. Only on connections from them does the backend take the client address (`X-Forwarded-For`, used in the access log) and the scheme (`X-Forwarded-Proto`, used in redirects, so a redirect behind an HTTPS proxy keeps `https`). From any other peer the headers are ignored. Name the proxy's address as the backend sees it, and only an address that nothing but the proxy connects from: every peer at a listed address or in a listed network can claim any client address. In Docker, that is the address of a proxy container on the backend's Compose network. A proxy on the host that reaches the published port connects from the network's gateway, and so can direct clients of that port (Docker's port forwarding can make them come from the gateway too): trust the gateway only once the backend's port is reachable through the proxy alone (published on `127.0.0.1`, or not at all).

A wildcard (`*`), a host name in `TRUSTED_PROXIES` or another entry that is not an origin or address stops the start with an error naming the variable and the entry's position. uvicorn's own `FORWARDED_ALLOW_IPS` has no effect on `run_sindit.py`.

### Accounts (in-memory authentication)
The image contains no accounts and no development files: the Docker entrypoint copies nothing into `./data_sindit`, and the image does not include `user.json`, the `*.env` files or local vault and workspace files from `src/sindit/environment_and_configuration` (`.dockerignore`). On a new installation the backend creates an empty `./data_sindit/user.json` (mode 0600) on first start, and nobody can log in until you add the first account there (see [Add a user](#add-a-user)) and restart the backend.

- When it starts, the backend removes group and other permissions from an existing account file (this also applies to your [local account file](#local-account) outside Docker). If it may not change the file (for example a read-only mount or another owner), it logs a warning and goes on: restrict the file on the host yourself (`chmod 600`).
- The repository holds no accounts: for a run outside Docker each developer creates their own (see [Local account](#local-account)).
- An account whose `hashed_password` is missing or not a complete bcrypt hash (such as the placeholder of `user.example.json`) cannot log in; when the backend starts it logs a warning with the account's position in the file (not its username).
- **Upgrading a deployment:** a `./data_sindit/user.json` created by an earlier image holds the development accounts the repository used to contain; their passwords are known from the repository's history. Delete them from the file, or give them new passwords, and restart the backend.

### Keycloak with Docker Compose
With `USE_KEYCLOAK=True` in `docker_environment_backend.env`:

- **Client secret:** Compose passes `KEYCLOAK_CLIENT_SECRET` from the shell, or from a `.env` file next to `docker-compose.yaml` (git-ignored, and kept out of the image's build context), for example `KEYCLOAK_CLIENT_SECRET=<the sindit client's secret from Keycloak>`: the value of `KEYCLOAK_CLIENT_SECRET` in `keycloak/.env`, which Keycloak imported into the realm on its first start (see `keycloak/README.md`, *Realm import*). Neither `docker_environment_backend.env` nor `dev_environment_backend.env` holds a client secret. For a local run outside Docker, export it in the shell that starts the backend (`export KEYCLOAK_CLIENT_SECRET=...`); an exported value takes precedence over `dev_environment_backend.env`. Do not write it into that file: it is tracked and part of the package build.
- **Server URL:** `KEYCLOAK_SERVER_URL` is the URL the backend container uses to reach Keycloak (`localhost` would be the backend container itself). The default, `http://host.docker.internal:8081`, reaches a Keycloak started with `keycloak/docker-compose.keycloak.yaml` on the same host with its default port and `KC_HTTP_BIND=0.0.0.0`. If Keycloak is bound to `127.0.0.1` or runs elsewhere, set its public URL instead.

### Vault and workspace files
With the file vault (`USE_HASHICORP_VAULT` off), secrets are stored in `FSVAULT_PATH` (global) and `<name>_<username><suffix>` next to it (per user); each user's workspaces are stored in `WORKSPACE_PATH`, and the hashes of in-memory authentication's refresh tokens in `refresh_tokens.json` beside it. With Docker Compose these are in `./data_sindit` (`vault.properties`, `vault_<username>.properties`, `workspace.json`, `refresh_tokens.json`).

- The backend writes them atomically: the new content goes to a temporary file `.sindit-<random>.tmp` in the same folder, which is flushed to disk and renamed over the file, so a crash or a full disk leaves the old or the new content, never a torn file. The folder must be writable by the backend. If a file is a symbolic link, the file it points to is replaced and the link is kept. If the rename cannot be flushed to disk (any error other than a file system that cannot sync a folder), the request fails although the new content is already in the file and in use.
- **One backend process per set of files.** Each process keeps the files in memory and writes its whole copy, so two processes or replicas sharing them overwrite each other's changes (the files stay intact, but changes are lost). The backend runs one worker.
- **Mount the folder, not single files.** A file mounted on its own into a container cannot be renamed over: every change to it fails, and the file stays unchanged.
- New files are created readable and writable by their owner only (mode 0600). A file that is readable or writable by others is restricted to its owner when the backend reads it (the global vault and the workspace file at startup, a user's vault when it is first used) and on every write. A file keeps its owner and group when it is replaced. As before, a file the backend may not write is not changed; nor is one whose owner or group the backend cannot keep (another user's file, or a group the backend's user is not in, unless it runs as root): the change fails. Make the backend's user the owner of the files and a member of their group.
- **Windows:** modes, owner and group are set on Linux and other POSIX systems only. On Windows the files are written atomically, but each new file takes the access rules (ACL) of its folder, so a tighter ACL set on a single file is lost on its next write. Before the backend first writes there, give the folder an ACL that only the backend's account (and administrators) can read.
- A file that cannot be read or parsed is reported instead of being treated as empty, which used to drop every user's workspaces on the next save: the global vault and the workspace file stop the backend at startup with an error naming the file ("The workspace registry … cannot be used", "The vault file … cannot be read"); a user's broken vault file makes that user's `/vault` requests fail with 500 "Vault storage error" (the log has the details). The file is left unchanged: repair it or restore it from a backup, then restart. An empty `workspace.json`, or a workspace without a `name` or `uri`, counts as broken; a missing file is created (`{}` for the workspace file).
- **Folder permissions.** With Docker Compose, Docker creates `./data_sindit` on the host (owned by root, mode 0755) before the backend starts, so SINDIT cannot set its mode. On a new installation, create it first with `mkdir -m 700 data_sindit`. The Docker entrypoint creates `/app/data` with mode 0700 only when nothing is mounted there.
- **Upgrading a deployment:** existing files keep their permissions until the backend reads or writes them. Restrict the folder and all its files once: `chmod 700 data_sindit && chmod 600 data_sindit/*.properties data_sindit/*.json`, as the user who owns them (with Docker this is usually root: use `sudo`). After the backend was killed while writing, a left-over `.sindit-*.tmp` file in that folder can hold secrets (mode 0600); delete it.

## Run backend locally
Desription of how to start the backend locally outside docker.
The backend consists of a GraphDB database and a FastAPI server.

### GraphDB
To start GraphDB, run these scripts from the GraphDB folder:
```bash
bash graphdb_install.sh
bash graphdb_preload.sh
bash graphdb_start.sh
```

To test your graphbd connection run from your base folder (/sindit):
```bash
python run_test.py
```

Go to localhost:7200 to configure graphdb

Each GraphDB query and update waits at most `GRAPHDB_TIMEOUT` seconds (default 60) to connect, and at most that long for each part of the answer (a pause, not the whole call: an answer that keeps arriving can take longer); past it, the call fails with a timeout error and is not retried.
A query or update that cannot reach GraphDB is tried 6 times in all (1 to 16 s apart, about 30 s) and then fails; a route answers 503.

At startup, `run_sindit.py` waits for GraphDB before it serves requests: up to 30 attempts 10 s apart (about 5 minutes), then it exits with status 1. If GraphDB refuses the credentials or does not know the repository (HTTP 401, 403 or 404), it exits at once: check `GRAPHDB_USERNAME`, `GRAPHDB_PASSWORD` and `GRPAPHDB_REPOSITORY`. `GET /health/live` is always 204; `GET /health/ready` is 204 when GraphDB answers a trivial query (`ASK {}`, result `true`) within 5 s, and 503 otherwise; only one such query runs at a time, and a check while an earlier one is still running (up to `GRAPHDB_TIMEOUT`) answers 503. A known limit: a peer that keeps that query busy (sends the response headers a byte at a time and never finishes, or sends a body that never decodes to any data, such as a compressed stream) keeps it running past `GRAPHDB_TIMEOUT` (which limits each wait, not the whole call), so readiness answers 503 until it ends; GraphDB is an internal service, and such a peer is broken.

`graphdb_reload.sh` uploads every `graph_model/*.ttl` file and exits with status 1 if any upload got no 2xx answer (an error, a redirect) or GraphDB could not be reached; the failed files are named on stderr.

### Local account
With in-memory authentication (`USE_KEYCLOAK=False`, the default of `dev_environment_backend.env`), a local run reads its accounts from `src/sindit/environment_and_configuration/user.json`. That file is not in the repository (it is git-ignored): each developer creates their own. Without it the backend stops at startup with an error that names the file and these steps. (After pulling the change that removed the tracked file, git deletes the old file from your checkout; its development accounts had passwords known from the repository and are gone on purpose.)

1. Copy the example into a file only you can read (mode 0600, before any hash is in it): `install -m 600 src/sindit/environment_and_configuration/user.example.json src/sindit/environment_and_configuration/user.json`. (On Windows, copy it and keep the folder private, as for the [vault files](#vault-and-workspace-files).)
2. Make a password hash. The script asks for the password twice without showing it and prints only the hash; the password is never written to a file or to your shell history. It refuses a password longer than 72 bytes (bcrypt would use only the first 72) and a terminal that cannot hide the input:
   ```bash
   uv run python src/sindit/authentication/password_hash.py
   ```
3. In `user.json`, replace `example_user` (the key and `username`), the name and the e-mail with your own, and the `hashed_password` placeholder with the printed hash. Restart the backend.

To use another file, set `USER_PATH` (relative paths are taken from `src/sindit`). A missing file at any other path is created empty, as for Docker (see [Add a user](#add-a-user)). Keep `user.json` out of commits: the repository's tests fail when a tracked file contains a bcrypt hash.

### API uvicorn server

First, install the dependency versions pinned in `uv.lock` (the Docker image and CI install the same, with `uv sync --locked`, and fail when `uv.lock` does not match `pyproject.toml`):
```bash
uv sync --locked
```
After changing the dependencies or the version in `pyproject.toml`, run `uv lock` and commit `uv.lock` with it. The Docker image and CI also pin uv itself (`pip install uv==<version>` in the `Dockerfile` and in the `.locked-install` template of `.gitlab-ci.yml`); upgrade it in both places in one change.

To start the FastAPI server with those dependencies, run from the repository root:
```bash
uv run --no-sync python src/sindit/run_sindit.py
```
The backend finds its own files (SPARQL query templates, `config.cfg`, the development `.env` file) in the package folder, so it can be started from any working directory. Relative paths you configure (`USER_PATH`, `WORKSPACE_PATH`, `FSVAULT_PATH`) are taken from `src/sindit`, wherever it is started.


### Run using vscode launcher

```bash
{
    "version": "0.2.0",
    "configurations": [

        {
            "name": "Python Debugger: Current File",
            "type": "debugpy",
            "request": "launch",
            "program": "${file}",
            "console": "integratedTerminal",
            "cwd": "${workspaceFolder}/src/sindit",
            "env": {
                "PYTHONPATH": "${workspaceFolder}/src"
            },
            "justMyCode": false
        }
    ]
}
```
## Using the API

### Authentication
The API requires a valid authentication token for most endpoints, including `/metamodel/*` (unit search and data types). When upgrading a deployment to a backend that requires the token on `/metamodel/*`, deploy the frontend that calls these routes through its proxy first; an older frontend calls them without a token and its unit search fails with 401. Follow these steps to authenticate and use the API:

1. **Generate a Token**:
   - Use the `/token` endpoint to generate an access token.
   - Example `curl` command:
     ```bash
     curl -X POST "http://127.0.0.1:9017/token" \
     -H "Content-Type: application/x-www-form-urlencoded" \
     -d "username=new_user&password=new_password"
     ```
   - Replace `new_user` and `new_password` with the credentials provided below.

2. **Use the Token**:
   - Include the token in the `Authorization` header for all subsequent API calls:
     ```bash
     curl -X GET "http://127.0.0.1:9017/endpoint" \
     -H "Authorization: Bearer your_generated_token_here"
     ```

3. **Access API Documentation**:
   - The FastAPI documentation is available at: `http://127.0.0.1:9017/docs`

#### Refresh tokens
`/token` also returns a `refresh_token`, with the lifetimes `expires_in` (access token) and `refresh_expires_in` in seconds, so a client keeps tokens instead of the password (X-03). Clients that read only `access_token` work as before.

- `POST /token/refresh` with the JSON body `{"refresh_token": "..."}` returns a new access token and a new refresh token; the one sent is spent. It answers 401 for an unknown, expired, spent or revoked refresh token and for an account that may no longer sign in (disabled or removed), 503 when Keycloak is not available. Send the token in the body only, never in the URL (access logs record URLs).
- `POST /token/logout` with the same body ends the sign-in of that refresh token. It needs no access token and answers 204 for any refresh token, also one that is no longer valid; 503 when Keycloak is not available. What it does to access tokens already issued depends on the authentication: see *In-memory authentication* and *Keycloak* below.
- **Reuse (in-memory authentication).** A spent refresh token used again answers 401 and revokes every refresh token of its sign-in (access tokens already issued stay valid until they expire), in case it was stolen, for as long as the sign-in has a valid token. A client must send one refresh at a time per sign-in: two parallel refreshes with the same token sign the user out. With Keycloak, what a reused token does depends on the realm's settings (see `keycloak/README.md`, *Refresh tokens*).
- **In-memory authentication:** the access token lives 30 minutes; a refresh token 8 hours after it was issued (each refresh gives a new one), and a sign-in ends 7 days after the password login however often it refreshes. Refresh tokens are random strings, not JWTs; only their SHA-256 hashes are stored, in `refresh_tokens.json` beside `WORKSPACE_PATH` (`./data_sindit` with Docker Compose), written like the other files there (see [Vault and workspace files](#vault-and-workspace-files)), so sign-ins survive a restart. A sign-in whose account is disabled in `USER_PATH`, removed from it or left without a usable password hash (the file is read at startup) cannot refresh any more. If the file cannot be written, `/token` still returns an access token, without a refresh token, a refresh answers 503 and leaves the token unspent, and a logout, or the reuse of a spent token, answers 503 until the end of the sign-in is written and flushed to disk (it holds in the running backend at once; every refresh answers 503 until then, and each logout or refresh tries the write again). Token answers carry `Cache-Control: no-store`. Neither tokens nor usernames are logged. **Known limit (decision 44):** a logout revokes the refresh tokens of the sign-in only; an access token issued before it stays valid until it expires (at most 30 minutes): access tokens are signed JWTs the backend keeps no record of, so it cannot revoke them. A client should drop its access token at logout.
- **Keycloak:** `/token` and `/token/refresh` pass Keycloak's refresh token and lifetimes through; the realm settings decide them (see `keycloak/README.md`, *Refresh tokens*), and `/token/logout` ends the Keycloak session. Every request checks its access token with Keycloak (`userinfo`), so once the logout has ended the session, new requests with its access tokens are refused (401). With either authentication, a `/kg/stream` opened before the logout is not checked again and keeps running.

#### Error answers
A request that fails answers with a status for what went wrong and a fixed JSON `detail`; the log names the error and where it happened, never the exception or database texts: 404 for a node the workspace does not have (or of a class the API cannot load), 422 for an invalid URI or value (a `POST /kg/node` whose values do not fit the node's class lists the fields), 409 for a create over a stored node, and for a save over a node of another class also with `overwrite=true`, 503 when the knowledge graph (GraphDB) or another service the backend uses is not available, 504 when GraphDB did not answer within `GRAPHDB_TIMEOUT`, 502 when the dataspace connector (EDC) answers with an error, and 500 (`Internal server error`) for anything else. Before, most errors were 404 or 500 with the exception's text, also a GraphDB outage. With Keycloak, refused credentials or tokens answer 401; a Keycloak that cannot be reached, fails or refuses the backend's own client credentials answers 503: a client should not take a 503 for a logout.

Background work (connections, property updates, AI inference, dataspaces, refreshes) logs its errors the same way: the error types, the status an S3, HTTP or PostgreSQL error carries (a known S3 code, HTTP status, SQLSTATE) and where they happened, with the traceback frames at DEBUG. Texts made for the log are kept: why a PostgreSQL query is refused, which secret path is missing, which EDC request failed with which status. Other exception texts, presigned S3 URLs, MQTT payloads, property values and `inputMapping` values are not logged (an MQTT message is logged at DEBUG with its size); model, S3, InfluxDB and EDC endpoint URLs are logged without user info and query. The Docker image and the Compose file log at INFO (`LOG_LEVEL`); `DEBUG` is for troubleshooting.

#### Token signing key (in-memory authentication)
Tokens are signed with `SECRET_KEY` from the environment. Without it, the backend uses the key stored in the global vault at the path `SECRET_KEY`, and generates and stores one on first start, so tokens stay valid across restarts. The key is never logged. Startup fails if the vault cannot be read (other than "no key stored") or the new key cannot be stored.

- Several replicas must share one key: set `SECRET_KEY`, or store the key in the vault before starting them, since replicas that start together against an empty vault can each generate their own.
- **Upgrading a deployment that ran without `SECRET_KEY` on a build that logged the generated key** (any build before this change): delete the `SECRET_KEY` entry from the global vault before starting the new version, even if you now set `SECRET_KEY`: setting the variable only bypasses the stored key, and a later start without it would reuse the logged one.

#### Usernames and workspace graphs
Each user's workspaces are named graphs whose URI holds the username, with every character other than a letter, a digit or `-` replaced by `-`: `a.b`, `a_b` and `a b` all give `a-b`. The account that gets a workspace first (its first authenticated request, with in-memory authentication or Keycloak) owns that name. Any other account whose username maps to the same name is refused on every route that needs a login with 403 and a message asking for a different username; it never reaches the owner's graphs. Existing graphs keep their names, and the account that owns a name keeps working.

- With Keycloak, SINDIT cannot refuse such a username when it is created: rename the refused user in Keycloak (or give them a new account). With in-memory authentication, the backend warns at startup about accounts in `USER_PATH` that map to the same name, by their position in the file; give the others different usernames.
- The log names a refused account by a reference, not by its username: the first 12 hex digits of the SHA-256 of the username (`printf %s 'a_b' | sha256sum | cut -c1-12`). At startup, the backend also logs the references of accounts in the workspace file that already share a name with an earlier account (stored before this check): the earlier one keeps the graphs, the later ones are refused, and their entries stay in the file. An account is also refused if one of its stored workspaces selects a graph that an earlier account uses.
- **Upgrading:** the order of the accounts in `WORKSPACE_PATH` decides which account keeps a shared name, so keep the file as it is (do not sort or reorder it). Accounts that already shared a graph have both written to it, and the account that keeps the graph can still read what the other wrote, whether or not the refused one is renamed (a rename does not move data). So before starting the upgraded backend for users, an administrator looks in the workspace file for accounts whose usernames map to the same name (the startup warning also gives their references) and reviews those graphs in GraphDB, moving or removing what the refused user put there; until then, keep the backend from serving the account that keeps the graph.

#### Workspace of a request
A request reads and writes the workspace that its `X-Workspace` header names: the URI of one of the caller's workspaces (as `GET /ws/list` gives it, matched whole), or else a workspace name as in `POST /ws/switch` (`?workspace_name=`). A value with characters outside Latin-1 (which browsers cannot put in a header) is sent percent-encoded as UTF-8 (`encodeURIComponent`). A value is matched against the caller's workspace URIs as sent, then percent-decoded; a name is looked up decoded only (workspace names never contain `%`). Without the header it uses the caller's current workspace, the one `POST /ws/switch` last selected, as before, so older clients keep working. So each browser tab can send its own workspace, and a switch in one tab no longer moves the others. The header selects the workspace of that request only; it creates no workspace and does not change the current one (`POST /ws/switch` does). `GET /ws/get` answers the request's workspace. A header that names none of the caller's workspaces (unknown, empty, or another account's URI) answers 403 on every route that needs a login, and nothing is read or written; the answer is the same whether or not another account has that workspace. A web app that calls the API from the browser needs `X-Workspace` allowed in CORS preflights: listed origins (`CORS_ALLOWED_ORIGINS`) allow every request header. Every answer has `X-Workspace` in its `Vary` header, so a cache keeps the answers of different workspaces apart.

---

### Outbound destinations
Connections (MQTT, InfluxDB, PostgreSQL, S3), AI deployments (`endpointUrl`) and dataspaces (the EDC management `endpoint`) make the backend connect where their user says. By default it connects only to public addresses: loopback, private, link-local (such as the cloud metadata address `169.254.169.254`), unique-local, shared (CGNAT), multicast and other reserved addresses are refused, also inside an IPv6 address. `OUTBOUND_ALLOWED_NETWORKS` (comma-separated, empty by default) allows more:

- an IP address or CIDR network (`10.20.0.0/16`, `fd00::/8`): any destination that resolves to an address in it;
- a host name (`minio`, `edc.internal.example`): a destination configured with exactly that name (case and a final dot aside), whatever it resolves to. Another name for the same address is not allowed.

Compose passes it from the shell or the `.env` file next to `docker-compose.yaml`; a run outside Docker reads it from the shell or `dev_environment_backend.env`. An entry allows every port of what it names, so list only hosts that run nothing but services users may reach: for services on the Compose network, their service names (for example `OUTBOUND_ALLOWED_NETWORKS=mosquitto,influxdb,minio,edc`), each its own container. A host that also runs other services exposes all of them: `host.docker.internal` (the Docker host) or `127.0.0.1,::1,localhost` (a backend run outside Docker with services on the same machine) also reach whatever else listens there, such as the GraphDB port Compose publishes on loopback; use them only on a development machine. Never list GraphDB, the vault or Keycloak, nor a network that holds them or a cloud metadata address: users could then read them through an AI endpoint. A `*`, a `/0` network, or another entry that is not an address, network or host name stops the start with an error naming the entry's position.

A host name is checked on every address it resolves to (one not allowed refuses it), and the connection is made to a checked address without looking the name up again: when the connector starts, and again for every connection the client opens (a reconnect, a new HTTP connection); the PostgreSQL driver gets the checked address as `hostaddr` (TLS still checks the host name). A name that does not resolve is not refused when saved; it fails to connect. Only `http` and `https` URLs are used for AI and EDC endpoints and for InfluxDB and S3 hosts given as URLs (an MQTT or PostgreSQL host is a host name or address). An AI endpoint's redirect is not followed (the call fails); an EDC redirect is followed only on the same scheme, host and port, and to an allowed destination, so the management key and request bodies reach no other server. These destinations are always reached directly: proxies from the environment (`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, paho's `mqtt_proxy`) are not used for them, since a proxy would resolve the host itself; a deployment whose outbound traffic must go through a proxy cannot reach them.

A refused destination: the create routes (`POST /kg/connection`, `POST /ai_deployment/deployment`, `POST /dataspace/management`) and `POST /kg/node` (for `host`, `endpointUrl` and `endpoint`) answer 422 and save nothing (a connection without a host is left to its start). `POST /kg/node` checks a connection's hosts with the types it has after the update, so a URL host for an MQTT or PostgreSQL connection is refused there too, also when only the type changes. A stored connection, AI deployment or dataspace whose destination is refused (saved before the upgrade, or a name that resolves elsewhere now) is not started and is stored as not connected or inactive, as for a missing secret; a PostgreSQL connection that finds its host refused when it reconnects stops polling. A refused dataspace is not tried again until it is saved again (or the workspace is switched), and while it is refused a dataspace callback that names no workspace is not resolved for its URI (503). `POST /ai_inference/invoke` answers 422. The log says which rule refused it, not the address.

### Secret paths of connections, dataspaces and AI deployments
`passwordPath` and `tokenPath` (connections), `authenticationKeyPath` and `sinditCallbackKeyPath` (dataspaces) and `apiKeyPath` (AI deployments) name secrets in the owner's own vault (`/vault`). They are looked up there only, never in the global vault, which holds server secrets such as the token signing key. If a path is set but not in the owner's vault (or its value is empty), the connector is not started (the dataspace test reports "connector not started", and the dataspace is marked inactive). A dataspace connector, connection or AI deployment it replaces is stopped (a connection is marked not connected, a deployment inactive); the properties of a stopped connection or deployment start again when it is saved again with its secret in place. A secret that only exists in the global vault (for example, stored before per-user vaults) must be stored again by its owner through `/vault`; never copy the server's `SECRET_KEY` into a user's vault.

- A secret path is one or more segments separated by `/`: not starting or ending with `/`, and no segment empty, `.` or `..` (also percent-encoded, such as `%2e%2e`), and no backslash or control character. A segment is percent-decoded at most three times for this check; one that would still change on the third decoding (encoded three or more times, such as `%25252e` or `%252541`) is rejected too. `POST /vault/secret` takes `secret_path` and `secret_value` in the JSON body only (see the changelog) and answers 400 for any other path. With HashiCorp Vault (`USE_HASHICORP_VAULT`) the owner's secrets are the paths under the owner's prefix (the username, which must be a single segment); every path is checked before a request is sent, so none leaves the prefix, and `GET /vault/path` lists the owner's paths relative to the prefix, including nested ones. The file vault checks paths when a secret is stored; secrets stored earlier under other paths can still be read and are still listed. With HashiCorp Vault, a path stored earlier with a leading `/` or `//` was stored without them (the HTTP stack removed them): use the path `GET /vault/path` lists.
- `DELETE /vault/secret` deletes a secret from the caller's own vault (never the global vault). It takes `{"secret_path": ...}` in the JSON body, as `POST /vault/secret` does (query parameters are ignored; without the body: 422), and answers `{"result": true}`, 400 for a path the rules above reject, and 404 when nothing is stored at the path in the caller's vault, for the file vault and HashiCorp Vault alike (with HashiCorp Vault all versions and the metadata are deleted, so the path is no longer listed; the backend's token needs `read` and `delete` on the KV metadata path, besides `list`). The file vault's older paths that the rules reject cannot be deleted this way. A secret that connections, dataspaces or AI deployments still name is deleted anyway: what runs keeps running, and the next time it is built (saved, refreshed, restarted) it is not started, as for any missing secret, until the secret is stored again.
- **Upgrading a deployment with HashiCorp Vault:** a username that is not a single path segment (it contains `/` or a backslash, is `.` or `..`, has a control character, or is percent-encoded three or more times) can no longer open a vault. Before this change, the secrets of a user such as `alice/x` were stored inside `alice`'s prefix, so `alice` could read them and now also lists them. Before upgrading, an administrator checks the KV mount against every username that has ever used SINDIT, including retired accounts, not only the users in use: any path under a user's prefix that belongs to another (current or former) username that is not a single segment is moved out of every user's prefix (for example to another mount) or deleted, after confirming its owner from outside the vault (the path alone does not show it); a subtree whose owner cannot be established is moved out the same way. Remove such paths with `vault kv metadata delete`, not `vault kv delete` (a soft delete keeps the path listed), and check with `vault kv list` that they are gone. Also look for secret paths and folder names that the path rules above reject (for example a segment encoded three or more times): SINDIT no longer lists or reads them, so their owners store them again under a valid path. The owner then stores the moved secrets again under a valid username.
- **Upgrading a deployment with in-memory authentication and no `SECRET_KEY` set:** before this change, a user could make a dataspace connection test, publish, sync or catalog request send the signing key stored in the global vault to a server of their choice. If users who should not see that key could create dataspaces, retire it when upgrading: delete the `SECRET_KEY` entry from the global vault, or overwrite it with a new key, also if you now set `SECRET_KEY` in the environment (a later start without the variable would reuse the stored entry). Give all replicas the same new key (the same `SECRET_KEY`, or the one new vault entry). Existing tokens become invalid and users log in again.

### Dataspace offers (EDC)
Each node published through a dataspace (`POST /dataspace/publish`) is one EDC asset with one contract definition (`sindit-cd-<asset id>`). The asset id is derived from the workspace graph, the dataspace node and the node URI, so workspaces that publish the same node URI to one EDC each have their own offer. SINDIT never overwrites or unpublishes an EDC asset that another dataspace or workspace published (by the dataspace and workspace in its data address): such a publish fails with an error, and such an unpublish leaves it.
- **Publishing** checks every URI first (an absolute IRI of a node in the caller's workspace) and adds to the dataspace's published list only the nodes the EDC accepted. The response lists `requested`, `published` and, for each URI not published, the reason in `failed` (`invalid URI`, `not found`, `not publishable` for a stored node of a class that cannot be published, `dataspace not running`, `owned by another dataspace or workspace` (an EDC asset at its id that another dataspace or workspace published stays as it is), `EDC publish failed`; the offer of a node that failed and was not listed before is withdrawn); the status is 200 also when some or all fail.
- **Unpublishing** (`DELETE /dataspace/publish`) and a sync's removal of offers of nodes no longer listed delete the offer's contract definition, then the asset; unpublishing does so also for the node's offer under its id before this change (see *Upgrading* below) if this dataspace and workspace published it. Contract agreements are never deleted (the EDC has no way to delete one): an asset that a consumer's agreement references stays in the EDC with its agreement, no longer offered, and is not listed in `unpublished`. The callback no longer serves the node, since it is not in the published list, so a transfer under that agreement gets no data until the node is published again. If the contract definition cannot be deleted, the asset stays too: a sync removes it later. An unpublish request whose EDC requests fail goes on with its other nodes. The response lists `requested`, `unpublished` (the nodes whose asset was deleted) and, for each other URI, the reason in `failed` (`not published`, `agreements kept`, `owned by another dataspace or workspace`, `dataspace not running`: the node leaves the list and its offer is withdrawn by the dataspace's next sync, `EDC unpublish failed`); the status is 200 also when some or all fail, as for publishing.
- **Syncing** (`POST /dataspace/sync`, also run when a dataspace starts) publishes every listed node again and withdraws offers of nodes no longer listed. Its response has the counts `local`, `remote`, `published`, `removed` and, per node URI whose offer is not as listed, the reason in `failed`: for a listed node `not found`, `owned by another dataspace or workspace`, `EDC publish failed` or `old offer not withdrawn` (its offer under the id before this change, see below); for a node no longer listed `agreements kept` or `EDC unpublish failed`. The reasons are fixed texts, never the EDC's answer.
- **Deleting a dataspace** (`DELETE /dataspace/management`) withdraws its offers of the nodes it publishes (under the current ids and the ids before this change), also when the dataspace does not run. Contract agreements are not deleted: an asset one references stays, no longer offered. If the EDC cannot be reached, the offers stay; the callback no longer serves them, since the dataspace is gone. Only the management key is needed for this, not the callback key. If the node cannot be deleted, the next request starts the dataspace again, which publishes its listed nodes again.
- **Upgrading a deployment that has published dataspace offers:** offers published before this change have ids derived from the node URI alone. Each dataspace moves its own offers to the new ids in its next sync: when its connector starts (when the backend starts, which starts the dataspaces of every workspace, or when the dataspace is saved) and on `POST /dataspace/sync`. For every listed node it publishes the new offer first, then deletes the old contract definition and the old asset; old offers of nodes no longer listed are deleted the same way. An old asset that a contract agreement references is kept (agreements are not deleted, also after the node is unpublished), no longer offered; transfers under that agreement get the node's data while the node is listed (the callback serves only listed nodes). If the EDC fails during the move, the old asset stays and the next sync tries again (the log says "incomplete"). The move can run any number of times; it changes nothing once done. Only old assets whose data address names the dataspace and its workspace (`workspace_uri` in `queryParams`) are moved. Older ones without `workspace_uri` could belong to any workspace with a dataspace of that URI, so they are left offered next to the new offer: an administrator lists the EDC's `sindit-` assets (`POST /v3/assets/request` on its management API), and for each one without `workspace_uri` in `dataAddress.queryParams` whose new offer exists, deletes `sindit-cd-<asset id>` and then the asset. Nothing is moved for a dataspace whose connector does not start (for example, a missing key in the owner's vault): its old offers stay until it starts. Consumers find the offers under the new ids and negotiate new contracts for them. An old offer last written by another workspace (both published the same node URI) is left for that workspace to move.

---

### Connections at startup
When the backend starts, it starts the connections and properties of every stored workspace in the background, so their values update (and S3 links are renewed) after a restart without waiting for their owner to sign in; the start of the API does not wait for them. They start as `POST /connections/refresh` (without `replace`) would start them for their owner, in their own workspace: secrets from the owner's vault only, destinations as `OUTBOUND_ALLOWED_NETWORKS` allows, four workspaces at a time. Workspaces of refused accounts (see [Usernames and workspace graphs](#usernames-and-workspace-graphs)) are left out. A connection that cannot be built or started (a missing secret, a refused destination, a broker that cannot be reached) is stored as not connected, and a workspace whose nodes cannot be read is logged (by account reference, never the username). The startup loading does not try them again: the refresh routes do, which the bundled frontend calls when its user signs in (a connector's own reconnects run as usual: a PostgreSQL connection, for example, keeps trying to connect, see [Database and timeseries properties](#database-and-timeseries-properties)). A refresh (`POST /connections/refresh`, `/connection/refresh`, `/property/refresh`) of a workspace whose startup loading is still running answers as before and runs once that loading has ended, so it does not start the same connections again; `GET /connections/refresh/status` is `running` meanwhile. With `replace=true` it then restarts them, as asked.

When the backend stops (one `SIGINT` or `SIGTERM`), it stops every running connection and starts none afterwards: an MQTT client disconnects from its broker once the message it is handling has been written. The stored connection status is left as it is (`isConnected` is set again at the next start), and the process exits; before, it could stay alive until a second signal when its connections had been started by requests rather than at startup.

### S3 connections
An S3 connection (`POST /kg/connection`, `"type": "s3"`) needs an access key id (`username`) and a secret access key (`passwordPath`, a path in the owner's vault). Without either, the connection is not started and is stored as not connected; there are no default credentials. `configuration.secure` (`true` or `false`, also `1`/`0`, in any case) decides whether the connection uses TLS, on any port; any other value is refused. When it is not set, a host given as a URL (`https://...` or `http://...`) keeps its scheme, and otherwise TLS is used for port 443. A `secure` that contradicts the host's scheme is refused. A refused connection is not started and is stored as not connected. A property checks whether its object exists by looking up its key, so it finds the object in a bucket of any size; if that check fails for another reason than "not found" (for example, access denied), the property keeps its URL and the check is repeated at the connection's next URL refresh.

### S3 object properties
An S3 object property (`POST /kg/s3_object`) refers to an object (`bucket`, `key`) in the storage of its S3 connection. SINDIT never deletes that object: re-saving the property, refreshing it or all properties (also with `replace=true`), moving it to another connection and deleting the property node (`DELETE /kg/node`) leave the object in the bucket. Delete it in the S3 storage itself when it is no longer needed. While the object does not exist yet, the property holds an upload URL, and the backend checks every 10 seconds whether the file has arrived; then it switches to a download URL. Re-saving a property that waits for an upload keeps that check running.

---

### Paged lists

`GET /kg/nodes`, `/kg/nodes_by_type`, `/kg/advanced_search_node`, `/kg/relationship`, `/ai_inference/properties`, `/ai_deployment/deployments` and `/dataspace` return one page: `skip` items are left out and at most `limit` (default 10) returned. `limit` is at most 1000; a larger value answers 422 (FastAPI's validation error for `limit`), it is not lowered. The bound counts the listed items; nodes they link to are loaded with them, up to `depth`. `depth` is at most 5 on those of these routes that take it (not `/kg/relationship` and `/dataspace`) and on `GET /kg/node`, `GET /ai_inference/property` and `GET /ai_deployment/deployment`; a larger value answers 422, it is not lowered (the defaults are unchanged). Read longer lists page by page.

### Creating nodes

The create endpoints (`POST /kg/sindit_kg`, `/kg/asset`, `/kg/connection`, `/kg/asset_property`, `/kg/database_property`, `/kg/streaming_property`, `/kg/timeseries_property`, `/kg/file`, `/kg/s3_object`, `/kg/property_collection` and `POST /dataspace/management`) only create. When the caller's workspace holds data (a node, or triples without a class) about the URI in the request, or about the URI of a node sent in full inside it (a reference, `{"uri": ...}`, doesn't count), the answer is `409 Conflict`, its `detail` names the URIs, and nothing is saved, started or restarted. With the query parameter `overwrite=true` the stored node is replaced, and its connector, property or dataspace connector restarted, as every save did before; a node of another class can't be replaced (the `detail` says so); a node stored with several classes counts as the class it is loaded as (one that is both a node and a relationship or dataspace is never replaced). Data in other workspaces doesn't count. The check and the write are ordered by the backend's per-workspace write lock, which holds within one backend process: run one backend per GraphDB repository. The AI routes (`/ai_deployment/deployment`, `/ai_inference/property`) and `POST /kg/relationship` still replace without the parameter.

- **Upgrading a deployment:** a frontend that saves dataspace edits with `POST /dataspace/management` and no `overwrite=true` (before frontend F2.3) gets 409 for every dataspace edit. Deploy the frontend that sends `overwrite=true` for edits first, or together with this backend; an older backend ignores the parameter. Nodes and connections are edited with `POST /kg/node`, which is unchanged.

### Updating nodes

`POST /kg/node` changes only the keys given. When it changes the stored value of a setting of a connection, a property or an AI node (for example an MQTT topic or streaming path, an S3 bucket or key, a host, an AI deployment's `endpointUrl`, an inference property's `inputMapping` or `updateInterval`), the running connector, property or AI invoker is rebuilt from the stored node, as if the node had been saved with its create endpoint; a connection's properties move to the new connector, an AI deployment's inference properties to its new invoker. Sending unchanged settings, or changing only the label, descriptions, name, semantic ID or unit, restarts nothing. When an S3 property's bucket, key or connection changes, its old URL is removed until a URL for the new object is ready (the old object is kept). An MQTT property without a topic receives nothing until a topic is set. If the update is stored but the request then fails while rebuilding, sending the update again rebuilds it (a connection or property that later fails to start is not covered: use the refresh routes). Only the node named by `uri` is refreshed, not nodes nested in the body.

### AI inference

An AI deployment's invoker polls each inference property attached to it at the property's own `updateInterval` (seconds; 60 when not set or not a positive number, at least 1): first when the property is attached, then each time the interval has passed since its last poll started. The interval is read again on every poll, so a changed `updateInterval` holds from the next poll. A deployment polls up to four of its properties at the same time, so a slow model call does not hold up the others; a property is not polled again while its poll runs. `POST /ai_inference/invoke` answers with this call's prediction, as stored, only when it was stored; otherwise it answers with an error status and a generic message (the details are logged): 503 when the model endpoint is not reachable or the knowledge graph cannot be read or written, 502 when the endpoint answers with an error or without a value (at `responseField`), 409 for a disabled property (`isEnabled` false) or one changed or replaced meanwhile, 422 for an invalid `inputMapping` (not an object of node URIs).

### Deleting nodes and relationships
`DELETE /kg/node` deletes a node with the references to it and its relationships, stops its connector or property and removes it from the caller's dataspaces that publish it. Deleting an asset or a property collection also deletes the properties it lists that no other node of the workspace refers to (another asset or collection, a relationship, an AI inference property reading it), each the same way; a property another node refers to stays. Properties listed through inline property collections (saved without a URI) count too, and an inline collection goes with the asset or collection once nothing else refers to it (one another node refers to stays, with what it lists); other inline nodes stay as they are. The graph delete is one update, after the runtimes are stopped and the offers withdrawn; if it fails, sending the delete again finishes it. `DELETE /kg/relationship` deletes relationships only, with the triples that refer to them (other nodes keep the rest of their data): a URI the workspace has no node for answers 404, a node that is not a relationship or an invalid URI 422 (delete other nodes with `DELETE /kg/node`).

### Property value types
A value a connector or model writes to a property is converted to the property's `propertyDataType`, when it is one of the XSD types `string`, `integer`, `int`, `float`, `double`, `boolean`, `dateTime` or `dateTimeStamp` (the full URI, matched exactly), and stored with that datatype. Booleans are read from `true`/`false`, `1`/`0`, `yes`/`no` or `on`/`off` in any case, or the numbers 0 and 1; an integer type takes whole numbers only (`12`, `12.0`), `int` within 32 bits; `dateTimeStamp` needs a time zone. A value that does not convert (also an empty value), or has another data type or none, is stored as text. A JSON value is stored as JSON text: an object's members are converted one by one, lists and nested objects are kept as JSON, and dates in it are ISO text.

### Streaming property paths
A streaming (MQTT) property's `streamingPath` says which value of a JSON message the property reads. It is a lookup path, never code:

- a single key: `temperature`, `temperature[°C]` (any text is taken literally);
- slash-separated segments for nested values: `sensor/readings/0/value`, where a segment of digits indexes a list.

The API rejects empty paths, empty segments (`a//b`, `/a`) and control characters with 422. Paths are never evaluated. An older path written as a Python expression (for example `data['sensor']['value']`) is treated as a literal key, so it only matches a key with exactly that text; usually it matches nothing, and then the backend logs a warning once per property. Rewrite such paths in the slash form (`sensor/value`).

A message whose whole payload is a number (`21.5`) is the property's value as it is, whatever the path; other payloads are read as JSON at the path, and a payload that is neither (plain text, binary data) gives no value. Each value is stored on the property node with its time. A `streamingTopic` may be a filter with MQTT wildcards (`sensors/+/temperature`, `sensors/#`): the property takes the value of each message on a topic its filter matches, so with several matching topics it holds the value of the message received last. A message that cannot be handled is logged and the connection goes on; a connection the broker refuses (for example a wrong password) is stored as not connected.

### Database and timeseries properties
A database property (`POST /kg/database_property`) on a PostgreSQL connection reads its value from the first row of its `query`, polled every 30 seconds: one column gives the value, several a JSON object by column name (give columns distinct names with `AS`). Write the query so that the row you want comes first (for example `ORDER BY ts DESC LIMIT 1`). A property with `propertyIdentifiers` (`table`, `field`, optional `conditions` and `orderBy`) reads those instead, also if it has a query. It reads one row: with `orderBy` (a column name, such as a timestamp column), the row with the largest value in that column (`ORDER BY … DESC NULLS LAST LIMIT 1`); without it, any row, and a warning is logged when the property is built. The query must be one statement starting with `SELECT`, `WITH`, `VALUES` or `TABLE` (a trailing `;` is fine), without backslashes and without `$` outside quotes (no dollar quoting); other queries are refused and logged at ERROR, as is every query when the server has `standard_conforming_strings` off (PostgreSQL's default is on). Condition values are sent as parameters, so they may hold any text. `table`, `field` (one name or a list), `orderBy` and the condition keys are names only, optionally qualified (`schema.table`, `readings.ts`): unquoted names fold to lower case as in SQL, double-quoted names (`"Temp °C"`) are kept as written, and each is sent quoted. Anything else (an expression such as `max(v)`, `*`, a second statement) is refused when the property is built and logged at ERROR, without the name. To read an expression, move it into `query` and remove `table` and `field` from `propertyIdentifiers`, as they take precedence. Each query, also one built from identifiers, runs in a read-only transaction that is rolled back, and the session is reset after it, so what one query changes does not reach the next. The query still runs with the connection's database account, and functions it calls run with that account's rights: give that account read access only. A timeseries property (`POST /kg/timeseries_property`) on an InfluxDB connection needs `bucket` and `field` in `timeseriesIdentifiers`; `measurement` and `org` are optional. Without `org`, the connection's `configuration.org` is used (InfluxDB 2 needs one of them). A property that cannot be built is logged at ERROR and gets no value; PostgreSQL values are not written to the log. When a PostgreSQL connection is lost, or cannot be made when the connection starts, the connection is stored as not connected and the connector keeps trying to connect: right away after a loss, then after 5 seconds, with the delay doubling after each failed attempt up to 5 minutes. It stores the connection as connected once it succeeds.

---

### Add a user
With in-memory authentication (`USE_KEYCLOAK=False`), accounts are read from `USER_PATH` when the backend starts: `./data_sindit/user.json` with Docker Compose, `src/sindit/environment_and_configuration/user.json` when run locally (see [Local account](#local-account)). To add one, create a bcrypt hash of its password with the script, which asks for the password without showing it (see [Local account](#local-account)):

```bash
# local checkout
uv run python src/sindit/authentication/password_hash.py
# Docker Compose: in the backend container
docker compose exec sindit python /app/sindit/authentication/password_hash.py
```

Add an entry with that hash to the file, then restart the backend:

```json
{
    "new_user": {
        "username": "new_user",
        "full_name": "New User",
        "email": "new_user@example.com",
        "hashed_password": "<the hash printed above>",
        "disabled": false
    }
}
```

The key of an entry and its `username` must be the same: an entry whose `username` differs (or is missing) cannot log in, and the backend names it by its position in a startup warning.

An entry with `"disabled": true` gets no token: its login answers 401, as a wrong password does.

---

## Changelog

- **Fixed: the backend exits on the first signal** (B7.3). After a start without stored connections, connections started by requests kept the process alive after shutdown until a second signal, so Docker or Kubernetes had to kill it. The backend now stops its connections at shutdown and exits (see [Connections at startup](#connections-at-startup)).
- **Changed: connections and properties start when the backend starts** (B7.1). After a restart, no connection or property of a workspace ran until its owner signed in and the frontend asked for a refresh, so live values stopped and S3 links went stale. The backend now starts them for every stored workspace in the background (see [Connections at startup](#connections-at-startup)). A refresh that arrives while its workspace is being loaded waits for that loading.

### 2.2.0

- **Added: `DELETE /vault/secret`** (B6.13, decisions 40-42). Secrets could be stored and listed but not removed. The route deletes a secret from the caller's own vault: the path in the JSON body `{"secret_path": ...}`, 404 when it is not stored there, and deleted even while nodes still name it (they fail as for a missing secret when next started). See *Secret paths of connections, dataspaces and AI deployments*.
- **Changed: `depth` is at most 5 on the node lists, `GET /kg/node` and the AI single-node routes** (B6.11, B6.12, decision 37). `limit` bounded the items of a page, but each item loaded the nodes it links to at any `depth`. A `depth` above 5 now answers 422 and nothing is read; the bundled frontend sends at most 3. See *Paged lists*.
- **Changed: list `limit` is at most 1000** (B6.7, decision 36). The paged list routes took any `limit`, so one request could load the whole workspace graph. A `limit` above 1000 now answers 422 and nothing is read; the bundled frontend asks for at most 1000 per page. See *Paged lists*.
- **Added: refresh tokens** (X-03). `/token` returned only an access token, so the frontend kept the user's password to sign in again when it expired. It now also returns a refresh token, which `POST /token/refresh` exchanges for a new pair and `POST /token/logout` revokes (see [Refresh tokens](#refresh-tokens)); with Keycloak, Keycloak's are passed through. The new fields are optional: other clients of `/token` keep working. **Deploy order:** this backend first, then the frontend that uses refresh tokens. In-memory authentication writes `refresh_tokens.json` beside `WORKSPACE_PATH`. Existing Keycloak realms keep refresh-token reuse allowed until it is switched off by hand (`keycloak/README.md`, *Refresh tokens*).
- **Added: the workspace sent with each request** (X-06). The workspace of a request was always the user's current one, so switching in one browser tab moved every other tab of the user, whose edits and deletes then went to the other workspace. A request can now name its workspace in the `X-Workspace` header (see [Workspace of a request](#workspace-of-a-request)); a name that is not one of the caller's workspaces answers 403. Without the header nothing changes.
- **Changed: connections, AI deployments and dataspaces reach only public addresses unless configured** (BE-69). Any user could point them at an address only the backend reaches (GraphDB, the vault, a cloud metadata service) and, through an AI endpoint, read the answer. Now loopback, private, link-local and other non-public addresses are refused unless `OUTBOUND_ALLOWED_NETWORKS` lists them (see [Outbound destinations](#outbound-destinations)); the AI endpoint's redirects are not followed. **Upgrading a deployment:** if connections, AI deployments or dataspaces reach services on a private network (the Compose network, a Kubernetes cluster, the Docker host, a LAN), set `OUTBOUND_ALLOWED_NETWORKS` to their host names or networks before upgrading; otherwise they stop (stored as not connected or inactive) when the backend starts. Saving them again after setting it starts them.
- **Changed: CORS and forwarded headers are off unless configured** (BE-70). The API allowed every origin with credentials and took `X-Forwarded-For` and `X-Forwarded-Proto` from every client. Now only the origins in `CORS_ALLOWED_ORIGINS` get CORS headers, and the forwarded headers are read only on connections from `TRUSTED_PROXIES`; both are empty by default (see [Browser origins and reverse proxies](#browser-origins-and-reverse-proxies)). The bundled frontend needs no setting. A web app that calls the API from the browser needs its origin listed; a deployment behind a reverse proxy (such as Traefik) needs the proxy's address in `TRUSTED_PROXIES`, or the access log shows the proxy's address and redirects use `http`.
- **Removed: the query-parameter form of `POST /vault/secret`** (BE-71). The route no longer reads `secret_path` and `secret_value` from the URL, where access logs and proxies recorded the secret; it was deprecated in favour of the JSON body `{"secret_path": ..., "secret_value": ...}`, which the bundled frontend uses. A request that sends them only as query parameters gets 422 and nothing is stored; with a valid JSON body as well, the body is stored and the query parameters are ignored, but the secret in the URL still reaches access logs and proxies. So remove them from the URL and send them in the JSON body only. Secrets sent in the URL before may be in old access logs; rotate them if those logs were shared.
