"""The Python package (B11.1, decisions 59 to 61).

The sdist and the wheel hold the code and what a run needs (query templates,
``config.cfg``, the env templates), and none of the local data a run from the
checkout writes into ``environment_and_configuration`` (accounts, workspaces,
refresh tokens, vault files): ``src/sindit/.gitignore`` names those, but
hatchling reads only the top-level ``.gitignore``, so the 2.0.x packages
shipped them. The build runs on a copy of the project with such files added.

The command ``sindit`` (``sindit/cli.py``) starts the backend with its settings
from environment variables and its files in a data folder, never in the
installed package.
"""

import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import textwrap
import tomllib
import zipfile
from pathlib import Path

import pytest

from sindit import cli

REPO = Path(__file__).resolve().parents[2]
PACKAGE = REPO / "src" / "sindit"
CONFIG = "environment_and_configuration"

# Files of a local run, never shipped: the names a run from the checkout
# writes, also where other settings put them (relative paths are taken from
# src/sindit: FSVAULT_PATH=local-vault.properties, a user's vault beside it).
LOCAL_DATA = [
    f"{CONFIG}/user.json",
    f"{CONFIG}/workspace.json",
    f"{CONFIG}/refresh_tokens.json",
    f"{CONFIG}/vault.properties",
    f"{CONFIG}/vault_localtest.properties",
    f"{CONFIG}/alice/vault.properties",
    f"{CONFIG}/.env",
    "local-vault.properties",
    "local-vault_alice.properties",
    "user.json",
    "data/workspace.json",
    "data/refresh_tokens.json",
    "knowledge_graph/queries/notes.txt",
    ".env",
]

SHIPPED_CONFIG = [
    f"{CONFIG}/config.cfg",
    f"{CONFIG}/dev_environment_backend.env",
    f"{CONFIG}/docker_environment_backend.env",
    f"{CONFIG}/user.example.json",
]

# Paths inside the package (wheel: sindit/<path>; sdist: src/sindit/<path>).
ALLOWED_IN_PACKAGE = [
    re.compile(r"(?:[\w]+/)*[\w]+\.py"),
    re.compile(r"knowledge_graph/queries/[\w]+\.sparql"),
    re.compile(r"connectors/README\.md"),
    *(re.compile(re.escape(path)) for path in SHIPPED_CONFIG),
]


def _version():
    return tomllib.loads((REPO / "pyproject.toml").read_text())["project"]["version"]


def _allowed_in_package(path: str) -> bool:
    return any(pattern.fullmatch(path) for pattern in ALLOWED_IN_PACKAGE)


