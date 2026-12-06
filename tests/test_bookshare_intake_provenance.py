import json
import os
import stat
from pathlib import Path
from zipfile import ZipFile

from fastapi.testclient import TestClient
import pytest

from book_library import ai_permissions, intake
from book_library.agent_checkpoint import PolicyRefusalError
from book_library.cli import parser, run
from book_library.intake_provenance import ProvenanceConflictError
from book_library.intake_registration import register_intake
from book_library.review_ai import validate_proposals
from book_library.service import Library
from book_library.storage import digest
from book_library.web import create_app
from book_library.public_config import accept_budget, set_review_default
from book_library.semantic_library import configure_engine
from test_intake_queue import drain, fake_provider
from test_service import docx, seed


def _install_budget(lib: Library, *, semantic: bool = False) -> None:
    accept_budget(
        lib,
        initial_usd='50',
        monthly_usd='25',
        timezone='America/Chicago',
        approval_evidence='Synthetic fixture explicitly approves paid processing.',
    )
    set_review_default(lib, True)
    if semantic:
        configure_engine(lib, 'openai', approval_evidence='Synthetic fixture explicitly approves semantic indexing.')


def _make_epub(path: Path, title: str = 'Synthetic Book', *, with_pages: bool = True) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = (
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body>'
        '<h1>Chapter One</h1>'
        + ('<span epub:type="pagebreak" id="p42" title="42">42</span>' if with_pages else '')
        + '<p>Synthetic scholarly prose about harbor lanterns and willow trees.</p>'
        '</body></html>'
    )
    with ZipFile(path, 'w') as zf:
        zf.writestr('mimetype', 'application/epub+zip')
        zf.writestr(
            'META-INF/container.xml',
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="package.opf"/></rootfiles></container>',
        )
        zf.writestr(
            'package.opf',
            f'<package xmlns="http://www.idpf.org/2007/opf"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f'<dc:title>{title}</dc:title></metadata>'
            '<manifest><item id="c1" href="chapter1.xhtml" media-type="application/xhtml+xml"/></manifest>'
            '<spine><itemref idref="c1"/></spine></package>',
        )
        zf.writestr('chapter1.xhtml', body)
    return path


def _csrf_client(lib: Library, *, enable_worker: bool = False) -> tuple[TestClient, dict[str, str]]:
    app = create_app(lib, enable_intake_worker=enable_worker)
    client = TestClient(app, base_url='http://127.0.0.1:18765')
    boot = client.get('/api/ui/bootstrap')
    assert boot.status_code == 200
    csrf = boot.json()['csrf']
    return client, {
        'Origin': 'http://127.0.0.1:18765',
        'X-CSRF-Token': csrf,
        'Content-Type': 'application/json',
    }


def test_bookshare_provider_id_validation_and_source_url_matching(tmp_path):
    root = tmp_path / 'books'
    path = _make_epub(root / 'BS' / 'Book.epub')
    lib = Library(root)

    # Whitespace-padded clean numeric ID succeeds and is stripped cleanly.
    rec = register_intake(
        lib,
        path,
        {
            'provider': 'bookshare',
            'provider_id': '  456789 \n',
            'metadata': {
                'title': 'Accessible Monograph',
                'source_url': 'https://www.bookshare.org/browse/book/456789',
            },
        },
    )
    assert rec['provider'] == 'bookshare'
    assert rec['provider_id'] == '456789'

    # Web Reader URL with matching bookshareId also passes.
    path2 = _make_epub(root / 'BS2' / 'Book2.epub')
    rec2 = register_intake(
        lib,
        path2,
        {
            'provider': 'bookshare',
            'provider_id': '112233',
            'metadata': {
                'title': 'Second Accessible Book',
                'source_url': 'https://read.bookshare.org/?bookshareId=112233&href=chapter1.xhtml',
            },
        },
    )
    assert rec2['provider_id'] == '112233'

    # Invalid Bookshare provider_id values (missing, URL, ISBN, non-numeric, Unicode digits, mismatch).
    bad_path = _make_epub(root / 'BadBS' / 'Bad.epub')
    invalid_contexts = [
        {'provider': 'bookshare', 'metadata': {'title': 'Missing ID'}},
        {'provider': 'bookshare', 'provider_id': '   ', 'metadata': {'title': 'Blank ID'}},
        {'provider': 'bookshare', 'provider_id': True, 'metadata': {'title': 'Bool ID'}},
        {'provider': 'bookshare', 'provider_id': 'https://www.bookshare.org/browse/book/123', 'metadata': {'title': 'URL ID'}},
        {'provider': 'bookshare', 'provider_id': '978-0-12-345678-9', 'metadata': {'title': 'Hyphenated ISBN'}},
        {'provider': 'bookshare', 'provider_id': 'ISBN:9780123456789', 'metadata': {'title': 'Prefixed ISBN'}},
        {'provider': 'bookshare', 'provider_id': '012345678X', 'metadata': {'title': 'ISBN-10 X'}},
        {'provider': 'bookshare', 'provider_id': 'bs-12345', 'metadata': {'title': 'Alnum ID'}},
        {'provider': 'bookshare', 'provider_id': '١٢٣٤٥', 'metadata': {'title': 'Non-ASCII digits'}},
        {
            'provider': 'bookshare',
            'provider_id': '12345',
            'bookshare_id': '99999',
            'metadata': {'title': 'Conflicting IDs'},
        },
        {
            'provider': 'bookshare',
            'provider_id': '12345',
            'metadata': {'title': 'Mismatch Catalog URL', 'source_url': 'https://www.bookshare.org/browse/book/99999'},
        },
        {
            'provider': 'bookshare',
            'provider_id': '12345',
            'metadata': {'title': 'Mismatch Reader URL', 'source_url': 'https://read.bookshare.org/?bookshareId=99999&href=chapter1.xhtml'},
        },
        {
            'provider': 'bookshare',
            'provider_id': '12345',
            'metadata': {'title': 'Missing ID in Bookshare URL', 'source_url': 'https://www.bookshare.org/browse'},
        },
    ]
    for bad_ctx in invalid_contexts:
        with pytest.raises(ValueError):
            register_intake(lib, bad_path, bad_ctx)
    # Failed validation never wrote a stray acquisition for BadBS.
    assert all(
        json.loads(p.read_text(encoding='utf-8')).get('id') not in {'BadBS'}
        for p in (lib.state / 'acquisitions').glob('*.json')
        if json.loads(p.read_text(encoding='utf-8')).get('folder', '').endswith('BadBS')
    )


