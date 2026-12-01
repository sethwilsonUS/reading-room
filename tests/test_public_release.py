"""The publication audit checks staged bytes and modes, not a cleaned worktree."""
import fnmatch
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tomllib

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


def _match_segments(entry_parts: tuple[str, ...], pattern_parts: tuple[str, ...]) -> bool:
    """Match POSIX path segments where '**' matches zero or more segments."""
    states = {0}
    for pat in pattern_parts:
        if pat == '**':
            states = set(range(min(states), len(entry_parts) + 1))
        else:
            states = {
                idx + 1
                for idx in states
                if idx < len(entry_parts) and fnmatch.fnmatchcase(entry_parts[idx], pat)
            }
            if not states:
                return False
    return len(entry_parts) in states


def _covered_by_sdist(entry: str, patterns: list[str]) -> bool:
    if entry == 'pyproject.toml':
        return True
    entry_parts = tuple(entry.split('/'))
    for raw_pattern in patterns:
        anchored = '/' in raw_pattern.rstrip('/')
        pattern = raw_pattern.strip('/')
        if not pattern:
            continue
        if anchored and (entry == pattern or entry.startswith(pattern + '/')):
            return True
        pattern_parts = tuple(pattern.split('/'))
        if not anchored:
            pattern_parts = ('**', *pattern_parts)
        if _match_segments(entry_parts, pattern_parts) or (
            not anchored and _match_segments(entry_parts, (*pattern_parts, '**'))
        ):
            return True
    return False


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
    sdist_patterns = pyproject['tool']['hatch']['build']['targets']['sdist']['include']
    uncovered = [entry for entry in (*files, *trees) if not _covered_by_sdist(entry, sdist_patterns)]
    assert uncovered == []


def test_sdist_matcher_handles_recursive_and_single_level_globs():
    """Single-level globs stay shallow while '**' matches zero or more directories."""
    assert _covered_by_sdist('frontend/.prettierrc.json', ['/frontend/*.json'])
    assert not _covered_by_sdist('frontend/sub/config.json', ['/frontend/*.json'])
    assert _covered_by_sdist('frontend/.prettierrc.json', ['/frontend/**/*.json'])
    assert _covered_by_sdist('frontend/a/b/config.json', ['/frontend/**/*.json'])
    assert not _covered_by_sdist('docs/config.json', ['/frontend/**/*.json'])
    assert _covered_by_sdist('README.md', ['**/*.md'])
    assert _covered_by_sdist('docs/development.md', ['**/*.md'])
    assert _covered_by_sdist('README.md', ['/README.md'])
    assert not _covered_by_sdist('skills/README.md', ['/README.md'])
    assert _covered_by_sdist('skills/README.md', ['README.md'])
    assert _covered_by_sdist('src/book_library/cli.py', ['/src/book_library/'])
    assert not _covered_by_sdist('src/book_library_extra/cli.py', ['/src/book_library'])
    assert _covered_by_sdist('pyproject.toml', [])
