# Operations

Accounts of in-memory authentication (the accounts file, used when `USE_KEYCLOAK` is off; Keycloak's users are managed in Keycloak, see [`keycloak/README.md`](../keycloak/README.md)), the files the backend keeps its workspaces and secrets in, and HashiCorp Vault in Docker. Backup and updates: [install.md](install.md#add-ons).

## Accounts (in-memory authentication)
The image contains no accounts and no development files: the Docker entrypoint copies nothing into `./data_sindit`, and the image does not include `user.json`, the `*.env` files or local vault and workspace files from `src/sindit/environment_and_configuration` (`.dockerignore`). On a new installation the backend creates an empty `./data_sindit/user.json` (mode 0600) on first start, and nobody can log in until you add the first account there (see [Add a user](#add-a-user)) and restart the backend.

- When it starts, the backend removes group and other permissions from an existing account file (this also applies to your [local account file](#local-account) outside Docker). If it may not change the file (for example a read-only mount or another owner), it logs a warning and goes on: restrict the file on the host yourself (`chmod 600`).
- The repository holds no accounts: for a run outside Docker each developer creates their own (see [Local account](#local-account)).
- An account whose `hashed_password` is missing or not a complete bcrypt hash (such as the placeholder of `user.example.json`) cannot log in; when the backend starts it logs a warning with the account's position in the file (not its username).
- **Upgrading a deployment:** a `./data_sindit/user.json` created by an earlier image holds the development accounts the repository used to contain; their passwords are known from the repository's history. Delete them from the file, or give them new passwords, and restart the backend.

## Local account
With in-memory authentication (`USE_KEYCLOAK=False`, the default of `dev_environment_backend.env`), a local run reads its accounts from `src/sindit/environment_and_configuration/user.json`. That file is not in the repository (it is git-ignored): each developer creates their own. Without it the backend stops at startup with an error that names the file and these steps. (After pulling the change that removed the tracked file, git deletes the old file from your checkout; its development accounts had passwords known from the repository and are gone on purpose.)

1. Copy the example into a file only you can read (mode 0600, before any hash is in it): `install -m 600 src/sindit/environment_and_configuration/user.example.json src/sindit/environment_and_configuration/user.json`. (On Windows, copy it and keep the folder private, as for the [vault files](#vault-and-workspace-files).)
2. Make a password hash. The script asks for the password twice without showing it and prints only the hash; the password is never written to a file or to your shell history. It refuses a password longer than 72 bytes (bcrypt would use only the first 72) and a terminal that cannot hide the input:
   ```bash
   uv run python src/sindit/authentication/password_hash.py
   ```
3. In `user.json`, replace `example_user` (the key and `username`), the name and the e-mail with your own, and the `hashed_password` placeholder with the printed hash. Restart the backend.

To use another file, set `USER_PATH` (relative paths are taken from `src/sindit`; with the package's command `sindit`, from its data folder: [The Python package (PyPI)](install.md#the-python-package-pypi)). A missing file at any other path is created empty, as for Docker (see [Add a user](#add-a-user)). Keep `user.json` out of commits: the repository's tests fail when a tracked file contains a bcrypt hash.

## Add a user
With in-memory authentication (`USE_KEYCLOAK=False`), accounts are read from `USER_PATH` when the backend starts: `./data_sindit/user.json` with Docker Compose, `src/sindit/environment_and_configuration/user.json` when run locally (see [Local account](#local-account)). `./setup.sh --accounts` adds the first account of a new Docker installation and restarts the backend. To add one, create a bcrypt hash of its password with the script, which asks for the password without showing it (see [Local account](#local-account)):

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

## Vault and workspace files
With the file vault (`USE_HASHICORP_VAULT` off), secrets are stored in `FSVAULT_PATH` (global) and `<name>_<username><suffix>` next to it (per user); each user's workspaces are stored in `WORKSPACE_PATH`, and the hashes of in-memory authentication's refresh tokens in `refresh_tokens.json` beside it. With Docker Compose these are in `./data_sindit` (`vault.properties`, `vault_<username>.properties`, `workspace.json`, `refresh_tokens.json`).

- The backend writes them atomically: the new content goes to a temporary file `.sindit-<random>.tmp` in the same folder, which is flushed to disk and renamed over the file, so a crash or a full disk leaves the old or the new content, never a torn file. The folder must be writable by the backend. If a file is a symbolic link, the file it points to is replaced and the link is kept. If the rename cannot be flushed to disk (any error other than a file system that cannot sync a folder), the request fails although the new content is already in the file and in use.
- **One backend process per set of files.** Each process keeps the files in memory and writes its whole copy, so two processes or replicas sharing them overwrite each other's changes (the files stay intact, but changes are lost). The backend runs one worker.
- **Mount the folder, not single files.** A file mounted on its own into a container cannot be renamed over: every change to it fails, and the file stays unchanged.
- New files are created readable and writable by their owner only (mode 0600). A file that is readable or writable by others is restricted to its owner when the backend reads it (the global vault and the workspace file at startup, a user's vault when it is first used) and on every write. A file keeps its owner and group when it is replaced. As before, a file the backend may not write is not changed; nor is one whose owner or group the backend cannot keep (another user's file, or a group the backend's user is not in, unless it runs as root): the change fails. Make the backend's user the owner of the files and a member of their group.
- **Windows:** modes, owner and group are set on Linux and other POSIX systems only. On Windows the files are written atomically, but each new file takes the access rules (ACL) of its folder, so a tighter ACL set on a single file is lost on its next write. Before the backend first writes there, give the folder an ACL that only the backend's account (and administrators) can read.
- A file that cannot be read or parsed is reported instead of being treated as empty, which used to drop every user's workspaces on the next save: the global vault and the workspace file stop the backend at startup with an error naming the file ("The workspace registry … cannot be used", "The vault file … cannot be read"); a user's broken vault file makes that user's `/vault` requests fail with 500 "Vault storage error" (the log has the details). The file is left unchanged: repair it or restore it from a backup, then restart. An empty `workspace.json`, or a workspace without a `name` or `uri`, counts as broken; a missing file is created (`{}` for the workspace file).
- **Folder permissions.** With Docker Compose, Docker creates `./data_sindit` on the host (owned by root, mode 0755) before the backend starts, so SINDIT cannot set its mode. On a new installation, create it first with `mkdir -m 700 data_sindit`. The Docker entrypoint creates `/app/data` with mode 0700 only when nothing is mounted there.
- **Upgrading a deployment:** existing files keep their permissions until the backend reads or writes them. Restrict the folder and all its files once: `chmod 700 data_sindit && chmod 600 data_sindit/*.properties data_sindit/*.json`, as the user who owns them (with Docker this is usually root: use `sudo`). After the backend was killed while writing, a left-over `.sindit-*.tmp` file in that folder can hold secrets (mode 0600); delete it.

## HashiCorp Vault in Docker
With Docker Compose and the `vault` profile (the default of new installations, see [Secrets](install.md#secrets-hashicorp-vault-or-the-file-vault)), users' secrets are in the volume `vault_data`, encrypted; `.vault-unseal-key` next to `.env` holds the unseal key (first line) and the root token (second line). Whoever has the file and can reach the running Vault (its port on this machine, or the Compose network) can read and change every secret with the root token; with a copy of the volume as well, the key decrypts it offline. Keep the file from other people as you keep `.env`, and its backups apart from the volume's where you can.

- **Sealed after every start.** The service `vault-unseal` unseals Vault within 5 s of finding it sealed; `./setup.sh start` does too, and `./setup.sh status` says when Vault is sealed or does not answer. `docker compose logs vault-unseal` says when the key did not unseal it (a key file of another Vault). The backend waits for an unsealed Vault when it starts (up to 5 minutes, then it exits and Docker starts it again). To keep Vault sealed (an emergency), stop `vault-unseal` first (`docker compose stop vault-unseal`), then seal it with `vault operator seal` in a shell in its container, with the root token read as in [D1](install.md#d1-everything-with-keycloak), *Without the script*, step 3.4; `./setup.sh start` unseals it again.
- **The backend's token** (`HASHICORP_TOKEN` in `.env`) is renewed by the backend while it runs; after a stop of more than 30 days it has expired, and the backend's secret reads and writes fail: `./setup.sh start` makes a new one and restarts the backend with it.
- **A lost key file** cannot be replaced: the secrets in `vault_data` cannot be read any more. Restore it from a backup; without one, `./setup.sh reset` deletes all data and sets up an empty Vault on the next `./setup.sh`. `setup.sh` refuses to go on when Vault has data but the key file is missing, and when the key file exists but Vault has no data or this Compose project has no Vault volume (the volume was deleted: `docker compose down -v`; or the folder was renamed, which changes the project name). `./setup.sh reset` deletes nothing while the key file does not open this project's Vault.
- **Backup** (everything stopped, `./setup.sh stop`): `.vault-unseal-key` and the volume, with the commands in [Backup and reset](install.md#backup-and-reset). The backup of the volume is encrypted with the key: keep the two in a folder only you can open.
- **Restore** (everything stopped), from a backup folder `$backup` made that way, into this checkout; in a new checkout, create Vault's container and volume first with `docker compose create vault`. This replaces Vault's data:
  ```bash
  install -m 600 "$backup/.vault-unseal-key" .vault-unseal-key &&
  docker run --rm --volumes-from "$(docker compose ps -a -q vault)" -v "$(cd "$backup" && pwd)":/backup \
      alpine sh -c 'rm -rf /vault/file/* && tar -xzf /backup/vault.tar.gz -C /vault/file && chown -R 100:1000 /vault/file' &&
  ./setup.sh start
  ```
  Restore `.env` from the same backup: its `HASHICORP_TOKEN` is a token of that Vault (with another, `./setup.sh start` makes a new one).
