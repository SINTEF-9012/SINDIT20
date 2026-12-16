# Keycloak

Keycloak 26 with a PostgreSQL backend, built for local development and production deployment.

## Prerequisites

- Docker and Docker Compose v2 (`docker compose version`)

## Local development

**1. Create your env file**

```bash
cp .env.example .env
```

Fill in the two values that have no example on purpose:

| Variable | Description |
|---|---|
| `KC_BOOTSTRAP_ADMIN_PASSWORD` | Password of the bootstrap admin (`KC_BOOTSTRAP_ADMIN_USERNAME`), e.g. `openssl rand -base64 24` |
| `KEYCLOAK_CLIENT_SECRET` | Secret of the `sindit` client, e.g. `openssl rand -hex 32`; give the backend the same value (see [Client secret](#client-secret)) |

Compose stops with an error naming the variable if one of them, `KC_DB_USERNAME`, `KC_DB_PASSWORD`, `KC_BOOTSTRAP_ADMIN_USERNAME` or `KC_HOSTNAME` is empty. The other defaults in `.env.example` work for local use.

**2. Build and start**

```bash
docker compose --env-file .env -f docker-compose.keycloak.yaml up -d --build
```

The image runs Keycloak in production mode (`kc.sh start --optimized`) with HTTP enabled. Both realms require HTTPS for requests from public addresses only (`sslRequired: external`): plain HTTP works from this machine and from private networks (loopback, `10.x`, `172.16-31.x`, `192.168.x`), which covers local development.

If the startup (PostgreSQL setup, then Keycloak's `/health/ready` answering 200) takes longer than `STARTUP_TIMEOUT` seconds (default 300), or PostgreSQL or Keycloak exits during startup, the container stops with an error (and Compose restarts it); once running, it also stops when either process exits. Every setup step, including setting the owner of the database volume (raise `STARTUP_TIMEOUT` for a very large volume), counts towards that time. On stopping, both processes get `STOP_GRACE` seconds (default 20) before they are killed; keep it below Compose's `stop_grace_period` (30 s), after which Docker kills the container. The Compose healthcheck uses the same readiness check.

**3. Access**

| Service | URL |
|---|---|
| Keycloak admin console | http://localhost:8081 |
| Health endpoint | http://localhost:9000/health/ready (management port, published on this host's loopback interface only) |

Log in with `KC_BOOTSTRAP_ADMIN_USERNAME` / `KC_BOOTSTRAP_ADMIN_PASSWORD`. The `sindit` realm has no users: `setup.sh` in the repository root creates the first one with Docker Compose ([`docs/install.md`](../docs/install.md#run-with-docker-compose)); add others in the admin console (realm `sindit` → *Users* → *Add user* with username, e-mail, first and last name, then *Credentials* → *Set password* with *Temporary* off). SINDIT logs users in with their password directly (no Keycloak login page), so a user with a pending required action (a temporary password, an incomplete profile, e-mail verification) cannot log in to SINDIT until they finish it in the Keycloak account console (`<KC_HOSTNAME>/realms/sindit/account`).

**4. Stop**

```bash
docker compose -f docker-compose.keycloak.yaml down
```

To also delete the database volume:

```bash
docker compose -f docker-compose.keycloak.yaml down -v
```

---

## Realm import

The image contains `import/sindit-realm.json` only (other files in `./import/` are not copied), and Keycloak imports it on the **first** start (`--import-realm` flag); a realm that already exists in the database is left unchanged. Re-importing requires wiping the database volume first.

`import/sindit-realm.json` holds settings only: no users, no realm keys and no client secret.

- **Keys:** Keycloak generates the realm's signing and encryption keys itself.
- **Users:** none; add them in the admin console after the first start.
- **Brute-force detection** is on (temporary lockout after repeated failed logins).

<a id="client-secret"></a>**Client secret.** The `sindit` client is confidential. Its secret in the export is the placeholder `${KEYCLOAK_CLIENT_SECRET}`, which Keycloak fills from the container's environment during the import, so Compose and the entrypoint refuse to start without it. The backend must use the same value as its `KEYCLOAK_CLIENT_SECRET` (see [Keycloak with Docker Compose](../docs/configuration.md#keycloak-with-docker-compose)). The import happens only once: to change the secret later, regenerate it in the admin console (realm `sindit` → *Clients* → `sindit` → *Credentials*) and update the backend and `.env`.

<a id="refresh-tokens"></a>**Refresh tokens.** The backend passes Keycloak's refresh token on from `/token` and exchanges it at `POST /token/refresh`; `POST /token/logout` ends the Keycloak session. The import turns on refresh-token rotation (*Revoke Refresh Token* on, *Refresh token max reuse* 0): each refresh token works once, and a stolen one stops working once the real client has refreshed. The realm's lifetimes decide how long a user stays signed in: access token 5 minutes, *SSO Session Idle* 30 minutes, *SSO Session Max* 10 hours (*Realm settings* → *Sessions* and *Tokens*). **Existing realms** (imported from an earlier version of this file) keep reuse allowed: turn on *Revoke Refresh Token* with *Refresh token max reuse* 0 in *Realm settings* → *Tokens*.

When exporting a realm to update this file, remove `users`, the `org.keycloak.keys.KeyProvider` components and every client secret before committing (`src/tests/test_keycloak_setup.py` checks this).

**Upgrading a deployment** created from an earlier version of this file: its database still holds the realm keys, client secret and accounts of that file, which are public through the repository. The import does not replace them. Rotate them in the admin console: add new key providers for the `sindit` realm and disable and delete the old ones (*Realm settings* → *Keys*), regenerate the `sindit` client secret, and delete the accounts that came from the file. Set `KEYCLOAK_CLIENT_SECRET` in `.env` to the new secret (it is required at every start), and `KC_HOSTNAME` if it was not set. Behind a reverse proxy, also set `KC_PROXY_TRUSTED_ADDRESSES`: the image no longer reads `X-Forwarded-*` headers by default. The `master` realm's bootstrap admin also keeps the password it was created with (an example value in the old `.env.example`): changing `KC_BOOTSTRAP_ADMIN_PASSWORD` does not change it. Before the instance is reachable by others, create a permanent admin account (or check that the one you have works), then delete the bootstrap admin, or at least give it a new password, and sign out its sessions (*Users* → the account → *Sessions*). In both realms, enable *Brute force detection* (*Realm settings* → *Security defenses*) and set *Require SSL* back to *external requests* (*Realm settings* → *General*): the old file and the old entrypoint switched it off.

---

## Production deployment

**1. Create and fill your env file**

```bash
cp .env.example .env
```

Update these values in `.env`:

| Variable | Description |
|---|---|
| `KC_DB_PASSWORD` | Strong random password |
| `KC_HOSTNAME` | Public HTTPS URL, e.g. `https://auth.example.com` |
| `KC_BOOTSTRAP_ADMIN_PASSWORD` | Strong random password — the bootstrap admin is temporary: create a permanent admin and delete it after the first login |
| `KEYCLOAK_CLIENT_SECRET` | Strong random secret, the same value as the backend's `KEYCLOAK_CLIENT_SECRET` |
| `KC_HTTP_BIND` | Set to `127.0.0.1` (reverse proxy on same host) |
| `KC_PROXY_TRUSTED_ADDRESSES` | The proxy's address as seen in the container (see below) |

Bind HTTP to `127.0.0.1` so that only the reverse proxy reaches Keycloak.

Behind the proxy, Keycloak takes the client's address and scheme from the `X-Forwarded-*` headers, and it must accept them from the proxy only. They are read only when `KC_PROXY_TRUSTED_ADDRESSES` is set (the entrypoint then sets `KC_PROXY_HEADERS=xforwarded`), and only from the addresses it lists, as seen inside the container. Without it (the default, for direct access in local development) Keycloak ignores the headers, so a client cannot claim another address or HTTPS. Name the proxy's own address, never a whole network range: another container on a Docker network in that range could then send headers Keycloak trusts. For a proxy on the same host reaching the published port, that is the Compose network's gateway (`docker network inspect keycloak_default --format '{{(index .IPAM.Config 0).Gateway}}'`, e.g. `172.18.0.1`; check it again if the network is recreated); for a proxy in a container on Keycloak's network, that container's address; for a proxy elsewhere, its address. Setting `KC_PROXY_HEADERS` without `KC_PROXY_TRUSTED_ADDRESSES` stops the start with an error.

**2. Build and start**

```bash
docker compose --env-file .env -f docker-compose.keycloak.yaml up -d --build
```

**3. Reverse proxy**

Keycloak expects a reverse proxy (Nginx, Traefik, etc.) to terminate TLS and forward requests.
The proxy must set (overwrite, not append to) `X-Forwarded-For`, `X-Forwarded-Proto`, `X-Forwarded-Host` and `X-Forwarded-Port`: Keycloak takes the client's address from the first `X-Forwarded-For` entry, so a proxy that appends would pass on an address the client made up.
Requests from public addresses must arrive over HTTPS (`sslRequired: external`).

Minimal Nginx location block:

```nginx
location / {
    proxy_pass         http://127.0.0.1:8081;
    proxy_set_header   Host              $host;
    proxy_set_header   X-Forwarded-For   $remote_addr;
    proxy_set_header   X-Forwarded-Proto $scheme;
    proxy_set_header   X-Forwarded-Host  $host;
    proxy_set_header   X-Forwarded-Port  $server_port;
}
```

**4. After the first login**

- Create a permanent admin account in the `master` realm and delete the bootstrap admin.
- Enable *Brute force detection* for the `master` realm (*Realm settings* → *Security defenses*); the `sindit` realm has it on from the import, the `master` realm is created by Keycloak with it off.

---

## Useful commands

```bash
# Follow logs
docker compose -f docker-compose.keycloak.yaml logs -f keycloak

# Rebuild image after Dockerfile changes
docker compose --env-file .env -f docker-compose.keycloak.yaml up -d --build keycloak

# Open a shell inside the running container
docker compose -f docker-compose.keycloak.yaml exec keycloak bash
```
