"""The command-line path preserves the same source and use scopes as the reader."""
import json

from book_library.cli import parser, run
from test_unit_reading import unit_book


def test_cli_selects_exact_source_and_records_resolved_selection_scope(tmp_path):
    lib, work_id, units = unit_book(tmp_path)
    def command(*args):
        return run(parser().parse_args(['--root', str(tmp_path / 'books'), *args]))
    outline = command('contents', work_id)
    assert outline['nodes']
    unit_id = next(unit['id'] for unit in units if unit['title'] == 'Chapter 1')
    reading = command('read-unit', unit_id)
    block = next(block for block in reading['blocks'] if 'naïve café' in block['text'])
    start = block['text'].index('naïve')
    selected = command('create-selection', unit_id, '--ranges', json.dumps([{'block_id': block['id'], 'start': start, 'end': start + 10}]))
    assert selected['quotation'] == 'naïve café'
    assert command('cite-selection', selected['id'])['target_scope'] == 'selection'
    assert command('cite-unit', unit_id)['target_scope'] == 'unit'
    assert lib.usage() == []
    command('usage', 'record', '--event', json.dumps({'target_scope': 'selection', 'target_id': selected['id'], 'work_id': 'forged', 'attribution': 'Forged Author', 'kind': 'used', 'purpose': 'research'}))
    saved = lib.usage()[0]
    assert saved['target_scope'] == 'selection'
    assert saved['selection_id'] == selected['id']
    assert saved['work_id'] == work_id
    assert saved.get('attribution') != 'Forged Author'


def test_cli_create_selection_receipt_logs_with_agent_attribution_and_resolves(tmp_path):
    lib, work_id, units = unit_book(tmp_path)
    course = lib.create_course(term='Spring 2027', title='Receipt Seminar')
    enabled_proj = lib.create_project(title='Enabled Essay', course_id=course['id'])
    disabled_proj = lib.create_project(title='Unlogged Notes', work_record_enabled=False)

    def command(*args):
        return run(parser().parse_args(['--root', str(tmp_path / 'books'), *args]))

    unit_id = next(unit['id'] for unit in units if unit['title'] == 'Chapter 1')
    reading = command('read-unit', unit_id)
    block = next(block for block in reading['blocks'] if 'naïve café' in block['text'])
    start = block['text'].index('naïve')
    ranges_json = json.dumps([{'block_id': block['id'], 'start': start, 'end': start + 10}])

    # Unlogged when work_record_enabled is False, still returns structured receipt.
    unlogged = command(
        'create-selection',
        unit_id,
        '--ranges',
        ranges_json,
        '--project',
        disabled_proj['id'],
        '--agent-name',
        'codex',
        '--json',
    )
    assert unlogged['receipt_id'].startswith('receipt_')
    assert unlogged['quotation_receipt']['receipt_id'] == unlogged['receipt_id']
    assert 'work_record_entry' not in unlogged
    assert not (lib.state / 'work-records' / f"{disabled_proj['id']}.jsonl").exists()

    # Logged cleanly to enabled Project work record with proper agent attribution.
    logged = command(
        'create-selection',
        unit_id,
        '--ranges',
        ranges_json,
        '--project',
        enabled_proj['id'],
        '--agent-name',
        'antigravity',
        '--json',
    )
    entry = logged['work_record_entry']
    assert entry['entry_type'] == 'agent_selection'
    assert entry['actor']['kind'] == 'agent'
    assert entry['actor']['name'] == 'antigravity'
    assert entry['details']['receipt_id'] == logged['receipt_id']
    assert entry['details']['quotation_sha256'] == logged['quotation_sha256']

    # Resolve via receipt ID, selection ID, inline JSON, and --file.
    resolved_id = command(
        'selection',
        'resolve',
        logged['receipt_id'],
        '--project',
        enabled_proj['id'],
        '--agent-name',
        'antigravity',
        '--json',
    )
    assert resolved_id['resolved'] is True
    assert resolved_id['status'] == 'resolved'
    assert resolved_id['receipt_id'] == logged['receipt_id']

    receipt_file = tmp_path / 'receipt.json'
    receipt_file.write_text(json.dumps(logged['quotation_receipt']), encoding='utf-8')
    resolved_file = command('selection', 'resolve', '--file', str(receipt_file), '--json')
    assert resolved_file['resolved'] is True
    assert resolved_file['quotation'] == 'naïve café'

    wr = lib.project_work_record(enabled_proj['id'])
    resolve_entries = [e for e in wr['entries'] if e['details'].get('cli_command') == 'selection-resolve']
    assert len(resolve_entries) == 1
    assert resolve_entries[0]['actor']['name'] == 'antigravity'
    assert resolve_entries[0]['details']['receipt_id'] == logged['receipt_id']
    assert resolve_entries[0]['details']['resolved'] is True
