"""Builds from the lockfile; tests on tags (plan step B4.4: BE-67).

These tests read the committed build files (pyproject.toml, uv.lock, the
Dockerfile and .gitlab-ci.yml); they need neither Docker nor GitLab. CI's
`uv sync --locked` checks the whole lock against pyproject.toml; here only what
can be read without resolving.
"""

import re
import shlex
import tomllib
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
PYPROJECT = REPO / "pyproject.toml"
LOCK = REPO / "uv.lock"
DOCKERFILE = REPO / "Dockerfile"
GITLAB_CI = REPO / ".gitlab-ci.yml"


def _project():
    return tomllib.loads(PYPROJECT.read_text())["project"]


def _ci():
    return yaml.safe_load(GITLAB_CI.read_text())


def _job(ci, name):
    """The job with its `extends` templates merged in (top-level keys)."""
    job = ci[name]
    extends = job.get("extends", [])
    if isinstance(extends, str):
        extends = [extends]
    merged = {}
    for template in extends:
        merged.update(_job(ci, template))
    merged.update({k: v for k, v in job.items() if k != "extends"})
    return merged


def _commands(job):
    lines = []
    for key in ("before_script", "script"):
        value = job.get(key, [])
        lines.extend([value] if isinstance(value, str) else value)
    return lines


def _is_locked_sync(command):
    words = shlex.split(command)
    # --locked, not --frozen: --frozen installs a stale lock without a word.
    return words[:2] == ["uv", "sync"] and "--locked" in words


def _unlocked_install(command):
    """An install that resolves pyproject.toml's ranges instead of uv.lock."""
    return bool(
        re.search(r"\buv pip install\b", command)
        or re.search(r"\bpip install\b.*\s(-e|--editable)\b", command)
    )


# --- The lock matches pyproject.toml -----------------------------------------


def test_lock_records_the_project_version():
    project = _project()
    lock = tomllib.loads(LOCK.read_text())
    locked = [p for p in lock["package"] if p["name"] == project["name"]]
    assert len(locked) == 1
    assert locked[0]["version"] == project["version"]


# --- The Docker image installs uv.lock's versions -----------------------------


