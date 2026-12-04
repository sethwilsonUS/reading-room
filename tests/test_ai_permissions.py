"""Per-source AI processing permissions: durability, zero-leak guards, coverage, and confirmation."""
from __future__ import annotations

import json
from pathlib import Path
import sys
from types import SimpleNamespace

from fastapi.testclient import TestClient
import numpy as np
import pytest

from book_library import ai_permissions, cli, disk_guard, intake, public_config, review_ai, review_jobs, semantic, semantic_library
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

        # Missing CSRF with valid Origin is rejected with 403.
        book_view = client.get('/api/ui/books/' + restricted_id).json()['data']
        version = str(book_view['ai_permission']['version'])
        assert client.post(
            '/api/ui/books/' + restricted_id + '/ai-permission',
            json={'fields': {'version': version, 'permission': 'external_allowed', 'origin': 'user_choice', 'reason': 'No CSRF'}},
            headers={'Origin': ORIGIN},
        ).status_code == 403

        # Invalid Origin even with valid CSRF token is rejected with 403.
        assert client.post(
            '/api/ui/books/' + restricted_id + '/ai-permission',
            json={'fields': {'version': version, 'permission': 'external_allowed', 'origin': 'user_choice', 'reason': 'Bad Origin'}},
            headers={'Origin': 'http://evil.example', 'X-CSRF-Token': csrf},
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
    gen_id = work_target.get('generation_id') or work_target['attempt_id']
    journal = read_json(lib.state / 'review-jobs' / (work_target['id'] + '.json'))
    assert isinstance(journal, dict)
    assert journal['requests'][gen_id]['status'] == 'skipped_local_only'
    assert journal['requests'][gen_id].get('finished_at')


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
    paragraphs = []
    for idx in range(1, 31):
        paragraphs.append(('Heading1', f'Section {idx}'))
        paragraphs.append(f'Synthetic passage {idx}.')
    source = docx(root / 'QueryParamBook' / 'book.docx', paragraphs)
    lib = Library(root)
    job = lib.intake(source)
    while intake.run_next(lib):
        pass
    detail_job = lib.intake_status(job['id'])
    work_id = detail_job['work_ids'][0]

    # Seed >25 attention targets and >25 automatic changes so offset=25 and changes_offset=25 stay non-zero.
    job_path = lib.state / 'intakes' / (job['id'] + '.json')
    stored_job = read_json(job_path)
    for target in stored_job['targets']:
        target['status'] = 'needs_evidence'
    atomic_json(job_path, stored_job)
    curation_lines = []
    for idx, target in enumerate(stored_job['targets'][:30]):
        curation_lines.append(json.dumps({
            'id': f'cur_auto_{idx}',
            'target_id': target['id'],
            'field': 'title',
            'value': f'Adjusted Title {idx}',
            'evidence': 'Synthetic evidence.',
            'origin': 'codex',
            'status': 'provisional',
            'created_at': '2026-11-01T00:00:00+00:00',
            'automatic_intake_id': job['id'],
            'automatic_field': 'title',
            'automatic_field_label': 'Displayed title',
            'automatic_before': {'raw_value': target['title']},
            'automatic_after': f'Adjusted Title {idx}',
            'automatic_rule': 'synthetic_rule',
        }))
    (lib.state / 'curation.jsonl').write_text('\n'.join(curation_lines) + '\n', encoding='utf-8')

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

        # Intake POST preserves view, offset, changes_offset, and work on both error and confirmed success.
        intake_view = client.get(
            f'/api/ui/intake/{job["id"]}?view=attention&offset=25&changes_offset=25&work={work_id}'
        ).json()['data']
        assert intake_view['target_page']['offset'] == 25
        assert intake_view['change_page']['offset'] == 25
        i_err = client.post(
            f'/api/ui/intake/{job["id"]}/ai-permission',
            json={'fields': {
                'version': str(intake_view['ai_permission']['version']),
                'permission': 'external_allowed',
                'origin': 'user_choice',
                'reason': 'Unconfirmed',
                'view': 'attention',
                'offset': '25',
                'changes_offset': '25',
                'work': work_id,
            }},
            headers=headers,
        )
        assert i_err.status_code == 400
        i_err_data = i_err.json()['data']
        assert i_err_data['view'] == 'attention'
        assert i_err_data['work'] == work_id
        assert i_err_data['target_page']['offset'] == 25
        assert i_err_data['change_page']['offset'] == 25
        assert i_err_data['error'] == ''
        assert 'explicit confirmation' in i_err_data['permission_error'].lower()

        i_ok = client.post(
            f'/api/ui/intake/{job["id"]}/ai-permission',
            json={'fields': {
                'version': str(i_err_data['ai_permission']['version']),
                'permission': 'external_allowed',
                'origin': 'user_choice',
                'reason': 'Confirmed personal rights.',
                'confirm_less_restrictive': 'yes',
                'view': 'attention',
                'offset': '25',
                'changes_offset': '25',
                'work': work_id,
            }},
            headers=headers,
        )
        assert i_ok.status_code == 200
        i_ok_data = i_ok.json()['data']
        assert i_ok_data['view'] == 'attention'
        assert i_ok_data['work'] == work_id
        assert i_ok_data['target_page']['offset'] == 25
        assert i_ok_data['change_page']['offset'] == 25
        assert i_ok_data['ai_permission']['permission'] == 'external_allowed'
        assert i_ok_data['permission_message']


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


def test_store_read_canonicalizes_hyphenated_local_only_spelling(tmp_path):
    lib, open_id, _, _, _ = two_book_library(tmp_path)
    cat = lib._catalog()
    cat['acquisitions']['acq_open'] = {'id': 'acq_open', 'work_id': open_id, 'provider': 'local', 'record': {}}
    cat['acquisitions']['acq_hyphen'] = {'id': 'acq_hyphen', 'work_id': open_id, 'provider': 'local', 'record': {}}
    atomic_json(lib.state / 'catalog.json', cat)

    store = {
        'schema_version': 1,
        'works': {},
        'acquisitions': {
            'acq_open': {
                'permission': 'external_allowed',
                'reason': 'Open copy.',
                'origin': 'user_choice',
                'version': 1,
            },
            'acq_hyphen': {
                'permission': 'local-only',
                'reason': 'Hyphenated restricted copy.',
                'origin': 'institutional_license',
                'version': 1,
            },
        },
    }
    atomic_json(lib.state / 'ai-permissions.json', store)

    resolved = ai_permissions.work_permission(lib, open_id)
    assert resolved['permission'] == 'local_only'
    assert resolved['is_local_only'] is True
    assert open_id in ai_permissions.local_only_work_ids(lib)
    with pytest.raises(ExternalAIProhibitedError):
        ai_permissions.require_external_ai_allowed(lib, open_id)

    bound = ai_permissions.bind_acquisition_to_work(lib, 'acq_hyphen', open_id)
    assert bound is not None
    assert bound['permission'] == 'local_only'
    assert bound['is_local_only'] is True


def _assert_writer_lock_free(state: Path) -> None:
    """Verify writer.lock can be acquired non-blockingly while a restricting thread waits."""
    import fcntl as _fcntl
    lock_path = Path(state) / 'writer.lock'
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open('a+b') as fh:
        _fcntl.flock(fh.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        try:
            pass
        finally:
            _fcntl.flock(fh.fileno(), _fcntl.LOCK_UN)


def test_external_ai_dispatch_guard_serializes_restriction_without_holding_writer_lock(tmp_path, monkeypatch):
    import threading
    from book_library.storage import writer as state_writer

    lib, open_id, _, _, _ = two_book_library(tmp_path)
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval')
    open_file_id = next(fid for fid, rec in lib._catalog()['files'].items() if rec['work_id'] == open_id)

    # Part A: embed_openai releases writer(lib.state) before network I/O while blocking
    # a concurrent restricting permission commit on the same work until dispatch completes.
    entered_embed = threading.Event()
    release_embed = threading.Event()
    embed_calls: list[list[str]] = []

    class BlockingEmbedClient:
        def __init__(self, **_kwargs):
            self.embeddings = SimpleNamespace(create=self._create)

        def _create(self, **kwargs):
            embed_calls.append(kwargs['input'])
            entered_embed.set()
            assert release_embed.wait(timeout=5.0)
            return SimpleNamespace(
                data=[SimpleNamespace(index=0, embedding=[0.1] * semantic.OPENAI_DIMENSIONS)],
                usage=SimpleNamespace(total_tokens=10),
            )

        def close(self):
            pass

    monkeypatch.setitem(sys.modules, 'openai', SimpleNamespace(OpenAI=BlockingEmbedClient))
    monkeypatch.setattr(semantic, 'api_key', lambda _state: 'synthetic-key-never-sent')

    import fcntl as _fcntl
    real_flock = ai_permissions.fcntl.flock
    restrict_attempting = threading.Event()
    restrict_thread_name = {'target': None}

    def spy_flock(fd, op):
        if (
            isinstance(fd, int)
            and op == _fcntl.LOCK_EX
            and restrict_thread_name['target'] is not None
            and threading.current_thread().name == restrict_thread_name['target']
        ):
            restrict_attempting.set()
        return real_flock(fd, op)

    monkeypatch.setattr(ai_permissions.fcntl, 'flock', spy_flock)

    embed_error: list[BaseException] = []
    def run_embed():
        try:
            semantic.embed_openai(lib.state, ['OPEN_PUBLIC_CANARY_1001'], scope='monthly', source_file_ids=[open_file_id])
        except BaseException as exc:
            embed_error.append(exc)

    writer_done = threading.Event()
    writer_error: list[BaseException] = []
    def restrict_source():
        try:
            lib.set_ai_permission(open_id, 'local_only', reason='Concurrent restriction.', origin='institutional_license')
        except BaseException as exc:
            writer_error.append(exc)
        finally:
            writer_done.set()

    t_embed = threading.Thread(target=run_embed, name='embed-dispatch')
    t_restrict = threading.Thread(target=restrict_source, name='restrict-embed')
    restrict_thread_name['target'] = 'restrict-embed'
    try:
        t_embed.start()
        assert entered_embed.wait(timeout=5.0)

        # writer(lib.state) must remain free during the network call.
        with state_writer(lib.state):
            pass

        t_restrict.start()
        # Synchronize on the restriction thread actually reaching the exclusive lock attempt.
        assert restrict_attempting.wait(timeout=5.0)
        assert not writer_done.wait(timeout=0.15)
        _assert_writer_lock_free(lib.state)
        assert lib.ai_permission(open_id)['is_local_only'] is False
    finally:
        release_embed.set()
        if t_embed.is_alive():
            t_embed.join(timeout=5.0)
        if t_restrict.is_alive():
            t_restrict.join(timeout=5.0)
    assert not t_embed.is_alive()
    assert not t_restrict.is_alive()
    assert not embed_error
    assert not writer_error
    assert len(embed_calls) == 1
    assert lib.ai_permission(open_id)['is_local_only'] is True

    # Any dispatch starting after commit fails closed with zero provider calls and $0 reserved.
    embed_calls.clear()
    with pytest.raises(ExternalAIProhibitedError):
        semantic.embed_openai(lib.state, ['OPEN_PUBLIC_CANARY_1001'], scope='monthly', source_file_ids=[open_file_id])
    assert embed_calls == []

    # Part B: review_ai.suggest uses the same per-work dispatch coordination without holding writer.lock.
    lib.set_ai_permission(
        open_id,
        'external_allowed',
        reason='Re-enabled for review dispatch coordination test.',
        origin='user_choice',
        confirm_less_restrictive=True,
    )
    entered_review = threading.Event()
    release_review = threading.Event()
    review_calls: list[dict] = []

    class BlockingReviewResponses:
        async def create(self, **kwargs):
            review_calls.append(kwargs)
            entered_review.set()
            assert release_review.wait(timeout=5.0)
            return {
                'model': review_ai.MODEL,
                'service_tier': 'default',
                'status': 'completed',
                'usage': {
                    'input_tokens': 100,
                    'output_tokens': 40,
                    'input_tokens_details': {'cached_tokens': 0, 'cache_write_tokens': 0},
                },
                'output': [{
                    'type': 'message',
                    'content': [{
                        'type': 'output_text',
                        'text': json.dumps({'suggestions': [], 'assessments': [], 'unresolved': []}),
                    }],
                }],
            }

    class BlockingReviewClient:
        def __init__(self):
            self.responses = BlockingReviewResponses()

        async def close(self):
            pass

    async def make_blocking_client(_key):
        return BlockingReviewClient()

    monkeypatch.setattr(review_ai, '_make_client', make_blocking_client)
    monkeypatch.setattr(review_ai, 'api_key', lambda _state: 'synthetic-key-never-sent')

    ctx = lib.review_context(open_id)
    review_error: list[BaseException] = []
    def run_review():
        try:
            review_ai.suggest(lib, ctx, allow_external=False)
        except BaseException as exc:
            review_error.append(exc)

    writer2_done = threading.Event()
    writer2_error: list[BaseException] = []
    def restrict_again():
        try:
            lib.set_ai_permission(open_id, 'local_only', reason='Concurrent review restriction.', origin='institutional_license')
        except BaseException as exc:
            writer2_error.append(exc)
        finally:
            writer2_done.set()

    restrict_attempting.clear()
    restrict_thread_name['target'] = 'restrict-review'
    t_review = threading.Thread(target=run_review, name='review-dispatch')
    t_restrict2 = threading.Thread(target=restrict_again, name='restrict-review')
    try:
        t_review.start()
        assert entered_review.wait(timeout=5.0)
        with state_writer(lib.state):
            pass

        t_restrict2.start()
        assert restrict_attempting.wait(timeout=5.0)
        assert not writer2_done.wait(timeout=0.15)
        _assert_writer_lock_free(lib.state)
        assert lib.ai_permission(open_id)['is_local_only'] is False
    finally:
        release_review.set()
        if t_review.is_alive():
            t_review.join(timeout=5.0)
        if t_restrict2.is_alive():
            t_restrict2.join(timeout=5.0)
    assert not t_review.is_alive()
    assert not t_restrict2.is_alive()
    assert not review_error
    assert not writer2_error
    assert len(review_calls) == 1
    assert lib.ai_permission(open_id)['is_local_only'] is True


def test_permission_commit_recovers_staged_audit_event_after_history_append_failure(tmp_path, monkeypatch):
    lib, open_id, _, _, _ = two_book_library(tmp_path)
    real_append = ai_permissions.append_jsonl
    fault_fired: list[bool] = []

    def fail_once(path, entry):
        if Path(path).name == 'ai-permissions-history.jsonl' and not fault_fired:
            fault_fired.append(True)
            raise OSError('synthetic transient history log failure')
        return real_append(path, entry)

    monkeypatch.setattr(ai_permissions, 'append_jsonl', fail_once)
    first = lib.set_ai_permission(
        open_id,
        'local_only',
        reason='First edit whose history append transiently fails.',
        origin='institutional_license',
    )
    assert fault_fired == [True]
    assert first['is_local_only'] is True
    assert first['version'] == 1

    # Staged audit event is immediately persisted in ai-permissions.json and visible via permission_history().
    raw_store = read_json(lib.state / 'ai-permissions.json')
    assert len(raw_store.get('pending_history', [])) == 1
    staged_id = raw_store['pending_history'][0]['event_id']
    hist_before = ai_permissions.permission_history(lib, open_id)
    assert len(hist_before) == 1
    assert hist_before[0]['event_id'] == staged_id
    assert hist_before[0]['previous_permission'] == 'external_allowed'
    assert hist_before[0]['permission'] == 'local_only'

    # Next edit finalizes the staged event once into ai-permissions-history.jsonl before appending the new event.
    monkeypatch.setattr(ai_permissions, 'append_jsonl', real_append)
    second = lib.set_ai_permission(
        open_id,
        'external_allowed',
        reason='Second edit after history log recovers.',
        origin='user_choice',
        confirm_less_restrictive=True,
        expected_version=1,
    )
    assert second['version'] == 2
    raw_after = read_json(lib.state / 'ai-permissions.json')
    assert 'pending_history' not in raw_after
    hist_lines = [
        json.loads(line)
        for line in (lib.state / 'ai-permissions-history.jsonl').read_text(encoding='utf-8').splitlines()
        if line.strip()
    ]
    open_events = [evt for evt in hist_lines if open_id in (evt.get('work_ids') or [])]
    assert len(open_events) == 2
    assert open_events[0]['event_id'] == staged_id
    assert open_events[0]['previous_permission'] == 'external_allowed'
    assert open_events[0]['permission'] == 'local_only'
    assert open_events[1]['previous_permission'] == 'local_only'
    assert open_events[1]['permission'] == 'external_allowed'

    # Simulate crash after append_jsonl succeeded but before pending_history was cleared: must not duplicate.
    raw_after['pending_history'] = [open_events[1]]
    atomic_json(lib.state / 'ai-permissions.json', raw_after)
    assert len(ai_permissions.permission_history(lib, open_id)) == 2
    lib.set_ai_permission(open_id, 'local_only', reason='Third edit deduplicates staged event.', origin='user_choice')
    hist_lines_final = [
        json.loads(line)
        for line in (lib.state / 'ai-permissions-history.jsonl').read_text(encoding='utf-8').splitlines()
        if line.strip()
    ]
    open_events_final = [evt for evt in hist_lines_final if open_id in (evt.get('work_ids') or [])]
    assert len(open_events_final) == 3
    assert len({evt['event_id'] for evt in open_events_final}) == 3


def test_multi_acquisition_loosening_one_copy_keeps_other_copy_restricted_and_reports_effective_state(tmp_path):
    lib, open_id, _, _, _ = two_book_library(tmp_path)
    open_path = Path(next(f['path'] for f in lib._catalog()['files'].values() if f['work_id'] == open_id))
    job_a = lib.intake(open_path, review_metadata=False)
    drain(lib)
    acq_a = job_a['acquisition_id']

    # Attach a second acquisition B to the same work in catalog.json.
    cat = lib._catalog()
    cat['acquisitions']['acq_b'] = {'id': 'acq_b', 'work_id': open_id, 'provider': 'university_library', 'record': {}}
    atomic_json(lib.state / 'catalog.json', cat)

    # Book-level edit marks the work (covering both A and B) local_only.
    lib.set_ai_permission(open_id, 'local_only', reason='Work marked local-only across all copies.', origin='institutional_license')
    assert lib.ai_permission(open_id)['is_local_only'] is True

    # Confirming external_allowed on acquisition A alone must NOT weaken B's local_only restriction.
    ver_before = lib.intake_status(job_a['id'])['ai_processing_permission']['version']
    updated_job = lib.set_intake_ai_permission(
        job_a['id'],
        'external_allowed',
        reason='Copy A is personal.',
        origin='user_choice',
        confirm_less_restrictive=True,
        expected_version=ver_before,
    )
    perm_resp = updated_job['ai_processing_permission']
    assert perm_resp['permission'] == 'local_only'
    assert perm_resp['is_local_only'] is True
    assert perm_resp['saved_acquisition_permission']['permission'] == 'external_allowed'
    assert updated_job['readiness']['metadata_review'] == 'skipped_local_only'
    assert lib.ai_permission(open_id)['is_local_only'] is True
    with pytest.raises(ExternalAIProhibitedError):
        ai_permissions.require_external_ai_allowed(lib, open_id)

    # Confirming the same A-only edit through Intake Detail web POST reports the honest mixed-copy notice.
    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url=ORIGIN) as client:
        csrf = client.get('/api/ui/bootstrap').json()['csrf']
        headers = {'Origin': ORIGIN, 'X-CSRF-Token': csrf}
        current_ver = client.get(f'/api/ui/intake/{job_a["id"]}').json()['data']['ai_permission']['version']
        resp = client.post(
            f'/api/ui/intake/{job_a["id"]}/ai-permission',
            json={'fields': {
                'version': str(current_ver),
                'permission': 'external_allowed',
                'origin': 'user_choice',
                'reason': 'Copy A verified personal.',
                'confirm_less_restrictive': 'yes',
            }},
            headers=headers,
        )
        assert resp.status_code == 200
        body = resp.json()['data']
        assert body['ai_permission']['is_local_only'] is True
        assert 'another linked copy is still restricted' in body['permission_message'].lower()

    # A separately confirmed work-wide edit updates both A and B and makes the work eligible.
    work_ver = lib.ai_permission(open_id)['version']
    work_after = lib.set_ai_permission(
        open_id,
        'external_allowed',
        reason='Verified rights for every copy.',
        origin='user_choice',
        confirm_less_restrictive=True,
        expected_version=work_ver,
    )
    assert work_after['permission'] == 'external_allowed'
    assert work_after['is_local_only'] is False
    assert lib.ai_permission(open_id)['allows_external_ai'] is True
    assert ai_permissions.acquisition_permission(lib, acq_a)['allows_external_ai'] is True
    assert ai_permissions.acquisition_permission(lib, 'acq_b')['allows_external_ai'] is True

    # Legacy .catalog/library.json bootstrap placeholder superseded on the exact same single file
    # is synced when its canonical intake confirms external_allowed.
    legacy_root = tmp_path / 'legacy-superseded'
    legacy_src = docx(legacy_root / 'LegacyBook' / 'book.docx', ['Synthetic legacy single-copy book.'])
    (legacy_root / '.catalog').mkdir(parents=True)
    (legacy_root / '.catalog' / 'library.json').write_text(json.dumps({
        'books': [{
            'title': 'Legacy Book',
            'author': 'Jane Doe',
            'folder': str(legacy_src.parent),
            'files': [{'path': str(legacy_src), 'name': legacy_src.name, 'format': 'docx'}],
        }],
    }))
    legacy_lib = Library(legacy_root)
    legacy_lib.sync(semantic=False)
    legacy_job = legacy_lib.intake(legacy_src.parent, review_metadata=False)
    drain(legacy_lib)
    legacy_wid = legacy_lib.books()[0]['id']
    legacy_lib.set_ai_permission(legacy_wid, 'local_only', reason='Restrict single copy.', origin='institutional_license')
    legacy_ver = legacy_lib.intake_status(legacy_job['id'])['ai_processing_permission']['version']
    legacy_loosened = legacy_lib.set_intake_ai_permission(
        legacy_job['id'],
        'external_allowed',
        reason='Replaced with verified personal copy.',
        origin='user_choice',
        confirm_less_restrictive=True,
        expected_version=legacy_ver,
    )
    assert legacy_loosened['ai_processing_permission']['permission'] == 'external_allowed'
    assert legacy_lib.ai_permission(legacy_wid)['permission'] == 'external_allowed'


def test_confirmed_licensed_override_persists_acquisition_coverage_and_inferred_default_reason(tmp_path):
    lib, open_id, _, _, _ = two_book_library(tmp_path)
    assert 'precautionary' in ai_permissions.LICENSED_LIBRARY_DEFAULT_REASON.lower()
    assert 'not been verified' in ai_permissions.LICENSED_LIBRARY_DEFAULT_REASON.lower()

    # Record an explicit external_allowed permission on the work covering an earlier acquisition.
    lib.set_ai_permission(
        open_id,
        'external_allowed',
        reason='Confirmed personal rights.',
        origin='user_choice',
    )
    new_licensed_acq = {
        'id': 'acq_new_licensed',
        'provider': 'university_library',
        'source_label': 'University Library',
        'existing_work_ids': [open_id],
    }

    # Without confirmation, overriding the new licensed default is refused.
    with pytest.raises(PermissionConfirmationRequiredError):
        ai_permissions.plan_intake_initial_permission(
            lib,
            new_licensed_acq,
            permission='external_allowed',
            origin='user_choice',
            reason='Confirmed personal rights.',
            confirm_less_restrictive=False,
        )

    # With confirmation and identical (permission, origin, reason), the override MUST still persist
    # for the new acquisition with confirmation evidence so bind_acquisition_to_work keeps it allowed.
    plan = ai_permissions.plan_intake_initial_permission(
        lib,
        new_licensed_acq,
        permission='external_allowed',
        origin='user_choice',
        reason='Confirmed personal rights.',
        confirm_less_restrictive=True,
    )
    assert plan['write'] is not None
    assert plan['write']['confirmed_override'] is True

    saved = ai_permissions.set_intake_initial_permission(
        lib,
        new_licensed_acq,
        permission='external_allowed',
        origin='user_choice',
        reason='Confirmed personal rights.',
        confirm_less_restrictive=True,
    )
    assert saved['permission'] == 'external_allowed'
    assert saved['confirmed_less_restrictive'] is True
    assert saved.get('confirmed_at')

    bound = ai_permissions.bind_acquisition_to_work(
        lib,
        'acq_new_licensed',
        open_id,
        acquisition_record=new_licensed_acq,
    )
    assert bound is not None
    assert bound['permission'] == 'external_allowed'
    assert lib.ai_permission(open_id)['allows_external_ai'] is True

    # An un-overridden licensed intake default retains inferred_licensed_default=True after persistence.
    root2 = tmp_path / 'licensed-default-check'
    src2 = docx(root2 / 'LibBook' / 'book.docx', ['Synthetic licensed copy text.'])
    lib2 = Library(root2)
    job2 = lib2.intake(src2, context={'provider': 'university_library'}, review_metadata=False)
    assert job2['ai_processing_permission']['inferred_licensed_default'] is True
    assert 'precautionary' in job2['ai_processing_permission']['reason'].lower()


def test_cli_rejects_ai_permission_flags_on_non_add_intake_and_write_flags_on_status(tmp_path, monkeypatch, capsys):
    lib, open_id, _, _, _ = two_book_library(tmp_path)
    open_path = Path(next(f['path'] for f in lib._catalog()['files'].values() if f['work_id'] == open_id))
    job = lib.intake(open_path, review_metadata=False)
    drain(lib)

    def run_expect_error(*argv):
        monkeypatch.setattr(sys, 'argv', ['library', '--root', str(lib.root), *argv, '--json'])
        rc = cli.main()
        captured = capsys.readouterr()
        assert rc == 1
        return json.loads(captured.err)['error']

    # Non-add intake actions must reject AI permission flags instead of ignoring them.
    for bad_argv in (
        ('intake', 'review', job['id'], '--ai-permission', 'local-only'),
        ('intake', 'status', job['id'], '--ai-permission-reason', 'Ignored'),
        ('intake', 'pause', job['id'], '--ai-permission-origin', 'user_choice'),
        ('intake', 'resume', job['id'], '--confirm-less-restrictive'),
    ):
        err = run_expect_error(*bad_argv)
        assert 'intake add' in err.lower()
    assert lib.ai_permission(open_id)['is_local_only'] is False

    # ai-permission status must reject write-only options instead of silently succeeding.
    for bad_argv in (
        ('ai-permission', 'status', open_id, '--permission', 'local-only', '--reason', 'Keep local'),
        ('ai-permission', 'status', open_id, '--origin', 'institutional_license'),
        ('ai-permission', 'status', open_id, '--version', '0'),
        ('ai-permission', 'status', open_id, '--confirm-less-restrictive'),
    ):
        err = run_expect_error(*bad_argv)
        assert 'set' in err.lower()
    assert lib.ai_permission(open_id)['is_local_only'] is False

    # Plain status remains valid and read-only.
    monkeypatch.setattr(sys, 'argv', ['library', '--root', str(lib.root), 'ai-permission', 'status', open_id, '--json'])
    assert cli.main() == 0
    ok_out = json.loads(capsys.readouterr().out)
    assert ok_out['ai_processing_permission']['permission'] == 'external_allowed'


def test_intake_context_wrapper_repeat_and_pre_publish_permission_durability(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    wrapped_file = docx(root / 'WrappedBook' / 'book.docx', ['Synthetic wrapped context book.'])
    lib = Library(root)

    # 1. Single-book wrapper preserves outer ai_processing_permission and rejects conflicts.
    with pytest.raises(ValueError, match='Conflicting ai_processing_permission'):
        lib.intake(
            wrapped_file,
            context={
                'books': [{'title': 'Wrapped Book', 'ai_processing_permission': 'external_allowed'}],
                'ai_processing_permission': 'local_only',
            },
            review_metadata=False,
        )
    wrapped_job = lib.intake(
        wrapped_file,
        context={
            'books': [{'title': 'Wrapped Book'}],
            'ai_processing_permission': 'local_only',
        },
        review_metadata=False,
    )
    assert wrapped_job['ai_processing_permission']['permission'] == 'local_only'

    # 2. Repeat intake with unchanged context is idempotent; changed ai_processing_permission is rejected.
    plain_file = docx(root / 'RepeatBook' / 'book.docx', ['Synthetic repeat context book.'])
    first_job = lib.intake(
        plain_file,
        context={'provider': 'local', 'metadata': {'title': 'Repeat Book'}},
        review_metadata=False,
    )
    same_job = lib.intake(
        plain_file,
        context={'provider': 'local', 'metadata': {'title': 'Repeat Book'}},
        review_metadata=False,
    )
    assert same_job['id'] == first_job['id']
    with pytest.raises(ValueError, match='different AI processing permission'):
        lib.intake(
            plain_file,
            context={'provider': 'local', 'metadata': {'title': 'Repeat Book'}, 'ai_processing_permission': 'local_only'},
            review_metadata=False,
        )

    # 3. Failing permission persistence aborts BEFORE publishing the acquisition record.
    guarded_file = docx(root / 'PrePublishBook' / 'book.docx', ['Synthetic durability book.'])
    real_write_store = ai_permissions._write_store
    write_fault_fired: list[bool] = []

    def fail_store_write(state, store):
        write_fault_fired.append(True)
        raise OSError('synthetic permission write failure')

    monkeypatch.setattr(ai_permissions, '_write_store', fail_store_write)
    with pytest.raises(OSError, match='synthetic permission write failure'):
        lib.intake(guarded_file, ai_permission='local-only', review_metadata=False)
    assert write_fault_fired == [True]
    # No acquisition record was published for guarded_file.
    monkeypatch.setattr(ai_permissions, '_write_store', real_write_store)
    published_acqs = [
        read_json(p, {}) for p in (lib.state / 'acquisitions').glob('*.json')
        if str(guarded_file.resolve()) in str(read_json(p, {}))
    ]
    assert published_acqs == []

    # 4. Conversely, if registration publish fails AFTER permission write, retry without flags stays local_only.
    import book_library.intake_registration as intake_reg

    real_commit = intake_reg.commit_intake_registration
    commit_fault_fired: list[bool] = []

    def fail_commit(lib_arg, pending):
        commit_fault_fired.append(True)
        raise OSError('synthetic acquisition commit failure')

    monkeypatch.setattr(intake_reg, 'commit_intake_registration', fail_commit)
    with pytest.raises(OSError, match='synthetic acquisition commit failure'):
        lib.intake(guarded_file, ai_permission='local-only', review_metadata=False)
    assert commit_fault_fired == [True]

    monkeypatch.setattr(intake_reg, 'commit_intake_registration', real_commit)
    retry_job = lib.intake(guarded_file, review_metadata=False)
    assert retry_job['ai_processing_permission']['permission'] == 'local_only'


def test_intake_local_only_recovers_saved_generated_review_unblocks_paid_queue_and_handles_pause(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    book_a = docx(root / 'BookA' / 'a.docx', [('Heading1', 'Chapter 1'), 'Synthetic text A.'])
    book_b = docx(root / 'BookB' / 'b.docx', [('Heading1', 'Chapter 1'), 'Synthetic text B.'])
    lib = Library(root)
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval')
    public_config.set_review_default(lib, True, approval_evidence='Synthetic review default')

    # 1. Completed generated result is applied locally even after source is flipped to local_only.
    job_a = lib.intake(book_a.parent)
    assert intake.run_next(lib) is True  # _index
    work_a = lib.intake_status(job_a['id'])['work_ids'][0]
    ctx_a = lib.review_context(work_a)
    job_a_path = lib.state / 'intakes' / (job_a['id'] + '.json')
    stored_a = read_json(job_a_path)
    stored_a['stage'] = 'reviewing'
    stored_a['readiness']['semantic'] = 'skipped_local_only'
    work_target = next(t for t in stored_a['targets'] if t['scope'] == 'work')
    section_target = next(t for t in stored_a['targets'] if t['scope'] == 'section')
    work_target.update(status='generated', attempt_id='intake_attempt_saved_1', generation_id='intake_attempt_saved_1', revision=ctx_a['revision'], attempts=1, coverage={'complete': True})
    section_target.update(status='generated', attempt_id='intake_attempt_paused_2', generation_id='intake_attempt_paused_2', revision=ctx_a['revision'], attempts=1, continuation_pending=True, coverage={'complete': True})
    atomic_json(job_a_path, stored_a)
    review_jobs.begin_generation(lib, work_target['id'], ctx_a['revision'], 'intake_attempt_saved_1')
    saved_complete = {'status': 'complete', 'model': review_ai.MODEL, 'suggestions': [], 'unresolved': [], 'assessments': [], 'failure_reason': None}
    saved_paused = {'status': 'partial', 'model': review_ai.MODEL, 'suggestions': [], 'unresolved': [], 'assessments': [], 'failure_reason': 'paused'}
    atomic_json(intake._result_path(lib, stored_a, work_target), saved_complete)
    atomic_json(intake._result_path(lib, stored_a, section_target), saved_paused)

    lib.set_ai_permission(work_a, 'local_only', reason='Restricted after generation finished.', origin='user_choice')
    provider_calls: list[dict] = []
    monkeypatch.setattr(review_ai, 'suggest', lambda *_a, **_kw: provider_calls.append({}) or pytest.fail('Must not call provider!'))

    # Work target recovers locally without provider call; paused section target is marked skipped_local_only.
    intake._review(lib, job_a['id'], work_target['id'])
    intake._review(lib, job_a['id'], section_target['id'])
    after_a = lib.intake_status(job_a['id'])
    assert provider_calls == []
    assert next(t for t in after_a['targets'] if t['id'] == work_target['id'])['status'] == 'no_change'
    assert next(t for t in after_a['targets'] if t['id'] == section_target['id'])['status'] == 'skipped_local_only'

    # 2. A paused local_only intake with no eligible paid work does not block unrelated external_allowed intake B.
    stored_a = read_json(job_a_path)
    stored_a.update(status='paused', reason_code='budget', reason='Paused on budget before restriction.')
    atomic_json(job_a_path, stored_a)
    job_b = lib.intake(book_b.parent)
    status_all = lib.intake_status()
    assert 'paid_blocked_by' not in status_all
    assert 'paid_blocked_by' not in lib.intake_status(job_b['id'])
    # A's pause record remains untouched.
    assert lib.intake_status(job_a['id'])['status'] == 'paused'
    assert lib.intake_status(job_a['id'])['reason_code'] == 'budget'

    # 3. SemanticPaused caused by local_only revocation marks skipped_local_only without user pause.
    assert intake.run_next(lib) is True  # indexes job_b
    work_b = lib.intake_status(job_b['id'])['work_ids'][0]

    def pause_after_flip(lib_arg, **_kw):
        lib_arg.set_ai_permission(work_b, 'local_only', reason='Flipped during semantic build.', origin='user_choice')
        raise semantic_library.SemanticPaused('Paused because source became local-only.')

    monkeypatch.setattr(semantic_library, 'build_index', pause_after_flip)
    assert intake.run_next(lib) is True  # runs _semantic for job_b
    after_b = lib.intake_status(job_b['id'])
    assert after_b['status'] != 'paused'
    assert after_b['stage'] == 'reviewing'
    assert after_b['readiness']['semantic'] == 'skipped_local_only'
    assert after_b['active_operation'] is None

    # 4. pause_intake succeeds and returns unavailable fail-closed permission when ai-permissions.json is corrupt.
    store_path = lib.state / 'ai-permissions.json'
    saved_store = store_path.read_text()
    try:
        store_path.write_text('{corrupt')
        paused_b = lib.pause_intake(job_b['id'], expected_version=after_b['version'])
        assert paused_b['status'] == 'paused'
        assert paused_b['ai_processing_permission']['unavailable'] is True
        assert paused_b['ai_processing_permission']['is_local_only'] is True
        assert paused_b['ai_processing_permission']['allows_external_ai'] is False
    finally:
        store_path.write_text(saved_store)


def test_loosening_permission_disarms_queued_semantic_and_review_without_replaying_paid_work(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    book_a = docx(root / 'DisarmedBook' / 'a.docx', [('Heading1', 'Chapter 1'), 'Synthetic text for disarmed book.'])
    book_b = docx(root / 'ControlBook' / 'b.docx', [('Heading1', 'Chapter 1'), 'Synthetic text for control book.'])
    lib = Library(root)
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'openai', approval_evidence='Synthetic approval')
    public_config.set_review_default(lib, True, approval_evidence='Synthetic review default')
    embed_calls = fake_openai_embeddings(monkeypatch)
    review_calls = fake_review_client(monkeypatch)

    # Enqueue book A and advance to stage='semantic'.
    job_a = lib.intake(book_a.parent)
    assert intake.run_next(lib) is True
    mid_a = lib.intake_status(job_a['id'])
    assert mid_a['stage'] == 'semantic'
    assert mid_a['authorization']['semantic'] is True

    # Restrict book A to local_only, then confirm loosening back to external_allowed before semantic runs.
    lib.set_intake_ai_permission(
        job_a['id'],
        'local_only',
        reason='Temporarily restricted.',
        origin='user_choice',
        expected_version=mid_a['ai_processing_permission']['version'],
    )
    ver_after_restrict = lib.intake_status(job_a['id'])['ai_processing_permission']['version']
    lib.set_intake_ai_permission(
        job_a['id'],
        'external_allowed',
        reason='Confirmed eligible again.',
        origin='user_choice',
        confirm_less_restrictive=True,
        expected_version=ver_after_restrict,
    )
    drain(lib)
    done_a = lib.intake_status(job_a['id'])
    assert done_a['status'] == 'complete'
    assert done_a['authorization']['semantic'] is True
    assert done_a['readiness']['semantic'] == 'not_requested'
    assert done_a['readiness']['metadata_review'] == 'not_requested'
    assert embed_calls == []
    assert review_calls == []

    # An authorized intake that was never restricted still runs semantic + review normally.
    job_b = lib.intake(book_b.parent)
    drain(lib)
    done_b = lib.intake_status(job_b['id'])
    assert done_b['status'] == 'complete'
    assert done_b['readiness']['semantic'] == 'ready'
    assert done_b['readiness']['metadata_review'] == 'complete'
    assert len(embed_calls) >= 1
    assert len(review_calls) >= 1


def test_exact_sync_and_book_detail_tolerate_malformed_permission_store_while_blocking_external_ai(tmp_path):
    root = tmp_path / 'books'
    src = docx(root / 'ResilientBook' / 'book.docx', [('Heading1', 'Ch 1'), 'EXACT_LOCAL_PASSAGE_8821'])
    lib = Library(root)
    lib.sync(semantic=False)
    work_id = lib.books()[0]['id']

    # Add a canonical intake acquisition so _bootstrap runs bind_acquisition_to_work during sync --exact.
    src2 = docx(root / 'SecondResilient' / 'second.docx', [('Heading1', 'Ch 1'), 'SECOND_LOCAL_PASSAGE_9912'])
    from book_library.intake_registration import register_intake
    register_intake(lib, src2, {'provider': 'local', 'metadata': {'title': 'Second Resilient'}})

    # Corrupt ai-permissions.json with JSON null.
    store_path = lib.state / 'ai-permissions.json'
    store_path.write_text('null', encoding='utf-8')

    # Wholly-local sync --exact completes, preserves the corrupt file, and surfaces a warning.
    sync_res = lib.sync(semantic=False)
    assert sync_res['changed'] is True
    assert store_path.read_text(encoding='utf-8') == 'null'
    assert any(w.get('kind') == 'ai_permission_bind' for w in sync_res.get('warnings', []))
    assert lib.search('SECOND_LOCAL_PASSAGE_9912', engine='exact')['direct']

    # Book Detail stays readable with an explicit fail-closed unavailable permission state.
    book = lib.book(work_id)
    assert book['id'] == work_id
    assert book['sections']
    assert book['ai_processing_permission']['permission'] == 'local_only'
    assert book['ai_processing_permission']['is_local_only'] is True
    assert book['ai_processing_permission']['allows_external_ai'] is False
    assert book['ai_processing_permission']['unavailable'] is True

    # External AI guards remain strictly fail-closed until the store is repaired.
    with pytest.raises(ExternalAIProhibitedError):
        ai_permissions.require_external_ai_allowed(lib, work_id)


def test_pilot_semantic_search_excludes_local_only_works_immediately(tmp_path, monkeypatch):
    lib, open_id, restricted_id, _, _ = two_book_library(tmp_path)
    open_pid = lib.search('OPEN_PUBLIC_CANARY_1001', engine='exact')['direct'][0]['id']
    restricted_pid = lib.search('SECRET_LOCAL_ONLY_CANARY_94721', engine='exact')['direct'][0]['id']

    windows = [
        {'id': 'w_restricted', 'passage_id': restricted_pid, 'work_id': restricted_id, 'text': 'Restricted text'},
        {'id': 'w_open', 'passage_id': open_pid, 'work_id': open_id, 'text': 'Open text'},
    ]
    manifest = {
        'frozen': True,
        'work_ids': [restricted_id, open_id],
        'windows_sha256': 'winhash',
        'queries_sha256': 'qhash',
        'query_count': 24,
        'tokenizer_revision': 'rev',
        'generation': 'g',
    }
    engine_dir = lib.state / 'pilot' / 'openai'
    engine_dir.mkdir(parents=True, exist_ok=True)
    index_file = engine_dir / 'index.usearch'
    index_file.write_bytes(b'synthetic-index')
    atomic_json(engine_dir / 'engine.json', {
        'engine': 'openai',
        'dimensions': 4,
        'window_tokenizer_revision': 'rev',
        'manifest_hash': semantic.canonical_hash(manifest),
        'windows_sha256': 'winhash',
        'index_file': 'index.usearch',
    })

    class FakeIndex:
        def search(self, _vec, _k):
            return [
                SimpleNamespace(key=0, distance=0.05),
                SimpleNamespace(key=1, distance=0.10),
            ]

    read_calls: list[str] = []
    real_read = lib.read
    def spy_read(pid, *args, **kwargs):
        read_calls.append(pid)
        return real_read(pid, *args, **kwargs)

    embed_query_calls: list[list[str]] = []
    monkeypatch.setattr(lib, 'read', spy_read)
    monkeypatch.setattr(semantic, '_validate_manifest', lambda _lib, _w=None: (manifest, windows))
    monkeypatch.setattr(semantic, 'embedding_config', lambda _e: {'engine': 'openai', 'dimensions': 4, 'window_tokenizer_revision': 'rev'})
    monkeypatch.setattr(semantic, '_check_local_limit', lambda _t, _k: None)
    monkeypatch.setattr(semantic, 'embed_openai', lambda _s, texts, **_kw: embed_query_calls.append(texts) or np.ones((1, 4), dtype=np.float32))
    monkeypatch.setitem(sys.modules, 'usearch.index', SimpleNamespace(Index=SimpleNamespace(restore=lambda *_a, **_kw: FakeIndex())))

    hits = semantic.semantic_search(lib, 'synthetic query', 'openai', limit=1)
    assert [h['work_id'] for h in hits] == [open_id]
    assert restricted_pid not in read_calls

    # When every pilot work is local_only, returns [] without even spending a query embedding.
    embed_query_calls.clear()
    lib.set_ai_permission(open_id, 'local_only', reason='Restrict remaining pilot work.', origin='user_choice')
    empty_hits = semantic.semantic_search(lib, 'another query', 'openai', limit=5)
    assert empty_hits == []
    assert embed_query_calls == []


def test_disk_guard_initial_whole_library_filters_local_only_sources(tmp_path):
    from book_library.disk_guard import disk_space_report

    root = tmp_path / 'books'
    large_paras = [('Heading1', f'Section {i}') for i in range(1, 25)] + [f'Synthetic body text paragraph {i} ' * 25 for i in range(1, 25)]
    docx(root / 'AllRestricted' / 'big.docx', large_paras)
    lib = Library(root)
    lib.sync(semantic=False)
    wid = lib.books()[0]['id']

    before_openai = disk_space_report(lib, engine='openai')['estimates']
    lib.set_ai_permission(wid, 'local_only', reason='All sources local-only.', origin='institutional_license')
    after_openai = disk_space_report(lib, engine='openai')['estimates']
    after_local = disk_space_report(lib, engine='local')['estimates']

    # Exact index estimate stays unchanged; external OpenAI semantic estimate drops sharply for all-local-only library.
    assert after_openai['exact_peak_bytes'] == before_openai['exact_peak_bytes']
    assert after_openai['semantic_peak_bytes'] < before_openai['semantic_peak_bytes']
    assert after_local['semantic_peak_bytes'] > after_openai['semantic_peak_bytes']


def test_web_permission_post_stale_work_filter_reconciliation_warning_and_superseded_notice(tmp_path, monkeypatch):
    lib, open_id, _, _, _ = two_book_library(tmp_path)
    open_path = Path(next(f['path'] for f in lib._catalog()['files'].values() if f['work_id'] == open_id))
    job = lib.intake(open_path, review_metadata=False)
    drain(lib)

    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url=ORIGIN) as client:
        csrf = client.get('/api/ui/bootstrap').json()['csrf']
        headers = {'Origin': ORIGIN, 'X-CSRF-Token': csrf}

        # 1. GET with unknown work filter keeps 404, while POST permission error with stale work filter returns 409 (not 404).
        assert client.get(f'/api/ui/intake/{job["id"]}?work=work_stale_missing').status_code == 404
        stale_post = client.post(
            f'/api/ui/intake/{job["id"]}/ai-permission',
            json={'fields': {
                'version': '999',
                'permission': 'local_only',
                'origin': 'user_choice',
                'reason': 'Stale filter check.',
                'work': 'work_stale_missing',
            }},
            headers=headers,
        )
        assert stale_post.status_code == 409
        assert stale_post.json()['data']['permission_error']
        assert stale_post.json()['data']['work'] == ''

        # 2. Linked-job reconciliation failure after commit reports success notice + separate warning (HTTP 200).
        reconcile_fault_fired: list[bool] = []
        real_reconcile = intake.reconcile_intake_jobs_for_work

        def fail_reconcile(*_args, **_kwargs):
            reconcile_fault_fired.append(True)
            raise RuntimeError('synthetic reconciliation failure')

        monkeypatch.setattr(intake, 'reconcile_intake_jobs_for_work', fail_reconcile)
        book_ver = client.get(f'/api/ui/books/{open_id}').json()['data']['ai_permission']['version']
        rec_resp = client.post(
            f'/api/ui/books/{open_id}/ai-permission',
            json={'fields': {
                'version': str(book_ver),
                'permission': 'local_only',
                'origin': 'user_choice',
                'reason': 'Saved despite reconciliation failure.',
            }},
            headers=headers,
        )
        monkeypatch.setattr(intake, 'reconcile_intake_jobs_for_work', real_reconcile)
        assert reconcile_fault_fired == [True]
        assert rec_resp.status_code == 200
        rec_data = rec_resp.json()['data']
        assert rec_data['ai_permission']['is_local_only'] is True
        assert 'saved as local only' in rec_data['permission_message'].lower()
        assert 'linked intake jobs could not all be updated' in rec_data['permission_error'].lower()

        # 3. Concurrent edit superseding a save before refresh updates the notice instead of contradicting current state.
        real_set_ai = lib.set_ai_permission
        superseded_fired: list[bool] = []

        def save_then_supersede(*args, **kwargs):
            saved = real_set_ai(*args, **kwargs)
            if not superseded_fired:
                superseded_fired.append(True)
                real_set_ai(
                    open_id,
                    'local_only',
                    reason='Concurrent newer restriction.',
                    origin='institutional_license',
                    expected_version=saved['version'],
                )
            return saved

        monkeypatch.setattr(lib, 'set_ai_permission', save_then_supersede)
        cur_ver = client.get(f'/api/ui/books/{open_id}').json()['data']['ai_permission']['version']
        sup_resp = client.post(
            f'/api/ui/books/{open_id}/ai-permission',
            json={'fields': {
                'version': str(cur_ver),
                'permission': 'external_allowed',
                'origin': 'user_choice',
                'reason': 'Superseded save.',
                'confirm_less_restrictive': 'yes',
            }},
            headers=headers,
        )
        monkeypatch.setattr(lib, 'set_ai_permission', real_set_ai)
        assert superseded_fired == [True]
        assert sup_resp.status_code == 200
        sup_data = sup_resp.json()['data']
        assert sup_data['ai_permission']['is_local_only'] is True
        assert 'superseded' in sup_data['permission_message'].lower()
        assert 'local only' in sup_data['permission_message'].lower()


def test_status_snapshot_consistency_search_warning_and_intake_listing_single_store_read(tmp_path, monkeypatch):
    lib, open_id, restricted_id, _, _ = two_book_library(tmp_path)
    open_path = Path(next(f['path'] for f in lib._catalog()['files'].values() if f['work_id'] == open_id))
    restricted_path = Path(next(f['path'] for f in lib._catalog()['files'].values() if f['work_id'] == restricted_id))
    lib.intake(open_path, review_metadata=False)
    lib.intake(restricted_path, review_metadata=False)
    drain(lib)

    # 1. status() reads permission state once and passes local_only_ids into review_coverage_summary.
    real_perm_summary = ai_permissions.permission_summary
    flipped_between_summaries: list[bool] = []

    def flip_after_summary(lib_arg, *, catalog=None):
        summary = real_perm_summary(lib_arg, catalog=catalog)
        if not flipped_between_summaries:
            flipped_between_summaries.append(True)
            lib_arg.set_ai_permission(open_id, 'local_only', reason='Concurrent edit during status().', origin='user_choice')
        return summary

    monkeypatch.setattr(ai_permissions, 'permission_summary', flip_after_summary)
    st = lib.status()
    monkeypatch.setattr(ai_permissions, 'permission_summary', real_perm_summary)
    assert flipped_between_summaries == [True]
    assert st['ai_permissions']['local_only_books'] == 1
    assert st['ai_review']['local_only_skipped_books'] == 1
    assert st['ai_permissions']['local_only_books'] == st['ai_review']['local_only_skipped_books']

    # 2. intake_status() listing reads the permission store once across all jobs.
    real_read_store = ai_permissions._read_store
    read_count = 0

    def count_reads(state):
        nonlocal read_count
        read_count += 1
        return real_read_store(state)

    monkeypatch.setattr(intake, '_read_store', count_reads)
    monkeypatch.setattr(ai_permissions, '_read_store', count_reads)
    listing = lib.intake_status()
    assert len(listing['intakes']) == 2
    assert read_count == 1

    # 3. OpenAI search warning accurately notes exact search covers present and unchanged local-only files.
    monkeypatch.setattr(intake, '_read_store', real_read_store)
    monkeypatch.setattr(ai_permissions, '_read_store', real_read_store)
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'openai', approval_evidence='Synthetic approval')
    fake_openai_embeddings(monkeypatch)
    semantic_library.build_index(lib)
    search_res = lib.search('OPEN_PUBLIC_CANARY_1001')
    assert any('present and unchanged' in w.lower() for w in search_res['warnings'])


def test_intake_targets_preserve_completed_targets_when_disarmed_and_tolerate_corrupt_store(tmp_path):
    root = tmp_path / 'books'
    src = docx(
        root / 'TargetEdgeBook' / 'book.docx',
        [('Heading1', 'Chapter 1'), 'Synthetic chapter 1.', ('Heading1', 'Chapter 2'), 'Synthetic chapter 2.'],
    )
    lib = Library(root)
    accept_budget(lib)
    public_config.set_review_default(lib, True, approval_evidence='Synthetic review default')
    job = lib.intake(src.parent)
    assert intake.run_next(lib) is True  # _index

    # 1. Preserved 'applied' and 'generated' targets stay intact when review_disarmed_by_permission_change
    #    is set during a timestamp-only preserve_targets_on_index re-index; only queued/skipped become not_requested.
    job_path = lib.state / 'intakes' / (job['id'] + '.json')
    stored = read_json(job_path)
    stored['targets'][0]['status'] = 'applied'
    stored['targets'][1]['status'] = 'generated'
    stored['targets'][2]['status'] = 'skipped_local_only'
    stored['targets'][2]['reason'] = 'Old skip reason.'
    stored['preserve_targets_on_index'] = True
    stored['review_disarmed_by_permission_change'] = True
    stored['readiness']['metadata_review'] = 'not_requested'
    atomic_json(job_path, stored)

    intake._targets(lib, stored)
    statuses = [t['status'] for t in stored['targets']]
    assert len(statuses) >= 3
    assert statuses[:3] == ['applied', 'generated', 'not_requested']
    assert all(s == 'not_requested' for s in statuses[3:])
    assert 'reason' not in stored['targets'][2]

    # 2. Corrupt ai-permissions.json during intake _index still finishes exact text indexing
    #    (readiness.text == 'ready') while marking review/semantic fail-closed as skipped_local_only.
    root2 = tmp_path / 'corrupt-index-books'
    src2 = docx(root2 / 'CorruptStoreIntake' / 'book.docx', [('Heading1', 'Ch 1'), 'LOCAL_INDEX_OK_5541'])
    lib2 = Library(root2)
    job2 = lib2.intake(src2.parent, review_metadata=False)
    store_path2 = lib2.state / 'ai-permissions.json'
    store_path2.write_text('{invalid json', encoding='utf-8')

    assert intake.run_next(lib2) is True  # _index must succeed locally without pausing on 'indexing'
    persisted2 = read_json(lib2.state / 'intakes' / (job2['id'] + '.json'))
    assert persisted2['status'] != 'paused'
    assert persisted2['reason_code'] is None
    assert persisted2['readiness']['text'] == 'ready'
    assert persisted2['readiness']['metadata_review'] == 'skipped_local_only'
    assert persisted2['targets']
    assert all(t['status'] == 'skipped_local_only' for t in persisted2['targets'])
    assert lib2.search('LOCAL_INDEX_OK_5541', engine='exact')['direct']


def test_work_and_intake_revision_advances_when_sibling_copy_stays_restricted(tmp_path):
    lib, open_id, _, _, _ = two_book_library(tmp_path)
    cat_path = lib.state / 'catalog.json'
    cat = read_json(cat_path)
    cat['acquisitions']['acq_copy_a'] = {
        'id': 'acq_copy_a',
        'work_id': open_id,
        'provider': 'publisher',
        'provider_id': 'copy-a',
        'record': {'title': 'Open Public Domain Volume'},
    }
    cat['acquisitions']['acq_copy_b'] = {
        'id': 'acq_copy_b',
        'work_id': open_id,
        'provider': 'university_library',
        'provider_id': 'copy-b',
        'record': {'title': 'Open Public Domain Volume'},
    }
    atomic_json(cat_path, cat)

    # Seed both copies and work as local_only at version 4.
    base_rec = {
        'permission': 'local_only',
        'reason': 'Copy B stays institutional local-only.',
        'origin': 'institutional_license',
        'version': 4,
        'confirmed_less_restrictive': False,
        'created_at': '2026-01-01T00:00:00+00:00',
        'updated_at': '2026-01-01T00:00:00+00:00',
    }
    atomic_json(
        lib.state / 'ai-permissions.json',
        {
            'schema_version': 1,
            'works': {open_id: {**base_rec, 'work_id': open_id, 'covered_acquisition_ids': ['acq_copy_a', 'acq_copy_b']}},
            'acquisitions': {
                'acq_copy_a': {**base_rec, 'acquisition_id': 'acq_copy_a', 'reason': 'Copy A initial restriction.'},
                'acq_copy_b': {**base_rec, 'acquisition_id': 'acq_copy_b'},
            },
        },
    )

    assert lib.ai_permission(open_id)['version'] == 4
    assert ai_permissions.acquisition_permission(lib, 'acq_copy_a', work_ids=[open_id])['version'] == 4

    # An A-only edit writes version 5 for copy A and the work while copy B stays restricted at version 4.
    updated_a = ai_permissions.set_acquisition_permission(
        lib,
        'acq_copy_a',
        'external_allowed',
        reason='Verified copy A personal terms.',
        origin='user_choice',
        confirm_less_restrictive=True,
        expected_version=4,
        work_ids=[open_id],
    )
    assert updated_a['permission'] == 'local_only'
    assert updated_a['reason'] == 'Copy B stays institutional local-only.'
    assert updated_a['version'] == 5
    assert updated_a['saved_acquisition_permission']['permission'] == 'external_allowed'
    assert updated_a['saved_acquisition_permission']['version'] == 5

    # Book and intake resolvers both expose version 5 while preserving B's effective restriction.
    work_after = lib.ai_permission(open_id)
    assert work_after['permission'] == 'local_only'
    assert work_after['reason'] == 'Copy B stays institutional local-only.'
    assert work_after['version'] == 5

    # Stale Book editor opened at version 4 must receive PermissionConflictError instead of overwriting.
    with pytest.raises(PermissionConflictError):
        lib.set_ai_permission(
            open_id,
            'local_only',
            reason='Stale book edit.',
            origin='user_choice',
            expected_version=4,
        )

    # Stale Intake A and Intake B editors opened at version 4 must also receive PermissionConflictError.
    with pytest.raises(PermissionConflictError):
        ai_permissions.set_acquisition_permission(
            lib,
            'acq_copy_a',
            'local_only',
            reason='Stale intake A edit.',
            origin='user_choice',
            expected_version=4,
            work_ids=[open_id],
        )
    with pytest.raises(PermissionConflictError):
        ai_permissions.set_acquisition_permission(
            lib,
            'acq_copy_b',
            'local_only',
            reason='Stale intake B edit.',
            origin='user_choice',
            expected_version=4,
            work_ids=[open_id],
        )


def test_history_log_mode_recovery_fsync_and_concurrent_read_order(tmp_path, monkeypatch):
    import os
    import stat as _stat

    lib, open_id, _, _, _ = two_book_library(tmp_path)
    prev_umask = os.umask(0o022)
    try:
        lib.set_ai_permission(
            open_id,
            'local_only',
            reason='Private audit reason must be owner-only.',
            origin='user_choice',
        )
    finally:
        os.umask(prev_umask)

    history_path = lib.state / 'ai-permissions-history.jsonl'
    mode = _stat.S_IMODE(history_path.stat().st_mode)
    assert mode == 0o600

    # Existing file permissions are preserved on later appends.
    os.chmod(history_path, 0o640)
    lib.set_ai_permission(
        open_id,
        'external_allowed',
        reason='Second audit entry.',
        origin='user_choice',
        confirm_less_restrictive=True,
        expected_version=1,
    )
    assert _stat.S_IMODE(history_path.stat().st_mode) == 0o640

    # Recovery of an event already present in the log by event_id must fsync file & dir BEFORE clearing pending_history.
    existing_events = ai_permissions._read_history_events(lib.state)
    last_event = existing_events[-1]
    store = read_json(lib.state / 'ai-permissions.json')
    store['pending_history'] = [last_event]
    atomic_json(lib.state / 'ai-permissions.json', store)

    fsync_calls: list[str] = []
    real_fsync_file = ai_permissions.fsync_file
    real_fsync_dir = ai_permissions.fsync_dir

    def fail_fsync_file(path):
        fsync_calls.append('fail_file')
        raise OSError('synthetic fsync failure on recovered audit row')

    monkeypatch.setattr(ai_permissions, 'fsync_file', fail_fsync_file)
    with pytest.raises(OSError):
        ai_permissions._flush_pending_history(lib.state, ai_permissions._read_store(lib.state), persist_clear=True)
    # Staged copy must still be retained on disk when fsync fails.
    still_staged = read_json(lib.state / 'ai-permissions.json')
    assert len(still_staged.get('pending_history', [])) == 1
    assert fsync_calls == ['fail_file']

    def track_fsync_file(path):
        fsync_calls.append('ok_file')
        return real_fsync_file(path)

    def fail_fsync_dir(path):
        fsync_calls.append('fail_dir')
        raise OSError('synthetic dir fsync failure on recovered audit row')

    def track_fsync_dir(path):
        fsync_calls.append('ok_dir')
        return real_fsync_dir(path)

    # Directory fsync failure after file fsync succeeds must still retain the exact pending event on disk.
    monkeypatch.setattr(ai_permissions, 'fsync_file', track_fsync_file)
    monkeypatch.setattr(ai_permissions, 'fsync_dir', fail_fsync_dir)
    with pytest.raises(OSError):
        ai_permissions._flush_pending_history(lib.state, ai_permissions._read_store(lib.state), persist_clear=True)
    still_staged_after_dir_fail = read_json(lib.state / 'ai-permissions.json')
    assert [e.get('event_id') for e in still_staged_after_dir_fail.get('pending_history', [])] == [last_event['event_id']]
    assert fsync_calls == ['fail_file', 'ok_file', 'fail_dir']

    monkeypatch.setattr(ai_permissions, 'fsync_dir', track_fsync_dir)
    assert ai_permissions._flush_pending_history(lib.state, ai_permissions._read_store(lib.state), persist_clear=True) is True
    assert fsync_calls == ['fail_file', 'ok_file', 'fail_dir', 'ok_file', 'ok_dir']
    cleared_store = read_json(lib.state / 'ai-permissions.json')
    assert 'pending_history' not in cleared_store
    # Zero duplicate lines written to the history log.
    assert len(ai_permissions._read_history_events(lib.state)) == len(existing_events)

    # permission_history reads store BEFORE log so a flush between the two reads cannot omit an event.
    read_order: list[str] = []
    real_read_store = ai_permissions._read_store
    real_read_events = ai_permissions._read_history_events

    staged_event = {
        'event_id': 'perm_evt_concurrent_flush',
        'target_scope': 'work',
        'target_id': open_id,
        'work_ids': [open_id],
        'acquisition_ids': [],
        'previous_permission': 'external_allowed',
        'permission': 'local_only',
        'reason': 'Flushed during concurrent read.',
        'origin': 'user_choice',
        'confirmed_less_restrictive': False,
        'version': 3,
        'actor': 'user',
        'created_at': '2026-01-02T00:00:00+00:00',
    }
    st = real_read_store(lib.state)
    st['pending_history'] = [staged_event]
    atomic_json(lib.state / 'ai-permissions.json', st)

    in_flush = {'active': False}

    def spy_read_store(state):
        read_order.append('store')
        result = real_read_store(state)
        # Simulate a concurrent flush appending to log and clearing pending_history right after store read.
        in_flush['active'] = True
        try:
            ai_permissions._flush_pending_history(state, real_read_store(state), persist_clear=True)
        finally:
            in_flush['active'] = False
        return result

    def spy_read_events(state):
        if not in_flush['active']:
            read_order.append('log')
        return real_read_events(state)

    monkeypatch.setattr(ai_permissions, '_read_store', spy_read_store)
    monkeypatch.setattr(ai_permissions, '_read_history_events', spy_read_events)
    hist = ai_permissions.permission_history(lib, open_id)
    assert read_order == ['store', 'log']
    matching = [e for e in hist if e.get('event_id') == 'perm_evt_concurrent_flush']
    assert len(matching) == 1


def test_repeat_intake_cannot_restore_external_ai_via_stale_context_confirmation(tmp_path):
    root = tmp_path / 'books'
    src = docx(root / 'StaleConfirm' / 'book.docx', [('Heading1', 'Chapter 1'), 'Synthetic passage.'])
    lib = Library(root)
    accept_budget(lib)
    initial_ctx = {
        'provider': 'university_library',
        'source_label': 'University Library e-resource',
        'ai_processing_permission': {
            'permission': 'external_allowed',
            'origin': 'user_choice',
            'reason': 'Initial verified open-access edition.',
            'confirm_less_restrictive': True,
        },
    }
    job = lib.intake(src.parent, context=initial_ctx, review_metadata=False)
    drain(lib)
    work_id = lib.intake_status(job['id'])['work_ids'][0]
    assert lib.ai_permission(work_id)['allows_external_ai'] is True

    # User later restricts the source to local_only.
    lib.set_ai_permission(
        work_id,
        'local_only',
        reason='Later decided to keep this book local-only.',
        origin='institutional_license',
    )
    assert lib.ai_permission(work_id)['is_local_only'] is True

    # Repeat intake without permission flags (and even with the old context) MUST preserve local_only.
    rep1 = lib.intake(src.parent, review_metadata=False)
    assert rep1['ai_processing_permission']['is_local_only'] is True
    assert lib.ai_permission(work_id)['is_local_only'] is True

    rep2 = lib.intake(src.parent, context=initial_ctx, review_metadata=False)
    assert rep2['ai_processing_permission']['is_local_only'] is True
    assert lib.ai_permission(work_id)['is_local_only'] is True

    # Repeat intake requesting external metadata review MUST be refused while restricted.
    with pytest.raises(ExternalAIProhibitedError):
        lib.intake(src.parent, review_metadata=True)

    # Repeat intake explicitly requesting external_allowed without NEW confirmation MUST be refused.
    with pytest.raises(PermissionConfirmationRequiredError):
        lib.intake(
            src.parent,
            ai_permission='external_allowed',
            ai_permission_reason='Trying without fresh confirmation.',
            confirm_less_restrictive=False,
        )
    assert lib.ai_permission(work_id)['is_local_only'] is True

    # Only a fresh explicit confirmation restores external_allowed.
    rep3 = lib.intake(
        src.parent,
        ai_permission='external_allowed',
        ai_permission_reason='Re-verified with fresh explicit confirmation.',
        confirm_less_restrictive=True,
    )
    assert rep3['ai_processing_permission']['allows_external_ai'] is True
    assert lib.ai_permission(work_id)['allows_external_ai'] is True


def test_repeat_intake_and_exact_sync_bind_respect_work_dispatch_lock(tmp_path, monkeypatch):
    import fcntl as _fcntl
    import sys
    import threading
    from types import SimpleNamespace

    # Part A: Repeat intake restricting a work linked via catalog (with empty stored existing_work_ids)
    # must acquire permission_write_guard before writer(lib.state) and wait behind active dispatch.
    lib, open_id, _, _, _ = two_book_library(tmp_path / 'part_a')
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval')
    open_file_id, open_file_path = next(
        (fid, Path(rec['path'])) for fid, rec in lib._catalog()['files'].items() if rec['work_id'] == open_id
    )
    # Create canonical intake acquisition with empty existing_work_ids linked only through catalog.
    job = lib.intake(open_file_path, review_metadata=False)
    drain(lib)
    acq_path = lib.state / 'acquisitions' / (job['acquisition_id'] + '.json')
    acq_data = read_json(acq_path)
    acq_data['existing_work_ids'] = []
    atomic_json(acq_path, acq_data)

    entered = threading.Event()
    release = threading.Event()
    restrict_attempting = threading.Event()
    target_thread = {'name': None}
    real_flock = ai_permissions.fcntl.flock

    def spy_flock(fd, op):
        if isinstance(fd, int) and op == _fcntl.LOCK_EX and threading.current_thread().name == target_thread['name']:
            restrict_attempting.set()
        return real_flock(fd, op)

    monkeypatch.setattr(ai_permissions.fcntl, 'flock', spy_flock)

    class BlockingEmbedClient:
        def __init__(self, **_kwargs):
            self.embeddings = SimpleNamespace(create=self._create)

        def _create(self, **_kwargs):
            entered.set()
            assert release.wait(timeout=5.0)
            return SimpleNamespace(
                data=[SimpleNamespace(index=0, embedding=[0.1] * semantic.OPENAI_DIMENSIONS)],
                usage=SimpleNamespace(total_tokens=10),
            )

        def close(self):
            pass

    monkeypatch.setitem(sys.modules, 'openai', SimpleNamespace(OpenAI=BlockingEmbedClient))
    monkeypatch.setattr(semantic, 'api_key', lambda _state: 'synthetic-key-never-sent')

    embed_err: list[BaseException] = []
    restrict_err: list[BaseException] = []
    restrict_done = threading.Event()

    def run_embed():
        try:
            semantic.embed_openai(lib.state, ['OPEN_PUBLIC_CANARY_1001'], scope='monthly', source_file_ids=[open_file_id])
        except BaseException as exc:
            embed_err.append(exc)

    def run_repeat_restrict():
        try:
            lib.intake(open_file_path, ai_permission='local_only', ai_permission_reason='Repeat restriction.')
        except BaseException as exc:
            restrict_err.append(exc)
        finally:
            restrict_done.set()

    target_thread['name'] = 'repeat-intake-restrict'
    t1 = threading.Thread(target=run_embed, name='embed-a')
    t2 = threading.Thread(target=run_repeat_restrict, name='repeat-intake-restrict')
    try:
        t1.start()
        assert entered.wait(timeout=5.0)
        t2.start()
        assert restrict_attempting.wait(timeout=5.0)
        assert not restrict_done.wait(timeout=0.15)
        _assert_writer_lock_free(lib.state)
        assert lib.ai_permission(open_id)['is_local_only'] is False
    finally:
        release.set()
        if t1.is_alive():
            t1.join(timeout=5.0)
        if t2.is_alive():
            t2.join(timeout=5.0)
    assert not t1.is_alive() and not t2.is_alive()
    assert not embed_err and not restrict_err
    assert lib.ai_permission(open_id)['is_local_only'] is True

    # Part B: Exact sync discovering a new licensed acquisition for an existing external_allowed work
    # must acquire permission_write_guard before writer(state) and wait behind active dispatch.
    lib2, open_id2, _, _, _ = two_book_library(tmp_path / 'part_b')
    accept_budget(lib2)
    semantic_library.configure_engine(lib2, 'openai', approval_evidence='Synthetic OpenAI approval')
    open_file_id2, open_file_path2 = next(
        (fid, Path(rec['path'])) for fid, rec in lib2._catalog()['files'].items() if rec['work_id'] == open_id2
    )
    # Seed a new licensed canonical acquisition record on disk for open_id2's file.
    (lib2.state / 'acquisitions').mkdir(parents=True, exist_ok=True)
    atomic_json(
        lib2.state / 'acquisitions' / 'acq_discovered_licensed.json',
        {
            'schema_version': 1,
            'id': 'acq_discovered_licensed',
            'folder': str(open_file_path2.parent),
            'provider': 'university_library',
            'provider_id': 'sync-discovered-1',
            'source_label': 'University Library e-resource',
            'metadata': {'title': 'Open Public Domain Volume'},
            'files': [{'path': str(open_file_path2), 'sequence': 0}],
            'provenance': {'institutional_license': True},
            'inspection_evidence': [],
            'discrepancies': [],
        },
    )

    entered.clear()
    release.clear()
    restrict_attempting.clear()
    sync_done = threading.Event()
    embed2_err: list[BaseException] = []
    sync_err: list[BaseException] = []

    def run_embed2():
        try:
            semantic.embed_openai(lib2.state, ['OPEN_PUBLIC_CANARY_1001'], scope='monthly', source_file_ids=[open_file_id2])
        except BaseException as exc:
            embed2_err.append(exc)

    def run_sync():
        try:
            lib2.sync(semantic=False)
        except BaseException as exc:
            sync_err.append(exc)
        finally:
            sync_done.set()

    target_thread['name'] = 'exact-sync-bind'
    t3 = threading.Thread(target=run_embed2, name='embed-b')
    t4 = threading.Thread(target=run_sync, name='exact-sync-bind')
    try:
        t3.start()
        assert entered.wait(timeout=5.0)
        t4.start()
        assert restrict_attempting.wait(timeout=5.0)
        assert not sync_done.wait(timeout=0.15)
        _assert_writer_lock_free(lib2.state)
        assert lib2.ai_permission(open_id2)['is_local_only'] is False
    finally:
        release.set()
        if t3.is_alive():
            t3.join(timeout=5.0)
        if t4.is_alive():
            t4.join(timeout=5.0)
    assert not t3.is_alive() and not t4.is_alive()
    assert not embed2_err and not sync_err
    assert lib2.ai_permission(open_id2)['is_local_only'] is True


def test_wrapper_provenance_validation_and_intake_ui_eligibility(tmp_path):
    from fastapi.testclient import TestClient
    from book_library import intake_registration
    from book_library.web import create_app

    # 1. Invalid provenance in single-book wrapper raises ValueError (not TypeError).
    with pytest.raises(ValueError, match='provenance must be an object'):
        intake_registration._context({'provenance': None, 'books': [{'title': 'Wrapped'}]})
    with pytest.raises(ValueError, match='provenance must be an object'):
        intake_registration._context({'books': [{'title': 'Wrapped', 'provenance': ['bad']}]})
    valid_wrapped = intake_registration._context({'books': [{'title': 'Wrapped'}]})
    assert valid_wrapped['provenance'] == {}

    # 2. Local semantic retry stays available for local-only intakes under local engine, hidden under openai.
    root = tmp_path / 'books'
    src = docx(root / 'LocalRetry' / 'book.docx', [('Heading1', 'Chapter 1'), 'Synthetic text.'])
    lib = Library(root)
    accept_budget(lib)
    job = lib.intake(
        src.parent,
        context={'provider': 'university_library', 'source_label': 'University Library'},
        review_metadata=False,
    )
    drain(lib)
    job_path = lib.state / 'intakes' / (job['id'] + '.json')
    stored = read_json(job_path)
    stored['status'] = 'complete'
    stored['readiness']['semantic'] = 'pending'
    atomic_json(job_path, stored)

    cfg_path = lib.state / 'config.json'
    cfg = read_json(cfg_path, {})
    cfg['semantic'] = {'enabled': True, 'full_build_approved': True, 'engine': 'local'}
    atomic_json(cfg_path, cfg)

    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url=ORIGIN) as client:
        local_view = client.get('/api/ui/intake/' + job['id']).json()['data']
        assert local_view['ai_permission']['is_local_only'] is True
        assert local_view['retry_semantic'] is True
        assert local_view['can_resume'] is True

        cfg['semantic']['engine'] = 'openai'
        atomic_json(cfg_path, cfg)
        openai_view = client.get('/api/ui/intake/' + job['id']).json()['data']
        assert openai_view['retry_semantic'] is False
        assert openai_view['can_resume'] is False

    # 3. Authorized intake with skipped_local_only readiness and all terminal targets hides Request Review
    #    and a direct POST /review does not report review_requested success.
    work_id = lib.intake_status(job['id'])['work_ids'][0]
    lib.set_ai_permission(
        work_id,
        'external_allowed',
        reason='Verified rights.',
        origin='user_choice',
        confirm_less_restrictive=True,
    )
    stored = read_json(job_path)
    stored['authorization']['review'] = 'every_indexed_heading'
    stored['readiness']['metadata_review'] = 'skipped_local_only'
    for target in stored['targets']:
        target['status'] = 'no_change'
    atomic_json(job_path, stored)

    with TestClient(app, base_url=ORIGIN) as client:
        detail = client.get('/api/ui/intake/' + job['id']).json()['data']
        assert detail['can_request_review'] is False
        csrf = client.get('/api/ui/bootstrap').json()['csrf']
        resp = client.post(
            f"/api/ui/intake/{job['id']}/review",
            json={'fields': {'version': str(detail['job']['version'])}},
            headers={'Origin': ORIGIN, 'X-CSRF-Token': csrf},
        )
        assert resp.status_code == 200
        redirect_url = resp.json()['redirect']
        assert 'notice=review_requested' not in redirect_url
        assert 'notice=review_unchanged' in redirect_url