def test_bookshare_urls_never_promoted_to_scholarly_bibliography_url(tmp_path):
    root = tmp_path / 'books'
    bs_path = _make_epub(root / 'BS' / 'Book.epub')
    pub_path = _make_epub(root / 'Pub' / 'PubBook.epub')
    lib = Library(root)
    register_intake(
        lib,
        bs_path,
        {
            'provider': 'bookshare',
            'provider_id': '554433',
            'metadata': {
                'title': 'Bookshare Work',
                'authors': ['Elena Vance'],
                'publisher': 'Harbor Press',
                'publication_year': '2024',
                'source_url': 'https://www.bookshare.org/browse/book/554433',
            },
        },
    )
    register_intake(
        lib,
        pub_path,
        {
            'provider': 'publisher',
            'provider_id': 'pub-99',
            'metadata': {
                'title': 'Publisher Work',
                'authors': ['Marcus Reed'],
                'publisher': 'Harbor Press',
                'publication_year': '2024',
                'source_url': 'https://example.org/catalog/pub-99',
            },
        },
    )
    lib.sync(semantic=False)
    works = {w['title']: w['id'] for w in lib.books()}
    bs_wid = works['Bookshare Work']
    pub_wid = works['Publisher Work']

    # 1. Review context must NOT promote Bookshare source_url into bibliography.url.
    bs_ctx = lib.review_context(bs_wid)
    bs_url_field = next(f for f in bs_ctx['fields'] if f['key'] == 'bibliography.url')
    assert bs_url_field['value'] is None
    assert 'url' not in bs_ctx['target']['bibliography']

    # Non-Bookshare publisher URL still promotes normally as candidate.
    pub_ctx = lib.review_context(pub_wid)
    pub_url_field = next(f for f in pub_ctx['fields'] if f['key'] == 'bibliography.url')
    assert pub_url_field['value'] == 'https://example.org/catalog/pub-99'

    # 2. Explicit curation writes reject both bookshare.org and read.bookshare.org in bibliography.url.
    for forbidden_url in (
        'https://www.bookshare.org/browse/book/554433',
        'https://read.bookshare.org/?bookshareId=554433&href=chapter1.xhtml',
    ):
        with pytest.raises(ValueError, match='Bookshare'):
            lib.annotate(
                bs_wid,
                {
                    'field': 'bibliography',
                    'value': {'url': forbidden_url},
                    'origin': 'user',
                    'status': 'confirmed',
                    'evidence': 'Attempted direct URL',
                },
            )

    # 3. AI proposal validation rejects Bookshare URLs proposed for bibliography.url.
    evidence = [{'id': 'blk_1', 'text': 'Harbor Press, 2024.', 'in_target': True, 'read_url': '/read/p1', 'locator': ''}]
    suggestions, unresolved = validate_proposals(
        {
            'suggestions': [
                {
                    'field': 'bibliography.url',
                    'value_json': json.dumps('https://read.bookshare.org/?bookshareId=554433'),
                    'rationale': 'Bookshare reader link',
                    'evidence': [{'source_id': 'blk_1', 'quote': 'Harbor Press, 2024.', 'summary': ''}],
                    'relationship': 'publication_fact',
                    'scope_supported': True,
                    'edition_match': True,
                    'matched_identifiers': [],
                    'reported_facts': [],
                    'strength': 'well_supported',
                    'strength_reason': 'Found URL',
                    'content_kinds': [],
                    'related_fields': [],
                }
            ],
            'unresolved': [],
            'assessments': [],
        },
        bs_ctx,
        evidence,
    )
    assert suggestions == []
    assert len(unresolved) == 1

    # 4. Citation drafting ignores any legacy Bookshare URL in curation without leaking into access/canonical/text.
    with lib._db() as db:
        passage_id = db.execute('SELECT id FROM passages WHERE work_id=? AND boilerplate=0 LIMIT 1', (bs_wid,)).fetchone()[0]
    curation_path = lib.state / 'curation.jsonl'
    legacy_row = {
        'id': 'edit_legacy_bs_url',
        'target_id': bs_wid,
        'field': 'bibliography',
        'value': {'url': 'https://read.bookshare.org/?bookshareId=554433&href=chapter1.xhtml'},
        'origin': 'user',
        'status': 'confirmed',
        'evidence': 'Legacy pre-fix record',
        'created_at': '2026-12-01T00:00:00+00:00',
    }
    curation_path.write_text(json.dumps(legacy_row) + '\n', encoding='utf-8')
    citation = lib.cite(passage_id)
    assert citation['links']['canonical'] is None
    assert citation['links']['acquisition'] == 'https://www.bookshare.org/browse/book/554433'
    assert 'bookshare.org' not in citation['full_note']
    assert 'bookshare.org' not in citation['short_note']
    assert 'bookshare.org' not in citation['bibliography']
    assert 'bookshare.org' not in citation['metadata']['access']


