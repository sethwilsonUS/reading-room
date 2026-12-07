"""Exercise a fresh permitted-book workflow without credentials or provider calls."""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from xml.sax.saxutils import escape
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
_STRIPPED_ENV_KEYS = frozenset({
    'OPENAI_API_KEY',
    'LIBRARY_OPENAI_ENV',
    'ANTHROPIC_API_KEY',
    'LIBRARY_ANTHROPIC_ENV',
    'GEMINI_API_KEY',
    'LIBRARY_GEMINI_ENV',
    'LIBRARY_ROOT',
    'LIBRARY_PROJECT',
    'LIBRARY_AGENT_NAME',
    'READING_ROOM_UV_BIN',
    'READING_ROOM_RELEASE_DIR',
    'PYTHONPATH',
})


def _clean_env(base: dict[str, str] | None = None) -> dict[str, str]:
    source = os.environ if base is None else base
    return {k: v for k, v in source.items() if k not in _STRIPPED_ENV_KEYS}


def _load_script(name: str):
    path = ROOT / 'scripts' / f'{name}.py'
    spec = importlib.util.spec_from_file_location(f'reading_room_smoke_{name}', path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f'Unable to load script {path}')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def extract_checkout(archive_path, folder):
    """Extract a regular-file-only source archive without escaping its staging root."""
    destination = folder / 'Clean source archive'
    destination.mkdir()
    with tarfile.open(archive_path, 'r:*') as archive:
        members = archive.getmembers()
        if any(not (member.isfile() or member.isdir()) for member in members):
            raise ValueError('A public source archive must contain only regular files and directories.')
        archive.extractall(destination, members=members, filter='data')
    roots = list(destination.iterdir())
    if len(roots) != 1 or not roots[0].is_dir():
        raise ValueError('The source archive must contain exactly one project root directory.')
    checkout = roots[0]
    if not (checkout / 'bin' / 'setup').is_file() or not (checkout / 'pyproject.toml').is_file():
        raise ValueError('The source archive is missing bin/setup or pyproject.toml.')
    return checkout


