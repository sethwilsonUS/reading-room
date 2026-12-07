"""Repeatable installation using uv + verified prebuilt UI or local source build.

Never enables AI, starts a background login service, or installs system
software silently. Fetching uv-managed Python or prebuilt release assets is
explained and confirmed before any download starts.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import hmac
import importlib.util
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

CHECKOUT = Path(__file__).resolve().parents[1]
NODE_REQUIREMENT = 'Node.js 22.22.2+ within 22.x, 24.15.0+ within 24.x, or 26.0.0+ (24.x is recommended)'
MAX_CHECKSUMS_BYTES = 1024 * 1024
MAX_FRONTEND_ARCHIVE_BYTES = 50 * 1024 * 1024
MAX_FRONTEND_UNCOMPRESSED_BYTES = 200 * 1024 * 1024
MAX_FRONTEND_MEMBERS = 2000
NETWORK_TIMEOUT_SECONDS = 60

_CHECKSUM_LINE_RE = re.compile(r'^([0-9a-f]{64})  ([^\s/\\][^\r\n/\\]*)$')
_PYTHON_SPEC_RE = re.compile(r'^3\.(1[2-5])(?:\.[0-9]+)?$')
_FRONTEND_ASSET_SUFFIXES = frozenset({
    '.html',
    '.js',
    '.mjs',
    '.css',
    '.svg',
    '.txt',
    '.json',
    '.woff',
    '.woff2',
    '.png',
    '.ico',
    '.webp',
    '.webmanifest',
})
_FRONTEND_EXCLUDED_PARTS = frozenset({
    '__pycache__',
    '.pytest_cache',
    'node_modules',
    'test-results',
    'playwright-report',
    '.DS_Store',
    '.library',
    '.catalog',
    '.reading-room',
    '_work',
    'reports',
    'books',
    '.venv',
    '.git',
})


class IntegrityError(ValueError):
    """Raised when checksum or archive verification fails; never silently fall back."""


class PrebuiltUnavailableError(ValueError):
    """Raised when prebuilt frontend assets are unavailable (not tampered)."""


def _install_defaults(checkout: Path | None = None):
    # Load the dependency-free defaults module directly: the package's runtime
    # dependencies are not installed yet when setup starts.
    base = CHECKOUT if checkout is None else checkout
    path = base / 'src' / 'book_library' / 'install_defaults.py'
    if not path.is_file():
        path = Path(__file__).resolve().parents[1] / 'src' / 'book_library' / 'install_defaults.py'
    spec = importlib.util.spec_from_file_location('reading_room_install_defaults', path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f'Could not load install defaults from {path}')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


DEFAULTS = _install_defaults()


def supported_node(value: str) -> bool:
    match = re.fullmatch(r'v?(\d+)\.(\d+)\.(\d+)', value.strip())
    if not match:
        return False
    version = tuple(map(int, match.groups()))
    return (
        (version[0] == 22 and version >= (22, 22, 2))
        or (version[0] == 24 and version >= (24, 15, 0))
        or version >= (26, 0, 0)
    )


def validate_python_spec(value: str) -> str:
    spec = value.strip()
    if not _PYTHON_SPEC_RE.fullmatch(spec):
        raise ValueError(
            f'Unsupported Python version {value!r}; choose a version within {DEFAULTS.python_range()}.'
        )
    return spec


def find_uv() -> str | None:
    """Return the path to an executable `uv` binary if installed, else None."""
    override = os.environ.get('READING_ROOM_UV_BIN', '').strip()
    if override:
        path = Path(override).expanduser()
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
        raise ValueError(f'READING_ROOM_UV_BIN does not point to an executable uv binary: {override}')
    found = shutil.which('uv')
    if found:
        return found
    for candidate in (Path.home() / '.local' / 'bin' / 'uv', Path.home() / '.cargo' / 'bin' / 'uv'):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def check_node(run: Callable[..., Any] | None = None) -> tuple[bool, str]:
    """Return `(supported, detail)` for local Node.js + npm availability."""
    run_fn = subprocess.run if run is None else run
    if not shutil.which('node') or not shutil.which('npm'):
        return False, f'Install {NODE_REQUIREMENT}, including npm, from https://nodejs.org/, then retry.'
    try:
        result = run_fn(['node', '--version'], capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        return False, f'Could not check Node.js version ({exc}). Install {NODE_REQUIREMENT} and retry.'
    value = result.stdout.strip()
    if not supported_node(value):
        return (
            False,
            f'{NODE_REQUIREMENT} is required by the locked frontend dependencies. '
            f'Found {value!r}; install a supported version and retry.',
        )
    return True, value


def prerequisites(
    run: Callable[..., Any] | None = None,
    *,
    allow_experimental_platform: bool = False,
    require_node: bool = True,
) -> None:
    if not DEFAULTS.supported_python(sys.version_info):
        raise ValueError(f'Use Python {DEFAULTS.python_range()} to run setup.')
    if sys.platform != 'darwin' and not allow_experimental_platform:
        raise ValueError('The Reading Room supports macOS. Other platforms are experimental.')
    if require_node:
        ok, detail = check_node(run=run)
        if not ok:
            raise ValueError(detail)


def _reject_symlink(path: Path, label: str) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f'{label} must not be a symlink: {path}')


def _read_regular_file_bounded(path: Path, *, max_bytes: int, label: str) -> bytes:
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        raise PrebuiltUnavailableError(f'{label} not found: {path}') from exc
    if not stat.S_ISREG(st.st_mode):
        raise IntegrityError(f'{label} must be a regular file (not a symlink or special file): {path}')
    if st.st_size > max_bytes:
        raise IntegrityError(f'{label} exceeds maximum permitted size ({max_bytes} bytes): {path}')
    chunks: list[bytes] = []
    total = 0
    with path.open('rb') as stream:
        while chunk := stream.read(65536):
            total += len(chunk)
            if total > max_bytes:
                raise IntegrityError(f'{label} exceeded maximum permitted size ({max_bytes} bytes).')
            chunks.append(chunk)
    return b''.join(chunks)


def _validate_https_url(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != 'https' or not parsed.netloc or any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise ValueError(f'Release download URL must use HTTPS: {url!r}')
    return url.rstrip('/')


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        parsed = urllib.parse.urlsplit(target)
        if parsed.scheme != 'https' or not parsed.netloc:
            raise IntegrityError(f'Refusing redirect to non-HTTPS URL: {target!r}')
        return super().redirect_request(req, fp, code, msg, headers, target)


def fetch_https_bytes(
    url: str,
    *,
    max_bytes: int,
    timeout: int = NETWORK_TIMEOUT_SECONDS,
    opener: Any = None,
) -> bytes:
    """Download `url` over HTTPS only, enforcing a strict streaming byte cap."""
    _validate_https_url(url)
    url_opener = urllib.request.build_opener(_HttpsOnlyRedirectHandler()) if opener is None else opener
    request = urllib.request.Request(url, headers={'User-Agent': 'reading-room-setup'})
    try:
        with url_opener.open(request, timeout=timeout) as response:
            chunks: list[bytes] = []
            total = 0
            while chunk := response.read(65536):
                total += len(chunk)
                if total > max_bytes:
                    raise IntegrityError(f'Downloaded asset from {url} exceeded {max_bytes} bytes.')
                chunks.append(chunk)
            return b''.join(chunks)
    except IntegrityError:
        raise
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        raise PrebuiltUnavailableError(f'Release asset unavailable at {url} (HTTP {code}).') from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise PrebuiltUnavailableError(f'Could not download release asset from {url}: {exc}') from exc


def parse_checksums(text: str) -> dict[str, str]:
    """Parse ``SHA256SUMS.txt`` strictly; raise ``IntegrityError`` if malformed."""
    entries: dict[str, str] = {}
    for line_no, raw in enumerate(text.splitlines(), start=1):
        if not raw.strip():
            continue
        match = _CHECKSUM_LINE_RE.fullmatch(raw)
        if not match:
            raise IntegrityError(f'Malformed checksum line {line_no} in {DEFAULTS.CHECKSUMS_FILENAME}.')
        digest, filename = match.groups()
        if filename in {'.', '..'} or '..' in PurePosixPath(filename).parts:
            raise IntegrityError(f'Unsafe filename in {DEFAULTS.CHECKSUMS_FILENAME}: {filename!r}')
        if filename in entries:
            raise IntegrityError(f'Duplicate filename in {DEFAULTS.CHECKSUMS_FILENAME}: {filename!r}')
        entries[filename] = digest
    if not entries:
        raise IntegrityError(f'{DEFAULTS.CHECKSUMS_FILENAME} is empty.')
    return entries


def verify_archive_checksum(archive_bytes: bytes, *, filename: str, checksums_text: str) -> str:
    """Verify `archive_bytes` against `filename` in `checksums_text`."""
    entries = parse_checksums(checksums_text)
    expected = entries.get(filename)
    if expected is None:
        raise IntegrityError(f'{DEFAULTS.CHECKSUMS_FILENAME} does not list an expected SHA-256 for {filename}.')
    actual = hashlib.sha256(archive_bytes).hexdigest()
    if not hmac.compare_digest(actual, expected):
        raise IntegrityError(
            f'Checksum verification failed for {filename}: expected {expected}, got {actual}. '
            'Installation stopped; the file may be incomplete or tampered with.'
        )
    return actual


def _validate_frontend_tar_members(members: list[tarfile.TarInfo]) -> None:
    if not members:
        raise IntegrityError('Prebuilt frontend archive is empty.')
    if len(members) > MAX_FRONTEND_MEMBERS:
        raise IntegrityError(f'Prebuilt frontend archive contains too many entries ({len(members)}).')
    seen_files: set[str] = set()
    total_bytes = 0
    for member in members:
        name = member.name
        if not name or '\\' in name or any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
            raise IntegrityError(f'Unsafe entry name in frontend archive: {name!r}')
        path = PurePosixPath(name)
        if path.is_absolute() or '..' in path.parts or not path.parts or path.parts[0] != 'frontend_dist':
            raise IntegrityError(f'Frontend archive entry escapes frontend_dist/: {name!r}')
        if member.isdir():
            if any(part in _FRONTEND_EXCLUDED_PARTS for part in path.parts[1:]):
                raise IntegrityError(f'Disallowed directory in frontend archive: {name!r}')
            continue
        if not member.isfile():
            raise IntegrityError(f'Non-regular entry in frontend archive (links/devices are forbidden): {name!r}')
        if member.size < 0:
            raise IntegrityError(f'Invalid entry size in frontend archive: {name!r}')
        total_bytes += member.size
        if total_bytes > MAX_FRONTEND_UNCOMPRESSED_BYTES:
            raise IntegrityError('Prebuilt frontend archive exceeds maximum uncompressed size.')
        normalized = path.as_posix()
        if normalized in seen_files:
            raise IntegrityError(f'Duplicate entry in frontend archive: {normalized!r}')
        seen_files.add(normalized)
        rel_parts = path.parts[1:]
        if not rel_parts:
            raise IntegrityError(f'Invalid frontend file path: {name!r}')
        if path.name == '.env' or path.name.startswith('.env.'):
            raise IntegrityError(f'Disallowed file in frontend archive: {normalized!r}')
        if any(part in _FRONTEND_EXCLUDED_PARTS for part in rel_parts):
            raise IntegrityError(f'Disallowed path in frontend archive: {normalized!r}')
        if path.suffix.lower() not in _FRONTEND_ASSET_SUFFIXES:
            raise IntegrityError(f'Unexpected file type in frontend archive: {normalized!r}')
    if 'frontend_dist/index.html' not in seen_files:
        raise IntegrityError('Prebuilt frontend archive is missing frontend_dist/index.html.')


def extract_verified_frontend(archive_bytes: bytes, checkout: Path) -> Path:
    """Safely extract verified frontend tarball bytes into `src/book_library/frontend_dist`."""
    pkg_dir = checkout / 'src' / 'book_library'
    _reject_symlink(checkout / 'src', 'src directory')
    _reject_symlink(pkg_dir, 'book_library package directory')
    pkg_dir.mkdir(parents=True, exist_ok=True)
    target = pkg_dir / 'frontend_dist'
    _reject_symlink(target, 'frontend_dist')
    if target.exists() and not target.is_dir():
        raise IntegrityError(f'Expected frontend_dist to be a directory: {target}')

    stage_root = Path(tempfile.mkdtemp(prefix='.frontend_dist-stage-', dir=pkg_dir))
    backup_root: Path | None = None
    try:
        tar_file = stage_root / 'frontend.tar'
        try:
            total = 0
            with gzip.GzipFile(fileobj=io.BytesIO(archive_bytes), mode='rb') as gz_stream, tar_file.open('wb') as out_stream:
                while chunk := gz_stream.read(65536):
                    total += len(chunk)
                    if total > MAX_FRONTEND_UNCOMPRESSED_BYTES:
                        raise IntegrityError(
                            f'Prebuilt frontend archive exceeded uncompressed size limit ({MAX_FRONTEND_UNCOMPRESSED_BYTES} bytes).'
                        )
                    out_stream.write(chunk)
            with tarfile.open(tar_file, mode='r:') as archive:
                members = archive.getmembers()
                _validate_frontend_tar_members(members)
                extract_dir = stage_root / 'extracted'
                extract_dir.mkdir()
                archive.extractall(extract_dir, members=members, filter='data')
        except IntegrityError:
            raise
        except (tarfile.TarError, gzip.BadGzipFile, EOFError, OSError) as exc:
            raise IntegrityError(f'Prebuilt frontend archive is corrupt or unreadable: {exc}') from exc

        staged_dist = stage_root / 'extracted' / 'frontend_dist'
        if not (staged_dist / 'index.html').is_file():
            raise IntegrityError('Extracted prebuilt frontend is missing index.html.')
        # Normalize owner-writable permissions so later updates/cleanups never fail on read-only tar modes.
        staged_dist.chmod(0o755)
        for root_str, dirnames, filenames in os.walk(staged_dist, followlinks=False):
            root_path = Path(root_str)
            for dname in dirnames:
                (root_path / dname).chmod(0o755)
            for fname in filenames:
                (root_path / fname).chmod(0o644)

        if target.exists():
            backup_root = Path(tempfile.mkdtemp(prefix='.frontend_dist-backup-', dir=pkg_dir))
            backup_dist = backup_root / 'frontend_dist'
            os.replace(target, backup_dist)
            try:
                os.replace(staged_dist, target)
            except OSError:
                if not target.exists() and backup_dist.exists():
                    os.replace(backup_dist, target)
                raise
        else:
            os.replace(staged_dist, target)
        return target
    finally:
        shutil.rmtree(stage_root, ignore_errors=True)
        if backup_root is not None:
            shutil.rmtree(backup_root, ignore_errors=True)


def install_prebuilt_frontend(
    checkout: Path,
    *,
    tag: str,
    release_dir: Path | None = None,
    release_base_url: str | None = None,
    fetch_bytes: Callable[..., bytes] | None = None,
) -> dict[str, str]:
    """Load, SHA-256 verify, and install prebuilt frontend release assets."""
    normalized_tag = DEFAULTS.normalize_release_tag(tag)
    archive_name = DEFAULTS.frontend_archive_name(normalized_tag)
    checksums_name = DEFAULTS.CHECKSUMS_FILENAME

    if release_dir is not None:
        _reject_symlink(release_dir, 'Release directory')
        if not release_dir.is_dir():
            raise PrebuiltUnavailableError(f'Release directory does not exist: {release_dir}')
        checksums_bytes = _read_regular_file_bounded(
            release_dir / checksums_name,
            max_bytes=MAX_CHECKSUMS_BYTES,
            label=checksums_name,
        )
        archive_bytes = _read_regular_file_bounded(
            release_dir / archive_name,
            max_bytes=MAX_FRONTEND_ARCHIVE_BYTES,
            label=archive_name,
        )
        source_detail = str(release_dir / archive_name)
    else:
        base_url = _validate_https_url(release_base_url or DEFAULTS.release_base_url(normalized_tag))
        fetcher = fetch_https_bytes if fetch_bytes is None else fetch_bytes
        checksums_bytes = fetcher(f'{base_url}/{checksums_name}', max_bytes=MAX_CHECKSUMS_BYTES)
        archive_bytes = fetcher(f'{base_url}/{archive_name}', max_bytes=MAX_FRONTEND_ARCHIVE_BYTES)
        source_detail = f'{base_url}/{archive_name}'

    try:
        checksums_text = checksums_bytes.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise IntegrityError(f'{checksums_name} is not valid UTF-8.') from exc

    digest = verify_archive_checksum(archive_bytes, filename=archive_name, checksums_text=checksums_text)
    extract_verified_frontend(archive_bytes, checkout)
    return {'source': 'prebuilt', 'tag': normalized_tag, 'archive': archive_name, 'sha256': digest, 'origin': source_detail}


def build_frontend_locally(checkout: Path, *, run: Callable[..., Any] | None = None) -> dict[str, str]:
    """Developer source-build path using supported Node.js and npm."""
    run_fn = subprocess.run if run is None else run
    ok, detail = check_node(run=run_fn)
    if not ok:
        raise ValueError(detail)
    for operation in (['ci'], ['run', 'types'], ['run', 'build']):
        run_fn(['npm', '--prefix', str(checkout / 'frontend'), *operation], cwd=checkout, check=True)
    return {'source': 'local-build', 'node': detail}


def resolve_frontend_mode(
    checkout: Path,
    requested_mode: str,
    *,
    release_dir: Path | None = None,
    release_version: str | None = None,
    release_base_url: str | None = None,
) -> tuple[str, bool]:
    """Resolve effective frontend mode (`prebuilt`, `build`, or `auto`).

    Inside a developer Git checkout (``.git`` present), plain ``auto`` builds
    from local source so local UI/API edits are never silently masked by an
    earlier release bundle. Explicit ``--frontend prebuilt`` or explicit release
    overrides still use verified prebuilt assets.
    """
    if requested_mode == 'auto' and (checkout / '.git').exists():
        if release_dir is None and release_version is None and release_base_url is None:
            return 'build', True
    return requested_mode, False


def install_frontend(
    checkout: Path,
    *,
    mode: str,
    tag: str,
    release_dir: Path | None = None,
    release_base_url: str | None = None,
    downloads_confirmed: bool = False,
    allow_interactive_confirm: bool = False,
    run: Callable[..., Any] | None = None,
    fetch_bytes: Callable[..., bytes] | None = None,
) -> dict[str, str]:
    """Install the web interface using prebuilt verified assets or local Node fallback."""
    if mode == 'build':
        return build_frontend_locally(checkout, run=run)

    if mode not in {'auto', 'prebuilt'}:
        raise ValueError(f'Unknown frontend mode: {mode!r}')

    if release_dir is None and not downloads_confirmed:
        raise ValueError(
            'Remote prebuilt web interface download was not confirmed. '
            'Run interactively, pass --confirm-downloads, or supply --frontend-release-dir.'
        )

    try:
        info = install_prebuilt_frontend(
            checkout,
            tag=tag,
            release_dir=release_dir,
            release_base_url=release_base_url,
            fetch_bytes=fetch_bytes,
        )
        print(
            f'Verified prebuilt web interface ({info["archive"]}, SHA-256 {info["sha256"][:12]}...).',
            flush=True,
        )
        return info
    except IntegrityError:
        # Security boundary: never fall back after checksum or archive tampering.
        raise
    except PrebuiltUnavailableError as exc:
        if mode == 'prebuilt':
            raise
        node_ok, node_detail = check_node(run=run)
        if node_ok:
            if not downloads_confirmed:
                if allow_interactive_confirm and sys.stdin.isatty():
                    if not _confirm_prompt(
                        [f'Frontend build dependencies via npm ci (local fallback after: {exc})']
                    ):
                        raise ValueError('Setup cancelled before downloading frontend build dependencies.') from exc
                else:
                    raise ValueError(
                        f'Prebuilt web interface assets were unavailable ({exc}), and local fallback build via '
                        'npm ci requires download confirmation. Run interactively or pass --confirm-downloads.'
                    ) from exc
            print(
                f'Prebuilt web interface assets were not used ({exc}); falling back to a local build with Node {node_detail}.',
                flush=True,
            )
            return build_frontend_locally(checkout, run=run)
        raise ValueError(
            f'Prebuilt web interface assets could not be installed ({exc}), and no supported Node.js is available '
            f'for a local fallback build. {node_detail}'
        ) from exc


def _uv_find_local_python(uv_bin: str, python_spec: str, *, run: Callable[..., Any]) -> str | None:
    result = run(
        [uv_bin, 'python', 'find', '--no-cache', '--no-python-downloads', python_spec],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    candidate = result.stdout.strip().splitlines()[-1].strip() if result.stdout.strip() else ''
    return candidate or None


def _confirm_prompt(items: list[str], *, input_fn: Callable[[str], str] | None = None) -> bool:
    prompt_fn = input if input_fn is None else input_fn
    print('\nSetup plans to download the following items:', flush=True)
    for item in items:
        print(f'  - {item}', flush=True)
    print(
        'Nothing will be installed system-wide, fresh libraries start with paid AI features off, '
        'and existing library permissions and settings are preserved.',
        flush=True,
    )
    try:
        answer = prompt_fn('Continue with these downloads? [y/N]: ').strip().lower()
    except EOFError:
        return False
    return answer in {'y', 'yes'}


def save_binding(checkout: Path, root: Path, *, frontend_source: str | None = None) -> None:
    folder = checkout / '.reading-room'
    _reject_symlink(folder, 'Checkout state directory')
    folder.mkdir(exist_ok=True)
    path = folder / 'local.json'
    _reject_symlink(path, 'Checkout binding file')
    data = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    if not isinstance(data, dict):
        raise ValueError('Existing checkout setup state is not a JSON object; repair it before setup.')
    data.update(schema_version=1, library_root=str(root))
    if frontend_source is not None:
        data['frontend_source'] = frontend_source
    fd, name = tempfile.mkstemp(prefix='.setup-', dir=folder)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(data, stream, indent=2)
            stream.write('\n')
        os.replace(name, path)
    finally:
        if Path(name).exists():
            Path(name).unlink()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--root',
        type=Path,
        help='Directory containing your books; private state stays inside its .library folder',
    )
    parser.add_argument(
        '--non-interactive',
        action='store_true',
        help='Use supplied or saved root without prompting; never opt in to paid features or download silently',
    )
    parser.add_argument(
        '--allow-experimental-platform',
        action='store_true',
        help='Allow running setup on non-macOS platforms (skips Reading Room.app)',
    )
    parser.add_argument(
        '--confirm-downloads',
        action='store_true',
        help='Confirm downloading uv-managed Python, locked Python packages, and prebuilt release assets',
    )
    uv_group = parser.add_mutually_exclusive_group()
    uv_group.add_argument('--use-uv', action='store_true', help='Require uv for Python and virtual environment setup')
    uv_group.add_argument('--no-uv', action='store_true', help='Use the active Python interpreter and pip instead of uv')
    parser.add_argument(
        '--python',
        default=DEFAULTS.PINNED_PYTHON_SPEC,
        help=f'Pinned Python version for uv-managed setup (default: {DEFAULTS.PINNED_PYTHON_SPEC})',
    )
    parser.add_argument(
        '--frontend',
        choices=('auto', 'prebuilt', 'build'),
        default='auto',
        help='How to obtain the web interface: prebuilt release assets, local Node build, or auto with Node fallback',
    )
    parser.add_argument(
        '--frontend-release-dir',
        type=Path,
        help='Local directory containing the prebuilt frontend tarball and SHA256SUMS.txt (offline)',
    )
    parser.add_argument(
        '--release-base-url',
        help='Override HTTPS base URL for GitHub release assets',
    )
    parser.add_argument(
        '--release-version',
        help='Override release tag (defaults to v<version> from pyproject.toml)',
    )
    parser.add_argument(
        '--open-app',
        action='store_true',
        help='Open Reading Room.app after setup and diagnostics pass (macOS only)',
    )
    args = parser.parse_args()
    try:
        python_spec = validate_python_spec(args.python)

        release_dir_env = os.environ.get('READING_ROOM_RELEASE_DIR', '').strip()
        release_dir: Path | None = None
        if args.frontend_release_dir is not None:
            release_dir = args.frontend_release_dir.expanduser().resolve()
        elif release_dir_env:
            release_dir = Path(release_dir_env).expanduser().resolve()

        effective_frontend_mode, git_auto_build = resolve_frontend_mode(
            CHECKOUT,
            args.frontend,
            release_dir=release_dir,
            release_version=args.release_version,
            release_base_url=args.release_base_url,
        )
        prerequisites(
            allow_experimental_platform=args.allow_experimental_platform,
            require_node=(effective_frontend_mode == 'build'),
        )

        # Resolve uv preference without silently downloading uv itself.
        uv_bin: str | None = None
        if not args.no_uv:
            uv_bin = find_uv()
            if args.use_uv and uv_bin is None:
                raise ValueError(
                    'uv was requested (--use-uv), but no uv binary was found. '
                    'Use the guided installer in docs/quickstart.md or install uv first.'
                )

        version_root = CHECKOUT if (CHECKOUT / 'pyproject.toml').is_file() else Path(__file__).resolve().parents[1]
        version = args.release_version or DEFAULTS.project_version(version_root)
        tag = DEFAULTS.normalize_release_tag(version)
        release_url = _validate_https_url(args.release_base_url or DEFAULTS.release_base_url(tag))

        # Check all discovery destinations before downloading or modifying state;
        # customized project skills are never replaced.
        skill_manager = CHECKOUT / 'scripts' / 'manage_skills.py'
        subprocess.run([sys.executable, str(skill_manager), 'check', '--project'], check=True)

        saved_dir = CHECKOUT / '.reading-room'
        _reject_symlink(saved_dir, 'Checkout state directory')
        saved = saved_dir / 'local.json'
        _reject_symlink(saved, 'Checkout binding file')
        saved_data = json.loads(saved.read_text(encoding='utf-8')) if saved.exists() else {}
        if not isinstance(saved_data, dict):
            raise ValueError('Existing checkout setup state is not a JSON object; repair it before setup.')
        saved_root = saved_data.get('library_root')
        if saved_root is not None and (not isinstance(saved_root, str) or not saved_root.strip()):
            raise ValueError('Existing checkout setup state has an invalid library_root; repair it before setup.')
        root = args.root or os.environ.get('LIBRARY_ROOT') or saved_root or DEFAULTS.default_library_root()
        if not args.non_interactive and args.root is None and sys.stdin.isatty():
            value = input(f'Books directory [{root}]: ').strip()
            if value:
                root = value
        root = Path(root).expanduser().resolve()
        if DEFAULTS.paths_overlap(root, CHECKOUT):
            raise ValueError(
                'Choose a books directory separate from the application folder, '
                'so books stay out of Git and app updates.'
            )

        python = CHECKOUT / '.venv' / 'bin' / 'python'
        uv_needs_python_download = False
        uv_python_path: str | None = None
        if not python.exists() and uv_bin is not None:
            uv_python_path = _uv_find_local_python(uv_bin, python_spec, run=subprocess.run)
            if uv_python_path is None:
                uv_needs_python_download = True

        python_deps_offline = (
            (uv_bin is not None and os.environ.get('UV_OFFLINE', '').strip().lower() in {'1', 'true', 'yes'})
            or (uv_bin is None and os.environ.get('PIP_NO_INDEX', '').strip().lower() in {'1', 'true', 'yes'})
        )
        downloads_confirmed = bool(args.confirm_downloads)
        planned_downloads: list[str] = []
        if uv_needs_python_download:
            planned_downloads.append(
                f'Standalone Python {python_spec} via uv (into ~/.local/share/uv; avoids source builds and Xcode prompts)'
            )
        if effective_frontend_mode in {'auto', 'prebuilt'} and release_dir is None:
            planned_downloads.append(
                f'Prebuilt web interface {DEFAULTS.frontend_archive_name(tag)} + {DEFAULTS.CHECKSUMS_FILENAME} '
                f'from {release_url} (verified by SHA-256; no Node.js needed)'
            )
        elif effective_frontend_mode == 'build':
            planned_downloads.append('Frontend build dependencies via npm ci (developer build-from-source mode)')
        if not python_deps_offline:
            planned_downloads.append('Locked Python runtime dependencies from requirements.lock.txt (into checkout .venv)')

        if planned_downloads and not downloads_confirmed:
            if not args.non_interactive and sys.stdin.isatty():
                if not _confirm_prompt(planned_downloads):
                    print('Setup cancelled before downloading.', file=sys.stderr)
                    return 1
                downloads_confirmed = True
            else:
                raise ValueError(
                    'Setup will not download Python, packages, or frontend assets unattended without confirmation. '
                    'Run interactively or pass --confirm-downloads.'
                )

        if git_auto_build:
            print(
                'Developer Git checkout detected; building web interface from local source '
                '(pass --frontend prebuilt to use release assets instead).',
                flush=True,
            )

        print(f'Application: {CHECKOUT}\nBooks: {root}\nPrivate state: {root / ".library"}', flush=True)

        if python.exists():
            version_out = subprocess.run(
                [str(python), '-c', 'import sys; print("%s.%s" % sys.version_info[:2])'],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            if not DEFAULTS.supported_python(tuple(map(int, version_out.split('.')))):
                raise ValueError(
                    f'The existing .venv uses unsupported Python {version_out}; Python {DEFAULTS.python_range()} is required. '
                    'Preserve or remove it yourself before retrying; setup will not replace it.'
                )
        elif uv_bin is not None:
            if uv_needs_python_download:
                subprocess.run([uv_bin, 'python', 'install', python_spec], check=True)
                uv_python_path = _uv_find_local_python(uv_bin, python_spec, run=subprocess.run)
                if uv_python_path is None:
                    raise ValueError(f'uv installed Python {python_spec}, but could not locate it afterward.')
            subprocess.run(
                [uv_bin, 'venv', '--no-project', '--python', uv_python_path, str(CHECKOUT / '.venv')],
                check=True,
            )
        else:
            subprocess.run([sys.executable, '-m', 'venv', str(CHECKOUT / '.venv')], check=True)

        has_pip = subprocess.run(
            [str(python), '-c', 'import importlib.util; raise SystemExit(0 if importlib.util.find_spec("pip") else 1)'],
            check=False,
        )
        if has_pip.returncode:
            subprocess.run([str(python), '-m', 'ensurepip', '--upgrade'], check=True)

        if uv_bin is not None:
            subprocess.run(
                [uv_bin, 'pip', 'install', '--python', str(python), '-r', str(CHECKOUT / 'requirements.lock.txt')],
                cwd=CHECKOUT,
                check=True,
            )
            subprocess.run(
                [uv_bin, 'pip', 'install', '--python', str(python), '--no-deps', '-e', str(CHECKOUT)],
                cwd=CHECKOUT,
                check=True,
            )
        else:
            subprocess.run(
                [str(python), '-m', 'pip', 'install', '-r', str(CHECKOUT / 'requirements.lock.txt')],
                cwd=CHECKOUT,
                check=True,
            )
            subprocess.run(
                [str(python), '-m', 'pip', 'install', '--no-deps', '-e', str(CHECKOUT)],
                cwd=CHECKOUT,
                check=True,
            )

        frontend_info = install_frontend(
            CHECKOUT,
            mode=effective_frontend_mode,
            tag=tag,
            release_dir=release_dir,
            release_base_url=release_url,
            downloads_confirmed=downloads_confirmed,
            allow_interactive_confirm=not args.non_interactive,
            run=subprocess.run,
        )

        if sys.platform == 'darwin':
            # Double-clickable launcher at the checkout root (generated, ignored by Git).
            subprocess.run([str(python), str(CHECKOUT / 'scripts' / 'build_mac_app.py')], cwd=CHECKOUT, check=True)
        else:
            print('Skipping Reading Room.app launcher (macOS only).', flush=True)

        subprocess.run([str(python), str(skill_manager), 'install', '--project'], check=True)
        subprocess.run([str(CHECKOUT / 'bin' / 'library'), '--root', str(root), 'init', '--json'], cwd=CHECKOUT, check=True)
        save_binding(CHECKOUT, root, frontend_source=frontend_info['source'])
        result = subprocess.run(
            [str(CHECKOUT / 'bin' / 'library'), 'doctor', '--json'],
            cwd=CHECKOUT,
            check=True,
            text=True,
            capture_output=True,
        )
        print(result.stdout, end='')
        if not json.loads(result.stdout).get('ok'):
            raise ValueError(
                'Setup finished, but diagnostics need attention. Fix the reported issue and rerun bin/library doctor --json.'
            )

        if args.open_app and sys.platform == 'darwin':
            app_bundle = CHECKOUT / 'Reading Room.app'
            _reject_symlink(app_bundle, 'Reading Room.app')
            subprocess.run(['/usr/bin/open', str(app_bundle)], check=True)

        launcher_hint = (
            'Open your library by double-clicking Reading Room.app in this folder (or run bin/library app).\n'
            'Try bin/library demo first if you like; bin/library serve still serves the browser interface.'
            if sys.platform == 'darwin'
            else 'Start the browser interface with bin/library serve (or try bin/library demo first).'
        )
        print(
            '\nReady. Project skills are linked under .agents/skills for Antigravity, Codex, and compatible agent hosts; '
            f'restart discovery if needed.\n{launcher_hint}\n'
            'AI remains disabled for new libraries. Existing library permissions are preserved.'
        )
        return 0
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f'Setup stopped: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