def test_bootstrap_resolves_multiple_acquisitions_deterministically_independent_of_sha_order(tmp_path):
    # Verify both SHA directions: (local SHA < bookshare SHA) AND (bookshare SHA < local SHA).
    seen_sha_orders = set()
    for idx in range(25):
        sub = tmp_path / f'case_{idx}'
        root = sub / 'books'
        path = _make_epub(root / f'Book_{idx}' / 'Book.epub', title=f'Synthetic Title {idx}')
        lib = Library(root)
        local_rec = register_intake(lib, path, {'provider': 'local', 'metadata': {'title': f'Local Label {idx}'}})
        bs_rec = register_intake(
            lib,
            path,
            {
                'provider': 'bookshare',
                'provider_id': str(800000 + idx),
                'metadata': {'title': f'Bookshare Title {idx}'},
            },
        )
        seen_sha_orders.add(local_rec['id'] < bs_rec['id'])
        lib.sync(semantic=False)
        cat = lib._catalog()
        work = next(iter(cat['works'].values()))
        file_rec = next(iter(cat['files'].values()))
        assert work['metadata']['bookshare_id'] == str(800000 + idx)
        assert work['metadata']['acquisition_provider'] == 'bookshare'
        assert work['metadata']['acquisition_source_label'] == 'Bookshare accessible export'
        assert file_rec['acquisition_id'] == bs_rec['id']
        # Context-free repeat registration also resolves to the explicit bookshare record.
        re_reg = register_intake(lib, path)
        assert re_reg['provider'] == 'bookshare'
        assert re_reg['provider_id'] == str(800000 + idx)
        if len(seen_sha_orders) == 2:
            break
    assert seen_sha_orders == {True, False}


def test_provenance_audit_and_backfill_cli_and_api_safety(tmp_path, monkeypatch):
    calls = fake_provider(monkeypatch)
    root = tmp_path / 'books'
    epub_pages = _make_epub(root / 'EpubPages' / 'WithPages.epub', 'Epub With Pages', with_pages=True)
    epub_nopages = _make_epub(root / 'EpubNoPages' / 'NoPages.epub', 'Epub Missing Pages', with_pages=False)
    docx_plain = docx(root / 'DocxPlain' / 'Plain.docx', [('Heading1', 'Chapter 1'), 'Plain Word text without page markers.'])

    orig_digests = {p: digest(p) for p in (epub_pages, epub_nopages, docx_plain)}
    lib = Library(root)
    lib.sync(semantic=False)
    works = {w['title']: w['id'] for w in lib.books()}

    # Add existing Bookshare provenance to NoPages only.
    lib.set_work_provenance(works['NoPages'], provider='bookshare', provider_id='100200')

    # Agent CLI may run read-only provenance audit.
    monkeypatch.setenv('LIBRARY_AGENT_NAME', 'agent-helper')
    audit = run(parser().parse_args(['--root', str(root), 'intake', 'provenance', 'audit', '--json']))
    assert audit['summary']['total_works'] == 3
    assert audit['summary']['with_bookshare_id_count'] == 1
    assert audit['summary']['missing_bookshare_id_count'] == 2
    assert audit['summary']['with_printed_page_markers_count'] == 1
    assert audit['summary']['missing_printed_page_markers_count'] == 2
    by_id = {row['work_id']: row for row in audit['works']}
    assert by_id[works['WithPages']]['missing_bookshare_id'] is True
    assert by_id[works['WithPages']]['has_printed_page_markers'] is True
    assert by_id[works['NoPages']]['bookshare_id'] == '100200'
    assert by_id[works['NoPages']]['missing_printed_page_markers'] is True
    assert by_id[works['Plain']]['missing_bookshare_id'] is True
    assert by_id[works['Plain']]['missing_printed_page_markers'] is True

    # Agent CLI is refused on `intake provenance set` (author-only).
    with pytest.raises(PolicyRefusalError):
        run(
            parser().parse_args([
                '--root',
                str(root),
                'intake',
                'provenance',
                'set',
                works['WithPages'],
                '--provider',
                'bookshare',
                '--provider-id',
                '765432',
                '--json',
            ])
        )
    monkeypatch.delenv('LIBRARY_AGENT_NAME', raising=False)

    # Preserve existing local_only permission when backfilling provenance.
    lib.set_ai_permission(works['WithPages'], 'local_only', reason='Personal restriction', origin='user_choice')

    # Author runs backfill via CLI.
    updated = run(
        parser().parse_args([
            '--root',
            str(root),
            'intake',
            'provenance',
            'set',
            works['WithPages'],
            '--provider',
            'bookshare',
            '--provider-id',
            '765432',
            '--source-url',
            'https://www.bookshare.org/browse/book/765432',
            '--json',
        ])
    )
    assert updated['changed'] is True
    assert updated['bookshare_id'] == '765432'
    assert updated['exact_index_updated'] is True
    assert lib.ai_permission(works['WithPages'])['is_local_only'] is True
    assert lib.book(works['WithPages'])['metadata']['bookshare_id'] == '765432'
    assert not (lib.state / 'intakes').exists()
    assert not (lib.state / 'costs.jsonl').exists()
    assert calls == []
    assert {p: digest(p) for p in orig_digests} == orig_digests

    # Canonical acquisition record is created with 0o600 permissions.
    acq_path = lib.state / 'acquisitions' / f"{updated['acquisition_id']}.json"
    assert stat.S_IMODE(os.stat(acq_path).st_mode) == 0o600

    # Idempotent repeat does not duplicate or report changed.
    repeat = lib.set_work_provenance(
        works['WithPages'],
        provider='bookshare',
        provider_id='765432',
        source_url='https://www.bookshare.org/browse/book/765432',
    )
    assert repeat['changed'] is False

    # Conflicting provider_id without replace=True fails closed.
    with pytest.raises(ProvenanceConflictError):
        lib.set_work_provenance(works['WithPages'], provider='bookshare', provider_id='999999')

    # HTTP API audit & backfill with CSRF and conflict/404 handling.
    client, headers = _csrf_client(lib)
    api_audit = client.get('/api/intake/provenance?missing_only=true')
    assert api_audit.status_code == 200
    assert api_audit.json()['summary']['returned_works'] == 2

    api_bad = client.post(
        f"/api/intake/provenance/{works['Plain']}",
        headers=headers,
        json={'fields': {'provider': 'bookshare', 'provider_id': 'not-numeric'}},
    )
    assert api_bad.status_code == 400

    api_conflict = client.post(
        f"/api/intake/provenance/{works['WithPages']}",
        headers=headers,
        json={'fields': {'provider': 'bookshare', 'provider_id': '999999'}},
    )
    assert api_conflict.status_code == 409

    api_ok = client.post(
        f"/api/intake/provenance/{works['Plain']}",
        headers=headers,
        json={'fields': {'provider': 'bookshare', 'provider_id': '334455'}},
    )
    assert api_ok.status_code == 200
    assert api_ok.json()['bookshare_id'] == '334455'

    # replace=True cleanly supersedes old record across sync() and subsequent idempotent repeats.
    replaced = client.post(
        f"/api/intake/provenance/{works['NoPages']}",
        headers=headers,
        json={'fields': {'provider': 'bookshare', 'provider_id': '998877', 'replace': 'true'}},
    )
    assert replaced.status_code == 200
    assert replaced.json()['bookshare_id'] == '998877'
    lib.sync(semantic=False)
    assert lib.book(works['NoPages'])['metadata']['bookshare_id'] == '998877'
    repeat_replaced = lib.set_work_provenance(works['NoPages'], provider='bookshare', provider_id='998877')
    assert repeat_replaced['changed'] is False

    # Symlink at target acquisition record fails closed on O_NOFOLLOW.
    decoy = tmp_path / 'decoy.json'
    decoy.write_text('{}', encoding='utf-8')
    acq_path.unlink()
    acq_path.symlink_to(decoy)
    with pytest.raises(ValueError, match='symbolic link'):
        lib.set_work_provenance(
            works['WithPages'],
            provider='bookshare',
            provider_id='765432',
            source_url='https://www.bookshare.org/browse/book/765432',
            replace=True,
        )


