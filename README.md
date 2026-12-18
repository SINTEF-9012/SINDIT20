<div align="center">
    <img src="https://img.shields.io/badge/code%20style-black-black" alt="Code Style Black">
    <img src="https://img.shields.io/badge/python-3.11-blue" alt="Python Version">
</div>

<div align="center">
    <img src="https://raw.githubusercontent.com/SINTEF-9012/SINDIT20/refs/heads/main/src/sindit/docs/img/sindit_logo.png" alt="SINDIT Logo" width="350">
</div>

SINDIT (SINTEF Digital Twin) is a framework for digital twins: a knowledge graph of your assets, their properties and how they relate, with live values from the systems they come from (MQTT, InfluxDB, PostgreSQL, S3), AI models that compute properties, and sharing through a dataspace (EDC). This repository is the backend: a REST API (FastAPI) over a GraphDB knowledge graph, with sign-in through Keycloak or an accounts file. The web interface is the [SINDIT frontend](https://gitlab.sintef.no/sct/sd/sindit/sindit-frontend), a repository of its own; this one starts both.

## Quick start
With Docker (Compose 2.20 or later; on Windows in WSL 2) and git:

1. Clone both repositories side by side:
   ```bash
   git clone https://gitlab.sintef.no/sct/sd/sindit/sindit.git sindit
   git clone https://gitlab.sintef.no/sct/sd/sindit/sindit-frontend.git sindit-frontend
   cd sindit
   ```
2. Set up and start; the first time takes several minutes, then it asks for the first user (the password twice, not shown):
   ```bash
   ./setup.sh
   ```
3. Open the URL it prints, `http://localhost:5173`, and sign in with that user: click *Sign in* at the top right to open the sign-in form. Keycloak's account page (*Manage Account*, to change the password) asks for the username and password again: it has a sign-in of its own.

`./setup.sh stop`, `start`, `status` and `reset` manage it later; [D1](docs/install.md#d1-everything-with-keycloak) has the details and the same steps without the script. Some data to try: [Load demo data](docs/install.md#load-demo-data).

## Install options
The quick start is D1. Every option has numbered steps in [docs/install.md](docs/install.md); the [add-ons](docs/install.md#add-ons) (secrets: HashiCorp Vault, the Docker default, or the file vault; a dataspace, a server, private networks, updates, backup) apply to any of them.

| Option | What runs where | Sign-in | When to choose it |
|---|---|---|---|
| [D1 Everything, with Keycloak](docs/install.md#d1-everything-with-keycloak): `./setup.sh` | GraphDB, Vault, Keycloak, backend and frontend in Docker | Keycloak in Docker | the default: trying SINDIT, or one machine for a team |
| [D2 Everything, without Keycloak](docs/install.md#d2-everything-without-keycloak): `./setup.sh --accounts` | GraphDB, Vault, backend and frontend in Docker | accounts file | a few users, no Keycloak to run |
| [D3 Everything, with your own Keycloak](docs/install.md#d3-everything-with-your-own-keycloak): `./setup.sh --keycloak-url <url>` | GraphDB, Vault, backend and frontend in Docker; Keycloak elsewhere | your Keycloak | your organisation already runs Keycloak |
| [D4 Backend only](docs/install.md#d4-backend-only): `./setup.sh --no-frontend` | GraphDB, Vault and backend (and Keycloak) in Docker | any of the above | API use, or a frontend run from source |
| [D5 Services in Docker, code from source](docs/install.md#d5-services-in-docker-code-from-source): `./setup.sh --services-only` | GraphDB, Vault and Keycloak in Docker; backend (uv) and frontend (npm) from the checkouts | Keycloak in Docker | developing SINDIT |
| [D6 Frontend only, in Docker](docs/install.md#d6-frontend-only-in-docker) | the frontend in Docker, from its own checkout | the backend's | a frontend against a backend its container reaches (a server, L1 or L2 on this machine; not D4 on this machine, whose API port is on the loopback) |
| [L1 Everything local, without Keycloak](docs/install.md#l1-everything-local-without-keycloak) | GraphDB from its distribution, backend (uv) and frontend (npm), no Docker | accounts file | no Docker available |
| [L2 Everything local, with your own Keycloak](docs/install.md#l2-everything-local-with-your-own-keycloak) | as L1; Keycloak elsewhere | your Keycloak | no Docker, with Keycloak |
| [Python package (PyPI)](docs/install.md#the-python-package-pypi): `pip install 'sindit>=2.4.1'`, then `sindit` | the backend from PyPI in a virtual environment; GraphDB from its distribution or Docker; frontend (npm) from its checkout | accounts file or your Keycloak | the backend without a checkout of this repository |

## Development
Install the dependency versions pinned in `uv.lock`, with the test tools (the Docker image and CI install the same, with `uv sync --locked`, and fail when `uv.lock` does not match `pyproject.toml`), and run the tests that need no services:
```bash
uv sync --locked --extra test
uv run --extra test pytest -m "not slow and not gitlab_exempt"
```
Tests marked `slow` take long, and `gitlab_exempt` ones need services such as GraphDB or Keycloak (they don't run in CI). Coverage: `uv run --extra test coverage run -m pytest -m "not slow and not gitlab_exempt"`, then `uv run --extra test coverage report`.

After changing the dependencies or the version in `pyproject.toml`, run `uv lock` and commit `uv.lock` with it. The Docker image and CI also pin uv itself (`pip install uv==<version>` in the `Dockerfile` and in the `.locked-install` template of `.gitlab-ci.yml`); upgrade it in both places in one change.

The pre-commit hooks (black, flake8, gitleaks, gitlint for Conventional Commits titles, YAML and JSON checks) run in CI too, and so does shellcheck on `setup.sh` and `scripts/*.sh` (the `shellcheck` job; the test that runs it is skipped where shellcheck is not installed); install them once with `uvx pre-commit install --hook-type pre-commit --hook-type commit-msg`. A running backend for development: [D5](docs/install.md#d5-services-in-docker-code-from-source) or [L1](docs/install.md#l1-everything-local-without-keycloak). [AGENTS.md](AGENTS.md) describes the code's structure and conventions.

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

## Documentation
- [Install](docs/install.md): every install option and the add-ons.
- [Configuration](docs/configuration.md): GraphDB's port and connection, browser origins and reverse proxies, outbound destinations, Keycloak in Docker Compose.
- [Using the API](docs/api.md): authentication and tokens, workspaces, secrets, dataspace offers, connections and properties, nodes; the API's own reference is at `/docs` of a running backend.
- [Operations](docs/operations.md): accounts, the vault and workspace files.
- [Keycloak](keycloak/README.md): the Keycloak image, its realm import and production deployment.
- [Connectors](src/sindit/connectors/README.md): using the connector classes from Python.
- [CHANGELOG.md](CHANGELOG.md): changes, with upgrading notes.
- [License](LICENSE) (MIT).
