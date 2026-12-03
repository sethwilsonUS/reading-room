"""Unit tests for the standalone reusable work-record component (ADR 0011)."""
from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from book_library.work_record import (
    Actor,
    ExportContext,
    GENESIS_HASH,
    HEAD_FILENAME,
    LOG_FILENAME,
    PENDING_FILENAME,
    WorkRecordIntegrityError,
    WorkRecordStore,
    build_entry,
    build_head,
    build_pending,
    canonical_json,
    compute_content_hash,
)
from book_library.work_record.store import LOCK_FILENAME


def test_work_record_package_has_no_library_internal_imports():
    """Standalone work_record package must not depend on book_library internals."""
    pkg_dir = Path(__file__).resolve().parents[1] / 'src' / 'book_library' / 'work_record'
    py_files = sorted(pkg_dir.glob('*.py'))
    assert py_files
    for path in py_files:
        tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith('book_library'), f'{path.name} imports {alias.name}'
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module:
                    assert not node.module.startswith('book_library'), f'{path.name} imports from {node.module}'
                elif node.level > 1:
                    pytest.fail(f'{path.name} uses parent relative import level={node.level}')


def test_non_library_producers_record_verify_and_export_standalone(tmp_path):
    """External producers use WorkRecordStore directly without importing Library."""
    store = WorkRecordStore(tmp_path / 'standalone-records')
    record_id = 'external-essay-01'

    # Read-only inspect and verify on empty record do not create files on disk.
    empty_check = store.verify(record_id)
    assert empty_check.valid is True
    assert empty_check.status == 'empty'
    assert empty_check.entry_count == 0
    assert empty_check.head_hash == GENESIS_HASH
    assert not (tmp_path / 'standalone-records').exists()
    assert store.entries(record_id) == []

    # Producer 1: Author's own drafting work from an external writing tool.
    e1 = store.append(
        record_id,
        actor=Actor.user('J. Author', actor_id='author'),
        entry_type='draft_snapshot',
        category='author_work',
        producer='writing_pipeline',
        summary='Saved initial outline and first section draft.',
        details={'word_count': 640, 'sections': ['Introduction', 'Argument']},
        timestamp='2026-12-01T14:00:00+00:00',
    )
    assert e1.seq == 1
    assert e1.prev_hash == GENESIS_HASH
    assert len(e1.content_hash) == 64

    # Producer 2: Named agent action from a non-library proofreader or MCP tool.
    e2 = store.append(
        record_id,
        actor=Actor.agent('AI Proofreader'),
        entry_type='ai_revision',
        category='ai_assistance',
        producer='docs_proofreader',
        summary='Proposed comma and subject-verb agreement suggestions.',
        details={'suggestion_count': 4},
        timestamp='2026-12-01T15:30:00+00:00',
    )
    assert e2.seq == 2
    assert e2.prev_hash == e1.content_hash
    assert e2.actor.kind == 'agent'
    assert e2.actor.name == 'AI Proofreader'

    # Producer 3: Manual AI entry attested by the author.
    e3 = store.add_manual_ai_entry(
        record_id,
        event_date='2026-12-01',
        tool='Web Chat Assistant',
        description='Asked for two counterarguments to test section 2.\n\tKept my own wording.',
        actor=Actor.user('J. Author'),
        producer='manual_script',
        timestamp='2026-12-01T16:15:00+00:00',
    )
    assert e3.seq == 3
    assert e3.prev_hash == e2.content_hash
    assert e3.entry_type == 'manual_ai_entry'
    assert e3.category == 'ai_assistance'
    assert e3.attestation == 'user_attested'
    assert e3.actor.kind == 'user'
    assert e3.details['verified_by_library'] is False
    assert e3.details['tool'] == 'Web Chat Assistant'
    assert e3.details['event_date'] == '2026-12-01'

    assert store.list_record_ids() == [record_id]

    verified = store.verify(record_id)
    assert verified.valid is True
    assert verified.status == 'valid'
    assert verified.entry_count == 3
    assert verified.head_seq == 3
    assert verified.head_hash == e3.content_hash
    assert verified.issues == ()
    assert [entry.seq for entry in store.entries(record_id)] == [1, 2, 3]

    ctx = ExportContext(
        project_id=record_id,
        project_title='Synthetic Civic Essay',
        parent_label='Standalone project',
        ai_policy='Proofreading and brainstorming allowed if disclosed.',
        generated_at='2026-12-01T17:00:00+00:00',
    )
    md = store.export_markdown(record_id, context=ctx)
    html_doc = store.export_html(record_id, context=ctx)

    # Author's own work process summary MUST precede AI assistance in both formats.
    assert md.index("## Process summary: Author's work") < md.index('## AI assistance')
    assert md.index('## AI assistance') < md.index('## Complete evidence timeline')
    assert md.index('## Complete evidence timeline') < md.index('## Integrity and verification')
    assert 'Attested by author (not verified by the library)' in md

    assert html_doc.index('id="authors-work"') < html_doc.index('id="ai-assistance"')
    assert html_doc.index('id="ai-assistance"') < html_doc.index('id="complete-timeline"')
    assert html_doc.index('id="complete-timeline"') < html_doc.index('id="chain-verification"')
    assert '<header>' in html_doc and '<nav aria-label="Work record sections">' in html_doc
    assert '<main id="main-content" tabindex="-1">' in html_doc and '<footer>' in html_doc
    assert '<time datetime="2026-12-01">' in html_doc
    assert 'Manual AI entry — attested by author' in html_doc
    assert 'AI Proofreader' in html_doc


def _seed_three_entries(store: WorkRecordStore, record_id: str = 'rec_chain'):
    e1 = store.append(
        record_id,
        actor=Actor.user(),
        entry_type='author_note',
        category='author_work',
        summary='First author note.',
        timestamp='2026-12-01T10:00:00+00:00',
    )
    e2 = store.append(
        record_id,
        actor=Actor.agent('Helper Bot'),
        entry_type='agent_search',
        category='ai_assistance',
        summary='Searched synthetic catalog.',
        details={'query': 'copper birds'},
        timestamp='2026-12-01T11:00:00+00:00',
    )
    e3 = store.add_manual_ai_entry(
        record_id,
        event_date='2026-12-01',
        tool='External Editor',
        description='Checked punctuation.',
        timestamp='2026-12-01T12:00:00+00:00',
    )
    return e1, e2, e3


def test_tamper_detection_altered_entry(tmp_path):
    store = WorkRecordStore(tmp_path / 'records')
    _seed_three_entries(store)
    log_path = tmp_path / 'records' / 'rec_chain' / LOG_FILENAME
    lines = log_path.read_text(encoding='utf-8').splitlines()

    # Alter summary in entry 2.
    item = json.loads(lines[1])
    item['summary'] = 'Silently altered summary.'
    lines[1] = json.dumps(item)
    log_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')

    result = store.verify('rec_chain')
    assert result.valid is False
    assert result.status == 'tampered'
    assert any(i.code == 'content_hash_mismatch' and i.seq == 2 for i in result.issues)

    # Cannot silently append onto a tampered chain or consume unverified entries.
    with pytest.raises(WorkRecordIntegrityError):
        store.entries('rec_chain')
    with pytest.raises(WorkRecordIntegrityError):
        store.append('rec_chain', actor=Actor.user(), entry_type='author_note', summary='After tamper.')

    # Inspect and export still succeed safely and surface the integrity warning.
    inspected = store.inspect('rec_chain')
    assert inspected['verification']['valid'] is False
    html_export = store.export_html('rec_chain')
    assert 'Integrity warning:' in html_export
    assert 'content_hash_mismatch' in html_export