def test_disabled_semantic_pause_does_not_block_other_review_and_unreadable_store_keeps_intakes_visible(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from book_library.web import create_app

    root = tmp_path / 'books'
    doc_a = docx(root / 'BookA' / 'a.docx', [('Heading1', 'A1'), 'Synthetic text A.'])
    doc_b = docx(root / 'BookB' / 'b.docx', [('Heading1', 'B1'), 'Synthetic text B.'])
    lib = Library(root)
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval')
    job_a = lib.intake(doc_a.parent, review_metadata=False)
    job_b = lib.intake(doc_b.parent, review_metadata=True)
    # Pause job_a on provider during semantic while semantic is later disabled.
    path_a = lib.state / 'intakes' / (job_a['id'] + '.json')
    stored_a = read_json(path_a)
    stored_a.update(status='paused', stage='semantic', reason_code='provider', reason='Provider error during semantic.')
    stored_a['readiness']['semantic'] = 'pending'
    stored_a['readiness']['metadata_review'] = 'not_requested'
    atomic_json(path_a, stored_a)

    # Disable semantic processing: paused semantic-only job_a must not block job_b's authorized review.
    cfg_path = lib.state / 'config.json'
    cfg = read_json(cfg_path, {})
    cfg['semantic']['enabled'] = False
    atomic_json(cfg_path, cfg)

    assert 'paid_blocked_by' not in lib.intake_status(job_b['id'])
    assert 'paid_blocked_by' not in lib.intake_status()
    # Pause record on job_a remains intact.
    assert lib.intake_status(job_a['id'])['status'] == 'paused'
    assert lib.intake_status(job_a['id'])['reason_code'] == 'provider'

    # Unreadable ai-permissions.json (JSON null) keeps existing intakes visible with unavailable permission
    # and no paid blocker, while genuinely missing intakes still return 404.
    (lib.state / 'ai-permissions.json').write_text('null', encoding='utf-8')
    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url=ORIGIN) as client:
        list_resp = client.get('/api/ui/intake')
        assert list_resp.status_code == 200
        items = list_resp.json()['data']['listing']['items']
        assert len(items) == 2
        assert all(item['ai_processing_permission']['unavailable'] is True for item in items)
        assert all('paid_blocked_by' not in item for item in items)

        detail_resp = client.get('/api/ui/intake/' + job_b['id'])
        assert detail_resp.status_code == 200
        detail_data = detail_resp.json()['data']
        assert detail_data['ai_permission']['unavailable'] is True
        assert 'paid_blocked_by' not in detail_data['job']

        missing_resp = client.get('/api/ui/intake/intake_genuinely_missing')
        assert missing_resp.status_code == 404