def _dockerfile_instructions():
    """Instructions of the Dockerfile, continuation lines joined."""
    text = re.sub(r"\\\n", " ", DOCKERFILE.read_text())
    return [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def test_dockerfile_copies_the_lock():
    copies = [i for i in _dockerfile_instructions() if i.startswith("COPY ")]
    assert any("uv.lock" in shlex.split(c)[1:-1] for c in copies)


def test_dockerfile_installs_from_the_lock():
    runs = [i[4:] for i in _dockerfile_instructions() if i.startswith("RUN ")]
    commands = [c.strip() for r in runs for c in r.split("&&")]
    assert any(_is_locked_sync(c) for c in commands)
    assert not [c for c in commands if _unlocked_install(c)]


# --- CI tests what uv.lock pins ------------------------------------------------


def test_ci_test_jobs_install_from_the_lock():
    ci = _ci()
    test_jobs = [
        name
        for name, job in ci.items()
        if isinstance(job, dict)
        and not name.startswith(".")
        and any("pytest" in c for c in _commands(_job(ci, name)))
    ]
    assert {"pytest", "coverage"} <= set(test_jobs)
    for name in test_jobs:
        commands = _commands(_job(ci, name))
        assert any(_is_locked_sync(c) for c in commands), name
        assert not [c for c in commands if _unlocked_install(c)], name


# --- One pinned uv version (decision 29) ---------------------------------------


def _uv_pins(commands):
    return [
        m[1]
        for c in commands
        for m in [re.search(r"\bpip install\b.*\buv(\S*)", c)]
        if m
    ]


def test_uv_is_pinned_to_one_version_in_docker_and_ci():
    runs = [i[4:] for i in _dockerfile_instructions() if i.startswith("RUN ")]
    docker = _uv_pins([c.strip() for r in runs for c in r.split("&&")])
    ci = _ci()
    ci_pins = _uv_pins(_commands(_job(ci, "pytest"))) + _uv_pins(
        _commands(_job(ci, "coverage"))
    )
    pins = docker + ci_pins
    assert docker and ci_pins
    assert all(re.fullmatch(r"==\d+(\.\d+)*", pin) for pin in pins), pins
    assert len(set(pins)) == 1, pins


# --- Tag pipelines run the tests before the images are built -----------------


def _condition(expression, env):
    """The subset of GitLab's `rules: if` syntax that .gitlab-ci.yml uses."""
    result = True
    for part in expression.split("&&"):
        part = part.strip()
        if m := re.fullmatch(r"\$(\w+)", part):
            value = bool(env.get(m[1]))
        elif m := re.fullmatch(r'\$(\w+)\s*==\s*(?:\$(\w+)|"([^"]*)")', part):
            other = env.get(m[2]) if m[2] else m[3]
            value = env.get(m[1]) == other
        elif m := re.fullmatch(r"\$(\w+)\s*=~\s*/(.*)/", part):
            value = bool(re.search(m[2], env.get(m[1]) or ""))
        else:
            raise AssertionError(f"unsupported rule condition: {part}")
        result = result and value
    return result


def _runs(job, env):
    """Whether the job is in a pipeline with these variables, and its `when`."""
    for rule in job.get("rules", [{}]):
        if "if" not in rule or _condition(rule["if"], env):
            when = rule.get("when", "on_success")
            return when != "never", when
    return False, None


def _tag_env(tag):
    return {"CI_COMMIT_TAG": tag, "CI_PIPELINE_SOURCE": "push"}


@pytest.mark.parametrize("tag", ["v2.1.2", "graphdb-2.1.2", "keycloak-1.0.0"])
def test_tag_pipelines_run_the_tests_before_the_builds(tag):
    ci = _ci()
    stages = ci["stages"]
    pytest_job = _job(ci, "pytest")
    runs, when = _runs(pytest_job, _tag_env(tag))
    assert runs and when == "on_success"
    # A failing test must stop the builds.
    assert not pytest_job.get("allow_failure", False)

    builds = [
        name
        for name, job in ci.items()
        if isinstance(job, dict)
        and job.get("stage") == "build"
        and name.startswith("docker-build")
        and _runs(_job(ci, name), _tag_env(tag))[0]
    ]
    assert builds, tag
    for name in builds:
        build = _job(ci, name)
        assert stages.index(build["stage"]) > stages.index(pytest_job["stage"])
        assert _runs(build, _tag_env(tag))[1] == "on_success", name
        # `needs` would start the build without waiting for the test stage.
        assert "pytest" in build.get("needs", ["pytest"]), name


def test_branch_and_merge_request_pipelines_still_run_the_tests():
    ci = _ci()
    for name in ("pytest", "coverage"):
        job = _job(ci, name)
        assert _runs(
            job,
            {
                "CI_DEFAULT_BRANCH": "main",
                "CI_PIPELINE_SOURCE": "merge_request_event",
            },
        )[0]
        assert _runs(
            job,
            {
                "CI_COMMIT_BRANCH": "main",
                "CI_DEFAULT_BRANCH": "main",
                "CI_PIPELINE_SOURCE": "push",
            },
        )[0]
        assert _runs(
            job, {"CI_COMMIT_BRANCH": "develop", "CI_PIPELINE_SOURCE": "push"}
        )[0]


# --- shellcheck runs in CI (B9.7) ----------------------------------------------


def test_ci_runs_shellcheck_on_the_shell_scripts_outside_tags():
    ci = _ci()
    job = _job(ci, "shellcheck")
    assert job["stage"] == "test"
    # Pinned: `latest` or `stable` would change the checks under a commit.
    assert re.fullmatch(r"koalaman/shellcheck-alpine:v\d+\.\d+\.\d+", job["image"])
    # The options test_setup_script.py's shellcheck test uses: none.
    assert _commands(job) == ["shellcheck setup.sh scripts/*.sh"]
    assert not job.get("allow_failure", False)
    for env in (
        {"CI_DEFAULT_BRANCH": "main", "CI_PIPELINE_SOURCE": "merge_request_event"},
        {"CI_COMMIT_BRANCH": "develop", "CI_PIPELINE_SOURCE": "push"},
        {
            "CI_COMMIT_BRANCH": "main",
            "CI_DEFAULT_BRANCH": "main",
            "CI_PIPELINE_SOURCE": "push",
        },
    ):
        assert _runs(job, env)[0], env
    # No image the tag pipelines build contains the scripts.
    assert not _runs(job, _tag_env("v2.1.2"))[0]


# --- The package with the newest allowed versions (B11.2) ----------------------


def test_ci_tests_the_package_with_the_newest_allowed_versions():
    """pip installs the newest versions pyproject.toml allows, not uv.lock's:
    a job installs the built wheel that way and starts it, outside tags."""
    ci = _ci()
    job = _job(ci, "newest-dependencies")
    assert job["stage"] == "test"
    commands = _commands(job)
    # The test runs from the locked environment; the wheel gets its own.
    assert any(_is_locked_sync(c) for c in commands)
    assert any(
        "pytest" in c and "-m slow" in c and "test_newest_dependencies.py" in c
        for c in commands
    )
    assert not job.get("allow_failure", False)
    for env in (
        {"CI_DEFAULT_BRANCH": "main", "CI_PIPELINE_SOURCE": "merge_request_event"},
        {"CI_COMMIT_BRANCH": "develop", "CI_PIPELINE_SOURCE": "push"},
    ):
        assert _runs(job, env)[0], env
    assert not _runs(job, _tag_env("v2.4.1"))[0]
