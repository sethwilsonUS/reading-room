"""Per-source AI processing permissions: durability, zero-leak guards, coverage, and confirmation."""
from __future__ import annotations

import json
import sqlite3
import sys
from types import SimpleNamespace

from fastapi.testclient import TestClient
import numpy as np
import pytest

from book_library import ai_permissions, cli, intake, public_config, review_ai, review_jobs, semantic, semantic_library
from book_library.ai_permissions import (
    ExternalAIProhibitedError,
    PermissionConfirmationRequiredError,
    PermissionConflictError,
)
from book_library.cli import parser as cli_parser, run as cli_run
from book_library.service import Library
from book_library.storage import atomic_json, open_sqlite, read_json
from book_library.storage_maintenance import storage as run_storage
from book_library.web import create_app
from test_service import docx

ORIGIN = 'http://127.0.0.1:8765'


def drain(lib: Library, limit: int = 80) -> None:
    for _ in range(limit):
        if not intake.run_next(lib):
            return
    pytest.fail('Synthetic intake queue did not settle.')


def accept_budget(lib: Library) -> None:
    public_config.accept_budget(
        lib,
        timezone='UTC',
        approval_evidence='Synthetic test explicitly accepts spending limits.',
    )


def fake_openai_embeddings(monkeypatch):
    """Install a recording fake OpenAI embedding provider returning deterministic unit vectors."""
    calls: list[dict] = []

    def embed_openai(state, texts, scope='pilot'):
        calls.append({'texts': list(texts), 'scope': scope})
        vectors = np.zeros((len(texts), semantic.OPENAI_DIMENSIONS), dtype=np.float32)
        for i, text in enumerate(texts):
            vectors[i, i % 16] = 1.0
            vectors[i, (len(text) % 32) + 16] = 0.5
        norms = np.linalg.norm(vectors, axis=1, keepdims=True)
        return vectors / norms

    monkeypatch.setattr(semantic, 'embed_openai', embed_openai)
    return calls


def fake_review_client(monkeypatch):
    """Install a recording fake AsyncOpenAI client for review_ai."""
    calls: list[dict] = []

    class FakeResponses:
        async def create(self, **kwargs):
            calls.append(kwargs)
            payload = {'suggestions': [], 'assessments': [], 'unresolved': []}
            return {
                'id': 'resp_synthetic',
                'status': 'completed',
                'model': review_ai.MODEL,
                'service_tier': 'default',
                'output_text': json.dumps(payload),
                'output': [{
                    'type': 'message',
                    'content': [{'type': 'output_text', 'text': json.dumps(payload)}],
                }],
                'usage': {
                    'input_tokens': 120,
                    'output_tokens': 40,
                    'input_tokens_details': {'cached_tokens': 0, 'cache_write_tokens': 0},
                },
            }

    class FakeClient:
        def __init__(self):
            self.responses = FakeResponses()

        async def close(self):
            return None

    async def make_client(_key):
        return FakeClient()

    monkeypatch.setattr(review_ai, 'api_key', lambda _state: 'synthetic-key-never-sent')
    monkeypatch.setattr(review_ai, '_make_client', make_client)
    return calls


def two_book_library(tmp_path):
    root = tmp_path / 'books'
    open_book = docx(
        root / 'OpenBook' / 'open.docx',
        [
            ('Heading1', 'Chapter One'),
            'OPEN_PUBLIC_CANARY_1001 Copper birds gather beside the bright river.',
        ],
    )
    restricted_book = docx(
        root / 'LicensedBook' / 'licensed.docx',
        [
            ('Heading1', 'Chapter One'),
            'SECRET_LOCAL_ONLY_CANARY_94721 Licensed e-resource prose must never leave this computer.',
        ],
    )
    lib = Library(root)
    lib.sync(semantic=False)
    by_title = {book['title']: book['id'] for book in lib.books()}
    open_id = by_title['open']
    restricted_id = by_title['licensed']
    lib.set_ai_permission(
        restricted_id,
        'local_only',
        reason='Licensed library e-resource; institutional license prohibits commercial AI ingestion.',
        origin='institutional_license',
    )
    return lib, open_id, restricted_id, open_book, restricted_book


def test_permission_persists_across_rebuild_compaction_and_migration(tmp_path):
    lib, open_id, restricted_id, _, _ = two_book_library(tmp_path)

    initial = lib.book(restricted_id)['ai_processing_permission']
    assert initial['permission'] == 'local_only'
    assert initial['is_local_only'] is True
    assert initial['origin'] == 'institutional_license'
    assert 'institutional license' in initial['reason'].lower()
    assert initial['recorded'] is True
    assert initial['version'] == 1

    open_perm = lib.book(open_id)['ai_processing_permission']
    assert open_perm['permission'] == 'external_allowed'
    assert open_perm['is_local_only'] is False

    # Survives full exact rebuild, storage compaction, and legacy migration.
    lib.sync(rebuild=True, semantic=False)
    run_storage(lib, compact=True)
    public_config.migrate_legacy(lib, approval_evidence='Synthetic migration verification')

    after = lib.book(restricted_id)['ai_processing_permission']
    assert after['permission'] == 'local_only'
    assert after['origin'] == 'institutional_license'
    assert after['reason'] == initial['reason']
    assert after['version'] == 1
    assert len(ai_permissions.permission_history(lib, restricted_id)) == 1


@pytest.mark.parametrize(
    'context',
    [
        {'provider': 'university_library', 'metadata': {'title': 'Licensed Volume'}},
        {'provider': 'interlibrary_loan', 'metadata': {'title': 'ILL Copy'}},
        {'provider': 'local', 'source_label': 'Licensed library e-resource', 'metadata': {'title': 'E-Resource'}},
        {
            'provider': 'publisher',
            'metadata': {
                'title': 'Database Title',
                'source_url': 'https://ebookcentral.proquest.com/lib/example/detail.action?docID=123',
            },
        },
        {'provider': 'local', 'provenance': {'institutional_license': True}, 'metadata': {'title': 'Campus Copy'}},
    ],
)
def test_licensed_library_intake_defaults_safely_to_local_only(tmp_path, monkeypatch, context):
    root = tmp_path / 'books'
    source = docx(
        root / 'LicensedIntake' / 'source.docx',
        [('Heading1', 'Opening'), 'LICENSED_INTAKE_CANARY_55123 Institutional reading copy.'],
    )
    lib = Library(root)
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval')
    public_config.set_review_default(lib, True, approval_evidence='Synthetic review default on')
    embed_calls = fake_openai_embeddings(monkeypatch)
    review_calls = fake_review_client(monkeypatch)

    job = lib.intake(source.parent, context)
    assert job['ai_processing_permission']['permission'] == 'local_only'
    assert job['ai_processing_permission']['origin'] == 'institutional_license'
    assert job['readiness']['semantic'] == 'skipped_local_only'
    assert job['readiness']['metadata_review'] == 'skipped_local_only'

    drain(lib)
    done = lib.intake_status(job['id'])
    assert done['status'] == 'complete'
    assert done['readiness'] == {
        'text': 'ready',
        'semantic': 'skipped_local_only',
        'metadata_review': 'skipped_local_only',
    }
    assert done['counts']['reviewed'] == 0
    assert done['counts']['skipped_local_only'] == done['counts']['total']
    assert done['counts']['skipped_local_only'] > 0
    assert embed_calls == []
    assert review_calls == []
    assert not (lib.state / 'costs.jsonl').exists()

    work_id = done['work_ids'][0]
    assert lib.ai_permission(work_id)['is_local_only'] is True
    assert lib.search('LICENSED_INTAKE_CANARY_55123', engine='exact')['direct']


def test_ordinary_book_with_library_in_title_is_not_falsely_restricted(tmp_path):
    root = tmp_path / 'books'
    source = docx(root / 'Alexandria' / 'source.docx', ['Notes about the ancient library of Alexandria.'])
    lib = Library(root)
    context = {
        'provider': 'local',
        'source_label': 'My personal library copy',
        'metadata': {'title': 'The Library of Alexandria'},
    }
    job = lib.intake(source.parent, context)
    assert job['ai_processing_permission']['permission'] == 'external_allowed'
    assert job['ai_processing_permission']['is_local_only'] is False


def test_semantic_build_never_sends_local_only_source_text_to_external_provider(tmp_path, monkeypatch):
    lib, open_id, restricted_id, _, _ = two_book_library(tmp_path)
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval')
    embed_calls = fake_openai_embeddings(monkeypatch)

    built = semantic_library.build_index(lib)
    assert built['changed'] is True
    assert built['coverage_books'] == 1
    assert built['eligible_books'] == 1
    assert built['local_only_skipped_books'] == 1
    assert built['work_ids'] == [open_id]
    assert restricted_id in built['excluded_local_only_work_ids']

    all_sent = '\n'.join(text for call in embed_calls for text in call['texts'])
    assert 'OPEN_PUBLIC_CANARY_1001' in all_sent
    assert 'SECRET_LOCAL_ONLY_CANARY_94721' not in all_sent
    assert 'Licensed e-resource prose' not in all_sent

    sem_status = semantic_library.status(lib)
    assert sem_status['state'] == 'ready'
    assert sem_status['pending'] is False
    assert sem_status['coverage_books'] == 1
    assert sem_status['total_books'] == 2
    assert sem_status['eligible_books'] == 1
    assert sem_status['eligible_unindexed_books'] == 0
    assert sem_status['local_only_books'] == 1
    assert sem_status['local_only_skipped_books'] == 1

    # Search warns honestly about excluded local-only sources while returning exact matches for them.
    combined = lib.search('SECRET_LOCAL_ONLY_CANARY_94721')
    assert combined['direct']
    assert any('local-only' in warning.lower() for warning in combined['warnings'])