def test_distinct_acquisitions_on_same_files_get_distinct_intakes_without_cross_applying_permission(tmp_path):
    root = tmp_path / 'books'
    src = docx(root / 'SharedSource' / 'book.docx', [('Heading1', 'Chapter 1'), 'Shared source text.'])
    lib = Library(root)
    accept_budget(lib)
    # Submission 1: publisher copy with provider_id='edition-1', explicitly external_allowed.
    job1 = lib.intake(
        src.parent,
        context={'provider': 'publisher', 'provider_id': 'edition-1'},
        ai_permission='external_allowed',
        ai_permission_reason='Explicit open publisher edition.',
        review_metadata=True,
    )
    drain_once = intake.run_next(lib)  # _index
    assert drain_once is True
    after1 = lib.intake_status(job1['id'])
    assert after1['readiness']['metadata_review'] == 'pending'

    # Submission 2: same files with different provider_id='edition-2', marked local_only.
    job2 = lib.intake(
        src.parent,
        context={'provider': 'publisher', 'provider_id': 'edition-2'},
        ai_permission='local_only',
        ai_permission_reason='Separate restricted acquisition.',
        review_metadata=False,
    )
    assert job2['id'] != job1['id']
    assert job2['acquisition_id'] != job1['acquisition_id']
    assert job2['ai_processing_permission']['is_local_only'] is True
    # Job 1 remains stored at its own path with its own acquisition_id, and both acquisitions
    # preserve their own saved permission records without cross-overwriting edition-1.
    reloaded1 = read_json(lib.state / 'intakes' / (job1['id'] + '.json'))
    reloaded2 = read_json(lib.state / 'intakes' / (job2['id'] + '.json'))
    assert reloaded1['acquisition_id'] == job1['acquisition_id']
    assert reloaded2['acquisition_id'] == job2['acquisition_id']
    saved_acqs = read_json(lib.state / 'ai-permissions.json')['acquisitions']
    assert saved_acqs[job1['acquisition_id']]['permission'] == 'external_allowed'
    assert saved_acqs[job1['acquisition_id']]['reason'] == 'Explicit open publisher edition.'
    assert saved_acqs[job2['acquisition_id']]['permission'] == 'local_only'
    assert saved_acqs[job2['acquisition_id']]['reason'] == 'Separate restricted acquisition.'

    # Repeat submission of the SAME acquisition (edition-1) reuses job1 cleanly.
    repeat1 = lib.intake(
        src.parent,
        context={'provider': 'publisher', 'provider_id': 'edition-1'},
        review_metadata=False,
    )
    assert repeat1['id'] == job1['id']
    assert len(lib.intake_status()['intakes']) == 2