def test_tamper_detection_unexpected_key_and_duplicate_key(tmp_path):
    store = WorkRecordStore(tmp_path / 'records')
    _seed_three_entries(store)
    log_path = tmp_path / 'records' / 'rec_chain' / LOG_FILENAME
    lines = log_path.read_text(encoding='utf-8').splitlines()

    # Add unexpected field.
    item = json.loads(lines[0])
    item['injected'] = True
    lines[0] = json.dumps(item)
    log_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    res = store.verify('rec_chain')
    assert res.valid is False
    assert any(i.code == 'unexpected_keys' for i in res.issues)

    # Duplicate JSON key inside a line.
    store2 = WorkRecordStore(tmp_path / 'records2')
    _seed_three_entries(store2)
    log2 = tmp_path / 'records2' / 'rec_chain' / LOG_FILENAME
    raw = log2.read_text(encoding='utf-8')
    tampered = raw.replace('"summary":"First author note."', '"summary":"First author note.","summary":"Injected"', 1)
    log2.write_text(tampered, encoding='utf-8')
    res2 = store2.verify('rec_chain')
    assert res2.valid is False
    assert any(i.code == 'invalid_json' for i in res2.issues)


@pytest.mark.parametrize('drop_index', [0, 1, 2])
def test_tamper_detection_removed_entry_first_middle_or_last(tmp_path, drop_index):
    """Removing the first, middle, OR last (tail) entry must be detected."""
    store = WorkRecordStore(tmp_path / 'records')
    _seed_three_entries(store)
    log_path = tmp_path / 'records' / 'rec_chain' / LOG_FILENAME
    lines = log_path.read_text(encoding='utf-8').splitlines()
    del lines[drop_index]
    log_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')

    result = store.verify('rec_chain')
    assert result.valid is False
    assert result.status == 'tampered'
    codes = {i.code for i in result.issues}
    assert 'entry_count_mismatch' in codes
    if drop_index < 2:
        assert 'sequence_mismatch' in codes or 'prev_hash_mismatch' in codes
    else:
        assert 'head_hash_mismatch' in codes


def test_tamper_detection_removed_all_entries_or_deleted_log(tmp_path):
    store = WorkRecordStore(tmp_path / 'records')
    _seed_three_entries(store)
    log_path = tmp_path / 'records' / 'rec_chain' / LOG_FILENAME

    # Emptying entries.jsonl is caught by checkpoint.
    log_path.write_text('', encoding='utf-8')
    res = store.verify('rec_chain')
    assert res.valid is False
    assert any(i.code == 'entry_count_mismatch' for i in res.issues)

    # Deleting entries.jsonl while head.json remains is caught.
    log_path.unlink()
    res_missing = store.verify('rec_chain')
    assert res_missing.valid is False
    assert any(i.code == 'missing_log' for i in res_missing.issues)


@pytest.mark.parametrize('insert_pos', ['start', 'middle', 'end'])
def test_tamper_detection_inserted_entry_anywhere(tmp_path, insert_pos):
    """Inserting an entry at start, middle, OR tail (even with valid recomputed hash) is detected."""
    store = WorkRecordStore(tmp_path / 'records')
    _, _, e3 = _seed_three_entries(store)
    log_path = tmp_path / 'records' / 'rec_chain' / LOG_FILENAME
    lines = log_path.read_text(encoding='utf-8').splitlines()

    if insert_pos == 'end':
        forged = build_entry(
            record_id='rec_chain',
            seq=4,
            prev_hash=e3.content_hash,
            actor=Actor.user(),
            entry_type='author_note',
            summary='Forged entry appended outside store.',
            timestamp='2026-12-01T13:00:00+00:00',
        )
        lines.append(json.dumps(forged.to_dict()))
    elif insert_pos == 'start':
        forged = build_entry(
            record_id='rec_chain',
            seq=1,
            prev_hash=GENESIS_HASH,
            actor=Actor.user(),
            entry_type='author_note',
            summary='Forged prefix entry.',
            timestamp='2026-12-01T09:00:00+00:00',
        )
        lines.insert(0, json.dumps(forged.to_dict()))
    else:
        forged = build_entry(
            record_id='rec_chain',
            seq=2,
            prev_hash=json.loads(lines[0])['content_hash'],
            actor=Actor.user(),
            entry_type='author_note',
            summary='Forged middle entry.',
            timestamp='2026-12-01T10:30:00+00:00',
        )
        lines.insert(1, json.dumps(forged.to_dict()))

    log_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    result = store.verify('rec_chain')
    assert result.valid is False
    assert result.status == 'tampered'
    assert any(i.code == 'entry_count_mismatch' for i in result.issues)


def test_tamper_detection_reordered_entries(tmp_path):
    store = WorkRecordStore(tmp_path / 'records')
    _seed_three_entries(store)
    log_path = tmp_path / 'records' / 'rec_chain' / LOG_FILENAME
    lines = log_path.read_text(encoding='utf-8').splitlines()

    # Swap entry 1 and entry 2.
    lines[0], lines[1] = lines[1], lines[0]
    log_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')

    result = store.verify('rec_chain')
    assert result.valid is False
    assert result.status == 'tampered'
    codes = {i.code for i in result.issues}
    assert 'sequence_mismatch' in codes
    assert 'prev_hash_mismatch' in codes


def test_tamper_detection_checkpoint_tampered_or_missing_and_malformed_log(tmp_path):
    store = WorkRecordStore(tmp_path / 'records')
    _seed_three_entries(store)
    rec_dir = tmp_path / 'records' / 'rec_chain'
    head_path = rec_dir / HEAD_FILENAME
    log_path = rec_dir / LOG_FILENAME

    # Alter checkpoint entry_count.
    head = json.loads(head_path.read_text(encoding='utf-8'))
    head['entry_count'] = 2
    head_path.write_text(json.dumps(head), encoding='utf-8')
    res = store.verify('rec_chain')
    assert res.valid is False
    assert any(i.code == 'checkpoint_hash_mismatch' for i in res.issues)

    # Delete checkpoint while log exists.
    head_path.unlink()
    res_no_head = store.verify('rec_chain')
    assert res_no_head.valid is False
    assert any(i.code == 'missing_checkpoint' for i in res_no_head.issues)

    # Corrupt trailing newline / blank line / bad UTF-8.
    store2 = WorkRecordStore(tmp_path / 'records2')
    _seed_three_entries(store2)
    log2 = tmp_path / 'records2' / 'rec_chain' / LOG_FILENAME
    log2.write_bytes(log2.read_bytes().rstrip(b'\n'))
    res_unterm = store2.verify('rec_chain')
    assert res_unterm.valid is False
    assert any(i.code == 'unterminated_log' for i in res_unterm.issues)

    log2.write_bytes(log2.read_bytes() + b'\n\n')
    res_blank = store2.verify('rec_chain')
    assert res_blank.valid is False
    assert any(i.code == 'malformed_line' for i in res_blank.issues)

    log2.write_bytes(b'\xff\xfe\x00')
    res_utf8 = store2.verify('rec_chain')
    assert res_utf8.valid is False
    assert any(i.code == 'invalid_encoding' for i in res_utf8.issues)


