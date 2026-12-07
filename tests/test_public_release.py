"""The publication audit checks staged bytes and modes, not a cleaned worktree."""
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tomllib
import zipfile

import pathspec
import pytest


@pytest.fixture
def audit(tmp_path, monkeypatch):
    source = Path(__file__).resolve().parents[1] / 'scripts/check_public_release.py'
    spec = importlib.util.spec_from_file_location('public_release_audit', source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, 'ROOT', tmp_path)
    subprocess.run(['git', 'init', '--quiet', str(tmp_path)], check=True)
    return module


def stage(audit, name):
    subprocess.run(['git', 'add', '--', name], cwd=audit.ROOT, check=True)


def test_staged_secret_cannot_be_hidden_by_clean_working_copy(audit):
    path = audit.ROOT / 'README.md'
    path.write_text('sk-' + 'x' * 40)
    stage(audit, 'README.md')
    path.write_text('Clean working copy')
    assert audit.check_index() == ['Private path or credential-shaped content: README.md']
    stage(audit, 'README.md')
    assert audit.check_index() == []


def test_staged_symlink_cannot_be_hidden_by_regular_working_file(audit):
    path = audit.ROOT / 'README.md'
    path.symlink_to('missing-target')
    stage(audit, 'README.md')
    path.unlink()
    path.write_text('A regular working file')
    assert audit.check_index() == ['Non-regular Git index entry: README.md']


def test_deleted_working_file_still_audits_staged_bytes(audit):
    path = audit.ROOT / 'README.md'
    path.write_text('Publishable content')
    stage(audit, 'README.md')
    path.unlink()
    assert audit.check_index() == []


def test_index_rejects_outside_allowlist_and_empty_selection(audit):
    assert audit.check_index() == ['No public files selected']
    (audit.ROOT / 'private.txt').write_text('Even harmless content stays excluded')
    stage(audit, 'private.txt')
    assert audit.check_index() == ['Outside public allowlist: private.txt']


@pytest.mark.parametrize('name', ['tests/.library/config.json', 'docs/reports/research.md',
                                  'frontend/src/.env.local', 'docs/books/notes.md'])
def test_private_state_is_excluded_even_inside_public_trees(audit, name):
    assert not audit.allowed(name)
    assert audit.allowed('.env.example')


def test_source_archive_cannot_silently_omit_skill_sources(audit, tmp_path, monkeypatch, capsys):
    skill = tmp_path / 'skills' / 'library-search' / 'SKILL.md'
    skill.parent.mkdir(parents=True)
    skill.write_text('The complete skill belongs in the source archive.')
    archive = tmp_path / 'source.tar.gz'
    for include_skill in (False, True):
        with tarfile.open(archive, 'w:gz') as tar:
            for name, data in [('README.md', b'Reading Room'), *([('skills/library-search/SKILL.md', skill.read_bytes())] if include_skill else [])]:
                member = tarfile.TarInfo('reading-room/' + name)
                member.size = len(data)
                tar.addfile(member, io.BytesIO(data))
        monkeypatch.setattr('sys.argv', ['check_public_release.py', '--archive', str(archive)])
        assert audit.main() == (0 if include_skill else 1)
        output = capsys.readouterr()
        if not include_skill:
            assert 'Source archive lacks skill file: skills/library-search/SKILL.md' in output.err


def _covered_by_sdist(entry: str, spec: pathspec.GitIgnoreSpec, *, is_dir: bool = False) -> bool:
    if not is_dir and entry == 'pyproject.toml':
        return True
    return spec.match_file(f'{entry}/' if is_dir else entry)


def test_release_manifest_entries_exist_and_align_with_sdist():
    """Every public manifest file and tree is unique, present, and covered by sdist includes."""
    repo_root = Path(__file__).resolve().parents[1]
    manifest = json.loads((repo_root / '.release-files.json').read_text(encoding='utf-8'))
    pyproject = tomllib.loads((repo_root / 'pyproject.toml').read_text(encoding='utf-8'))
    files = manifest['files']
    trees = manifest['trees']
    assert len(files) == len(set(files))
    assert len(trees) == len(set(trees))
    for name in files:
        target = repo_root / name
        assert target.is_file() and not target.is_symlink(), f'Missing or symlinked manifest file: {name}'
    for tree in trees:
        target = repo_root / tree
        assert target.is_dir() and not target.is_symlink(), f'Missing or symlinked manifest tree: {tree}'
    sdist_spec = pathspec.GitIgnoreSpec.from_lines(
        pyproject['tool']['hatch']['build']['targets']['sdist']['include']
    )
    uncovered = [
        *[name for name in files if not _covered_by_sdist(name, sdist_spec, is_dir=False)],
        *[tree for tree in trees if not _covered_by_sdist(tree, sdist_spec, is_dir=True)],
    ]
    assert uncovered == []