def test_disarmed_retry_pending_not_requeued_on_resume_and_set_intake_permission_locks_existing_works(tmp_path, monkeypatch):
    import fcntl as _fcntl
    import sys
    import threading
    from types import SimpleNamespace

    # Part A: Provider failure -> retry_pending -> restrict -> loosen (disarms review) ->
    # Resume must NOT requeue disarmed retry_pending target; explicit Request Review does.
    root = tmp_path / 'disarm_retry'
    src = docx(root / 'RetryBook' / 'book.docx', [('Heading1', 'Chapter 1'), 'Synthetic retry prose.'])
    lib = Library(root)
    accept_budget(lib)
    job = lib.intake(src.parent, review_metadata=True)
    assert intake.run_next(lib) is True  # _index
    assert intake.run_next(lib) is True  # _semantic (disabled)

    job_path = lib.state / 'intakes' / (job['id'] + '.json')
    stored = read_json(job_path)
    work_id = stored['work_ids'][0]
    work_target = next(t for t in stored['targets'] if t['scope'] == 'work')
    work_target.update(status='retry_pending', attempts=1, attempt_id='intake_attempt_prev')
    stored.update(status='paused', reason_code='provider', reason='Provider error.')
    stored['readiness']['metadata_review'] = 'pending'
    atomic_json(job_path, stored)

    # Restrict then loosen with confirmation -> disarms review while preserving retry_pending target.
    lib.set_ai_permission(work_id, 'local_only', reason='Temporarily local.', origin='user_choice')
    lib.set_ai_permission(
        work_id,
        'external_allowed',
        reason='Verified terms.',
        origin='user_choice',
        confirm_less_restrictive=True,
    )
    disarmed = read_json(job_path)
    assert disarmed.get('review_disarmed_by_permission_change') is True
    assert next(t for t in disarmed['targets'] if t['id'] == work_target['id'])['status'] == 'retry_pending'

    provider_calls: list[dict] = []
    monkeypatch.setattr(
        review_ai,
        'suggest',
        lambda *_a, **_kw: provider_calls.append({}) or {'status': 'complete', 'suggestions': [], 'unresolved': [], 'assessments': [], 'model': review_ai.MODEL, 'failure_reason': None},
    )

    # Resume MUST NOT requeue the disarmed retry_pending target or call provider.
    resumed = lib.resume_intake(job['id'])
    assert next(t for t in resumed['targets'] if t['id'] == work_target['id'])['status'] == 'retry_pending'
    drain(lib)
    assert provider_calls == []

    # Explicit authorize_review re-arms and queues the retry_pending target.
    reauthorized = lib.review_intake(job['id'])
    assert next(t for t in reauthorized['targets'] if t['id'] == work_target['id'])['status'] == 'queued'
    drain(lib)
    assert len(provider_calls) >= 1

    # Part B: set_intake_permission restricting a pre-index intake whose stored acquisition has
    # existing_work_ids pointing at work W must acquire permission_write_guard([W]) before writer.
    lib2, open_id2, _, _, _ = two_book_library(tmp_path / 'lock_existing_works')
    accept_budget(lib2)
    semantic_library.configure_engine(lib2, 'openai', approval_evidence='Synthetic OpenAI approval')
    open_file_id2, open_file_path2 = next(
        (fid, Path(rec['path'])) for fid, rec in lib2._catalog()['files'].items() if rec['work_id'] == open_id2
    )
    # Enqueue intake WITHOUT running _index so job['work_ids'] == [] while acquisition has existing_work_ids=[open_id2].
    pre_job = lib2.intake(open_file_path2, review_metadata=False)
    assert pre_job['work_ids'] == []
    acq_rec = read_json(lib2.state / 'acquisitions' / (pre_job['acquisition_id'] + '.json'))
    assert open_id2 in acq_rec['existing_work_ids']

    entered = threading.Event()
    release = threading.Event()
    lock_attempt = threading.Event()
    real_flock = ai_permissions.fcntl.flock

    def spy_flock(fd, op):
        if isinstance(fd, int) and op == _fcntl.LOCK_EX and threading.current_thread().name == 'restrict-pre-index':
            lock_attempt.set()
        return real_flock(fd, op)

    monkeypatch.setattr(ai_permissions.fcntl, 'flock', spy_flock)

    class BlockingEmbedClient:
        def __init__(self, **_kwargs):
            self.embeddings = SimpleNamespace(create=self._create)

        def _create(self, **_kwargs):
            entered.set()
            assert release.wait(timeout=5.0)
            return SimpleNamespace(
                data=[SimpleNamespace(index=0, embedding=[0.1] * semantic.OPENAI_DIMENSIONS)],
                usage=SimpleNamespace(total_tokens=10),
            )

        def close(self):
            pass

    monkeypatch.setitem(sys.modules, 'openai', SimpleNamespace(OpenAI=BlockingEmbedClient))
    monkeypatch.setattr(semantic, 'api_key', lambda _state: 'synthetic-key-never-sent')

    errs: list[BaseException] = []
    done = threading.Event()
    t_embed = threading.Thread(
        target=lambda: semantic.embed_openai(lib2.state, ['OPEN_PUBLIC_CANARY_1001'], scope='monthly', source_file_ids=[open_file_id2]),
        name='embed-pre-index',
    )
    def run_restrict():
        try:
            lib2.set_intake_ai_permission(pre_job['id'], 'local_only', reason='Restrict via pre-index intake.')
        except BaseException as exc:
            errs.append(exc)
        finally:
            done.set()

    t_restrict = threading.Thread(target=run_restrict, name='restrict-pre-index')
    try:
        t_embed.start()
        assert entered.wait(timeout=5.0)
        t_restrict.start()
        assert lock_attempt.wait(timeout=5.0)
        assert not done.wait(timeout=0.15)
        _assert_writer_lock_free(lib2.state)
        assert lib2.ai_permission(open_id2)['is_local_only'] is False
    finally:
        release.set()
        if t_embed.is_alive():
            t_embed.join(timeout=5.0)
        if t_restrict.is_alive():
            t_restrict.join(timeout=5.0)
    assert not t_embed.is_alive() and not t_restrict.is_alive()
    assert not errs
    assert lib2.ai_permission(open_id2)['is_local_only'] is True