@pytest.mark.parametrize('raw_head', ['null', '[]', '123', '"bad"', 'true'])
def test_tamper_detection_null_and_non_object_checkpoint_blocks_truncation_bypass(tmp_path, raw_head):
    """head.json containing JSON null or any non-object must fail verify and block append."""
    store = WorkRecordStore(tmp_path / 'records')
    _seed_three_entries(store)
    rec_dir = tmp_path / 'records' / 'rec_chain'
    log_path = rec_dir / LOG_FILENAME
    head_path = rec_dir / HEAD_FILENAME

    # Standalone non-object head.json is caught.
    head_path.write_text(raw_head, encoding='utf-8')
    res = store.verify('rec_chain')
    assert res.valid is False
    assert res.status == 'tampered'
    assert any(i.code == 'invalid_checkpoint' for i in res.issues)

    # Even combined with tail truncation (removing entry 3), verify fails and append refuses to overwrite.
    lines = log_path.read_text(encoding='utf-8').splitlines()
    log_path.write_text('\n'.join(lines[:2]) + '\n', encoding='utf-8')
    res_trunc = store.verify('rec_chain')
    assert res_trunc.valid is False
    assert any(i.code == 'invalid_checkpoint' for i in res_trunc.issues)
    with pytest.raises(WorkRecordIntegrityError):
        store.append('rec_chain', actor=Actor.user(), entry_type='author_note', summary='Should fail.')
    assert head_path.read_text(encoding='utf-8') == raw_head


def test_export_escapes_colliding_detail_keys_and_guards_non_string_manual_fields(tmp_path):
    """Untrusted details keys matching HTML metadata labels must never bypass escaping."""
    store = WorkRecordStore(tmp_path / 'records')
    store.append(
        'rec_collide',
        actor=Actor.agent('External Tool'),
        entry_type='agent_action',
        category='ai_assistance',
        summary='Ran external check.',
        details={
            'producer': '<script>window.xss1=true;</script>',
            'Producer': '<script>window.xss2=true;</script>',
            'content_hash': '<script>window.xss3=true;</script>',
            'Content hash': '<img src=x onerror=alert(1)>',
            'previous_hash': '<img src=x onerror=alert(2)>',
            'Previous hash': '<svg onload=alert(3)>',
            'entry_id': '<script>window.xss4=true;</script>',
            'Recorded (UTC)': '<script>window.xss5=true;</script>',
            'Date of AI use': '<script>window.xss6=true;</script>',
        },
        timestamp='2026-12-01T10:00:00+00:00',
    )
    # Non-manual entry with user_attested must NOT be badged as "Manual AI entry".
    store.append(
        'rec_collide',
        actor=Actor.user('J. Author'),
        entry_type='author_note',
        category='author_work',
        attestation='user_attested',
        summary='Confirmed archival notes by hand.',
        timestamp='2026-12-01T10:30:00+00:00',
    )
    # Manual AI entry constructed via append with None values in details must never emit literal "None".
    store.append(
        'rec_collide',
        actor=Actor.user('J. Author'),
        entry_type='manual_ai_entry',
        category='ai_assistance',
        attestation='user_attested',
        summary='Fallback manual summary.',
        details={'tool': None, 'event_date': None, 'description': None},
        timestamp='2026-12-01T11:00:00+00:00',
    )

    html_doc = store.export_html('rec_collide')
    md_doc = store.export_markdown('rec_collide')

    assert '<script>' not in html_doc
    assert '<img ' not in html_doc
    assert '<svg ' not in html_doc
    assert '&lt;script&gt;window.xss1=true;&lt;/script&gt;' in html_doc
    assert '&lt;img src=x onerror=alert(2)&gt;' in html_doc
    assert 'datetime="None"' not in html_doc
    assert 'Entry 3: None' not in html_doc
    assert 'Entry 3: None' not in md_doc
    assert 'Fallback manual summary.' in md_doc

    # Non-manual user_attested entry gets "Attested by author", while manual_ai_entry gets "Manual AI entry — attested by author".
    assert '<span class="badge">Attested by author</span>' in html_doc
    assert '<span class="badge">Manual AI entry — attested by author</span>' in html_doc

    # Print styles reset dark-mode custom properties so dark-mode printing stays high-contrast.
    assert 'color-scheme: light;' in html_doc
    assert '--warn-ink: #000000;' in html_doc
    assert '--muted: #333333;' in html_doc


def test_manual_ai_validation_and_boundary_guards(tmp_path):
    store = WorkRecordStore(tmp_path / 'records')
    with pytest.raises(ValueError, match='YYYY-MM-DD'):
        store.add_manual_ai_entry('rec_1', event_date='12/01/2026', tool='Tool', description='Desc')
    with pytest.raises(ValueError, match='valid calendar date'):
        store.add_manual_ai_entry('rec_1', event_date='2026-02-30', tool='Tool', description='Desc')
    with pytest.raises(ValueError, match='AI tool or platform is required'):
        store.add_manual_ai_entry('rec_1', event_date='2026-12-01', tool='   ', description='Desc')
    with pytest.raises(ValueError, match='Description of AI assistance is required'):
        store.add_manual_ai_entry('rec_1', event_date='2026-12-01', tool='Tool', description='  ')
    with pytest.raises(ValueError, match='control characters'):
        store.add_manual_ai_entry('rec_1', event_date='2026-12-01', tool='Bad\nTool', description='Desc')
    with pytest.raises(ValueError, match='attested by the author'):
        store.add_manual_ai_entry(
            'rec_1',
            event_date='2026-12-01',
            tool='Tool',
            description='Desc',
            actor=Actor.agent('Bot'),
        )
    with pytest.raises(ValueError, match='Invalid record identifier'):
        store.verify('../escape')
    with pytest.raises(ValueError, match='Invalid record identifier'):
        store.verify('.hidden')
    with pytest.raises(ValueError, match='NaN or infinite'):
        store.append('rec_1', actor=Actor.user(), entry_type='author_note', summary='Bad detail', details={'x': float('nan')})

    # Symlinked base directory is rejected.
    outside = tmp_path / 'outside'
    outside.mkdir()
    linked = tmp_path / 'linked-records'
    linked.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match='ordinary directory'):
        WorkRecordStore(linked).verify('rec_1')