def test_sdist_matcher_handles_gitignore_include_rules():
    """Matcher follows Hatchling's GitIgnoreSpec rules for globs, dirs, wildcards, and negations."""
    spec = pathspec.GitIgnoreSpec.from_lines
    assert _covered_by_sdist('frontend/.prettierrc.json', spec(['/frontend/*.json']))
    assert not _covered_by_sdist('frontend/sub/config.json', spec(['/frontend/*.json']))
    assert _covered_by_sdist('frontend/.prettierrc.json', spec(['/frontend/**/*.json']))
    assert _covered_by_sdist('frontend/a/b/config.json', spec(['/frontend/**/*.json']))
    assert not _covered_by_sdist('docs/config.json', spec(['/frontend/**/*.json']))
    assert not _covered_by_sdist('frontend/.prettierrc.json', spec(['/frontend/*.json/']))
    assert not _covered_by_sdist(
        'frontend/.prettierrc.json',
        spec(['/frontend/**/*.json', '!/frontend/.prettierrc.json']),
    )
    assert _covered_by_sdist('scripts/setup.py', spec(['/scr*']))
    assert _covered_by_sdist('README.md', spec(['**/*.md']))
    assert _covered_by_sdist('docs/development.md', spec(['**/*.md']))
    assert _covered_by_sdist('README.md', spec(['/README.md']))
    assert not _covered_by_sdist('skills/README.md', spec(['/README.md']))
    assert _covered_by_sdist('skills/README.md', spec(['README.md']))
    assert _covered_by_sdist('src/book_library', spec(['/src/book_library/']), is_dir=True)
    assert _covered_by_sdist('src/book_library/cli.py', spec(['/src/book_library/']))
    assert not _covered_by_sdist('src/book_library_extra/cli.py', spec(['/src/book_library']))
    assert _covered_by_sdist('pyproject.toml', spec([]))
    assert not _covered_by_sdist('pyproject.toml', spec([]), is_dir=True)


def _write_tar(path: Path, files: list[tuple[str, bytes]], *, symlink: tuple[str, str] | None = None) -> None:
    with tarfile.open(path, 'w:gz') as tar:
        for name, data in files:
            member = tarfile.TarInfo(name)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
        if symlink is not None:
            link = tarfile.TarInfo(symlink[0])
            link.type = tarfile.SYMTYPE
            link.linkname = symlink[1]
            tar.addfile(link)


def test_frontend_archive_audit_passes_valid_assets_and_rejects_leaks(audit, tmp_path):
    good = tmp_path / 'reading-room-frontend-v0.1.0.tar.gz'
    _write_tar(
        good,
        [
            ('frontend_dist/index.html', b'<!doctype html><title>The Reading Room</title>'),
            ('frontend_dist/assets/app.js', b'console.log("ok");'),
            ('frontend_dist/third-party-notices.txt', b'MIT'),
        ],
    )
    assert audit.check_archive(good) == []
    assert audit.check_archive(good, kind='frontend') == []
    # Explicit source kind must reject a frontend archive masquerading as source.
    assert audit.check_archive(good, kind='source') != []

    private_leak = tmp_path / 'leak.tar.gz'
    _write_tar(
        private_leak,
        [
            ('frontend_dist/index.html', b'<!doctype html>'),
            ('frontend_dist/assets/app.js', b'const key = "sk-' + b'a' * 36 + b'";'),
        ],
    )
    assert any('Private path or credential-shaped content' in err for err in audit.check_archive(private_leak))

    bad_type = tmp_path / 'sourcemap.tar.gz'
    _write_tar(
        bad_type,
        [
            ('frontend_dist/index.html', b'<!doctype html>'),
            ('frontend_dist/assets/app.js.map', b'{}'),
        ],
    )
    assert any('Unexpected file type' in err for err in audit.check_archive(bad_type))

    bad_link = tmp_path / 'symlink.tar.gz'
    _write_tar(
        bad_link,
        [('frontend_dist/index.html', b'<!doctype html>')],
        symlink=('frontend_dist/link.js', '/etc/passwd'),
    )
    assert any('Non-regular frontend archive entry' in err for err in audit.check_archive(bad_link))

    missing_index = tmp_path / 'no-index.tar.gz'
    _write_tar(missing_index, [('frontend_dist/assets/app.js', b'1')])
    assert any('frontend_dist/index.html' in err for err in audit.check_archive(missing_index))


def _write_wheel(path: Path, files: list[tuple[str, bytes]]) -> None:
    with zipfile.ZipFile(path, 'w') as zf:
        for name, data in files:
            zf.writestr(name, data)