def test_worker_advances_and_refreshes_when_permission_store_is_unreadable(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    src = docx(root / 'UnreadableWorker' / 'book.docx', [('Heading1', 'Ch 1'), 'WORKER_ADVANCES_LOCAL_4412'])
    lib = Library(root)
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval')
    job = lib.intake(src.parent, review_metadata=True)
    assert job['authorization']['review'] == 'every_indexed_heading'

    provider_calls: list[str] = []

    def fail_embed(*_a, **_kw):
        provider_calls.append('embed')
        raise AssertionError('External embeddings must not be called when permission store is unreadable.')

    def fail_review(*_a, **_kw):
        provider_calls.append('review')
        raise AssertionError('External review must not be called when permission store is unreadable.')

    monkeypatch.setattr(semantic, 'api_key', lambda _state: 'synthetic-key-never-sent')
    monkeypatch.setattr(semantic, 'embed_openai', fail_embed)
    monkeypatch.setattr(review_ai, 'suggest', fail_review)

    # Corrupt ai-permissions.json before running the worker through _index -> _semantic -> complete.
    (lib.state / 'ai-permissions.json').write_text('null', encoding='utf-8')
    drain(lib)

    assert provider_calls == []
    final_job = read_json(lib.state / 'intakes' / (job['id'] + '.json'))
    assert final_job['status'] == 'complete'
    assert final_job['readiness']['text'] == 'ready'
    assert final_job['readiness']['semantic'] == 'skipped_local_only'
    assert final_job['readiness']['metadata_review'] == 'skipped_local_only'
    assert lib.search('WORKER_ADVANCES_LOCAL_4412', engine='exact')['direct']

    # _refresh must also complete cleanly when ai-permissions.json is unreadable.
    final_job['refresh_pending'] = True
    atomic_json(lib.state / 'intakes' / (job['id'] + '.json'), final_job)
    intake._refresh(lib, job['id'])
    after_refresh = read_json(lib.state / 'intakes' / (job['id'] + '.json'))
    assert after_refresh['refresh_pending'] is False
    assert after_refresh['readiness']['semantic'] == 'skipped_local_only'
    assert after_refresh['active_operation'] is None
    assert provider_calls == []


def test_review_claim_aborts_if_restricted_and_loosened_after_selection(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    src = docx(root / 'RaceDisarm' / 'book.docx', [('Heading1', 'Chapter 1'), 'Substantive chapter prose for race check.'])
    lib = Library(root)
    accept_budget(lib)
    job = lib.intake(src.parent, review_metadata=True)
    assert intake.run_next(lib) is True  # _index
    assert intake.run_next(lib) is True  # _semantic (disabled)

    stored = read_json(lib.state / 'intakes' / (job['id'] + '.json'))
    work_id = stored['work_ids'][0]
    work_target = next(t for t in stored['targets'] if t['scope'] == 'work')

    real_review_context = lib.review_context
    def flip_and_loosen_during_context(target_id):
        ctx = real_review_context(target_id)
        # Simulate user restricting and then loosening while review_context was running outside writer.
        lib.set_ai_permission(work_id, 'local_only', reason='Restricted mid-selection.', origin='user_choice')
        lib.set_ai_permission(
            work_id,
            'external_allowed',
            reason='Loosened after restriction.',
            origin='user_choice',
            confirm_less_restrictive=True,
        )
        return ctx

    monkeypatch.setattr(lib, 'review_context', flip_and_loosen_during_context)
    monkeypatch.setattr(review_ai, 'suggest', lambda *_a, **_kw: pytest.fail('Disarmed review must not start provider call'))

    intake._review(lib, job['id'], work_target['id'])
    after = read_json(lib.state / 'intakes' / (job['id'] + '.json'))
    after_target = next(t for t in after['targets'] if t['id'] == work_target['id'])
    assert after_target['status'] == 'not_requested'
    assert after_target['attempts'] == 0
    assert after.get('review_disarmed_by_permission_change') is True


def test_cli_ai_permission_status_uses_single_snapshot(tmp_path, monkeypatch, capsys):
    lib, open_id, _, _, _ = two_book_library(tmp_path)
    read_count = {'cli': 0}
    in_concurrent_edit = {'active': False}
    real_read_store = ai_permissions._read_store

    def counting_read_store(state):
        if in_concurrent_edit['active']:
            return real_read_store(state)
        read_count['cli'] += 1
        result = real_read_store(state)
        if read_count['cli'] == 1:
            # Flip open_id on disk right after the first snapshot read; a second read would diverge.
            in_concurrent_edit['active'] = True
            try:
                lib.set_ai_permission(open_id, 'local_only', reason='Concurrent edit.', origin='user_choice')
            finally:
                in_concurrent_edit['active'] = False
        return result

    monkeypatch.setattr(ai_permissions, '_read_store', counting_read_store)
    monkeypatch.setattr(sys, 'argv', ['library', '--root', str(lib.root), 'ai-permission', 'status', '--json'])
    rc = cli.main()
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert read_count['cli'] == 1
    books_local_only = sum(1 for b in payload['books'] if b['is_local_only'])
    assert payload['summary']['local_only_books'] == books_local_only == 1
    # Confirm disk really did change concurrently (now both books are local_only).
    assert ai_permissions.permission_summary(lib)['local_only_books'] == 2


def test_restricted_source_reuses_completed_checkpoint_stages_and_stops_at_uncached_stage(tmp_path, monkeypatch):
    import copy
    import hashlib
    root = tmp_path / 'books'
    src = docx(
        root / 'CheckpointReuse' / 'book.docx',
        [('Heading1', 'Publication'), 'Published by Example Press. ISBN 978-0-12-345678-9.', ('Heading1', 'Ch 1'), 'Synthetic chapter text.'],
    )
    lib = Library(root)
    accept_budget(lib)
    job = lib.intake(src.parent, review_metadata=True)
    assert intake.run_next(lib) is True  # _index
    assert intake.run_next(lib) is True  # _semantic (disabled)

    stored = read_json(lib.state / 'intakes' / (job['id'] + '.json'))
    work_id = stored['work_ids'][0]
    ctx = lib.review_context(work_id)
    local_req, _ = review_ai._local_request(ctx)
    local_fp = hashlib.sha256(json.dumps(local_req, sort_keys=True, separators=(',', ':')).encode()).hexdigest()

    cached_local_response = {
        'model': review_ai.MODEL,
        'service_tier': 'default',
        'status': 'completed',
        'output': [{
            'type': 'message',
            'content': [{
                'type': 'output_text',
                'text': json.dumps({
                    'suggestions': [],
                    'assessments': [],
                    'unresolved': [{'field': 'bibliography.publisher', 'reason': 'Needs external verification.'}],
                }),
            }],
        }],
    }
    checkpoint = {
        'version': 1,
        'revision': ctx['revision'],
        'allow_external': True,
        'model': review_ai.MODEL,
        'prompt_version': review_ai.PROMPT_VERSION,
        'responses': {'local': cached_local_response},
        'request_fingerprints': {'local': local_fp},
        'elapsed_seconds': 0,
        'in_flight': None,
        'reservations': [],
    }

    # Restrict source to local_only BEFORE reusing the completed checkpoint stage.
    lib.set_ai_permission(work_id, 'local_only', reason='Restricted after stage 1 saved.', origin='institutional_license')

    async def forbid_client(_key):
        pytest.fail('Must not open provider client or dispatch uncached external stage')

    monkeypatch.setattr(review_ai, '_make_client', forbid_client)
    monkeypatch.setattr(review_ai, 'api_key', lambda _state: pytest.fail('Must not read API key for restricted source'))

    # 1. Direct review_ai.suggest with allow_external=False finishes cleanly from cached local stage.
    cp_local_only = {**copy.deepcopy(checkpoint), 'allow_external': False}
    out_local = review_ai.suggest(lib, ctx, allow_external=False, checkpoint=cp_local_only)
    assert out_local['status'] == 'complete'
    assert out_local['failure_reason'] is None

    # 2. Direct review_ai.suggest with allow_external=True reuses cached local stage and stops before uncached web stage.
    out_partial = review_ai.suggest(lib, ctx, allow_external=True, checkpoint=copy.deepcopy(checkpoint))
    assert out_partial['status'] == 'partial'
    assert out_partial['failure_reason'] == 'local_only'
    assert out_partial['unresolved']

    # 3. An in_flight checkpoint MUST NOT be treated as completed.
    cp_in_flight = {**copy.deepcopy(checkpoint), 'in_flight': 'local'}
    with pytest.raises(ExternalAIProhibitedError):
        review_ai.suggest(lib, ctx, allow_external=True, checkpoint=cp_in_flight)

    # 4. Intake _review queued continuation with completed cached stage reuses it cleanly with 0 provider calls.
    job_path = lib.state / 'intakes' / (job['id'] + '.json')
    stored = read_json(job_path)
    work_target = next(t for t in stored['targets'] if t['scope'] == 'work')
    work_target.update(
        status='queued',
        continuation_pending=True,
        attempts=1,
        attempt_id='intake_attempt_cp_1',
        generation_id='intake_attempt_cp_1',
        revision=ctx['revision'],
        coverage={'complete': True},
    )
    atomic_json(job_path, stored)
    atomic_json(intake._checkpoint_path(lib, stored, work_target), copy.deepcopy(checkpoint))

    intake._review(lib, job['id'], work_target['id'])
    after = read_json(job_path)
    after_target = next(t for t in after['targets'] if t['id'] == work_target['id'])
    assert after_target['status'] == 'needs_evidence'
    assert 'local-only' in after_target['reason'].lower()
    assert after['status'] != 'paused'


def test_review_before_start_checks_saved_pause_under_writer_lock(tmp_path, monkeypatch):
    from book_library.budget import Budget
    from book_library.storage import jsonl

    root = tmp_path / 'books'
    src = docx(root / 'PauseBeforeStart' / 'book.docx', [('Heading1', 'Ch 1'), 'Substantive pause race text.'])
    lib = Library(root)
    accept_budget(lib)
    job = lib.intake(src.parent, review_metadata=True)
    assert intake.run_next(lib) is True  # _index
    assert intake.run_next(lib) is True  # _semantic (disabled)

    stored = read_json(lib.state / 'intakes' / (job['id'] + '.json'))
    work_target = next(t for t in stored['targets'] if t['scope'] == 'work')

    real_begin = Budget.begin_review_stage
    paused_injected = {'done': False}

    def pause_before_begin(self, reservation, stage, *, before_start=None):
        if not paused_injected['done']:
            paused_injected['done'] = True
            # Commit a user pause AFTER should_continue passed and RIGHT BEFORE begin_review_stage acquires writer.
            intake.pause_intake(lib, job['id'])
        return real_begin(self, reservation, stage, before_start=before_start)

    class ForbidProviderResponses:
        async def create(self, **_kwargs):
            pytest.fail('Paused intake must not dispatch provider request after before_start pause check')

    class ForbidProviderClient:
        def __init__(self):
            self.responses = ForbidProviderResponses()

        async def close(self):
            pass

    async def make_forbid_client(_key):
        return ForbidProviderClient()

    monkeypatch.setattr(Budget, 'begin_review_stage', pause_before_begin)
    monkeypatch.setattr(review_ai, '_make_client', make_forbid_client)
    monkeypatch.setattr(review_ai, 'api_key', lambda _state: 'synthetic-key-never-sent')

    intake._review(lib, job['id'], work_target['id'])
    assert paused_injected['done'] is True
    # Zero review_stage_started entries in budget ledger and no uncertain charges.
    budget_events = [e for e in jsonl(lib.state / 'budget.jsonl') if e.get('kind') == 'review_stage_started']
    assert budget_events == []
    report = Budget(lib.state).report()
    assert report['uncertain_reservations'] == 0
    assert report['spent_or_reserved']['monthly'] == 0.0


def test_monolithic_expanded_semantic_search_preserves_distance_order(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import usearch.index as usearch_index
    from book_library.storage import open_sqlite

    lib, open_id, restricted_id, _, _ = two_book_library(tmp_path)
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval')
    open_passages = lib.search('OPEN_PUBLIC_CANARY_1001', engine='exact')['direct']
    assert open_passages
    open_pid = open_passages[0]['id']

    # Build a synthetic monolithic semantic index + windows DB with 4 windows:
    # ordinals 0,1 belong to restricted_id; ordinal 2 (farther) and ordinal 3 (nearer!) belong to open_id.
    sem_root = semantic_library._root(lib)
    sem_root.mkdir(parents=True, exist_ok=True)
    index_path = sem_root / 'mono.usearch'
    index_path.write_bytes(b'fake')
    windows_path = sem_root / 'mono.sqlite3'
    with open_sqlite(windows_path) as conn:
        conn.execute('CREATE TABLE windows (ordinal INTEGER PRIMARY KEY, passage_id TEXT, work_id TEXT, id TEXT, char_start INTEGER, char_end INTEGER)')
        conn.execute('INSERT INTO windows VALUES (0, ?, ?, "w0", 0, 50)', ('r_p0', restricted_id))
        conn.execute('INSERT INTO windows VALUES (1, ?, ?, "w1", 0, 50)', ('r_p1', restricted_id))
        conn.execute('INSERT INTO windows VALUES (2, ?, ?, "w2", 0, 50)', (open_pid, open_id))
        conn.execute('INSERT INTO windows VALUES (3, ?, ?, "w3", 0, 50)', (open_pid + '_near', open_id))
        conn.commit()

    # Fake lib.read so both open passages pass existence check.
    real_read = lib.read
    def fake_read(pid, **kwargs):
        if pid == open_pid + '_near':
            return {'passage_id': pid}
        return real_read(pid, **kwargs)
    monkeypatch.setattr(lib, 'read', fake_read)

    info = {
        'generation': 'gen_mono',
        'engine': 'openai',
        'config': {'engine': 'openai', 'model': semantic.OPENAI_MODEL, 'dimensions': semantic.OPENAI_DIMENSIONS},
        'windows': 120,
        'index_file': 'mono.usearch',
        'windows_file': 'mono.sqlite3',
        'scope': 'whole library',
    }
    monkeypatch.setattr(semantic_library, '_current', lambda _lib: info)
    monkeypatch.setattr(semantic_library, '_query_vector', lambda *_a, **_kw: [0.1] * semantic.OPENAI_DIMENSIONS)

    class FakeIndex:
        ndim = semantic.OPENAI_DIMENSIONS

        def __len__(self):
            return 120

        def search(self, _vec, k, exact=False):
            if k <= 100 and not exact:
                # First approximate pass returns restricted hits plus ONE farther eligible hit (ordinal 2, dist=0.6).
                return [
                    SimpleNamespace(key=0, distance=0.05),
                    SimpleNamespace(key=1, distance=0.08),
                    SimpleNamespace(key=2, distance=0.60),
                ]
            # Expanded approximate pass returns a NEARER eligible hit (ordinal 3, dist=0.15) after ordinal 2!
            return [
                SimpleNamespace(key=0, distance=0.05),
                SimpleNamespace(key=1, distance=0.08),
                SimpleNamespace(key=2, distance=0.60),
                SimpleNamespace(key=3, distance=0.15),
            ]

        def reset(self):
            pass

    monkeypatch.setattr(usearch_index.Index, 'restore', staticmethod(lambda *_a, **_kw: FakeIndex()))
    hits = semantic_library._search(lib, 'synthetic query', limit=2)
    assert [h['passage_id'] for h in hits] == [open_pid + '_near', open_pid]
    assert hits[0]['distance'] < hits[1]['distance']


def test_upgraded_library_with_only_provenance_institutional_license_resolves_local_only_on_sync(tmp_path):
    root = tmp_path / 'upgraded'
    book_file = docx(root / 'UpgradedBook' / 'volume.docx', [('Heading1', 'Chapter 1'), 'UPGRADED_LICENSED_CANARY_8812'])
    lib = Library(root)
    lib.sync(semantic=False)
    work_id = next(iter(lib._catalog()['works']))
    # Simulate a pre-upgrade acquisition record whose ONLY licensed signal is provenance.institutional_license: true
    # (provider='local', source_label='Local copy', no ai-permissions.json record).
    (lib.state / 'acquisitions').mkdir(parents=True, exist_ok=True)
    atomic_json(
        lib.state / 'acquisitions' / 'acq_pre_upgrade_licensed.json',
        {
            'schema_version': 1,
            'id': 'acq_pre_upgrade_licensed',
            'folder': str(book_file.parent),
            'provider': 'local',
            'provider_id': None,
            'source_label': 'Local copy',
            'metadata': {'title': 'Upgraded Book'},
            'files': [{'path': str(book_file), 'sequence': 0}],
            'provenance': {'institutional_license': True},
            'inspection_evidence': [],
            'discrepancies': [],
        },
    )
    assert not (lib.state / 'ai-permissions.json').exists()

    # First sync after upgrade must preserve provenance and bind local_only durably.
    lib.sync(semantic=False)
    saved_store = read_json(lib.state / 'ai-permissions.json')
    assert saved_store['works'][work_id]['permission'] == 'local_only'
    assert saved_store['works'][work_id]['origin'] == 'institutional_license'
    assert saved_store['acquisitions']['acq_pre_upgrade_licensed']['permission'] == 'local_only'
    perm = lib.ai_permission(work_id)
    assert perm['is_local_only'] is True
    assert perm['origin'] == 'institutional_license'
    with pytest.raises(ExternalAIProhibitedError):
        ai_permissions.require_external_ai_allowed(lib, work_id, operation='semantic indexing')


def test_book_post_outline_failure_preserves_refreshed_permission_and_unreadable_refresh_fails_closed(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from book_library.web import create_app

    lib, open_id, _, _, _ = two_book_library(tmp_path)
    lib.set_ai_permission(open_id, 'local_only', reason='Initial restriction.', origin='institutional_license')

    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url=ORIGIN) as client:
        csrf = client.get('/api/ui/bootstrap').json()['csrf']
        headers = {'Origin': ORIGIN, 'X-CSRF-Token': csrf}

        # Case 1: Concurrent edit sets book back to local_only after our POST saves external_allowed,
        # AND loading outline raises OSError. Response must keep refreshed local_only permission, version, and notice.
        real_book = lib.book
        injected = {'done': False}

        def supersede_on_refresh(*args, **kwargs):
            if not injected['done']:
                injected['done'] = True
                lib.set_ai_permission(open_id, 'local_only', reason='Concurrent newer restriction.', origin='institutional_license')
            return real_book(*args, **kwargs)

        def fail_contents(*_args, **_kwargs):
            raise OSError('synthetic outline read failure')

        monkeypatch.setattr(lib, 'book', supersede_on_refresh)
        monkeypatch.setattr(lib, 'contents', fail_contents)
        resp = client.post(
            f'/api/ui/books/{open_id}/ai-permission',
            json={'fields': {
                'version': '1',
                'permission': 'external_allowed',
                'origin': 'user_choice',
                'reason': 'Confirmed external.',
                'confirm_less_restrictive': 'yes',
            }},
            headers=headers,
        )
        assert resp.status_code == 200
        data = resp.json()['data']
        assert data['refresh_failed'] is True
        assert data['outline'] is None
        assert data['ai_permission']['permission'] == 'local_only'
        assert data['ai_permission']['version'] == 3
        assert 'superseded' in data['permission_message'].lower()

        # Case 2: Both book() and ai_permission() fail on refresh -> report unavailable (fail closed),
        # NEVER presenting the earlier saved external_allowed value as current.
        monkeypatch.setattr(lib, 'book', lambda *_a, **_kw: (_ for _ in ()).throw(OSError('book read failed')))
        monkeypatch.setattr(lib, 'ai_permission', lambda *_a, **_kw: (_ for _ in ()).throw(OSError('perm read failed')))
        resp2 = client.post(
            f'/api/ui/books/{open_id}/ai-permission',
            json={'fields': {
                'version': '3',
                'permission': 'external_allowed',
                'origin': 'user_choice',
                'reason': 'Confirmed external again.',
                'confirm_less_restrictive': 'yes',
            }},
            headers=headers,
        )
        assert resp2.status_code == 200
        data2 = resp2.json()['data']
        assert data2['refresh_failed'] is True
        assert data2['ai_permission']['unavailable'] is True
        assert data2['ai_permission']['is_local_only'] is True
        assert 'could not be verified' in data2['permission_message'].lower()


def test_stage_scoped_disarm_continuation_fresh_history_dir_and_unhashable_prior_id(tmp_path, monkeypatch):
    import stat as _stat

    # 1. _record_history creates a non-existent state directory and owner-only 0o600 log file.
    fresh_state = tmp_path / 'brand_new_state_dir'
    ai_permissions._record_history(
        fresh_state,
        {'event_id': 'perm_evt_fresh_dir', 'target_id': 'work_1', 'permission': 'local_only'},
    )
    fresh_log = fresh_state / 'ai-permissions-history.jsonl'
    assert fresh_log.is_file()
    assert _stat.S_IMODE(fresh_log.stat().st_mode) == 0o600

    # 2. _may_continue isolates review vs semantic disarm flags, and _semantic keeps disarmed
    #    semantic jobs in not_requested + stage='reviewing' (not paused for user) on SemanticPaused.
    root = tmp_path / 'books'
    src = docx(root / 'StageScoped' / 'book.docx', [('Heading1', 'Ch 1'), 'Stage scoped prose.'])
    lib = Library(root)
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval')
    job = lib.intake(src.parent, review_metadata=False)
    assert intake.run_next(lib) is True  # _index

    job_path = lib.state / 'intakes' / (job['id'] + '.json')
    stored = read_json(job_path)
    stored['review_disarmed_by_permission_change'] = True
    stored.pop('semantic_disarmed_by_permission_change', None)
    atomic_json(job_path, stored)

    assert intake._may_continue(lib, job['id'], external_provider=True, stage='semantic') is True
    assert intake._may_continue(lib, job['id'], external_provider=True, stage='review') is False

    # Flip to semantic disarmed during build_index -> SemanticPaused must advance to reviewing without user pause.
    def fake_build_index(lib_arg, *, should_continue=None, **_kwargs):
        cur = read_json(job_path)
        cur['semantic_disarmed_by_permission_change'] = True
        cur['readiness']['semantic'] = 'not_requested'
        atomic_json(job_path, cur)
        assert should_continue is not None and should_continue() is False
        raise semantic_library.SemanticPaused('Disarmed mid-build.')

    monkeypatch.setattr(semantic_library, 'build_index', fake_build_index)
    intake._semantic(lib, job['id'])
    after_sem = read_json(job_path)
    assert after_sem['readiness']['semantic'] == 'not_requested'
    assert after_sem['stage'] == 'reviewing'
    assert after_sem['status'] != 'paused'
    assert after_sem['active_operation'] is None

    # _may_start_stage_locked fails closed on LookupError as well as OSError/ValueError.
    monkeypatch.setattr(intake, '_load', lambda *_a, **_kw: (_ for _ in ()).throw(LookupError('missing')))
    assert intake._may_start_stage_locked(lib, job['id']) is False

    # 3. Corrupt acquisition JSON with unhashable list id must not crash resolve_intake_registration.
    lib2, open_id2, _, _, _ = two_book_library(tmp_path / 'corrupt_prior_id')
    open_file_path2 = Path(next(rec['path'] for rec in lib2._catalog()['files'].values() if rec['work_id'] == open_id2))
    (lib2.state / 'acquisitions').mkdir(parents=True, exist_ok=True)
    atomic_json(
        lib2.state / 'acquisitions' / 'acq_corrupt_unhashable.json',
        {'id': ['bad'], 'provider': 'local', 'provider_id': None},
    )
    job2 = lib2.intake(open_file_path2, review_metadata=False)
    assert job2['id'].startswith('intake_')


def test_licensed_bind_advances_work_revision_past_linked_acquisition_versions(tmp_path):
    # Case A: explicit work record at v2 with a linked acquisition at v5; binding a new
    # unrecorded licensed acquisition must advance the work revision to v6 so stale v5 edits fail.
    lib, open_id, _, _, _ = two_book_library(tmp_path / 'case_a')
    cat = lib._catalog()
    cat.setdefault('acquisitions', {})
    cat['acquisitions']['acq_a'] = {
        'id': 'acq_a',
        'work_id': open_id,
        'provider': 'publisher',
        'provider_id': 'a-1',
        'record': {'title': 'Open Copy A'},
    }
    cat['acquisitions']['acq_b'] = {
        'id': 'acq_b',
        'work_id': open_id,
        'provider': 'university_library',
        'provider_id': 'b-1',
        'record': {'title': 'Licensed Copy B', 'provenance': {'institutional_license': True}},
    }
    atomic_json(lib.state / 'catalog.json', cat)
    atomic_json(
        lib.state / 'ai-permissions.json',
        {
            'schema_version': 1,
            'works': {
                open_id: {
                    'permission': 'external_allowed',
                    'reason': 'Earlier work decision.',
                    'origin': 'user_choice',
                    'version': 2,
                    'confirmed_less_restrictive': True,
                    'covered_acquisition_ids': ['acq_a'],
                },
            },
            'acquisitions': {
                'acq_a': {
                    'permission': 'external_allowed',
                    'reason': 'Higher-version copy A.',
                    'origin': 'user_choice',
                    'version': 5,
                    'confirmed_less_restrictive': True,
                },
            },
        },
    )

    bound = ai_permissions.bind_acquisition_to_work(
        lib,
        'acq_b',
        open_id,
        acquisition_record=cat['acquisitions']['acq_b'],
        catalog=cat,
    )
    assert bound is not None
    assert bound['is_local_only'] is True
    assert bound['version'] == 6
    saved = read_json(lib.state / 'ai-permissions.json')
    assert saved['works'][open_id]['version'] == 6
    assert saved['acquisitions']['acq_b']['version'] == 6
    assert lib.ai_permission(open_id)['version'] == 6
    with pytest.raises(PermissionConflictError):
        lib.set_ai_permission(
            open_id,
            'external_allowed',
            reason='Stale editor at version 5.',
            origin='user_choice',
            confirm_less_restrictive=True,
            expected_version=5,
        )

    # Case B: no explicit work record, linked acq_a at v3; binding unrecorded licensed acq_b writes v4.
    lib_b, open_id_b, _, _, _ = two_book_library(tmp_path / 'case_b')
    cat_b = lib_b._catalog()
    cat_b.setdefault('acquisitions', {})
    cat_b['acquisitions']['acq_a'] = {
        'id': 'acq_a',
        'work_id': open_id_b,
        'provider': 'publisher',
        'provider_id': 'a-2',
        'record': {'title': 'Open Copy A'},
    }
    cat_b['acquisitions']['acq_b'] = {
        'id': 'acq_b',
        'work_id': open_id_b,
        'provider': 'university_library',
        'provider_id': 'b-2',
        'record': {'title': 'Licensed Copy B', 'provenance': {'institutional_license': True}},
    }
    atomic_json(lib_b.state / 'catalog.json', cat_b)
    atomic_json(
        lib_b.state / 'ai-permissions.json',
        {
            'schema_version': 1,
            'works': {},
            'acquisitions': {
                'acq_a': {
                    'permission': 'external_allowed',
                    'reason': 'Open copy A.',
                    'origin': 'user_choice',
                    'version': 3,
                    'confirmed_less_restrictive': True,
                },
            },
        },
    )
    bound_b = ai_permissions.bind_acquisition_to_work(
        lib_b,
        'acq_b',
        open_id_b,
        acquisition_record=cat_b['acquisitions']['acq_b'],
        catalog=cat_b,
    )
    assert bound_b is not None and bound_b['version'] == 4
    assert read_json(lib_b.state / 'ai-permissions.json')['works'][open_id_b]['version'] == 4
    with pytest.raises(PermissionConflictError):
        lib_b.set_ai_permission(
            open_id_b,
            'external_allowed',
            reason='Stale editor at version 3.',
            origin='user_choice',
            confirm_less_restrictive=True,
            expected_version=3,
        )

    # Case C: no explicit work record, linked acq_a at v5 (external_allowed), stored acq_b at v5 (local_only);
    # binding acq_b advances work revision past v5 so a pre-bind v5 editor conflicts.
    lib_c, open_id_c, _, _, _ = two_book_library(tmp_path / 'case_c')
    cat_c = lib_c._catalog()
    cat_c.setdefault('acquisitions', {})
    cat_c['acquisitions']['acq_a'] = {
        'id': 'acq_a',
        'work_id': open_id_c,
        'provider': 'publisher',
        'provider_id': 'a-3',
        'record': {'title': 'Open Copy A'},
    }
    cat_c['acquisitions']['acq_b'] = {
        'id': 'acq_b',
        'work_id': open_id_c,
        'provider': 'publisher',
        'provider_id': 'b-3',
        'record': {'title': 'Restricted Copy B'},
    }
    atomic_json(lib_c.state / 'catalog.json', cat_c)
    atomic_json(
        lib_c.state / 'ai-permissions.json',
        {
            'schema_version': 1,
            'works': {},
            'acquisitions': {
                'acq_a': {
                    'permission': 'external_allowed',
                    'reason': 'Open copy A.',
                    'origin': 'user_choice',
                    'version': 5,
                    'confirmed_less_restrictive': True,
                },
                'acq_b': {
                    'permission': 'local_only',
                    'reason': 'Restricted copy B.',
                    'origin': 'user_choice',
                    'version': 5,
                    'confirmed_less_restrictive': False,
                },
            },
        },
    )
    bound_c = ai_permissions.bind_acquisition_to_work(lib_c, 'acq_b', open_id_c, catalog=cat_c)
    assert bound_c is not None and bound_c['is_local_only'] is True and bound_c['version'] == 6
    with pytest.raises(PermissionConflictError):
        lib_c.set_ai_permission(
            open_id_c,
            'external_allowed',
            reason='Stale editor at version 5.',
            origin='user_choice',
            confirm_less_restrictive=True,
            expected_version=5,
        )


def test_uncovered_licensed_acquisition_blocks_external_ai_when_sibling_copy_is_external_allowed(tmp_path):
    lib, open_id, _, _, _ = two_book_library(tmp_path)
    cat = lib._catalog()
    cat['acquisitions'] = {
        'acq_open': {
            'id': 'acq_open',
            'work_id': open_id,
            'provider': 'publisher',
            'provider_id': 'open-copy',
            'record': {'title': 'Open Copy'},
        },
        'acq_licensed_unrecorded': {
            'id': 'acq_licensed_unrecorded',
            'work_id': open_id,
            'provider': 'local',
            'provider_id': 'licensed-copy',
            'record': {'title': 'Licensed Copy', 'provenance': {'institutional_license': True}},
        },
    }
    atomic_json(lib.state / 'catalog.json', cat)
    # No explicit store['works'][open_id]; only acq_open has a saved external_allowed record.
    atomic_json(
        lib.state / 'ai-permissions.json',
        {
            'schema_version': 1,
            'works': {},
            'acquisitions': {
                'acq_open': {
                    'permission': 'external_allowed',
                    'reason': 'Saved open copy.',
                    'origin': 'user_choice',
                    'version': 1,
                    'confirmed_less_restrictive': True,
                },
            },
        },
    )

    perm = lib.ai_permission(open_id)
    assert perm['is_local_only'] is True
    assert perm['origin'] == 'institutional_license'
    with pytest.raises(ExternalAIProhibitedError):
        ai_permissions.require_external_ai_allowed(lib, open_id, operation='semantic indexing')
    with pytest.raises(ExternalAIProhibitedError):
        ai_permissions.require_sources_external_allowed(
            lib.state,
            work_ids=[open_id],
            operation='embeddings',
        )

    # When the sibling copy is unrestricted, the saved external_allowed allowance is preserved.
    cat['acquisitions']['acq_licensed_unrecorded']['record'] = {'title': 'Unrestricted Copy'}
    atomic_json(lib.state / 'catalog.json', cat)
    allowed_perm = lib.ai_permission(open_id)
    assert allowed_perm['allows_external_ai'] is True
    ai_permissions.require_external_ai_allowed(lib, open_id, operation='semantic indexing')


def test_pre_index_intake_permission_matches_work_revision_and_skips_corrupt_prior_missing_id(tmp_path):
    lib, open_id, _, _, _ = two_book_library(tmp_path / 'pre_index_rev')
    open_file_path = Path(next(rec['path'] for rec in lib._catalog()['files'].values() if rec['work_id'] == open_id))

    # Queue intake BEFORE indexing so job['work_ids'] == [] while acquisition has existing_work_ids=[open_id].
    job = lib.intake(open_file_path, review_metadata=False)
    assert job['work_ids'] == []
    acq_rec = read_json(lib.state / 'acquisitions' / (job['acquisition_id'] + '.json'))
    assert open_id in acq_rec['existing_work_ids']

    # Restrict the indexed work to local_only (version 1) while intake is still pre-index.
    lib.set_ai_permission(open_id, 'local_only', reason='Restricted before intake indexed.', origin='institutional_license')

    status = lib.intake_status(job['id'])
    assert status['ai_processing_permission']['is_local_only'] is True
    assert status['ai_processing_permission']['version'] == 1
    assert status['readiness']['metadata_review'] == 'skipped_local_only'

    # Stale expected_version=0 is rejected; the displayed version=1 succeeds cleanly.
    with pytest.raises(PermissionConflictError):
        lib.set_intake_ai_permission(
            job['id'],
            'external_allowed',
            reason='Stale form.',
            origin='user_choice',
            confirm_less_restrictive=True,
            expected_version=0,
        )
    updated = lib.set_intake_ai_permission(
        job['id'],
        'external_allowed',
        reason='Verified current revision.',
        origin='user_choice',
        confirm_less_restrictive=True,
        expected_version=1,
    )
    assert updated['ai_processing_permission']['allows_external_ai'] is True
    assert updated['ai_processing_permission']['version'] == 2

    # Corrupt acquisition JSON missing 'id' matching existing_work_ids + provider must be skipped
    # without KeyError, and a valid sibling record must still be reused cleanly.
    lib2, open_id2, _, _, _ = two_book_library(tmp_path / 'corrupt_missing_id')
    open_file_path2 = Path(next(rec['path'] for rec in lib2._catalog()['files'].values() if rec['work_id'] == open_id2))
    (lib2.state / 'acquisitions').mkdir(parents=True, exist_ok=True)
    atomic_json(
        lib2.state / 'acquisitions' / 'acq_missing_id.json',
        {
            'provider': 'local',
            'provider_id': None,
            'existing_work_ids': [open_id2],
        },
    )
    first_job = lib2.intake(open_file_path2, review_metadata=False)
    assert first_job['acquisition_id'].startswith('acquisition_')

    # Repeating intake with the corrupt missing-id file still present reuses the single valid acquisition.
    repeat_job = lib2.intake(open_file_path2, review_metadata=False)
    assert repeat_job['acquisition_id'] == first_job['acquisition_id']
    assert repeat_job['id'] == first_job['id']


def test_resume_route_reports_actual_outcome_and_local_resume_works_with_unreadable_store(tmp_path, monkeypatch):
    # Part A: Resume POST on a completed local-only intake when semantic engine switches from local to openai
    # must report resume_unchanged rather than resumed or semantic_retry.
    root = tmp_path / 'resume_notice'
    src = docx(root / 'LocalBook' / 'book.docx', [('Heading1', 'Chapter 1'), 'LOCAL_RESUME_NOTICE_7721'])
    lib = Library(root)
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'local', approval_evidence='Synthetic local engine')
    job = lib.intake(
        src.parent,
        ai_permission='local_only',
        ai_permission_reason='Local-only source.',
        review_metadata=False,
    )
    assert intake.run_next(lib) is True  # _index

    # Place the intake in complete status with pending semantic readiness (eligible for local semantic retry).
    job_path = lib.state / 'intakes' / (job['id'] + '.json')
    stored = read_json(job_path)
    stored.update(status='complete', stage='complete', active_operation=None)
    stored['readiness']['semantic'] = 'pending'
    atomic_json(job_path, stored)

    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url=ORIGIN) as client:
        csrf = client.get('/api/ui/bootstrap').json()['csrf']

        # Case 1: Local engine active -> genuine semantic retry queues semantic stage with notice=semantic_retry.
        v_before = read_json(job_path)['version']
        resp_retry = client.post(
            f"/intake/{job['id']}/resume",
            data={'version': str(v_before), 'csrf': csrf},
            headers={'Origin': ORIGIN},
            follow_redirects=False,
        )
        assert resp_retry.status_code == 303
        assert 'notice=semantic_retry' in resp_retry.headers['location']
        assert read_json(job_path)['stage'] == 'semantic'

        # Reset back to complete + pending semantic, then switch engine to openai BEFORE posting Resume.
        stored2 = read_json(job_path)
        stored2.update(status='complete', stage='complete', active_operation=None)
        stored2['readiness']['semantic'] = 'pending'
        atomic_json(job_path, stored2)
        semantic_library.configure_engine(lib, 'openai', approval_evidence='Switched to external engine')

        v_before2 = read_json(job_path)['version']
        resp_unchanged = client.post(
            f"/intake/{job['id']}/resume",
            data={'version': str(v_before2), 'csrf': csrf},
            headers={'Origin': ORIGIN},
            follow_redirects=False,
        )
        assert resp_unchanged.status_code == 303
        loc = resp_unchanged.headers['location']
        assert 'notice=resume_unchanged' in loc
        assert 'notice=resumed' not in loc
        assert 'notice=semantic_retry' not in loc
        assert read_json(job_path)['status'] == 'complete'
        page = client.get('/api/ui' + loc.split('#', 1)[0]).json()
        assert 'No additional work was queued to resume' in page['data']['message']

    # Part B: Paused intake at registered stage can still resume and complete local exact indexing
    # when ai-permissions.json is unreadable, with zero external provider calls.
    root2 = tmp_path / 'unreadable_resume'
    src2 = docx(root2 / 'UnreadableResume' / 'book.docx', [('Heading1', 'Chapter 1'), 'UNREADABLE_RESUME_CANARY_9914'])
    lib2 = Library(root2)
    accept_budget(lib2)
    semantic_library.configure_engine(lib2, 'openai', approval_evidence='Synthetic OpenAI approval')
    job2 = lib2.intake(src2.parent, review_metadata=True)
    assert job2['authorization']['review'] == 'every_indexed_heading'
    lib2.pause_intake(job2['id'])

    provider_calls: list[str] = []
    monkeypatch.setattr(semantic, 'api_key', lambda _state: 'synthetic-key-never-sent')
    monkeypatch.setattr(semantic, 'embed_openai', lambda *_a, **_kw: provider_calls.append('embed') or pytest.fail('Must not call embed_openai'))
    monkeypatch.setattr(review_ai, 'suggest', lambda *_a, **_kw: provider_calls.append('review') or pytest.fail('Must not call review_ai.suggest'))

    (lib2.state / 'ai-permissions.json').write_text('null', encoding='utf-8')
    resumed = lib2.resume_intake(job2['id'])
    assert resumed['status'] == 'queued'
    assert resumed['ai_processing_permission']['unavailable'] is True
    drain(lib2)

    assert provider_calls == []
    final2 = read_json(lib2.state / 'intakes' / (job2['id'] + '.json'))
    assert final2['status'] == 'complete'
    assert final2['readiness']['text'] == 'ready'
    assert final2['readiness']['semantic'] == 'skipped_local_only'
    assert final2['readiness']['metadata_review'] == 'skipped_local_only'
    assert lib2.search('UNREADABLE_RESUME_CANARY_9914', engine='exact')['direct']


def test_local_semantic_build_ignores_unrelated_paid_blocker_and_monolithic_search_stops_early(tmp_path, monkeypatch):
    # Part A: Local semantic indexing continues even while another intake is paused as a paid review blocker.
    root = tmp_path / 'local_sem_blocker'
    src_a = docx(root / 'BookA' / 'a.docx', [('Heading1', 'Chapter 1'), 'Blocker book prose.'])
    src_b = docx(root / 'BookB' / 'b.docx', [('Heading1', 'Chapter 1'), 'Local semantic book prose.'])
    lib = Library(root)
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'local', approval_evidence='Synthetic local semantic')

    job_a = lib.intake(src_a.parent, review_metadata=True)
    assert intake.run_next(lib) is True  # _index A
    job_a_path = lib.state / 'intakes' / (job_a['id'] + '.json')
    stored_a = read_json(job_a_path)
    stored_a.update(status='paused', stage='reviewing', reason_code='budget', reason='Monthly limit reached.')
    stored_a['readiness']['semantic'] = 'ready'
    stored_a['readiness']['metadata_review'] = 'pending'
    atomic_json(job_a_path, stored_a)

    job_b = lib.intake(src_b.parent, review_metadata=False)
    assert intake.run_next(lib) is True  # _index B
    assert intake._may_continue(lib, job_b['id'], external_provider=False, stage='semantic') is True
    assert intake._may_continue(lib, job_b['id'], external_provider=True, stage='semantic') is False

    observed_continue: list[bool] = []

    def fake_build_index(lib_arg, *, should_continue=None, **_kwargs):
        assert should_continue is not None
        observed_continue.append(should_continue())
        return {'generation': 'gen_local_test', 'windows': 1}

    monkeypatch.setattr(semantic_library, 'build_index', fake_build_index)
    assert intake.run_next(lib) is True  # _semantic B must NOT be blocked by A's paid pause
    assert observed_continue == [True]
    after_b = read_json(lib.state / 'intakes' / (job_b['id'] + '.json'))
    assert after_b['readiness']['semantic'] == 'ready'
    assert after_b['status'] != 'paused'

    # Part B: Monolithic search with info['work_ids'] excluding all restricted works stops early at limit
    # without scanning extra candidates or expanding candidate_k.
    import usearch.index as usearch_index

    lib2, open_id, restricted_id, _, _ = two_book_library(tmp_path / 'mono_early_stop')
    accept_budget(lib2)
    semantic_library.configure_engine(lib2, 'openai', approval_evidence='Synthetic OpenAI approval')
    assert lib2.ai_permission(restricted_id)['is_local_only'] is True

    sem_root = semantic_library._root(lib2)
    sem_root.mkdir(parents=True, exist_ok=True)
    (sem_root / 'mono_open.usearch').write_bytes(b'fake')
    windows_path = sem_root / 'mono_open.sqlite3'
    with open_sqlite(windows_path) as conn:
        conn.execute('CREATE TABLE windows (ordinal INTEGER PRIMARY KEY, passage_id TEXT, work_id TEXT, id TEXT, char_start INTEGER, char_end INTEGER)')
        for i in range(6):
            conn.execute('INSERT INTO windows VALUES (?, ?, ?, ?, 0, 50)', (i, f'open_p{i}', open_id, f'w{i}'))
        conn.commit()

    read_calls: list[str] = []
    monkeypatch.setattr(lib2, 'read', lambda pid, **_kw: read_calls.append(pid) or {'passage_id': pid})
    info = {
        'generation': 'gen_mono_open',
        'engine': 'openai',
        'config': {'engine': 'openai', 'model': semantic.OPENAI_MODEL, 'dimensions': semantic.OPENAI_DIMENSIONS},
        'windows': 6,
        'work_ids': [open_id],
        'index_file': 'mono_open.usearch',
        'windows_file': 'mono_open.sqlite3',
        'scope': 'whole library',
    }
    monkeypatch.setattr(semantic_library, '_current', lambda _lib: info)
    monkeypatch.setattr(semantic_library, '_query_vector', lambda *_a, **_kw: [0.1] * semantic.OPENAI_DIMENSIONS)

    search_calls: list[tuple[int, bool]] = []

    class RecordingIndex:
        ndim = semantic.OPENAI_DIMENSIONS

        def __len__(self):
            return 6

        def search(self, _vec, k, exact=False):
            search_calls.append((k, exact))
            return [SimpleNamespace(key=i, distance=0.1 * (i + 1)) for i in range(6)]

        def reset(self):
            pass

    monkeypatch.setattr(usearch_index.Index, 'restore', staticmethod(lambda *_a, **_kw: RecordingIndex()))
    hits = semantic_library._search(lib2, 'synthetic query', limit=2)
    assert [h['passage_id'] for h in hits] == ['open_p0', 'open_p1']
    assert len(search_calls) == 1
    assert read_calls == ['open_p0', 'open_p1']