def test_bookshare_smu_course_note_not_forced_local_only_while_smu_library_is(tmp_path, monkeypatch):
    calls = fake_provider(monkeypatch)
    root = tmp_path / 'books'

    # 1. Bookshare book mentioning SMU Perkins course in format_reason and source_label is NOT forced local_only.
    bs_course = _make_epub(root / 'BSCourse' / 'CourseBook.epub', 'Course Bookshare Title')
    lib = Library(root)
    _install_budget(lib)
    bs_ctx = {
        'provider': 'bookshare',
        'provider_id': '777888',
        'source_label': 'Bookshare EPUB for SMU HX 6300',
        'provenance': {'format_reason': 'Required reading for SMU Perkins School of Theology course'},
        'metadata': {'title': 'Course Bookshare Title'},
    }
    bs_job = lib.intake(bs_course.parent, bs_ctx, review_metadata=True)
    assert bs_job['ai_processing_permission']['is_local_only'] is False
    assert bs_job['ai_processing_permission']['permission'] == 'external_allowed'
    drain(lib)
    assert len(calls) > 0  # Fake provider was called for unrestricted Bookshare copy.

    # 2. Explicit --ai-permission local-only wins on Bookshare with SMU course note.
    calls.clear()
    bs_explicit = _make_epub(root / 'BSExplicit' / 'Explicit.epub', 'Explicit Local Bookshare')
    explicit_job = lib.intake(bs_explicit.parent, bs_ctx, ai_permission='local-only')
    assert explicit_job['ai_processing_permission']['is_local_only'] is True
    drain(lib)
    assert calls == []

    # 3. context.ai_processing_permission = local_only wins on Bookshare.
    bs_ctx_perm = _make_epub(root / 'BSContextPerm' / 'CtxPerm.epub', 'Context Perm Bookshare')
    ctx_perm_job = lib.intake(
        bs_ctx_perm.parent,
        {**bs_ctx, 'ai_processing_permission': 'local_only'},
    )
    assert ctx_perm_job['ai_processing_permission']['is_local_only'] is True
    drain(lib)
    assert calls == []

    # 4. licensed_library: true wins even when provider == 'bookshare'.
    bs_licensed_flag = _make_epub(root / 'BSLicensedFlag' / 'Flagged.epub', 'Flagged Bookshare')
    flagged_job = lib.intake(
        bs_licensed_flag.parent,
        {**bs_ctx, 'licensed_library': True},
    )
    assert flagged_job['ai_processing_permission']['is_local_only'] is True
    assert flagged_job['ai_processing_permission']['origin'] == 'institutional_license'
    drain(lib)
    assert calls == []

    # 5. SMU Libraries / Bridwell / ILL / ProQuest / EBSCO / HathiTrust / Course Reserves default to local_only.
    institutional_cases = [
        {'provider': 'smu_libraries', 'source_label': 'SMU Libraries Catalog'},
        {'provider': 'bridwell', 'source_label': 'Bridwell Library Reserve'},
        {'provider': 'ill', 'source_label': 'SMU ILLiad Scan'},
        {'provider': 'proquest', 'metadata': {'source_url': 'https://ebookcentral.proquest.com/lib/smu/detail.action?docID=1'}},
        {'provider': 'ebsco', 'source_label': 'EBSCOhost eBook'},
        {'provider': 'hathitrust', 'source_label': 'HathiTrust Digital Library'},
        {'provider': 'local', 'source_label': 'Course Reserves Reading'},
    ]
    for idx, inst_ctx in enumerate(institutional_cases):
        inst_path = _make_epub(root / f'Inst_{idx}' / f'Inst_{idx}.epub', f'Institutional {idx}')
        inst_job = lib.intake(inst_path.parent, {**inst_ctx, 'metadata': {'title': f'Institutional {idx}', **inst_ctx.get('metadata', {})}})
        assert inst_job['ai_processing_permission']['is_local_only'] is True
        assert inst_job['ai_processing_permission']['origin'] == 'institutional_license'
    drain(lib)
    assert calls == []


