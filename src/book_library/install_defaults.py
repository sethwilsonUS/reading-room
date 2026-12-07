"""Installation defaults shared by setup, diagnostics, and the library service.

This module must stay dependency-free: `scripts/setup.py` loads it with the
system interpreter before the checkout's virtual environment exists.
"""
from __future__ import annotations

from pathlib import Path
import re
import tomllib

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
