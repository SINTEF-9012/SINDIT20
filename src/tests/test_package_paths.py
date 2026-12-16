"""Files shipped in the package are found from any working directory.

Before this fix, the SPARQL query templates (``knowledge_graph/queries``) and
``config.cfg`` were opened by paths relative to the working directory, so a
backend started from the repository root (``python src/sindit/run_sindit.py``,
as docs/install.md says) answered 500 (``FileNotFoundError``) on every graph query,
and the configuration was empty. Only a start in ``src/sindit`` (the Docker
image's working directory) worked.
"""

import os
import subprocess
import sys
from pathlib import Path

import sindit.knowledge_graph.kg_connector as kg_connector_module
from sindit.knowledge_graph.kg_connector import SINDITKGConnector

PACKAGE_DIR = Path(kg_connector_module.__file__).resolve().parents[1]


class RecordingKG:
    """Stands in for GraphDB: records the queries and answers no rows."""

    def __init__(self, csv="g\n"):
        self.queries = []
        self.csv = csv

    def graph_query(self, query, accept_content):
        self.queries.append(query)
        return self.csv


def test_every_query_file_is_read_from_another_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    query_files = {
        name: value
        for name, value in vars(kg_connector_module).items()
        if name.endswith("_query_file")
    }
    assert query_files
    for name, path in query_files.items():
        assert kg_connector_module._read_query(path).strip(), name
    # every template in the folder has a constant
    queries = PACKAGE_DIR / "knowledge_graph" / "queries"
    shipped = {p.name for p in queries.glob("*.sparql")}
    assert shipped <= {Path(path).name for path in query_files.values()}


def test_connector_queries_from_another_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    service = RecordingKG("g\nhttp://sindit.sintef.no/2.0#workspace-a\n")
    connector = SINDITKGConnector(service)

    assert connector.get_graph_uris() == ["http://sindit.sintef.no/2.0#workspace-a"]
    service.csv = "unit\n"
    assert connector.get_all_units() == []
    assert len(service.queries) == 2


def test_config_is_read_from_another_directory(tmp_path):
    env = dict(os.environ, PYTHONPATH=str(PACKAGE_DIR.parent))
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from sindit.util.environment_and_configuration import "
            "ConfigGroups, get_configuration;"
            "print(get_configuration(ConfigGroups.GENERIC, 'sindit_version'))",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip()


def test_shipped_config_path_is_absolute():
    from sindit.util import environment_and_configuration as env_config

    assert os.path.isabs(env_config.PATH_TO_CONFIG)
    assert Path(env_config.PATH_TO_CONFIG) == (
        PACKAGE_DIR / "environment_and_configuration" / "config.cfg"
    )
