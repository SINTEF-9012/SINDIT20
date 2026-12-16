"""Relative links and anchors in the repository's Markdown files resolve (B9.4).

README.md is short and points into docs/, CHANGELOG.md and keycloak/README.md,
so a moved or renamed section must not leave a link behind. Every tracked
``*.md`` file is read; a link that is not a URL (``http:``, ``mailto:`` ...)
must name an existing file, and its ``#anchor`` a heading (GitHub's and
GitLab's ids, which differ only where GitLab collapses a run of hyphens, so
such an anchor is refused) or an ``<a id>`` of that file.
"""

import re
import subprocess
import sys
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote

import pytest

REPO = Path(__file__).resolve().parents[2]

LINK = re.compile(
    r"(?<!\\)\[(?:[^\]\\]|\\.)*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)"
)
HTML_LINK = re.compile(r"<a\s[^>]*href=\"([^\"]+)\"")
REFERENCE = re.compile(r"^\s{0,3}\[[^\]]+\]:\s*<?(\S+?)>?(?:\s|$)", re.M)
HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
EXPLICIT_ID = re.compile(r"<a\s[^>]*(?:id|name)=\"([^\"]+)\"")
SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


def markdown_files():
    out = subprocess.run(
        [
            "git",
            "ls-files",
            "-z",
            "--cached",
            "--others",
            "--exclude-standard",
            "--",
            "*.md",
        ],
        cwd=REPO,
        capture_output=True,
        check=True,
        text=True,
    ).stdout
    return sorted(p for p in out.split("\0") if p and (REPO / p).is_file())


def _prose_lines(text, keep_code=False):
    """The lines outside fenced code blocks, with inline code removed unless
    ``keep_code`` (a heading's id keeps the text of its code spans)."""
    fence = None
    for line in text.split("\n"):
        stripped = line.lstrip()
        marker = re.match(r"(`{3,}|~{3,})", stripped)
        if fence:
            if (
                marker
                and marker.group(1)[0] == fence[0]
                and len(marker.group(1)) >= len(fence)
            ):
                fence = None
            continue
        if marker:
            fence = marker.group(1)
            continue
        yield line if keep_code else re.sub(r"(`+).*?\1", "", line)


def slug(heading):
    """GitHub's heading id: lower case, link and emphasis markup and other
    punctuation removed, spaces as hyphens."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading)
    text = re.sub(r"<[^>]+>", "", text)
    text = text.strip().lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


@lru_cache(maxsize=None)
def anchors(path):
    text = Path(path).read_text(encoding="utf-8")
    seen = {}
    # Ids of anchors in the rendered prose only, not in code examples.
    ids = set(EXPLICIT_ID.findall("\n".join(_prose_lines(text))))
    for line in _prose_lines(text, keep_code=True):
        match = HEADING.match(line)
        if not match:
            continue
        base = slug(match.group(2))
        count = seen.get(base, 0)
        seen[base] = count + 1
        ids.add(base if count == 0 else f"{base}-{count}")
    return frozenset(ids)


def links(path):
    text = (REPO / path).read_text(encoding="utf-8")
    prose = "\n".join(_prose_lines(text))
    found = LINK.findall(prose) + HTML_LINK.findall(prose) + REFERENCE.findall(prose)
    return [target for target in found if not SCHEME.match(target)]


def broken_links(path):
    broken = []
    for target in links(path):
        file_part, _, anchor = target.partition("#")
        source = REPO / path
        dest = (source.parent / unquote(file_part)).resolve() if file_part else source
        if not dest.exists():
            broken.append(f"{target} (no such file)")
            continue
        if not dest.is_relative_to(REPO):
            broken.append(f"{target} (outside the repository)")
            continue
        if anchor and dest.suffix == ".md":
            if unquote(anchor) not in anchors(dest):
                broken.append(f"{target} (no such anchor)")
            elif "--" in anchor:
                # GitLab collapses runs of hyphens in heading ids, GitHub
                # keeps them: such a link works on one of them only.
                broken.append(f"{target} (an id that differs on GitLab)")
    return broken


@pytest.mark.parametrize("path", markdown_files())
def test_relative_links_and_anchors_resolve(path):
    broken = broken_links(path)
    assert not broken, f"{path}: " + "; ".join(broken)


def test_the_checker_finds_a_broken_anchor_and_file(tmp_path, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "REPO", tmp_path)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text(
        '# Using the API\n\n## Dataspace offers (EDC)\n\n<a id="client-secret"></a>\n'
        '```\n## Not a heading\n<a id="in-code"></a>\n```\n'
    )
    (tmp_path / "README.md").write_text(
        "[ok](docs/a.md#dataspace-offers-edc) [ok](docs/a.md#client-secret) "
        "[ok](https://example.org/x.md#y) [ok](#top)\n# Top\n"
        "[bad](docs/a.md#not-a-heading) [bad](docs/missing.md) `[code](nowhere.md)`\n"
        "[bad](docs/a.md#in-code)\n"
    )
    assert broken_links("README.md") == [
        "docs/a.md#not-a-heading (no such anchor)",
        "docs/missing.md (no such file)",
        "docs/a.md#in-code (no such anchor)",
    ]


@pytest.mark.parametrize(
    "heading, expected",
    [
        ("Accounts (in-memory authentication)", "accounts-in-memory-authentication"),
        ("D1 Everything, with Keycloak", "d1-everything-with-keycloak"),
        ("`setup.sh` commands", "setupsh-commands"),
        ("The Python package (PyPI)", "the-python-package-pypi"),
        ("2.3.0", "230"),
    ],
)
def test_slug_matches_github(heading, expected):
    assert slug(heading) == expected