def test_worker_active_and_zero_paid_sync_exact_intake_cli(tmp_path, monkeypatch):
    calls = fake_provider(monkeypatch)
    root = tmp_path / 'books'
    book = _make_epub(root / 'SyncBook' / 'SyncBook.epub', 'Fast Sync Title', with_pages=True)
    ctx_path = tmp_path / 'bs_context.json'
    ctx_path.write_text(
        json.dumps({
            'provider': 'bookshare',
            'provider_id': '246810',
            'metadata': {'title': 'Fast Sync Title'},
        }),
        encoding='utf-8',
    )
    lib = Library(root)
    _install_budget(lib, semantic=True)

    # Server/worker closed -> worker_active is False.
    status_closed = run(parser().parse_args(['--root', str(root), 'intake', 'status', '--json']))
    assert status_closed == {'intakes': [], 'worker_active': False}

    # Author enqueues with review_metadata=True and --run-exact: exact text becomes ready synchronously,
    # while authorized paid semantic + metadata_review stages stay queued with zero provider calls.
    res = run(
        parser().parse_args([
            '--root',
            str(root),
            'intake',
            '--path',
            str(book.parent),
            '--context',
            str(ctx_path),
            '--review-metadata',
            '--run-exact',
            '--json',
        ])
    )
    assert res['readiness']['text'] == 'ready'
    assert res['readiness']['semantic'] == 'pending'
    assert res['readiness']['metadata_review'] == 'pending'
    assert res['status'] == 'queued'
    assert res['worker_active'] is False
    assert calls == []
    assert not (lib.state / 'costs.jsonl').exists()
    assert lib.search('harbor lanterns', engine='exact')['direct']

    # Second book queued without --run-exact, then run synchronously via `intake run INTAKE_ID --exact-only`
    # even in agent mode (LIBRARY_AGENT_NAME set).
    book2 = _make_epub(root / 'SyncBook2' / 'SyncBook2.epub', 'Second Fast Title', with_pages=True)
    ctx2_path = tmp_path / 'bs2_context.json'
    ctx2_path.write_text(
        json.dumps({'provider': 'bookshare', 'provider_id': '246811', 'metadata': {'title': 'Second Fast Title'}}),
        encoding='utf-8',
    )
    queued = run(
        parser().parse_args([
            '--root',
            str(root),
            'intake',
            '--path',
            str(book2.parent),
            '--context',
            str(ctx2_path),
            '--local-only',
            '--json',
        ])
    )
    assert queued['readiness']['text'] == 'pending'

    # While worker claim is held, worker_active is True and run_exact refuses without deadlocking.
    with intake._worker_claim(lib) as claimed:
        assert claimed
        busy_status = run(parser().parse_args(['--root', str(root), 'intake', 'status', queued['id'], '--json']))
        assert busy_status['worker_active'] is True
        with pytest.raises(ValueError, match='worker operation is currently running'):
            lib.run_intake_exact(queued['id'])

    monkeypatch.setenv('LIBRARY_AGENT_NAME', 'agent-helper')
    ran = run(
        parser().parse_args([
            '--root',
            str(root),
            'intake',
            'run',
            queued['id'],
            '--exact-only',
            '--json',
        ])
    )
    monkeypatch.delenv('LIBRARY_AGENT_NAME', raising=False)
    assert ran['readiness']['text'] == 'ready'
    assert ran['status'] == 'complete'
    assert ran['stage'] == 'complete'
    assert calls == []

    # Running app with enable_intake_worker=True reports worker_active: True on status.
    with TestClient(create_app(lib, enable_intake_worker=True), base_url='http://127.0.0.1:18765'):
        active_status = lib.intake_status()
        assert active_status['worker_active'] is True
    assert lib.intake_status()['worker_active'] is False


def test_audit_ignores_docx_layout_breaks_counts_pdf_evidence_and_preserves_existing_intake(tmp_path, monkeypatch):
    from test_pdf_intake import make_synthetic_pdf

    calls = fake_provider(monkeypatch)
    root = tmp_path / 'books'

    # 1. Synthetic DOCX containing Word layout page breaks (must NOT count as printed-page markers).
    docx_breaks = root / 'DocxLayout' / 'LayoutBreaks.docx'
    docx_breaks.parent.mkdir(parents=True, exist_ok=True)
    word_ns = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
    doc_xml = (
        f'<w:document xmlns:w="{word_ns}"><w:body>'
        '<w:p><w:r><w:t>First synthetic paragraph.</w:t>'
        '<w:br w:type="page"/><w:lastRenderedPageBreak/>'
        '<w:t>Second synthetic paragraph after Word layout break.</w:t></w:r></w:p>'
        '</w:body></w:document>'
    )
    with ZipFile(docx_breaks, 'w') as zf:
        zf.writestr(
            '[Content_Types].xml',
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>',
        )
        zf.writestr('word/document.xml', doc_xml)

    # 2. Synthetic PDF with explicit /PageLabels (must count as printed-page markers).
    pdf_path = make_synthetic_pdf(
        root / 'PdfLabeled' / 'Labeled.pdf',
        [{'lines': [(72, 700, 'Printed page evidence synthetic text.', 12, '/F1')]}],
        page_labels=[(0, {'/S': '/D', '/St': 42})],
    )

    # 3. Pre-existing queued local intake on EPUB.
    epub_queued = _make_epub(root / 'QueuedEpub' / 'Queued.epub', 'Queued EPUB Title', with_pages=True)

    lib = Library(root)
    lib.sync(semantic=False)
    queued_job = lib.intake(epub_queued.parent, {'provider': 'local', 'metadata': {'title': 'Queued EPUB Title'}})
    assert queued_job['status'] == 'queued'
    work_by_folder = {w['folder']: w['id'] for w in lib.books()}

    audit = lib.audit_intake_provenance()
    by_work = {row['work_id']: row for row in audit['works']}
    docx_wid = work_by_folder[str(docx_breaks.parent)]
    pdf_wid = work_by_folder[str(pdf_path.parent)]
    queued_wid = work_by_folder[str(epub_queued.parent)]

    assert by_work[docx_wid]['has_printed_page_markers'] is False
    assert by_work[docx_wid]['missing_printed_page_markers'] is True
    assert by_work[pdf_wid]['has_printed_page_markers'] is True
    assert by_work[pdf_wid]['missing_printed_page_markers'] is False

    # Backfilling provenance on a work with an existing intake job does NOT create duplicate intake jobs.
    assert len(lib.intake_status()['intakes']) == 1
    res = lib.set_work_provenance(queued_wid, provider='bookshare', provider_id='555666')
    assert res['changed'] is True
    assert len(lib.intake_status()['intakes']) == 1
    assert calls == []


