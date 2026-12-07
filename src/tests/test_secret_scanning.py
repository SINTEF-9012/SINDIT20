"""Secret scanning and the RuuviTag Telegraf demo (plan step B1.7c: BE-80).

The Telegraf configurations read their InfluxDB tokens from the environment,
and the repository's gitleaks configuration (`.gitleaks.toml`, used by the
pre-commit hook) flags a literal token in them.

The configuration checks only read files. The allowlist exempts no file, only
the SonarQube badge links in the top-level README. The gitleaks checks run the hook's
command (`gitleaks protect --staged` with the repository config) on staged
files in a temporary git repository; they need a gitleaks binary, named by
`GITLEAKS_BIN` or found on PATH, and are skipped without one. Their tokens are
random values made by the test.

Secrets are never printed: a failing check names the file and key or the
gitleaks rule only, never the value.
"""

import json
import os
import re
import secrets
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
GITLEAKS_CONFIG = REPO / ".gitleaks.toml"
TELEGRAF_DIR = REPO / "ruuvitag" / "telegraf.d"
TOYFACTORY_CONF = "ruuvitag/telegraf.d/toyfactory.telegraf.conf"
DEV_ENV = "src/sindit/environment_and_configuration/dev_environment_backend.env"
# A SonarQube project badge token in a badge link (read-only, public by design).
SONAR_BADGE_TOKEN = re.compile(
    r"/api/project_badges/measure\?[^\"]*token=(sqb_[0-9a-z]+)"
)

# Keys in a Telegraf configuration that hold a credential.
CREDENTIAL_KEY = re.compile(r"token|password|secret", re.IGNORECASE)
# `$VAR` or `${VAR}`, which Telegraf replaces from the environment.
ENV_REFERENCE = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[A-Za-z_][A-Za-z0-9_]*\})")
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


def _credential_values(node, where=""):
    """(place, value) of every credential-like key in a parsed TOML document."""
    if isinstance(node, dict):
        for key, value in node.items():
            place = f"{where}.{key}" if where else key
            if CREDENTIAL_KEY.search(key) and not isinstance(value, (dict, list)):
                yield place, value
            else:
                yield from _credential_values(value, place)
    elif isinstance(node, list):
        for index, item in enumerate(node):
            yield from _credential_values(item, f"{where}[{index}]")


def test_telegraf_configs_take_credentials_from_environment():
    configs = sorted(TELEGRAF_DIR.glob("*.conf"))
    assert configs, "no Telegraf configuration found"
    literal = []
    seen = 0
    for path in configs:
        document = tomllib.loads(path.read_text())
        for place, value in _credential_values(document):
            seen += 1
            if not (isinstance(value, str) and ENV_REFERENCE.fullmatch(value)):
                literal.append(f"{path.relative_to(REPO)}: {place}")
    assert seen, "no credential keys found; the check would pass vacuously"
    assert not literal, f"literal credentials (use $VAR or ${{VAR}}): {literal}"


def test_toyfactory_token_is_influx_token_variable():
    document = tomllib.loads((REPO / TOYFACTORY_CONF).read_text())
    outputs = document["outputs"]["influxdb_v2"]
    # Compare without the value, so a literal token is never printed.
    matches = [output.get("token") == "${INFLUX_TOKEN}" for output in outputs]
    assert matches == [True]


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


def test_gitleaks_allowlist_covers_only_badge_tokens():
    # Every check computes a boolean first, so a failure prints no README line
    # and no token.
    allowlist = _allowlist()
    target_is_secret = allowlist.get("regexTarget", "") in ("", "secret")
    assert target_is_secret, "patterns must match the found secret, not its line"
    patterns = [re.compile(pattern) for pattern in allowlist.get("regexes", [])]
    one_pattern = len(patterns) == 1
    assert one_pattern, "expected exactly one allowlist pattern"
    badge_tokens = SONAR_BADGE_TOKEN.findall((REPO / "README.md").read_text())
    has_badges = bool(badge_tokens)
    assert has_badges, "the README's badge links are gone; drop the exception"
    all_badges_match = all(patterns[0].search(token) for token in badge_tokens)
    assert all_badges_match, "the pattern does not match the README's badge tokens"
    others = (
        _random_token(),
        "sqb_" + secrets.token_hex(20) + "x",
        "squ_" + secrets.token_hex(20),
        "prefix_sqb_" + secrets.token_hex(20),
    )
    covers_other = any(patterns[0].search(token) for token in others)
    assert not covers_other, "the exception covers a token that is not a badge token"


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
    committed = (REPO / TOYFACTORY_CONF).read_text()
    has_placeholder = "${INFLUX_TOKEN}" in committed
    assert has_placeholder, f"{TOYFACTORY_CONF} has no ${{INFLUX_TOKEN}}"
    leaked = committed.replace("${INFLUX_TOKEN}", _random_token())
    findings = _scan_staged(tmp_path, {TOYFACTORY_CONF: leaked})
    assert [file for _, file in findings] == [TOYFACTORY_CONF]


@needs_gitleaks
def test_gitleaks_passes_committed_ruuvitag_files(tmp_path):
    tracked = subprocess.run(
        ["git", "-C", str(REPO), "ls-files", "-z", "--", "ruuvitag"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\0")
    paths = [path for path in tracked if path]
    assert TOYFACTORY_CONF in paths
    files = {path: (REPO / path).read_text() for path in paths}
    findings = _scan_staged(tmp_path, files)
    assert findings == []


@needs_gitleaks
def test_gitleaks_passes_top_level_readme(tmp_path):
    findings = _scan_staged(tmp_path, {"README.md": (REPO / "README.md").read_text()})
    assert findings == []


@needs_gitleaks
@pytest.mark.parametrize(
    "path, line",
    [
        ("README.md", 'token = "{token}"\n'),
        ("ruuvitag/README.md", 'token = "{token}"\n'),
        (DEV_ENV, "INFLUX_TOKEN={token}\n"),
    ],
)
def test_gitleaks_allowlist_does_not_cover(tmp_path, path, line):
    """A literal token is flagged in files that were exempt before."""
    text = (REPO / path).read_text() + line.format(token=_random_token())
    findings = _scan_staged(tmp_path, {path: text})
    assert [file for _, file in findings] == [path]


@needs_gitleaks
def test_gitleaks_flags_token_on_a_badge_line(tmp_path):
    """The badge exception covers the badge token only, not its line."""
    badge = (
        '<img src="https://kubikk-ekkolodd.sintef.cloud/api/project_badges/'
        f'measure?project=SINDIT&metric=coverage&token=sqb_{secrets.token_hex(20)}"'
    )
    alone = _scan_staged(tmp_path / "alone", {"README.md": badge + ">\n"})
    assert alone == []
    shared = badge + f' data-token="{_random_token()}">\n'
    findings = _scan_staged(tmp_path / "shared", {"README.md": shared})
    assert [file for _, file in findings] == ["README.md"]
