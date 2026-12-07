"""Tests for one-paste guided install, uv pinned Python, prebuilt UI checksums, and release packaging.

All tests operate strictly inside temporary directories / isolated HOME with
zero live network requests, zero live Keychain access, and synthetic assets only.
"""
from __future__ import annotations

import gc
import gzip
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tarfile
from types import SimpleNamespace
import urllib.error
import urllib.request

import pytest

from book_library import install_defaults

CHECKOUT = Path(__file__).resolve().parents[1]


def _load_script(name: str):
    spec = importlib.util.spec_from_file_location(f'test_loaded_{name}', CHECKOUT / 'scripts' / f'{name}.py')
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_synthetic_frontend_dist(folder: Path, *, index_html: str | None = None) -> Path:
    dist = folder / 'frontend_dist'
    (dist / 'assets').mkdir(parents=True, exist_ok=True)
    html = index_html or '<!doctype html><html lang="en"><title>Synthetic UI</title></html>'
    (dist / 'index.html').write_text(html, encoding='utf-8')
    (dist / 'reading-room-mark.svg').write_text('<svg viewBox="0 0 64 64"><rect rx="8"/></svg>', encoding='utf-8')
    (dist / 'third-party-notices.txt').write_text('Synthetic browser notices\n', encoding='utf-8')
    (dist / 'assets' / 'app.js').write_text('export const ready = true;\n', encoding='utf-8')
    (dist / 'assets' / 'font.woff2').write_bytes(b'wOF2synthetic')
    return dist


def _make_tar_gz_bytes(entries: list[tuple[str, bytes]], *, symlink: tuple[str, str] | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as tar:
        for name, data in entries:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(data))
        if symlink is not None:
            info = tarfile.TarInfo(symlink[0])
            info.type = tarfile.SYMTYPE
            info.linkname = symlink[1]
            tar.addfile(info)
    return buf.getvalue()


