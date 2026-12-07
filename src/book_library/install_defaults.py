"""Installation defaults shared by setup, diagnostics, and the library service.

This module must stay dependency-free: `scripts/setup.py` loads it with the
system interpreter before the checkout's virtual environment exists.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import sys
import tomllib
import urllib.parse

# Inclusive (major, minor) range. Keep in sync with `requires-python` in
# pyproject.toml; tests/test_onboarding.py enforces that.
MIN_PYTHON = (3, 12)
MAX_PYTHON = (3, 15)

# Pinned supported Python minor series used by guided `uv` installation.
# Python 3.12 ships prebuilt binary wheels for every locked dependency on macOS
# and Linux, avoiding source builds (such as Python 3.15's `numkong`, which
# triggers an Xcode Command Line Tools prompt on macOS).
PINNED_PYTHON = (3, 12)
PINNED_PYTHON_SPEC = f'{PINNED_PYTHON[0]}.{PINNED_PYTHON[1]}'

DEFAULT_APP_DIR_NAME = 'Reading Room'
RELEASE_REPO = 'sethwilsonUS/reading-room'
RELEASE_LATEST_URL = f'https://github.com/{RELEASE_REPO}/releases/latest'
FRONTEND_ARCHIVE_TEMPLATE = 'reading-room-frontend-{tag}.tar.gz'
SOURCE_ARCHIVE_TEMPLATE = 'reading-room-{tag}-source.tar.gz'
CHECKSUMS_FILENAME = 'SHA256SUMS.txt'

_RELEASE_TAG_RE = re.compile(r'^v[0-9]+\.[0-9]+\.[0-9]+(?:[.-][0-9A-Za-z.-]+)?$')


def default_library_root() -> Path:
    """Books directory used when no --root, LIBRARY_ROOT, or saved binding exists."""
    return Path.home() / 'Documents' / 'Reading Room'


def default_app_dir() -> Path:
    """Default application folder used by the one-paste guided installer."""
    return Path.home() / 'Applications' / DEFAULT_APP_DIR_NAME


def supported_python(version: tuple[int, ...]) -> bool:
    """Return whether a `sys.version_info`-style tuple is a supported runtime."""
    return MIN_PYTHON <= tuple(version[:2]) <= MAX_PYTHON


def python_range() -> str:
    """Human-readable supported range, e.g. ``3.12–3.15``."""
    return f'{MIN_PYTHON[0]}.{MIN_PYTHON[1]}–{MAX_PYTHON[0]}.{MAX_PYTHON[1]}'


def project_version(checkout: Path) -> str:
    """Read `[project].version` from `pyproject.toml` using stdlib `tomllib`."""
    data = tomllib.loads((checkout / 'pyproject.toml').read_text(encoding='utf-8'))
    version = data.get('project', {}).get('version')
    if not isinstance(version, str) or not version.strip():
        raise ValueError('pyproject.toml is missing a valid [project].version string.')
    return version.strip()


def normalize_release_tag(version_or_tag: str) -> str:
    """Validate and return a release tag such as ``v0.1.0``."""
    raw = version_or_tag.strip()
    tag = raw if raw.startswith('v') else f'v{raw}'
    if '..' in tag or not _RELEASE_TAG_RE.fullmatch(tag):
        raise ValueError(f'Invalid release tag: {version_or_tag!r}')
    return tag


def extract_release_tag_from_url(url: str) -> str:
    """Extract and validate a release tag from a redirected GitHub ``/releases/tag/<tag>`` URL."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != 'https' or not parsed.netloc or any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise ValueError(f'Release tag URL must use HTTPS: {url!r}')
    marker = '/releases/tag/'
    if marker not in parsed.path:
        raise ValueError(f'Latest release redirect did not resolve to a release tag URL: {url!r}')
    tail = parsed.path.split(marker, 1)[1].strip('/')
    if not tail or '/' in tail:
        raise ValueError(f'Unexpected release tag path in redirect URL: {url!r}')
    return normalize_release_tag(urllib.parse.unquote(tail))


def release_base_url(tag: str) -> str:
    """Return the HTTPS GitHub Releases download base URL for `tag`."""
    normalized = normalize_release_tag(tag)
    return f'https://github.com/{RELEASE_REPO}/releases/download/{normalized}'


def frontend_archive_name(tag: str) -> str:
    """Return the published prebuilt frontend tarball filename for `tag`."""
    return FRONTEND_ARCHIVE_TEMPLATE.format(tag=normalize_release_tag(tag))


def source_archive_name(tag: str) -> str:
    """Return the published source tarball filename for `tag`."""
    return SOURCE_ARCHIVE_TEMPLATE.format(tag=normalize_release_tag(tag))


def _split_existing_prefix(path: Path) -> tuple[Path, tuple[str, ...]]:
    normalized = Path(os.path.abspath(os.path.expanduser(str(path))))
    tail: list[str] = []
    cur = normalized
    while not cur.exists():
        parent = cur.parent
        if parent == cur:
            break
        tail.append(cur.name)
        cur = parent
    tail.reverse()
    return cur.resolve(), tuple(tail)


def _is_case_insensitive_dir(directory: Path) -> bool:
    """Detect whether the volume hosting `directory` is case-insensitive."""
    cur = directory
    while True:
        name = cur.name
        if name and name.swapcase() != name:
            swapped = cur.parent / name.swapcase()
            try:
                if swapped.exists() and os.path.samefile(cur, swapped):
                    return True
                return False
            except OSError:
                pass
        if cur.parent == cur:
            break
        cur = cur.parent
    return sys.platform == 'darwin'


def _is_same_or_ancestor(
    anc_a: Path,
    tail_a: tuple[str, ...],
    anc_b: Path,
    tail_b: tuple[str, ...],
) -> bool:
    if not tail_a:
        cur = anc_b
        while True:
            try:
                if os.path.samefile(anc_a, cur):
                    return True
            except OSError:
                pass
            if cur.parent == cur:
                return False
            cur = cur.parent
    try:
        if not os.path.samefile(anc_a, anc_b):
            return False
    except OSError:
        return False
    if len(tail_a) > len(tail_b):
        return False
    if _is_case_insensitive_dir(anc_a):
        return tuple(p.casefold() for p in tail_a) == tuple(p.casefold() for p in tail_b[:len(tail_a)])
    return tail_a == tail_b[:len(tail_a)]


def paths_overlap(path_a: Path, path_b: Path) -> bool:
    """Return True if `path_a` and `path_b` are identical or one nests inside the other.

    Handles ``..`` normalization, symlinks, filesystem identity (``os.path.samefile``),
    and case-insensitive volumes (such as macOS APFS) even when trailing segments do
    not yet exist.
    """
    anc_a, tail_a = _split_existing_prefix(path_a)
    anc_b, tail_b = _split_existing_prefix(path_b)
    return _is_same_or_ancestor(anc_a, tail_a, anc_b, tail_b) or _is_same_or_ancestor(anc_b, tail_b, anc_a, tail_a)