def test_provenance_openapi_schema_and_docs_cli_examples(tmp_path):
    import re
    import shlex

    root = tmp_path / 'books'
    _make_epub(root / 'DocCheck' / 'DocCheck.epub', 'Doc Check', with_pages=True)
    lib = Library(root)
    lib.sync(semantic=False)

    app = create_app(lib, enable_intake_worker=False)
    schema = app.openapi()
    prov_get = schema['paths']['/api/intake/provenance']['get']
    prov_post = schema['paths']['/api/intake/provenance/{work_id}']['post']
    assert '422' not in prov_get['responses']
    assert '422' not in prov_post['responses']
    assert {'200', '400'} <= set(prov_get['responses'])
    assert {'200', '400', '403', '404', '409', '507'} <= set(prov_post['responses'])

    client, headers = _csrf_client(lib)
    # Malformed JSON returns 400 (never 422/500).
    bad_json = client.post(
        '/api/intake/provenance/work_nonexistent',
        headers=headers,
        content=b'{not valid json',
    )
    assert bad_json.status_code == 400

    # Over-deep JSON body (>128 nesting) fails closed with 400.
    deep_payload = '{"fields":' * 140 + '"x"' + '}' * 140
    too_deep = client.post(
        '/api/intake/provenance/work_nonexistent',
        headers=headers,
        content=deep_payload.encode('utf-8'),
    )
    assert too_deep.status_code == 400

    # Missing CSRF token returns 403.
    no_csrf = client.post(
        '/api/intake/provenance/work_nonexistent',
        headers={'Origin': 'http://127.0.0.1:18765', 'Content-Type': 'application/json'},
        json={'fields': {'provider': 'bookshare', 'provider_id': '123456'}},
    )
    assert no_csrf.status_code == 403

    # Unknown work_id returns 404.
    missing_work = client.post(
        '/api/intake/provenance/work_does_not_exist',
        headers=headers,
        json={'fields': {'provider': 'bookshare', 'provider_id': '123456'}},
    )
    assert missing_work.status_code == 404

    # All ./bin/library commands documented in docs/intake.md parse cleanly with cli.parser().
    intake_doc = (Path(__file__).resolve().parent.parent / 'docs' / 'intake.md').read_text(encoding='utf-8')
    cli_parser = parser()
    parsed_count = 0
    for block in re.findall(r'```sh\n(.*?)```', intake_doc, flags=re.DOTALL):
        for raw_line in block.splitlines():
            line = raw_line.strip()
            if not line or not line.startswith('./bin/library '):
                continue
            tokens = shlex.split(line)[1:]
            ns = cli_parser.parse_args(tokens)
            assert ns.command == 'intake'
            parsed_count += 1
    assert parsed_count >= 10