def test_install_defaults_tag_url_and_app_dir(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    assert install_defaults.PINNED_PYTHON == (3, 12)
    assert install_defaults.PINNED_PYTHON_SPEC == '3.12'
    assert install_defaults.default_app_dir() == tmp_path / 'Applications' / 'Reading Room'
    assert install_defaults.normalize_release_tag('0.1.0') == 'v0.1.0'
    assert install_defaults.normalize_release_tag('v1.2.3-rc.1') == 'v1.2.3-rc.1'
    assert install_defaults.frontend_archive_name('0.1.0') == 'reading-room-frontend-v0.1.0.tar.gz'
    assert install_defaults.source_archive_name('0.1.0') == 'reading-room-v0.1.0-source.tar.gz'
    assert install_defaults.release_base_url('0.1.0') == 'https://github.com/sethwilsonUS/reading-room/releases/download/v0.1.0'
    assert (
        install_defaults.extract_release_tag_from_url('https://github.com/sethwilsonUS/reading-room/releases/tag/v0.2.0')
        == 'v0.2.0'
    )
    for bad in ('', 'latest', '../v0.1.0', 'v0.1.0/../../evil', 'v1.0;rm -rf /'):
        with pytest.raises(ValueError, match='Invalid release tag'):
            install_defaults.normalize_release_tag(bad)
    for bad_url in (
        'http://github.com/sethwilsonUS/reading-room/releases/tag/v0.2.0',
        'https://github.com/sethwilsonUS/reading-room/releases',
        'https://github.com/sethwilsonUS/reading-room/releases/tag/not-a-tag',
        'https://github.com/sethwilsonUS/reading-room/releases/tag/v0.2.0/extra',
    ):
        with pytest.raises(ValueError):
            install_defaults.extract_release_tag_from_url(bad_url)


def test_paths_overlap_handles_dotdot_and_case_insensitive_volumes(tmp_path):
    app = tmp_path / 'Applications' / 'Reading Room'
    books = tmp_path / 'Documents' / 'Reading Room'
    assert not install_defaults.paths_overlap(app, books)
    assert install_defaults.paths_overlap(app, app)
    assert install_defaults.paths_overlap(app, app / 'Books')
    assert install_defaults.paths_overlap(app / 'Books', app)
    assert install_defaults.paths_overlap(app, tmp_path / 'Documents' / '..' / 'Applications' / 'Reading Room' / 'Books')

    # Verify case-variant overlap on case-insensitive volumes (such as macOS APFS).
    if install_defaults._is_case_insensitive_dir(tmp_path):
        # Neither exists yet.
        assert install_defaults.paths_overlap(
            tmp_path / 'Reading Room',
            tmp_path / 'reading room' / 'Books',
        )
        # App exists with one casing; books uses alternate casing.
        app.mkdir(parents=True)
        assert install_defaults.paths_overlap(
            app,
            tmp_path / 'Applications' / 'reading room' / 'Books',
        )
        assert install_defaults.paths_overlap(
            tmp_path / 'Applications' / 'reading room',
            app / 'Sub',
        )


def test_package_release_deterministic_and_audited(tmp_path):
    packager = _load_script('package_release')
    audit = _load_script('check_public_release')
    dist = _make_synthetic_frontend_dist(tmp_path / 'built')
    out1 = tmp_path / 'out1'
    out2 = tmp_path / 'out2'
    first = packager.package_release(CHECKOUT, out1, tag='v0.1.0', frontend_dist=dist)
    second = packager.package_release(CHECKOUT, out2, tag='v0.1.0', frontend_dist=dist)
    assert first['frontend'].read_bytes() == second['frontend'].read_bytes()
    assert first['source'].read_bytes() == second['source'].read_bytes()
    assert first['checksums'].read_text(encoding='utf-8') == second['checksums'].read_text(encoding='utf-8')
    checksums = packager.parse_checksums(first['checksums'].read_text(encoding='utf-8'))
    assert set(checksums) == {'reading-room-v0.1.0-source.tar.gz', 'reading-room-frontend-v0.1.0.tar.gz'}
    packager.verify_sha256(first['source'], checksums[first['source'].name])
    packager.verify_sha256(first['frontend'], checksums[first['frontend'].name])
    assert audit.check_archive(first['source'], kind='source') == []
    assert audit.check_archive(first['frontend'], kind='frontend') == []


def test_package_release_rejects_private_leak_and_symlinks(tmp_path):
    packager = _load_script('package_release')
    dist = _make_synthetic_frontend_dist(tmp_path / 'leaky')
    (dist / 'assets' / 'leak.js').write_text('const secret = "sk-' + 'x' * 36 + '";\n', encoding='utf-8')
    out_file = tmp_path / 'out' / 'frontend.tar.gz'
    with pytest.raises(ValueError, match='Private path or credential-shaped content'):
        packager.build_frontend_archive(dist, out_file, checkout=CHECKOUT)
    assert not out_file.exists()

    dist2 = _make_synthetic_frontend_dist(tmp_path / 'linked')
    (dist2 / 'assets' / 'bad.js').symlink_to(dist2 / 'index.html')
    with pytest.raises(ValueError, match='Non-regular entry'):
        packager.build_frontend_archive(dist2, out_file, checkout=CHECKOUT)
    assert not out_file.exists()


def test_setup_prebuilt_frontend_succeeds_without_node(tmp_path, monkeypatch):
    packager = _load_script('package_release')
    setup = _load_script('setup')
    dist = _make_synthetic_frontend_dist(tmp_path / 'built')
    release_dir = tmp_path / 'release'
    packager.package_release(CHECKOUT, release_dir, tag='v0.1.0', frontend_dist=dist, include_source=False, include_frontend=True)

    checkout = tmp_path / 'app'
    (checkout / 'src' / 'book_library').mkdir(parents=True)
    monkeypatch.setattr(setup.shutil, 'which', lambda name: None)
    info = setup.install_frontend(
        checkout,
        mode='auto',
        tag='v0.1.0',
        release_dir=release_dir,
        downloads_confirmed=True,
    )
    assert info['source'] == 'prebuilt'
    assert (checkout / 'src' / 'book_library' / 'frontend_dist' / 'index.html').is_file()
    assert (checkout / 'src' / 'book_library' / 'frontend_dist' / 'assets' / 'font.woff2').read_bytes() == b'wOF2synthetic'


def test_setup_checksum_mismatch_fails_closed_even_when_node_present(tmp_path, monkeypatch):
    packager = _load_script('package_release')
    setup = _load_script('setup')
    dist = _make_synthetic_frontend_dist(tmp_path / 'built')
    release_dir = tmp_path / 'release'
    produced = packager.package_release(
        CHECKOUT, release_dir, tag='v0.1.0', frontend_dist=dist, include_source=False, include_frontend=True
    )
    corrupted = bytearray(produced['frontend'].read_bytes())
    corrupted[-1] ^= 0xFF
    produced['frontend'].write_bytes(bytes(corrupted))

    checkout = tmp_path / 'app'
    existing = checkout / 'src' / 'book_library' / 'frontend_dist'
    existing.mkdir(parents=True)
    (existing / 'index.html').write_text('existing-good-ui', encoding='utf-8')

    node_called = False

    def fake_run(cmd, **kwargs):
        nonlocal node_called
        node_called = True
        return SimpleNamespace(returncode=0, stdout='v24.15.0\n')

    monkeypatch.setattr(setup.shutil, 'which', lambda name: f'/usr/bin/{name}')
    with pytest.raises(setup.IntegrityError, match='Checksum verification failed'):
        setup.install_frontend(
            checkout,
            mode='auto',
            tag='v0.1.0',
            release_dir=release_dir,
            downloads_confirmed=True,
            run=fake_run,
        )
    assert node_called is False
    assert (existing / 'index.html').read_text(encoding='utf-8') == 'existing-good-ui'


def test_setup_rejects_malformed_checksums_and_unsafe_frontend_archives(tmp_path, monkeypatch):
    setup = _load_script('setup')
    checkout = tmp_path / 'app'
    (checkout / 'src' / 'book_library').mkdir(parents=True)

    with pytest.raises(setup.IntegrityError, match='Malformed checksum'):
        setup.verify_archive_checksum(b'abc', filename='reading-room-frontend-v0.1.0.tar.gz', checksums_text='not-valid\n')

    with pytest.raises(setup.IntegrityError, match='does not list'):
        setup.verify_archive_checksum(
            b'abc',
            filename='reading-room-frontend-v0.1.0.tar.gz',
            checksums_text=f'{"0" * 64}  other-file.tar.gz\n',
        )

    symlink_tar = _make_tar_gz_bytes(
        [('frontend_dist/index.html', b'<!doctype html>')],
        symlink=('frontend_dist/link.js', '/etc/passwd'),
    )
    with pytest.raises(setup.IntegrityError, match='Non-regular entry'):
        setup.extract_verified_frontend(symlink_tar, checkout)

    escape_tar = _make_tar_gz_bytes([('frontend_dist/../escape.html', b'bad'), ('frontend_dist/index.html', b'ok')])
    with pytest.raises(setup.IntegrityError, match='escapes frontend_dist'):
        setup.extract_verified_frontend(escape_tar, checkout)

    py_tar = _make_tar_gz_bytes([('frontend_dist/index.html', b'ok'), ('frontend_dist/evil.py', b'print(1)')])
    with pytest.raises(setup.IntegrityError, match='Unexpected file type'):
        setup.extract_verified_frontend(py_tar, checkout)

    monkeypatch.setattr(setup, 'MAX_FRONTEND_UNCOMPRESSED_BYTES', 4096)
    bomb_buf = io.BytesIO()
    with gzip.GzipFile(fileobj=bomb_buf, mode='wb') as gz:
        gz.write(b'\0' * 20000)
    with pytest.raises(setup.IntegrityError, match='uncompressed size limit'):
        setup.extract_verified_frontend(bomb_buf.getvalue(), checkout)


def test_setup_https_fetcher_enforces_https_redirects_and_byte_caps():
    setup = _load_script('setup')
    with pytest.raises(ValueError, match='must use HTTPS'):
        setup.fetch_https_bytes('http://example.com/SHA256SUMS.txt', max_bytes=1024)

    handler = setup._HttpsOnlyRedirectHandler()
    req = urllib.request.Request('https://github.com/sethwilsonUS/reading-room/releases/download/v0.1.0/SHA256SUMS.txt')
    with pytest.raises(setup.IntegrityError, match='non-HTTPS'):
        handler.redirect_request(req, None, 302, 'Found', {}, 'http://insecure.example/asset')

    class FakeResp:
        def __init__(self, chunks):
            self._chunks = list(chunks)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, size=-1):
            return self._chunks.pop(0) if self._chunks else b''

    class OversizeOpener:
        def open(self, request, timeout=60):
            return FakeResp([b'a' * 600, b'b' * 600])

    with pytest.raises(setup.IntegrityError, match='exceeded 1024 bytes'):
        setup.fetch_https_bytes('https://example.com/file', max_bytes=1024, opener=OversizeOpener())

    class NotFoundOpener:
        def open(self, request, timeout=60):
            raise urllib.error.HTTPError(request.full_url, 404, 'Not Found', {}, io.BytesIO(b''))

    with pytest.raises(setup.PrebuiltUnavailableError, match='HTTP 404'):
        setup.fetch_https_bytes('https://example.com/missing', max_bytes=1024, opener=NotFoundOpener())
    gc.collect()