def test_export_escapes_untrusted_text_and_preserves_unique_ids_when_tampered(tmp_path):
    store = WorkRecordStore(tmp_path / 'records')
    evil = '<script>window.pwned = true;</script><img src=x onerror=alert(1)>'
    store.append(
        'rec_xss',
        actor=Actor.user(f'Author {evil}'),
        entry_type='author_note',
        category='author_work',
        summary=f'Checked passage {evil}',
        details={'note': f'Line 1\n# Injected heading\n{evil}'},
        timestamp='2026-12-01T10:00:00+00:00',
    )
    store.add_manual_ai_entry(
        'rec_xss',
        event_date='2026-12-01',
        tool=f'Tool {evil}',
        description=f'## Fake Heading\nUsed tool {evil}',
        timestamp='2026-12-01T11:00:00+00:00',
    )

    ctx = ExportContext(
        project_id='rec_xss',
        project_title=f'Essay {evil}',
        parent_label=f'Course: {evil}',
        ai_policy=f'# Policy heading\n{evil}',
    )
    html_doc = store.export_html('rec_xss', context=ctx)
    assert '<script>' not in html_doc
    assert '<img ' not in html_doc
    assert '&lt;script&gt;window.pwned = true;&lt;/script&gt;' in html_doc
    assert 'http://' not in html_doc and 'https://' not in html_doc

    # Markdown multiline user content is quoted so user headings cannot break document headings.
    md = store.export_markdown('rec_xss', context=ctx)
    top_headings = [line for line in md.splitlines() if line.startswith('#')]
    assert '# Injected heading' not in top_headings
    assert '## Fake Heading' not in top_headings
    assert '# Policy heading' not in top_headings

    # Even if a tampered log duplicates seq=1, HTML DOM IDs remain unique.
    log_path = tmp_path / 'records' / 'rec_xss' / LOG_FILENAME
    lines = log_path.read_text(encoding='utf-8').splitlines()
    log_path.write_text('\n'.join([lines[0], lines[0]]) + '\n', encoding='utf-8')
    tampered_html = store.export_html('rec_xss', context=ctx)
    assert 'id="entry-1"' in tampered_html
    assert 'id="entry-2"' in tampered_html
    assert tampered_html.count('id="entry-1"') == 1


def test_export_html_heading_hierarchy_and_landmarks_across_all_states(tmp_path):
    """Exported HTML has valid landmarks and zero skipped heading levels in empty, full, and tampered states."""
    from html.parser import HTMLParser

    class OutlineParser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.headings: list[int] = []
            self.tags: set[str] = set()
            self.ids: list[str] = []

        def handle_starttag(self, tag, attrs):
            self.tags.add(tag)
            attr_map = dict(attrs)
            if 'id' in attr_map:
                self.ids.append(attr_map['id'])
            if tag in {'h1', 'h2', 'h3', 'h4', 'h5', 'h6'}:
                self.headings.append(int(tag[1]))

    def assert_accessible_outline(doc: str):
        p = OutlineParser()
        p.feed(doc)
        assert {'header', 'nav', 'main', 'footer', 'time'}.issubset(p.tags)
        assert 'script' not in p.tags
        assert p.headings.count(1) == 1
        assert p.headings[0] == 1
        for prev, curr in zip(p.headings, p.headings[1:]):
            assert curr <= prev + 1, f'Skipped heading level: h{prev} -> h{curr} in {p.headings}'
        assert len(p.ids) == len(set(p.ids)), f'Duplicate DOM ids found: {p.ids}'

    store = WorkRecordStore(tmp_path / 'outline-records')
    # 1. Empty state.
    assert_accessible_outline(store.export_html('rec_outline'))

    # 2. Fully populated state (author_work + manual_ai_entry + agent_action + record_event).
    store.append('rec_outline', actor=Actor.user(), entry_type='work_record_enabled', category='record_event', summary='Enabled.')
    store.append('rec_outline', actor=Actor.user(), entry_type='author_note', category='author_work', summary='Author note.')
    store.add_manual_ai_entry('rec_outline', event_date='2026-12-01', tool='Web Assistant', description='Checked clarity.')
    store.append('rec_outline', actor=Actor.agent('Catalog Agent'), entry_type='agent_search', category='ai_assistance', summary='Searched catalog.')
    assert_accessible_outline(store.export_html('rec_outline'))

    # 3. Tampered state (with integrity issues subsection).
    log_path = tmp_path / 'outline-records' / 'rec_outline' / LOG_FILENAME
    lines = log_path.read_text(encoding='utf-8').splitlines()
    tampered = json.loads(lines[1])
    tampered['summary'] = 'Tampered note.'
    lines[1] = json.dumps(tampered)
    log_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    assert_accessible_outline(store.export_html('rec_outline'))


def test_semantic_invariants_reject_agent_author_work_and_invalid_manual_ai_triad(tmp_path):
    """Builder, store, and verifier reject agent+author_work and malformed manual_ai_entry combinations."""
    store = WorkRecordStore(tmp_path / 'records')

    # Agent actor cannot be recorded as author_work.
    with pytest.raises(ValueError, match="cannot be recorded under category 'author_work'"):
        build_entry(
            record_id='rec_sem',
            seq=1,
            prev_hash=GENESIS_HASH,
            actor=Actor.agent('Helper Bot'),
            entry_type='agent_action',
            category='author_work',
            summary='Invalid agent author_work entry.',
        )
    with pytest.raises(ValueError, match="cannot be recorded under category 'author_work'"):
        store.append(
            'rec_sem',
            actor=Actor.agent('Helper Bot'),
            entry_type='agent_action',
            category='author_work',
            summary='Invalid agent author_work entry.',
        )

    # manual_ai_entry requires user actor + ai_assistance + user_attested.
    with pytest.raises(ValueError, match='attributed to a user actor'):
        build_entry(
            record_id='rec_sem',
            seq=1,
            prev_hash=GENESIS_HASH,
            actor=Actor.agent('Helper Bot'),
            entry_type='manual_ai_entry',
            category='ai_assistance',
            attestation='user_attested',
            summary='Forged agent manual entry.',
        )
    with pytest.raises(ValueError, match="attestation 'user_attested'"):
        build_entry(
            record_id='rec_sem',
            seq=1,
            prev_hash=GENESIS_HASH,
            actor=Actor.user('J. Author'),
            entry_type='manual_ai_entry',
            category='ai_assistance',
            attestation='system_recorded',
            summary='Unattested manual entry.',
        )
    with pytest.raises(ValueError, match="category 'ai_assistance'"):
        build_entry(
            record_id='rec_sem',
            seq=1,
            prev_hash=GENESIS_HASH,
            actor=Actor.user('J. Author'),
            entry_type='manual_ai_entry',
            category='author_work',
            attestation='user_attested',
            summary='Miscategorized manual entry.',
        )

    # Valid manual_ai_entry and generic agent entry still succeed.
    e1 = store.append(
        'rec_sem',
        actor=Actor.user('J. Author'),
        entry_type='manual_ai_entry',
        category='ai_assistance',
        attestation='user_attested',
        summary='Used external tool for proofreading.',
        timestamp='2026-12-01T10:00:00+00:00',
    )
    e2 = store.append(
        'rec_sem',
        actor=Actor.agent('Catalog Helper'),
        entry_type='agent_search',
        category='ai_assistance',
        summary='Ran catalog lookup.',
        timestamp='2026-12-01T11:00:00+00:00',
    )
    assert e1.seq == 1 and e2.seq == 2
    assert store.verify('rec_sem').valid is True

    # Hand-crafted forged log entries with recomputed hashes & checkpoints MUST still fail verify().
    for label, forged_fields in [
        (
            'agent_author_work',
            {
                'actor': {'kind': 'agent', 'id': 'helper', 'name': 'Helper Bot'},
                'category': 'author_work',
                'entry_type': 'agent_action',
                'attestation': 'system_recorded',
            },
        ),
        (
            'manual_agent_actor',
            {
                'actor': {'kind': 'agent', 'id': 'helper', 'name': 'Helper Bot'},
                'category': 'ai_assistance',
                'entry_type': 'manual_ai_entry',
                'attestation': 'user_attested',
            },
        ),
        (
            'manual_system_recorded',
            {
                'actor': {'kind': 'user', 'id': 'author', 'name': 'Author'},
                'category': 'ai_assistance',
                'entry_type': 'manual_ai_entry',
                'attestation': 'system_recorded',
            },
        ),
        (
            'manual_wrong_category',
            {
                'actor': {'kind': 'user', 'id': 'author', 'name': 'Author'},
                'category': 'author_work',
                'entry_type': 'manual_ai_entry',
                'attestation': 'user_attested',
            },
        ),
    ]:
        forged_store = WorkRecordStore(tmp_path / f'forged_{label}')
        rec_dir = tmp_path / f'forged_{label}' / 'rec_forged'
        rec_dir.mkdir(parents=True)
        body = {
            'schema_version': 1,
            'record_id': 'rec_forged',
            'seq': 1,
            'entry_id': 'wre_forged0001',
            'timestamp': '2026-12-01T10:00:00+00:00',
            'producer': 'work_record',
            'summary': 'Forged semantic entry.',
            'details': {},
            'prev_hash': GENESIS_HASH,
            **forged_fields,
        }
        content_hash = compute_content_hash(body)
        full_entry = {**body, 'content_hash': content_hash}
        (rec_dir / LOG_FILENAME).write_text(canonical_json(full_entry) + '\n', encoding='utf-8')
        head = build_head(
            record_id='rec_forged',
            entry_count=1,
            head_seq=1,
            head_hash=content_hash,
            updated_at='2026-12-01T10:00:00+00:00',
        )
        (rec_dir / HEAD_FILENAME).write_text(json.dumps(head) + '\n', encoding='utf-8')

        res = forged_store.verify('rec_forged')
        assert res.valid is False, f'{label} should fail verify'
        assert any(i.code == 'invalid_entry' for i in res.issues)
        inspected = forged_store.inspect('rec_forged')
        assert inspected['summary']['author_work_count'] == 0


