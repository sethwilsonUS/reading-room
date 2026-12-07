"""Build deterministic public release archives and SHA-256 checksums.

Produces:
- ``reading-room-<tag>-source.tar.gz`` (verified public source files only)
- ``reading-room-frontend-<tag>.tar.gz`` (built web interface under ``frontend_dist/``)
- ``SHA256SUMS.txt`` (standard ``<sha256>  <filename>`` format)

Every created archive is audited with ``scripts/check_public_release.py`` before
being moved into the output directory.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import hmac
import importlib.util
import io
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
_CHECKSUM_LINE_RE = re.compile(r'^([0-9a-f]{64})  ([^\s/\\][^\r\n/\\]*)$')


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f'Unable to load module from {path}')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _install_defaults(checkout: Path = ROOT):
    return _load_module('reading_room_install_defaults', checkout / 'src' / 'book_library' / 'install_defaults.py')


def _release_audit(checkout: Path = ROOT):
    module = _load_module('reading_room_public_release', checkout / 'scripts' / 'check_public_release.py')
    module.ROOT = checkout
    return module


def _ensure_not_symlink(path: Path, label: str) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f'{label} must not be a symlink: {path}')


def _ensure_ancestors_not_symlink(path: Path, stop_at: Path, label: str) -> None:
    current = path
    while True:
        _ensure_not_symlink(current, label)
        if current == stop_at or current == current.parent:
            break
        current = current.parent


def sha256_file(path: Path) -> str:
    """Compute lowercase hexadecimal SHA-256 of a regular file."""
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f'Expected a regular file to hash: {path}')
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        while chunk := stream.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def parse_checksums(text: str) -> dict[str, str]:
    """Parse a strict ``SHA256SUMS.txt`` manifest (``<64-hex>  <filename>``)."""
    entries: dict[str, str] = {}
    for line_no, raw in enumerate(text.splitlines(), start=1):
        if not raw.strip():
            continue
        match = _CHECKSUM_LINE_RE.fullmatch(raw)
        if not match:
            raise ValueError(f'Malformed checksum line {line_no} in SHA256SUMS.txt.')
        digest, filename = match.groups()
        if filename in {'.', '..'} or '..' in PurePosixPath(filename).parts:
            raise ValueError(f'Unsafe filename in SHA256SUMS.txt line {line_no}: {filename!r}')
        if filename in entries:
            raise ValueError(f'Duplicate filename in SHA256SUMS.txt: {filename!r}')
        entries[filename] = digest
    if not entries:
        raise ValueError('SHA256SUMS.txt is empty.')
    return entries


def verify_sha256(path: Path, expected_hex: str) -> str:
    """Verify `path` against `expected_hex`; raise `ValueError` on mismatch."""
    expected = expected_hex.strip().lower()
    if not re.fullmatch(r'[0-9a-f]{64}', expected):
        raise ValueError('Expected SHA-256 digest must be 64 hexadecimal characters.')
    actual = sha256_file(path)
    if not hmac.compare_digest(actual, expected):
        raise ValueError(
            f'SHA-256 checksum mismatch for {path.name}: expected {expected}, got {actual}.'
        )
    return actual


def _add_tar_dir(tar: tarfile.TarFile, arcname: str) -> None:
    info = tarfile.TarInfo(arcname)
    info.type = tarfile.DIRTYPE
    info.mode = 0o755
    info.uid = 0
    info.gid = 0
    info.uname = ''
    info.gname = ''
    info.mtime = 0
    tar.addfile(info)


def _add_tar_file(tar: tarfile.TarFile, arcname: str, data: bytes, *, executable: bool = False) -> None:
    info = tarfile.TarInfo(arcname)
    info.type = tarfile.REGTYPE
    info.size = len(data)
    info.mode = 0o755 if executable else 0o644
    info.uid = 0
    info.gid = 0
    info.uname = ''
    info.gname = ''
    info.mtime = 0
    tar.addfile(info, io.BytesIO(data))


def _write_deterministic_tar_gz(
    output_path: Path,
    entries: list[tuple[str, bytes, bool]],
    *,
    dirs: list[str],
) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    _ensure_not_symlink(output_path, 'Archive output path')
    fd, tmp_name = tempfile.mkstemp(prefix='.release-archive-', suffix='.tar.gz', dir=output_path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, 'wb') as raw_stream:
            with gzip.GzipFile(filename='', mode='wb', fileobj=raw_stream, mtime=0) as gz_stream:
                with tarfile.open(fileobj=gz_stream, mode='w', format=tarfile.PAX_FORMAT) as tar:
                    for dir_name in sorted(set(dirs)):
                        _add_tar_dir(tar, dir_name)
                    for arcname, data, executable in sorted(entries, key=lambda item: item[0]):
                        _add_tar_file(tar, arcname, data, executable=executable)
        os.replace(tmp_path, output_path)
        return output_path
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def _parent_dirs(arcnames: list[str]) -> list[str]:
    dirs: set[str] = set()
    for name in arcnames:
        parts = PurePosixPath(name).parts
        for idx in range(1, len(parts)):
            dirs.add('/'.join(parts[:idx]))
    return sorted(dirs)


def build_frontend_archive(frontend_dist: Path, output_path: Path, *, checkout: Path = ROOT) -> Path:
    """Package built web assets into a verified deterministic ``frontend_dist/`` tarball."""
    _ensure_not_symlink(frontend_dist, 'frontend_dist')
    if not frontend_dist.is_dir():
        raise ValueError(f'Built frontend directory not found: {frontend_dist}')
    if not (frontend_dist / 'index.html').is_file():
        raise ValueError(f'Built frontend is missing index.html: {frontend_dist}')

    entries: list[tuple[str, bytes, bool]] = []
    for root_str, dirnames, filenames in os.walk(frontend_dist, followlinks=False):
        dirnames.sort()
        filenames.sort()
        root_path = Path(root_str)
        for dirname in dirnames:
            sub = root_path / dirname
            _ensure_not_symlink(sub, 'frontend_dist subdirectory')
        for filename in filenames:
            file_path = root_path / filename
            st = os.lstat(file_path)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f'Non-regular entry inside frontend_dist: {file_path}')
            rel = file_path.relative_to(frontend_dist).as_posix()
            arcname = f'frontend_dist/{rel}'
            entries.append((arcname, file_path.read_bytes(), False))

    if not entries:
        raise ValueError(f'Built frontend directory is empty: {frontend_dist}')

    audit = _release_audit(checkout)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    _ensure_not_symlink(output_path, 'Frontend archive output path')
    fd, tmp_name = tempfile.mkstemp(prefix='.frontend-stage-', suffix='.tar.gz', dir=output_path.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        _write_deterministic_tar_gz(tmp_path, entries, dirs=['frontend_dist', *_parent_dirs([e[0] for e in entries])])
        errors = audit.check_archive(tmp_path, kind='frontend')
        if errors:
            raise ValueError('Frontend archive failed public release checks:\n' + '\n'.join(errors))
        os.replace(tmp_path, output_path)
        return output_path
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def _source_entries_from_git(checkout: Path) -> list[tuple[str, bytes, bool]]:
    raw = subprocess.check_output(['git', 'ls-files', '--stage', '-z'], cwd=checkout)
    entries: list[tuple[str, bytes, bool]] = []
    for record in raw.split(b'\0'):
        if not record:
            continue
        meta, raw_name = record.split(b'\t', 1)
        mode, oid, stage = meta.decode('ascii').split()
        name = raw_name.decode('utf-8', errors='strict')
        if stage != '0':
            raise ValueError(f'Unresolved Git index entry: {name}')
        if mode not in {'100644', '100755'}:
            raise ValueError(f'Non-regular Git index entry: {name}')
        data = subprocess.check_output(['git', 'cat-file', 'blob', oid], cwd=checkout)
        entries.append((name, data, mode == '100755'))
    if not entries:
        raise ValueError('Git index has no staged public files.')
    return entries


def _source_entries_from_working_tree(checkout: Path) -> list[tuple[str, bytes, bool]]:
    audit = _release_audit(checkout)
    names = audit.candidates()
    if not names:
        raise ValueError('No publishable source files found.')
    entries: list[tuple[str, bytes, bool]] = []
    for rel in names:
        path = checkout / rel
        _ensure_ancestors_not_symlink(path, checkout, 'Source file')
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f'Non-regular source file cannot be packaged: {rel}')
        entries.append((rel, path.read_bytes(), bool(st.st_mode & 0o111)))
    return entries


def build_source_archive(
    checkout: Path,
    output_path: Path,
    *,
    root_name: str,
    use_git_index: bool = False,
) -> Path:
    """Package public repository files into a verified single-root source tarball."""
    if not root_name or '/' in root_name or '\\' in root_name or root_name in {'.', '..'}:
        raise ValueError(f'Invalid archive root directory name: {root_name!r}')
    raw_entries = _source_entries_from_git(checkout) if use_git_index else _source_entries_from_working_tree(checkout)
    entries = [(f'{root_name}/{rel}', data, executable) for rel, data, executable in raw_entries]

    audit = _release_audit(checkout)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix='.source-stage-', suffix='.tar.gz', dir=output_path.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        _write_deterministic_tar_gz(tmp_path, entries, dirs=[root_name, *_parent_dirs([e[0] for e in entries])])
        errors = audit.check_archive(tmp_path, kind='source')
        if errors:
            raise ValueError('Source archive failed public release checks:\n' + '\n'.join(errors))
        os.replace(tmp_path, output_path)
        return output_path
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def write_checksums(archive_paths: list[Path], output_path: Path) -> Path:
    """Write ``SHA256SUMS.txt`` atomically for `archive_paths`."""
    if not archive_paths:
        raise ValueError('At least one archive is required to write SHA256SUMS.txt.')
    rows = [f'{sha256_file(path)}  {path.name}\n' for path in sorted(archive_paths, key=lambda p: p.name)]
    content = ''.join(rows)
    parse_checksums(content)  # self-verify format before writing
    output_path.parent.mkdir(parents=True, exist_ok=True)
    _ensure_not_symlink(output_path, 'Checksums output path')
    fd, tmp_name = tempfile.mkstemp(prefix='.checksums-', dir=output_path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(content)
        os.replace(tmp_path, output_path)
        return output_path
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def package_release(
    checkout: Path,
    output_dir: Path,
    *,
    tag: str | None = None,
    frontend_dist: Path | None = None,
    include_source: bool = True,
    include_frontend: bool = True,
    use_git_index: bool = False,
) -> dict[str, Path]:
    """Build selected release archives + ``SHA256SUMS.txt`` inside `output_dir`."""
    defaults = _install_defaults(checkout)
    resolved_tag = defaults.normalize_release_tag(tag or defaults.project_version(checkout))
    _ensure_not_symlink(output_dir, 'Release output directory')
    output_dir.mkdir(parents=True, exist_ok=True)

    produced: dict[str, Path] = {}
    archives: list[Path] = []
    if include_source:
        source_path = output_dir / defaults.source_archive_name(resolved_tag)
        build_source_archive(
            checkout,
            source_path,
            root_name=f'reading-room-{resolved_tag}',
            use_git_index=use_git_index,
        )
        produced['source'] = source_path
        archives.append(source_path)

    if include_frontend:
        dist_dir = frontend_dist or (checkout / 'src' / 'book_library' / 'frontend_dist')
        frontend_path = output_dir / defaults.frontend_archive_name(resolved_tag)
        build_frontend_archive(dist_dir, frontend_path, checkout=checkout)
        produced['frontend'] = frontend_path
        archives.append(frontend_path)

    checksums_path = output_dir / defaults.CHECKSUMS_FILENAME
    write_checksums(archives, checksums_path)
    produced['checksums'] = checksums_path
    return produced


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--output-dir', type=Path, default=ROOT / 'dist' / 'release', help='Destination directory for release archives and SHA256SUMS.txt')
    parser.add_argument('--version', help='Release tag or version (defaults to [project].version in pyproject.toml)')
    parser.add_argument('--frontend-dist', type=Path, help='Built frontend directory (default: src/book_library/frontend_dist)')
    parser.add_argument('--from-git-index', action='store_true', help='Package source files from staged Git blobs instead of working-tree candidates')
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument('--frontend-only', action='store_true', help='Build only the prebuilt frontend asset archive and checksums')
    scope.add_argument('--source-only', action='store_true', help='Build only the source archive and checksums')
    args = parser.parse_args()
    try:
        produced = package_release(
            ROOT,
            args.output_dir.expanduser().resolve(),
            tag=args.version,
            frontend_dist=args.frontend_dist.expanduser().resolve() if args.frontend_dist else None,
            include_source=not args.frontend_only,
            include_frontend=not args.source_only,
            use_git_index=args.from_git_index,
        )
        for kind, path in produced.items():
            print(f'{kind}: {path}')
        return 0
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f'Release packaging stopped: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