def test_setup_auto_falls_back_to_local_build_only_when_supported_node_present(tmp_path, monkeypatch):
    setup = _load_script('setup')
    checkout = tmp_path / 'app'
    (checkout / 'src' / 'book_library').mkdir(parents=True)

    def fake_404(url, *, max_bytes):
        raise setup.PrebuiltUnavailableError(f'Release asset unavailable at {url} (HTTP 404).')

    # Case 0: Unconfirmed remote download must fail closed and NEVER fall back to npm ci.
    monkeypatch.setattr(setup.shutil, 'which', lambda name: f'/usr/bin/{name}')
    npm_calls: list[list[str]] = []

    def good_node_run(cmd, **kwargs):
        if cmd == ['node', '--version']:
            return SimpleNamespace(returncode=0, stdout='v24.15.0\n')
        npm_calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout='')

    with pytest.raises(ValueError, match='not confirmed'):
        setup.install_frontend(
            checkout, mode='auto', tag='v0.1.0', downloads_confirmed=False, fetch_bytes=fake_404, run=good_node_run
        )
    assert npm_calls == []

    # Case 1: Node absent -> fail cleanly.
    monkeypatch.setattr(setup.shutil, 'which', lambda name: None)
    with pytest.raises(ValueError, match='no supported Node.js is available'):
        setup.install_frontend(
            checkout, mode='auto', tag='v0.1.0', downloads_confirmed=True, fetch_bytes=fake_404
        )

    # Case 2: Unsupported Node -> fail cleanly without running npm.
    monkeypatch.setattr(setup.shutil, 'which', lambda name: f'/usr/bin/{name}')

    def bad_node_run(cmd, **kwargs):
        if cmd == ['node', '--version']:
            return SimpleNamespace(returncode=0, stdout='v20.19.0\n')
        npm_calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout='')

    with pytest.raises(ValueError, match='no supported Node.js is available'):
        setup.install_frontend(
            checkout, mode='auto', tag='v0.1.0', downloads_confirmed=True, fetch_bytes=fake_404, run=bad_node_run
        )
    assert npm_calls == []

    # Case 3: Supported Node present -> falls back to local npm build.
    result = setup.install_frontend(
        checkout, mode='auto', tag='v0.1.0', downloads_confirmed=True, fetch_bytes=fake_404, run=good_node_run
    )
    assert result['source'] == 'local-build'
    assert [cmd[-1] for cmd in npm_calls] == ['ci', 'types', 'build']

    # Case 4: Explicit --frontend prebuilt never falls back even when Node is present.
    npm_calls.clear()
    with pytest.raises(setup.PrebuiltUnavailableError, match='HTTP 404'):
        setup.install_frontend(
            checkout, mode='prebuilt', tag='v0.1.0', downloads_confirmed=True, fetch_bytes=fake_404, run=good_node_run
        )
    assert npm_calls == []


def test_setup_git_checkout_auto_mode_builds_from_source_unless_overridden(tmp_path, monkeypatch):
    packager = _load_script('package_release')
    setup = _load_script('setup')
    checkout = tmp_path / 'dev-checkout'
    (checkout / '.git').mkdir(parents=True)
    (checkout / '.venv' / 'bin').mkdir(parents=True)
    (checkout / '.venv' / 'bin' / 'python').touch()
    (checkout / 'src' / 'book_library').mkdir(parents=True)
    books = tmp_path / 'books'

    # resolve_frontend_mode chooses 'build' for plain auto in a Git checkout.
    assert setup.resolve_frontend_mode(checkout, 'auto') == ('build', True)
    assert setup.resolve_frontend_mode(checkout, 'prebuilt') == ('prebuilt', False)
    assert setup.resolve_frontend_mode(checkout, 'auto', release_dir=tmp_path) == ('auto', False)
    assert setup.resolve_frontend_mode(tmp_path / 'release-install', 'auto') == ('auto', False)

    monkeypatch.setattr(setup, 'CHECKOUT', checkout)
    monkeypatch.setattr(setup.sys, 'platform', 'darwin')
    monkeypatch.setattr(setup, 'find_uv', lambda: None)
    monkeypatch.setattr(setup.shutil, 'which', lambda name: f'/usr/bin/{name}')
    monkeypatch.setattr(
        setup.sys,
        'argv',
        ['setup.py', '--root', str(books), '--non-interactive', '--confirm-downloads'],
    )
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append([str(c) for c in cmd])
        if cmd == ['node', '--version']:
            return SimpleNamespace(returncode=0, stdout='v24.15.0\n')
        if len(cmd) >= 3 and cmd[1] == '-c' and 'sys.version_info' in cmd[2]:
            return SimpleNamespace(returncode=0, stdout='3.12\n')
        if cmd[-2:] == ['doctor', '--json']:
            return SimpleNamespace(returncode=0, stdout='{"ok": true}\n')
        return SimpleNamespace(returncode=0, stdout='')

    monkeypatch.setattr(setup.subprocess, 'run', fake_run)
    assert setup.main() == 0
    npm_ops = [cmd[-1] for cmd in calls if cmd[0] == 'npm']
    assert npm_ops == ['ci', 'types', 'build']

    # Explicit --frontend prebuilt + --frontend-release-dir still works inside a Git checkout without Node.
    dist = _make_synthetic_frontend_dist(tmp_path / 'built')
    release_dir = tmp_path / 'release'
    packager.package_release(CHECKOUT, release_dir, tag='v0.1.0', frontend_dist=dist, include_source=False, include_frontend=True)
    calls.clear()
    monkeypatch.setattr(setup.shutil, 'which', lambda name: None)
    monkeypatch.setattr(
        setup.sys,
        'argv',
        [
            'setup.py',
            '--root',
            str(books),
            '--non-interactive',
            '--confirm-downloads',
            '--frontend',
            'prebuilt',
            '--frontend-release-dir',
            str(release_dir),
        ],
    )
    assert setup.main() == 0
    assert not any(cmd[0] == 'npm' for cmd in calls)
    assert (checkout / 'src' / 'book_library' / 'frontend_dist' / 'index.html').is_file()


def test_setup_interactive_decline_downloads_nothing(tmp_path, monkeypatch, capsys):
    setup = _load_script('setup')
    checkout = tmp_path / 'app'
    checkout.mkdir()
    books = tmp_path / 'books'
    monkeypatch.setattr(setup, 'CHECKOUT', checkout)
    monkeypatch.setattr(setup.sys, 'platform', 'darwin')
    monkeypatch.setattr(setup.sys, 'argv', ['setup.py', '--root', str(books)])
    monkeypatch.setattr(setup.sys.stdin, 'isatty', lambda: True)
    monkeypatch.setattr(setup, 'find_uv', lambda: '/opt/local/uv')
    monkeypatch.setattr('builtins.input', lambda prompt='': 'n')

    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if len(cmd) >= 3 and cmd[1:3] == ['python', 'find']:
            assert '--no-cache' in cmd
            return SimpleNamespace(returncode=1, stdout='')
        return SimpleNamespace(returncode=0, stdout='')

    monkeypatch.setattr(setup.subprocess, 'run', fake_run)
    assert setup.main() == 1
    out = capsys.readouterr()
    assert 'Standalone Python 3.12 via uv' in out.out
    assert 'Prebuilt web interface' in out.out
    assert 'fresh libraries start with paid AI features off' in out.out
    assert 'Setup cancelled before downloading.' in out.err
    assert not (checkout / '.venv').exists()
    assert not any('install' in str(arg) for cmd in calls for arg in cmd)


