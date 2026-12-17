"""Secret scanning (plan step B1.7c: BE-80).

The repository's gitleaks configuration (`.gitleaks.toml`, used by the
pre-commit hook) flags a literal token, such as an InfluxDB token in a Telegraf
configuration. The RuuviTag Telegraf demo these checks were written for is gone
(decision 51); the scanner checks stay.

The configuration checks only read files. The configuration exempts nothing (no
allowlist). The gitleaks checks run the hook's
command (`gitleaks protect --staged` with the repository config) on staged
files in a temporary git repository; they need a gitleaks binary, named by
`GITLEAKS_BIN` or found on PATH, and are skipped without one. Their tokens are
random values made by the test.

Secrets are never printed: a failing check names the file and key or the
gitleaks rule only, never the value.
"""

import json
import os
import secrets
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
GITLEAKS_CONFIG = REPO / ".gitleaks.toml"
DEV_ENV = "src/sindit/environment_and_configuration/dev_environment_backend.env"
# A Telegraf output as the removed demo had it; its token is filled in by a test.
TELEGRAF_CONF = "telegraf.d/influxdb.telegraf.conf"
TELEGRAF_OUTPUT = """[[outputs.influxdb_v2]]
  urls = ["http://influxdb:8086"]
  token = "${INFLUX_TOKEN}"
  organization = "example"
  bucket = "example"
"""
# Allowlist keys gitleaks v8 reads; any other key (such as v7's `files`) is
# ignored without a warning.
GITLEAKS_V8_ALLOWLIST_KEYS = {
    "description",
    "paths",
    "regexes",
    "regexTarget",
    "commits",
    "stopwords",
}


# Characters that spell none of gitleaks' stop words: gitleaks does not report a
# secret that contains one (such as "http" or "md5"), so a random token made of
# arbitrary letters would make the scanner checks flaky.
TOKEN_ALPHABET = "bcdfgjkqvyzBCDFGJKQVYZ123456789-_"


def _random_token():
    """A random token of an InfluxDB token's length (88 characters)."""
    return "".join(secrets.choice(TOKEN_ALPHABET) for _ in range(86)) + "=="


def test_gitleaks_config_has_rules():
    config = tomllib.loads(GITLEAKS_CONFIG.read_text())
    uses_default = config.get("extend", {}).get("useDefault") is True
    assert uses_default or config.get("rules"), (
        "a gitleaks config without [extend] useDefault or rules has no rules "
        "and reports nothing"
    )


def _allowlist():
    return tomllib.loads(GITLEAKS_CONFIG.read_text()).get("allowlist", {})


def test_gitleaks_allowlist_exempts_no_file():
    allowlist = _allowlist()
    unknown = set(allowlist) - GITLEAKS_V8_ALLOWLIST_KEYS
    assert not unknown, f"keys gitleaks v8 ignores: {sorted(unknown)}"
    assert not allowlist.get("paths"), "no file may be exempt"
    assert not allowlist.get("commits")
    assert not allowlist.get("stopwords")


def test_gitleaks_has_no_allowlist():
    """Nothing is exempt: the SonarQube badge tokens, the only exception, are gone."""
    allowlist = _allowlist()
    assert not allowlist.get("regexes"), "no secret pattern may be exempt"
    assert not allowlist, "the allowlist should be removed, not left empty"


# --- gitleaks itself, as the pre-commit hook runs it -------------------------


def _gitleaks():
    return os.environ.get("GITLEAKS_BIN") or shutil.which("gitleaks")


needs_gitleaks = pytest.mark.skipif(
    _gitleaks() is None or shutil.which("git") is None,
    reason="gitleaks (GITLEAKS_BIN or PATH) and git are needed",
)


def _scan_staged(tmp_path, files):
    """Stage `files` ({relative path: text}) in a new git repository and run the
    hook's command on them. Returns the findings as (rule, file) pairs."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    git = ["git", "-c", "init.defaultBranch=main", "-C", str(repo)]
    subprocess.run([*git, "init", "-q"], check=True)
    for relative, text in files.items():
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    subprocess.run([*git, "add", "--", *files], check=True)
    report = tmp_path / "gitleaks-report.json"
    result = subprocess.run(
        [
            _gitleaks(),
            "protect",
            "--staged",
            "--redact",
            "--no-banner",
            f"--config={GITLEAKS_CONFIG}",
            f"--source={repo}",
            "--report-format=json",
            f"--report-path={report}",
        ],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert result.returncode in (0, 1), f"gitleaks failed ({result.returncode})"
    findings = json.loads(report.read_text() or "[]")
    pairs = sorted((finding["RuleID"], finding["File"]) for finding in findings)
    assert (result.returncode == 1) == bool(pairs)
    return pairs


@needs_gitleaks
def test_gitleaks_flags_literal_token_in_telegraf_config(tmp_path):
    leaked = TELEGRAF_OUTPUT.replace("${INFLUX_TOKEN}", _random_token())
    findings = _scan_staged(tmp_path, {TELEGRAF_CONF: leaked})
    assert [file for _, file in findings] == [TELEGRAF_CONF]


@needs_gitleaks
def test_gitleaks_passes_top_level_readme(tmp_path):
    findings = _scan_staged(tmp_path, {"README.md": (REPO / "README.md").read_text()})
    assert findings == []


@needs_gitleaks
@pytest.mark.parametrize(
    "path, line",
    [
        ("README.md", 'token = "{token}"\n'),
        (DEV_ENV, "INFLUX_TOKEN={token}\n"),
    ],
)
def test_gitleaks_allowlist_does_not_cover(tmp_path, path, line):
    """A literal token is flagged in files that were exempt before."""
    text = (REPO / path).read_text() + line.format(token=_random_token())
    findings = _scan_staged(tmp_path, {path: text})
    assert [file for _, file in findings] == [path]