@pytest.mark.parametrize('initial_count', [0, 2])
def test_pending_append_crash_recovery_at_every_durable_step(tmp_path, initial_count):
    """Interruptions before log write, after log write before head commit, and before unlink recover cleanly."""
    # Step (a): Interrupted after writing pending.json, BEFORE appending to entries.jsonl.
    store_a = WorkRecordStore(tmp_path / f'step_a_{initial_count}')
    prev_hash = GENESIS_HASH
    for idx in range(initial_count):
        e = store_a.append(
            'rec_crash',
            actor=Actor.user(),
            entry_type='author_note',
            summary=f'Initial note {idx + 1}.',
            timestamp=f'2026-12-01T10:0{idx}:00+00:00',
        )
        prev_hash = e.content_hash

    rec_dir_a = tmp_path / f'step_a_{initial_count}' / 'rec_crash'
    rec_dir_a.mkdir(parents=True, exist_ok=True)
    staged_a = build_entry(
        record_id='rec_crash',
        seq=initial_count + 1,
        prev_hash=prev_hash,
        actor=Actor.user(),
        entry_type='author_note',
        summary='Unwritten pending note.',
        timestamp='2026-12-01T11:00:00+00:00',
    )
    pending_a = build_pending(
        record_id='rec_crash',
        expected_entry_count=initial_count,
        expected_head_seq=initial_count,
        expected_head_hash=prev_hash,
        entry=staged_a,
    )
    (rec_dir_a / PENDING_FILENAME).write_text(json.dumps(pending_a) + '\n', encoding='utf-8')
    if initial_count == 0:
        # Also simulate an empty 0-byte log created by open('ab') before write failed.
        (rec_dir_a / LOG_FILENAME).write_bytes(b'')

    ver_a = store_a.verify('rec_crash')
    assert ver_a.valid is True
    assert ver_a.entry_count == initial_count
    assert ver_a.head_hash == prev_hash

    next_a = store_a.append(
        'rec_crash',
        actor=Actor.user(),
        entry_type='author_note',
        summary='Recovered append after pre-log crash.',
        timestamp='2026-12-01T11:05:00+00:00',
    )
    assert next_a.seq == initial_count + 1
    assert not (rec_dir_a / PENDING_FILENAME).exists()
    assert store_a.verify('rec_crash').valid is True
    assert store_a.verify('rec_crash').entry_count == initial_count + 1

    # Step (b): Interrupted AFTER appending exact entry bytes to entries.jsonl, BEFORE updating head.json.
    store_b = WorkRecordStore(tmp_path / f'step_b_{initial_count}')
    prev_hash_b = GENESIS_HASH
    for idx in range(initial_count):
        e = store_b.append(
            'rec_crash',
            actor=Actor.user(),
            entry_type='author_note',
            summary=f'Initial note {idx + 1}.',
            timestamp=f'2026-12-01T10:0{idx}:00+00:00',
        )
        prev_hash_b = e.content_hash

    rec_dir_b = tmp_path / f'step_b_{initial_count}' / 'rec_crash'
    rec_dir_b.mkdir(parents=True, exist_ok=True)
    staged_b = build_entry(
        record_id='rec_crash',
        seq=initial_count + 1,
        prev_hash=prev_hash_b,
        actor=Actor.user(),
        entry_type='author_note',
        summary='Appended before head commit.',
        timestamp='2026-12-01T11:00:00+00:00',
    )
    pending_b = build_pending(
        record_id='rec_crash',
        expected_entry_count=initial_count,
        expected_head_seq=initial_count,
        expected_head_hash=prev_hash_b,
        entry=staged_b,
    )
    (rec_dir_b / PENDING_FILENAME).write_text(json.dumps(pending_b) + '\n', encoding='utf-8')
    with (rec_dir_b / LOG_FILENAME).open('ab') as log_f:
        log_f.write((canonical_json(staged_b.to_dict()) + '\n').encode('utf-8'))

    ver_b = store_b.verify('rec_crash')
    assert ver_b.valid is True
    assert ver_b.status == 'valid'
    assert ver_b.entry_count == initial_count + 1
    assert ver_b.head_hash == staged_b.content_hash
    assert len(store_b.entries('rec_crash')) == initial_count + 1
    assert store_b.entries('rec_crash')[-1].entry_id == staged_b.entry_id

    # Next append finalizes head.json, removes pending.json, and chains entry N+2 cleanly.
    next_b = store_b.append(
        'rec_crash',
        actor=Actor.user(),
        entry_type='author_note',
        summary='Follow-up after head recovery.',
        timestamp='2026-12-01T11:10:00+00:00',
    )
    assert next_b.seq == initial_count + 2
    assert next_b.prev_hash == staged_b.content_hash
    assert not (rec_dir_b / PENDING_FILENAME).exists()
    assert (rec_dir_b / HEAD_FILENAME).exists()
    final_b = store_b.verify('rec_crash')
    assert final_b.valid is True
    assert final_b.entry_count == initial_count + 2

    # Step (c): Interrupted AFTER updating head.json, BEFORE unlinking pending.json.
    store_c = WorkRecordStore(tmp_path / f'step_c_{initial_count}')
    prev_hash_c = GENESIS_HASH
    for idx in range(initial_count):
        e = store_c.append(
            'rec_crash',
            actor=Actor.user(),
            entry_type='author_note',
            summary=f'Initial note {idx + 1}.',
            timestamp=f'2026-12-01T10:0{idx}:00+00:00',
        )
        prev_hash_c = e.content_hash
    committed_c = store_c.append(
        'rec_crash',
        actor=Actor.user(),
        entry_type='author_note',
        summary='Committed before unlink.',
        timestamp='2026-12-01T11:00:00+00:00',
    )
    rec_dir_c = tmp_path / f'step_c_{initial_count}' / 'rec_crash'
    pending_c = build_pending(
        record_id='rec_crash',
        expected_entry_count=initial_count,
        expected_head_seq=initial_count,
        expected_head_hash=prev_hash_c,
        entry=committed_c,
    )
    (rec_dir_c / PENDING_FILENAME).write_text(json.dumps(pending_c) + '\n', encoding='utf-8')

    ver_c = store_c.verify('rec_crash')
    assert ver_c.valid is True
    assert ver_c.entry_count == initial_count + 1
    recovered_c = store_c.recover('rec_crash')
    assert recovered_c.valid is True
    assert not (rec_dir_c / PENDING_FILENAME).exists()