def test_setup_offline_missing_local_frontend_never_falls_back_to_npm_without_confirmation(tmp_path, monkeypatch, capsys):
    setup = _load_script('setup')
    checkout = tmp_path / 'app'
    (checkout / '.venv' / 'bin').mkdir(parents=True)
    (checkout / '.venv' / 'bin' / 'python').touch()
    (checkout / 'src' / 'book_library').mkdir(parents=True)
    books = tmp_path / 'books'
    empty_release_dir = tmp_path / 'empty-release'
    empty_release_dir.mkdir()

    monkeypatch.setattr(setup, 'CHECKOUT', checkout)
    monkeypatch.setattr(setup.sys, 'platform', 'darwin')
    monkeypatch.setattr(setup, 'find_uv', lambda: '/opt/local/uv')
    monkeypatch.setattr(setup.shutil, 'which', lambda name: f'/usr/bin/{name}')
    monkeypatch.setenv('UV_OFFLINE', '1')
    monkeypatch.setattr(
        setup.sys,
        'argv',
        [
            'setup.py',
            '--root',
            str(books),
            '--non-interactive',
            '--frontend',
            'auto',
            '--frontend-release-dir',
            str(empty_release_dir),
        ],
    )

    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append([str(c) for c in cmd])
        if cmd == ['node', '--version']:
            return SimpleNamespace(returncode=0, stdout='v24.15.0\n')
        if len(cmd) >= 3 and cmd[1] == '-c' and 'sys.version_info' in cmd[2]:
            return SimpleNamespace(returncode=0, stdout='3.12\n')
        return SimpleNamespace(returncode=0, stdout='')

    monkeypatch.setattr(setup.subprocess, 'run', fake_run)
    assert setup.main() == 1
    err = capsys.readouterr().err
    assert 'npm ci requires download confirmation' in err
    assert not any(cmd[0] == 'npm' for cmd in calls)


def test_setup_unattended_requires_confirm_downloads_before_any_network_step(tmp_path, monkeypatch, capsys):
    setup = _load_script('setup')
    checkout = tmp_path / 'app'
    (checkout / '.venv' / 'bin').mkdir(parents=True)
    (checkout / '.venv' / 'bin' / 'python').touch()
    books = tmp_path / 'books'
    monkeypatch.setattr(setup, 'CHECKOUT', checkout)
    monkeypatch.setattr(setup.sys, 'platform', 'darwin')
    monkeypatch.setattr(setup, 'find_uv', lambda: '/opt/local/uv')
    monkeypatch.setattr(setup.shutil, 'which', lambda name: f'/usr/bin/{name}')
    monkeypatch.delenv('UV_OFFLINE', raising=False)
    monkeypatch.delenv('PIP_NO_INDEX', raising=False)
    monkeypatch.setattr(setup.sys, 'argv', ['setup.py', '--root', str(books), '--non-interactive'])

    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append([str(c) for c in cmd])
        return SimpleNamespace(returncode=0, stdout='')

    monkeypatch.setattr(setup.subprocess, 'run', fake_run)
    assert setup.main() == 1
    err = capsys.readouterr().err
    assert 'unattended without confirmation' in err
    assert not any(
        cmd[0] in {'npm', '/opt/local/uv'} or (len(cmd) >= 3 and cmd[1:3] == ['-m', 'pip'])
        for cmd in calls
    )


def test_setup_uv_non_interactive_never_downloads_python_silently(tmp_path, monkeypatch, capsys):
    setup = _load_script('setup')
    checkout = tmp_path / 'app'
    checkout.mkdir()
    books = tmp_path / 'books'
    monkeypatch.setattr(setup, 'CHECKOUT', checkout)
    monkeypatch.setattr(setup.sys, 'platform', 'darwin')
    monkeypatch.setattr(setup, 'find_uv', lambda: '/opt/local/uv')
    monkeypatch.setattr(
        setup.sys, 'argv', ['setup.py', '--root', str(books), '--non-interactive', '--use-uv']
    )

    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if len(cmd) >= 3 and cmd[1:3] == ['python', 'find']:
            assert '--no-cache' in cmd
            return SimpleNamespace(returncode=1, stdout='')
        return SimpleNamespace(returncode=0, stdout='')

    monkeypatch.setattr(setup.subprocess, 'run', fake_run)
    assert setup.main() == 1
    err = capsys.readouterr().err
    assert 'unattended without confirmation' in err
    assert not any(cmd[:3] == ['/opt/local/uv', 'python', 'install'] for cmd in calls)


def test_setup_uv_confirmed_installs_pinned_312_and_opens_app(tmp_path, monkeypatch):
    packager = _load_script('package_release')
    setup = _load_script('setup')
    dist = _make_synthetic_frontend_dist(tmp_path / 'built')
    release_dir = tmp_path / 'release'
    packager.package_release(CHECKOUT, release_dir, tag='v0.1.0', frontend_dist=dist, include_source=False, include_frontend=True)

    checkout = tmp_path / 'app'
    (checkout / 'src' / 'book_library').mkdir(parents=True)
    books = tmp_path / 'books'
    monkeypatch.setattr(setup, 'CHECKOUT', checkout)
    monkeypatch.setattr(setup.sys, 'platform', 'darwin')
    monkeypatch.setattr(setup, 'find_uv', lambda: '/opt/local/uv')
    monkeypatch.setattr(setup.shutil, 'which', lambda name: None)
    monkeypatch.setattr(
        setup.sys,
        'argv',
        [
            'setup.py',
            '--root',
            str(books),
            '--non-interactive',
            '--confirm-downloads',
            '--use-uv',
            '--frontend-release-dir',
            str(release_dir),
            '--open-app',
        ],
    )

    python_installed = False
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        nonlocal python_installed
        calls.append([str(c) for c in cmd])
        if cmd[:3] == ['/opt/local/uv', 'python', 'find']:
            assert '--no-cache' in cmd
            if python_installed:
                return SimpleNamespace(returncode=0, stdout='/managed/python3.12\n')
            return SimpleNamespace(returncode=1, stdout='')
        if cmd[:3] == ['/opt/local/uv', 'python', 'install']:
            assert cmd[3] == '3.12'
            python_installed = True
            return SimpleNamespace(returncode=0, stdout='')
        if cmd[:2] == ['/opt/local/uv', 'venv']:
            (checkout / '.venv' / 'bin').mkdir(parents=True, exist_ok=True)
            (checkout / '.venv' / 'bin' / 'python').touch()
            return SimpleNamespace(returncode=0, stdout='')
        if cmd[-2:] == ['doctor', '--json']:
            return SimpleNamespace(returncode=0, stdout='{"ok": true}\n')
        return SimpleNamespace(returncode=0, stdout='')

    monkeypatch.setattr(setup.subprocess, 'run', fake_run)
    assert setup.main() == 0
    assert ['/opt/local/uv', 'python', 'install', '3.12'] in calls
    assert any(cmd[:3] == ['/opt/local/uv', 'pip', 'install'] for cmd in calls)
    assert any('build_mac_app.py' in arg for cmd in calls for arg in cmd)
    assert ['/usr/bin/open', str(checkout / 'Reading Room.app')] in calls
    assert (checkout / 'src' / 'book_library' / 'frontend_dist' / 'index.html').is_file()


