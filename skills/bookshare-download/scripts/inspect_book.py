#!/usr/bin/env python3
"""Read-only, bounded inspection of Bookshare DOCX, EPUB, and download ZIPs."""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import posixpath
import re
import stat
import sys
from urllib.parse import unquote, urlsplit
import xml.etree.ElementTree as ET
import zipfile

W = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
EPUB = '{http://www.idpf.org/2007/ops}'
OPF = '{http://www.idpf.org/2007/opf}'
CONTAINER = '{urn:oasis:names:tc:opendocument:xmlns:container}'
XML_ID = '{http://www.w3.org/XML/1998/namespace}id'
MAX_BYTES = 512 * 1024 * 1024
MAX_XML_BYTES = 128 * 1024 * 1024
MAX_MEMBERS = 10000
MAX_OUTPUT_BYTES = 256 * 1024
SNIPPET = 350
BLOCKS = {'body', 'div', 'section', 'article', 'main', 'aside', 'nav', 'header', 'footer',
          'address', 'p', 'li', 'ul', 'ol', 'dl', 'dt', 'dd', 'blockquote', 'pre', 'figure',
          'figcaption', 'table', 'thead', 'tbody', 'tfoot', 'tr', 'td', 'th',
          'h1', 'h2', 'h3', 'h4', 'h5', 'h6'}
SKIP = {'script', 'style', 'head', 'template'}
_DRIVE_PREFIX_RE = re.compile(r'^[A-Za-z]:')
_ENTITY_DECL_RE = re.compile(rb'<!\s*ENTITY\b', re.I)
_XHTML_MEDIA_TYPES = frozenset({'application/xhtml+xml', 'text/html'})
MAX_HREF_LENGTH = 2048
MAX_FRAGMENT_LENGTH = 512
_UNSAFE_PATH_CHARS = frozenset('?#&=<>"\'`\\;')
_UNSAFE_FRAGMENT_CHARS = frozenset('#?&=/\\<>"\'`%')
FORBIDDEN_PAGE_LABEL_RE = re.compile(
    r'(?:^|[^a-z0-9])(?:'
    r'(?:blocks?|paragraphs?|positions?|locations?|offsets?|rendered)(?:$|[^a-z])'
    r'|pdf(?:\s*[-_./:#]*\s*(?:pages?|pgs?\.?|pp?\.?|index(?:es|ed)?|indices|num(?:ber)?s?|\d)|$|[^a-z])'
    r')',
    re.I,
)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def local(tag):
    return tag.rsplit('}', 1)[-1]


def clean(text):
    return ' '.join(text.split())


def clip(text, limit=SNIPPET):
    return text if len(text) <= limit else text[:limit] + '…'