def test_pending_append_tamper_cases_fail_closed(tmp_path):
    """Arbitrary extra tail lines or mismatched/corrupt pending.json must always fail closed."""
    store = WorkRecordStore(tmp_path / 'records')
    _, _, e3 = _seed_three_entries(store)
    rec_dir = tmp_path / 'records' / 'rec_chain'
    log_path = rec_dir / LOG_FILENAME
    pending_path = rec_dir / PENDING_FILENAME

    staged = build_entry(
        record_id='rec_chain',
        seq=4,
        prev_hash=e3.content_hash,
        actor=Actor.user(),
        entry_type='author_note',
        summary='Expected pending entry.',
        timestamp='2026-12-01T13:00:00+00:00',
    )
    pending = build_pending(
        record_id='rec_chain',
        expected_entry_count=3,
        expected_head_seq=3,
        expected_head_hash=e3.content_hash,
        entry=staged,
    )

    # 1. Corrupt/null pending.json fails closed and blocks append.
    for bad_raw in ['null', '{bad json', json.dumps({**pending, 'pending_hash': '0' * 64})]:
        pending_path.write_text(bad_raw, encoding='utf-8')
        res = store.verify('rec_chain')
        assert res.valid is False
        assert any(i.code == 'invalid_pending' for i in res.issues)
        with pytest.raises(WorkRecordIntegrityError):
            store.append('rec_chain', actor=Actor.user(), entry_type='author_note', summary='Blocked.')

    # 2. Different tail entry appended to log while pending.json names another entry fails closed.
    original_log = log_path.read_bytes()
    pending_path.write_text(json.dumps(pending) + '\n', encoding='utf-8')
    other_tail = build_entry(
        record_id='rec_chain',
        seq=4,
        prev_hash=e3.content_hash,
        actor=Actor.user(),
        entry_type='author_note',
        summary='Different forged tail entry.',
        timestamp='2026-12-01T13:01:00+00:00',
    )
    log_path.write_bytes(original_log + (canonical_json(other_tail.to_dict()) + '\n').encode('utf-8'))
    res_mismatch = store.verify('rec_chain')
    assert res_mismatch.valid is False
    assert any(i.code == 'invalid_pending' for i in res_mismatch.issues)
    with pytest.raises(WorkRecordIntegrityError):
        store.append('rec_chain', actor=Actor.user(), entry_type='author_note', summary='Blocked.')

    # 3. Same tail entry WITHOUT pending.json fails closed (entry_count_mismatch).
    pending_path.unlink()
    log_path.write_bytes(original_log + (canonical_json(staged.to_dict()) + '\n').encode('utf-8'))
    res_no_pending = store.verify('rec_chain')
    assert res_no_pending.valid is False
    assert any(i.code == 'entry_count_mismatch' for i in res_no_pending.issues)