def test_setup_rejects_app_inside_books_books_inside_app_and_case_variant(tmp_path, monkeypatch, capsys):
    setup = _load_script('setup')
    parent = tmp_path / 'shared'
    checkout = parent / 'Reading Room'
    checkout.mkdir(parents=True)
    monkeypatch.setattr(setup, 'CHECKOUT', checkout)
    monkeypatch.setattr(setup.sys, 'platform', 'darwin')
    monkeypatch.setattr(setup, 'find_uv', lambda: None)
    monkeypatch.setattr(setup.subprocess, 'run', lambda cmd, **kwargs: SimpleNamespace(returncode=0, stdout=''))

    # App inside books
    monkeypatch.setattr(setup.sys, 'argv', ['setup.py', '--root', str(parent), '--non-interactive', '--confirm-downloads'])
    assert setup.main() == 1
    assert 'separate from the application folder' in capsys.readouterr().err

    # Books inside app
    monkeypatch.setattr(setup.sys, 'argv', ['setup.py', '--root', str(checkout / 'books'), '--non-interactive', '--confirm-downloads'])
    assert setup.main() == 1
    assert 'separate from the application folder' in capsys.readouterr().err

    # Case-variant nesting on case-insensitive macOS APFS
    if install_defaults._is_case_insensitive_dir(parent):
        monkeypatch.setattr(
            setup.sys,
            'argv',
            ['setup.py', '--root', str(parent / 'reading room' / 'Books'), '--non-interactive', '--confirm-downloads'],
        )
        assert setup.main() == 1
        assert 'separate from the application folder' in capsys.readouterr().err


def test_bin_setup_prefers_uv_pinned_312_and_blocks_silent_download(tmp_path):
    checkout = tmp_path / 'checkout'
    (checkout / 'bin').mkdir(parents=True)
    (checkout / 'scripts').mkdir(parents=True)
    (checkout / 'bin' / 'setup').write_text((CHECKOUT / 'bin' / 'setup').read_text(encoding='utf-8'), encoding='utf-8')
    (checkout / 'bin' / 'setup').chmod(0o755)
    (checkout / 'scripts' / 'setup.py').write_text('import sys; print("INVOKED:" + sys.executable)\n', encoding='utf-8')

    fake_bin = tmp_path / 'fake-bin'
    fake_bin.mkdir()
    fake_py312 = fake_bin / 'managed-py312'
    fake_py312.write_text('#!/bin/sh\nprintf "PY312:%s\\n" "$*"\n', encoding='utf-8')
    fake_py312.chmod(0o755)
    fake_py315 = fake_bin / 'python3.15'
    fake_py315.write_text('#!/bin/sh\nprintf "PY315:%s\\n" "$*"\n', encoding='utf-8')
    fake_py315.chmod(0o755)

    # Case 1: uv finds local 3.12 (with --no-cache) -> preferred over python3.15 on PATH.
    uv_found = fake_bin / 'uv-found'
    uv_found.write_text(
        '#!/bin/sh\n'
        'if [ "$1" = "python" ] && [ "$2" = "find" ] && [ "$3" = "--no-cache" ] && [ "$4" = "--no-python-downloads" ] && [ "$5" = "3.12" ]; then\n'
        f'  echo {shlex.quote(str(fake_py312))}\n'
        '  exit 0\n'
        'fi\n'
        'exit 1\n',
        encoding='utf-8',
    )
    uv_found.chmod(0o755)
    env = {'HOME': str(tmp_path / 'home'), 'PATH': f'{fake_bin}:/usr/bin:/bin', 'READING_ROOM_UV_BIN': str(uv_found)}
    res = subprocess.run([str(checkout / 'bin' / 'setup'), '--non-interactive'], env=env, capture_output=True, text=True, check=True)
    assert res.stdout.startswith('PY312:')

    # Case 2: Isolated minimal PATH excluding host /usr/bin/python3.12 (e.g. Ubuntu CI) ->
    # --non-interactive refuses silent Python download via uv.
    minimal_bin = tmp_path / 'minimal-bin'
    minimal_bin.mkdir()
    dirname_bin = shutil.which('dirname')
    assert dirname_bin is not None
    (minimal_bin / 'dirname').symlink_to(dirname_bin)
    uv_missing = fake_bin / 'uv-missing'
    uv_missing.write_text('#!/bin/sh\nexit 1\n', encoding='utf-8')
    uv_missing.chmod(0o755)
    env2 = {'HOME': str(tmp_path / 'home'), 'PATH': str(minimal_bin), 'READING_ROOM_UV_BIN': str(uv_missing)}
    for minor in (12, 13, 14, 15):
        assert shutil.which(f'python3.{minor}', path=env2['PATH']) is None
    res2 = subprocess.run([str(checkout / 'bin' / 'setup'), '--non-interactive'], env=env2, capture_output=True, text=True, check=False)
    assert res2.returncode != 0
    assert 'will not download Python silently' in res2.stderr

    # Case 3: Invalid --python version is rejected before invoking uv.
    res3 = subprocess.run([str(checkout / 'bin' / 'setup'), '--python', '3.11'], env=env, capture_output=True, text=True, check=False)
    assert res3.returncode != 0
    assert 'Unsupported Python version' in res3.stderr


