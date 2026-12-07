"""Check the exact Git/public package boundary; never inspect a user's books."""
from __future__ import annotations

import argparse
import csv
import io
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tarfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = json.loads((ROOT / '.release-files.json').read_text(encoding='utf-8'))
PRIVATE = re.compile(
    rb'/Users/' + rb'sethwilson(?:/|\b)|'
    rb'(?<![A-Za-z0-9_])(?:sk-proj-|sk-)[A-Za-z0-9_-]{28,}|'
    rb'(?<![A-Za-z0-9_])gh[pousr]_[A-Za-z0-9]{30,}|'
    rb'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----'
)
_WHEEL_RECORD_DIGEST_RE = re.compile(r'^sha256=[A-Za-z0-9_-]{43}$')
FRONTEND_ASSET_SUFFIXES = frozenset({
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


def _has_unsafe_member_name(name: str) -> bool:
    if not name or '\\' in name or any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        return True
    path = PurePosixPath(name)
    return path.is_absolute() or '..' in path.parts or not path.parts


def allowed(name: str) -> bool:
    if _has_unsafe_member_name(name):
        return False
    path = PurePosixPath(name)
    if (path.name == '.env' or path.name.startswith('.env.')) and name != '.env.example':
        return False
    if any(p in MANIFEST['exclude_parts'] for p in path.parts) or path.suffix.lower() in MANIFEST['exclude_suffixes']:
        return False
    return name in MANIFEST['files'] or any(name.startswith(tree + '/') for tree in MANIFEST['trees'])


def candidates() -> list[str]:
    result = set()
    for name in MANIFEST['files']:
        if (ROOT / name).is_file():
            result.add(name)
    for tree in MANIFEST['trees']:
        for path in (ROOT / tree).rglob('*'):
            name = path.relative_to(ROOT).as_posix()
            if path.is_file() and allowed(name):
                result.add(name)
    return sorted(result)


def check(names, read) -> list[str]:
    errors = []
    for name in names:
        if not allowed(name):
            errors.append(f'Outside public allowlist: {name}')
            continue
        data = read(name)
        if PRIVATE.search(data):
            errors.append(f'Private path or credential-shaped content: {name}')
    return errors


def check_index() -> list[str]:
    """Audit the blobs and modes Git will commit, independent of working files."""
    entries = subprocess.check_output(['git', 'ls-files', '--stage', '-z'], cwd=ROOT)
    blobs = {}
    errors = []
    for entry in entries.split(b'\0'):
        if not entry:
            continue
        metadata, raw_name = entry.split(b'\t', 1)
        mode, oid, stage = metadata.decode('ascii').split()
        name = raw_name.decode('utf-8', errors='surrogateescape')
        if stage != '0':
            errors.append(f'Unresolved Git index entry: {name}')
        elif mode not in {'100644', '100755'}:
            errors.append(f'Non-regular Git index entry: {name}')
        else:
            blobs[name] = oid
    if not entries:
        errors.append('No public files selected')
    errors += check(
        blobs,
        lambda name: subprocess.check_output(
            ['git', 'cat-file', 'blob', blobs[name]],
            cwd=ROOT,
        ),
    )
    return errors


def _is_valid_wheel_record(raw: bytes, record_name: str, member_set: set[str]) -> bool:
    """Strictly validate a PEP 376 `.dist-info/RECORD` file without false-positiving on SHA-256 digests."""
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError:
        return False
    if '\x00' in text:
        return False
    try:
        rows = list(csv.reader(io.StringIO(text, newline='')))
    except csv.Error:
        return False
    saw_row = False
    seen_members: set[str] = set()
    for row in rows:
        if not row:
            continue
        if len(row) != 3:
            return False
        member, digest, size = row
        if not member or member not in member_set or member in seen_members:
            return False
        if PRIVATE.search(member.encode('utf-8')):
            return False
        if member == record_name:
            if digest != '' or size != '':
                return False
        else:
            if not _WHEEL_RECORD_DIGEST_RE.fullmatch(digest):
                return False
            if not size.isdigit():
                return False
        seen_members.add(member)
        saw_row = True
    return saw_row


def check_wheel_archive(archive_path: Path) -> list[str]:
    errors = []
    with zipfile.ZipFile(archive_path) as archive:
        names = archive.namelist()
        member_set = {name for name in names if not name.endswith('/')}
        if 'book_library/frontend_dist/index.html' not in member_set:
            errors.append('Wheel lacks the built Reading Room UI')
        for name in names:
            if name.endswith('/'):
                continue
            if _has_unsafe_member_name(name):
                errors.append(f'Unsafe wheel entry: {name}')
                continue
            path = PurePosixPath(name)
            permitted = name.startswith('book_library/') or (path.parts and path.parts[0].endswith('.dist-info'))
            if not permitted or any(
                p in {'__pycache__', '.library', '.catalog', 'reports', '_work'} for p in path.parts
            ):
                errors.append(f'Unexpected wheel entry: {name}')
            data = archive.read(name)
            is_dist_info_record = (
                len(path.parts) == 2 and path.parts[0].endswith('.dist-info') and path.name == 'RECORD'
            )
            if is_dist_info_record:
                if not _is_valid_wheel_record(data, name, member_set):
                    errors.append(f'Private content: {name}')
            elif PRIVATE.search(data):
                errors.append(f'Private content: {name}')
    return errors


def check_frontend_archive(archive_path: Path) -> list[str]:
    """Audit a prebuilt frontend release archive for boundary and privacy compliance."""
    errors = []
    seen_files: set[str] = set()
    with tarfile.open(archive_path, 'r:*') as archive:
        members = archive.getmembers()
        if not members:
            return ['Frontend archive is empty']
        for member in members:
            if _has_unsafe_member_name(member.name):
                errors.append(f'Unsafe frontend archive entry: {member.name}')
                continue
            path = PurePosixPath(member.name)
            if path.parts[0] != 'frontend_dist':
                errors.append(f'Frontend archive entry outside frontend_dist/: {member.name}')
                continue
            if member.isdir():
                if any(part in MANIFEST['exclude_parts'] for part in path.parts[1:]):
                    errors.append(f'Excluded directory in frontend archive: {member.name}')
                continue
            if not member.isfile():
                errors.append(f'Non-regular frontend archive entry: {member.name}')
                continue
            normalized = path.as_posix()
            if normalized in seen_files:
                errors.append(f'Duplicate frontend archive entry: {normalized}')
                continue
            seen_files.add(normalized)
            rel_parts = path.parts[1:]
            if not rel_parts:
                errors.append(f'Invalid frontend archive file path: {member.name}')
                continue
            if path.name == '.env' or path.name.startswith('.env.'):
                errors.append(f'Disallowed environment file in frontend archive: {normalized}')
                continue
            if any(part in MANIFEST['exclude_parts'] for part in rel_parts):
                errors.append(f'Excluded path segment in frontend archive: {normalized}')
                continue
            suffix = path.suffix.lower()
            if suffix in MANIFEST['exclude_suffixes'] or suffix not in FRONTEND_ASSET_SUFFIXES:
                errors.append(f'Unexpected file type in frontend archive: {normalized}')
                continue
            extracted = archive.extractfile(member)
            if extracted is None:
                errors.append(f'Unreadable frontend archive entry: {normalized}')
                continue
            if PRIVATE.search(extracted.read()):
                errors.append(f'Private path or credential-shaped content: {normalized}')
    if 'frontend_dist/index.html' not in seen_files:
        errors.append('Frontend archive lacks frontend_dist/index.html')
    return errors


def check_source_archive(archive_path: Path) -> list[str]:
    """Audit a source release archive or Python sdist against the public allowlist."""
    errors = []
    with tarfile.open(archive_path, 'r:*') as archive:
        members = archive.getmembers()
        if not members:
            return ['Source archive is empty']
        files: dict[str, tarfile.TarInfo] = {}
        roots: set[str] = set()
        for member in members:
            if _has_unsafe_member_name(member.name):
                errors.append(f'Unsafe archive entry: {member.name}')
                continue
            parts = PurePosixPath(member.name).parts
            roots.add(parts[0])
            if member.isdir():
                continue
            if not member.isfile():
                errors.append(f'Non-regular archive entry: {member.name}')
                continue
            name = '/'.join(parts[1:])
            if not name:
                errors.append(f'Top-level file without archive root directory: {member.name}')
                continue
            if name == 'PKG-INFO':
                extracted = archive.extractfile(member)
                if extracted is not None and PRIVATE.search(extracted.read()):
                    errors.append('Private package metadata')
                continue
            if name in files:
                errors.append(f'Duplicate archive entry: {name}')
                continue
            files[name] = member
        if len(roots) != 1:
            errors.append(f'Source archive must have exactly one root directory; found {sorted(roots)}')

        def _read_member(name: str) -> bytes:
            stream = archive.extractfile(files[name])
            return stream.read() if stream is not None else b''

        errors += check(files, _read_member)
        required_skills = {name for name in candidates() if name.startswith('skills/')}
        errors += [f'Source archive lacks skill file: {name}' for name in sorted(required_skills - files.keys())]
    return errors


def _detect_archive_kind(archive_path: Path) -> str:
    if archive_path.suffix == '.whl':
        return 'wheel'
    with tarfile.open(archive_path, 'r:*') as archive:
        members = archive.getmembers()
        if members and all(
            not _has_unsafe_member_name(m.name) and PurePosixPath(m.name).parts[0] == 'frontend_dist'
            for m in members
        ):
            return 'frontend'
    return 'source'


def check_archive(archive_path: Path, *, kind: str = 'auto') -> list[str]:
    try:
        selected = _detect_archive_kind(archive_path) if kind == 'auto' else kind
        if selected == 'wheel':
            return check_wheel_archive(archive_path)
        if selected == 'frontend':
            return check_frontend_archive(archive_path)
        if selected == 'source':
            return check_source_archive(archive_path)
        return [f'Unknown archive kind: {selected}']
    except (tarfile.TarError, zipfile.BadZipFile, OSError) as exc:
        return [f'Unable to read archive {archive_path}: {exc}']


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--candidates', action='store_true', help='Check selected working-tree files before initial staging')
    parser.add_argument('--list', action='store_true', help='Emit approved candidate paths, NUL-separated, for git add')
    parser.add_argument('--archive', type=Path, help='Inspect a built source archive, frontend asset archive, or wheel')
    parser.add_argument(
        '--archive-kind',
        choices=('auto', 'source', 'wheel', 'frontend'),
        default='auto',
        help='Archive type to validate with --archive (default: auto)',
    )
    args = parser.parse_args()
    if args.archive:
        errors = check_archive(args.archive, kind=args.archive_kind)
    elif args.candidates or args.list:
        names = candidates()
        errors = check(names, lambda n: (ROOT / n).read_bytes())
        errors += [f'Symlink cannot be published: {n}' for n in names if (ROOT / n).is_symlink()]
        if not names:
            errors.append('No public files selected')
        if args.list and not errors:
            sys.stdout.buffer.write(('\0'.join(names) + '\0').encode())
            return 0
    else:
        errors = check_index()
    if errors:
        print('\n'.join(errors), file=sys.stderr)
        return 1
    print('Public file boundary and credential-pattern checks passed.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
