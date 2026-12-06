"""Source-neutral, byte-preserving acquisition registration.

Registration records what arrived. It neither verifies bibliography nor starts
indexing or paid review. Provider observations remain candidates.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import stat
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qs, urlparse, urlsplit
from zipfile import BadZipFile, ZipFile

from .storage import atomic_json, digest, now, read_json, stable, writer

FORMATS = {'.epub', '.docx', '.pdf'}
METADATA = {'title', 'author', 'authors', 'editors', 'translators', 'publisher', 'publication_year',
            'edition', 'volume', 'volume_title', 'isbn', 'source_url', 'catalog_title', 'catalog_isbn',
            'catalog_discrepancy', 'format', 'edition_verification', 'coverage'}
_NUMERIC_ID_RE = re.compile(r'^[0-9]+$')


def is_bookshare_url(value) -> bool:
    """Return True when value is a URL hosted on bookshare.org or a subdomain."""
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        return False
    host = (parsed.hostname or '').lower()
    return host == 'bookshare.org' or host.endswith('.bookshare.org')


def extract_bookshare_id_from_url(value: str) -> str | None:
    """Extract the book identifier token from a Bookshare catalog or Web Reader URL.

    Returns None when the input is not a Bookshare URL or contains conflicting
    book identifiers across path segments and query parameters.
    """
    if not is_bookshare_url(value):
        return None
    parsed = urlsplit(value.strip())
    query = parse_qs(parsed.query, keep_blank_values=True)
    candidates: list[str] = []
    lower_query: dict[str, list[str]] = {}
    for k, vals in query.items():
        lower_query.setdefault(k.lower(), []).extend(vals)
    for key in ('bookshareid', 'bookshare_id', 'bookid', 'id'):
        for raw_val in lower_query.get(key, ()):
            cleaned_val = raw_val.strip()
            if cleaned_val:
                candidates.append(cleaned_val)
    segments = [seg for seg in parsed.path.split('/') if seg]
    for idx, seg in enumerate(segments):
        if seg.lower() in {'book', 'books'} and idx + 1 < len(segments):
            cleaned_seg = segments[idx + 1].strip()
            if cleaned_seg:
                candidates.append(cleaned_seg)
    unique = list(dict.fromkeys(candidates))
    if len(unique) > 1:
        return None
    return unique[0] if unique else ''


def _looks_like_valid_isbn(token: str) -> bool:
    """Return True when an all-digit token passes ISBN-13 (978/979) or ISBN-10 check-digit rules."""
    if len(token) == 13 and token.startswith(('978', '979')) and token.isdigit():
        total = sum(int(ch) * (1 if idx % 2 == 0 else 3) for idx, ch in enumerate(token))
        return total % 10 == 0
    if len(token) == 10 and token.isdigit():
        total = sum(int(ch) * (10 - idx) for idx, ch in enumerate(token))
        return total % 11 == 0
    return False


def validate_source_url(value) -> str:
    """Validate an HTTP/HTTPS acquisition source URL without embedded credentials."""
    if not isinstance(value, str) or len(value) > 2000:
        raise ValueError('Source URL must be text of at most 2000 characters.')
    cleaned = re.sub(r'\s+', ' ', value).strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in ('http', 'https') or not parsed.netloc or parsed.username or parsed.password:
        raise ValueError('Source URL must be an HTTP or HTTPS URL without embedded credentials.')
    return cleaned


def validate_bookshare_provider_id(provider_id, *, source_urls=()) -> str:
    """Require clean numeric Bookshare IDs matching any supplied Bookshare source_url."""
    if provider_id is None or isinstance(provider_id, bool) or not isinstance(provider_id, (str, int)):
        raise ValueError('Bookshare acquisitions require a numeric provider_id (digits only).')
    cleaned = str(provider_id).strip()
    if not cleaned or len(cleaned) > 256 or not _NUMERIC_ID_RE.fullmatch(cleaned):
        raise ValueError('Bookshare provider_id must be digits only (^[0-9]+$), not a URL, ISBN, or text.')
    corroborated_by_url = False
    for url in source_urls:
        if url and is_bookshare_url(url):
            extracted = extract_bookshare_id_from_url(url)
            if not extracted or not _NUMERIC_ID_RE.fullmatch(extracted) or extracted != cleaned:
                raise ValueError('Bookshare source_url does not match provider_id.')
            corroborated_by_url = True
    if _looks_like_valid_isbn(cleaned) and not corroborated_by_url:
        raise ValueError(
            'Bookshare provider_id appears to be an ISBN rather than a numeric Bookshare catalog ID; '
            'supply the Bookshare book ID (or include its matching Bookshare source_url).'
        )
    return cleaned


def acquisition_priority(record: dict) -> tuple:
    """Deterministic priority key so explicit provider records with provider_id beat bare local."""
    if not isinstance(record, dict):
        return (0, 0, 0, '', '', '', '', '')
    provider = record.get('_provider') or record.get('provider') or (
        'bookshare' if record.get('bookshare_id') is not None else 'local'
    )
    if not isinstance(provider, str) or not provider.strip():
        provider = 'local'
    else:
        provider = provider.strip()
    provider_id = record.get('_provider_id')
    if provider_id is None:
        provider_id = record.get('provider_id')
    if provider_id is None:
        provider_id = record.get('bookshare_id')
    pid_str = str(provider_id).strip() if provider_id is not None and not isinstance(provider_id, bool) else ''
    has_provider_id = bool(pid_str)
    is_explicit_provider = provider != 'local'
    tier = (2 if is_explicit_provider else 0) + (1 if has_provider_id else 0)
    is_canonical = 1 if (record.get('_intake_acquisition_id') or record.get('schema_version') == 1) else 0
    is_bookshare = 1 if provider == 'bookshare' else 0
    created_at = str(record.get('_created_at') or record.get('created_at') or '')
    folder = str(record.get('folder') or '')
    title = str(record.get('title') or (record.get('metadata') or {}).get('title') or '')
    return (tier, is_canonical, is_bookshare, created_at, provider, pid_str, folder, title)


def _inside(path, root):
    return path == root or root in path.parents


def _natural(path):
    return tuple((0, int(bit)) if bit.isdigit() else (1, bit.casefold()) for bit in re.split(r'(\d+)', str(path)))


def _context(value):
    raw = copy.deepcopy(value or {})
    if not isinstance(raw, dict) or len(json.dumps(raw, ensure_ascii=False)) > 1_000_000:
        raise ValueError('Intake context must be a JSON object of at most one million characters.')
    if 'books' in raw:
        books = list(raw['books'].values()) if isinstance(raw['books'], dict) else raw['books']
        if not isinstance(books, list) or len(books) != 1 or not isinstance(books[0], dict):
            raise ValueError('Provide context for one book per intake.')
        book = books[0]
        files = book.get('files')
        if files is None:
            identity = book.get('provider_id') if book.get('provider_id') is not None else book.get('bookshare_id')
            files = [
                f for f in raw.get('files', [])
                if identity is not None and str(f.get('provider_id', f.get('bookshare_id'))).strip() == str(identity).strip()
            ]
        outer_perm = raw.get('ai_processing_permission')
        inner_perm = book.get('ai_processing_permission')
        if outer_perm is not None and inner_perm is not None:
            from .ai_permissions import parse_context_permission
            if parse_context_permission(outer_perm) != parse_context_permission(inner_perm):
                raise ValueError('Conflicting ai_processing_permission values in intake context wrapper and book entry.')
        raw_outer_prov = raw['provenance'] if 'provenance' in raw else {}
        raw_inner_prov = book['provenance'] if 'provenance' in book else {}
        if not isinstance(raw_outer_prov, dict) or not isinstance(raw_inner_prov, dict):
            raise ValueError('Acquisition provenance must be an object.')
        merged_provenance = {**raw_outer_prov, **raw_inner_prov}
        for key in LICENSE_PROVENANCE_KEYS:
            if key in raw and key not in book and key not in merged_provenance:
                merged_provenance[key] = raw[key]
        raw = {
            **book,
            'files': files or [],
            'provenance': merged_provenance,
            **({'ai_processing_permission': outer_perm} if outer_perm is not None and inner_perm is None else {}),
        }
    supplied = raw.get('metadata', raw)
    if not isinstance(supplied, dict):
        raise ValueError('Supplied metadata must be an object.')
    has_bookshare_id = raw.get('bookshare_id') is not None or (
        raw.get('metadata') is not None and supplied.get('bookshare_id') is not None
    )
    provider = raw.get('provider') or ('bookshare' if has_bookshare_id else 'local')
    if not isinstance(provider, str) or not re.fullmatch(r'[a-z][a-z0-9_-]{0,79}', provider):
        raise ValueError('Use a short provider name such as local, bookshare, or publisher.')
    raw_pid = raw.get('provider_id')
    raw_bid = raw.get('bookshare_id') if raw.get('bookshare_id') is not None else (
        supplied.get('bookshare_id') if isinstance(raw.get('metadata'), dict) else None
    )
    if raw_bid is not None and provider != 'bookshare':
        raise ValueError('bookshare_id applies only when provider is "bookshare".')
    if raw_pid is not None and raw_bid is not None:
        if isinstance(raw_pid, bool) or not isinstance(raw_pid, (str, int)) or isinstance(raw_bid, bool) or not isinstance(raw_bid, (str, int)):
            raise ValueError('The provider record identifier is not valid.')
        if str(raw_pid).strip() != str(raw_bid).strip():
            raise ValueError('Conflicting provider_id and bookshare_id values in intake context.')
    provider_id = raw_pid if raw_pid is not None else raw_bid
    if provider_id is not None:
        if isinstance(provider_id, bool) or not isinstance(provider_id, (str, int)):
            raise ValueError('The provider record identifier is not valid.')
        provider_id = str(provider_id).strip()
        if not provider_id or len(provider_id) > 256 or any(ord(c) < 32 or ord(c) == 127 for c in provider_id):
            raise ValueError('The provider record identifier is not valid.')
    metadata = {key: copy.deepcopy(value) for key, value in supplied.items() if key in METADATA}
    from .citations import validate_bibliography
    for key, value in metadata.items():
        if value is None:
            continue
        if key in ('authors', 'editors', 'translators'):
            if not isinstance(value, list):
                raise ValueError('Contributor roles must contain lists of names.')
            validate_bibliography({key: [{'literal': person} if isinstance(person, str) else person for person in value]})
        elif key == 'publication_year':
            validate_bibliography({'year': value})
        elif not isinstance(value, str) or len(value) > 4000:
            raise ValueError('Supplied metadata values must be bounded text, except structured contributor lists and publication year.')
        if key == 'source_url' and value:
            metadata[key] = validate_source_url(value)
    if any(len(json.dumps(value)) > 20_000 for value in metadata.values()):
        raise ValueError('Keep supplied metadata concise; book text belongs in the source file.')
    provenance = copy.deepcopy(raw.get('provenance', {}))
    if not isinstance(provenance, dict):
        raise ValueError('Acquisition provenance must be an object.')
    for key in ('source_file', 'source_sha256', 'source_bytes', 'archive_path', 'archive_sha256', 'archive_bytes', 'downloaded_at', 'format_reason', 'license', 'license_type', 'source_type', 'institution', 'licensed_library', 'institutional_license'):
        if key in raw:
            provenance[key] = raw[key]
    if provenance.get('source_url'):
        provenance['source_url'] = validate_source_url(provenance['source_url'])
    if provider == 'bookshare':
        provider_id = validate_bookshare_provider_id(
            provider_id,
            source_urls=(metadata.get('source_url'), provenance.get('source_url')),
        )
    from .ai_permissions import parse_context_permission
    ai_permission = parse_context_permission(raw.get('ai_processing_permission'))
    evidence = raw.get('inspection_evidence', [])
    discrepancies = raw.get('discrepancies', [])
    if not isinstance(evidence, list) or len(evidence) > 100 or not isinstance(discrepancies, list) or len(discrepancies) > 100:
        raise ValueError('Use bounded lists of inspection evidence and discrepancies.')
    for item in evidence:
        if not isinstance(item, dict) or len(str(item.get('quote', ''))) > 2000:
            raise ValueError('Inspection evidence needs structured locations and short quotations.')
    label = raw.get('source_label') or ('Bookshare accessible export' if provider == 'bookshare' else 'Local copy' if provider == 'local' else provider)
    if not isinstance(label, str) or len(label) > 160:
        raise ValueError('Use a short source label.')
    return {**raw, 'provider': provider, 'provider_id': provider_id, 'metadata': metadata,
            'provenance': provenance, 'inspection_evidence': evidence, 'discrepancies': discrepancies, 'source_label': label,
            **({'ai_processing_permission': ai_permission} if ai_permission is not None else {})}


def _regular(path):
    path = Path(path).expanduser()
    if path.is_symlink() or not path.is_file():
        raise ValueError('An acquisition source must be an existing regular file.')
    return path.resolve()


def _validate_provenance(provenance, files):
    """Validate retained packages when supplied, never require them for reindexing."""
    if provenance.get('archive_path') and provenance.get('source_file'):
        raise ValueError('Use either an archive source or a direct source for this acquisition.')
    verified = {'files_hashed': True, 'retained_source_checked': False}
    if provenance.get('archive_path'):
        archive = _regular(provenance['archive_path'])
        if provenance.get('archive_sha256') and digest(archive) != provenance['archive_sha256']:
            raise ValueError('The retained archive hash does not match its acquisition record.')
        try:
            with ZipFile(archive) as package:
                infos = package.infolist()
                names = [info.filename for info in infos]
                if len(names) != len(set(names)):
                    raise ValueError('The archive contains duplicate member names.')
                for info in infos:
                    name = PurePosixPath(info.filename)
                    if name.is_absolute() or '..' in name.parts or '\\' in info.filename or stat.S_ISLNK(info.external_attr >> 16):
                        raise ValueError('The archive contains an unsafe member path.')
                members = {i.filename for i in infos if not i.is_dir() and PurePosixPath(i.filename).suffix.lower() in FORMATS}
                mapped = [f.get('original_zip_member') for f in files]
                if len(mapped) != len(set(mapped)) or set(mapped) != members:
                    raise ValueError('The acquisition must map every book member exactly once in source order.')
                for file in files:
                    info = package.getinfo(file['original_zip_member'])
                    if info.file_size != file['bytes']:
                        raise ValueError('An archive member differs from the placed book file.')
                    sha = hashlib.sha256()
                    with package.open(info) as stream:
                        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                            sha.update(chunk)
                    if sha.hexdigest() != file['sha256']:
                        raise ValueError('An archive member differs from the placed book file.')
        except BadZipFile as exc:
            raise ValueError('The retained acquisition archive is not a valid ZIP.') from exc
        provenance.update(archive_path=str(archive), archive_sha256=digest(archive), archive_bytes=archive.stat().st_size)
        verified['retained_source_checked'] = True
    if provenance.get('source_file'):
        if len(files) != 1:
            raise ValueError('A direct source file describes exactly one placed book file.')
        source = _regular(provenance['source_file'])
        sha = digest(source)
        if sha != files[0]['sha256'] or provenance.get('source_sha256') not in (None, sha):
            raise ValueError('The placed file is not byte-identical to the retained source.')
        provenance.update(source_file=str(source), source_sha256=sha, source_bytes=source.stat().st_size)
        verified['retained_source_checked'] = True
    for file in files:
        if file.get('source_path'):
            source = _regular(file['source_path'])
            if digest(source) != file['sha256']:
                raise ValueError('A placed file differs from its source path.')
            file['source_path'] = str(source)
    return verified


def _prepare_intake_files(lib, path, context=None):
    raw_path = Path(path).expanduser()
    resolved_path = raw_path.resolve()
    if raw_path.is_symlink() or not _inside(resolved_path, lib.root) or _inside(resolved_path, lib.state) or resolved_path == lib.root or not resolved_path.exists():
        raise ValueError('Choose one existing book file or folder inside the library, outside private state.')
    supplied = _context(context)
    provided = supplied.get('files')
    if provided is not None and not isinstance(provided, list):
        raise ValueError('Context files must be an ordered list.')
    if provided:
        selected = provided
    else:
        paths = [resolved_path] if resolved_path.is_file() else [p for p in resolved_path.rglob('*') if p.is_file() and not any(part.startswith('.') for part in p.relative_to(resolved_path).parts) and p.suffix.lower() in FORMATS]
        if len({p.parent for p in paths}) > 1:
            raise ValueError('Several source folders were found. Choose one book folder or supply its exact ordered parts.')
        if sum(p.suffix.lower() in {'.epub', '.pdf'} for p in paths) > 1 or len({p.suffix.lower() for p in paths}) > 1:
            raise ValueError('Several possible copies were found. Provide the exact ordered files for one book.')
        selected = [{'path': str(p)} for p in sorted(paths, key=_natural)]
    if not selected or len(selected) > 1000:
        raise ValueError('Choose between one and 1000 EPUB, Word, or PDF parts for one book.')
    files = []
    for order, item in enumerate(selected):
        if not isinstance(item, dict) or not item.get('path'):
            raise ValueError('Every file entry needs a path.')
        original = Path(item['path']).expanduser()
        file_path = _regular(original)
        if file_path.suffix.lower() not in FORMATS or not _inside(file_path, resolved_path) or not _inside(file_path, lib.root) or any(p.startswith('.') for p in file_path.relative_to(lib.root).parts):
            raise ValueError('Every selected EPUB, Word, or PDF file must be inside the requested book path.')
        file_stat = file_path.stat()
        sha = digest(file_path)
        if item.get('sha256') not in (None, sha) or item.get('bytes') not in (None, file_stat.st_size):
            raise ValueError('A supplied file fingerprint differs from the actual file.')
        sequence = item.get('sequence', order)
        if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence < 0:
            raise ValueError('File sequence must be a nonnegative integer.')
        files.append({**{k: copy.deepcopy(item[k]) for k in ('scope', 'original_zip_member', 'source_path') if k in item},
                      'path': str(file_path), 'name': file_path.name, 'format': file_path.suffix[1:].lower(),
                      'sha256': sha, 'bytes': file_stat.st_size, 'mtime_ns': file_stat.st_mtime_ns, 'sequence': sequence})
    if len({f['path'] for f in files}) != len(files) or len({f['sequence'] for f in files}) != len(files):
        raise ValueError('File paths and reading-order positions must be unique.')
    files.sort(key=lambda f: f['sequence'])
    validation = _validate_provenance(supplied['provenance'], files)
    return {'path': resolved_path, 'context': context, 'supplied': supplied, 'files': files, 'validation': validation}


def resolve_intake_registration(lib, prepared):
    """Resolve an acquisition record under writer(lib.state) without mutating disk yet."""
    path = prepared['path']
    context = prepared['context']
    supplied = copy.deepcopy(prepared['supplied'])
    files = copy.deepcopy(prepared['files'])
    validation = copy.deepcopy(prepared['validation'])
    pending = {'aliases': None, 'record_path': None, 'record': None}
    catalog = lib._catalog()
    known = {f['path']: f for f in catalog['files'].values()}
    work_ids = {known[f['path']]['work_id'] for f in files if f['path'] in known}
    if len(work_ids) > 1:
        raise ValueError('These files already belong to different books. Intake each book separately.')
    source_folder = path.parent if path.is_file() else path
    selected_paths = {f['path'] for f in files}
    for neighbor in lib._inventory():
        shares_scope = Path(neighbor).parent == source_folder if path.is_file() else _inside(Path(neighbor), source_folder)
        if shares_scope and neighbor not in selected_paths:
            existing_neighbor = known.get(neighbor)
            if not existing_neighbor or existing_neighbor['work_id'] not in work_ids:
                raise ValueError('Unselected book files share this folder. Keep distinct books in separate folders, or provide every ordered part of this one book; adjacent files cannot be silently merged.')
    if work_ids and not context:
        known_work = catalog['works'][next(iter(work_ids))]
        prior_sources = [a for a in catalog['acquisitions'].values() if a['work_id'] == known_work['id']]
        if prior_sources:
            prior_source = max(prior_sources, key=acquisition_priority)
            supplied['provider'] = prior_source.get('provider') or 'local'
            supplied['provider_id'] = prior_source.get('provider_id')
            supplied['source_label'] = known_work.get('metadata', {}).get('acquisition_source_label') or ('Bookshare accessible export' if supplied['provider'] == 'bookshare' else 'Local copy')
    requested_files = copy.deepcopy(files)
    hashes = [f['sha256'] for f in files]
    matches = []
    if not work_ids:
        for work_id in catalog['works']:
            existing = sorted([f for f in catalog['files'].values() if f['work_id'] == work_id and Path(f['path']).is_file()], key=lambda f: (f.get('sequence', 0), f['path']))
            if [f.get('sha256') for f in existing] == hashes and all(digest(f['path']) == f['sha256'] for f in existing):
                matches.append(existing)
        if len(matches) > 1:
            raise ValueError('Identical copies belong to several existing records. Choose the intended existing book path.')
        if matches:
            old_files = matches[0]
            work_ids = {old_files[0]['work_id']}
            aliases = read_json(lib.state / 'source-aliases.json', {})
            for file, old in zip(files, old_files):
                current = Path(old['path']).stat()
                aliases[file['path']] = {'canonical_path': old['path'], 'sha256': file['sha256'],
                    'size': file['bytes'], 'mtime_ns': file['mtime_ns'], 'canonical_size': current.st_size, 'canonical_mtime_ns': current.st_mtime_ns,
                    'signature': [getattr(Path(file['path']).stat(), key) for key in ('st_dev', 'st_ino', 'st_ctime_ns')],
                    'canonical_signature': [getattr(current, key) for key in ('st_dev', 'st_ino', 'st_ctime_ns')]}
                file.update(observed_path=file['path'], path=old['path'], name=Path(old['path']).name,
                            mtime_ns=current.st_mtime_ns, sequence=old.get('sequence', file['sequence']))
            pending['aliases'] = aliases
    folder = catalog['works'][next(iter(work_ids))]['folder'] if work_ids else str(path.parent if path.is_file() else path)
    identity = stable('source', folder, *[f['sha256'] for f in files])
    from .ai_permissions import _is_safe_id, _iter_json_dir, _read_json_nofollow
    if not context:
        prior_acquisitions = []
        identity_matches = []
        for prior_path in _iter_json_dir(lib.state / 'acquisitions'):
            try:
                prior = _read_json_nofollow(prior_path, None, label='Acquisition record')
            except (OSError, ValueError):
                continue
            if not isinstance(prior, dict) or not _is_safe_id(prior.get('id')):
                continue
            if prior.get('superseded_by'):
                continue
            if prior.get('identity') == identity:
                identity_matches.append(prior)
            prior_acquisitions.append(prior)
        if identity_matches:
            return max(identity_matches, key=acquisition_priority), pending
        if work_ids:
            sorted_work_ids = sorted(work_ids)
            cat_acqs = catalog.get('acquisitions') if isinstance(catalog.get('acquisitions'), dict) else {}
            work_matches = [
                prior for prior in prior_acquisitions
                if prior.get('provider') == supplied['provider']
                and prior.get('provider_id') == supplied.get('provider_id')
                and (
                    prior.get('existing_work_ids') == sorted_work_ids
                    or (
                        len(work_ids) == 1
                        and isinstance(cat_acqs.get(prior['id']), dict)
                        and cat_acqs[prior['id']].get('work_id') in work_ids
                    )
                )
            ]
            if len(work_matches) == 1:
                return work_matches[0], pending
    record_id = stable('acquisition', identity, supplied['provider'], supplied.get('provider_id') or '')
    record_path = lib.state / 'acquisitions' / (record_id + '.json')
    missing = object()
    try:
        existing = _read_json_nofollow(record_path, missing, label='Acquisition record')
    except (OSError, ValueError) as exc:
        raise ValueError(
            'Existing acquisition record is unreadable or invalid; inspect it before replacing.'
        ) from exc
    if existing is not missing:
        if not isinstance(existing, dict) or not existing:
            raise ValueError(
                'Existing acquisition record is unreadable or invalid; inspect it before replacing.'
            )
        changed = any(existing.get('supplied_metadata', existing.get('metadata', {})).get(key) != value for key, value in supplied['metadata'].items())
        changed = changed or any(value and value != existing.get(key) for key, value in
                                ((key, supplied[key]) for key in ('inspection_evidence', 'discrepancies')))
        changed = changed or any(existing.get('provenance', {}).get(key) != value for key, value in supplied['provenance'].items())
        if changed:
            raise ValueError('These files already have intake context with different information. The existing record is preserved; use its guided review to add or correct evidence instead of silently replacing the acquisition context.')
        if 'ai_processing_permission' in supplied and supplied['ai_processing_permission'] != existing.get('ai_processing_permission'):
            raise ValueError(
                'These files already have an intake record with a different AI processing permission context. '
                'The existing acquisition record is preserved; use `library ai-permission set` or the Book/Intake view to change the source permission.'
            )
        return existing, pending
    title = supplied['metadata'].get('title') or (catalog['works'][next(iter(work_ids))]['title'] if work_ids else path.stem if path.is_file() else path.name)
    candidates = [w['id'] for w in catalog['works'].values() if w['id'] not in work_ids and
                  (re.sub(r'\W', '', str(w.get('title', '')).casefold()) == re.sub(r'\W', '', str(title).casefold()) or
                   supplied['metadata'].get('isbn') and supplied['metadata']['isbn'] == w.get('metadata', {}).get('isbn'))]
    record = {'schema_version': 1, 'id': record_id, 'identity': identity, 'path': folder, 'folder': folder,
              'provider': supplied['provider'], 'provider_id': supplied['provider_id'], 'source_label': supplied['source_label'],
              'metadata': {**supplied['metadata'], 'title': title}, 'supplied_metadata': copy.deepcopy(supplied['metadata']),
              'files': files, 'requested_files': requested_files,
              'provenance': supplied['provenance'], 'inspection_evidence': supplied['inspection_evidence'],
              'discrepancies': supplied['discrepancies'], 'validation': validation, 'existing_work_ids': sorted(work_ids),
              'duplicate_candidates': candidates, 'created_at': now(),
              **({'ai_processing_permission': copy.deepcopy(supplied['ai_processing_permission'])}
                 if 'ai_processing_permission' in supplied else {})}
    pending['record_path'] = record_path
    pending['record'] = record
    return record, pending


def commit_intake_registration(lib, pending):
    if pending.get('aliases') is not None:
        atomic_json(lib.state / 'source-aliases.json', pending['aliases'])
    if pending.get('record_path') is not None and pending.get('record') is not None:
        atomic_json(pending['record_path'], pending['record'])


def register_intake(lib, path, context=None):
    prepared = _prepare_intake_files(lib, path, context)
    with writer(lib.state):
        record, pending = resolve_intake_registration(lib, prepared)
        commit_intake_registration(lib, pending)
        return record


LICENSE_PROVENANCE_KEYS = (
    'format_reason',
    'license',
    'license_type',
    'source_type',
    'institution',
    'licensed_library',
    'institutional_license',
    'source_url',
)


def acquisition_books(lib):
    """Adapt canonical records to the existing identity/bootstrap pipeline."""
    from .ai_permissions import _iter_json_dir, _read_json_nofollow, is_valid_acquisition_record
    result = []
    for path in _iter_json_dir(lib.state / 'acquisitions'):
        try:
            record = _read_json_nofollow(path, None, label='Acquisition record')
        except (OSError, ValueError):
            continue
        if not is_valid_acquisition_record(record):
            continue
        if record.get('superseded_by'):
            continue
        metadata = copy.deepcopy(record['metadata'])
        provider = record.get('provider') if isinstance(record.get('provider'), str) and record['provider'] else 'local'
        source_label = record.get('source_label') if isinstance(record.get('source_label'), str) else provider
        raw_prov = record.get('provenance')
        license_prov = (
            {
                key: copy.deepcopy(raw_prov[key])
                for key in LICENSE_PROVENANCE_KEYS
                if key in raw_prov
            }
            if isinstance(raw_prov, dict)
            else {}
        )
        metadata.update(
            folder=record['folder'],
            files=copy.deepcopy(record['files']),
            acquisition_provider=provider,
            acquisition_source_label=source_label,
            acquisition_context={
                'inspection_evidence': record.get('inspection_evidence', []) if isinstance(record.get('inspection_evidence'), list) else [],
                'discrepancies': record.get('discrepancies', []) if isinstance(record.get('discrepancies'), list) else [],
            },
            _intake_acquisition_id=record['id'],
            _created_at=record.get('created_at', ''),
            _provider=provider,
            _provider_id=record.get('provider_id'),
        )
        if license_prov:
            metadata['_provenance'] = license_prov
        if provider == 'bookshare' and record.get('provider_id'):
            metadata['bookshare_id'] = record['provider_id']
        result.append(metadata)
    return result


def grounded_inspection_leads(metadata, files, evidence):
    """Keep supplied inspection hints only when their file, location and quote agree.

    A matched hint is still a lead, never permission to apply the supplied value.
    Private paths stay out of the returned model-facing payload.
    """
    by_path = {file['path']: file for file in files}
    result = []
    for item in (metadata.get('acquisition_context') or {}).get('inspection_evidence', [])[:100]:
        if not isinstance(item, dict):
            continue
        file = by_path.get(item.get('path'))
        locator, quote = item.get('locator'), item.get('quote')
        if not file or item.get('sha256') != file.get('sha256') or not isinstance(locator, dict) or not locator or not isinstance(quote, str) or not quote:
            continue
        matches = [source for source in evidence if source.get('file_id') == file['id'] and quote in source['text']
                   and all(source.get('locator', {}).get(key) == value for key, value in locator.items())]
        if len(matches) == 1:
            result.append({'source_id': matches[0]['id'], 'quote': quote,
                           'field': str(item.get('field', ''))[:100], 'reported_value': item.get('value'),
                           'relationship': 'possible_lead'})
    return result[:20]