def write_book(source):
    source.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(source, 'w') as archive:
        archive.writestr('[Content_Types].xml', '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        body = []
        for heading, text in [
            ('Shared paths', 'Copper birds gather beside the river. This is original synthetic text.'),
            ('A second chapter', 'A café beside the water holds memories of music, mañana, and shared stories.'),
        ]:
            body.append('<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>' + escape(heading) + '</w:t></w:r></w:p>')
            body.append('<w:p><w:r><w:t>' + escape(text) + '</w:t></w:r></w:p>')
        archive.writestr(
            'word/document.xml',
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
            + ''.join(body)
            + '</w:body></w:document>',
        )


def exercise(checkout, folder):
    root = folder / 'A library with spaces'
    env = _clean_env()
    command = [str(checkout / 'bin/library'), '--root', str(root)]

    def call(*args):
        result = subprocess.run([*command, *args, '--json'], cwd=folder, env=env, check=False, capture_output=True, text=True)
        if result.returncode:
            print(result.stderr, file=sys.stderr)
            result.check_returncode()
        return json.loads(result.stdout)

    call('init', '--timezone', 'UTC')
    assert call('doctor')['ok']
    for name in ('bookshare-find', 'bookshare-download', 'library-search'):
        link = checkout / '.agents' / 'skills' / name
        assert link.is_symlink() and link.resolve() == (checkout / 'skills' / name).resolve()
        assert not link.readlink().is_absolute(), 'Project discovery links must move with the checkout'
    launcher = checkout / '.agents' / 'skills' / 'library-search' / 'scripts' / 'library'
    subprocess.run(
        [str(launcher), '--root', str(root), 'status', '--json'],
        cwd=folder,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    book = root / 'Example Book'
    book.mkdir()
    source = book / 'Example.docx'
    write_book(source)
    before = source.read_bytes()
    inspector = checkout / '.agents' / 'skills' / 'bookshare-download' / 'scripts' / 'inspect_book.py'
    assert inspector.is_file()
    inspected = subprocess.run(
        [str(checkout / '.venv' / 'bin' / 'python'), str(inspector), str(source)],
        cwd=folder,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    inspected_payload = json.loads(inspected.stdout)
    assert inspected_payload['read_only'] is True
    assert inspected_payload['all_selected_packages_valid'] is True
    assert inspected_payload['books'][0]['format'] == 'docx'
    assert inspected_payload['books'][0]['has_text'] is True
    assert source.read_bytes() == before
    call('intake', '--path', str(book), '--local-only')
    # Process only the local queue. A fake key is present to prove credentials
    # alone cannot activate either feature; all provider entrypoints fail closed.
    program = '''import sys
from pathlib import Path
from book_library.service import Library
from book_library import intake, semantic, review_ai
lib=Library(Path(sys.argv[1]))
def denied(*args,**kwargs): raise AssertionError("Unexpected paid provider call")
semantic.embed_openai=denied
review_ai.suggest=denied
for _ in range(20):
 if not intake.run_next(lib): break
'''
    subprocess.run(
        [str(checkout / '.venv/bin/python'), '-c', program, str(root)],
        env={**env, 'OPENAI_API_KEY': 'not-a-real-key'},
        cwd=folder,
        check=True,
    )
    hits = call('search', 'copper birds', '--exact')['direct']
    assert hits
    passage = hits[0]['id']
    assert call('read', passage)
    assert call('cite', passage)['full_note']
    books = call('books')
    assert books
    assert source.read_bytes() == before
    assert not (root / '.library/costs.jsonl').exists()
    settings = call('review', 'status')
    assert not settings['automatic_metadata_review'] and not settings['semantic_enabled']
    print('Fresh source install: local intake, exact search, reading, citation, and no-paid checks passed.')


def exercise_semantic(checkout, folder, *, runtime_only=False):
    """Real estimate, tokenization, accounting, USearch, and cache; fake SDK only."""
    root = folder / 'Separate semantic library'
    env = _clean_env()
    command = [str(checkout / 'bin/library'), '--root', str(root)]

    def call(*args):
        result = subprocess.run([*command, *args, '--json'], cwd=folder, env=env, check=False, capture_output=True, text=True)
        if result.returncode:
            print(result.stderr, file=sys.stderr)
            result.check_returncode()
        return json.loads(result.stdout)

    call('init', '--timezone', 'UTC')
    source = root / 'Synthetic semantics' / 'Example.docx'
    write_book(source)
    original = source.read_bytes()
    call('sync', '--exact')
    before = call('semantic', 'estimate')
    assert before['uncached_unique_windows'] > 0 and before['uncached_tokens'] > 0
    assert before['authorization_changed'] is False
    assert not call('review', 'status')['semantic_enabled']
    call('budget', 'configure', '--initial-usd', '10', '--monthly-usd', '10', '--timezone', 'UTC')
    call('semantic', 'enable')
    after = call('semantic', 'estimate')
    assert after['uncached_tokens'] == before['uncached_tokens']
    settings = call('review', 'status')
    assert settings['semantic_enabled'] and not settings['automatic_metadata_review']
    assert not (root / '.library' / 'costs.jsonl').exists()
    program = '''import importlib.util, sys
from pathlib import Path
from types import SimpleNamespace
import tiktoken
from book_library.service import Library
from book_library import semantic_library as sem, review_ai
from book_library.budget import Budget
from book_library.storage import read_json
lib = Library(Path(sys.argv[1]))
heavy = ('torch', 'transformers', 'sentence_transformers', 'huggingface_hub')
if sys.argv[2] == 'runtime-only':
 assert all(importlib.util.find_spec(name) is None for name in heavy), 'Optional pilot packages leaked into normal installation'
calls = []
encoding = tiktoken.get_encoding('cl100k_base')
def factory(**options):
 assert options['max_retries'] == 0
 assert options['base_url'] == 'https://api.openai.com/v1'
 class Embeddings:
  def create(self, **request):
   assert request['model'] == 'text-embedding-3-large'
   assert Budget(lib.state).report()['requests'] > len(calls), 'Request was not reserved before SDK submission'
   calls.append(request)
   rows = []
   for i, text in enumerate(request['input']):
    vector = [0.0] * request['dimensions']
    vector[0] = 1.0
    rows.append(SimpleNamespace(index=i, embedding=vector))
   tokens = sum(len(encoding.encode(text)) for text in request['input'])
   return SimpleNamespace(data=list(reversed(rows)), usage=SimpleNamespace(total_tokens=tokens))
 return SimpleNamespace(embeddings=Embeddings(), close=lambda: None)
sys.modules['openai'] = SimpleNamespace(OpenAI=factory)
def denied(*args, **kwargs): raise AssertionError('Metadata review was not authorized')
review_ai.suggest = denied
result = sem.build_index(lib)
assert result['engine'] == 'openai' and result['embedded_windows'] > 0
assert result['coverage_books'] == 1
assert calls and Budget(lib.state).report()['actual_tokens'] > 0
count = len(calls)
sem.build_index(lib)
assert len(calls) == count, 'Completed embedding work was replayed'
assert sem.search(lib, 'river memory')
assert len(calls) == count + 1
assert sem.search(lib, 'river memory')
assert len(calls) == count + 1, 'Cached query was replayed'
assert read_json(lib.state / 'config.json')['semantic']['openai_initial_complete']
sem.disable_engine(lib)
try:
 sem.search(lib, 'another query')
except ValueError:
 pass
else:
 raise AssertionError('Disabled semantic search still ran')
assert len(calls) == count + 1
assert not any(name in sys.modules for name in heavy), 'Supported OpenAI pipeline imported pilot packages'
print('Supported semantics: real tokenization, full build, accounting, query/cache, and disable checks passed with fake SDK; no provider calls.')
'''
    subprocess.run(
        [str(checkout / '.venv/bin/python'), '-c', program, str(root), 'runtime-only' if runtime_only else 'installed'],
        env={**env, 'OPENAI_API_KEY': 'not-a-real-key'},
        cwd=folder,
        check=True,
    )
    assert source.read_bytes() == original


def exercise_guided_install(
    folder: Path,
    *,
    release_dir: Path | None = None,
    frontend_dist: Path | None = None,
    uv_bin: Path | None = None,
    uv_cache_dir: Path | None = None,
    uv_python_dir: Path | None = None,
    offline: bool = False,
    allow_experimental_platform: bool = False,
) -> Path:
    """Exercise the one-paste guided install strictly inside an isolated temporary HOME."""
    packager = _load_script('package_release')
    audit = _load_script('check_public_release')
    defaults = packager._install_defaults(ROOT)
    tag = defaults.normalize_release_tag(defaults.project_version(ROOT))

    if release_dir is None:
        release_dir = folder / 'local release'
        packager.package_release(
            ROOT,
            release_dir,
            tag=tag,
            frontend_dist=frontend_dist,
            include_source=True,
            include_frontend=True,
        )
    else:
        release_dir = release_dir.expanduser().resolve()

    source_archive = release_dir / defaults.source_archive_name(tag)
    frontend_archive = release_dir / defaults.frontend_archive_name(tag)
    assert audit.check_archive(source_archive, kind='source') == []
    assert audit.check_archive(frontend_archive, kind='frontend') == []

    resolved_uv = uv_bin.expanduser().resolve() if uv_bin else (Path(shutil.which('uv')).resolve() if shutil.which('uv') else None)
    if resolved_uv is None or not resolved_uv.is_file():
        raise RuntimeError('Guided install smoke test needs a local uv binary (pass --uv-bin or install uv).')

    isolated_home = folder / 'isolated home'
    isolated_home.mkdir()

    # Local stub mimicking Astral's uv installer without network access.
    uv_installer = folder / 'local-uv-installer.sh'
    uv_installer.write_text(
        '#!/bin/sh\n'
        'set -eu\n'
        '[ "${UV_NO_MODIFY_PATH:-}" = "1" ] || { echo "Expected UV_NO_MODIFY_PATH=1" >&2; exit 1; }\n'
        '[ -n "${UV_INSTALL_DIR:-}" ] || { echo "Expected UV_INSTALL_DIR" >&2; exit 1; }\n'
        'mkdir -p "$UV_INSTALL_DIR"\n'
        'cat > "$UV_INSTALL_DIR/uv" <<\'WRAPPER\'\n'
        '#!/bin/sh\n'
        f'exec {shlex.quote(str(resolved_uv))} "$@"\n'
        'WRAPPER\n'
        'chmod 755 "$UV_INSTALL_DIR/uv"\n',
        encoding='utf-8',
    )
    uv_installer.chmod(0o755)

    # Minimal PATH with zero Node, zero npm, zero Homebrew Python, zero uv.
    env = _clean_env()
    env['HOME'] = str(isolated_home)
    env['PATH'] = '/usr/bin:/bin'
    if offline:
        env['UV_OFFLINE'] = '1'
        cache_dir = uv_cache_dir or (
            Path(os.environ['UV_CACHE_DIR']) if os.environ.get('UV_CACHE_DIR') else Path.home() / '.cache' / 'uv'
        )
        python_dir = uv_python_dir or (
            Path(os.environ['UV_PYTHON_INSTALL_DIR'])
            if os.environ.get('UV_PYTHON_INSTALL_DIR')
            else Path.home() / '.local' / 'share' / 'uv' / 'python'
        )
        env['UV_CACHE_DIR'] = str(cache_dir.expanduser().resolve())
        env['UV_PYTHON_INSTALL_DIR'] = str(python_dir.expanduser().resolve())

    installer = ROOT / 'scripts' / 'install.sh'
    common_flags = ['--release-dir', str(release_dir), '--version', tag, '--no-open']
    if allow_experimental_platform or sys.platform != 'darwin':
        common_flags.append('--allow-experimental-platform')

    # 1. Declining confirmation downloads and writes nothing.
    declined = subprocess.run(
        ['/bin/sh', str(installer), *common_flags, '--uv-installer-file', str(uv_installer)],
        cwd=folder,
        env=env,
        input='\n\nno\n',
        text=True,
        capture_output=True,
        check=False,
    )
    assert declined.returncode != 0, 'Declining confirmation must stop installation.'
    assert 'SHA-256' in declined.stdout and 'no Node.js needed' in declined.stdout
    assert list(isolated_home.iterdir()) == [], f'Declined install touched isolated HOME: {list(isolated_home.iterdir())}'

    # 2. Interactive guided install with zero Node, zero Git, zero system Python 3.12+.
    installed = subprocess.run(
        ['/bin/sh', str(installer), *common_flags, '--uv-installer-file', str(uv_installer)],
        cwd=folder,
        env=env,
        input='\n\nyes\n',
        text=True,
        capture_output=True,
        check=False,
    )
    if installed.returncode != 0:
        print(installed.stdout, file=sys.stderr)
        print(installed.stderr, file=sys.stderr)
        installed.check_returncode()

    app_dir = isolated_home / 'Applications' / 'Reading Room'
    books_dir = isolated_home / 'Documents' / 'Reading Room'
    assert (isolated_home / '.local' / 'bin' / 'uv').is_file()
    for profile in ('.zshrc', '.zprofile', '.bash_profile', '.bashrc', '.profile'):
        assert not (isolated_home / profile).exists(), f'Installer modified shell profile {profile}'
    assert app_dir.is_dir() and books_dir.is_dir()
    assert (app_dir / 'src' / 'book_library' / 'frontend_dist' / 'index.html').is_file()

    # Verify pinned Python 3.12 (never Python 3.15).
    py_ver = subprocess.run(
        [str(app_dir / '.venv' / 'bin' / 'python'), '-c', 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")'],
        cwd=folder,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert py_ver == defaults.PINNED_PYTHON_SPEC, f'Expected pinned Python {defaults.PINNED_PYTHON_SPEC}, got {py_ver}'

    binding = json.loads((app_dir / '.reading-room' / 'local.json').read_text(encoding='utf-8'))
    assert binding['library_root'] == str(books_dir.resolve())
    assert binding['frontend_source'] == 'prebuilt'

    mac_app = app_dir / 'Reading Room.app'
    plist_mtime_before: float | None = None
    if sys.platform == 'darwin':
        assert mac_app.is_dir(), 'Guided install did not create Reading Room.app'
        subprocess.run(['/usr/bin/codesign', '--verify', '--strict', str(mac_app)], check=True, capture_output=True)
        plist_mtime_before = (mac_app / 'Contents' / 'Info.plist').stat().st_mtime

    doctor_out = subprocess.run(
        [str(app_dir / 'bin' / 'library'), 'doctor', '--json'],
        cwd=folder,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(doctor_out.stdout)['ok'] is True

    # 3. Checksum tamper check fails closed and preserves existing built UI.
    tampered_dir = folder / 'tampered release'
    shutil.copytree(release_dir, tampered_dir)
    tampered_frontend = tampered_dir / defaults.frontend_archive_name(tag)
    raw_bytes = bytearray(tampered_frontend.read_bytes())
    raw_bytes[-1] ^= 0xFF
    tampered_frontend.write_bytes(bytes(raw_bytes))
    tampered_run = subprocess.run(
        [
            str(app_dir / 'bin' / 'setup'),
            '--root',
            str(books_dir),
            '--non-interactive',
            '--confirm-downloads',
            '--frontend',
            'auto',
            '--frontend-release-dir',
            str(tampered_dir),
            *(['--allow-experimental-platform'] if (allow_experimental_platform or sys.platform != 'darwin') else []),
        ],
        cwd=app_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert tampered_run.returncode != 0
    assert 'Checksum verification failed' in tampered_run.stderr
    assert (app_dir / 'src' / 'book_library' / 'frontend_dist' / 'index.html').is_file()

    # 4. Re-running guided install preserves existing books, settings, local.json extras, and Reading Room.app.
    preserved_book = books_dir / 'Preserved Example' / 'Original.docx'
    write_book(preserved_book)
    preserved_bytes = preserved_book.read_bytes()

    cfg_path = books_dir / '.library' / 'config.json'
    cfg_data = json.loads(cfg_path.read_text(encoding='utf-8'))
    cfg_data['personal_setting'] = {'keep': True}
    cfg_path.write_text(json.dumps(cfg_data, indent=2) + '\n', encoding='utf-8')

    binding['custom_note'] = 'preserve-across-rerun'
    (app_dir / '.reading-room' / 'local.json').write_text(json.dumps(binding, indent=2) + '\n', encoding='utf-8')

    rerun = subprocess.run(
        ['/bin/sh', str(installer), *common_flags],
        cwd=folder,
        env=env,
        input='\n\ny\n',
        text=True,
        capture_output=True,
        check=False,
    )
    if rerun.returncode != 0:
        print(rerun.stdout, file=sys.stderr)
        print(rerun.stderr, file=sys.stderr)
        rerun.check_returncode()
    assert 'Existing Reading Room installation found' in rerun.stdout
    assert 'already installed' in rerun.stdout
    assert preserved_book.read_bytes() == preserved_bytes
    cfg_after = json.loads(cfg_path.read_text(encoding='utf-8'))
    assert cfg_after['personal_setting'] == {'keep': True}
    assert not cfg_after.get('semantic', {}).get('enabled')
    assert not cfg_after.get('metadata_review', {}).get('enabled')
    binding_after = json.loads((app_dir / '.reading-room' / 'local.json').read_text(encoding='utf-8'))
    assert binding_after['custom_note'] == 'preserve-across-rerun'
    assert binding_after['library_root'] == str(books_dir.resolve())
    if plist_mtime_before is not None:
        assert (mac_app / 'Contents' / 'Info.plist').stat().st_mtime == plist_mtime_before

    print('Guided install smoke: decline-safe, zero-Node prebuilt UI, pinned Python 3.12, tamper fail-closed, and re-run preservation passed.')
    return app_dir


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--installed', action='store_true', help='Use this already-installed clean checkout (for CI)')
    mode.add_argument('--archive', type=Path, help='Install and exercise an actual source .tar.gz instead of copying candidate files')
    mode.add_argument(
        '--guided-install',
        action='store_true',
        help='Exercise the one-paste guided installer inside an isolated temporary HOME with no Node.js',
    )
    parser.add_argument('--release-dir', type=Path, help='Local release directory for --guided-install (built automatically if omitted)')
    parser.add_argument('--frontend-dist', type=Path, help='Built frontend_dist directory to package when --release-dir is omitted')
    parser.add_argument('--uv-bin', type=Path, help='Local uv executable for --guided-install')
    parser.add_argument('--uv-cache-dir', type=Path, help='Local uv cache directory when running with --offline')
    parser.add_argument('--uv-python-dir', type=Path, help='Local uv Python install directory when running with --offline')
    parser.add_argument('--offline', action='store_true', help='Enforce UV_OFFLINE=1 (zero live internet) during --guided-install')
    parser.add_argument('--allow-experimental-platform', action='store_true', help='Allow non-macOS smoke runs')
    args = parser.parse_args()
    with TemporaryDirectory(prefix='reading-room-install-') as name:
        folder = Path(name)
        checkout = ROOT
        if args.guided_install:
            checkout = exercise_guided_install(
                folder,
                release_dir=args.release_dir,
                frontend_dist=args.frontend_dist,
                uv_bin=args.uv_bin,
                uv_cache_dir=args.uv_cache_dir,
                uv_python_dir=args.uv_python_dir,
                offline=args.offline,
                allow_experimental_platform=args.allow_experimental_platform,
            )
        elif not args.installed:
            if args.archive:
                checkout = extract_checkout(args.archive.expanduser().resolve(), folder)
            else:
                from check_public_release import candidates

                checkout = folder / 'Clean source checkout'
                for relative in candidates():
                    target = checkout / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(ROOT / relative, target)
            env = _clean_env()
            # The supported Python used to invoke this smoke may live in a managed
            # runtime rather than the interactive shell's PATH. Make that
            # installed prerequisite discoverable only in the child setup.
            python_directory = Path(getattr(sys, '_base_executable', sys.executable)).resolve().parent
            env['PATH'] = str(python_directory) + os.pathsep + env.get('PATH', '')
            cmd = [str(checkout / 'bin/setup'), '--root', str(folder / 'Setup books'), '--non-interactive', '--confirm-downloads', '--frontend', 'build']
            if args.allow_experimental_platform or sys.platform != 'darwin':
                cmd.append('--allow-experimental-platform')
            subprocess.run(cmd, env=env, cwd=checkout, check=True)
        exercise(checkout, folder)
        exercise_semantic(checkout, folder, runtime_only=not args.installed)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