def test_semantic_build_when_all_sources_are_local_only_makes_zero_provider_calls(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    docx(root / 'OnlyRestricted' / 'book.docx', ['ONLY_RESTRICTED_CANARY_77441 Never send externally.'])
    lib = Library(root)
    lib.sync(semantic=False)
    work_id = lib.books()[0]['id']
    lib.set_ai_permission(
        work_id,
        'local_only',
        reason='Institutional e-resource license.',
        origin='institutional_license',
    )
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval')
    embed_calls = fake_openai_embeddings(monkeypatch)

    estimate = semantic_library.estimate_index(lib, engine='openai')
    assert estimate['uncached_tokens'] == 0
    assert estimate['estimated_api_dollars'] == 0
    assert estimate['eligible_books'] == 0
    assert estimate['local_only_skipped_books'] == 1

    built = semantic_library.build_index(lib)
    assert built['windows'] == 0
    assert built['coverage_books'] == 0
    assert built['local_only_skipped_books'] == 1
    assert embed_calls == []
    assert not (lib.state / 'costs.jsonl').exists()
    assert semantic_library.search(lib, 'ONLY_RESTRICTED_CANARY_77441') == []


def test_mid_build_permission_change_stops_semantic_batch_before_external_call(tmp_path, monkeypatch):
    lib, open_id, _, _, _ = two_book_library(tmp_path)
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval')
    embed_calls = fake_openai_embeddings(monkeypatch)

    def flip_before_call():
        lib.set_ai_permission(
            open_id,
            'local_only',
            reason='User restricted source mid-build.',
            origin='user_choice',
        )
        return True

    with pytest.raises(ExternalAIProhibitedError):
        semantic_library.build_index(lib, should_continue=flip_before_call)
    assert embed_calls == []


def test_ai_metadata_review_never_sends_local_only_source_text_through_any_path(tmp_path, monkeypatch):
    lib, open_id, restricted_id, _, restricted_book = two_book_library(tmp_path)
    accept_budget(lib)
    review_calls = fake_review_client(monkeypatch)

    # 1. Direct review_ai.suggest on work and section targets.
    work_ctx = lib.review_context(restricted_id)
    assert work_ctx['ai_processing_permission']['is_local_only'] is True
    with pytest.raises(ExternalAIProhibitedError):
        review_ai.suggest(lib, work_ctx)

    hit = lib.search('SECRET_LOCAL_ONLY_CANARY_94721', engine='exact')['direct'][0]
    section_ctx = lib.review_context(hit['section_id'])
    with pytest.raises(ExternalAIProhibitedError):
        review_ai.suggest(lib, section_ctx)

    # 2. Protected web endpoint POST /api/ui/review/{target_id}/suggest.
    with TestClient(create_app(lib), base_url=ORIGIN) as client:
        csrf = client.get('/api/ui/bootstrap').json()['csrf']
        headers = {'Origin': ORIGIN, 'X-CSRF-Token': csrf}
        page_data = client.get('/api/ui/review/' + restricted_id).json()['data']
        assert page_data['ai_permission']['is_local_only'] is True
        rejected = client.post(
            '/api/ui/review/' + restricted_id + '/suggest',
            json={'fields': {'revision': page_data['review']['revision'], 'generation_request_id': page_data['request_id']}},
            headers=headers,
        )
        assert rejected.status_code == 400
        assert 'Local only' in rejected.json()['data']['error']

    # 3. Intake authorize_review refused for local-only source.
    job = lib.intake(restricted_book.parent)
    drain(lib)
    with pytest.raises(ExternalAIProhibitedError):
        lib.review_intake(job['id'])

    assert review_calls == []
    assert not (lib.state / 'costs.jsonl').exists()

    # 4. Companion external_allowed book in the same library still works normally.
    open_result = review_ai.suggest(lib, lib.review_context(open_id), allow_external=False)
    assert open_result['status'] == 'complete'
    assert len(review_calls) == 1
    assert 'SECRET_LOCAL_ONLY_CANARY_94721' not in json.dumps(review_calls)


def test_pilot_build_refuses_local_only_work_before_openai_call(tmp_path, monkeypatch):
    lib, _, restricted_id, _, _ = two_book_library(tmp_path)
    embed_calls = fake_openai_embeddings(monkeypatch)
    monkeypatch.setattr(
        semantic,
        '_validate_manifest',
        lambda _lib, _windows=None: (
            {'work_ids': [restricted_id], 'tokenizer_revision': 'rev', 'source_hashes': {}},
            [{'id': 'w1', 'work_id': restricted_id, 'text': 'SECRET_LOCAL_ONLY_CANARY_94721'}],
        ),
    )
    monkeypatch.setattr(semantic, '_validate_sources', lambda _lib, _manifest: None)
    with pytest.raises(ExternalAIProhibitedError):
        semantic.build_engine(lib, 'openai', [])
    assert embed_calls == []


def test_honest_coverage_reports_distinguish_local_only_skips_from_eligible_unindexed(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    first = docx(root / 'BookOne' / 'one.docx', [('Heading1', 'Ch 1'), 'First eligible book about rivers.'])
    second = docx(root / 'BookTwo' / 'two.docx', [('Heading1', 'Ch 1'), 'Second eligible book about mountains.'])
    third = docx(root / 'BookThree' / 'three.docx', [('Heading1', 'Ch 1'), 'THIRD_RESTRICTED_CANARY Licensed material.'])
    lib = Library(root)
    lib.sync(semantic=False)
    ids = {b['title']: b['id'] for b in lib.books()}
    lib.set_ai_permission(
        ids['three'],
        'local_only',
        reason='Licensed library e-resource.',
        origin='institutional_license',
    )
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'openai', approval_evidence='Synthetic approval')
    embed_calls = fake_openai_embeddings(monkeypatch)
    review_calls = fake_review_client(monkeypatch)

    # Index only BookOne via intake scope so BookTwo remains eligible-unindexed and BookThree is local-only skipped.
    first_file_id = next(fid for fid, f in lib._catalog()['files'].items() if f['work_id'] == ids['one'])
    semantic_library.build_index(lib, allowed_file_ids=[first_file_id], budget_scope='monthly')
    assert 'THIRD_RESTRICTED_CANARY' not in '\n'.join(t for c in embed_calls for t in c['texts'])

    # AI-review only BookOne so BookTwo remains eligible-unreviewed and BookThree is local-only skipped.
    ctx = lib.review_context(ids['one'])
    res = review_ai.suggest(lib, ctx, allow_external=False)
    lib.store_review_suggestions(ids['one'], res, revision=ctx['revision'])
    assert len(review_calls) == 1

    report = lib.status()
    assert report['ai_permissions']['total_books'] == 3
    assert report['ai_permissions']['local_only_books'] == 1
    assert report['ai_permissions']['external_allowed_books'] == 2
    assert report['ai_permissions']['local_only_work_ids'] == [ids['three']]

    sem = report['semantic']
    assert sem['total_books'] == 3
    assert sem['eligible_books'] == 2
    assert sem['coverage_books'] == 1
    assert sem['eligible_unindexed_books'] == 1
    assert sem['local_only_books'] == 1
    assert sem['local_only_skipped_books'] == 1
    assert sem['pending'] is True

    ai_rev = report['ai_review']
    assert ai_rev['total_books'] == 3
    assert ai_rev['eligible_books'] == 2
    assert ai_rev['ai_reviewed_books'] == 1
    assert ai_rev['eligible_unreviewed_books'] == 1
    assert ai_rev['local_only_skipped_books'] == 1

    citations = report['citations']
    assert citations['local_only_books'] == 1
    assert citations['books_needing_core_metadata_review_eligible_for_ai'] == 2
    assert citations['books_needing_core_metadata_review_local_only'] == 1

    # Full-library sync indexes BookTwo, leaving 0 eligible unindexed and 1 local-only skipped.
    semantic_library.build_index(lib)
    sem_after = semantic_library.status(lib)
    assert sem_after['state'] == 'ready'
    assert sem_after['coverage_books'] == 2
    assert sem_after['eligible_books'] == 2
    assert sem_after['eligible_unindexed_books'] == 0
    assert sem_after['local_only_skipped_books'] == 1
    assert 'THIRD_RESTRICTED_CANARY' not in '\n'.join(t for c in embed_calls for t in c['texts'])


def test_changing_to_less_restrictive_requires_confirmation_in_service_cli_and_web(tmp_path):
    lib, _, restricted_id, _, restricted_book = two_book_library(tmp_path)

    # 1. Service API refuses loosening without confirm_less_restrictive=True.
    with pytest.raises(PermissionConfirmationRequiredError):
        lib.set_ai_permission(
            restricted_id,
            'external_allowed',
            reason='Attempting to loosen without confirmation.',
            origin='user_choice',
        )
    assert lib.ai_permission(restricted_id)['is_local_only'] is True

    # Optimistic concurrency rejects stale version.
    with pytest.raises(PermissionConflictError):
        lib.set_ai_permission(
            restricted_id,
            'local_only',
            reason='Updated wording.',
            origin='institutional_license',
            expected_version=0,
        )

    # 2. CLI refuses loosening without --confirm-less-restrictive and succeeds with it.
    def run_cli(*args):
        return cli_run(cli_parser().parse_args(['--root', str(lib.root), *map(str, args), '--json']))

    listing = run_cli('ai-permission', 'status')
    assert listing['summary']['local_only_books'] == 1
    detail = run_cli('ai-permission', 'status', restricted_id)
    assert detail['ai_processing_permission']['permission'] == 'local_only'

    with pytest.raises(PermissionConfirmationRequiredError):
        run_cli(
            'ai-permission', 'set', restricted_id,
            '--permission', 'external-allowed',
            '--reason', 'Replaced with personal copy.',
        )
    assert lib.ai_permission(restricted_id)['is_local_only'] is True

    loosened = run_cli(
        'ai-permission', 'set', restricted_id,
        '--permission', 'external-allowed',
        '--reason', 'Replaced with personal DRM-free copy.',
        '--origin', 'user_choice',
        '--confirm-less-restrictive',
    )
    assert loosened['permission'] == 'external_allowed'
    assert loosened['confirmed_less_restrictive'] is True
    assert not (lib.state / 'costs.jsonl').exists()

    # 3. Restricting back to local-only does NOT require confirmation.
    re_restricted = run_cli(
        'ai-permission', 'set', restricted_id,
        '--permission', 'local-only',
        '--origin', 'institutional_license',
        '--reason', 'Re-applied institutional restriction.',
    )
    assert re_restricted['is_local_only'] is True

    # 4. Web UI endpoints on both Book page and Intake page enforce CSRF, Origin, version, and confirmation.
    job = lib.intake(restricted_book.parent)
    drain(lib)
    with TestClient(create_app(lib), base_url=ORIGIN) as client:
        csrf = client.get('/api/ui/bootstrap').json()['csrf']
        headers = {'Origin': ORIGIN, 'X-CSRF-Token': csrf}

        # Missing CSRF rejected with 403.
        book_view = client.get('/api/ui/books/' + restricted_id).json()['data']
        version = str(book_view['ai_permission']['version'])
        assert client.post(
            '/api/ui/books/' + restricted_id + '/ai-permission',
            json={'fields': {'version': version, 'permission': 'external_allowed', 'origin': 'user_choice', 'reason': 'No CSRF'}},
        ).status_code == 403

        # Missing confirmation rejected with 400; permission stays local_only, and error stays panel-scoped.
        unconfirmed = client.post(
            '/api/ui/books/' + restricted_id + '/ai-permission',
            json={'fields': {'version': version, 'permission': 'external_allowed', 'origin': 'user_choice', 'reason': 'Personal copy'}},
            headers=headers,
        )
        assert unconfirmed.status_code == 400
        assert unconfirmed.json()['data']['error'] == ''
        assert 'explicit confirmation' in unconfirmed.json()['data']['permission_error'].lower()
        assert lib.ai_permission(restricted_id)['is_local_only'] is True

        # Stale version rejected with 409.
        stale = client.post(
            '/api/ui/books/' + restricted_id + '/ai-permission',
            json={'fields': {'version': '0', 'permission': 'local_only', 'origin': 'user_choice', 'reason': 'Stale'}},
            headers=headers,
        )
        assert stale.status_code == 409

        # Confirmed change on Book page succeeds and syncs to Intake page.
        confirmed = client.post(
            '/api/ui/books/' + restricted_id + '/ai-permission',
            json={'fields': {
                'version': version,
                'permission': 'external_allowed',
                'origin': 'user_choice',
                'reason': 'Personal copy verified.',
                'confirm_less_restrictive': 'yes',
            }},
            headers=headers,
        )
        assert confirmed.status_code == 200
        assert confirmed.json()['data']['ai_permission']['permission'] == 'external_allowed'

        intake_view = client.get('/api/ui/intake/' + job['id']).json()['data']
        assert intake_view['ai_permission']['permission'] == 'external_allowed'
        intake_version = str(intake_view['ai_permission']['version'])

        # Restrict from Intake page (no confirmation needed), verify Book page reflects immediately.
        restricted_resp = client.post(
            '/api/ui/intake/' + job['id'] + '/ai-permission',
            json={'fields': {
                'version': intake_version,
                'permission': 'local_only',
                'origin': 'institutional_license',
                'reason': 'Restricted from intake screen.',
            }},
            headers=headers,
        )
        assert restricted_resp.status_code == 200
        assert restricted_resp.json()['data']['ai_permission']['is_local_only'] is True
        assert restricted_resp.json()['data']['can_request_review'] is False
        assert lib.ai_permission(restricted_id)['is_local_only'] is True

        # Loosening from Intake page without confirmation is rejected with 400.
        intake_version2 = str(restricted_resp.json()['data']['ai_permission']['version'])
        intake_unconfirmed = client.post(
            '/api/ui/intake/' + job['id'] + '/ai-permission',
            json={'fields': {
                'version': intake_version2,
                'permission': 'external_allowed',
                'origin': 'user_choice',
                'reason': 'Unconfirmed from intake.',
            }},
            headers=headers,
        )
        assert intake_unconfirmed.status_code == 400
        assert intake_unconfirmed.json()['data']['error'] == ''
        assert 'explicit confirmation' in intake_unconfirmed.json()['data']['permission_error'].lower()
        assert lib.ai_permission(restricted_id)['is_local_only'] is True


def test_intake_cli_ai_permission_flags_and_licensed_override_confirmation(tmp_path):
    root = tmp_path / 'books'
    source = docx(root / 'LicensedBook' / 'book.docx', ['Licensed library course reading.'])
    context_path = tmp_path / 'licensed-context.json'
    context_path.write_text(json.dumps({
        'provider': 'university_library',
        'source_label': 'University Library e-resource',
        'metadata': {'title': 'Course Reading'},
    }))

    def run_cli(*args):
        return cli_run(cli_parser().parse_args(['--root', str(root), *map(str, args), '--json']))

    # Attempting to override a licensed library default to external-allowed without confirmation fails.
    with pytest.raises(PermissionConfirmationRequiredError):
        run_cli(
            'intake', '--path', source.parent, '--context', context_path,
            '--ai-permission', 'external-allowed',
            '--ai-permission-reason', 'Unconfirmed override',
        )

    # Explicit local-only via CLI flags succeeds with custom reason & origin.
    other = docx(root / 'UserChoiceBook' / 'book.docx', ['Personal notes kept wholly local.'])
    job = run_cli(
        'intake', '--path', other.parent,
        '--ai-permission', 'local-only',
        '--ai-permission-origin', 'user_choice',
        '--ai-permission-reason', 'User chose to keep manuscript private.',
    )
    assert job['ai_processing_permission']['permission'] == 'local_only'
    assert job['ai_processing_permission']['origin'] == 'user_choice'
    assert job['ai_processing_permission']['reason'] == 'User chose to keep manuscript private.'


def test_existing_authorizations_and_cached_embeddings_are_preserved(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    docx(root / 'Alpha' / 'alpha.docx', [('Heading1', 'One'), 'Alpha open source text for semantic cache.'])
    docx(root / 'Beta' / 'beta.docx', [('Heading1', 'One'), 'Beta second source text for semantic cache.'])
    lib = Library(root)
    lib.sync(semantic=False)
    ids = {b['title']: b['id'] for b in lib.books()}

    accept_budget(lib)
    semantic_library.configure_engine(lib, 'openai', approval_evidence='Owner approved OpenAI embeddings')
    public_config.set_review_default(lib, True, approval_evidence='Owner enabled future review default')
    embed_calls = fake_openai_embeddings(monkeypatch)

    # Initial full build embeds both books and caches their vectors.
    first_build = semantic_library.build_index(lib)
    assert first_build['coverage_books'] == 2
    assert len(embed_calls) == 1
    config_before = read_json(lib.state / 'config.json')
    cache_files = list((lib.state / 'semantic' / 'cache').glob('*/content.sqlite3'))
    assert len(cache_files) == 1
    with open_sqlite(cache_files[0]) as cache_db:
        cached_count_before = cache_db.execute('SELECT count(*) FROM vectors').fetchone()[0]
    assert cached_count_before >= 2

    # Mark Beta as local-only: existing authorizations and cached vectors stay intact,
    # and rebuilding the OpenAI index makes ZERO new API calls while dropping Beta from active index.
    lib.set_ai_permission(
        ids['beta'],
        'local_only',
        reason='Marked local-only after initial build.',
        origin='user_choice',
    )
    assert read_json(lib.state / 'config.json') == config_before
    assert semantic_library.status(lib)['pending'] is True

    embed_calls.clear()
    second_build = semantic_library.build_index(lib)
    assert second_build['changed'] is True
    assert second_build['coverage_books'] == 1
    assert second_build['local_only_skipped_books'] == 1
    assert second_build['work_ids'] == [ids['alpha']]
    assert embed_calls == []  # 100% cache hit for Alpha; zero calls for Beta!
    with open_sqlite(cache_files[0]) as cache_db:
        assert cache_db.execute('SELECT count(*) FROM vectors').fetchone()[0] == cached_count_before

    # Explicitly confirm loosening Beta back to external_allowed: cached vectors are STILL reusable
    # with ZERO new API calls, and changing permission itself never triggered any call.
    lib.set_ai_permission(
        ids['beta'],
        'external_allowed',
        reason='Confirmed personal rights for external search.',
        origin='user_choice',
        confirm_less_restrictive=True,
    )
    assert embed_calls == []
    third_build = semantic_library.build_index(lib)
    assert third_build['coverage_books'] == 2
    assert third_build['local_only_skipped_books'] == 0
    assert embed_calls == []
    assert read_json(lib.state / 'config.json') == config_before


def test_mid_intake_and_mid_review_switch_to_local_only_stops_next_provider_call(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    source = docx(
        root / 'SwitchMidway' / 'source.docx',
        [('Heading1', 'Chapter One'), 'MIDWAY_CANARY_66109 Text restricted after indexing.'],
    )
    lib = Library(root)
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'openai', approval_evidence='Synthetic approval')
    public_config.set_review_default(lib, True, approval_evidence='Synthetic review default')
    embed_calls = fake_openai_embeddings(monkeypatch)
    review_calls = fake_review_client(monkeypatch)

    job = lib.intake(source.parent)
    # Run ONLY the first stage (exact text indexing).
    assert intake.run_next(lib) is True
    indexed = lib.intake_status(job['id'])
    assert indexed['readiness']['text'] == 'ready'
    assert indexed['stage'] == 'semantic'

    # Now switch the source to local_only before semantic or review runs.
    lib.set_intake_ai_permission(
        job['id'],
        'local_only',
        reason='User realized this copy is under an institutional license.',
        origin='institutional_license',
        expected_version=indexed['ai_processing_permission']['version'],
    )
    drain(lib)
    done = lib.intake_status(job['id'])
    assert done['status'] == 'complete'
    assert done['readiness'] == {
        'text': 'ready',
        'semantic': 'skipped_local_only',
        'metadata_review': 'skipped_local_only',
    }
    assert embed_calls == []
    assert review_calls == []
    assert not (lib.state / 'costs.jsonl').exists()

    # Also test switching to local_only between stage 1 (local) and stage 2 (web) of review_ai.suggest.
    work_id = done['work_ids'][0]
    lib.set_ai_permission(
        work_id,
        'external_allowed',
        reason='Confirmed eligible for stage-boundary test.',
        origin='user_choice',
        confirm_less_restrictive=True,
    )
    stage_calls: list[dict] = []

    class StageFlipResponses:
        async def create(self, **kwargs):
            stage_calls.append(kwargs)
            # Flip to local_only as soon as the first stage finishes; stage 2 (web) must NEVER fire.
            lib.set_ai_permission(
                work_id,
                'local_only',
                reason='Flipped to local-only before external web stage.',
                origin='user_choice',
            )
            payload = {
                'suggestions': [],
                'assessments': [],
                'unresolved': [{
                    'field': 'bibliography.publisher',
                    'reason': 'Publisher not printed in excerpt.',
                    'category': 'missing_information',
                    'evidence': [],
                    'reported_facts': [],
                }],
            }
            return {
                'id': 'resp_stage1',
                'status': 'completed',
                'model': review_ai.MODEL,
                'service_tier': 'default',
                'output_text': json.dumps(payload),
                'output': [{
                    'type': 'message',
                    'content': [{'type': 'output_text', 'text': json.dumps(payload)}],
                }],
                'usage': {
                    'input_tokens': 100,
                    'output_tokens': 30,
                    'input_tokens_details': {'cached_tokens': 0, 'cache_write_tokens': 0},
                },
            }

    class StageFlipClient:
        def __init__(self):
            self.responses = StageFlipResponses()

        async def close(self):
            return None

    async def make_flip_client(_key):
        return StageFlipClient()

    monkeypatch.setattr(review_ai, '_make_client', make_flip_client)
    partial = review_ai.suggest(lib, lib.review_context(work_id), allow_external=True)
    # Exactly 1 stage ran before flip; stage 2 (web) was blocked completely,
    # and the completed paid stage-1 result is preserved rather than discarded.
    assert len(stage_calls) == 1
    assert partial['status'] == 'partial'
    assert partial['failure_reason'] == 'local_only'
    assert any('Local only' in warning for warning in partial['warnings'])


def test_requeue_after_local_only_roundtrip_and_local_engine_may_continue(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    source = docx(
        root / 'RoundTrip' / 'source.docx',
        [('Heading1', 'One'), 'First chapter text.', ('Heading1', 'Two'), 'Second chapter text.'],
    )
    lib = Library(root)
    accept_budget(lib)
    public_config.set_review_default(lib, True, approval_evidence='Synthetic approval')
    review_calls = fake_review_client(monkeypatch)

    job = lib.intake(source.parent)
    # Index + review only the first target (work).
    assert intake.run_next(lib) is True  # _index
    assert intake.run_next(lib) is True  # _semantic (not enabled -> advances)
    assert intake.run_next(lib) is True  # _review work target
    assert len(review_calls) == 1

    # Switch to local_only: remaining targets become skipped_local_only.
    mid = lib.intake_status(job['id'])
    lib.set_intake_ai_permission(
        job['id'],
        'local_only',
        reason='Temporarily restricted.',
        origin='user_choice',
        expected_version=mid['ai_processing_permission']['version'],
    )
    # _may_continue allows local-engine semantic work while blocking external providers.
    assert intake._may_continue(lib, job['id'], external_provider=False) is True
    assert intake._may_continue(lib, job['id'], external_provider=True) is False
    drain(lib)
    assert len(review_calls) == 1
    assert lib.intake_status(job['id'])['status'] == 'complete'

    # Switch back to external_allowed with confirmation: no automatic replay!
    after_restrict = lib.intake_status(job['id'])
    lib.set_intake_ai_permission(
        job['id'],
        'external_allowed',
        reason='Confirmed eligible again.',
        origin='user_choice',
        confirm_less_restrictive=True,
        expected_version=after_restrict['ai_processing_permission']['version'],
    )
    drain(lib)
    assert len(review_calls) == 1

    # Explicit authorize_review requeues ONLY unfinished targets (never replaying the already-reviewed work target).
    requeued = lib.review_intake(job['id'])
    assert requeued['status'] == 'queued'
    drain(lib)
    # Exactly 2 section targets reviewed now (1 prior work + 2 sections = 3 total, zero replay of work!).
    assert len(review_calls) == 3
    assert lib.intake_status(job['id'])['status'] == 'complete'


def test_embed_openai_rechecks_source_permission_atomically_inside_reserve(tmp_path, monkeypatch):
    import sys
    lib, open_id, _, _, _ = two_book_library(tmp_path)
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval')
    open_file_id = next(fid for fid, f in lib._catalog()['files'].items() if f['work_id'] == open_id)
    closed = []

    def fake_openai_ctor(**_kwargs):
        # Flip to local_only AFTER initial pre-client check, BEFORE budget.reserve!
        lib.set_ai_permission(
            open_id,
            'local_only',
            reason='Restricted during client setup.',
            origin='user_choice',
        )
        return SimpleNamespace(
            embeddings=SimpleNamespace(create=lambda **_kw: pytest.fail('Local-only source reached OpenAI!')),
            close=lambda: closed.append(True),
        )

    monkeypatch.setitem(sys.modules, 'openai', SimpleNamespace(OpenAI=fake_openai_ctor))
    monkeypatch.setattr(semantic, 'api_key', lambda _state: 'synthetic-key-never-sent')
    with pytest.raises(ExternalAIProhibitedError):
        semantic.embed_openai(lib.state, ['OPEN_PUBLIC_CANARY_1001'], scope='monthly', source_file_ids=[open_file_id])
    assert closed == [True]
    assert not (lib.state / 'costs.jsonl').exists()


def test_pilot_build_rechecks_source_permission_between_batches(tmp_path, monkeypatch):
    lib, open_id, _, _, _ = two_book_library(tmp_path)
    # Create 65 windows so OpenAI pilot (batch_size=64) splits into 2 batches.
    windows = [{'id': f'w_{i}', 'work_id': open_id, 'text': f'Window {i}'} for i in range(65)]
    calls = []

    def fake_embed(state, texts, scope='pilot', **_kwargs):
        calls.append(len(texts))
        # Restrict source right after batch 1 completes so batch 2 MUST abort before dispatch.
        lib.set_ai_permission(
            open_id,
            'local_only',
            reason='Restricted between pilot batches.',
            origin='user_choice',
        )
        vec = np.ones((len(texts), semantic.OPENAI_DIMENSIONS), dtype=np.float32)
        return vec / np.linalg.norm(vec, axis=1, keepdims=True)

    monkeypatch.setattr(semantic, '_validate_manifest', lambda _lib, _w=None: ({'work_ids': [open_id], 'tokenizer_revision': 'rev', 'source_hashes': {}, 'windows_sha256': 'x', 'queries_sha256': 'y', 'generation': 'g'}, windows))
    monkeypatch.setattr(semantic, '_validate_sources', lambda _lib, _m: None)
    monkeypatch.setattr(semantic, 'embedding_config', lambda _e: {'engine': 'openai', 'dimensions': semantic.OPENAI_DIMENSIONS, 'window_tokenizer_revision': 'rev'})
    monkeypatch.setattr(semantic, '_check_local_limit', lambda _t, _k: None)
    monkeypatch.setattr(semantic, 'embed_openai', fake_embed)

    with pytest.raises(ExternalAIProhibitedError):
        semantic.build_engine(lib, 'openai', windows)
    assert calls == [64]


def test_intake_review_prohibited_error_cleans_up_journal_and_saves_skipped_target(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    source = docx(root / 'FlipDuringReview' / 'source.docx', [('Heading1', 'Ch 1'), 'Text flipped during review.'])
    lib = Library(root)
    accept_budget(lib)
    public_config.set_review_default(lib, True, approval_evidence='Synthetic approval')
    job = lib.intake(source.parent)
    assert intake.run_next(lib) is True  # _index
    assert intake.run_next(lib) is True  # _semantic

    def raise_prohibited(_lib, _ctx, **_kw):
        raise ExternalAIProhibitedError('Became local-only at provider boundary.')

    monkeypatch.setattr(review_ai, 'suggest', raise_prohibited)
    assert intake.run_next(lib) is True  # _review hits ExternalAIProhibitedError
    after = lib.intake_status(job['id'])
    assert after['active_operation'] is None
    work_target = next(t for t in after['targets'] if t['scope'] == 'work')
    assert work_target['status'] == 'skipped_local_only'


def test_semantic_search_expands_candidates_past_restricted_top_matches(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    # Build >100 windows in a restricted book and 1 window in an open book so restricted windows fill top-100.
    restricted_paras = []
    for i in range(105):
        restricted_paras.append(('Heading1', f'Restricted {i}'))
        restricted_paras.append(f'RESTRICTED_FILLER_{i} Synthetic filler passage.')
    docx(root / 'ManyRestricted' / 'many.docx', restricted_paras)
    docx(root / 'OneOpen' / 'open.docx', [('Heading1', 'Open'), 'OPEN_ELIGIBLE_TARGET_9911 Unique eligible passage.'])
    lib = Library(root)
    lib.sync(semantic=False)
    ids = {b['title']: b['id'] for b in lib.books()}
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval')

    def biased_embed(_state, texts, scope='pilot', **_kwargs):
        vectors = np.zeros((len(texts), semantic.OPENAI_DIMENSIONS), dtype=np.float32)
        for i, t in enumerate(texts):
            if 'OPEN_ELIGIBLE_TARGET_9911' in t:
                vectors[i, 0] = 0.7
                vectors[i, 1] = 0.714
            else:
                vectors[i, 0] = 1.0
        return vectors / np.linalg.norm(vectors, axis=1, keepdims=True)

    monkeypatch.setattr(semantic, 'embed_openai', biased_embed)
    built = semantic_library.build_index(lib)
    assert built['windows'] > 100

    # Now restrict ManyRestricted AFTER the index was built: search(limit=1) must expand past the 100 restricted hits
    # and still find OneOpen without returning any restricted hit!
    lib.set_ai_permission(
        ids['many'],
        'local_only',
        reason='Restricted after index build.',
        origin='institutional_license',
    )
    hits = semantic_library.search(lib, 'query matching vector zero', limit=1)
    assert len(hits) == 1
    assert hits[0]['work_id'] == ids['open']

    # Restricting the remaining book too terminates cleanly with zero hits (even after exact fallback).
    lib.set_ai_permission(
        ids['open'],
        'local_only',
        reason='All books now restricted.',
        origin='user_choice',
    )
    assert semantic_library.search(lib, 'query matching vector zero', limit=1) == []


def test_runtime_boundary_validation_rejects_malformed_permission_inputs(tmp_path):
    lib, open_id, _, _, _ = two_book_library(tmp_path)
    for bad_perm in ['', 'maybe', 'all', None, 123, True]:
        with pytest.raises(ValueError):
            ai_permissions.normalize_permission(bad_perm)
    for bad_origin in ['unknown_origin', 42, ['user_choice']]:
        with pytest.raises(ValueError):
            ai_permissions.normalize_origin(bad_origin)
    for bad_reason in ['', '   ', 'x' * 1001, 'bad\x00null', 123]:
        with pytest.raises(ValueError):
            lib.set_ai_permission(open_id, 'local_only', reason=bad_reason)
    with pytest.raises(ValueError):
        lib.set_ai_permission(open_id, 'local_only', reason='Valid reason', confirm_less_restrictive='yes')  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ai_permissions.parse_context_permission({'origin': 'user_choice', 'reason': 'Missing permission field'})
    with pytest.raises(ValueError):
        ai_permissions.parse_context_permission(['local_only'])
    with pytest.raises(LookupError):
        lib.set_ai_permission('work_nonexistent', 'local_only', reason='Unknown book')


def test_require_sources_external_allowed_fails_closed_on_unknown_or_missing_catalog(tmp_path):
    lib, open_id, _, _, _ = two_book_library(tmp_path)
    # Unknown file_id must fail closed instead of being silently omitted.
    with pytest.raises(ExternalAIProhibitedError):
        ai_permissions.require_sources_external_allowed(lib.state, file_ids=['file_unknown_xyz'])
    # Invalid / empty file_id or work_id must fail closed.
    with pytest.raises(ExternalAIProhibitedError):
        ai_permissions.require_sources_external_allowed(lib.state, file_ids=[''])
    with pytest.raises(ExternalAIProhibitedError):
        ai_permissions.require_sources_external_allowed(lib.state, work_ids=[''])
    # Missing catalog.json with file_ids must fail closed.
    empty_state = tmp_path / 'empty_state'
    empty_state.mkdir()
    with pytest.raises(ExternalAIProhibitedError):
        ai_permissions.require_sources_external_allowed(empty_state, file_ids=['file_any'])
    # Known eligible work_id succeeds cleanly.
    ai_permissions.require_sources_external_allowed(lib.state, work_ids=[open_id])


def test_bind_acquisition_to_work_never_drops_distinct_restricted_or_licensed_acquisition(tmp_path):
    lib, open_id, _, _, _ = two_book_library(tmp_path)
    # Record explicit external_allowed at version 2 on work (linked to acq_a).
    ai_permissions.set_acquisition_permission(
        lib,
        'acq_a',
        'local_only',
        reason='Initial local-only.',
        origin='user_choice',
        work_ids=[open_id],
    )
    lib.set_ai_permission(
        open_id,
        'external_allowed',
        reason='Loosened for acq_a.',
        origin='user_choice',
        confirm_less_restrictive=True,
    )
    assert lib.ai_permission(open_id)['version'] == 2
    assert lib.ai_permission(open_id)['is_local_only'] is False

    # Re-binding the SAME already-loosened acq_a keeps external_allowed.
    same = ai_permissions.bind_acquisition_to_work(lib, 'acq_a', open_id)
    assert same is not None and same['is_local_only'] is False

    # Binding a DISTINCT local_only acquisition (at lower version 1) MUST restrict the work.
    ai_permissions.set_acquisition_permission(
        lib,
        'acq_b',
        'local_only',
        reason='Distinct restricted copy.',
        origin='publisher_terms',
    )
    bound_b = ai_permissions.bind_acquisition_to_work(lib, 'acq_b', open_id)
    assert bound_b is not None and bound_b['is_local_only'] is True
    assert bound_b['version'] >= 3
    assert lib.ai_permission(open_id)['is_local_only'] is True

    # Loosen again (now covering acq_a and acq_b), then bind a DISTINCT unrecorded licensed acquisition acq_c.
    lib.set_ai_permission(
        open_id,
        'external_allowed',
        reason='Confirmed loosening for acq_a and acq_b.',
        origin='user_choice',
        confirm_less_restrictive=True,
    )
    assert lib.ai_permission(open_id)['is_local_only'] is False
    bound_c = ai_permissions.bind_acquisition_to_work(
        lib,
        'acq_c',
        open_id,
        acquisition_record={'id': 'acq_c', 'provider': 'university_library', 'source_label': 'University Library e-resource'},
    )
    assert bound_c is not None and bound_c['is_local_only'] is True
    assert bound_c['origin'] == 'institutional_license'
    assert lib.ai_permission(open_id)['is_local_only'] is True


def test_work_permission_round_trip_reconciles_linked_intake_and_review_button(tmp_path):
    from fastapi.testclient import TestClient
    from book_library.web import create_app

    root = tmp_path / 'books'
    source = docx(root / 'RoundTripBook' / 'book.docx', [('Heading1', 'Chapter 1'), 'Synthetic passage.'])
    lib = Library(root)
    accept_budget(lib)
    job = lib.intake(source, {'provider': 'university_library', 'source_label': 'University Library e-resource'})
    while intake.run_next(lib):
        pass
    work_id = lib.intake_status(job['id'])['work_ids'][0]

    # Verify intake starts skipped_local_only with review button hidden.
    app = create_app(lib)
    with TestClient(app, base_url=ORIGIN) as client:
        before = client.get('/api/ui/intake/' + job['id']).json()['data']
        assert before['ai_permission']['is_local_only'] is True
        assert before['can_request_review'] is False
        assert before['job']['readiness']['metadata_review'] == 'skipped_local_only'

        # Loosen from Book page / service (NOT intake endpoint!): linked intake must reconcile honestly.
        lib.set_ai_permission(
            work_id,
            'external_allowed',
            reason='Replaced with personal DRM-free copy.',
            origin='user_choice',
            confirm_less_restrictive=True,
        )
        after_loosen = client.get('/api/ui/intake/' + job['id']).json()['data']
        assert after_loosen['ai_permission']['is_local_only'] is False
        assert after_loosen['job']['readiness']['metadata_review'] == 'not_requested'
        assert after_loosen['can_request_review'] is True
        assert all(t['status'] == 'not_requested' for t in after_loosen['job']['targets'])

        # Restricting again from Book page / service reconciles intake back to skipped_local_only.
        lib.set_ai_permission(
            work_id,
            'local_only',
            reason='Re-restricted via book page.',
            origin='institutional_license',
        )
        after_restrict = client.get('/api/ui/intake/' + job['id']).json()['data']
        assert after_restrict['ai_permission']['is_local_only'] is True
        assert after_restrict['job']['readiness']['metadata_review'] == 'skipped_local_only'
        assert after_restrict['can_request_review'] is False


def test_disabled_semantic_status_has_consistent_coverage_and_unindexed_counts(tmp_path, monkeypatch):
    lib, _, _, _, _ = two_book_library(tmp_path)
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval')
    fake_openai_embeddings(monkeypatch)
    built = semantic_library.build_index(lib)
    assert built['coverage_books'] == 1
    assert built['local_only_skipped_books'] == 1

    semantic_library.disable_engine(lib)
    disabled_status = semantic_library.status(lib)
    assert disabled_status['state'] == 'disabled'
    assert disabled_status['coverage_books'] == 1
    assert disabled_status['eligible_books'] == 1
    assert disabled_status['local_only_skipped_books'] == 1
    assert disabled_status['eligible_unindexed_books'] == 0


def test_enqueue_intake_validates_before_mutating_state_and_updates_prior_dedup(tmp_path):
    root = tmp_path / 'books'
    licensed_dir = root / 'LicensedNoSideEffects'
    docx(licensed_dir / 'book.docx', ['Licensed library text.'])
    licensed_ctx = {'provider': 'university_library', 'source_label': 'University Library e-resource'}
    lib = Library(root)
    accept_budget(lib)

    # Requesting review_metadata=True on a licensed source must fail BEFORE writing acquisitions or permissions.
    with pytest.raises(ExternalAIProhibitedError):
        lib.intake(licensed_dir, licensed_ctx, review_metadata=True)
    assert list((lib.state / 'acquisitions').glob('*.json')) == []
    assert not (lib.state / 'ai-permissions.json').exists()
    assert not (lib.state / 'ai-permissions-history.jsonl').exists()
    assert list((lib.state / 'intakes').glob('*.json')) == []

    # Existing local-only book without accepted budget must raise ExternalAIProhibitedError (not budget error).
    root2 = tmp_path / 'books2'
    existing_doc = docx(root2 / 'AlreadyLocal' / 'book.docx', ['Restricted existing text.'])
    lib2 = Library(root2)
    lib2.sync(semantic=False)
    wid = lib2.books()[0]['id']
    lib2.set_ai_permission(wid, 'local_only', reason='Institutional terms.', origin='institutional_license')
    with pytest.raises(ExternalAIProhibitedError):
        lib2.intake(existing_doc, review_metadata=True)
    assert list((lib2.state / 'acquisitions').glob('*.json')) == []
    assert list((lib2.state / 'intakes').glob('*.json')) == []

    # Prior deduplication branch reconciles prior job to skipped_local_only when re-intaked as local_only.
    root3 = tmp_path / 'books3'
    book_doc = docx(root3 / 'DedupBook' / 'book.docx', [('Heading1', 'Ch 1'), 'Dedup passage.'])
    lib3 = Library(root3)
    lib3.sync(semantic=False)
    accept_budget(lib3)
    first_job = lib3.intake(book_doc, review_metadata=True)
    assert intake.run_next(lib3) is True  # indexing only so targets are queued
    # Simulate an existing prior intake recorded under a distinct prior ID so enqueue hits the prior dedup loop.
    orig_path = lib3.state / 'intakes' / (first_job['id'] + '.json')
    prior_data = read_json(orig_path)
    prior_data['id'] = 'prior_dedup_intake'
    atomic_json(lib3.state / 'intakes' / 'prior_dedup_intake.json', prior_data)
    orig_path.unlink()

    second_job = lib3.intake(
        book_doc,
        ai_permission='local_only',
        ai_permission_reason='Restricted on dedup intake.',
    )
    assert second_job['id'] == 'prior_dedup_intake'
    assert second_job['ai_processing_permission']['is_local_only'] is True
    assert second_job['readiness']['metadata_review'] == 'skipped_local_only'
    assert all(t['status'] == 'skipped_local_only' for t in second_job['targets'])
    # Confirm saved on disk too (not just returned in memory).
    persisted_prior = lib3.intake_status('prior_dedup_intake')
    assert persisted_prior['readiness']['metadata_review'] == 'skipped_local_only'
    assert all(t['status'] == 'skipped_local_only' for t in persisted_prior['targets'])


def test_permission_posts_preserve_query_params_on_intake_and_book_pages(tmp_path):
    root = tmp_path / 'books'
    source = docx(root / 'QueryParamBook' / 'book.docx', [('Heading1', 'Section 1'), 'Synthetic passage.'])
    lib = Library(root)
    job = lib.intake(source)
    while intake.run_next(lib):
        pass
    work_id = lib.intake_status(job['id'])['work_ids'][0]

    app = create_app(lib)
    with TestClient(app, base_url=ORIGIN) as client:
        csrf = client.get('/api/ui/bootstrap').json()['csrf']
        headers = {'Origin': ORIGIN, 'X-CSRF-Token': csrf}

        # Book POST preserves section_offset and outline_offset.
        book_view = client.get(f'/api/ui/books/{work_id}?section_offset=10&outline_offset=20').json()['data']
        b_resp = client.post(
            f'/api/ui/books/{work_id}/ai-permission',
            json={'fields': {
                'version': str(book_view['ai_permission']['version']),
                'permission': 'local_only',
                'origin': 'user_choice',
                'reason': 'Keep local while preserving offsets.',
                'section_offset': '10',
                'outline_offset': '20',
            }},
            headers=headers,
        )
        assert b_resp.status_code == 200
        b_data = b_resp.json()['data']
        assert b_data['section_offset'] == 10
        assert b_data['outline']['offset'] == 20
        assert b_data['error'] == ''
        assert b_data['permission_message']

        # Intake POST preserves view, offset, changes_offset, and work on both error and success.
        intake_view = client.get(f'/api/ui/intake/{job["id"]}?view=attention&offset=15&changes_offset=5&work={work_id}').json()['data']
        i_err = client.post(
            f'/api/ui/intake/{job["id"]}/ai-permission',
            json={'fields': {
                'version': str(intake_view['ai_permission']['version']),
                'permission': 'external_allowed',
                'origin': 'user_choice',
                'reason': 'Unconfirmed',
                'view': 'attention',
                'offset': '15',
                'changes_offset': '5',
                'work': work_id,
            }},
            headers=headers,
        )
        assert i_err.status_code == 400
        i_err_data = i_err.json()['data']
        assert i_err_data['view'] == 'attention'
        assert i_err_data['work'] == work_id
        assert i_err_data['error'] == ''
        assert 'explicit confirmation' in i_err_data['permission_error'].lower()


def test_cli_ai_permission_unknown_id_returns_clean_json_error(tmp_path, monkeypatch, capsys):
    lib, _, _, _, _ = two_book_library(tmp_path)
    for argv in (
        ['library', '--root', str(lib.root), 'ai-permission', 'status', 'work_does_not_exist', '--json'],
        ['library', '--root', str(lib.root), 'ai-permission', 'set', 'work_does_not_exist',
         '--permission', 'local-only', '--reason', 'Test', '--json'],
    ):
        monkeypatch.setattr(sys, 'argv', argv)
        rc = cli.main()
        captured = capsys.readouterr()
        assert rc == 1
        payload = json.loads(captured.err)
        assert 'error' in payload and payload['error']


def test_review_web_and_budget_reserve_review_handle_mid_flight_local_only_flip(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from book_library.budget import Budget
    from book_library.web import create_app

    lib, open_id, _, _, _ = two_book_library(tmp_path)
    accept_budget(lib)

    # 1. Budget.reserve_review with before_reserve aborts inside writer(state) before writing costs.jsonl.
    budget = Budget(lib.state)
    def abort_local_only():
        raise ExternalAIProhibitedError('Flipped to local-only before reserve.')
    with pytest.raises(ExternalAIProhibitedError):
        budget.reserve_review(before_reserve=abort_local_only)
    assert not (lib.state / 'costs.jsonl').exists()

    # 2. POST /api/ui/review/{target_id}/suggest records status='skipped_local_only' if flipped mid-flight.
    recorded_statuses: list[str] = []
    real_finish = review_jobs.finish_generation
    def spy_finish(library_arg, target_id_arg, generation_id_arg, *, status):
        recorded_statuses.append(status)
        return real_finish(library_arg, target_id_arg, generation_id_arg, status=status)

    def flip_and_raise(library_arg, _context, **_kwargs):
        library_arg.set_ai_permission(open_id, 'local_only', reason='Flipped mid-flight.', origin='institutional_license')
        raise ExternalAIProhibitedError('Blocked mid-flight.')

    monkeypatch.setattr(review_jobs, 'finish_generation', spy_finish)
    monkeypatch.setattr(review_ai, 'suggest', flip_and_raise)

    app = create_app(lib)
    with TestClient(app, base_url=ORIGIN) as client:
        csrf = client.get('/api/ui/bootstrap').json()['csrf']
        headers = {'Origin': ORIGIN, 'X-CSRF-Token': csrf}
        review_page = client.get('/api/ui/review/' + open_id).json()['data']
        resp = client.post(
            '/api/ui/review/' + open_id + '/suggest',
            json={'fields': {
                'revision': review_page['review']['revision'],
                'generation_request_id': review_page['request_id'],
            }},
            headers=headers,
        )
        assert resp.status_code == 400
        assert recorded_statuses == ['skipped_local_only']


def test_corrupt_null_symlink_permission_store_and_surrogate_reasons_fail_closed(tmp_path):
    lib, open_id, _, _, _ = two_book_library(tmp_path)
    open_file_id = next(fid for fid, rec in lib._catalog()['files'].items() if rec['work_id'] == open_id)
    store_path = lib.state / 'ai-permissions.json'

    # Unpaired UTF-16 surrogates are rejected before writing durable state.
    before_store = store_path.read_text()
    with pytest.raises(ValueError, match='surrogate'):
        lib.set_ai_permission(open_id, 'local_only', reason='Bad \ud800 surrogate', origin='user_choice')
    assert store_path.read_text() == before_store

    # JSON null, non-dict, missing sections, missing permission key, bool version, and symlink all fail closed.
    bad_payloads = [
        'null',
        '[]',
        '{"schema_version": 1, "works": null, "acquisitions": {}}',
        '{"schema_version": 1, "works": {}, "acquisitions": []}',
        '{"schema_version": 99, "works": {}, "acquisitions": {}}',
        json.dumps({'schema_version': 1, 'works': {open_id: {}}, 'acquisitions': {}}),
        json.dumps({'schema_version': 1, 'works': {open_id: {'permission': 'external_allowed', 'version': True}}, 'acquisitions': {}}),
    ]
    for payload in bad_payloads:
        store_path.write_text(payload)
        with pytest.raises(ValueError):
            ai_permissions.work_permission(lib, open_id)
        with pytest.raises(ExternalAIProhibitedError):
            ai_permissions.require_sources_external_allowed(lib.state, file_ids=[open_file_id])
        with pytest.raises(ExternalAIProhibitedError):
            ai_permissions.require_sources_external_allowed(lib.state, work_ids=[open_id])

    # Symlink at ai-permissions.json or writer.lock is rejected before read or lock acquisition.
    decoy = tmp_path / 'decoy.json'
    decoy.write_text('{"schema_version": 1, "works": {}, "acquisitions": {}}')
    store_path.unlink()
    store_path.symlink_to(decoy)
    try:
        with pytest.raises(ValueError, match='symbolic link'):
            ai_permissions.work_permission(lib, open_id)
        with pytest.raises(ExternalAIProhibitedError):
            ai_permissions.require_sources_external_allowed(lib.state, work_ids=[open_id])
        with pytest.raises(ValueError, match='symbolic link'):
            lib.set_ai_permission(open_id, 'local_only', reason='Blocked symlink write', origin='user_choice')
    finally:
        store_path.unlink()

    # Corrupt/null catalog.json fails closed even when only work_ids are passed.
    cat_path = lib.state / 'catalog.json'
    saved_catalog = cat_path.read_text()
    try:
        for bad_cat in ('null', '[]', '{invalid'):
            cat_path.write_text(bad_cat)
            with pytest.raises(ExternalAIProhibitedError):
                ai_permissions.require_sources_external_allowed(lib.state, work_ids=[open_id])
    finally:
        cat_path.write_text(saved_catalog)


def test_disk_guard_tracks_permission_changes_and_excludes_local_only_files(tmp_path, monkeypatch):
    from book_library import disk_guard

    lib, open_id, restricted_id, _, _ = two_book_library(tmp_path)
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'openai', approval_evidence='Synthetic approval')
    calls = fake_openai_embeddings(monkeypatch)

    # Initial semantic build indexes both works when both are unrestricted.
    lib.set_ai_permission(
        restricted_id,
        'external_allowed',
        reason='Initially unrestricted for comparison.',
        origin='user_choice',
        confirm_less_restrictive=True,
    )
    semantic_library.build_index(lib)
    assert not disk_guard.semantic_build_needed(lib)
    initial_texts = '\n'.join(text for call in calls for text in call['texts'])
    assert 'SECRET_LOCAL_ONLY_CANARY_94721' in initial_texts

    # Restricting one work invalidates semantic_build_needed immediately and lowers external semantic peak.
    est_both = disk_guard._estimate_artifacts(lib, engine='openai')
    lib.set_ai_permission(
        restricted_id,
        'local_only',
        reason='Now restricted by institutional license.',
        origin='institutional_license',
    )
    assert disk_guard.semantic_build_needed(lib) is True
    est_one = disk_guard._estimate_artifacts(lib, engine='openai')
    assert est_one['semantic_peak_bytes'] <= est_both['semantic_peak_bytes']

    # Rebuilding after restriction clears semantic_build_needed and never sends restricted text.
    calls.clear()
    semantic_library.build_index(lib)
    assert not disk_guard.semantic_build_needed(lib)
    rebuilt_texts = '\n'.join(text for call in calls for text in call['texts'])
    assert calls == []
    assert 'SECRET_LOCAL_ONLY_CANARY_94721' not in rebuilt_texts


def test_semantic_search_skips_paid_query_embedding_when_all_indexed_works_are_local_only(tmp_path, monkeypatch):
    lib, open_id, restricted_id, _, _ = two_book_library(tmp_path)
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'openai', approval_evidence='Synthetic approval')
    calls = fake_openai_embeddings(monkeypatch)

    semantic_library.build_index(lib)
    calls.clear()

    # Restrict the only indexed work after the semantic index was published.
    lib.set_ai_permission(
        open_id,
        'local_only',
        reason='Restricted after indexing.',
        origin='institutional_license',
    )
    hits = semantic_library.search(lib, 'lantern valley melody', limit=10)
    assert hits == []
    assert calls == []


def test_review_ai_and_embed_openai_fail_closed_on_missing_bindings_and_post_reserve_flip(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from book_library.budget import Budget

    lib, open_id, _, _, _ = two_book_library(tmp_path)
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'openai', approval_evidence='Synthetic approval')
    monkeypatch.setenv('OPENAI_API_KEY', 'sk-synthetic-test-key')

    # 1. review_ai._suggest fails closed when target.work_id is missing (never falls back to section id).
    with pytest.raises(ExternalAIProhibitedError, match='work identifier'):
        asyncio.run(review_ai._suggest(lib, {'target': {'id': 'section_only', 'scope': 'section'}}))

    # 2. embed_openai rejects explicit empty source_file_ids / source_work_ids before any request.
    with pytest.raises(ExternalAIProhibitedError, match='empty source bindings'):
        semantic.embed_openai(lib.state, ['hello'], scope='monthly', source_file_ids=[])

    # 3. If a source flips to local-only right after reserve() releases writer(state),
    #    embed_openai settles the unused reservation to $0 and never calls OpenAI.
    open_file_id = next(fid for fid, rec in lib._catalog()['files'].items() if rec['work_id'] == open_id)
    api_calls: list[list[str]] = []

    class FakeClient:
        def __init__(self, **_kwargs):
            self.embeddings = SimpleNamespace(create=lambda **kw: api_calls.append(kw['input']))
        def close(self):
            pass

    monkeypatch.setattr('openai.OpenAI', FakeClient)
    real_reserve = Budget.reserve

    def flip_right_after_reserve(self_budget, *args, **kwargs):
        res = real_reserve(self_budget, *args, **kwargs)
        lib.set_ai_permission(open_id, 'local_only', reason='Flipped after reserve.', origin='institutional_license')
        return res

    monkeypatch.setattr(Budget, 'reserve', flip_right_after_reserve)
    with pytest.raises(ExternalAIProhibitedError):
        semantic.embed_openai(lib.state, ['OPEN_PUBLIC_CANARY_1001'], scope='monthly', source_file_ids=[open_file_id])
    assert api_calls == []
    report = Budget(lib.state).report()
    assert report['spent_or_reserved']['monthly'] == 0.0
    assert report['uncertain_reservations'] == 0


def test_post_commit_ui_refresh_failure_still_confirms_saved_permission(tmp_path, monkeypatch):
    from pathlib import Path
    from fastapi.testclient import TestClient
    from book_library.web import create_app

    lib, open_id, _, _, _ = two_book_library(tmp_path)
    open_path = Path(next(f['path'] for f in lib._catalog()['files'].values() if f['work_id'] == open_id))
    job = lib.intake(open_path, review_metadata=False)
    for _ in range(10):
        if not intake.run_next(lib):
            break

    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url=ORIGIN) as client:
        csrf = client.get('/api/ui/bootstrap').json()['csrf']
        headers = {'Origin': ORIGIN, 'X-CSRF-Token': csrf}

        # Book POST: simulate book() refresh failure AFTER set_ai_permission commits.
        real_book = lib.book
        fail_book = {'armed': False}

        def flaky_book(*args, **kwargs):
            if fail_book['armed']:
                raise OSError('synthetic post-commit refresh failure')
            return real_book(*args, **kwargs)

        monkeypatch.setattr(lib, 'book', flaky_book)
        fail_book['armed'] = True
        book_resp = client.post(
            f'/api/ui/books/{open_id}/ai-permission',
            json={'fields': {
                'version': '0',
                'permission': 'local_only',
                'origin': 'institutional_license',
                'reason': 'Saved even if page refresh fails.',
            }},
            headers=headers,
        )
        fail_book['armed'] = False
        assert book_resp.status_code == 200
        b_data = book_resp.json()['data']
        assert b_data['refresh_failed'] is True
        assert b_data['ai_permission']['permission'] == 'local_only'
        assert 'saved as Local only' in b_data['permission_message']
        assert 'could not refresh' in b_data['permission_message']
        assert lib.ai_permission(open_id)['permission'] == 'local_only'

        # Intake POST: simulate intake_status() failure after commit (second call in handler).
        real_intake_status = intake.intake_status
        calls_seen = {'count': 0}

        def flaky_intake_status(*args, **kwargs):
            calls_seen['count'] += 1
            if calls_seen['count'] >= 2:
                raise OSError('synthetic post-commit intake refresh failure')
            return real_intake_status(*args, **kwargs)

        monkeypatch.setattr(intake, 'intake_status', flaky_intake_status)
        intake_resp = client.post(
            f'/api/ui/intake/{job["id"]}/ai-permission',
            json={'fields': {
                'version': '1',
                'permission': 'external_allowed',
                'origin': 'user_choice',
                'reason': 'Confirmed after refresh fault.',
                'confirm_less_restrictive': 'yes',
            }},
            headers=headers,
        )
        assert intake_resp.status_code == 200
        i_data = intake_resp.json()['data']
        assert i_data['refresh_failed'] is True
        assert i_data['ai_permission']['permission'] == 'external_allowed'
        assert i_data['counts']['total'] >= 1
        assert i_data['can_request_review'] is True
        assert 'saved as External AI allowed' in i_data['permission_message']
        assert 'could not refresh' in i_data['permission_message']
        assert lib.ai_permission(open_id)['permission'] == 'external_allowed'


def test_normalize_reason_accepts_crlf_and_rejects_del(tmp_path):
    lib, open_id, _, _, _ = two_book_library(tmp_path)
    assert ai_permissions.normalize_reason('Line 1\r\nLine 2\rLine 3') == 'Line 1\nLine 2\nLine 3'
    updated = lib.set_ai_permission(
        open_id,
        'local_only',
        reason='First line.\r\nSecond line.',
        origin='publisher_terms',
    )
    assert updated['reason'] == 'First line.\nSecond line.'
    with pytest.raises(ValueError, match='control characters'):
        ai_permissions.normalize_reason('Invalid\x7fdelete')


def test_corrupt_catalog_null_maps_and_unhashable_store_fields_fail_closed(tmp_path):
    lib, open_id, _, _, _ = two_book_library(tmp_path)
    cat_path = lib.state / 'catalog.json'
    store_path = lib.state / 'ai-permissions.json'
    saved_cat = cat_path.read_text()
    saved_store = store_path.read_text()
    passage_id = lib.search('OPEN_PUBLIC_CANARY_1001', engine='exact')['direct'][0]['id']

    try:
        # Catalog acquisitions: null fails closed with ValueError / ExternalAIProhibitedError.
        cat_null_acqs = json.loads(saved_cat)
        cat_null_acqs['acquisitions'] = None
        cat_path.write_text(json.dumps(cat_null_acqs))
        with pytest.raises(ValueError, match='acquisitions'):
            ai_permissions.work_permission(lib, open_id)
        with pytest.raises(ExternalAIProhibitedError):
            ai_permissions.require_sources_external_allowed(lib.state, work_ids=[open_id])
        reading = lib.read(passage_id)
        assert reading['work']['ai_processing_permission']['permission'] == 'local_only'

        # Catalog works: null fails closed with ValueError / ExternalAIProhibitedError.
        cat_null_works = json.loads(saved_cat)
        cat_null_works['works'] = None
        cat_path.write_text(json.dumps(cat_null_works))
        with pytest.raises(ValueError, match='works'):
            ai_permissions.permission_summary(lib)
        with pytest.raises(ValueError, match='works'):
            ai_permissions.list_work_permissions(lib)
        with pytest.raises(ExternalAIProhibitedError):
            ai_permissions.require_sources_external_allowed(lib.state, work_ids=[open_id])

        # Unhashable acquisition id in catalog does not raise TypeError.
        cat_bad_aid = json.loads(saved_cat)
        cat_bad_aid['acquisitions'] = {'a1': {'id': ['bad'], 'work_id': open_id}}
        cat_path.write_text(json.dumps(cat_bad_aid))
        resolved = ai_permissions.work_permission(lib, open_id)
        assert resolved['permission'] == 'external_allowed'

        # Restore catalog, then test unhashable origin/reason in permission store.
        cat_path.write_text(saved_cat)
        bad_store = json.loads(saved_store)
        bad_store['works'][open_id] = {'permission': 'external_allowed', 'origin': ['bad'], 'reason': 'ok', 'version': 1}
        store_path.write_text(json.dumps(bad_store))
        with pytest.raises(ValueError, match='origin'):
            ai_permissions.work_permission(lib, open_id)
        with pytest.raises(ExternalAIProhibitedError):
            ai_permissions.require_sources_external_allowed(lib.state, work_ids=[open_id])

        bad_store['works'][open_id] = {'permission': 'external_allowed', 'origin': 'user_choice', 'reason': 42, 'version': 1}
        store_path.write_text(json.dumps(bad_store))
        with pytest.raises(ValueError, match='reason'):
            ai_permissions.work_permission(lib, open_id)
    finally:
        cat_path.write_text(saved_cat)
        store_path.write_text(saved_store)


def test_acquisition_permission_rejects_path_traversal_ids(tmp_path):
    lib, _, _, _, _ = two_book_library(tmp_path)
    (lib.state / 'config.json').write_text(json.dumps({'provider': 'proquest'}))
    for bad_id in ('../config', 'sub/id', '..', '.hidden', 'bad id'):
        with pytest.raises(ValueError, match='acquisition identifier'):
            ai_permissions.acquisition_permission(lib, bad_id)
        with pytest.raises(ValueError, match='acquisition identifier'):
            ai_permissions.set_acquisition_permission(lib, bad_id, 'local_only', reason='Invalid ID.')

    # review_coverage_summary skips unsafe work_ids without traversing outside reviews/.
    (lib.state / 'reviews').mkdir(exist_ok=True)
    summary = ai_permissions.review_coverage_summary(lib, works={'../config': {'title': 'Unsafe'}})
    assert summary['total_books'] == 1
    assert summary['ai_reviewed_books'] == 0


def test_ordinary_state_and_fsync_dir_guards(tmp_path, monkeypatch):
    import errno as errno_mod
    import os as os_mod

    not_a_dir = tmp_path / 'regular-file'
    not_a_dir.write_text('not a state directory')
    with pytest.raises(ValueError, match='must be a directory'):
        ai_permissions._assert_ordinary_state(not_a_dir)

    real_fsync = os_mod.fsync
    fired: list[int] = []

    def fail_with(code: int):
        def _stub(_fd):
            fired.append(code)
            raise OSError(code, f'synthetic errno {code}')
        return _stub

    for fatal_err in (errno_mod.EIO, errno_mod.ENOSPC, errno_mod.EBADF, errno_mod.EROFS):
        fired.clear()
        monkeypatch.setattr(os_mod, 'fsync', fail_with(fatal_err))
        with pytest.raises(OSError) as excinfo:
            ai_permissions._fsync_dir(tmp_path)
        assert excinfo.value.errno == fatal_err
        assert fired == [fatal_err]

    unsupported = [
        errno_mod.EINVAL,
        errno_mod.EOPNOTSUPP,
        errno_mod.ENOTSUP,
    ]
    for ignored_err in unsupported:
        fired.clear()
        monkeypatch.setattr(os_mod, 'fsync', fail_with(ignored_err))
        ai_permissions._fsync_dir(tmp_path)
        assert fired == [ignored_err]
    monkeypatch.setattr(os_mod, 'fsync', real_fsync)


def test_strict_json_constants_and_symlink_dir_enxio_guards(tmp_path, monkeypatch):
    import errno as errno_mod
    import os as os_mod
    from pathlib import Path

    lib, open_id, _, _, _ = two_book_library(tmp_path)
    store_path = lib.state / 'ai-permissions.json'
    history_path = lib.state / 'ai-permissions-history.jsonl'
    saved_store = store_path.read_text()
    saved_history = history_path.read_text()

    try:
        # Non-standard JSON constants (NaN / Infinity) fail closed on store read and are skipped in history.
        for token in ('NaN', 'Infinity', '-Infinity'):
            store_path.write_text(
                f'{{"schema_version": 1, "works": {{"{open_id}": {{"permission": "external_allowed", "extra": {token}}}}}, "acquisitions": {{}}}}'
            )
            with pytest.raises(ValueError, match='invalid JSON'):
                ai_permissions._read_store(lib.state)
            with pytest.raises(ExternalAIProhibitedError):
                ai_permissions.require_sources_external_allowed(lib.state, work_ids=[open_id])

        # History lines containing NaN/Infinity are skipped while valid entries remain intact,
        # and Unicode line/paragraph separators (U+2028/U+2029) inside JSON strings do not fracture rows.
        unicode_sep_reason = 'Line one\u2028Paragraph two\u2029End.'
        valid_entry = json.dumps({
            'target_scope': 'work',
            'target_id': open_id,
            'work_ids': [open_id],
            'acquisition_ids': [],
            'permission': 'local_only',
            'reason': unicode_sep_reason,
            'version': 1,
        }, ensure_ascii=False)
        history_path.write_text(
            f'{{"target_id": "{open_id}", "extra": NaN}}\n'
            f'{{"target_id": "{open_id}", "extra": Infinity}}\n'
            f'{valid_entry}\n'
        )
        entries = ai_permissions.permission_history(lib, open_id)
        assert len(entries) == 1
        assert entries[0]['permission'] == 'local_only'
        assert entries[0]['reason'] == unicode_sep_reason

        # Store and history writers reject non-finite floats before touching disk.
        store_path.write_text(saved_store)
        with pytest.raises(ValueError):
            ai_permissions._write_store(
                lib.state,
                {'schema_version': 1, 'works': {open_id: {'permission': 'local_only', 'bad': float('nan')}}, 'acquisitions': {}},
            )
        assert store_path.read_text() == saved_store

        history_path.write_text(saved_history)
        with pytest.raises(ValueError):
            ai_permissions._record_history(lib.state, {'target_id': open_id, 'bad': float('inf')})
        assert history_path.read_text() == saved_history
    finally:
        store_path.write_text(saved_store)
        history_path.write_text(saved_history)

    # _iter_json_dir rejects symlinked directories and regular files instead of traversing outside state.
    outside_intakes = tmp_path / 'outside-intakes'
    outside_intakes.mkdir()
    (outside_intakes / 'fake.json').write_text(json.dumps({
        'id': 'fake',
        'work_ids': [open_id],
        'targets': [{'scope': 'work', 'work_id': open_id, 'attempts': 1, 'status': 'applied'}],
    }))
    intakes_link = lib.state / 'intakes'
    if intakes_link.exists():
        for child in intakes_link.iterdir():
            child.unlink()
        intakes_link.rmdir()
    intakes_link.symlink_to(outside_intakes)
    try:
        with pytest.raises(ValueError, match='symbolic link'):
            ai_permissions._iter_json_dir(intakes_link, label='Intake directory')
        # review_coverage_summary refuses to traverse symlinked intakes/ without leaking outside files.
        summary = ai_permissions.review_coverage_summary(lib)
        assert summary['ai_reviewed_books'] == 0
    finally:
        intakes_link.unlink()

    regular_intakes = lib.state / 'intakes'
    regular_intakes.write_text('not a directory')
    try:
        with pytest.raises(ValueError, match='must be a directory'):
            ai_permissions._iter_json_dir(regular_intakes, label='Intake directory')
    finally:
        regular_intakes.unlink()

    if hasattr(os_mod, 'geteuid') and os_mod.geteuid() != 0:
        unreadable_intakes = lib.state / 'intakes'
        unreadable_intakes.mkdir()
        unreadable_intakes.chmod(0o000)
        try:
            with pytest.raises(ValueError, match='could not be read'):
                ai_permissions._iter_json_dir(unreadable_intakes, label='Intake directory')
        finally:
            unreadable_intakes.chmod(0o700)
            unreadable_intakes.rmdir()

    # Symlinked acquisitions directory fails closed instead of reading outside state.
    outside_acqs = tmp_path / 'outside-acqs'
    outside_acqs.mkdir()
    (outside_acqs / 'acq_test.json').write_text(json.dumps({'provider': 'proquest'}))
    acqs_link = lib.state / 'acquisitions'
    if acqs_link.exists():
        for child in acqs_link.iterdir():
            child.unlink()
        acqs_link.rmdir()
    acqs_link.symlink_to(outside_acqs)
    try:
        with pytest.raises(ValueError, match='symbolic link'):
            ai_permissions.acquisition_permission(lib, 'acq_test')
    finally:
        acqs_link.unlink()

    # _read_text_nofollow maps ENXIO (non-blocking open of a device/FIFO) to ValueError.
    enxio_fired = False
    real_open = os_mod.open

    def fail_enxio(path, flags, *args, **kwargs):
        nonlocal enxio_fired
        if Path(path) == store_path:
            enxio_fired = True
            raise OSError(errno_mod.ENXIO, 'no such device or address')
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os_mod, 'open', fail_enxio)
    with pytest.raises(ValueError, match='must be a regular file'):
        ai_permissions._read_text_nofollow(store_path, label='AI processing permission store')
    assert enxio_fired is True
    monkeypatch.setattr(os_mod, 'open', real_open)


def test_reintake_external_allowed_reconciles_skipped_local_only_and_corrupt_config(tmp_path):
    root = tmp_path / 'books'
    licensed_file = docx(
        root / 'LicensedReintake' / 'volume.docx',
        [('Heading1', 'Chapter One'), 'Synthetic volume prose for re-intake reconciliation.'],
    )
    lib = Library(root)
    job = lib.intake(
        licensed_file,
        context={'provider': 'university_library', 'source_label': 'University Library'},
        review_metadata=False,
    )
    drain(lib)
    settled = lib.intake_status(job['id'])
    assert settled['ai_processing_permission']['permission'] == 'local_only'
    assert settled['readiness']['semantic'] == 'skipped_local_only'
    assert settled['readiness']['metadata_review'] == 'skipped_local_only'
    assert all(t['status'] == 'skipped_local_only' for t in settled['targets'])

    # Re-intaking the same source with confirmed external-allowed reconciles skipped_local_only -> not_requested.
    reintaked = lib.intake(
        licensed_file,
        context={'provider': 'university_library', 'source_label': 'University Library'},
        ai_permission='external-allowed',
        ai_permission_reason='Replaced with verified personal copy.',
        confirm_less_restrictive=True,
    )
    assert reintaked['ai_processing_permission']['permission'] == 'external_allowed'
    assert reintaked['readiness']['semantic'] == 'not_requested'
    assert reintaked['readiness']['metadata_review'] == 'not_requested'
    assert all(t['status'] == 'not_requested' for t in reintaked['targets'])
    assert reintaked['status'] == 'complete'

    # Corrupt config.json (null or {"semantic": null}) must never crash set_ai_permission reconciliation.
    work_id = reintaked['work_ids'][0]
    cfg_path = lib.state / 'config.json'
    saved_cfg = cfg_path.read_text() if cfg_path.exists() else None
    try:
        for payload in ('null', json.dumps({'semantic': None})):
            cfg_path.write_text(payload)
            current_version = lib.ai_permission(work_id)['version']
            target_perm = 'local_only' if lib.ai_permission(work_id)['permission'] == 'external_allowed' else 'external_allowed'
            updated = lib.set_ai_permission(
                work_id,
                target_perm,
                reason='Reconciling under malformed config.',
                origin='user_choice',
                confirm_less_restrictive=(target_perm == 'external_allowed'),
                expected_version=current_version,
            )
            assert updated['permission'] == target_perm
            status = lib.intake_status(job['id'])
            expected_readiness = 'skipped_local_only' if target_perm == 'local_only' else 'not_requested'
            assert status['readiness']['semantic'] == expected_readiness
    finally:
        if saved_cfg is None:
            cfg_path.unlink(missing_ok=True)
        else:
            cfg_path.write_text(saved_cfg)


def test_sharded_semantic_drops_flipped_local_only_shard_reuses_open_and_blocks_mid_build_publish(tmp_path, monkeypatch):
    from book_library import disk_guard

    lib, open_id, restricted_id, _, _ = two_book_library(tmp_path)
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'openai', approval_evidence='Synthetic approval')
    calls = fake_openai_embeddings(monkeypatch)

    # Start with both books allowed so both receive immutable per-work OpenAI shards.
    lib.set_ai_permission(
        restricted_id,
        'external_allowed',
        reason='Initially unrestricted before license update.',
        origin='user_choice',
        confirm_less_restrictive=True,
    )
    gen1 = semantic_library.build_index(lib)
    assert semantic_library.is_sharded_generation(gen1)
    assert set(gen1['works']) == {open_id, restricted_id}
    assert gen1['excluded_local_only_work_ids'] == []
    open_shard_id = gen1['works'][open_id]['shard_id']

    # Flipping restricted_id to local-only immediately invalidates status, search, disk estimates, and build-needed.
    lib.set_ai_permission(
        restricted_id,
        'local_only',
        reason='Institutional e-resource terms restrict external AI processing.',
        origin='institutional_license',
    )
    st_pending = semantic_library.status(lib)
    assert st_pending['state'] == 'pending_update'
    assert st_pending['pending'] is True
    assert st_pending['coverage_books'] == 1
    assert st_pending['local_only_skipped_books'] == 1

    calls.clear()
    hits = semantic_library.search(lib, 'Licensed e-resource prose', limit=20)
    assert all(hit['work_id'] != restricted_id for hit in hits)
    assert any(hit['work_id'] == open_id for hit in hits)

    est_disk = semantic_library.estimate_update_disk(lib, engine='openai')
    assert est_disk['reusable_works'] == 1
    assert est_disk['rebuild_works'] == 0
    assert est_disk['removed_works'] == 1
    assert est_disk['estimated_written_bytes'] > 0
    assert disk_guard.semantic_build_needed(lib) is True

    est_idx = semantic_library.estimate_index(lib, engine='openai')
    assert est_idx['coverage_books'] == 1
    assert est_idx['eligible_books'] == 1
    assert est_idx['local_only_skipped_books'] == 1

    # Rebuilding drops restricted_id's shard, reuses open_id's shard in place, and makes zero OpenAI calls.
    calls.clear()
    gen2 = semantic_library.build_index(lib)
    assert gen2['changed'] is True
    assert calls == []
    assert semantic_library.is_sharded_generation(gen2)
    assert set(gen2['works']) == {open_id}
    assert gen2['work_order'] == [open_id]
    assert gen2['work_ids'] == [open_id]
    assert gen2['works'][open_id]['shard_id'] == open_shard_id
    assert gen2['reused_works'] == 1
    assert gen2['rebuilt_works'] == 0
    assert gen2['removed_works'] == 1
    assert gen2['excluded_local_only_work_ids'] == [restricted_id]
    assert gen2['coverage_books'] == 1
    assert gen2['local_only_skipped_books'] == 1
    assert 0 < gen2['written_bytes'] <= est_disk['estimated_written_bytes']
    assert gen2['peak_disk_bytes'] >= gen2['written_bytes']

    st_ready = semantic_library.status(lib)
    assert st_ready['state'] == 'ready'
    assert st_ready['pending'] is False
    assert st_ready['format'] == 'sharded_v1'
    assert st_ready['coverage_books'] == 1
    assert st_ready['local_only_skipped_books'] == 1
    assert disk_guard.semantic_build_needed(lib) is False
    assert semantic_library.build_index(lib)['changed'] is False

    # Re-allowing restricted_id with explicit confirmation schedules only restricted_id for rebuild
    # while reusing open_id's shard; a mid-build flip back to local-only before publish refuses publication.
    lib.set_ai_permission(
        restricted_id,
        'external_allowed',
        reason='Replaced with personal DRM-free copy.',
        origin='user_choice',
        confirm_less_restrictive=True,
    )
    assert disk_guard.semantic_build_needed(lib) is True
    est_readd = semantic_library.estimate_update_disk(lib, engine='openai')
    assert est_readd['reusable_works'] == 1
    assert est_readd['rebuild_works'] == 1
    assert est_readd['removed_works'] == 0

    real_build_shard = semantic_library._build_semantic_shard
    flip_fired = False

    def flip_before_publish(root, shard_id, plan, shard_windows, cache, config):
        nonlocal flip_fired
        res = real_build_shard(root, shard_id, plan, shard_windows, cache, config)
        if plan['work_id'] == restricted_id and not flip_fired:
            flip_fired = True
            lib.set_ai_permission(
                restricted_id,
                'local_only',
                reason='Flipped to local-only mid-build before publish.',
                origin='institutional_license',
            )
        return res

    monkeypatch.setattr(semantic_library, '_build_semantic_shard', flip_before_publish)
    with pytest.raises(ExternalAIProhibitedError, match='local-only'):
        semantic_library.build_index(lib)
    assert flip_fired is True
    active_after_abort = semantic_library._current(lib)
    assert active_after_abort['generation'] == gen2['generation']
    assert restricted_id not in active_after_abort['works']


def test_malformed_json_field_types_ancestor_symlinks_and_prelock_work_id_guards(tmp_path):
    lib, open_id, _, _, _ = two_book_library(tmp_path)

    # 1. Non-list / unhashable / substring-colliding fields never raise TypeError or false-match.
    history_path = lib.state / 'ai-permissions-history.jsonl'
    saved_history = history_path.read_text()
    try:
        history_path.write_text(
            json.dumps({'target_id': 'other', 'work_ids': 123, 'acquisition_ids': {'bad': 1}}) + '\n'
            + json.dumps({'target_id': 'other', 'work_ids': open_id + '_suffix', 'acquisition_ids': open_id + '_suffix'}) + '\n'
            + json.dumps({'target_id': ['unhashable'], 'work_ids': [['bad'], open_id]}) + '\n'
        )
        entries = ai_permissions.permission_history(lib, open_id)
        assert len(entries) == 1
        assert entries[0]['work_ids'] == [['bad'], open_id]
    finally:
        history_path.write_text(saved_history)

    intakes_dir = lib.state / 'intakes'
    intakes_dir.mkdir(exist_ok=True)
    reviews_dir = lib.state / 'reviews'
    reviews_dir.mkdir(exist_ok=True)
    malformed_intake = intakes_dir / 'malformed.json'
    malformed_targets = intakes_dir / 'malformed_targets.json'
    malformed_draft = reviews_dir / (open_id + '.json')
    try:
        malformed_intake.write_text(json.dumps({
            'id': 'malformed',
            'work_ids': 123,
            'acquisition_id': ['bad'],
            'targets': None,
        }))
        malformed_targets.write_text(json.dumps({
            'id': 'malformed_targets',
            'work_ids': open_id + '_extra',
            'acquisition_id': 'acq_other',
            'targets': [
                {'scope': 'work', 'work_id': ['bad'], 'attempts': True, 'status': ['applied']},
                {'scope': 'work', 'work_id': open_id, 'attempts': '2', 'status': 'applied'},
            ],
        }))
        malformed_draft.write_text(json.dumps({'suggestion_status': ['complete']}))

        summary = ai_permissions.review_coverage_summary(lib)
        assert summary['ai_reviewed_books'] == 0

        updated = lib.set_ai_permission(
            open_id,
            'local_only',
            reason='Malformed sibling intake files must not break updates.',
            origin='user_choice',
        )
        assert updated['permission'] == 'local_only'

        acq_updated = ai_permissions.set_acquisition_permission(
            lib,
            'acq_safe_1',
            'local_only',
            reason='Non-list existing_work_ids handled safely.',
            acquisition={'id': 'acq_safe_1', 'existing_work_ids': 123},
        )
        assert acq_updated['permission'] == 'local_only'
    finally:
        malformed_intake.unlink(missing_ok=True)
        malformed_targets.unlink(missing_ok=True)
        malformed_draft.unlink(missing_ok=True)

    # 2. Ancestor symlink walk rejects creating state directories inside a symlinked ancestor.
    outside = tmp_path / 'outside-dir'
    outside.mkdir()
    sym = tmp_path / 'sym-dir'
    sym.symlink_to(outside)
    with pytest.raises(ValueError, match='symbolic link'):
        ai_permissions._write_store(
            sym / 'sub' / '.library',
            {'schema_version': 1, 'works': {}, 'acquisitions': {}},
        )
    assert not (outside / 'sub').exists()

    # 3. Invalid/traversal work_id is rejected BEFORE creating .library/writer.lock,
    #    while syntactically valid unknown IDs still raise LookupError.
    fresh_root = tmp_path / 'fresh-lib'
    fresh_root.mkdir()
    fresh_lib = Library(fresh_root)
    for bad_wid in ('../escape', 'sub/id', '..', '.hidden', 'bad id'):
        with pytest.raises(ValueError, match='book identifier'):
            ai_permissions.set_work_permission(fresh_lib, bad_wid, 'local_only', reason='Invalid work ID.')
    assert not (fresh_root / '.library').exists()

    with pytest.raises(LookupError, match='Unknown book'):
        ai_permissions.set_work_permission(lib, 'work_nonexistent', 'local_only', reason='Unknown work ID.')