def identity(raw):
    return {'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}


def safe_member(name):
    require(bool(name) and len(name) <= 1024, 'Empty or excessively long ZIP member name')
    require(not name.startswith('/') and not _DRIVE_PREFIX_RE.match(name), 'Absolute ZIP member path')
    require('\\' not in name and '\x00' not in name, 'Unsafe ZIP member path')
    require(all(p not in ('', '.', '..') for p in name.rstrip('/').split('/')), 'Unsafe ZIP member path')


def read_regular_file_bytes(path, limit=MAX_BYTES):
    st = os.lstat(path)
    require(not stat.S_ISLNK(st.st_mode), 'Input path cannot be a symlink')
    require(stat.S_ISREG(st.st_mode), 'Input path must be a regular file')
    require(st.st_size <= limit, 'Input-size limit exceeded')
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    fd = os.open(path, flags)
    try:
        fst = os.fstat(fd)
        require(stat.S_ISREG(fst.st_mode), 'Input path must be a regular file')
        require(fst.st_size <= limit, 'Input-size limit exceeded')
        with os.fdopen(fd, 'rb') as handle:
            fd = -1
            chunks = []
            total = 0
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                require(total <= limit, 'Input-size limit exceeded')
                chunks.append(chunk)
            return b''.join(chunks)
    finally:
        if fd >= 0:
            os.close(fd)


def checked_zip(raw):
    archive = zipfile.ZipFile(io.BytesIO(raw))
    try:
        infos = archive.infolist()
        require(len(infos) <= MAX_MEMBERS, 'ZIP member limit exceeded')
        names = [item.filename for item in infos]
        require(len(names) == len(set(names)), 'Duplicate ZIP member names')
        require(all(item.file_size >= 0 and item.compress_size >= 0 for item in infos), 'Invalid ZIP member size')
        require(sum(item.file_size for item in infos) <= MAX_BYTES, 'ZIP expanded-size limit exceeded')
        for item in infos:
            safe_member(item.filename)
            require(not item.flag_bits & 1, 'Encrypted ZIP member')
            require(not stat.S_ISLNK(item.external_attr >> 16), 'ZIP symlink member')
        require(archive.testzip() is None, 'ZIP CRC check failed')
        return archive
    except Exception:
        archive.close()
        raise


def read_member_bytes(archive, member, limit=MAX_XML_BYTES):
    safe_member(member)
    info = archive.getinfo(member)
    require(info.file_size <= limit, f'ZIP member size limit exceeded: {member}')
    return archive.read(member)


def xml(raw):
    require(not _ENTITY_DECL_RE.search(raw) and not _ENTITY_DECL_RE.search(raw.replace(b'\x00', b'')),
            'XML entity declarations are unsupported')
    try:
        return ET.fromstring(raw)
    except RecursionError as exc:
        raise ValueError('XML nesting depth limit exceeded') from exc


def row(text, member, number, fragment=None, heading=None, note_id=None):
    result = {'text': clean(text), 'member': member, 'paragraph': number}
    if fragment:
        result['fragment'] = fragment
    if heading:
        result['heading'] = heading
    if note_id is not None:
        result['note_id'] = note_id
    return result


def word_text(node):
    pieces = []
    for child in node.iter():
        if child.tag == W + 't':
            pieces.append(child.text or '')
        elif child.tag in (W + 'tab', W + 'br', W + 'cr'):
            pieces.append(' ')
    return ''.join(pieces)


def inspect_docx(archive):
    names = archive.namelist()
    require('[Content_Types].xml' in names, 'Missing DOCX content types')
    roots = {n: xml(read_member_bytes(archive, n)) for n in names if n.endswith(('.xml', '.rels'))}
    require('word/document.xml' in roots, 'Missing DOCX document')
    require(roots['word/document.xml'].tag == W + 'document' and roots['word/document.xml'].find(W + 'body') is not None,
            'Invalid DOCX document root or missing body')
    metadata = {}
    metadata_omitted = 0
    if 'docProps/core.xml' in roots:
        for node in roots['docProps/core.xml']:
            if node.text:
                if len(metadata) < 24:
                    metadata[clip(local(node.tag), 80)] = clip(clean(node.text))
                else:
                    metadata_omitted += 1
    styles = {}
    for node in roots.get('word/styles.xml', ET.Element('none')).iter(W + 'style'):
        name = node.find(W + 'name')
        outline = node.find(W + 'pPr/' + W + 'outlineLvl')
        label = name.get(W + 'val', '') if name is not None else ''
        if outline is not None or re.match(r'heading|title', label, re.I):
            styles[node.get(W + 'styleId')] = label or 'Outline heading'
    paragraphs = []
    for member in ('word/document.xml', 'word/footnotes.xml', 'word/endnotes.xml'):
        if member not in roots:
            continue
        root = roots[member]
        groups = [(root, None)] if member.endswith('/document.xml') else [
            (note, note.get(W + 'id')) for note in root
            if note.get(W + 'type', 'normal') == 'normal']
        number = 0
        for group, note_id in groups:
            for paragraph in group.iter(W + 'p'):
                number += 1
                text = clean(word_text(paragraph))
                if not text:
                    continue
                style = paragraph.find(W + 'pPr/' + W + 'pStyle')
                style_id = style.get(W + 'val', '') if style is not None else ''
                heading = styles.get(style_id)
                if not heading and re.match(r'heading|title', style_id, re.I):
                    heading = style_id
                bookmarks = [b.get(W + 'name') for b in paragraph.iter(W + 'bookmarkStart')]
                paragraphs.append(row(text, member, number, next((b for b in bookmarks if b), None), heading, note_id))
    return metadata, paragraphs, {'text_sources': ['word/document.xml', 'word/footnotes.xml', 'word/endnotes.xml'],
                                  'includes_tables': True, 'metadata_values_omitted': metadata_omitted}, []


def resolve_with_fragment(base, reference, *, allow_empty_path=False, allow_remote=False):
    uri = urlsplit(reference)
    if uri.scheme or uri.netloc:
        if allow_remote:
            return None, None
        raise ValueError('Nonlocal EPUB resource reference')
    require(not uri.query, 'Nonlocal EPUB resource reference')
    path = unquote(uri.path, errors='strict')
    require(not path.startswith('/') and not _DRIVE_PREFIX_RE.match(path) and '\\' not in path and '\x00' not in path,
            'Unsafe EPUB resource reference')
    if not path:
        require(allow_empty_path and bool(base), 'Unsafe EPUB resource reference')
        target = posixpath.normpath(base)
    else:
        target = posixpath.normpath(posixpath.join(posixpath.dirname(base), path))
    safe_member(target)
    fragment = unquote(uri.fragment, errors='strict') if uri.fragment else None
    return target, fragment


def resolve(base, reference):
    target, _ = resolve_with_fragment(base, reference, allow_empty_path=False)
    return target


def _has_control_or_surrogate(value):
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return True
    try:
        value.encode('utf-8')
    except UnicodeEncodeError:
        return True
    return False


def _is_valid_epub_path(path_part):
    if not isinstance(path_part, str) or not path_part or len(path_part) > MAX_HREF_LENGTH:
        return False
    if _has_control_or_surrogate(path_part):
        return False
    if path_part != path_part.strip() or path_part.startswith('//') or path_part.startswith('/') or '\\' in path_part:
        return False
    if _DRIVE_PREFIX_RE.match(path_part) or any(ch in _UNSAFE_PATH_CHARS for ch in path_part):
        return False
    current = path_part
    for _ in range(3):
        if _has_control_or_surrogate(current):
            return False
        if current.startswith('/') or current.startswith('\\') or '\\' in current or _DRIVE_PREFIX_RE.match(current):
            return False
        if any(ch in _UNSAFE_PATH_CHARS for ch in current):
            return False
        parsed = urlsplit(current)
        if parsed.scheme or parsed.netloc or parsed.query:
            return False
        if any(seg in ('', '.', '..') for seg in current.split('/')):
            return False
        try:
            decoded = unquote(current, errors='strict')
        except UnicodeDecodeError:
            return False
        if decoded == current:
            break
        current = decoded
    return True


def _is_valid_epub_fragment(frag_part):
    if not isinstance(frag_part, str) or not frag_part or len(frag_part) > MAX_FRAGMENT_LENGTH:
        return False
    if _has_control_or_surrogate(frag_part):
        return False
    if any(ch.isspace() for ch in frag_part) or any(ch in _UNSAFE_FRAGMENT_CHARS for ch in frag_part):
        return False
    try:
        return unquote(frag_part, errors='strict') == frag_part
    except UnicodeDecodeError:
        return False


def _is_usable_page_label(label):
    return bool(isinstance(label, str) and label.strip() and not FORBIDDEN_PAGE_LABEL_RE.search(label.strip()))


def _opf_relative_href(opf_member, target_member):
    if _has_control_or_surrogate(opf_member) or _has_control_or_surrogate(target_member):
        return None
    opf_norm = posixpath.normpath(opf_member)
    target_norm = posixpath.normpath(target_member)
    if opf_norm.startswith(('/', '..')) or target_norm.startswith(('/', '..')):
        return None
    opf_dir = posixpath.dirname(opf_norm)
    if opf_dir:
        prefix = opf_dir + '/'
        if not target_norm.startswith(prefix):
            return None
        rel = target_norm[len(prefix):]
    else:
        rel = target_norm
    if not _is_valid_epub_path(rel):
        return None
    return rel


def _html_types(node):
    return set((node.get(EPUB + 'type', '') + ' ' + node.get('role', '')).split())


def _is_page(node):
    return bool(_html_types(node) & {'pagebreak', 'doc-pagebreak'})


def _meta_property_key(node):
    raw = (node.get('property') or node.get('name') or '').strip()
    if not raw:
        return ''
    return raw.rsplit(':', 1)[-1].casefold()


def visible_text(node):
    if local(node.tag) in SKIP:
        return ''
    return (node.text or '') + ''.join(visible_text(c) + (c.tail or '') for c in node)


def html_blocks(node, fragment=None):
    """Keep text in document order, including loose text and table cells."""
    if local(node.tag) in SKIP:
        return
    fragment = node.get('id') or node.get(XML_ID) or fragment
    heading = local(node.tag) if re.fullmatch(r'h[1-6]', local(node.tag)) else None
    buffer = node.text or ''
    for child in node:
        if local(child.tag) in BLOCKS or any(local(n.tag) in BLOCKS for n in child.iter()):
            if clean(buffer):
                yield buffer, fragment, heading
            buffer = ''
            yield from html_blocks(child, fragment)
        else:
            buffer += visible_text(child)
        buffer += child.tail or ''
    if clean(buffer):
        yield buffer, fragment, heading


def _scan_spine_markers(body):
    """Collect element IDs and inline EPUB pagebreaks from one spine body."""
    ids = set()
    pagebreaks = []

    def visit(node):
        if local(node.tag) in SKIP:
            return
        el_id = node.get('id') or node.get(XML_ID)
        if el_id:
            ids.add(el_id)
        if _is_page(node):
            label = clean(node.get('aria-label') or node.get('title') or visible_text(node))
            pagebreaks.append({'id': el_id, 'label': label})
        for child in node:
            visit(child)

    visit(body)
    return ids, pagebreaks


def _append_unique(items, value, limit=None):
    if value and value not in items and (limit is None or len(items) < limit):
        items.append(value)


def _inspect_package_page_list(nav_docs, spine_member_set, doc_ids, spine_opf_hrefs, warnings):
    """Inspect EPUB 3 <nav epub:type='page-list'> / role='doc-pagelist' across manifest HTML docs."""
    present = False
    non_spine_nav = False
    nav_members = []
    entry_count = 0
    resolved_spine_count = 0
    resolved_anchor_count = 0
    valid_anchor_count = 0
    unresolved_anchor_count = 0
    usable_entry_count = 0
    sample_labels = []
    mapped_labels = {}

    for doc_path, document, properties in nav_docs:
        nav_nodes = [
            node for node in document.iter()
            if local(node.tag) == 'nav' and (_html_types(node) & {'page-list', 'doc-pagelist'})
        ]
        if not nav_nodes:
            continue
        present = True
        if doc_path not in spine_member_set:
            non_spine_nav = True
        _append_unique(nav_members, doc_path, 20)
        if 'nav' not in properties.split() and doc_path not in spine_member_set:
            warnings.append(f'Page-list nav document lacks properties="nav": {doc_path}')
        for nav in nav_nodes:
            for link in nav.iter():
                if local(link.tag) != 'a':
                    continue
                href = link.get('href')
                if not href:
                    continue
                target_member, target_frag = resolve_with_fragment(doc_path, href, allow_empty_path=True, allow_remote=True)
                if target_member is None:
                    warnings.append('Remote page-list reference was not fetched: ' + clip(href, 160))
                    continue
                label = clean(''.join(link.itertext()) or link.get('aria-label') or link.get('title') or '')
                entry_count += 1
                if label:
                    mapped_labels.setdefault((target_member, target_frag), label)
                in_spine = target_member in spine_member_set
                anchor_exists = (target_frag in doc_ids.get(target_member, ())) if target_frag else True
                if in_spine:
                    resolved_spine_count += 1
                    if target_frag:
                        if target_frag in doc_ids.get(target_member, ()):
                            resolved_anchor_count += 1
                            opf_rel = spine_opf_hrefs.get(target_member)
                            if opf_rel and _is_valid_epub_fragment(target_frag) and len(f'{opf_rel}#{target_frag}') <= MAX_HREF_LENGTH:
                                valid_anchor_count += 1
                        else:
                            unresolved_anchor_count += 1
                    if anchor_exists and _is_usable_page_label(label):
                        usable_entry_count += 1
                        _append_unique(sample_labels, clip(label, 40), 10)
    return {
        'present': present,
        'non_spine_nav': non_spine_nav,
        'nav_members': nav_members,
        'entry_count': entry_count,
        'resolved_spine_entry_count': resolved_spine_count,
        'resolved_anchor_count': resolved_anchor_count,
        'valid_anchor_count': valid_anchor_count,
        'unresolved_anchor_count': unresolved_anchor_count,
        'usable_entry_count': usable_entry_count,
        'sample_labels': sample_labels,
    }, mapped_labels


def _inspect_ncx_page_list(archive, ncx_members, spine_member_set, doc_ids, spine_opf_hrefs, warnings):
    """Inspect EPUB 2 NCX <pageList> markers without failing on malformed optional NCX XML."""
    present = False
    parsed_ncx = []
    entry_count = 0
    resolved_spine_count = 0
    resolved_anchor_count = 0
    valid_anchor_count = 0
    usable_entry_count = 0
    sample_labels = []
    mapped_labels = {}

    for ncx_member in ncx_members:
        try:
            ncx_doc = xml(read_member_bytes(archive, ncx_member))
        except ET.ParseError as exc:
            warnings.append(f'Optional NCX page list could not be parsed ({ncx_member}: {clip(str(exc), 120)})')
            continue
        for page_list in (n for n in ncx_doc.iter() if local(n.tag) == 'pageList'):
            present = True
            _append_unique(parsed_ncx, ncx_member, 20)
            for page_target in (n for n in page_list if local(n.tag) == 'pageTarget'):
                label_text = ''
                content_src = ''
                for child in page_target:
                    tag = local(child.tag)
                    if tag == 'navLabel':
                        text_node = next((n for n in child if local(n.tag) == 'text'), None)
                        if text_node is not None:
                            label_text = clean(''.join(text_node.itertext()))
                    elif tag == 'content' and child.get('src'):
                        content_src = child.get('src', '')
                if not label_text:
                    label_text = clean(page_target.get('value') or '')
                if not content_src:
                    continue
                target_member, target_frag = resolve_with_fragment(ncx_member, content_src, allow_empty_path=False, allow_remote=True)
                if target_member is None:
                    warnings.append('Remote NCX page-list reference was not fetched: ' + clip(content_src, 160))
                    continue
                entry_count += 1
                if label_text:
                    mapped_labels.setdefault((target_member, target_frag), label_text)
                in_spine = target_member in spine_member_set
                anchor_exists = (target_frag in doc_ids.get(target_member, ())) if target_frag else True
                if in_spine:
                    resolved_spine_count += 1
                    if target_frag and target_frag in doc_ids.get(target_member, ()):
                        resolved_anchor_count += 1
                        opf_rel = spine_opf_hrefs.get(target_member)
                        if opf_rel and _is_valid_epub_fragment(target_frag) and len(f'{opf_rel}#{target_frag}') <= MAX_HREF_LENGTH:
                            valid_anchor_count += 1
                    if anchor_exists and _is_usable_page_label(label_text):
                        usable_entry_count += 1
                        _append_unique(sample_labels, clip(label_text, 40), 10)
    return {
        'present': present,
        'ncx_members': parsed_ncx,
        'entry_count': entry_count,
        'resolved_spine_entry_count': resolved_spine_count,
        'resolved_anchor_count': resolved_anchor_count,
        'valid_anchor_count': valid_anchor_count,
        'usable_entry_count': usable_entry_count,
        'sample_labels': sample_labels,
    }, mapped_labels


def inspect_epub(archive):
    require(read_member_bytes(archive, 'mimetype', limit=256) == b'application/epub+zip', 'Invalid EPUB mimetype')
    container = xml(read_member_bytes(archive, 'META-INF/container.xml'))
    require(container.tag == CONTAINER + 'container', 'Invalid EPUB container')
    rootfiles = container.findall(CONTAINER + 'rootfiles/' + CONTAINER + 'rootfile')
    require(rootfiles, 'Missing EPUB package path')
    metadata, paragraphs, packages, warnings = {}, [], [], []
    metadata_omitted = 0
    names_set = set(archive.namelist())
    if 'META-INF/encryption.xml' in names_set:
        warnings.append('Encryption metadata is present; this inspector does not decrypt resources.')
    for rootfile in rootfiles:
        member = resolve('', rootfile.get('full-path', ''))
        package = xml(read_member_bytes(archive, member))
        require(package.tag == OPF + 'package', 'Invalid EPUB OPF root')
        md = package.find(OPF + 'metadata')
        accessibility_features = []
        page_break_sources = []
        if md is not None:
            for node in md:
                if local(node.tag) == 'meta':
                    mkey = _meta_property_key(node)
                    mval = clean(node.text or '') or clean(node.get('content') or '')
                    if mkey == 'accessibilityfeature' and mval:
                        for token in re.split(r'[\s,]+', mval):
                            _append_unique(accessibility_features, clip(token, 80), 24)
                    elif mkey == 'pagebreaksource' and mval:
                        _append_unique(page_break_sources, clip(mval, 160), 12)
                elif node.text:
                    key = clip(local(node.tag), 80)
                    if (key in metadata or len(metadata) < 24) and len(metadata.get(key, [])) < 3:
                        metadata.setdefault(key, []).append(clip(clean(node.text)))
                    else:
                        metadata_omitted += 1
        manifest, spine = package.find(OPF + 'manifest'), package.find(OPF + 'spine')
        require(manifest is not None and spine is not None, 'Missing EPUB manifest or spine')
        items = {}
        missing = []
        parsed_docs = {}
        nav_docs = []
        ncx_members = []
        for item in manifest.findall(OPF + 'item'):
            key = item.get('id')
            require(key and key not in items, 'Missing or duplicate EPUB manifest ID')
            items[key] = item
            href = item.get('href', '')
            if urlsplit(href).scheme or urlsplit(href).netloc:
                warnings.append('Remote manifest resource was not fetched: ' + clip(href, 160))
                continue
            item_member = resolve(member, href)
            if item_member not in names_set:
                missing.append(href)
                continue
            media = item.get('media-type', '')
            if media == 'application/x-dtbncx+xml' and item_member not in ncx_members:
                ncx_members.append(item_member)
            if media in _XHTML_MEDIA_TYPES and item_member not in parsed_docs:
                doc_el = xml(read_member_bytes(archive, item_member))
                parsed_docs[item_member] = doc_el
                nav_docs.append((item_member, doc_el, item.get('properties', '')))
        require(not missing, 'Missing EPUB manifest resource: ' + ', '.join(missing[:5]))
        toc_id = spine.get('toc')
        if toc_id and toc_id in items:
            toc_href = items[toc_id].get('href', '')
            if not (urlsplit(toc_href).scheme or urlsplit(toc_href).netloc):
                toc_member = resolve(member, toc_href)
                if toc_member in names_set and toc_member not in ncx_members:
                    ncx_members.append(toc_member)
        refs = spine.findall(OPF + 'itemref')
        require(refs, 'Empty EPUB spine')
        spine_members = []
        spine_member_set = set()
        opf_relative_spine_hrefs = []
        spine_opf_hrefs = {}
        doc_ids = {}
        inline_pagebreaks = []
        pkg_paragraphs = []
        for ref in refs:
            require(ref.get('idref') in items, 'Missing EPUB spine ID')
            item = items[ref.get('idref')]
            document_path = resolve(member, item.get('href', ''))
            spine_members.append(document_path)
            spine_member_set.add(document_path)
            opf_rel = _opf_relative_href(member, document_path)
            if opf_rel is not None:
                _append_unique(opf_relative_spine_hrefs, opf_rel)
                spine_opf_hrefs.setdefault(document_path, opf_rel)
            media = item.get('media-type')
            if media == 'image/svg+xml':
                document = xml(read_member_bytes(archive, document_path))
                require(local(document.tag) == 'svg', 'Invalid SVG spine document')
                warnings.append('SVG spine document has no extracted prose: ' + document_path)
                continue
            require(media in _XHTML_MEDIA_TYPES, 'Unsupported EPUB spine document type')
            document = parsed_docs[document_path]
            require(local(document.tag) == 'html', 'Unsupported EPUB spine document type')
            body = next((n for n in document if local(n.tag) == 'body'), None)
            require(body is not None, 'Missing XHTML body')
            ids, doc_pbs = _scan_spine_markers(body)
            doc_ids[document_path] = ids
            for pb in doc_pbs:
                inline_pagebreaks.append((document_path, pb['id'], pb['label']))
            for number, (text, fragment, heading) in enumerate(html_blocks(body), 1):
                entry = row(text, document_path, number, fragment, heading)
                paragraphs.append(entry)
                pkg_paragraphs.append(entry)

        epub3_page_list, pl_labels = _inspect_package_page_list(
            nav_docs, spine_member_set, doc_ids, spine_opf_hrefs, warnings
        )
        ncx_page_list, ncx_labels = _inspect_ncx_page_list(
            archive, ncx_members, spine_member_set, doc_ids, spine_opf_hrefs, warnings
        )

        pb_with_id = 0
        pb_with_valid_id = 0
        pb_with_label = 0
        pb_usable = 0
        pb_samples = []
        for pb_member, pb_id, pb_label in inline_pagebreaks:
            resolved_label = pb_label or pl_labels.get((pb_member, pb_id), '') or ncx_labels.get((pb_member, pb_id), '')
            opf_rel = spine_opf_hrefs.get(pb_member)
            if pb_id:
                pb_with_id += 1
                if opf_rel and _is_valid_epub_fragment(pb_id) and len(f'{opf_rel}#{pb_id}') <= MAX_HREF_LENGTH:
                    pb_with_valid_id += 1
            if resolved_label:
                pb_with_label += 1
            if _is_usable_page_label(resolved_label):
                pb_usable += 1
                _append_unique(pb_samples, clip(resolved_label, 40), 10)

        has_print_page_numbers = any(f.casefold() == 'printpagenumbers' for f in accessibility_features)
        sources = []
        if epub3_page_list['usable_entry_count'] > 0:
            sources.append('epub3_page_list')
        if pb_usable > 0:
            sources.append('inline_pagebreak')
        if ncx_page_list['usable_entry_count'] > 0:
            sources.append('ncx_page_list')
        if has_print_page_numbers:
            sources.append('opf_accessibility_feature')

        sample_pages = []
        for label in (*epub3_page_list['sample_labels'], *pb_samples, *ncx_page_list['sample_labels']):
            _append_unique(sample_pages, label, 10)

        has_printed_pages = bool(
            epub3_page_list['usable_entry_count'] > 0
            or pb_usable > 0
            or ncx_page_list['usable_entry_count'] > 0
        )
        pkg_printed_pages = {
            'has_printed_pages': has_printed_pages,
            'sources': sources,
            'epub3_page_list': epub3_page_list,
            'inline_pagebreaks': {
                'present': bool(inline_pagebreaks),
                'count': len(inline_pagebreaks),
                'with_id_count': pb_with_id,
                'with_label_count': pb_with_label,
                'usable_count': pb_usable,
                'sample_labels': pb_samples,
            },
            'ncx_page_list': ncx_page_list,
            'opf_accessibility': {
                'accessibility_features': accessibility_features,
                'has_print_page_numbers': has_print_page_numbers,
                'page_break_sources': page_break_sources,
            },
            'sample_pages': sample_pages,
        }

        def _valid_anchor_for(doc_member, frag):
            opf_rel = spine_opf_hrefs.get(doc_member)
            return bool(
                opf_rel
                and frag
                and _is_valid_epub_fragment(frag)
                and len(f'{opf_rel}#{frag}') <= MAX_HREF_LENGTH
            )

        valid_doc_ids = {
            doc_member: {el_id for el_id in ids if _valid_anchor_for(doc_member, el_id)}
            for doc_member, ids in doc_ids.items()
        }
        total_anchor_ids = sum(len(ids) for ids in valid_doc_ids.values())
        headings_in_pkg = [p for p in pkg_paragraphs if p.get('heading')]
        headings_with_id = sum(1 for p in headings_in_pkg if _valid_anchor_for(p['member'], p.get('fragment')))
        paragraphs_with_id = sum(1 for p in pkg_paragraphs if _valid_anchor_for(p['member'], p.get('fragment')))
        page_anchor_count = (
            pb_with_valid_id
            + epub3_page_list['valid_anchor_count']
            + ncx_page_list['valid_anchor_count']
        )
        if not opf_relative_spine_hrefs:
            deep_level = 'book_only'
        elif page_anchor_count > 0:
            deep_level = 'page_and_anchor'
        elif total_anchor_ids > 0:
            deep_level = 'chapter_and_anchor'
        else:
            deep_level = 'chapter_only'

        pkg_deep_links = {
            'book_level_ready': True,
            'spine_href_ready': bool(opf_relative_spine_hrefs),
            'spine_document_count': len(spine_members),
            'opf_relative_spine_count': len(opf_relative_spine_hrefs),
            'opf_relative_spine_hrefs': opf_relative_spine_hrefs[:100],
            'opf_relative_spine_hrefs_omitted': max(0, len(opf_relative_spine_hrefs) - 100),
            'anchor_coverage': {
                'spine_members_with_ids': sum(1 for ids in valid_doc_ids.values() if ids),
                'total_anchor_ids': total_anchor_ids,
                'headings_with_id_count': headings_with_id,
                'heading_count': len(headings_in_pkg),
                'paragraphs_with_id_count': paragraphs_with_id,
                'pagebreaks_with_id_count': pb_with_valid_id,
                'page_list_resolved_anchor_count': epub3_page_list['valid_anchor_count'],
                'ncx_resolved_anchor_count': ncx_page_list['valid_anchor_count'],
            },
            'level': deep_level,
        }

        packages.append({
            'member': member,
            'spine_document_count': len(spine_members),
            'spine_members': spine_members[:100],
            'spine_members_omitted': max(0, len(spine_members) - 100),
            'manifest_image_count': sum(i.get('media-type', '').startswith('image/') for i in items.values()),
            'printed_pages': pkg_printed_pages,
            'deep_link_readiness': pkg_deep_links,
        })

    printed_pages_summary = _summarize_printed_pages(packages)
    deep_links_summary = _summarize_deep_links(packages)
    return metadata, paragraphs, {
        'packages': packages,
        'metadata_values_omitted': metadata_omitted,
        'printed_pages': printed_pages_summary,
        'deep_link_readiness': deep_links_summary,
    }, warnings


def _summarize_printed_pages(packages):
    if len(packages) == 1:
        return dict(packages[0]['printed_pages'])
    sources = []
    sample_pages = []
    epub3_samples = []
    pb_samples = []
    ncx_samples = []
    features = []
    break_sources = []
    for pkg in packages:
        pp = pkg['printed_pages']
        for src in pp['sources']:
            _append_unique(sources, src)
        for lbl in pp['epub3_page_list']['sample_labels']:
            _append_unique(epub3_samples, lbl, 10)
        for lbl in pp['inline_pagebreaks']['sample_labels']:
            _append_unique(pb_samples, lbl, 10)
        for lbl in pp['ncx_page_list']['sample_labels']:
            _append_unique(ncx_samples, lbl, 10)
        for lbl in pp['sample_pages']:
            _append_unique(sample_pages, lbl, 10)
        for feat in pp['opf_accessibility']['accessibility_features']:
            _append_unique(features, feat, 24)
        for bs in pp['opf_accessibility']['page_break_sources']:
            _append_unique(break_sources, bs, 12)
    return {
        'has_printed_pages': any(p['printed_pages']['has_printed_pages'] for p in packages),
        'sources': sources,
        'epub3_page_list': {
            'present': any(p['printed_pages']['epub3_page_list']['present'] for p in packages),
            'non_spine_nav': any(p['printed_pages']['epub3_page_list']['non_spine_nav'] for p in packages),
            'nav_members': [m for p in packages for m in p['printed_pages']['epub3_page_list']['nav_members']][:20],
            'entry_count': sum(p['printed_pages']['epub3_page_list']['entry_count'] for p in packages),
            'resolved_spine_entry_count': sum(p['printed_pages']['epub3_page_list']['resolved_spine_entry_count'] for p in packages),
            'resolved_anchor_count': sum(p['printed_pages']['epub3_page_list']['resolved_anchor_count'] for p in packages),
            'valid_anchor_count': sum(p['printed_pages']['epub3_page_list']['valid_anchor_count'] for p in packages),
            'unresolved_anchor_count': sum(p['printed_pages']['epub3_page_list']['unresolved_anchor_count'] for p in packages),
            'usable_entry_count': sum(p['printed_pages']['epub3_page_list']['usable_entry_count'] for p in packages),
            'sample_labels': epub3_samples,
        },
        'inline_pagebreaks': {
            'present': any(p['printed_pages']['inline_pagebreaks']['present'] for p in packages),
            'count': sum(p['printed_pages']['inline_pagebreaks']['count'] for p in packages),
            'with_id_count': sum(p['printed_pages']['inline_pagebreaks']['with_id_count'] for p in packages),
            'with_label_count': sum(p['printed_pages']['inline_pagebreaks']['with_label_count'] for p in packages),
            'usable_count': sum(p['printed_pages']['inline_pagebreaks']['usable_count'] for p in packages),
            'sample_labels': pb_samples,
        },
        'ncx_page_list': {
            'present': any(p['printed_pages']['ncx_page_list']['present'] for p in packages),
            'ncx_members': [m for p in packages for m in p['printed_pages']['ncx_page_list']['ncx_members']][:20],
            'entry_count': sum(p['printed_pages']['ncx_page_list']['entry_count'] for p in packages),
            'resolved_spine_entry_count': sum(p['printed_pages']['ncx_page_list']['resolved_spine_entry_count'] for p in packages),
            'resolved_anchor_count': sum(p['printed_pages']['ncx_page_list']['resolved_anchor_count'] for p in packages),
            'valid_anchor_count': sum(p['printed_pages']['ncx_page_list']['valid_anchor_count'] for p in packages),
            'usable_entry_count': sum(p['printed_pages']['ncx_page_list']['usable_entry_count'] for p in packages),
            'sample_labels': ncx_samples,
        },
        'opf_accessibility': {
            'accessibility_features': features,
            'has_print_page_numbers': any(p['printed_pages']['opf_accessibility']['has_print_page_numbers'] for p in packages),
            'page_break_sources': break_sources,
        },
        'sample_pages': sample_pages,
    }


def _summarize_deep_links(packages):
    if len(packages) == 1:
        return dict(packages[0]['deep_link_readiness'])
    levels = {p['deep_link_readiness']['level'] for p in packages}
    best = (
        'page_and_anchor' if 'page_and_anchor' in levels else
        'chapter_and_anchor' if 'chapter_and_anchor' in levels else
        'chapter_only' if 'chapter_only' in levels else
        'book_only'
    )
    hrefs = []
    for pkg in packages:
        for h in pkg['deep_link_readiness']['opf_relative_spine_hrefs']:
            _append_unique(hrefs, h)
    return {
        'book_level_ready': True,
        'spine_href_ready': any(p['deep_link_readiness']['spine_href_ready'] for p in packages),
        'spine_document_count': sum(p['deep_link_readiness']['spine_document_count'] for p in packages),
        'opf_relative_spine_count': sum(p['deep_link_readiness']['opf_relative_spine_count'] for p in packages),
        'opf_relative_spine_hrefs': hrefs[:100],
        'opf_relative_spine_hrefs_omitted': max(0, len(hrefs) - 100),
        'anchor_coverage': {
            'spine_members_with_ids': sum(p['deep_link_readiness']['anchor_coverage']['spine_members_with_ids'] for p in packages),
            'total_anchor_ids': sum(p['deep_link_readiness']['anchor_coverage']['total_anchor_ids'] for p in packages),
            'headings_with_id_count': sum(p['deep_link_readiness']['anchor_coverage']['headings_with_id_count'] for p in packages),
            'heading_count': sum(p['deep_link_readiness']['anchor_coverage']['heading_count'] for p in packages),
            'paragraphs_with_id_count': sum(p['deep_link_readiness']['anchor_coverage']['paragraphs_with_id_count'] for p in packages),
            'pagebreaks_with_id_count': sum(p['deep_link_readiness']['anchor_coverage']['pagebreaks_with_id_count'] for p in packages),
            'page_list_resolved_anchor_count': sum(p['deep_link_readiness']['anchor_coverage']['page_list_resolved_anchor_count'] for p in packages),
            'ncx_resolved_anchor_count': sum(p['deep_link_readiness']['anchor_coverage']['ncx_resolved_anchor_count'] for p in packages),
        },
        'level': best,
    }


def bookshare_boilerplate_end(paragraphs):
    """Return index after Bookshare 'NOTICE ... Begin Content' boilerplate, or 0."""
    for end, para in enumerate(paragraphs[:300]):
        if para['text'].strip().casefold() != 'begin content':
            continue
        starts = [i for i, p in enumerate(paragraphs[:end]) if p['text'].strip() == 'NOTICE']
        if starts and any('bookshare' in p['text'].casefold() for p in paragraphs[starts[-1]:end]):
            return end + 1
    return 0


def excerpt(paragraph, query=None):
    result = dict(paragraph)
    text = result['text']
    start = 0
    if query:
        # Literal case-insensitive matching preserves the original character offsets.
        match = re.search(re.escape(query), text, flags=re.I)
        if match:
            start = max(0, match.start() - 100)
    result['text'] = ('…' if start else '') + clip(text[start:])
    result['text_truncated'] = start > 0 or len(text) > SNIPPET
    return result


def inspect_package(raw, source, args, match_budget):
    result = dict(source, **identity(raw), package_valid=False)
    try:
        with checked_zip(raw) as archive:
            if 'word/document.xml' in archive.namelist():
                result['format'] = 'docx'
                metadata, paragraphs, details, warnings = inspect_docx(archive)
            elif 'META-INF/container.xml' in archive.namelist():
                result['format'] = 'epub'
                metadata, paragraphs, details, warnings = inspect_epub(archive)
            else:
                raise ValueError('Neither DOCX nor EPUB package')
        boilerplate_end = bookshare_boilerplate_end(paragraphs)
        content_paragraphs = paragraphs[boilerplate_end:]
        result.update(
            package_valid=True,
            metadata=metadata,
            **details,
            paragraph_count=len(paragraphs),
            content_paragraph_count=len(content_paragraphs),
            bookshare_wrapper_detected=boilerplate_end > 0,
            boilerplate_paragraphs_skipped=boilerplate_end,
            text_characters=sum(len(p['text']) for p in paragraphs),
            has_text=bool(paragraphs),
            warnings=warnings[:10],
            warnings_omitted=max(0, len(warnings) - 10),
        )
        result['opening_paragraphs'] = [excerpt(p) for p in content_paragraphs[:5]]
        result['closing_paragraphs'] = [excerpt(p) for p in content_paragraphs[-3:]]
        headings = [p for p in content_paragraphs if p.get('heading')]
        result['heading_count'] = len(headings)
        selected = headings[:8] + headings[max(8, len(headings) - 4):]
        result['headings'] = [excerpt(p) for p in selected]
        result['headings_omitted'] = max(0, len(headings) - len(selected))
        if args.query:
            indices = [i for i, p in enumerate(paragraphs) if re.search(re.escape(args.query), p['text'], re.I)]
            chosen = indices[:match_budget[0]]
            match_budget[0] -= len(chosen)
            result['matching_paragraph_count'] = len(indices)
            result['matches_omitted'] = len(indices) - len(chosen)
            result['matches'] = [{'match': excerpt(paragraphs[i], args.query),
                                  'context': [dict(excerpt(paragraphs[j], args.query), is_match=j == i) for j in range(max(0, i - args.context), min(len(paragraphs), i + args.context + 1))]}
                                 for i in chosen]
    except (ValueError, KeyError, OSError, ET.ParseError, zipfile.BadZipFile, RuntimeError, NotImplementedError) as error:
        result['error'] = clip(str(error))
    return result


def bounded_int(low, high):
    def parse(value):
        number = int(value)
        if not low <= number <= high:
            raise argparse.ArgumentTypeError(f'must be between {low} and {high}')
        return number
    return parse


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        'Never extracts, writes, fetches URLs, or changes books/catalogs. Package checks are not full '
        'OOXML/EPUB conformance or visual checks. Metadata can be wrong: verify publisher front matter '
        'and actual content. Paragraph indices are navigation locators, not printed pages. DOCX body '
        'tables, footnotes and endnotes are included; headers and footers are omitted. EPUB text follows '
        'spine order; non-spine content and image text are not searched. Output excerpts are shortened. '
        'ZIPs are limited to 10,000 members and 512 MiB expanded size. Archive member order is lexical; '
        'confirm split reading order from actual content. Use --offset or --member to inspect omitted parts.'))
    parser.add_argument('path', type=Path, help='DOCX, EPUB, or outer ZIP containing DOCX/EPUB members')
    parser.add_argument('--member', help='Inspect one exact member of an outer ZIP')
    parser.add_argument('--offset', type=bounded_int(0, 10000), default=0, help='Skip this many eligible outer ZIP members')
    parser.add_argument('--max-books', type=bounded_int(1, 20), default=4, help='Maximum packages to inspect (default: 4)')
    parser.add_argument('--query', help='Literal case-insensitive paragraph search, across the selected packages')
    parser.add_argument('--max-matches', type=bounded_int(1, 50), default=8, help='Maximum matched paragraphs across all selected packages (default: 8)')
    parser.add_argument('--context', type=bounded_int(0, 3), default=1, help='Surrounding paragraphs per match (default: 1; maximum: 3)')
    args = parser.parse_args()
    result = {'source_path': str(args.path.expanduser().absolute()), 'read_only': True,
              'locator_note': 'Paragraph indices are not printed pages; fragments are actual EPUB IDs or DOCX bookmarks.'}
    try:
        path = args.path.expanduser()
        raw = read_regular_file_bytes(path, MAX_BYTES)
        result.update(identity(raw))
        match_budget = [args.max_matches]
        with checked_zip(raw) as archive:
            direct = 'word/document.xml' in archive.namelist() or 'META-INF/container.xml' in archive.namelist()
            if direct:
                require(args.member is None and args.offset == 0, '--member/--offset require an outer ZIP')
                packages = [(None, raw)]
            else:
                members = sorted(n for n in archive.namelist() if n.lower().endswith(('.docx', '.epub')))
                require(members, 'ZIP contains no DOCX or EPUB members')
                require(args.member is None or args.member in members, 'Requested member not found')
                selected = [args.member] if args.member else members[args.offset:args.offset + args.max_books]
                require(selected, 'No packages at this offset')
                result.update(archive_valid=True, eligible_member_count=len(members), members=members[:100],
                              member_names_omitted=max(0, len(members) - 100),
                              selected_members=selected, uninspected_package_count=len(members) - len(selected))
                packages = [(n, read_member_bytes(archive, n, MAX_BYTES)) for n in selected]
        result['books'] = [inspect_package(data, {'source_member': member} if member else {}, args, match_budget) for member, data in packages]
        result['all_selected_packages_valid'] = all(b['package_valid'] for b in result['books'])
        if args.query:
            result['query'] = clip(args.query)
    except (ValueError, KeyError, OSError, ET.ParseError, zipfile.BadZipFile, RuntimeError, NotImplementedError) as error:
        result['error'] = clip(str(error))
    rendered = json.dumps(result, ensure_ascii=False, indent=2)
    if len(rendered.encode('utf-8')) > MAX_OUTPUT_BYTES:
        # A final cap also covers unusually long IDs, member names, or many OPF renditions.
        result['output_truncated'] = True
        result['output_note'] = 'Detailed output exceeded 256 KiB. Inspect fewer packages with --member or --max-books 1.'
        for key in ('members', 'selected_members'):
            result.pop(key, None)
        keep = {'source_member', 'bytes', 'sha256', 'format', 'package_valid', 'error',
                'paragraph_count', 'content_paragraph_count', 'bookshare_wrapper_detected',
                'boilerplate_paragraphs_skipped', 'text_characters', 'has_text',
                'matching_paragraph_count', 'matches_omitted'}
        result['books'] = [{k: v for k, v in b.items() if k in keep} for b in result.get('books', [])]
        rendered = json.dumps(result, ensure_ascii=False, indent=2)
    print(rendered)
    return 0 if result.get('all_selected_packages_valid') else 1


if __name__ == '__main__':
    sys.exit(main())