def test_audit_regressions_url_conflicts_isbn_run_exact_and_multi_worker(tmp_path, monkeypatch):
    from book_library import citations
    from book_library.disk_guard import InsufficientDiskSpace
    from book_library.intake_registration import extract_bookshare_id_from_url, validate_bookshare_provider_id
    from book_library.storage import append_jsonl, atomic_json, read_json
    from test_pdf_intake import make_synthetic_pdf

    # #11 Conflicting IDs within a Bookshare URL are rejected.
    assert extract_bookshare_id_from_url('https://www.bookshare.org/browse/book/999?id=123') is None
    assert extract_bookshare_id_from_url('https://www.bookshare.org/browse/book/999?bookId=999') == '999'
    with pytest.raises(ValueError, match='source_url'):
        validate_bookshare_provider_id('999', source_urls=('https://www.bookshare.org/browse/book/999?id=123',))

    # #12 Bare ISBN-10 / ISBN-13 without corroborating Bookshare source_url are rejected.
    with pytest.raises(ValueError, match='ISBN'):
        validate_bookshare_provider_id('9780306406157')
    with pytest.raises(ValueError, match='ISBN'):
        validate_bookshare_provider_id('0306406152')
    assert (
        validate_bookshare_provider_id(
            '9780306406157',
            source_urls=('https://www.bookshare.org/browse/book/9780306406157',),
        )
        == '9780306406157'
    )

    root = tmp_path / 'books'
    book_a = _make_epub(root / 'BookA' / 'BookA.epub', 'Book A Title', with_pages=True)
    # Unrelated broken file that would fail/extract if run_exact scanned the whole library.
    unrelated = root / 'Unrelated' / 'Broken.epub'
    unrelated.parent.mkdir(parents=True, exist_ok=True)
    unrelated.write_bytes(b'not a valid epub zip')

    lib = Library(root)
    _install_budget(lib)

    # #6 run_exact scopes indexing to the target job/work (unrelated stays untouched).
    job_a = lib.intake(book_a.parent, {'provider': 'local', 'metadata': {'title': 'Book A Title'}}, local_only=True)
    exact_a = lib.run_intake_exact(job_a['id'])
    assert exact_a['readiness']['text'] == 'ready'
    assert all(str(unrelated) not in f['path'] for f in lib._catalog()['files'].values())

    # #1 run_exact pauses with source_changed if queued file bytes change before indexing.
    book_changed = _make_epub(root / 'BookChanged' / 'Changed.epub', 'Changed Title', with_pages=True)
    job_chg = lib.intake(book_changed.parent, {'provider': 'local', 'metadata': {'title': 'Changed Title'}}, local_only=True)
    _make_epub(book_changed, 'Mutated Title Content', with_pages=True)
    paused_chg = lib.run_intake_exact(job_chg['id'])
    assert paused_chg['status'] == 'paused'
    assert paused_chg['reason_code'] == 'source_changed'

    # #2 Context-free repeat intake after provenance backfill reuses original intake job (no duplicate job).
    work_a = exact_a['work_ids'][0]
    acq_a_path = lib.state / 'acquisitions' / f"{job_a['acquisition_id']}.json"
    acq_a_raw = read_json(acq_a_path)
    acq_a_raw['files'][0]['source_path'] = '/private/downloads/book_a.zip'
    acq_a_raw['files'][0]['archive_member'] = 'BookA.epub'
    acq_a_raw['validation'] = {'files_hashed': True, 'retained_source_checked': True, 'archive_ok': True}
    atomic_json(acq_a_path, acq_a_raw)

    backfilled = lib.set_work_provenance(
        work_a,
        provider='bookshare',
        provider_id='445566',
        source_url='https://www.bookshare.org/browse/book/445566',
    )
    # #3 Preserved file evidence + validation across metadata-only backfill.
    new_acq_raw = read_json(lib.state / 'acquisitions' / f"{backfilled['acquisition_id']}.json")
    assert new_acq_raw['files'][0].get('archive_member') == 'BookA.epub'
    assert new_acq_raw['validation']['retained_source_checked'] is True
    assert new_acq_raw['validation']['archive_ok'] is True

    # Re-submitting Book A without context reuses job_a['id'] instead of creating a duplicate.
    repeat_job = lib.intake(book_a.parent)
    assert repeat_job['id'] == job_a['id']
    assert sum(1 for j in lib.intake_status()['intakes'] if j['work_ids'] == [work_a]) == 1

    # #10 Replacing provider_id without --source-url clears stale Bookshare source_url cleanly.
    replaced_id = lib.set_work_provenance(work_a, provider='bookshare', provider_id='556677', replace=True)
    assert replaced_id['source_url'] is None
    assert 'source_url' not in (lib.book(work_a)['metadata'] or {})

    # #7 Disk space check runs on indexed work provenance backfill even when exact_build_needed is False.
    monkeypatch.setattr('book_library.disk_guard.exact_build_needed', lambda _lib: False)
    monkeypatch.setattr(
        'book_library.disk_guard.check_build_space',
        lambda _lib, _kind: (_ for _ in ()).throw(
            InsufficientDiskSpace(
                'Simulated full disk',
                build='exact',
                free_bytes=0,
                safety_margin_bytes=1,
                available_for_build_bytes=0,
                estimated_peak_bytes=1,
                shortfall_bytes=1,
                details={},
            )
        ),
    )
    with pytest.raises(InsufficientDiskSpace):
        lib.set_work_provenance(work_a, provider='bookshare', provider_id='667788', replace=True)
    monkeypatch.undo()

    # #8 Interrupted exact refresh (stale active shard) is completed on identical repeat backfill.
    with lib._db() as db:
        row = db.execute('SELECT data FROM works WHERE id=?', (work_a,)).fetchone()
        assert json.loads(row['data'])['metadata']['bookshare_id'] == '556677'
    # Simulate catalog updated to 778899 while exact shard was NOT refreshed yet.
    monkeypatch.setattr(
        lib,
        '_refresh_work_exact_metadata_locked',
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError('Simulated interruption')),
    )
    with pytest.raises(RuntimeError, match='Simulated interruption'):
        lib.set_work_provenance(work_a, provider='bookshare', provider_id='778899', replace=True)
    monkeypatch.undo()
    repaired = lib.set_work_provenance(work_a, provider='bookshare', provider_id='778899')
    assert repaired['changed'] is True
    assert repaired['exact_index_updated'] is True
    with lib._db() as db:
        row = db.execute('SELECT data FROM works WHERE id=?', (work_a,)).fetchone()
        assert json.loads(row['data'])['metadata']['bookshare_id'] == '778899'

    # #13 Multiple concurrent worker_lifespan processes keep worker_active=True until the last exits.
    with TestClient(create_app(lib, enable_intake_worker=True), base_url='http://127.0.0.1:18765'):
        assert lib.intake_status()['worker_active'] is True
        with TestClient(create_app(lib, enable_intake_worker=True), base_url='http://127.0.0.1:18765'):
            assert lib.intake_status()['worker_active'] is True
        assert lib.intake_status()['worker_active'] is True
    assert lib.intake_status()['worker_active'] is False

    # #4 Historical segment with Bookshare URL loads, cites (omitting URL), and reindexes cleanly;
    # new segment edits with Bookshare URL are rejected.
    hit = lib.search('harbor lanterns', engine='exact')['direct'][0]
    with lib._db() as db:
        prow = db.execute('SELECT * FROM passages WHERE id=?', (hit['id'],)).fetchone()
        from book_library import block_records
        pblocks = block_records.blocks_in_range(db, prow['work_id'], prow['first_ordinal'], prow['last_ordinal'])
    append_jsonl(
        lib.state / 'curation.jsonl',
        {
            'id': 'edit_legacy_seg_bs',
            'target_id': hit['id'],
            'field': 'segments',
            'origin': 'user',
            'status': 'confirmed',
            'evidence': 'Legacy historical segment fixture.',
            'value': [
                {
                    'first_block_id': pblocks[0]['id'],
                    'last_block_id': pblocks[-1]['id'],
                    'text_type': 'prose',
                    'attribution': 'Test Author',
                    'bibliography': {
                        'type': 'book',
                        'title': 'Book A Title',
                        'url': 'https://www.bookshare.org/browse/book/778899',
                    },
                }
            ],
        },
    )
    unrelated.unlink()
    unrelated.parent.rmdir()
    lib.sync(rebuild=True, semantic=False)
    cited = citations.cite_passage(lib, hit['id'])
    assert cited['links']['canonical'] is None
    with pytest.raises(ValueError, match='Bookshare'):
        lib.annotate(
            hit['id'],
            {
                'field': 'segments',
                'origin': 'user',
                'status': 'confirmed',
                'evidence': 'New write test.',
                'value': [
                    {
                        'first_block_id': pblocks[0]['id'],
                        'last_block_id': pblocks[-1]['id'],
                        'text_type': 'prose',
                        'attribution': 'Test Author',
                        'bibliography': {
                            'type': 'book',
                            'title': 'Book A Title',
                            'url': 'https://www.bookshare.org/browse/book/778899',
                        },
                    }
                ],
            },
        )

    # #5 Carrying explicit PDF permission coverage across metadata-only provenance backfill.
    pdf_file = make_synthetic_pdf(
        root / 'PdfExt' / 'Ext.pdf',
        [{'lines': [(72, 700, 'Approved synthetic PDF prose.', 12, '/F1')]}],
        page_labels=[(0, {'/S': '/D', '/St': 15})],
    )
    pdf_job = lib.intake(
        pdf_file.parent,
        {'provider': 'local', 'metadata': {'title': 'Approved PDF'}},
        ai_permission='external-allowed',
        ai_permission_reason='Public domain synthetic work',
    )
    lib.run_intake_exact(pdf_job['id'])
    pdf_wid = lib.intake_status(pdf_job['id'])['work_ids'][0]
    assert lib.ai_permission(pdf_wid)['is_local_only'] is False
    lib.set_work_provenance(pdf_wid, provider='bookshare', provider_id='223344')
    assert lib.ai_permission(pdf_wid)['is_local_only'] is False

    # #9 Replacing a legacy .catalog/library.json acquisition stays superseded across sync().
    legacy_root = tmp_path / 'legacy_books'
    legacy_ep = _make_epub(legacy_root / 'Legacy' / 'Legacy.epub', 'Legacy Title')
    (legacy_root / '.catalog').mkdir(parents=True, exist_ok=True)
    legacy_manifest = {
        'books': [
            {
                'title': 'Legacy Title',
                'author': 'Legacy Author',
                'folder': str(legacy_ep.parent),
                'bookshare_id': '111222',
                'files': [{'path': str(legacy_ep), 'name': legacy_ep.name, 'format': 'epub'}],
            }
        ]
    }
    (legacy_root / '.catalog' / 'library.json').write_text(json.dumps(legacy_manifest), encoding='utf-8')
    legacy_lib = Library(legacy_root)
    legacy_lib.sync(semantic=False)
    legacy_wid = legacy_lib.books()[0]['id']
    legacy_lib.set_work_provenance(legacy_wid, provider='bookshare', provider_id='999111', replace=True)
    legacy_lib.sync(semantic=False)
    assert legacy_lib.book(legacy_wid)['metadata']['bookshare_id'] == '999111'
    repeat_leg = legacy_lib.set_work_provenance(legacy_wid, provider='bookshare', provider_id='999111')
    assert repeat_leg['changed'] is False
    # Original .catalog/library.json was never edited.
    assert json.loads((legacy_root / '.catalog' / 'library.json').read_text(encoding='utf-8')) == legacy_manifest

    # Superseding canonical acquisition with replace=True works even after source bytes change + sync().
    changed_root = tmp_path / 'changed_replace'
    changed_ep = _make_epub(changed_root / 'ModBook' / 'ModBook.epub', 'Initial Bookshare Text')
    changed_lib = Library(changed_root)
    old_bs = register_intake(
        changed_lib,
        changed_ep,
        {
            'provider': 'bookshare',
            'provider_id': '314159',
            'metadata': {'title': 'Initial Bookshare Text', 'source_url': 'https://www.bookshare.org/browse/book/314159'},
        },
    )
    changed_lib.sync(semantic=False)
    changed_wid = changed_lib.books()[0]['id']
    assert changed_lib.book(changed_wid)['metadata']['bookshare_id'] == '314159'
    # Modify source bytes in place and sync (identity hash now differs from old_bs['identity']).
    _make_epub(changed_ep, 'Updated Publisher Edition Text')
    changed_lib.sync(semantic=False)
    changed_lib.set_work_provenance(
        changed_wid,
        provider='publisher',
        provider_id='pub-2026',
        source_label='Publisher edition',
        replace=True,
    )
    assert read_json(changed_lib.state / 'acquisitions' / f"{old_bs['id']}.json").get('superseded_by')
    changed_lib.sync(semantic=False)
    mod_meta = changed_lib.book(changed_wid)['metadata']
    assert mod_meta['acquisition_provider'] == 'publisher'
    assert mod_meta.get('bookshare_id') is None
    assert mod_meta.get('source_url') is None

    # Metadata-refresh exact path refuses cache repair when source bytes changed on disk,
    # preventing old-hash extraction cache poisoning.
    poison_root = tmp_path / 'no_cache_poison'
    poison_ep = _make_epub(poison_root / 'Poison' / 'Poison.epub', 'Original Safe Title')
    poison_lib = Library(poison_root)
    poison_lib.sync(semantic=False)
    poison_wid = poison_lib.books()[0]['id']
    old_file_rec = next(iter(poison_lib._catalog()['files'].values()))
    old_sha = old_file_rec['sha256']
    old_cache = poison_lib.state / 'extractions' / old_file_rec['cache']
    assert old_cache.is_file()
    old_cache.unlink()
    _make_epub(poison_ep, 'Mutated Unsynced Poison Text')
    with pytest.raises(ValueError, match='changed on disk'):
        poison_lib.set_work_provenance(poison_wid, provider='bookshare', provider_id='424242')
    # Old-hash cache was NOT recreated with mutated bytes, and source hash + active shard stay preserved.
    assert not old_cache.exists()
    assert poison_lib._catalog()['files'][old_file_rec['id']]['sha256'] == old_sha
    with poison_lib._db() as db:
        assert 'harbor lanterns' in db.execute('SELECT text FROM passages WHERE work_id=?', (poison_wid,)).fetchone()['text']
    # Normal sync updates sha256 cleanly and then repeat backfill succeeds.
    poison_lib.sync(semantic=False)
    repaired_poison = poison_lib.set_work_provenance(poison_wid, provider='bookshare', provider_id='424242')
    assert repaired_poison['changed'] is True
    assert poison_lib.book(poison_wid)['metadata']['bookshare_id'] == '424242'
    assert poison_lib.search('harbor lanterns', engine='exact')['direct'][0]['work_id'] == poison_wid
    assert digest(poison_ep) != old_sha
