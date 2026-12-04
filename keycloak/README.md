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

If PostgreSQL and Keycloak are not ready within `STARTUP_TIMEOUT` seconds (default 300), or one of them exits during startup, the container stops with an error (and Compose restarts it); once running, it also stops when either process exits.

**3. Access**

| Service | URL |
|---|---|
| Keycloak admin console | http://localhost:8081 |
| Health endpoint | http://localhost:9000/health/ready (management port, published on this host's loopback interface only) |

Log in with `KC_BOOTSTRAP_ADMIN_USERNAME` / `KC_BOOTSTRAP_ADMIN_PASSWORD`. The `sindit` realm has no users: add them in the admin console (realm `sindit` → *Users* → *Add user*, then *Credentials* → *Set password*).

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

Any `.json` realm export placed in `./import/` is automatically imported on the **first** start (`--import-realm` flag); a realm that already exists in the database is left unchanged. Re-importing requires wiping the database volume first.

`import/sindit-realm.json` holds settings only: no users, no realm keys and no client secret.

- **Keys:** Keycloak generates the realm's signing and encryption keys itself.
- **Users:** none; add them in the admin console after the first start.
- **Brute-force detection** is on (temporary lockout after repeated failed logins).

<a id="client-secret"></a>**Client secret.** The `sindit` client is confidential. Its secret in the export is the placeholder `${KEYCLOAK_CLIENT_SECRET}`, which Keycloak fills from the container's environment during the import, so Compose and the entrypoint refuse to start without it. The backend must use the same value as its `KEYCLOAK_CLIENT_SECRET` (see the backend README, *Keycloak with Docker Compose*). The import happens only once: to change the secret later, regenerate it in the admin console (realm `sindit` → *Clients* → `sindit` → *Credentials*) and update the backend and `.env`.

When exporting a realm to update this file, remove `users`, the `org.keycloak.keys.KeyProvider` components and every client secret before committing (`src/tests/test_keycloak_setup.py` checks this).

**Upgrading a deployment** created from an earlier version of this file: its database still holds the realm keys, client secret and accounts of that file, which are public through the repository. The import does not replace them. Rotate them in the admin console: add new key providers for the `sindit` realm and disable and delete the old ones (*Realm settings* → *Keys*), regenerate the `sindit` client secret, and delete the accounts that came from the file. Set `KEYCLOAK_CLIENT_SECRET` in `.env` to the new secret (it is required at every start), and `KC_HOSTNAME` if it was not set. In both realms, enable *Brute force detection* (*Realm settings* → *Security defenses*) and set *Require SSL* back to *external requests* (*Realm settings* → *General*): the old file and the old entrypoint switched it off.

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

Bind HTTP to `127.0.0.1` so that only the reverse proxy reaches Keycloak: Keycloak trusts the proxy's `X-Forwarded-*` headers (`KC_PROXY_HEADERS=xforwarded`), so a client reaching port 8081 directly could claim a private address or HTTPS and skip the HTTPS requirement.

**2. Build and start**

```bash
docker compose --env-file .env -f docker-compose.keycloak.yaml up -d --build
```

**3. Reverse proxy**

Keycloak expects a reverse proxy (Nginx, Traefik, etc.) to terminate TLS and forward requests.
The proxy must send `X-Forwarded-Proto` and `X-Forwarded-Host` headers.
Requests from public addresses must arrive over HTTPS (`sslRequired: external`).

Minimal Nginx location block:

```nginx
location / {
    proxy_pass         http://127.0.0.1:8081;
    proxy_set_header   Host              $host;
    proxy_set_header   X-Forwarded-For   $proxy_add_x_forwarded_for;
    proxy_set_header   X-Forwarded-Proto $scheme;
    proxy_set_header   X-Forwarded-Host  $host;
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