def test_wheel_record_allows_urlsafe_base64_digests_and_fails_closed_on_tampering(audit, tmp_path):
    base_files = [
        ('book_library/__init__.py', b'"""pkg"""\n'),
        ('book_library/frontend_dist/index.html', b'<!doctype html><title>The Reading Room</title>'),
        ('book_library/frontend_dist/assets/chatReadAloud-Cd83Sckm.js', b'export const ok = 1;\n'),
        ('reading_room_library-0.1.0.dist-info/METADATA', b'Metadata-Version: 2.3\nName: reading-room-library\n'),
    ]
    record_path = 'reading_room_library-0.1.0.dist-info/RECORD'
    # Includes both a mid-digest `sk-...` substring AND a leading `sha256=sk-...` digest.
    leading_sk_digest = 'sha256=' + 'sk-' + '0123456789abcdef' * 2 + '01234567'
    leading_ghp_digest = 'sha256=' + 'ghp_' + '0123456789abcdef' * 2 + '0123456'
    valid_record = (
        f'book_library/__init__.py,{leading_sk_digest},10\n'
        f'book_library/frontend_dist/index.html,{leading_ghp_digest},47\n'
        'book_library/frontend_dist/assets/chatReadAloud-Cd83Sckm.js,'
        'sha256=mOhis80OpxYsk-q4nivzh08hgnEVYix-dvITr7oY6Oc,21\n'
        'reading_room_library-0.1.0.dist-info/METADATA,'
        'sha256=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA,47\n'
        f'{record_path},,\n'
    ).encode('utf-8')
    good_whl = tmp_path / 'good-0.1.0-py3-none-any.whl'
    _write_wheel(good_whl, [*base_files, (record_path, valid_record)])
    assert audit.check_wheel_archive(good_whl) == []

    # Injected credential line in RECORD must fail closed.
    injected_whl = tmp_path / 'injected-0.1.0-py3-none-any.whl'
    _write_wheel(
        injected_whl,
        [*base_files, (record_path, valid_record + b'OPENAI_API_KEY=sk-' + b'a' * 36 + b'\n')],
    )
    assert f'Private content: {record_path}' in audit.check_wheel_archive(injected_whl)

    # Non-existent member referenced in RECORD must fail closed.
    ghost_whl = tmp_path / 'ghost-0.1.0-py3-none-any.whl'
    _write_wheel(
        ghost_whl,
        [
            *base_files,
            (
                record_path,
                valid_record
                + b'book_library/ghost.py,sha256=BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB,1\n',
            ),
        ],
    )
    assert f'Private content: {record_path}' in audit.check_wheel_archive(ghost_whl)

    # Private user path inside an actual wheel member listed in RECORD must fail closed via PRIVATE.
    private_member = 'book_library/Users/' + 'seth' + 'wilson/secret.txt'
    private_whl = tmp_path / 'private-member-0.1.0-py3-none-any.whl'
    _write_wheel(
        private_whl,
        [
            *base_files,
            (private_member, b'ok'),
            (
                record_path,
                valid_record
                + f'{private_member},sha256=CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC,2\n'.encode('utf-8'),
            ),
        ],
    )
    assert f'Private content: {record_path}' in audit.check_wheel_archive(private_whl)

    # Non-UTF-8 bytes in RECORD must fail closed.
    bad_utf8_whl = tmp_path / 'bad-utf8-0.1.0-py3-none-any.whl'
    _write_wheel(bad_utf8_whl, [*base_files, (record_path, b'\xff\xfe\x00')])
    assert f'Private content: {record_path}' in audit.check_wheel_archive(bad_utf8_whl)

    # Nested .dist-info/sub/RECORD is NOT a PEP 376 RECORD and must still be scanned by PRIVATE.
    nested_record = 'reading_room_library-0.1.0.dist-info/sub/RECORD'
    nested_whl = tmp_path / 'nested-0.1.0-py3-none-any.whl'
    _write_wheel(
        nested_whl,
        [
            *base_files,
            (record_path, valid_record),
            (nested_record, f'book_library/__init__.py,{leading_sk_digest},10\n'.encode('utf-8')),
        ],
    )
    assert f'Private content: {nested_record}' in audit.check_wheel_archive(nested_whl)


@pytest.mark.parametrize(
    'secret_payload',
    [
        b'OPENAI_API_KEY=sk-' + b'a' * 32 + b'\n',
        b'const k = "sk-proj-' + b'b' * 32 + b'";\n',
        b'token = "ghp_' + b'c' * 36 + b'"\n',
    ],
)
def test_anchored_private_regex_still_catches_real_credentials_in_regular_files(audit, secret_payload):
    errors = audit.check(['README.md'], lambda _name: secret_payload)
    assert errors == ['Private path or credential-shaped content: README.md']

    # Mid-base64 substring inside an ordinary file (preceded by alphanumeric) does not false-positive.
    benign = b'digest=mOhis80OpxYsk-q4nivzh08hgnEVYix-dvITr7oY6Oc\n'
    assert audit.check(['README.md'], lambda _name: benign) == []