def test_disarmed_continuation_replays_once_and_recovered_budget_failure_preserves_retry_pending(tmp_path, monkeypatch):
    import copy
    import hashlib

    # Part A: Disarmed queued continuation with cached local checkpoint replays once, applies saved
    # local suggestions, moves target to non-runnable not_requested without looping or calling provider,
    # and can be requeued by explicit Request Review.
    root = tmp_path / 'disarmed_replay'
    src = docx(
        root / 'DisarmedReplay' / 'book.docx',
        [('Heading1', 'Publication'), 'Published by Synthetic Press. ISBN 978-0-12-345678-9.', ('Heading1', 'Ch 1'), 'Substantive chapter prose.'],
    )
    lib = Library(root)
    accept_budget(lib)
    job = lib.intake(src.parent, review_metadata=True)
    assert intake.run_next(lib) is True  # _index
    assert intake.run_next(lib) is True  # _semantic (disabled)

    job_path = lib.state / 'intakes' / (job['id'] + '.json')
    stored = read_json(job_path)
    work_id = stored['work_ids'][0]
    ctx = lib.review_context(work_id)
    local_req, _ = review_ai._local_request(ctx)
    local_fp = hashlib.sha256(json.dumps(local_req, sort_keys=True, separators=(',', ':')).encode()).hexdigest()

    pub_ev = next(e for e in ctx['evidence'] if 'Synthetic Press' in e.get('text', ''))
    cached_local_response = {
        'model': review_ai.MODEL,
        'service_tier': 'default',
        'status': 'completed',
        'output': [{
            'type': 'message',
            'content': [{
                'type': 'output_text',
                'text': json.dumps({
                    'suggestions': [{
                        'field': 'bibliography.publisher',
                        'value_json': json.dumps('Synthetic Press'),
                        'confidence': 'high',
                        'rationale': 'Publication page names Synthetic Press as publisher.',
                        'scope_supported': True,
                        'evidence': [{'source_id': pub_ev['id'], 'quote': 'Published by Synthetic Press.'}],
                    }],
                    'assessments': [],
                    'unresolved': [{'field': 'bibliography.year', 'reason': 'Needs external verification.'}],
                }),
            }],
        }],
    }
    checkpoint = {
        'version': 1,
        'revision': ctx['revision'],
        'allow_external': True,
        'model': review_ai.MODEL,
        'prompt_version': review_ai.PROMPT_VERSION,
        'responses': {'local': cached_local_response},
        'request_fingerprints': {'local': local_fp},
        'elapsed_seconds': 0,
        'in_flight': None,
        'reservations': [],
    }
    work_target = next(t for t in stored['targets'] if t['scope'] == 'work')
    for t in stored['targets']:
        if t['id'] != work_target['id']:
            t['status'] = 'not_requested'
    work_target.update(
        status='generated',
        continuation_pending=True,
        attempts=1,
        attempt_id='intake_attempt_disarm_cp',
        generation_id='intake_attempt_disarm_cp',
        revision=ctx['revision'],
        coverage={'complete': True},
    )
    paused_result = {
        'status': 'partial',
        'failure_reason': 'paused',
        'suggestions': [],
        'unresolved': [],
        'assessments': [],
        'model': review_ai.MODEL,
    }
    result_path = intake._result_path(lib, stored, work_target)
    work_target['result_file'] = str(result_path.relative_to(lib.state))
    atomic_json(result_path, paused_result)
    atomic_json(intake._checkpoint_path(lib, stored, work_target), copy.deepcopy(checkpoint))
    atomic_json(job_path, stored)

    # Restrict then loosen with confirmation -> disarms review while keeping the cached continuation.
    lib.set_ai_permission(work_id, 'local_only', reason='Temporarily local.', origin='user_choice')
    lib.set_ai_permission(
        work_id,
        'external_allowed',
        reason='Verified terms.',
        origin='user_choice',
        confirm_less_restrictive=True,
    )
    disarmed = read_json(job_path)
    assert disarmed.get('review_disarmed_by_permission_change') is True
    assert next(t for t in disarmed['targets'] if t['id'] == work_target['id'])['status'] == 'generated'

    async def forbid_client(_key):
        pytest.fail('Must not open provider client when replaying disarmed checkpoint')

    monkeypatch.setattr(review_ai, '_make_client', forbid_client)
    monkeypatch.setattr(review_ai, 'api_key', lambda _state: pytest.fail('Must not read API key during disarmed replay'))

    # Drain must replay cached local response once, apply saved suggestions, settle cleanly without looping.
    drain(lib, limit=10)
    assert intake.run_next(lib) is False

    settled = read_json(job_path)
    settled_target = next(t for t in settled['targets'] if t['id'] == work_target['id'])
    assert settled['status'] == 'complete'
    assert settled_target['status'] == 'not_requested'
    assert settled_target['continuation_pending'] is False
    draft = read_json(lib.state / 'reviews' / (work_id + '.json'), {})
    assert any(s.get('field') == 'bibliography.publisher' and s.get('value') == 'Synthetic Press' for s in draft.get('suggestions', []))
    assert any(u.get('field') == 'bibliography.year' for u in draft.get('unresolved', []))

    # Explicit Request Review requeues the unfinished target cleanly.
    reauthorized = lib.review_intake(job['id'])
    assert next(t for t in reauthorized['targets'] if t['id'] == work_target['id'])['status'] == 'queued'

    # Part B: Recovering a saved generated result with failure_reason='budget' after source becomes
    # local_only preserves retry_pending and budget reason_code without blocking other external intakes.
    root2 = tmp_path / 'recover_budget'
    src_budget = docx(root2 / 'BudgetBook' / 'book.docx', [('Heading1', 'Ch 1'), 'Budget recovery text.'])
    src_other = docx(root2 / 'OtherBook' / 'book.docx', [('Heading1', 'Ch 1'), 'Other open book text.'])
    lib2 = Library(root2)
    accept_budget(lib2)
    job_budget = lib2.intake(src_budget.parent, review_metadata=True)
    assert intake.run_next(lib2) is True  # _index
    assert intake.run_next(lib2) is True  # _semantic (disabled)

    jb_path = lib2.state / 'intakes' / (job_budget['id'] + '.json')
    jb = read_json(jb_path)
    wid_b = jb['work_ids'][0]
    ctx_b = lib2.review_context(wid_b)
    wt_b = next(t for t in jb['targets'] if t['scope'] == 'work')
    wt_b.update(
        status='generated',
        continuation_pending=False,
        attempts=1,
        attempt_id='intake_attempt_budget_saved',
        generation_id='intake_attempt_budget_saved',
        revision=ctx_b['revision'],
        coverage={'complete': True},
    )
    saved_budget_result = {
        'status': 'partial',
        'failure_reason': 'budget',
        'suggestions': [],
        'unresolved': [{'field': 'bibliography.publisher', 'reason': 'Stopped at spending limit.'}],
        'assessments': [],
        'model': review_ai.MODEL,
    }
    res_b_path = intake._result_path(lib2, jb, wt_b)
    wt_b['result_file'] = str(res_b_path.relative_to(lib2.state))
    review_jobs.begin_generation(lib2, wid_b, ctx_b['revision'], 'intake_attempt_budget_saved')
    atomic_json(res_b_path, saved_budget_result)
    atomic_json(jb_path, jb)

    # Mark source local_only BEFORE recovering the saved budget failure.
    lib2.set_ai_permission(wid_b, 'local_only', reason='Restricted before recovery.', origin='institutional_license')
    assert intake.run_next(lib2) is True  # recovers saved generated result

    recovered = read_json(jb_path)
    rec_target = next(t for t in recovered['targets'] if t['id'] == wt_b['id'])
    assert rec_target['status'] == 'retry_pending'
    assert recovered['status'] == 'paused'
    assert recovered['reason_code'] == 'budget'

    # Local-only paused budget job must NOT block another external intake.
    job_other = lib2.intake(src_other.parent, review_metadata=True)
    assert 'paid_blocked_by' not in lib2.intake_status(job_other['id'])

    # After restoring permission with confirmation, explicit Request Review requeues retry_pending.
    lib2.set_ai_permission(
        wid_b,
        'external_allowed',
        reason='Permission restored.',
        origin='user_choice',
        confirm_less_restrictive=True,
    )
    rearmed = lib2.review_intake(job_budget['id'])
    assert next(t for t in rearmed['targets'] if t['id'] == wt_b['id'])['status'] == 'queued'


def test_exact_sync_continues_with_repair_warning_when_permission_lock_unusable(tmp_path, monkeypatch):
    lib, open_id, _, _, _ = two_book_library(tmp_path / 'lock_unusable')
    open_file_path = Path(next(rec['path'] for rec in lib._catalog()['files'].values() if rec['work_id'] == open_id))
    assert lib.ai_permission(open_id)['allows_external_ai'] is True

    # Seed a newly discovered licensed acquisition for the existing open work.
    (lib.state / 'acquisitions').mkdir(parents=True, exist_ok=True)
    atomic_json(
        lib.state / 'acquisitions' / 'acq_lock_fail_licensed.json',
        {
            'schema_version': 1,
            'id': 'acq_lock_fail_licensed',
            'folder': str(open_file_path.parent),
            'provider': 'university_library',
            'provider_id': 'lock-fail-1',
            'source_label': 'University Library e-resource',
            'metadata': {'title': 'Open Public Domain Volume'},
            'files': [{'path': str(open_file_path), 'sequence': 0}],
            'provenance': {'institutional_license': True},
            'inspection_evidence': [],
            'discrepancies': [],
        },
    )

    # Make the permission lock directory unusable (ordinary file instead of directory).
    lock_dir = lib.state / 'permission-locks'
    if lock_dir.is_dir():
        for child in lock_dir.iterdir():
            child.unlink()
        lock_dir.rmdir()
    lock_dir.write_text('not-a-directory', encoding='utf-8')

    # Exact sync must succeed, emit an ai_permission_bind repair warning, preserve exact search,
    # and keep external AI processing fail-closed blocked for the work.
    result = lib.sync(semantic=False)
    warnings = result.get('warnings', [])
    assert any(w.get('kind') == 'ai_permission_bind' and w.get('work_id') == open_id for w in warnings)
    assert lib.search('OPEN_PUBLIC_CANARY_1001', engine='exact')['direct']
    assert lib.ai_permission(open_id)['is_local_only'] is True
    with pytest.raises(ExternalAIProhibitedError):
        ai_permissions.require_external_ai_allowed(lib, open_id, operation='semantic indexing')
    with pytest.raises(ExternalAIProhibitedError):
        with ai_permissions.external_ai_dispatch_guard(lib.state, work_ids=[open_id], operation='semantic indexing'):
            pass

    # Safety check: if a lock failure occurs for a work that would NOT remain local_only,
    # exact sync must re-raise rather than silently bypassing the lock.
    lib2, open_id2, _, _, _ = two_book_library(tmp_path / 'lock_unsafe_rerun')
    open_file_path2 = Path(next(rec['path'] for rec in lib2._catalog()['files'].values() if rec['work_id'] == open_id2))
    (lib2.state / 'acquisitions').mkdir(parents=True, exist_ok=True)
    atomic_json(
        lib2.state / 'acquisitions' / 'acq_unrestricted_new.json',
        {
            'schema_version': 1,
            'id': 'acq_unrestricted_new',
            'folder': str(open_file_path2.parent),
            'provider': 'publisher',
            'provider_id': 'unrestricted-1',
            'source_label': 'Publisher',
            'metadata': {'title': 'Open Public Domain Volume'},
            'files': [{'path': str(open_file_path2), 'sequence': 0}],
            'provenance': {},
            'inspection_evidence': [],
            'discrepancies': [],
        },
    )
    monkeypatch.setattr(ai_permissions, 'restrictive_bind_work_ids', lambda *_a, **_kw: [open_id2])
    lock_dir2 = lib2.state / 'permission-locks'
    if lock_dir2.is_dir():
        for child in lock_dir2.iterdir():
            child.unlink()
        lock_dir2.rmdir()
    lock_dir2.write_text('not-a-directory', encoding='utf-8')
    with pytest.raises((OSError, ValueError)):
        lib2.sync(semantic=False)


def test_pre_index_licensed_or_newer_local_acquisition_and_malformed_monolithic_work_ids(tmp_path, monkeypatch):
    # 1. Pre-index unrecorded licensed acquisition linked via existing_work_ids to an explicit
    # external_allowed work must fail closed as local_only and require confirmation to loosen.
    lib, open_id, _, _, _ = two_book_library(tmp_path / 'pre_index_licensed')
    lib.set_ai_permission(
        open_id,
        'external_allowed',
        reason='Explicitly allowed work.',
        origin='user_choice',
        confirm_less_restrictive=True,
    )
    (lib.state / 'acquisitions').mkdir(parents=True, exist_ok=True)
    atomic_json(
        lib.state / 'acquisitions' / 'acq_preindex_licensed.json',
        {
            'schema_version': 1,
            'id': 'acq_preindex_licensed',
            'provider': 'university_library',
            'provider_id': 'preindex-lic-1',
            'existing_work_ids': [open_id],
            'provenance': {'institutional_license': True},
        },
    )
    lic_perm = ai_permissions.acquisition_permission(lib, 'acq_preindex_licensed')
    assert lic_perm['is_local_only'] is True
    assert lic_perm['origin'] == 'institutional_license'
    with pytest.raises(PermissionConfirmationRequiredError):
        ai_permissions.set_acquisition_permission(
            lib,
            'acq_preindex_licensed',
            'external_allowed',
            reason='Attempting to loosen without confirmation.',
            origin='user_choice',
            confirm_less_restrictive=False,
        )

    # 2. Pre-index acquisition whose stored local_only version exceeds the covering work record's
    # external_allowed version must remain local_only and require confirmation to loosen.
    atomic_json(
        lib.state / 'acquisitions' / 'acq_newer_local.json',
        {
            'schema_version': 1,
            'id': 'acq_newer_local',
            'provider': 'publisher',
            'provider_id': 'newer-local-1',
            'existing_work_ids': [open_id],
            'provenance': {},
        },
    )
    atomic_json(
        lib.state / 'ai-permissions.json',
        {
            'schema_version': 1,
            'works': {
                open_id: {
                    'permission': 'external_allowed',
                    'reason': 'Older work allow.',
                    'origin': 'user_choice',
                    'version': 2,
                    'confirmed_less_restrictive': True,
                    'covered_acquisition_ids': ['acq_newer_local'],
                },
            },
            'acquisitions': {
                'acq_newer_local': {
                    'permission': 'local_only',
                    'reason': 'Newer restriction on copy.',
                    'origin': 'institutional_license',
                    'version': 5,
                    'confirmed_less_restrictive': False,
                },
            },
        },
    )
    newer_perm = ai_permissions.acquisition_permission(lib, 'acq_newer_local')
    assert newer_perm['is_local_only'] is True
    assert newer_perm['version'] == 5
    with pytest.raises(PermissionConfirmationRequiredError):
        ai_permissions.set_acquisition_permission(
            lib,
            'acq_newer_local',
            'external_allowed',
            reason='Attempting to loosen newer local_only without confirmation.',
            origin='user_choice',
            confirm_less_restrictive=False,
        )

    # 3. Monolithic search treats empty or malformed info['work_ids'] conservatively:
    # (a) empty work_ids with windows > 0 does not short-circuit and drop open hits;
    # (b) malformed work_ids containing None keeps expanded distance-sorted search so the nearer hit wins.
    import usearch.index as usearch_index

    lib2, open_id2, restricted_id2, _, _ = two_book_library(tmp_path / 'mono_malformed_wids')
    accept_budget(lib2)
    semantic_library.configure_engine(lib2, 'openai', approval_evidence='Synthetic OpenAI approval')
    assert lib2.ai_permission(restricted_id2)['is_local_only'] is True

    sem_root = semantic_library._root(lib2)
    sem_root.mkdir(parents=True, exist_ok=True)
    (sem_root / 'mono_bad.usearch').write_bytes(b'fake')
    windows_path = sem_root / 'mono_bad.sqlite3'
    with open_sqlite(windows_path) as conn:
        conn.execute('CREATE TABLE windows (ordinal INTEGER PRIMARY KEY, passage_id TEXT, work_id TEXT, id TEXT, char_start INTEGER, char_end INTEGER)')
        conn.execute('INSERT INTO windows VALUES (0, ?, ?, "w0", 0, 50)', ('r_p0', restricted_id2))
        conn.execute('INSERT INTO windows VALUES (1, ?, ?, "w1", 0, 50)', ('open_far', open_id2))
        conn.execute('INSERT INTO windows VALUES (2, ?, ?, "w2", 0, 50)', ('open_near', open_id2))
        conn.commit()

    monkeypatch.setattr(lib2, 'read', lambda pid, **_kw: {'passage_id': pid})
    monkeypatch.setattr(semantic_library, '_query_vector', lambda *_a, **_kw: [0.1] * semantic.OPENAI_DIMENSIONS)

    class ConservativeIndex:
        ndim = semantic.OPENAI_DIMENSIONS

        def __len__(self):
            return 3

        def search(self, _vec, k, exact=False):
            return [
                SimpleNamespace(key=0, distance=0.05),
                SimpleNamespace(key=1, distance=0.50),
                SimpleNamespace(key=2, distance=0.10),
            ]

        def reset(self):
            pass

    monkeypatch.setattr(usearch_index.Index, 'restore', staticmethod(lambda *_a, **_kw: ConservativeIndex()))

    for bad_work_ids in ([], [open_id2, None], [open_id2, '']):
        info = {
            'generation': 'gen_mono_bad',
            'engine': 'openai',
            'config': {'engine': 'openai', 'model': semantic.OPENAI_MODEL, 'dimensions': semantic.OPENAI_DIMENSIONS},
            'windows': 3,
            'work_ids': bad_work_ids,
            'index_file': 'mono_bad.usearch',
            'windows_file': 'mono_bad.sqlite3',
            'scope': 'whole library',
        }
        monkeypatch.setattr(semantic_library, '_current', lambda _lib, _info=info: _info)
        hits = semantic_library._search(lib2, 'synthetic query', limit=1)
        assert [h['passage_id'] for h in hits] == ['open_near']
        assert hits[0]['distance'] == pytest.approx(0.10)