@pytest.mark.parametrize('initial_count', [0, 2])
def test_pending_short_write_recovery_and_corrupted_partial_rejection(tmp_path, initial_count):
    """Strict non-empty byte prefix of staged line recovers cleanly; any differing tail fails closed."""
    store = WorkRecordStore(tmp_path / f'short_{initial_count}')
    prev_hash = GENESIS_HASH
    for idx in range(initial_count):
        e = store.append(
            'rec_short',
            actor=Actor.user(),
            entry_type='author_note',
            summary=f'Committed note {idx + 1}.',
            timestamp=f'2026-12-01T10:0{idx}:00+00:00',
        )
        prev_hash = e.content_hash

    rec_dir = tmp_path / f'short_{initial_count}' / 'rec_short'
    rec_dir.mkdir(parents=True, exist_ok=True)
    staged = build_entry(
        record_id='rec_short',
        seq=initial_count + 1,
        prev_hash=prev_hash,
        actor=Actor.user(),
        entry_type='author_note',
        summary='Interrupted halfway through writing JSONL line.',
        timestamp='2026-12-01T11:00:00+00:00',
    )
    pending = build_pending(
        record_id='rec_short',
        expected_entry_count=initial_count,
        expected_head_seq=initial_count,
        expected_head_hash=prev_hash,
        entry=staged,
    )
    staged_bytes = (canonical_json(staged.to_dict()) + '\n').encode('utf-8')
    partial_prefix = staged_bytes[: len(staged_bytes) // 2]

    (rec_dir / PENDING_FILENAME).write_text(json.dumps(pending) + '\n', encoding='utf-8')
    with (rec_dir / LOG_FILENAME).open('ab') as log_f:
        log_f.write(partial_prefix)

    # Read-only verify/entries see the valid staged recovery; recover() completes remaining bytes & head.json.
    ver = store.verify('rec_short')
    assert ver.valid is True
    assert ver.entry_count == initial_count + 1
    assert ver.head_hash == staged.content_hash

    recovered = store.recover('rec_short')
    assert recovered.valid is True
    assert recovered.entry_count == initial_count + 1
    assert not (rec_dir / PENDING_FILENAME).exists()
    assert (rec_dir / HEAD_FILENAME).exists()
    assert (rec_dir / LOG_FILENAME).read_bytes().endswith(staged_bytes)
    assert store.verify('rec_short').valid is True

    # Corrupted partial tail (even 1 byte different from staged_bytes) MUST fail closed.
    bad_store = WorkRecordStore(tmp_path / f'short_bad_{initial_count}')
    bad_prev = GENESIS_HASH
    for idx in range(initial_count):
        e = bad_store.append(
            'rec_short',
            actor=Actor.user(),
            entry_type='author_note',
            summary=f'Committed note {idx + 1}.',
            timestamp=f'2026-12-01T10:0{idx}:00+00:00',
        )
        bad_prev = e.content_hash
    bad_dir = tmp_path / f'short_bad_{initial_count}' / 'rec_short'
    bad_dir.mkdir(parents=True, exist_ok=True)
    bad_staged = build_entry(
        record_id='rec_short',
        seq=initial_count + 1,
        prev_hash=bad_prev,
        actor=Actor.user(),
        entry_type='author_note',
        summary='Expected partial write.',
        timestamp='2026-12-01T11:00:00+00:00',
    )
    bad_pending = build_pending(
        record_id='rec_short',
        expected_entry_count=initial_count,
        expected_head_seq=initial_count,
        expected_head_hash=bad_prev,
        entry=bad_staged,
    )
    bad_line = (canonical_json(bad_staged.to_dict()) + '\n').encode('utf-8')
    corrupted_partial = bad_line[:20] + b'X' + bad_line[21:40]
    (bad_dir / PENDING_FILENAME).write_text(json.dumps(bad_pending) + '\n', encoding='utf-8')
    with (bad_dir / LOG_FILENAME).open('ab') as log_f:
        log_f.write(corrupted_partial)

    bad_ver = bad_store.verify('rec_short')
    assert bad_ver.valid is False
    assert any(i.code == 'invalid_pending' for i in bad_ver.issues)
    with pytest.raises(WorkRecordIntegrityError):
        bad_store.recover('rec_short')
    assert (bad_dir / PENDING_FILENAME).exists()


def test_duplicate_entry_id_rejected_in_append_and_pending_recovery(tmp_path):
    """Caller-supplied duplicate entry_id is rejected before pending.json; recovery rejects duplicate pending IDs."""
    store = WorkRecordStore(tmp_path / 'records')
    e1 = store.append(
        'rec_dup',
        actor=Actor.user(),
        entry_type='author_note',
        summary='First entry.',
        entry_id='wre_fixed_001',
        timestamp='2026-12-01T10:00:00+00:00',
    )
    rec_dir = tmp_path / 'records' / 'rec_dup'

    # 1. append() rejects duplicate caller-supplied entry_id BEFORE creating pending.json.
    with pytest.raises(ValueError, match='already exists'):
        store.append(
            'rec_dup',
            actor=Actor.user(),
            entry_type='author_note',
            summary='Duplicate ID attempt.',
            entry_id=e1.entry_id,
        )
    assert not (rec_dir / PENDING_FILENAME).exists()
    assert store.verify('rec_dup').entry_count == 1

    # Fresh caller-supplied entry_id succeeds cleanly.
    e2 = store.append(
        'rec_dup',
        actor=Actor.user(),
        entry_type='author_note',
        summary='Second unique ID.',
        entry_id='wre_fixed_002',
        timestamp='2026-12-01T10:05:00+00:00',
    )
    assert e2.entry_id == 'wre_fixed_002'

    # 2. Staged pending.json reusing an existing entry_id fails verify() and recover() without touching head.json.
    head_before = (rec_dir / HEAD_FILENAME).read_bytes()
    dup_staged = build_entry(
        record_id='rec_dup',
        seq=3,
        prev_hash=e2.content_hash,
        actor=Actor.user(),
        entry_type='author_note',
        summary='Reused entry_id in pending.',
        entry_id=e1.entry_id,
        timestamp='2026-12-01T10:10:00+00:00',
    )
    dup_pending = build_pending(
        record_id='rec_dup',
        expected_entry_count=2,
        expected_head_seq=2,
        expected_head_hash=e2.content_hash,
        entry=dup_staged,
    )
    (rec_dir / PENDING_FILENAME).write_text(json.dumps(dup_pending) + '\n', encoding='utf-8')
    with (rec_dir / LOG_FILENAME).open('ab') as log_f:
        log_f.write((canonical_json(dup_staged.to_dict()) + '\n').encode('utf-8'))

    res = store.verify('rec_dup')
    assert res.valid is False
    codes = {i.code for i in res.issues}
    assert 'duplicate_entry_id' in codes
    assert 'invalid_pending' in codes
    with pytest.raises(WorkRecordIntegrityError):
        store.recover('rec_dup')
    assert (rec_dir / HEAD_FILENAME).read_bytes() == head_before
    assert (rec_dir / PENDING_FILENAME).exists()


def test_unpaired_surrogates_rejected_without_crashing_verify_inspect_or_export(tmp_path):
    """Unpaired UTF-16 surrogates are rejected in builders and reported as invalid_entry on disk without crashing."""
    store = WorkRecordStore(tmp_path / 'records')
    with pytest.raises(ValueError, match='surrogate'):
        store.append('rec_surr', actor=Actor.user(), entry_type='author_note', summary='Bad \ud800 text')
    with pytest.raises(ValueError, match='surrogate'):
        store.append('rec_surr', actor=Actor.user(), entry_type='author_note', summary='Ok', details={'k': 'Bad \udfff'})
    with pytest.raises(ValueError, match='surrogate'):
        store.append(
            'rec_surr',
            actor=Actor.user(),
            entry_type='author_note',
            summary='Bad timestamp separator.',
            timestamp='2026-12-01\ud80010:00:00+00:00',
        )

    # Tampered JSONL containing an escaped unpaired surrogate must NOT crash verify/inspect/export.
    store.append(
        'rec_surr',
        actor=Actor.user(),
        entry_type='author_note',
        summary='Clean entry.',
        timestamp='2026-12-01T10:00:00+00:00',
    )
    log_path = tmp_path / 'records' / 'rec_surr' / LOG_FILENAME
    raw_line = log_path.read_text(encoding='utf-8').replace('Clean entry.', r'Bad \ud800 entry.')
    log_path.write_text(raw_line, encoding='utf-8')

    ver = store.verify('rec_surr')
    assert ver.valid is False
    assert any(i.code == 'invalid_entry' for i in ver.issues)
    inspected = store.inspect('rec_surr')
    assert inspected['verification']['valid'] is False
    html_out = store.export_html('rec_surr')
    md_out = store.export_markdown('rec_surr')
    assert 'Integrity warning:' in html_out
    assert 'invalid_entry' in md_out


def test_synchronized_read_retries_when_first_writer_creates_lock_mid_snapshot(tmp_path, monkeypatch):
    """An unlocked read discards its snapshot and retries under LOCK_SH if a writer creates .lock mid-read."""
    store = WorkRecordStore(tmp_path / 'records')
    store.append(
        'rec_race',
        actor=Actor.user(),
        entry_type='author_note',
        summary='Seed entry.',
        timestamp='2026-12-01T10:00:00+00:00',
    )
    rec_dir = tmp_path / 'records' / 'rec_race'
    lock_path = rec_dir / LOCK_FILENAME
    lock_path.unlink()  # Simulate pre-lock directory snapshot before first writer creates .lock.

    real_read = WorkRecordStore._read_and_verify_unlocked
    calls = {'count': 0}

    def racing_read(self, record_id, target_dir):
        calls['count'] += 1
        if calls['count'] == 1:
            # Simulate concurrent first writer creating .lock and removing pending.json mid-read.
            lock_path.write_bytes(b'')
            raise FileNotFoundError('Simulated concurrent pending.json unlink')
        return real_read(self, record_id, target_dir)

    monkeypatch.setattr(WorkRecordStore, '_read_and_verify_unlocked', racing_read)
    res = store.verify('rec_race')
    assert res.valid is True
    assert res.entry_count == 1
    assert calls['count'] == 2


def test_synchronized_read_discards_stale_non_raising_snapshot_when_lock_appears(tmp_path, monkeypatch):
    """If an unlocked read returns a stale snapshot without raising while .lock appears, discard & retry under LOCK_SH."""
    from book_library.work_record.models import VerificationResult

    store = WorkRecordStore(tmp_path / 'records')
    store.append(
        'rec_stale',
        actor=Actor.user(),
        entry_type='author_note',
        summary='Real entry.',
        timestamp='2026-12-01T10:00:00+00:00',
    )
    rec_dir = tmp_path / 'records' / 'rec_stale'
    lock_path = rec_dir / LOCK_FILENAME
    lock_path.unlink()

    real_read = WorkRecordStore._read_and_verify_unlocked
    calls = {'count': 0}

    def stale_then_fresh(self, record_id, target_dir):
        calls['count'] += 1
        if calls['count'] == 1:
            # Concurrent writer creates .lock mid-read, and unlocked snapshot saw stale empty state.
            lock_path.write_bytes(b'')
            return (
                VerificationResult(
                    record_id=record_id,
                    valid=True,
                    status='empty',
                    entry_count=0,
                    head_seq=0,
                    head_hash=GENESIS_HASH,
                    issues=(),
                ),
                [],
            )
        return real_read(self, record_id, target_dir)

    monkeypatch.setattr(WorkRecordStore, '_read_and_verify_unlocked', stale_then_fresh)
    res = store.verify('rec_stale')
    assert calls['count'] == 2
    assert res.valid is True
    assert res.entry_count == 1


def test_recovery_fsyncs_log_before_head_commit_and_recover_locks_existing_records(tmp_path, monkeypatch):
    """Recovery fsyncs entries.jsonl before head.json, _write_lock fsyncs created dirs, and recover() runs inside _write_lock."""
    import contextlib
    import os
    from book_library.work_record import store as store_mod

    # 1. Verify first directory creation fsyncs both base_dir.parent and base_dir via directory FDs.
    base_dir = tmp_path / 'records'
    store = WorkRecordStore(base_dir)
    fsynced_inodes: list[tuple[int, int]] = []
    real_fsync = os.fsync

    def record_inode_fsync(fd):
        st = os.fstat(fd)
        fsynced_inodes.append((st.st_dev, st.st_ino))
        return real_fsync(fd)

    monkeypatch.setattr(os, 'fsync', record_inode_fsync)
    e1 = store.append(
        'rec_sync',
        actor=Actor.user(),
        entry_type='author_note',
        summary='Committed entry 1.',
        timestamp='2026-12-01T10:00:00+00:00',
    )
    parent_st = os.stat(base_dir.parent)
    base_st = os.stat(base_dir)
    assert (parent_st.st_dev, parent_st.st_ino) in fsynced_inodes
    assert (base_st.st_dev, base_st.st_ino) in fsynced_inodes

    # 2. Verify recovery fsyncs the entries.jsonl FD itself BEFORE writing head.json.
    rec_dir = base_dir / 'rec_sync'
    staged = build_entry(
        record_id='rec_sync',
        seq=2,
        prev_hash=e1.content_hash,
        actor=Actor.user(),
        entry_type='author_note',
        summary='Full staged line awaiting fsync and head commit.',
        timestamp='2026-12-01T10:05:00+00:00',
    )
    pending = build_pending(
        record_id='rec_sync',
        expected_entry_count=1,
        expected_head_seq=1,
        expected_head_hash=e1.content_hash,
        entry=staged,
    )
    (rec_dir / PENDING_FILENAME).write_text(json.dumps(pending) + '\n', encoding='utf-8')
    with (rec_dir / LOG_FILENAME).open('ab') as log_f:
        log_f.write((canonical_json(staged.to_dict()) + '\n').encode('utf-8'))

    log_st = os.stat(rec_dir / LOG_FILENAME)
    log_inode = (log_st.st_dev, log_st.st_ino)
    events: list[str] = []
    real_atomic = store_mod._atomic_write_json

    def traced_fsync(fd):
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) == log_inode:
            events.append('fsync:log')
        return real_fsync(fd)

    def traced_atomic(path, payload):
        events.append(f'atomic:{path.name}')
        return real_atomic(path, payload)

    monkeypatch.setattr(os, 'fsync', traced_fsync)
    monkeypatch.setattr(store_mod, '_atomic_write_json', traced_atomic)

    res = store.recover('rec_sync')
    assert res.valid is True
    assert res.entry_count == 2
    assert 'fsync:log' in events
    assert f'atomic:{HEAD_FILENAME}' in events
    assert events.index('fsync:log') < events.index(f'atomic:{HEAD_FILENAME}')

    # 3. Absent record recover() returns empty without creating files or delegating to verify().
    def fail_verify(*_args, **_kwargs):
        pytest.fail('recover() on an absent record must not delegate to read-only verify()')

    monkeypatch.setattr(WorkRecordStore, 'verify', fail_verify)
    absent = store.recover('rec_nonexistent')
    assert absent.valid is True
    assert absent.status == 'empty'
    assert not (base_dir / 'rec_nonexistent').exists()

    # 4. Existing record recover() executes _recover_pending_unlocked while _write_lock is actively held.
    in_write_lock = {'held': False}
    recover_calls: list[bool] = []
    real_write_lock = WorkRecordStore._write_lock
    real_recover_unlocked = WorkRecordStore._recover_pending_unlocked

    @contextlib.contextmanager
    def traced_write_lock(self, target_dir):
        with real_write_lock(self, target_dir):
            in_write_lock['held'] = True
            try:
                yield
            finally:
                in_write_lock['held'] = False

    def traced_recover_unlocked(self, record_id, target_dir):
        recover_calls.append(in_write_lock['held'])
        return real_recover_unlocked(self, record_id, target_dir)

    monkeypatch.setattr(WorkRecordStore, '_write_lock', traced_write_lock)
    monkeypatch.setattr(WorkRecordStore, '_recover_pending_unlocked', traced_recover_unlocked)
    assert store.recover('rec_sync').valid is True
    assert recover_calls == [True]
    assert in_write_lock['held'] is False


@pytest.mark.parametrize('err_code', ['EBADF', 'EINVAL', 'EOPNOTSUPP'])
def test_fsync_dir_propagates_fsync_errors_honestly(tmp_path, monkeypatch, err_code):
    """_fsync_dir must propagate os.fsync OSErrors rather than silently claiming durability."""
    import errno
    import os
    from book_library.work_record.store import _fsync_dir

    code = getattr(errno, err_code)

    def fail_fsync(_fd):
        raise OSError(code, f'Simulated {err_code}')

    monkeypatch.setattr(os, 'fsync', fail_fsync)
    with pytest.raises(OSError) as exc_info:
        _fsync_dir(tmp_path)
    assert exc_info.value.errno == code