def _project_copy(root: Path) -> Path:
    """The files a build reads, without local data of this checkout, plus a
    decoy of every local data file."""
    project = root / "project"
    project.mkdir()
    for name in ("pyproject.toml", "README.pypi.md", "LICENSE", ".gitignore"):
        shutil.copy2(REPO / name, project / name)
    shutil.copytree(
        PACKAGE,
        project / "src" / "sindit",
        ignore=shutil.ignore_patterns(
            "__pycache__",
            "*.properties",
            "user.json",
            "workspace.json",
            "refresh_tokens.json",
            ".env",
        ),
    )
    (project / "src" / "tests").mkdir()
    (project / "src" / "tests" / "test_decoy.py").write_text("")
    for path in LOCAL_DATA:
        decoy = project / "src" / "sindit" / path
        decoy.parent.mkdir(parents=True, exist_ok=True)
        decoy.write_text("local data, not to ship\n")
    return project


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not installed")
    root = tmp_path_factory.mktemp("package")
    project = _project_copy(root)
    out = root / "dist"
    # The sdist, then the wheel from the sdist (uv build's default): the sdist
    # must hold everything the wheel needs.
    result = subprocess.run(
        [uv, "build", "--quiet", "--out-dir", str(out), str(project)],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stderr[-3000:]
    version = _version()
    wheel = out / f"sindit-{version}-py3-none-any.whl"
    sdist = out / f"sindit-{version}.tar.gz"
    with zipfile.ZipFile(wheel) as archive:
        wheel_files = archive.namelist()
        entry_points = archive.read(
            f"sindit-{version}.dist-info/entry_points.txt"
        ).decode()
        metadata = archive.read(f"sindit-{version}.dist-info/METADATA").decode()
    with tarfile.open(sdist) as archive:
        sdist_files = [m.name for m in archive.getmembers() if m.isfile()]
    return {
        "project": project,
        "wheel": wheel_files,
        "sdist": sdist_files,
        "entry_points": entry_points,
        "metadata": metadata,
        "version": version,
    }


def _tracked_by_the_build(project: Path) -> list[str]:
    """Code and query templates of the copied package, relative to it."""
    package = project / "src" / "sindit"
    return sorted(
        str(path.relative_to(package))
        for pattern in ("**/*.py", "knowledge_graph/queries/*.sparql")
        for path in package.glob(pattern)
        if "__pycache__" not in path.parts
    )


def test_the_wheel_holds_only_allowed_files(built):
    dist_info = f"sindit-{built['version']}.dist-info/"
    unexpected = [
        name
        for name in built["wheel"]
        if not (
            name.startswith("sindit/") and _allowed_in_package(name[len("sindit/") :])
        )
        and name
        not in {
            dist_info + "METADATA",
            dist_info + "WHEEL",
            dist_info + "RECORD",
            dist_info + "entry_points.txt",
            dist_info + "licenses/LICENSE",
        }
    ]
    assert unexpected == []


def test_the_sdist_holds_only_allowed_files(built):
    top = f"sindit-{built['version']}/"
    assert all(name.startswith(top) for name in built["sdist"])
    names = [name[len(top) :] for name in built["sdist"]]
    unexpected = [
        name
        for name in names
        if not (
            name.startswith("src/sindit/")
            and _allowed_in_package(name[len("src/sindit/") :])
        )
        and name
        not in {"PKG-INFO", "pyproject.toml", "LICENSE", "README.pypi.md", ".gitignore"}
    ]
    assert unexpected == []


@pytest.mark.parametrize("path", LOCAL_DATA)
def test_no_local_data_is_shipped(built, path):
    assert f"sindit/{path}" not in built["wheel"]
    assert f"sindit-{built['version']}/src/sindit/{path}" not in built["sdist"]


def test_no_tests_are_shipped(built):
    assert not [n for n in built["wheel"] + built["sdist"] if "/tests/" in n]


def test_the_package_holds_what_a_run_needs(built):
    needed = _tracked_by_the_build(built["project"]) + SHIPPED_CONFIG
    assert "knowledge_graph/queries/load_node.sparql" in needed
    top = f"sindit-{built['version']}/src/sindit/"
    assert [p for p in needed if f"sindit/{p}" not in built["wheel"]] == []
    assert [p for p in needed if top + p not in built["sdist"]] == []


def test_the_wheel_installs_the_command_sindit(built):
    assert re.search(r"(?m)^sindit = sindit\.cli:main$", built["entry_points"])


def test_the_long_description_is_the_pypi_readme(built):
    readme = (REPO / "README.pypi.md").read_text()
    assert readme.strip() in built["metadata"]
    # PyPI shows no file of the repository: every link is absolute.
    links = re.findall(r"\]\(([^)]+)\)", readme)
    assert links
    assert [link for link in links if not link.startswith("https://")] == []


# --- The command sindit --------------------------------------------------------


def test_the_files_default_to_the_data_folder(tmp_path):
    environ = {}
    cli.configure(str(tmp_path / "data"), environ)

    data = tmp_path / "data"
    assert environ["USER_PATH"] == str(data / "user.json")
    assert environ["WORKSPACE_PATH"] == str(data / "workspace.json")
    assert environ["FSVAULT_PATH"] == str(data / "vault.properties")
    assert stat.S_IMODE(data.stat().st_mode) & 0o077 == 0


def test_relative_paths_are_taken_from_the_data_folder(tmp_path):
    environ = {"USER_PATH": "accounts/users.json", "FSVAULT_PATH": "/srv/vault.p"}
    cli.configure(str(tmp_path), environ)

    assert environ["USER_PATH"] == str(tmp_path / "accounts" / "users.json")
    assert environ["FSVAULT_PATH"] == "/srv/vault.p"
    assert environ["WORKSPACE_PATH"] == str(tmp_path / "workspace.json")


def test_without_a_data_folder_every_file_needs_an_absolute_path(tmp_path):
    with pytest.raises(cli.NoDataFolder, match="WORKSPACE_PATH"):
        cli.configure(None, {"USER_PATH": "/a/user.json", "FSVAULT_PATH": "/a/v"})

    environ = {
        "USER_PATH": "/a/user.json",
        "WORKSPACE_PATH": "/a/workspace.json",
        "FSVAULT_PATH": "/a/vault.properties",
    }
    cli.configure(None, environ)
    assert environ["WORKSPACE_PATH"] == "/a/workspace.json"


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes")
@pytest.mark.parametrize("mode", [0o770, 0o707, 0o777])
def test_a_data_folder_others_can_write_to_is_refused(tmp_path, mode):
    data = tmp_path / "data"
    data.mkdir()
    data.chmod(mode)

    with pytest.raises(cli.UnsafeDataFolder):
        cli.configure(str(data), {})


@pytest.mark.skipif(os.name != "posix", reason="POSIX owners")
def test_a_data_folder_of_another_user_is_refused(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    monkeypatch.setattr(cli.os, "geteuid", lambda: data.stat().st_uid + 1)

    with pytest.raises(cli.UnsafeDataFolder):
        cli.configure(str(data), {})


def test_an_existing_private_data_folder_is_used(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    data.chmod(0o750)
    environ = {}

    cli.configure(str(data), environ)

    assert environ["USER_PATH"] == str(data / "user.json")


def test_the_defaults_leave_set_variables_alone(tmp_path):
    environ = {"FAST_API_HOST": "0.0.0.0", "GRAPHDB_HOST": "graphdb.example"}
    cli.configure(str(tmp_path), environ)

    assert environ["FAST_API_HOST"] == "0.0.0.0"
    assert environ["GRAPHDB_HOST"] == "graphdb.example"
    assert environ["FAST_API_PORT"] == "9017"
    assert environ["GRPAPHDB_REPOSITORY"] == "SINDIT"
    assert environ["LOG_LEVEL"] == "INFO"
    # Keycloak needs only USE_KEYCLOAK, its URL and the client secret.
    assert environ["KEYCLOAK_REALM"] == environ["KEYCLOAK_CLIENT_ID"] == "sindit"


def test_the_command_refuses_to_start_without_a_data_folder(monkeypatch, capsys):
    for key in [cli.DATA_DIR_VARIABLE, *cli.DATA_FILES]:
        monkeypatch.delenv(key, raising=False)
    started = []
    monkeypatch.setattr("sindit.run_sindit.serve", lambda: started.append(True))

    assert cli.main([]) == cli.USAGE_ERROR
    assert started == []
    assert "--data-dir" in capsys.readouterr().err


def test_the_command_starts_with_the_data_folder_of_the_environment(
    monkeypatch, tmp_path
):
    for key in [*cli.DATA_FILES, *cli.DEFAULTS]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(cli.DATA_DIR_VARIABLE, str(tmp_path))
    started = []
    monkeypatch.setattr(
        "sindit.run_sindit.serve", lambda: started.append(os.environ["USER_PATH"])
    )

    assert cli.main([]) == 0
    assert started == [str(tmp_path / "user.json")]


def test_starting_through_the_command_loads_no_checkout_settings(tmp_path):
    """Importing run_sindit (as the command does) reads no
    dev_environment_backend.env: its paths are inside the package."""
    code = textwrap.dedent(
        """
        import os
        import sindit.run_sindit
        print("GRAPHDB_HOST" in os.environ, "USER_PATH" in os.environ)
        """
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("GRAPHDB_HOST", "USER_PATH", "DOCKER_ENV")
    }
    env["PYTHONPATH"] = str(PACKAGE.parent)
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.split() == ["False", "False"]