def test_install_sh_guards_decline_git_unowned_dir_and_paths(tmp_path):
    installer = CHECKOUT / 'scripts' / 'install.sh'
    home = tmp_path / 'isolated home'
    home.mkdir()
    env = {'HOME': str(home), 'PATH': '/usr/bin:/bin'}
    platform_flag = ['--allow-experimental-platform'] if sys.platform != 'darwin' else []

    # 1. Interactive decline creates nothing and shows honest fresh-vs-existing AI wording.
    declined = subprocess.run(
        ['/bin/sh', str(installer), *platform_flag, '--no-open'],
        cwd=tmp_path,
        env=env,
        input='\n\n\n',
        text=True,
        capture_output=True,
        check=False,
    )
    assert declined.returncode != 0
    assert 'releases/latest' in declined.stdout
    assert 'fresh libraries start with paid AI features off' in declined.stdout
    assert 'existing library permissions and settings are preserved' in declined.stdout
    assert 'Download these files and install The Reading Room?' in declined.stdout
    assert 'Installation cancelled' in declined.stdout
    assert list(home.iterdir()) == []

    # 1b. Declining when real local uv is on PATH STILL writes zero ~/.cache/uv files to isolated HOME.
    real_uv = shutil.which('uv')
    if real_uv:
        env_with_uv = {'HOME': str(home), 'PATH': f'{Path(real_uv).parent}:/usr/bin:/bin'}
        declined_uv = subprocess.run(
            ['/bin/sh', str(installer), *platform_flag, '--no-open'],
            cwd=tmp_path,
            env=env_with_uv,
            input='\n\nno\n',
            text=True,
            capture_output=True,
            check=False,
        )
        assert declined_uv.returncode != 0
        assert list(home.iterdir()) == [], f'Pre-confirmation uv probe created files: {list(home.iterdir())}'

    # 2. --non-interactive without --yes fails closed.
    non_int = subprocess.run(
        ['/bin/sh', str(installer), *platform_flag, '--non-interactive', '--no-open'],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert non_int.returncode != 0
    assert 'requires --yes' in non_int.stderr
    assert list(home.iterdir()) == []

    # 3. Refuses to overwrite a developer Git checkout.
    git_dir = home / 'dev-checkout'
    (git_dir / '.git').mkdir(parents=True)
    refused_git = subprocess.run(
        ['/bin/sh', str(installer), *platform_flag, '--app-dir', str(git_dir), '--non-interactive', '--yes', '--no-open'],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert refused_git.returncode != 0
    assert 'Git developer checkout' in refused_git.stderr

    # 4. Refuses non-empty unrelated non-Git folder containing user files BEFORE downloading.
    unowned_dir = home / 'My Existing Folder'
    unowned_dir.mkdir()
    (unowned_dir / 'README.md').write_text('personal user notes', encoding='utf-8')
    refused_unowned = subprocess.run(
        ['/bin/sh', str(installer), *platform_flag, '--app-dir', str(unowned_dir), '--non-interactive', '--yes', '--no-open'],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert refused_unowned.returncode != 0
    assert 'not a managed Reading Room installation' in refused_unowned.stderr
    assert (unowned_dir / 'README.md').read_text(encoding='utf-8') == 'personal user notes'

    # 5. Refuses books folder overlapping app folder (direct, .. traversal, and macOS case variant).
    for books_arg in (
        str(home / 'App' / 'Books'),
        str(home / 'Documents' / '..' / 'App' / 'Books'),
        *([str(home / 'app' / 'Books')] if sys.platform == 'darwin' else []),
    ):
        refused_nested = subprocess.run(
            [
                '/bin/sh',
                str(installer),
                *platform_flag,
                '--app-dir',
                str(home / 'App'),
                '--books-dir',
                books_arg,
                '--non-interactive',
                '--yes',
                '--no-open',
            ],
            cwd=tmp_path,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        assert refused_nested.returncode != 0, f'Expected overlap rejection for {books_arg}'
        assert 'separate from the Reading Room app folder' in refused_nested.stderr


def test_install_sh_end_to_end_isolated_home_dual_verify_collision_and_rerun(tmp_path):
    """Exercise scripts/install.sh end-to-end inside isolated HOME: auto tag, dual verify, collision guard, rerun."""
    installer = CHECKOUT / 'scripts' / 'install.sh'
    home = tmp_path / 'isolated home'
    home.mkdir()
    setup_log = tmp_path / 'setup-calls.log'

    def write_release(
        rdir: Path,
        tag: str,
        extra_files: dict[str, bytes],
        *,
        frontend_entries: list[tuple[str, bytes]] | None = None,
        corrupt_frontend_checksum: bool = False,
        fail_setup_after_ui_write: bool = False,
    ) -> Path:
        rdir.mkdir(parents=True, exist_ok=True)
        src_name = f'reading-room-{tag}-source.tar.gz'
        fe_name = f'reading-room-frontend-{tag}.tar.gz'
        fail_tail = 'echo "Simulated mid-update setup failure" >&2\nexit 42\n' if fail_setup_after_ui_write else ''
        setup_stub = (
            '#!/bin/sh\n'
            'set -eu\n'
            f'printf "%s\\n" "$*" >> {shlex.quote(str(setup_log))}\n'
            'APP=$(CDPATH= cd -P -- "$(dirname -- "$0")/.." && pwd)\n'
            'mkdir -p "$APP/.reading-room" "$APP/src/book_library/frontend_dist"\n'
            f'printf "%s" "{tag}-ui" > "$APP/src/book_library/frontend_dist/index.html"\n'
            'if [ ! -f "$APP/.reading-room/local.json" ]; then\n'
            '  printf \'{"schema_version": 1, "library_root": "%s", "keep_key": "yes"}\\n\' "$HOME/Documents/Reading Room" > "$APP/.reading-room/local.json"\n'
            'fi\n'
            + fail_tail
        ).encode('utf-8')
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode='w:gz') as tar:
            all_files = {
                f'reading-room-{tag}/bin/setup': (setup_stub, 0o755),
                f'reading-room-{tag}/pyproject.toml': (b'[project]\nversion = "0.2.0"\n', 0o644),
                **{f'reading-room-{tag}/{k}': (v, 0o644) for k, v in extra_files.items()},
            }
            for name, (data, mode) in sorted(all_files.items()):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mode = mode
                tar.addfile(info, io.BytesIO(data))
        src_bytes = buf.getvalue()
        fe_bytes = _make_tar_gz_bytes(frontend_entries or [('frontend_dist/index.html', f'{tag}-ui'.encode())])
        fe_hash = hashlib.sha256(fe_bytes).hexdigest()
        if corrupt_frontend_checksum:
            mutated = bytearray(fe_bytes)
            mutated[-1] ^= 0xFF
            fe_bytes = bytes(mutated)
        (rdir / src_name).write_bytes(src_bytes)
        (rdir / fe_name).write_bytes(fe_bytes)
        (rdir / 'SHA256SUMS.txt').write_text(
            f'{fe_hash}  {fe_name}\n'
            f'{hashlib.sha256(src_bytes).hexdigest()}  {src_name}\n',
            encoding='utf-8',
        )
        return rdir

    rel_v1_dir = write_release(tmp_path / 'rel-v1', 'v0.1.0', {'docs/old.txt': b'v1-old', 'docs/keep.txt': b'v1'})
    rel_v2_bad_fe_hash = write_release(
        tmp_path / 'rel-v2-bad-hash',
        'v0.2.0',
        {'docs/keep.txt': b'v2', 'docs/new.txt': b'v2-new'},
        corrupt_frontend_checksum=True,
    )
    rel_v2_bad_fe_type = write_release(
        tmp_path / 'rel-v2-bad-type',
        'v0.2.0',
        {'docs/keep.txt': b'v2', 'docs/new.txt': b'v2-new'},
        frontend_entries=[('frontend_dist/index.html', b'v2'), ('frontend_dist/evil.py', b'bad')],
    )
    rel_v2_fail_setup = write_release(
        tmp_path / 'rel-v2-fail-setup',
        'v0.2.0',
        {'docs/keep.txt': b'v2', 'docs/new.txt': b'v2-new'},
        fail_setup_after_ui_write=True,
    )
    rel_v2_good = write_release(tmp_path / 'rel-v2-good', 'v0.2.0', {'docs/keep.txt': b'v2', 'docs/new.txt': b'v2-new'})

    uv_installer = tmp_path / 'fake-uv-install.sh'
    py_installed_marker = tmp_path / 'py312-installed'
    uv_installer.write_text(
        '#!/bin/sh\n'
        'set -eu\n'
        '[ "${UV_NO_MODIFY_PATH:-}" = "1" ] || exit 91\n'
        'mkdir -p "$UV_INSTALL_DIR"\n'
        'cat > "$UV_INSTALL_DIR/uv" <<\'EOF\'\n'
        '#!/bin/sh\n'
        'set -eu\n'
        f'MARKER={shlex.quote(str(py_installed_marker))}\n'
        f'PY={shlex.quote(sys.executable)}\n'
        'if [ "$1" = "python" ] && [ "$2" = "find" ]; then\n'
        '  [ -f "$MARKER" ] || exit 1\n'
        '  printf "%s\\n" "$PY"\n'
        '  exit 0\n'
        'fi\n'
        'if [ "$1" = "python" ] && [ "$2" = "install" ]; then\n'
        '  [ "$3" = "3.12" ] || exit 92\n'
        '  : > "$MARKER"\n'
        '  exit 0\n'
        'fi\n'
        'exit 0\n'
        'EOF\n'
        'chmod 755 "$UV_INSTALL_DIR/uv"\n',
        encoding='utf-8',
    )
    uv_installer.chmod(0o755)

    env = {'HOME': str(home), 'PATH': '/usr/bin:/bin'}
    platform_flag = ['--allow-experimental-platform'] if sys.platform != 'darwin' else []

    # 0. Fresh install that runs real Python (creating src/book_library/__pycache__ via setup.py's
    # _install_defaults() loader plus .venv/.agents/frontend_dist/Reading Room.app) and then fails
    # mid-setup must clean up completely so re-running the exact same install command succeeds.
    rel_fresh_fail = write_release(
        tmp_path / 'rel-fresh-fail',
        'v0.1.0',
        {'docs/old.txt': b'v1-old'},
        fail_setup_after_ui_write=True,
    )
    fresh_fail_src = rel_fresh_fail / 'reading-room-v0.1.0-source.tar.gz'
    fresh_fail_fe = rel_fresh_fail / 'reading-room-frontend-v0.1.0.tar.gz'
    pycache_canary = tmp_path / 'pycache-created.txt'
    # Run the real scripts/setup.py with real Python so importlib.util.spec_from_file_location +
    # exec_module() actually writes src/book_library/__pycache__, then fails at manage_skills/uv.
    fresh_fail_setup_wrapper = (
        '#!/bin/sh\n'
        'set -eu\n'
        'APP=$(CDPATH= cd -P -- "$(dirname -- "$0")/.." && pwd)\n'
        'mkdir -p "$APP/.venv/bin" "$APP/.agents/skills" "$APP/Reading Room.app" "$APP/src/book_library/frontend_dist" "$APP/.reading-room"\n'
        ': > "$APP/.venv/bin/python"\n'
        'printf "partial" > "$APP/src/book_library/frontend_dist/index.html"\n'
        f'{shlex.quote(sys.executable)} "$APP/scripts/setup.py" --root "$HOME/Documents/Reading Room" --non-interactive --confirm-downloads --allow-experimental-platform --frontend prebuilt --frontend-release-dir "$APP/missing-release-dir" || rc=$?\n'
        f'test -d "$APP/src/book_library/__pycache__" && printf "yes" > {shlex.quote(str(pycache_canary))}\n'
        'exit "${rc:-42}"\n'
    ).encode('utf-8')
    fresh_buf = io.BytesIO()
    with tarfile.open(fileobj=fresh_buf, mode='w:gz') as tar:
        for name, (data, mode) in (
            ('reading-room-v0.1.0/bin/setup', (fresh_fail_setup_wrapper, 0o755)),
            ('reading-room-v0.1.0/scripts/setup.py', ((CHECKOUT / 'scripts' / 'setup.py').read_bytes(), 0o644)),
            ('reading-room-v0.1.0/scripts/manage_skills.py', (b'raise SystemExit(0)\n', 0o644)),
            (
                'reading-room-v0.1.0/src/book_library/install_defaults.py',
                ((CHECKOUT / 'src' / 'book_library' / 'install_defaults.py').read_bytes(), 0o644),
            ),
            ('reading-room-v0.1.0/pyproject.toml', (b'[project]\nversion = "0.1.0"\n', 0o644)),
            ('reading-room-v0.1.0/docs/old.txt', (b'v1-old', 0o644)),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode
            tar.addfile(info, io.BytesIO(data))
    fresh_src_bytes = fresh_buf.getvalue()
    fresh_fail_src.write_bytes(fresh_src_bytes)
    (rel_fresh_fail / 'SHA256SUMS.txt').write_text(
        f'{hashlib.sha256(fresh_fail_fe.read_bytes()).hexdigest()}  {fresh_fail_fe.name}\n'
        f'{hashlib.sha256(fresh_src_bytes).hexdigest()}  {fresh_fail_src.name}\n',
        encoding='utf-8',
    )
    app_dir = home / 'Applications' / 'Reading Room'
    fresh_failed = subprocess.run(
        [
            '/bin/sh',
            str(installer),
            *platform_flag,
            '--release-dir',
            str(rel_fresh_fail),
            '--uv-installer-file',
            str(uv_installer),
            '--non-interactive',
            '--yes',
            '--no-open',
        ],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert fresh_failed.returncode != 0
    assert pycache_canary.read_text(encoding='utf-8') == 'yes', 'Real setup.py must have created src/book_library/__pycache__'
    assert not app_dir.exists(), f'Fresh failed install left artifacts behind: {list(app_dir.rglob("*")) if app_dir.exists() else []}'

    # 0b. Existing empty app_dir also stays empty (not deleted) after a failed fresh install with __pycache__.
    empty_app_dir = home / 'Applications' / 'Empty Target'
    empty_app_dir.mkdir(parents=True)
    pycache_canary.unlink()
    empty_failed = subprocess.run(
        [
            '/bin/sh',
            str(installer),
            *platform_flag,
            '--app-dir',
            str(empty_app_dir),
            '--release-dir',
            str(rel_fresh_fail),
            '--non-interactive',
            '--yes',
            '--no-open',
        ],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert empty_failed.returncode != 0
    assert pycache_canary.read_text(encoding='utf-8') == 'yes'
    assert empty_app_dir.is_dir() and list(empty_app_dir.iterdir()) == []

    # 1. Immediately retrying the exact same install with a healthy release succeeds (resolves v0.1.0 from SHA256SUMS.txt).
    res1 = subprocess.run(
        [
            '/bin/sh',
            str(installer),
            *platform_flag,
            '--release-dir',
            str(rel_v1_dir),
            '--uv-installer-file',
            str(uv_installer),
            '--no-open',
        ],
        cwd=tmp_path,
        env=env,
        input='\n\nyes\n',
        text=True,
        capture_output=True,
        check=True,
    )
    assert (home / '.local' / 'bin' / 'uv').is_file()
    assert py_installed_marker.is_file()
    assert (app_dir / 'docs' / 'old.txt').read_text(encoding='utf-8') == 'v1-old'
    assert (app_dir / 'src' / 'book_library' / 'frontend_dist' / 'index.html').read_text(encoding='utf-8') == 'v0.1.0-ui'
    assert 'Verified reading-room-v0.1.0-source.tar.gz' in res1.stdout
    assert 'Verified reading-room-frontend-v0.1.0.tar.gz' in res1.stdout
    first_call = setup_log.read_text(encoding='utf-8').splitlines()[0]
    assert '--use-uv' in first_call and '--python 3.12' in first_call and '--frontend prebuilt' in first_call

    (app_dir / '.venv' / 'bin').mkdir(parents=True)
    (app_dir / '.venv' / 'bin' / 'sentinel').write_text('keep-venv', encoding='utf-8')
    (app_dir / 'Reading Room.app').mkdir()
    (app_dir / 'Reading Room.app' / 'sentinel').write_text('keep-app', encoding='utf-8')

    # 2. Failed v0.2.0 frontend verification (bad checksum OR unsafe tar entry) must leave live v0.1.0 completely intact!
    for bad_rel, expected_err in (
        (rel_v2_bad_fe_hash, 'SHA-256 verification failed'),
        (rel_v2_bad_fe_type, 'Unexpected file type in frontend archive'),
    ):
        failed = subprocess.run(
            ['/bin/sh', str(installer), *platform_flag, '--release-dir', str(bad_rel), '--non-interactive', '--yes', '--no-open'],
            cwd=tmp_path,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        assert failed.returncode != 0
        assert expected_err in failed.stderr
        assert (app_dir / 'docs' / 'old.txt').read_text(encoding='utf-8') == 'v1-old'
        assert (app_dir / 'docs' / 'keep.txt').read_text(encoding='utf-8') == 'v1'
        assert not (app_dir / 'docs' / 'new.txt').exists()
        assert (app_dir / 'src' / 'book_library' / 'frontend_dist' / 'index.html').read_text(encoding='utf-8') == 'v0.1.0-ui'
        manifest = json.loads((app_dir / '.reading-room' / 'release-manifest.json').read_text(encoding='utf-8'))
        assert manifest['release_tag'] == 'v0.1.0'

    # 3. Unowned user file colliding with a new v0.2.0 path fails closed before mutating anything.
    (app_dir / 'docs' / 'new.txt').write_text('my custom file', encoding='utf-8')
    collision = subprocess.run(
        ['/bin/sh', str(installer), *platform_flag, '--release-dir', str(rel_v2_good), '--non-interactive', '--yes', '--no-open'],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert collision.returncode != 0
    assert 'unowned existing file' in collision.stderr
    assert (app_dir / 'docs' / 'new.txt').read_text(encoding='utf-8') == 'my custom file'
    assert (app_dir / 'docs' / 'keep.txt').read_text(encoding='utf-8') == 'v1'
    (app_dir / 'docs' / 'new.txt').unlink()

    # 3b. If bin/setup fails mid-update, install.sh rolls back source files, frontend_dist, and release-manifest.json
    # while leaving user local.json, .venv, and Reading Room.app untouched.
    setup_fail = subprocess.run(
        ['/bin/sh', str(installer), *platform_flag, '--release-dir', str(rel_v2_fail_setup), '--non-interactive', '--yes', '--no-open'],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert setup_fail.returncode == 42
    assert 'restoring previous Reading Room installation files' in setup_fail.stderr
    assert (app_dir / 'docs' / 'old.txt').read_text(encoding='utf-8') == 'v1-old'
    assert (app_dir / 'docs' / 'keep.txt').read_text(encoding='utf-8') == 'v1'
    assert not (app_dir / 'docs' / 'new.txt').exists()
    assert (app_dir / 'src' / 'book_library' / 'frontend_dist' / 'index.html').read_text(encoding='utf-8') == 'v0.1.0-ui'
    assert (app_dir / '.venv' / 'bin' / 'sentinel').read_text(encoding='utf-8') == 'keep-venv'
    assert (app_dir / 'Reading Room.app' / 'sentinel').read_text(encoding='utf-8') == 'keep-app'
    assert json.loads((app_dir / '.reading-room' / 'local.json').read_text(encoding='utf-8'))['keep_key'] == 'yes'
    manifest_after_rb = json.loads((app_dir / '.reading-room' / 'release-manifest.json').read_text(encoding='utf-8'))
    assert manifest_after_rb['release_tag'] == 'v0.1.0'

    # 4. Clean upgrade to v0.2.0 preserves local.json, .venv, Reading Room.app, and prunes obsolete v0.1.0 file.
    res2 = subprocess.run(
        ['/bin/sh', str(installer), *platform_flag, '--release-dir', str(rel_v2_good), '--no-open'],
        cwd=tmp_path,
        env=env,
        input='\n\ny\n',
        text=True,
        capture_output=True,
        check=True,
    )
    assert 'Existing Reading Room installation found' in res2.stdout
    assert 'already installed' in res2.stdout
    assert (app_dir / 'docs' / 'keep.txt').read_text(encoding='utf-8') == 'v2'
    assert (app_dir / 'docs' / 'new.txt').read_text(encoding='utf-8') == 'v2-new'
    assert not (app_dir / 'docs' / 'old.txt').exists()
    assert (app_dir / 'src' / 'book_library' / 'frontend_dist' / 'index.html').read_text(encoding='utf-8') == 'v0.2.0-ui'
    assert (app_dir / '.venv' / 'bin' / 'sentinel').read_text(encoding='utf-8') == 'keep-venv'
    assert (app_dir / 'Reading Room.app' / 'sentinel').read_text(encoding='utf-8') == 'keep-app'
    assert json.loads((app_dir / '.reading-room' / 'local.json').read_text(encoding='utf-8'))['keep_key'] == 'yes'
    manifest_v2 = json.loads((app_dir / '.reading-room' / 'release-manifest.json').read_text(encoding='utf-8'))
    assert manifest_v2['release_tag'] == 'v0.2.0'


def test_release_workflow_and_installer_security_invariants():
    workflow = (CHECKOUT / '.github' / 'workflows' / 'release.yml').read_text(encoding='utf-8')
    assert "tags:\n      - 'v*'" in workflow
    assert 'scripts/package_release.py' in workflow
    assert 'sha256sum -c SHA256SUMS.txt' in workflow
    assert 'scripts/check_public_release.py --archive "dist/release/reading-room-${RELEASE_TAG}-source.tar.gz" --archive-kind source' in workflow
    assert 'scripts/check_public_release.py --archive "dist/release/reading-room-frontend-${RELEASE_TAG}.tar.gz" --archive-kind frontend' in workflow
    assert '--confirm-downloads' in workflow
    assert 'gh release' in workflow

    in_run = False
    run_indent = 0
    for line in workflow.splitlines():
        stripped = line.lstrip()
        indent = len(line) - len(stripped)
        if stripped.startswith('run:'):
            in_run = True
            run_indent = indent
            assert '${{' not in stripped
            continue
        if in_run:
            if stripped and indent <= run_indent:
                in_run = False
            else:
                assert '${{' not in line, f'Unsafe GitHub expression inside run block: {line!r}'

    installer = (CHECKOUT / 'scripts' / 'install.sh').read_text(encoding='utf-8')
    assert "--proto '=https' --proto-redir '=https'" in installer
    assert 'python find --no-cache --no-python-downloads' in installer
