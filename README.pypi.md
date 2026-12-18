# SINDIT backend

SINDIT (SINTEF Digital Twin) is a framework for digital twins: a knowledge graph of your assets, their properties and how they relate, with live values from the systems they come from (MQTT, InfluxDB, PostgreSQL, S3), AI models that compute properties, and sharing through a dataspace (EDC). This package is the backend: a REST API (FastAPI) over a GraphDB knowledge graph, with sign-in through Keycloak or an accounts file. The web interface is the [SINDIT frontend](https://gitlab.sintef.no/sct/sd/sindit/sindit-frontend), not on PyPI.

The package needs Python 3.11 or 3.12 and a GraphDB with the SINDIT repository. It installs the command `sindit`, which starts the backend with its settings from environment variables and its files (accounts, workspaces, the file vault) in a data folder you name:

```bash
python3 -m venv ~/sindit-venv
~/sindit-venv/bin/pip install 'sindit>=2.4.1'
~/sindit-venv/bin/sindit --data-dir ~/sindit-data
```

The steps, from GraphDB to a signed-in user, and the settings: [The Python package (PyPI)](https://github.com/SINTEF-9012/SINDIT20/blob/main/docs/install.md#the-python-package-pypi). Releases before 2.4.1 are older than the security fixes of the 2026-12 review: don't use them.

- [Install options](https://github.com/SINTEF-9012/SINDIT20/blob/main/docs/install.md): Docker Compose (the easiest), from source, this package.
- [Configuration](https://github.com/SINTEF-9012/SINDIT20/blob/main/docs/configuration.md) and [Using the API](https://github.com/SINTEF-9012/SINDIT20/blob/main/docs/api.md).
- [Changelog](https://github.com/SINTEF-9012/SINDIT20/blob/main/CHANGELOG.md), with upgrading notes.
- Source: [GitHub](https://github.com/SINTEF-9012/SINDIT20) (a mirror of the `main` branch) and [SINTEF's GitLab](https://gitlab.sintef.no/sct/sd/sindit/sindit). License: MIT.