def test_exact_sync_builds_acquisition_lookup_once_across_multiple_bindings(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    f1 = docx(root / 'Vol1' / 'v1.docx', [('Heading1', 'Ch 1'), 'Volume one text.'])
    f2 = docx(root / 'Vol2' / 'v2.docx', [('Heading1', 'Ch 1'), 'Volume two text.'])
    f3 = docx(root / 'Vol3' / 'v3.docx', [('Heading1', 'Ch 1'), 'Volume three text.'])
    lib = Library(root)
    lib.sync(semantic=False)
    cat = lib._catalog()
    by_path = {rec['path']: rec['work_id'] for rec in cat['files'].values()}

    (lib.state / 'acquisitions').mkdir(parents=True, exist_ok=True)
    for idx, (fp, licensed) in enumerate([(f1, True), (f2, False), (f3, True)], start=1):
        atomic_json(
            lib.state / 'acquisitions' / f'acq_batch_{idx}.json',
            {
                'schema_version': 1,
                'id': f'acq_batch_{idx}',
                'folder': str(fp.parent),
                'provider': 'university_library' if licensed else 'publisher',
                'provider_id': f'batch-{idx}',
                'source_label': 'University Library e-resource' if licensed else 'Publisher',
                'metadata': {'title': f'Volume {idx}'},
                'files': [{'path': str(fp), 'sequence': 0}],
                'provenance': {'institutional_license': True} if licensed else {},
                'inspection_evidence': [],
                'discrepancies': [],
            },
        )
    # Also add a second licensed acquisition on f1 to confirm sequential binds on the same work
    # still observe fresh store versions written by earlier binds in the same sync.
    atomic_json(
        lib.state / 'acquisitions' / 'acq_batch_1b.json',
        {
            'schema_version': 1,
            'id': 'acq_batch_1b',
            'folder': str(f1.parent),
            'provider': 'university_library',
            'provider_id': 'batch-1b',
            'source_label': 'University Library e-resource',
            'metadata': {'title': 'Volume 1'},
            'files': [{'path': str(f1), 'sequence': 0}],
            'provenance': {'institutional_license': True},
            'inspection_evidence': [],
            'discrepancies': [],
        },
    )

    # First sync binds the new acquisitions; spy on an unchanged follow-up sync where all bindings run.
    lib.sync(semantic=False)
    seen_maps: list[object] = []
    seen_stores: list[object] = []
    store_reads = 0
    per_work_scans = 0
    real_bind = ai_permissions.bind_acquisition_to_work
    real_for_work = ai_permissions._catalog_acquisitions_for_work
    real_read_store = ai_permissions._read_store

    def spy_bind(*args, **kwargs):
        seen_maps.append(kwargs.get('acquisitions_by_work'))
        seen_stores.append(kwargs.get('store'))
        return real_bind(*args, **kwargs)

    def spy_for_work(catalog_arg, work_id):
        nonlocal per_work_scans
        per_work_scans += 1
        return real_for_work(catalog_arg, work_id)

    def spy_read_store(state):
        nonlocal store_reads
        store_reads += 1
        return real_read_store(state)

    monkeypatch.setattr(ai_permissions, 'bind_acquisition_to_work', spy_bind)
    monkeypatch.setattr(ai_permissions, '_catalog_acquisitions_for_work', spy_for_work)
    monkeypatch.setattr(ai_permissions, '_read_store', spy_read_store)
    res = lib.sync(semantic=False)
    assert res['changed'] is False
    assert len(seen_maps) >= 4
    assert all(isinstance(m, dict) and m is seen_maps[0] for m in seen_maps)
    assert all(isinstance(s, dict) and s is seen_stores[0] for s in seen_stores)
    # One store read for the entire binding batch (plus at most one in refresh_acquisition_statuses).
    assert store_reads <= 2
    assert per_work_scans == 0
    assert lib.ai_permission(by_path[str(f1)])['is_local_only'] is True
    assert lib.ai_permission(by_path[str(f2)])['allows_external_ai'] is True
    assert lib.ai_permission(by_path[str(f3)])['is_local_only'] is True

    # Confirm that reusing a single acquisitions_by_work map and store across sequential binds on the
    # same work makes the first bind's persisted work record visible to the second bind (covering both).
    from book_library.storage import writer as state_writer
    monkeypatch.setattr(ai_permissions, 'bind_acquisition_to_work', real_bind)
    monkeypatch.setattr(ai_permissions, '_catalog_acquisitions_for_work', real_for_work)
    monkeypatch.setattr(ai_permissions, '_read_store', real_read_store)
    w2 = by_path[str(f2)]
    cat2 = lib._catalog()
    cat2['acquisitions']['acq_seq_a'] = {
        'id': 'acq_seq_a',
        'work_id': w2,
        'provider': 'publisher',
        'provider_id': 'seq-a',
        'record': {'title': 'Volume 2'},
    }
    cat2['acquisitions']['acq_seq_b'] = {
        'id': 'acq_seq_b',
        'work_id': w2,
        'provider': 'university_library',
        'provider_id': 'seq-b',
        'record': {'title': 'Volume 2', 'provenance': {'institutional_license': True}},
    }
    atomic_json(lib.state / 'catalog.json', cat2)
    atomic_json(
        lib.state / 'ai-permissions.json',
        {
            'schema_version': 1,
            'works': {},
            'acquisitions': {
                'acq_seq_a': {
                    'permission': 'external_allowed',
                    'reason': 'Earlier bind.',
                    'origin': 'user_choice',
                    'version': 2,
                    'confirmed_less_restrictive': True,
                },
            },
        },
    )
    shared_map = ai_permissions._acquisitions_by_work(cat2)
    with ai_permissions.permission_write_guard(lib.state, [w2]):
        with state_writer(lib.state):
            shared_store = ai_permissions._read_store(lib.state)
            first_bound = real_bind(
                lib,
                'acq_seq_a',
                w2,
                catalog=cat2,
                acquisitions_by_work=shared_map,
                store=shared_store,
                locked=True,
            )
            assert first_bound is not None and first_bound['version'] == 2
            second_bound = real_bind(
                lib,
                'acq_seq_b',
                w2,
                acquisition_record=cat2['acquisitions']['acq_seq_b'],
                catalog=cat2,
                acquisitions_by_work=shared_map,
                store=shared_store,
                locked=True,
            )
            assert second_bound is not None and second_bound['is_local_only'] is True and second_bound['version'] == 3
    saved_work = read_json(lib.state / 'ai-permissions.json')['works'][w2]
    assert saved_work['permission'] == 'local_only'
    assert saved_work['version'] == 3
    assert saved_work['covered_acquisition_ids'] == ['acq_seq_a', 'acq_seq_b']

    # If a bind write fails after replacing ai-permissions.json (e.g. during history flush),
    # exact sync invalidates its cached store view and reloads fresh disk state for later bindings.
    lib_fail, open_a, _, _, _ = two_book_library(tmp_path / 'sync_reload_on_err')
    extra_file = docx(lib_fail.root / 'ExtraVol' / 'extra.docx', [('Heading1', 'Ch 1'), 'Extra volume prose.'])
    lib_fail.sync(semantic=False)
    cat_f = lib_fail._catalog()
    open_a_path = Path(next(rec['path'] for rec in cat_f['files'].values() if rec['work_id'] == open_a))
    extra_wid = next(rec['work_id'] for rec in cat_f['files'].values() if rec['path'] == str(extra_file))
    (lib_fail.state / 'acquisitions').mkdir(parents=True, exist_ok=True)
    atomic_json(
        lib_fail.state / 'acquisitions' / 'acq_fail_1.json',
        {
            'schema_version': 1,
            'id': 'acq_fail_1',
            'folder': str(open_a_path.parent),
            'provider': 'university_library',
            'provider_id': 'fail-1',
            'source_label': 'University Library e-resource',
            'metadata': {'title': 'Open Public Domain Volume'},
            'files': [{'path': str(open_a_path), 'sequence': 0}],
            'provenance': {'institutional_license': True},
            'inspection_evidence': [],
            'discrepancies': [],
        },
    )
    atomic_json(
        lib_fail.state / 'acquisitions' / 'acq_fail_2.json',
        {
            'schema_version': 1,
            'id': 'acq_fail_2',
            'folder': str(extra_file.parent),
            'provider': 'university_library',
            'provider_id': 'fail-2',
            'source_label': 'University Library e-resource',
            'metadata': {'title': 'Extra Vol'},
            'files': [{'path': str(extra_file), 'sequence': 0}],
            'provenance': {'institutional_license': True},
            'inspection_evidence': [],
            'discrepancies': [],
        },
    )
    real_write_store = ai_permissions._write_store
    fail_once = {'armed': True}

    def fail_after_store_replace(state, store_arg):
        real_write_store(state, store_arg)
        if fail_once['armed']:
            fail_once['armed'] = False
            raise OSError('synthetic post-replace fsync failure')

    seen_reload_stores: list[object] = []

    def spy_reload_bind(*args, **kwargs):
        seen_reload_stores.append(kwargs.get('store'))
        return real_bind(*args, **kwargs)

    monkeypatch.setattr(ai_permissions, '_write_store', fail_after_store_replace)
    monkeypatch.setattr(ai_permissions, 'bind_acquisition_to_work', spy_reload_bind)
    sync_res = lib_fail.sync(semantic=False)
    assert any(w.get('kind') == 'ai_permission_bind' for w in sync_res.get('warnings', []))
    assert len(seen_reload_stores) >= 2
    assert seen_reload_stores[0] is not None and seen_reload_stores[1] is not None
    assert seen_reload_stores[1] is not seen_reload_stores[0]
    saved_after_reload = read_json(lib_fail.state / 'ai-permissions.json')
    assert saved_after_reload['works'][open_a]['permission'] == 'local_only'
    assert saved_after_reload['works'][extra_wid]['permission'] == 'local_only'
    assert 'pending_history' not in saved_after_reload

    # Pre-write failure: if Bind #1 raises BEFORE writing ai-permissions.json, invalidating
    # perm_store ensures Bind #2 reloads clean disk state and does NOT commit Bind #1's
    # failed in-memory mutation.
    monkeypatch.setattr(ai_permissions, '_write_store', real_write_store)
    monkeypatch.setattr(ai_permissions, 'bind_acquisition_to_work', real_bind)
    lib_pre, open_p, _, _, _ = two_book_library(tmp_path / 'sync_pre_write_err')
    extra_p = docx(lib_pre.root / 'ExtraPre' / 'extra_pre.docx', [('Heading1', 'Ch 1'), 'Extra pre-write prose.'])
    lib_pre.sync(semantic=False)
    cat_p = lib_pre._catalog()
    open_p_path = Path(next(rec['path'] for rec in cat_p['files'].values() if rec['work_id'] == open_p))
    extra_p_wid = next(rec['work_id'] for rec in cat_p['files'].values() if rec['path'] == str(extra_p))
    (lib_pre.state / 'acquisitions').mkdir(parents=True, exist_ok=True)
    atomic_json(
        lib_pre.state / 'acquisitions' / 'acq_pre_1.json',
        {
            'schema_version': 1,
            'id': 'acq_pre_1',
            'folder': str(open_p_path.parent),
            'provider': 'university_library',
            'provider_id': 'pre-1',
            'source_label': 'University Library e-resource',
            'metadata': {'title': 'Open Public Domain Volume'},
            'files': [{'path': str(open_p_path), 'sequence': 0}],
            'provenance': {'institutional_license': True},
            'inspection_evidence': [],
            'discrepancies': [],
        },
    )
    atomic_json(
        lib_pre.state / 'acquisitions' / 'acq_pre_2.json',
        {
            'schema_version': 1,
            'id': 'acq_pre_2',
            'folder': str(extra_p.parent),
            'provider': 'university_library',
            'provider_id': 'pre-2',
            'source_label': 'University Library e-resource',
            'metadata': {'title': 'Extra Pre'},
            'files': [{'path': str(extra_p), 'sequence': 0}],
            'provenance': {'institutional_license': True},
            'inspection_evidence': [],
            'discrepancies': [],
        },
    )
    seen_pre_stores: list[object] = []
    pre_fail_once = {'armed': True}

    def fail_before_first_write(state, store_arg):
        if pre_fail_once['armed']:
            pre_fail_once['armed'] = False
            raise OSError('synthetic pre-write failure')
        return real_write_store(state, store_arg)

    def spy_pre_bind(*args, **kwargs):
        seen_pre_stores.append((args[2], kwargs.get('store')))
        return real_bind(*args, **kwargs)

    monkeypatch.setattr(ai_permissions, '_write_store', fail_before_first_write)
    monkeypatch.setattr(ai_permissions, 'bind_acquisition_to_work', spy_pre_bind)
    pre_res = lib_pre.sync(semantic=False)
    assert any(w.get('kind') == 'ai_permission_bind' for w in pre_res.get('warnings', []))
    assert len(seen_pre_stores) >= 2
    failed_wid = seen_pre_stores[0][0]
    succeeded_wid = seen_pre_stores[1][0]
    assert failed_wid != succeeded_wid
    assert seen_pre_stores[1][1] is not seen_pre_stores[0][1]
    saved_pre = read_json(lib_pre.state / 'ai-permissions.json')
    assert failed_wid not in saved_pre['works']
    assert saved_pre['works'][succeeded_wid]['permission'] == 'local_only'


def test_semantic_engine_flip_from_local_to_openai_enforces_paid_blocker_before_batch(tmp_path, monkeypatch):
    root = tmp_path / 'engine_flip'
    src_a = docx(root / 'BlockerVol' / 'a.docx', [('Heading1', 'Chapter 1'), 'Blocker volume prose.'])
    src_b = docx(root / 'TargetVol' / 'b.docx', [('Heading1', 'Chapter 1'), 'Target volume prose for engine flip check.'])
    lib = Library(root)
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'local', approval_evidence='Initial local engine')

    job_a = lib.intake(src_a.parent, review_metadata=True)
    assert intake.run_next(lib) is True  # _index A
    job_a_path = lib.state / 'intakes' / (job_a['id'] + '.json')
    stored_a = read_json(job_a_path)
    stored_a.update(status='paused', stage='reviewing', reason_code='budget', reason='Monthly limit reached.')
    stored_a['readiness']['semantic'] = 'ready'
    stored_a['readiness']['metadata_review'] = 'pending'
    atomic_json(job_a_path, stored_a)

    job_b = lib.intake(src_b.parent, review_metadata=False)
    assert intake.run_next(lib) is True  # _index B

    openai_calls: list[list[str]] = []

    def fail_embed_openai(*args, **kwargs):
        openai_calls.append(list(args))
        raise AssertionError('OpenAI batch must not dispatch while another intake is a paid blocker.')

    monkeypatch.setattr(semantic, 'api_key', lambda _state: 'synthetic-key-never-sent')
    monkeypatch.setattr(semantic, 'embed_openai', fail_embed_openai)

    continue_engines: list[str | None] = []
    may_continue_calls: list[tuple[bool, str, bool]] = []
    real_continue_build = semantic_library._continue_build
    real_may_continue = intake._may_continue

    def spy_continue_build(should_continue, *, engine=None):
        continue_engines.append(engine)
        return real_continue_build(should_continue, engine=engine)

    def spy_may_continue(lib_arg, intake_id, *, external_provider=True, stage='review'):
        res = real_may_continue(lib_arg, intake_id, external_provider=external_provider, stage=stage)
        may_continue_calls.append((external_provider, stage, res))
        return res

    monkeypatch.setattr(semantic_library, '_continue_build', spy_continue_build)
    monkeypatch.setattr(intake, '_may_continue', spy_may_continue)

    real_build_index = semantic_library.build_index
    flipped = {'done': False}

    def flip_then_build(lib_arg, **kwargs):
        # Simulate the engine switching local -> openai after _semantic read settings
        # and before build_index selects its engine and dispatches batches.
        if not flipped['done']:
            flipped['done'] = True
            semantic_library.configure_engine(lib_arg, 'openai', approval_evidence='Switched mid-stage to OpenAI')
        return real_build_index(lib_arg, **kwargs)

    monkeypatch.setattr(semantic_library, 'build_index', flip_then_build)

    intake._semantic(lib, job_b['id'])
    assert flipped['done'] is True
    assert continue_engines == ['openai']
    assert may_continue_calls == [(True, 'semantic', False)]
    assert openai_calls == []
    after_b = read_json(lib.state / 'intakes' / (job_b['id'] + '.json'))
    assert after_b['stage'] == 'semantic'
    assert after_b['readiness']['semantic'] == 'pending'
    assert after_b['status'] == 'paused'
    assert after_b['reason_code'] == 'user'

    # Positive control (no blocker): clear Intake A's paid blocker, switch back to local before _semantic,
    # flip local -> openai inside build_index, and verify the continuation callback returns True and
    # reaches the fake OpenAI embedder to publish semantic readiness.
    stored_a_done = read_json(job_a_path)
    stored_a_done.update(status='complete', stage='complete', reason='', reason_code=None)
    stored_a_done['readiness']['metadata_review'] = 'complete'
    atomic_json(job_a_path, stored_a_done)

    recorded_control = fake_openai_embeddings(monkeypatch)
    semantic_library.configure_engine(lib, 'local', approval_evidence='Reset to local for control')
    lib.resume_intake(job_b['id'])
    continue_engines.clear()
    may_continue_calls.clear()
    flipped['done'] = False
    intake._semantic(lib, job_b['id'])
    assert flipped['done'] is True
    assert continue_engines == ['openai']
    assert may_continue_calls == [(True, 'semantic', True)]
    assert len(recorded_control) >= 1
    after_control = read_json(lib.state / 'intakes' / (job_b['id'] + '.json'))
    assert after_control['readiness']['semantic'] == 'ready'
    assert after_control['stage'] == 'reviewing'

    # Case 2: Inverse flip (openai -> local) where the book is marked local_only and user pauses mid-build;
    # SemanticPaused under the local engine must keep semantic pending at stage='semantic' rather than
    # falsely skipping local semantic indexing via the earlier openai snapshot.
    root2 = tmp_path / 'engine_flip_to_local'
    src_c = docx(root2 / 'LocalFlipVol' / 'c.docx', [('Heading1', 'Chapter 1'), 'Local flip volume prose.'])
    lib2 = Library(root2)
    accept_budget(lib2)
    semantic_library.configure_engine(lib2, 'openai', approval_evidence='Initial OpenAI engine')
    job_c = lib2.intake(src_c.parent, review_metadata=False)
    assert intake.run_next(lib2) is True  # _index C
    work_c = read_json(lib2.state / 'intakes' / (job_c['id'] + '.json'))['work_ids'][0]

    def flip_to_local_and_pause(lib_arg, *, should_continue=None, **_kwargs):
        semantic_library.configure_engine(lib_arg, 'local', approval_evidence='Switched to local engine')
        lib_arg.set_ai_permission(work_c, 'local_only', reason='Marked local mid-build.', origin='user_choice')
        lib_arg.pause_intake(job_c['id'])
        semantic_library._continue_build(should_continue, engine='local')

    monkeypatch.setattr(semantic_library, 'build_index', flip_to_local_and_pause)
    intake._semantic(lib2, job_c['id'])
    after_c = read_json(lib2.state / 'intakes' / (job_c['id'] + '.json'))
    assert after_c['stage'] == 'semantic'
    assert after_c['readiness']['semantic'] == 'pending'
    assert after_c['status'] == 'paused'


def test_unreadable_acquisition_pauses_saved_review_continuation_without_looping(tmp_path, monkeypatch):
    import copy
    import hashlib

    root = tmp_path / 'unreadable_acq_loop'
    src = docx(
        root / 'UnreadableAcq' / 'book.docx',
        [('Heading1', 'Publication'), 'Published by Example Press. ISBN 978-0-12-345678-9.', ('Heading1', 'Ch 1'), 'Substantive chapter prose.'],
    )
    lib = Library(root)
    accept_budget(lib)
    job = lib.intake(src.parent, review_metadata=True)
    assert intake.run_next(lib) is True  # _index
    assert intake.run_next(lib) is True  # _semantic (disabled)

    job_path = lib.state / 'intakes' / (job['id'] + '.json')
    stored = read_json(job_path)
    work_id = stored['work_ids'][0]
    ctx = lib.review_context(work_id)
    local_req, _ = review_ai._local_request(ctx)
    local_fp = hashlib.sha256(json.dumps(local_req, sort_keys=True, separators=(',', ':')).encode()).hexdigest()

    cached_local_response = {
        'model': review_ai.MODEL,
        'service_tier': 'default',
        'status': 'completed',
        'output': [{
            'type': 'message',
            'content': [{
                'type': 'output_text',
                'text': json.dumps({
                    'suggestions': [],
                    'assessments': [],
                    'unresolved': [{'field': 'bibliography.publisher', 'reason': 'Needs external verification.'}],
                }),
            }],
        }],
    }
    checkpoint = {
        'version': 1,
        'revision': ctx['revision'],
        'allow_external': True,
        'model': review_ai.MODEL,
        'prompt_version': review_ai.PROMPT_VERSION,
        'responses': {'local': cached_local_response},
        'request_fingerprints': {'local': local_fp},
        'elapsed_seconds': 0,
        'in_flight': None,
        'reservations': [],
    }
    work_target = next(t for t in stored['targets'] if t['scope'] == 'work')
    for t in stored['targets']:
        if t['id'] != work_target['id']:
            t['status'] = 'not_requested'
    work_target.update(
        status='generated',
        continuation_pending=True,
        attempts=1,
        attempt_id='intake_attempt_unreadable_acq',
        generation_id='intake_attempt_unreadable_acq',
        revision=ctx['revision'],
        coverage={'complete': True},
    )
    paused_result = {
        'status': 'partial',
        'failure_reason': 'paused',
        'suggestions': [],
        'unresolved': [],
        'assessments': [],
        'model': review_ai.MODEL,
    }
    result_path = intake._result_path(lib, stored, work_target)
    work_target['result_file'] = str(result_path.relative_to(lib.state))
    cp_path = intake._checkpoint_path(lib, stored, work_target)
    atomic_json(result_path, paused_result)
    atomic_json(cp_path, copy.deepcopy(checkpoint))
    atomic_json(job_path, stored)

    # Corrupt ONLY the intake's acquisition file so work_permission(work_id) still allows external AI
    # while _safe_job_permission(lib, job) fails closed to unavailable_permission().
    acq_path = lib.state / 'acquisitions' / (stored['acquisition_id'] + '.json')
    original_acq_text = acq_path.read_text(encoding='utf-8')
    acq_path.write_text('null', encoding='utf-8')

    async def forbid_client(_key):
        pytest.fail('Must not open external provider client while acquisition permission is unreadable.')

    monkeypatch.setattr(review_ai, '_make_client', forbid_client)
    monkeypatch.setattr(review_ai, 'api_key', lambda _state: pytest.fail('Must not read API key while acquisition is unreadable.'))

    # First run_next stops at the uncached external stage and pauses with permission_unavailable.
    assert intake.run_next(lib) is True
    paused_job = read_json(job_path)
    paused_target = next(t for t in paused_job['targets'] if t['id'] == work_target['id'])
    assert paused_job['status'] == 'paused'
    assert paused_job['reason_code'] == 'permission_unavailable'
    assert 'unreadable' in paused_job['reason'].lower()
    assert paused_target['status'] == 'generated'
    assert paused_target['continuation_pending'] is True
    assert cp_path.is_file()
    version_when_paused = paused_job['version']

    # Subsequent run_next MUST NOT reselect or rewrite the job (zero loop).
    assert intake.run_next(lib) is False
    assert read_json(job_path)['version'] == version_when_paused

    # After repairing the acquisition record, explicit Resume re-queues the preserved continuation.
    acq_path.write_text(original_acq_text, encoding='utf-8')
    resumed = lib.resume_intake(job['id'])
    assert resumed['status'] == 'queued'
    resumed_target = next(t for t in resumed['targets'] if t['id'] == work_target['id'])
    assert resumed_target['status'] == 'generated'
    assert resumed_target['continuation_pending'] is True


def test_malformed_semantic_work_ids_and_excluded_lists_do_not_break_exact_search_or_status(tmp_path):
    lib, open_id, restricted_id, _, _ = two_book_library(tmp_path / 'malformed_sem_status')
    # Add a second open book so eligible_works=2; retained coverage_books=2 differs observably from
    # valid ID-based coverage_books=1 when only open_id is listed in work_ids.
    second_open = docx(lib.root / 'SecondOpen' / 'open2.docx', [('Heading1', 'Ch 1'), 'SECOND_OPEN_CANARY_3319'])
    lib.sync(semantic=False)
    open_id_2 = next(rec['work_id'] for rec in lib._catalog()['files'].values() if rec['path'] == str(second_open))

    sem_root = semantic_library._root(lib)
    sem_root.mkdir(parents=True, exist_ok=True)
    atomic_json(
        lib.state / 'semantic.json',
        {
            'state': 'ready',
            'engine': 'openai',
            'full_build_approved': True,
            'coverage_books': 2,
            'windows': 4,
            'generation': 'gen_legacy_bad',
        },
    )

    # Case 1 (disabled): malformed legacy work_ids=[{}] falls back to retained coverage_books=2
    # without raising TypeError, and exact search still returns hits.
    atomic_json(
        sem_root / 'current.json',
        {
            'generation': 'gen_legacy_bad',
            'engine': 'openai',
            'windows': 4,
            'work_ids': [{}],
        },
    )
    st_disabled = semantic_library.status(lib)
    assert st_disabled['enabled'] is False
    assert st_disabled['coverage_books'] == 2
    assert st_disabled['eligible_unindexed_books'] == 0
    assert st_disabled['local_only_skipped_books'] == 1
    assert lib.search('OPEN_PUBLIC_CANARY_1001', engine='exact')['direct']

    # Case 2 (disabled): valid legacy work_ids=[open_id, restricted_id] uses ID-based count (1 != retained 2).
    atomic_json(
        sem_root / 'current.json',
        {
            'generation': 'gen_legacy_good',
            'engine': 'openai',
            'windows': 4,
            'work_ids': [open_id, restricted_id],
        },
    )
    st_valid = semantic_library.status(lib)
    assert st_valid['coverage_books'] == 1
    assert st_valid['eligible_unindexed_books'] == 1

    # Case 3 (disabled): sharded pointer with windows > 0 and empty or empty-key works dict
    # falls back symmetrically to retained coverage_books=2 rather than reporting 0 coverage.
    for bad_works in ({}, {'': {'windows': 4}}):
        atomic_json(
            sem_root / 'current.json',
            {
                'format': semantic_library.GENERATION_FORMAT,
                'generation': 'gen_sharded_bad',
                'engine': 'openai',
                'windows': 4,
                'works': bad_works,
            },
        )
        st_sharded = semantic_library.status(lib)
        assert st_sharded['enabled'] is False
        assert st_sharded['coverage_books'] == 2
        assert st_sharded['eligible_unindexed_books'] == 0
        assert lib.search('OPEN_PUBLIC_CANARY_1001', engine='exact')['direct']

    # Case 4 (enabled): separate valid control, malformed work_ids only, and malformed exclusions only.
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval')
    (sem_root / 'legacy.usearch').write_bytes(b'fake')
    with open_sqlite(sem_root / 'legacy.sqlite3') as conn:
        conn.execute('CREATE TABLE windows (ordinal INTEGER PRIMARY KEY, passage_id TEXT, work_id TEXT, id TEXT, char_start INTEGER, char_end INTEGER)')
        conn.commit()
    base_enabled = {
        'generation': 'gen_legacy_enabled',
        'engine': 'openai',
        'exact_generation': lib._active().get('generation'),
        'windows': 4,
        'index_file': 'legacy.usearch',
        'windows_file': 'legacy.sqlite3',
        'work_ids': [open_id, open_id_2],
        'excluded_local_only_work_ids': [restricted_id],
    }

    # 4a. Valid control reports ready (pending=False).
    atomic_json(sem_root / 'current.json', dict(base_enabled))
    st_ready = semantic_library.status(lib)
    assert st_ready['pending'] is False
    assert st_ready['state'] == 'ready'
    assert st_ready['coverage_books'] == 2

    # 4b. Malformed work_ids ONLY (exclusions valid) flags pending without breaking exact search.
    atomic_json(sem_root / 'current.json', {**base_enabled, 'work_ids': [{}]})
    st_bad_wids = semantic_library.status(lib)
    assert st_bad_wids['pending'] is True
    assert lib.search('OPEN_PUBLIC_CANARY_1001', engine='exact')['direct']

    # 4c. Malformed excluded_local_only_work_ids ONLY (work_ids valid) flags pending without breaking exact search.
    atomic_json(sem_root / 'current.json', {**base_enabled, 'excluded_local_only_work_ids': [{}]})
    st_bad_excl = semantic_library.status(lib)
    assert st_bad_excl['pending'] is True
    assert lib.search('OPEN_PUBLIC_CANARY_1001', engine='exact')['direct']


def test_other_source_becoming_local_only_keeps_eligible_intake_semantic_retryable(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    src_a = docx(root / 'SourceA' / 'a.docx', [('Heading1', 'Ch 1'), 'SOURCE_A_PROSE_4101'])
    src_b = docx(root / 'SourceB' / 'b.docx', [('Heading1', 'Ch 1'), 'SOURCE_B_PROSE_4102'])
    lib = Library(root)
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval')
    monkeypatch.setattr(semantic, 'api_key', lambda _state: 'synthetic-key-never-sent')
    fake_openai_embeddings(monkeypatch)

    # First index and semantically publish Source A into the active OpenAI generation.
    job_a = lib.intake(src_a.parent, review_metadata=False)
    drain(lib)
    wid_a = read_json(lib.state / 'intakes' / (job_a['id'] + '.json'))['work_ids'][0]
    assert wid_a in semantic_library._current(lib).get('works', {})

    # Enqueue eligible Source B and index it.
    job_b = lib.intake(src_b.parent, review_metadata=False)
    assert intake.run_next(lib) is True  # _index B
    jb_path = lib.state / 'intakes' / (job_b['id'] + '.json')
    wid_b = read_json(jb_path)['work_ids'][0]
    assert lib.ai_permission(wid_b)['allows_external_ai'] is True

    # During B's semantic build, flip Source A to local_only right after snapshot planning
    # so publication raises ExternalAIProhibitedError on A while B remains eligible.
    real_embed_batch = semantic_library._embed_batch
    flipped_a = {'done': False}

    def flip_a_mid_build(*args, **kwargs):
        res = real_embed_batch(*args, **kwargs)
        if not flipped_a['done']:
            flipped_a['done'] = True
            lib.set_ai_permission(wid_a, 'local_only', reason='A became restricted mid-build.', origin='institutional_license')
        return res

    monkeypatch.setattr(semantic_library, '_embed_batch', flip_a_mid_build)
    intake._semantic(lib, job_b['id'])
    assert flipped_a['done'] is True

    # B remains eligible -> must stay pending & retryable at stage='semantic', NOT skipped_local_only!
    after_stop = read_json(jb_path)
    assert after_stop['readiness']['semantic'] == 'pending'
    assert after_stop['stage'] == 'semantic'
    assert after_stop['status'] == 'paused'
    assert after_stop['reason_code'] == 'semantic_permission_changed'

    # Resuming B rebuilds from a fresh plan excluding A while retaining B's original source bindings.
    lib.resume_intake(job_b['id'])
    drain(lib)
    after_retry = read_json(jb_path)
    assert after_retry['status'] == 'complete'
    assert after_retry['readiness']['semantic'] == 'ready'
    published = semantic_library._current(lib)
    assert wid_b in published.get('works', {})
    assert wid_a not in published.get('works', {})

    # Contrast: if THIS intake's own work is restricted (raising ExternalAIProhibitedError)
    # and then loosened with confirmation (setting semantic_disarmed_by_permission_change)
    # before the handler runs, it must stay not_requested and advance to reviewing (not paused).
    root2 = tmp_path / 'disarmed_prohibited'
    src_c = docx(root2 / 'DisarmedC' / 'c.docx', [('Heading1', 'Ch 1'), 'SOURCE_C_PROSE_4103'])
    lib2 = Library(root2)
    accept_budget(lib2)
    semantic_library.configure_engine(lib2, 'openai', approval_evidence='Synthetic OpenAI approval')
    job_c = lib2.intake(src_c.parent, review_metadata=False)
    assert intake.run_next(lib2) is True  # _index C
    jc_path = lib2.state / 'intakes' / (job_c['id'] + '.json')
    wid_c = read_json(jc_path)['work_ids'][0]

    def restrict_loosen_and_raise(lib_arg, **_kwargs):
        lib_arg.set_ai_permission(wid_c, 'local_only', reason='Temporarily local.', origin='user_choice')
        lib_arg.set_ai_permission(
            wid_c,
            'external_allowed',
            reason='Restored with confirmation.',
            origin='user_choice',
            confirm_less_restrictive=True,
        )
        raise ExternalAIProhibitedError('Stopped while temporarily local-only.')

    monkeypatch.setattr(semantic_library, 'build_index', restrict_loosen_and_raise)
    intake._semantic(lib2, job_c['id'])
    after_c = read_json(jc_path)
    assert after_c['readiness']['semantic'] == 'not_requested'
    assert after_c['stage'] == 'reviewing'
    assert after_c['status'] != 'paused'
    assert not after_c.get('semantic_retry_required')


def test_snapshot_single_permission_read_allowed_set_unchanged_recheck_and_atomic_rollback(tmp_path, monkeypatch):
    lib, open_id, restricted_id, _, _ = two_book_library(tmp_path / 'sem_hygiene')
    extra_open = docx(lib.root / 'ThirdOpen' / 'open3.docx', [('Heading1', 'Ch 1'), 'THIRD_OPEN_PROSE_7744'])
    lib.sync(semantic=False)
    open_id_2 = next(rec['work_id'] for rec in lib._catalog()['files'].values() if rec['path'] == str(extra_open))
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval')
    monkeypatch.setattr(semantic, 'api_key', lambda _state: 'synthetic-key-never-sent')
    embed_calls = fake_openai_embeddings(monkeypatch)

    # 1. _snapshot_identity reads local_only_work_ids only ONCE and derives restricted_files from that set.
    real_local_only_works = semantic_library.local_only_work_ids
    work_id_reads = 0

    def spy_local_only_works(*args, **kwargs):
        nonlocal work_id_reads
        work_id_reads += 1
        return real_local_only_works(*args, **kwargs)

    monkeypatch.setattr(semantic_library, 'local_only_work_ids', spy_local_only_works)
    monkeypatch.setattr(ai_permissions, 'local_only_work_ids', spy_local_only_works)
    _, _, _, _, _, _, r_works, r_files = semantic_library._snapshot_identity(
        lib,
        {'engine': 'openai', 'model': semantic.OPENAI_MODEL, 'dimensions': semantic.OPENAI_DIMENSIONS},
    )
    assert work_id_reads == 1
    assert restricted_id in r_works
    assert r_files

    # 2. _effective_allowed_files runs once per phase (plan, embed, shard build), NOT once per rebuilt work.
    monkeypatch.setattr(semantic_library, 'local_only_work_ids', real_local_only_works)
    monkeypatch.setattr(ai_permissions, 'local_only_work_ids', real_local_only_works)
    real_effective_allowed = semantic_library._effective_allowed_files
    effective_calls = 0

    def spy_effective_allowed(*args, **kwargs):
        nonlocal effective_calls
        effective_calls += 1
        return real_effective_allowed(*args, **kwargs)

    monkeypatch.setattr(semantic_library, '_effective_allowed_files', spy_effective_allowed)
    gen1 = semantic_library.build_index(lib)
    assert gen1['rebuilt_works'] == 2
    assert effective_calls == 3  # once in planning, once in embedding, once in shard build

    # 3. Unchanged-build acceptance rechecks permission exclusions under writer(lib.state) after _generation_ready.
    # Keep semantic_build_needed() preflight intact and trigger the edit ONLY when build_index() validates
    # its unchanged candidate, so removing the locked recheck inside build_index() fails this test.
    monkeypatch.setattr(semantic_library, '_effective_allowed_files', real_effective_allowed)
    real_gen_ready = semantic_library._generation_ready
    real_build_needed = disk_guard.semantic_build_needed
    unchanged_probe = {
        'in_preflight': False,
        'preflight_result': None,
        'ready_calls': 0,
        'restricted_on_call': None,
    }

    def spy_build_needed(*args, **kwargs):
        unchanged_probe['in_preflight'] = True
        try:
            needed = real_build_needed(*args, **kwargs)
            unchanged_probe['preflight_result'] = needed
            return needed
        finally:
            unchanged_probe['in_preflight'] = False

    def restrict_during_ready(root_arg, current_arg):
        ok = real_gen_ready(root_arg, current_arg)
        unchanged_probe['ready_calls'] += 1
        if ok and not unchanged_probe['in_preflight'] and unchanged_probe['restricted_on_call'] is None:
            unchanged_probe['restricted_on_call'] = unchanged_probe['ready_calls']
            lib.set_ai_permission(
                open_id_2,
                'local_only',
                reason='Restricted during unchanged candidate validation.',
                origin='user_choice',
            )
        return ok

    monkeypatch.setattr(disk_guard, 'semantic_build_needed', spy_build_needed)
    monkeypatch.setattr(semantic_library, '_generation_ready', restrict_during_ready)
    gen2 = semantic_library.build_index(lib)
    assert unchanged_probe['preflight_result'] is False
    assert unchanged_probe['restricted_on_call'] == 2
    assert gen2['changed'] is True
    assert gen2['generation'] != gen1['generation']
    assert open_id_2 not in gen2['works']
    assert open_id in gen2['works']
    assert open_id_2 in gen2['excluded_local_only_work_ids']

    # 4. Rollback computes permission-dependent coverage BEFORE publishing current.json so a malformed
    # permission store leaves the active generation and semantic.json untouched.
    monkeypatch.setattr(disk_guard, 'semantic_build_needed', real_build_needed)
    monkeypatch.setattr(semantic_library, '_generation_ready', real_gen_ready)
    perm_path = lib.state / 'ai-permissions.json'
    original_perm_text = perm_path.read_text(encoding='utf-8')
    sem_before = read_json(lib.state / 'semantic.json')
    perm_path.write_text('null', encoding='utf-8')
    with pytest.raises(ValueError):
        semantic_library.rollback_semantic_generation(lib, gen1['generation'])
    assert semantic_library._current(lib)['generation'] == gen2['generation']
    assert read_json(lib.state / 'semantic.json') == sem_before

    # Restoring a valid permission store allows rollback to switch cleanly to gen1.
    perm_path.write_text(original_perm_text, encoding='utf-8')
    rolled = semantic_library.rollback_semantic_generation(lib, gen1['generation'])
    assert rolled['generation'] == gen1['generation']
    assert semantic_library._current(lib)['generation'] == gen1['generation']
    assert read_json(lib.state / 'semantic.json')['generation'] == gen1['generation']
    submitted_texts = [t for call in embed_calls for t in call['texts']]
    assert any('OPEN_PUBLIC_CANARY_1001' in t for t in submitted_texts)
    assert not any('SECRET_LOCAL_ONLY_CANARY_94721' in t for t in submitted_texts)


def test_semantic_build_needed_and_sync_rebuild_malformed_work_id_metadata(tmp_path, monkeypatch):
    lib, open_id, restricted_id, _, _ = two_book_library(tmp_path / 'malformed_gen_meta')
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval')
    monkeypatch.setattr(semantic, 'api_key', lambda _state: 'synthetic-key-never-sent')
    embed_calls = fake_openai_embeddings(monkeypatch)

    gen1 = semantic_library.build_index(lib)
    assert gen1['changed'] is True
    assert open_id in gen1['works']
    assert gen1['excluded_local_only_work_ids'] == [restricted_id]
    cat = lib._catalog()
    open_fid = next(fid for fid, rec in cat['files'].items() if rec.get('work_id') == open_id)
    restricted_fid = next(fid for fid, rec in cat['files'].items() if rec.get('work_id') == restricted_id)
    assert gen1['excluded_local_only_file_ids'] == [restricted_fid]

    # Control: valid matching sharded metadata preserves the unchanged preflight path.
    assert disk_guard.semantic_build_needed(lib) is False

    # Valid legacy files map (without authorized_files) stays accepted by _generation_authorized_files().
    legacy_valid_only_files = {'files': {open_fid: {'sha256': cat['files'][open_fid]['sha256']}}}
    assert semantic_library._generation_authorized_files(legacy_valid_only_files) == {open_fid}

    # Malformed legacy work_ids=[{}] must NOT raise TypeError in semantic_build_needed(),
    # lib.sync(semantic=True), or build_index(); it must trigger a clean rebuild.
    current_path = lib.state / 'semantic' / 'current.json'
    legacy_gen_id = 'sem_' + 'a' * 20
    malformed_legacy = {
        'generation': legacy_gen_id,
        'engine': 'openai',
        'config': gen1['config'],
        'window_tokenizer': gen1['window_tokenizer'],
        'window_tokenizer_revision': gen1['window_tokenizer_revision'],
        'window_max_tokens': gen1['window_max_tokens'],
        'exact_generation': gen1['exact_generation'],
        'allowed_file_ids': None,
        'excluded_local_only_work_ids': [restricted_id],
        'excluded_local_only_file_ids': [restricted_fid],
        'work_ids': [{}],
        'windows': 1,
    }
    atomic_json(current_path, malformed_legacy)
    assert disk_guard.semantic_build_needed(lib) is True

    sync_result = lib.sync(semantic=True)
    rebuilt_sync = sync_result['semantic']
    assert rebuilt_sync['changed'] is True
    assert rebuilt_sync['generation'] != legacy_gen_id
    assert open_id in rebuilt_sync['works']
    assert restricted_id not in rebuilt_sync['works']
    assert rebuilt_sync['excluded_local_only_work_ids'] == [restricted_id]
    assert rebuilt_sync['excluded_local_only_file_ids'] == [restricted_fid]
    assert disk_guard.semantic_build_needed(lib) is False

    # Malformed excluded_local_only_work_ids=[{}] must also require a rebuild without TypeError.
    malformed_excluded = {**read_json(current_path), 'excluded_local_only_work_ids': [{}]}
    atomic_json(current_path, malformed_excluded)
    assert disk_guard.semantic_build_needed(lib) is True

    rebuilt_direct = semantic_library.build_index(lib)
    assert rebuilt_direct['changed'] is True
    assert rebuilt_direct['generation'] != rebuilt_sync['generation']
    assert open_id in rebuilt_direct['works']
    assert rebuilt_direct['excluded_local_only_work_ids'] == [restricted_id]
    assert disk_guard.semantic_build_needed(lib) is False

    # Malformed authorized_files=[{}], files=[{}], missing files, files missing sha256,
    # or stale/malformed excluded_local_only_file_ids must NOT pass the unchanged shortcut
    # (nor crash _validate_files with KeyError); each triggers a clean rebuild.
    bad_mutations = [
        lambda cur: {**cur, 'authorized_files': [{}]},
        lambda cur: {**cur, 'files': [{}]},
        lambda cur: {k: v for k, v in cur.items() if k != 'files'},
        lambda cur: {**cur, 'files': {open_fid: {}}},
        lambda cur: {**cur, 'authorized_files': {open_fid: {'sha256': ''}}},
        lambda cur: {**cur, 'excluded_local_only_file_ids': [{}]},
        lambda cur: {**cur, 'excluded_local_only_file_ids': [restricted_fid, 'file_stale_0001']},
        lambda cur: {**cur, 'excluded_local_only_file_ids': []},
    ]
    for mutate in bad_mutations:
        cur_before = read_json(current_path)
        prev_gen = cur_before['generation']
        atomic_json(current_path, mutate(cur_before))
        assert disk_guard.semantic_build_needed(lib) is True
        est = semantic_library.estimate_update_disk(lib)
        assert est['estimated_written_bytes'] > 0
        rebuilt_bad = semantic_library.build_index(lib)
        assert rebuilt_bad['changed'] is True
        assert rebuilt_bad['generation'] != prev_gen
        assert isinstance(rebuilt_bad['authorized_files'], dict)
        assert isinstance(rebuilt_bad['files'], dict)
        assert open_id in rebuilt_bad['works']
        assert rebuilt_bad['excluded_local_only_file_ids'] == [restricted_fid]
        assert disk_guard.semantic_build_needed(lib) is False

    submitted_texts = [t for call in embed_calls for t in call['texts']]
    assert any('OPEN_PUBLIC_CANARY_1001' in t for t in submitted_texts)
    assert not any('SECRET_LOCAL_ONLY_CANARY_94721' in t for t in submitted_texts)


def test_merge_intake_scope_recovers_prior_files_when_authorized_files_malformed(tmp_path, monkeypatch):
    lib, work_a, restricted_id, _, _ = two_book_library(tmp_path / 'scoped_repair')
    book_b = docx(
        lib.root / 'SecondOpen' / 'second.docx',
        [('Heading1', 'Ch 1'), 'SECOND_OPEN_CANARY_7788'],
    )
    lib.sync(semantic=False)
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval')
    monkeypatch.setattr(semantic, 'api_key', lambda _state: 'synthetic-key-never-sent')
    embed_calls = fake_openai_embeddings(monkeypatch)

    cat = lib._catalog()
    fid_a = next(fid for fid, rec in cat['files'].items() if rec.get('work_id') == work_a)
    fid_b = next(fid for fid, rec in cat['files'].items() if rec['path'] == str(book_b))
    work_b = cat['files'][fid_b]['work_id']
    sha_a = cat['files'][fid_a]['sha256']
    sha_b = cat['files'][fid_b]['sha256']

    # Build an initial intake-scoped generation containing Book A only.
    gen_a = semantic_library.build_index(
        lib,
        allowed_file_ids=[fid_a],
        source_bindings={fid_a: {'sha256': sha_a}},
    )
    assert work_a in gen_a['works']
    assert work_b not in gen_a['works']
    assert restricted_id not in gen_a['works']

    # Corrupt authorized_files while leaving files intact for Book A, then run a scoped build for Book B.
    current_path = lib.state / 'semantic' / 'current.json'
    corrupted = {**read_json(current_path), 'authorized_files': [{}]}
    atomic_json(current_path, corrupted)
    assert disk_guard.semantic_build_needed(
        lib,
        allowed_file_ids=[fid_b],
        source_bindings={fid_b: {'sha256': sha_b}},
    ) is True

    gen_ab = semantic_library.build_index(
        lib,
        allowed_file_ids=[fid_b],
        source_bindings={fid_b: {'sha256': sha_b}},
    )
    assert gen_ab['changed'] is True
    assert work_a in gen_ab['works']
    assert work_b in gen_ab['works']
    assert fid_a in gen_ab['authorized_files'] and fid_b in gen_ab['authorized_files']
    assert fid_a in gen_ab['files'] and fid_b in gen_ab['files']
    assert restricted_id not in gen_ab['works']

    # Partially malformed authorized_files dict also recovers valid entries from files alongside valid auth entries.
    partial_bad = {**gen_ab, 'authorized_files': {fid_a: {}}}
    merged_partial, _ = semantic_library._merge_intake_scope(
        lib, [fid_b], partial_bad, 'openai', {fid_b: {'sha256': sha_b}}
    )
    assert sorted(merged_partial) == sorted([fid_a, fid_b])

    # Cross-engine and local-only protections still apply during fallback recovery.
    wrong_engine_cur = {**gen_ab, 'engine': 'local', 'authorized_files': [{}]}
    merged_wrong_eng, _ = semantic_library._merge_intake_scope(
        lib, [fid_b], wrong_engine_cur, 'openai', {fid_b: {'sha256': sha_b}}
    )
    assert merged_wrong_eng == [fid_b]

    lib.set_ai_permission(work_a, 'local_only', reason='A became restricted.', origin='institutional_license')
    restricted_fallback_cur = {**gen_ab, 'authorized_files': [{}]}
    merged_restricted, _ = semantic_library._merge_intake_scope(
        lib, [fid_b], restricted_fallback_cur, 'openai', {fid_b: {'sha256': sha_b}}
    )
    assert merged_restricted == [fid_b]

    submitted_texts = [t for call in embed_calls for t in call['texts']]
    assert any('OPEN_PUBLIC_CANARY_1001' in t for t in submitted_texts)
    assert any('SECOND_OPEN_CANARY_7788' in t for t in submitted_texts)
    assert not any('SECRET_LOCAL_ONLY_CANARY_94721' in t for t in submitted_texts)


def test_build_index_prepublish_checks_empty_work_and_exclusion_drift(tmp_path, monkeypatch):
    root = tmp_path / 'empty_work_prepublish'
    p_normal = docx(root / 'NormalVol' / 'normal.docx', [('Heading1', 'Ch 1'), 'NORMAL_PREPUBLISH_PROSE_8801'])
    p_empty = docx(root / 'BlankVol' / 'blank.docx', [])
    p_restricted = docx(root / 'RestrictedVol' / 'restricted.docx', [('Heading1', 'Ch 1'), 'RESTRICTED_PROSE_8802'])
    lib = Library(root)
    lib.sync(semantic=False)
    accept_budget(lib)
    semantic_library.configure_engine(lib, 'openai', approval_evidence='Synthetic OpenAI approval')
    monkeypatch.setattr(semantic, 'api_key', lambda _state: 'synthetic-key-never-sent')
    embed_calls = fake_openai_embeddings(monkeypatch)

    cat = lib._catalog()
    by_name = {Path(rec['path']).name: (fid, rec['work_id']) for fid, rec in cat['files'].items()}
    normal_fid, normal_id = by_name['normal.docx']
    empty_fid, empty_id = by_name['blank.docx']
    _, restricted_id = by_name['restricted.docx']
    assert cat['files'][empty_fid]['state'] == 'ready' and cat['files'][empty_fid]['available']

    lib.set_ai_permission(restricted_id, 'local_only', reason='Initially local-only.', origin='institutional_license')

    # 1. With unchanged permissions, the eligible empty work's ready file stays in authorized_files
    # even though it produces no shard in works.
    gen1 = semantic_library.build_index(lib)
    assert gen1['changed'] is True
    assert normal_id in gen1['works']
    assert empty_id not in gen1['works']
    assert restricted_id not in gen1['works']
    assert normal_fid in gen1['files'] and normal_fid in gen1['authorized_files']
    assert empty_fid not in gen1['files'] and empty_fid in gen1['authorized_files']
    assert gen1['excluded_local_only_work_ids'] == [restricted_id]

    # 2. If the empty work becomes local-only after planning and before publication,
    # build_index refuses to publish stale authorized_files containing empty_fid.
    real_build_shard = semantic_library._build_semantic_shard
    fired = {'restrict_empty': False, 'loosen_restricted': False}

    def restrict_empty_before_publish(*args, **kwargs):
        result = real_build_shard(*args, **kwargs)
        if not fired['restrict_empty']:
            fired['restrict_empty'] = True
            lib.set_ai_permission(
                empty_id,
                'local_only',
                reason='Empty work became local-only before publication.',
                origin='institutional_license',
            )
        return result

    monkeypatch.setattr(semantic_library, '_build_semantic_shard', restrict_empty_before_publish)
    with pytest.raises(ExternalAIProhibitedError):
        semantic_library.build_index(lib, force=True)
    assert fired['restrict_empty'] is True
    assert semantic_library._current(lib)['generation'] == gen1['generation']

    # Retrying after the refusal replans cleanly without empty_fid in authorized_files.
    monkeypatch.setattr(semantic_library, '_build_semantic_shard', real_build_shard)
    gen2 = semantic_library.build_index(lib)
    assert gen2['changed'] is True
    assert gen2['generation'] != gen1['generation']
    assert empty_fid not in gen2['authorized_files']
    assert sorted(gen2['excluded_local_only_work_ids']) == sorted([empty_id, restricted_id])

    # 3. If a previously restricted work becomes external_allowed after planning and before publication,
    # build_index refuses to publish stale exclusions (retryable ValueError, not ExternalAIProhibitedError).
    def loosen_restricted_before_publish(*args, **kwargs):
        result = real_build_shard(*args, **kwargs)
        if not fired['loosen_restricted']:
            fired['loosen_restricted'] = True
            lib.set_ai_permission(
                restricted_id,
                'external_allowed',
                reason='Loosened before publication.',
                origin='user_choice',
                confirm_less_restrictive=True,
            )
        return result

    monkeypatch.setattr(semantic_library, '_build_semantic_shard', loosen_restricted_before_publish)
    with pytest.raises(semantic_library.SemanticPermissionChanged) as exc_info:
        semantic_library.build_index(lib, force=True)
    assert isinstance(exc_info.value, ValueError)
    assert not isinstance(exc_info.value, ExternalAIProhibitedError)
    assert fired['loosen_restricted'] is True
    assert semantic_library._current(lib)['generation'] == gen2['generation']

    # While restricted_id was local-only (including through gen1, gen2, and the aborted build),
    # no request to the external embedder ever contained its canary text.
    pre_loosen_texts = [t for call in embed_calls for t in call['texts']]
    assert any('NORMAL_PREPUBLISH_PROSE_8801' in t for t in pre_loosen_texts)
    assert not any('RESTRICTED_PROSE_8802' in t for t in pre_loosen_texts)

    # Retrying replans cleanly and publishes the newly eligible work while keeping empty_id excluded.
    monkeypatch.setattr(semantic_library, '_build_semantic_shard', real_build_shard)
    gen3 = semantic_library.build_index(lib)
    assert gen3['changed'] is True
    assert gen3['generation'] != gen2['generation']
    assert restricted_id in gen3['works']
    assert empty_id not in gen3['works']
    assert empty_fid not in gen3['authorized_files']
    assert gen3['excluded_local_only_work_ids'] == [empty_id]
    post_loosen_texts = [t for call in embed_calls for t in call['texts']]
    assert any('RESTRICTED_PROSE_8802' in t for t in post_loosen_texts)


def test_intake_semantic_finalizer_rechecks_local_only_and_disarmed_state(tmp_path, monkeypatch):
    # 1. External engine: if source becomes local-only right after build_index() returns and before
    # _semantic's finalizer reloads the job, semantic readiness stays skipped_local_only (not ready).
    root1 = tmp_path / 'finalizer_local_only'
    src1 = docx(root1 / 'BookOne' / 'one.docx', [('Heading1', 'Ch 1'), 'FINALIZER_RESTRICTED_PROSE_9101'])
    lib1 = Library(root1)
    accept_budget(lib1)
    semantic_library.configure_engine(lib1, 'openai', approval_evidence='Synthetic OpenAI approval')
    monkeypatch.setattr(semantic, 'api_key', lambda _state: 'synthetic-key-never-sent')
    fake_openai_embeddings(monkeypatch)

    job1 = lib1.intake(src1.parent, review_metadata=True)
    assert intake.run_next(lib1) is True  # _index
    j1_path = lib1.state / 'intakes' / (job1['id'] + '.json')
    wid1 = read_json(j1_path)['work_ids'][0]

    real_build_index = semantic_library.build_index
    hooks_fired = {'restricted': False, 'disarmed': False, 'local_engine': False}

    def build_then_restrict(lib_arg, *args, **kwargs):
        res = real_build_index(lib_arg, *args, **kwargs)
        hooks_fired['restricted'] = True
        lib_arg.set_ai_permission(
            wid1,
            'local_only',
            reason='Restricted after build_index returned.',
            origin='institutional_license',
        )
        return res

    monkeypatch.setattr(semantic_library, 'build_index', build_then_restrict)
    intake._semantic(lib1, job1['id'])
    assert hooks_fired['restricted'] is True
    after1 = read_json(j1_path)
    assert after1['stage'] == 'reviewing'
    assert after1['readiness']['semantic'] == 'skipped_local_only'

    # 2. External engine: if source is restricted then loosened (disarming semantic) right after
    # build_index() returns, finalizer preserves not_requested rather than overwriting with ready.
    root2 = tmp_path / 'finalizer_disarmed'
    src2 = docx(root2 / 'BookTwo' / 'two.docx', [('Heading1', 'Ch 1'), 'FINALIZER_DISARMED_PROSE_9102'])
    lib2 = Library(root2)
    accept_budget(lib2)
    semantic_library.configure_engine(lib2, 'openai', approval_evidence='Synthetic OpenAI approval')

    job2 = lib2.intake(src2.parent, review_metadata=True)
    assert intake.run_next(lib2) is True  # _index
    j2_path = lib2.state / 'intakes' / (job2['id'] + '.json')
    wid2 = read_json(j2_path)['work_ids'][0]

    def build_then_restrict_and_loosen(lib_arg, *args, **kwargs):
        res = real_build_index(lib_arg, *args, **kwargs)
        hooks_fired['disarmed'] = True
        lib_arg.set_ai_permission(wid2, 'local_only', reason='Temporarily restricted.', origin='user_choice')
        lib_arg.set_ai_permission(
            wid2,
            'external_allowed',
            reason='Restored with confirmation.',
            origin='user_choice',
            confirm_less_restrictive=True,
        )
        return res

    monkeypatch.setattr(semantic_library, 'build_index', build_then_restrict_and_loosen)
    intake._semantic(lib2, job2['id'])
    assert hooks_fired['disarmed'] is True
    after2 = read_json(j2_path)
    assert after2['stage'] == 'reviewing'
    assert after2.get('semantic_disarmed_by_permission_change') is True
    assert after2['readiness']['semantic'] == 'not_requested'

    # 3. Local semantic engine: marking the source local-only after build_index() returns still
    # records semantic readiness as ready because local semantic does not use external AI.
    root3 = tmp_path / 'finalizer_local_engine'
    src3 = docx(root3 / 'BookThree' / 'three.docx', [('Heading1', 'Ch 1'), 'FINALIZER_LOCAL_PROSE_9103'])
    lib3 = Library(root3)
    accept_budget(lib3)
    semantic_library.configure_engine(lib3, 'local', approval_evidence='Synthetic local semantic')

    job3 = lib3.intake(src3.parent, review_metadata=True)
    assert intake.run_next(lib3) is True  # _index
    j3_path = lib3.state / 'intakes' / (job3['id'] + '.json')
    wid3 = read_json(j3_path)['work_ids'][0]

    def local_build_then_restrict(lib_arg, *args, **kwargs):
        hooks_fired['local_engine'] = True
        lib_arg.set_ai_permission(
            wid3,
            'local_only',
            reason='Restricted after local build_index returned.',
            origin='institutional_license',
        )
        return {'generation': 'gen_local_finalizer', 'windows': 1}

    monkeypatch.setattr(semantic_library, 'build_index', local_build_then_restrict)
    intake._semantic(lib3, job3['id'])
    assert hooks_fired['local_engine'] is True
    after3 = read_json(j3_path)
    assert after3['stage'] == 'reviewing'
    assert after3['readiness']['semantic'] == 'ready'

    # 4. If build_index raises SemanticPermissionChanged (exclusions drifted mid-build),
    # _semantic pauses retryably with semantic_permission_changed rather than a provider error.
    root4 = tmp_path / 'finalizer_perm_drift'
    src4 = docx(root4 / 'BookFour' / 'four.docx', [('Heading1', 'Ch 1'), 'FINALIZER_DRIFT_PROSE_9104'])
    lib4 = Library(root4)
    accept_budget(lib4)
    semantic_library.configure_engine(lib4, 'openai', approval_evidence='Synthetic OpenAI approval')
    job4 = lib4.intake(src4.parent, review_metadata=False)
    assert intake.run_next(lib4) is True  # _index
    j4_path = lib4.state / 'intakes' / (job4['id'] + '.json')

    def raise_perm_drift(_lib_arg, **_kwargs):
        raise semantic_library.SemanticPermissionChanged('Source AI permissions changed during build.')

    monkeypatch.setattr(semantic_library, 'build_index', raise_perm_drift)
    intake._semantic(lib4, job4['id'])
    after4 = read_json(j4_path)
    assert after4['status'] == 'paused'
    assert after4['stage'] == 'semantic'
    assert after4['reason_code'] == 'semantic_permission_changed'
    assert after4['readiness']['semantic'] == 'pending'
    assert after4['semantic_retry_required'] is True
