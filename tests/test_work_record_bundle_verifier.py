"""Tests for work-record bundle test vectors, CLI `verify-bundle`, and verifier HTML parity."""
from __future__ import annotations

import ast
import base64
import hashlib
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import sys
import typing

import pytest

from book_library.cli import main as cli_main, parser as cli_parser
from book_library.work_record import (
    BUNDLE_HTML_FILENAME,
    BUNDLE_MANIFEST_FILENAME,
    FIXED_BUNDLE_LIMITATIONS_STATEMENT,
    REDACTED_BUNDLE_NOTICE,
    Actor,
    ExportContext,
    GENESIS_HASH,
    build_bundle_contents,
    build_bundle_zip_bytes,
    build_entry,
    build_head,
    canonical_json,
    compute_content_hash,
    format_bundle_verification_text,
    parse_strict_json,
    verify_bundle_directory,
    verify_bundle_manifest,
    verify_chain,
)
from test_service import docx, seed

VECTORS_PATH = Path(__file__).resolve().parent / 'vectors' / 'work_record_bundle_vectors.json'
VERIFIER_HTML_PATH = Path(__file__).resolve().parents[1] / 'examples' / 'work-record-verifier.html'


def _load_vectors() -> dict:
    return json.loads(VECTORS_PATH.read_text(encoding='utf-8'))


def _materialize_bundle(vectors: dict, vec: dict, target_dir: Path) -> Path:
    base_map = vectors['base_bundles'][vec['base']]
    omit = set(vec.get('omit') or [])
    overrides = vec.get('override_files_b64') or {}
    merged = {k: v for k, v in base_map.items() if k not in omit}
    merged.update(overrides)
    for rel, b64 in merged.items():
        dest = target_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(base64.b64decode(b64))
    return target_dir


def _cli_main(monkeypatch, capsys, *argv: str) -> tuple[int, str, str]:
    monkeypatch.setattr(sys, 'argv', ['library', *argv])
    code = cli_main()
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_work_record_package_pure_stdlib_and_type_hints():
    pkg = Path(__file__).resolve().parents[1] / 'src' / 'book_library' / 'work_record'
    for py_file in sorted(pkg.glob('*.py')):
        tree = ast.parse(py_file.read_text(encoding='utf-8'), str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                top = (node.module or '').split('.')[0]
                if node.level == 0 and (top == 'book_library' or (top and top not in sys.stdlib_module_names)):
                    raise AssertionError(f'{py_file.name}: disallowed import {node.module}')
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split('.')[0]
                    if top == 'book_library' or top not in sys.stdlib_module_names:
                        raise AssertionError(f'{py_file.name}: disallowed import {alias.name}')

    for mod_name in (
        'book_library.work_record.bundle',
        'book_library.work_record_cli',
        'book_library.cli',
    ):
        mod = __import__(mod_name, fromlist=['*'])
        for obj in vars(mod).values():
            if getattr(obj, '__module__', '') == mod_name and callable(obj) and not isinstance(obj, type):
                typing.get_type_hints(obj)


def test_shared_canonical_json_vectors():
    vectors = _load_vectors()
    for vec in vectors['canonical_json_vectors']:
        parsed = parse_strict_json(vec['raw_json'])
        canon = canonical_json(parsed)
        assert canon == vec['expected_canonical_json'], vec['id']
        digest = hashlib.sha256(canon.encode('utf-8')).hexdigest()
        assert digest == vec['expected_sha256'], vec['id']


def test_shared_negative_json_vectors():
    vectors = _load_vectors()
    for vec in vectors['negative_json_vectors']:
        if vec['stage'] == 'parse':
            with pytest.raises(ValueError):
                parse_strict_json(vec['raw_json'])
        else:
            parsed = parse_strict_json(vec['raw_json'])
            with pytest.raises(ValueError):
                compute_content_hash(parsed)


@pytest.mark.parametrize(
    'vector_id',
    [v['id'] for v in json.loads(VECTORS_PATH.read_text(encoding='utf-8'))['bundle_vectors']],
)
def test_shared_bundle_vectors_directory_and_cli_verify_bundle(
    tmp_path: Path,
    monkeypatch,
    capsys,
    vector_id: str,
):
    vectors = _load_vectors()
    vec = next(v for v in vectors['bundle_vectors'] if v['id'] == vector_id)
    bundle_dir = _materialize_bundle(vectors, vec, tmp_path / vector_id)
    fp = vec['fingerprint']

    dir_res = verify_bundle_directory(bundle_dir, fingerprint=fp)
    assert dir_res['valid'] is vec['expected_valid'], dir_res
    assert dir_res['status'] == vec['expected_status']
    assert dir_res['bundle_integrity_valid'] is vec['expected_bundle_integrity_valid']
    assert dir_res['source_record_valid'] is vec['expected_source_record_valid']
    assert len(dir_res['redacted_gaps']) == vec['expected_redacted_gap_count']
    assert dir_res['limitations_statement'] == FIXED_BUNDLE_LIMITATIONS_STATEMENT

    if vec['expected_fingerprint_valid'] is None:
        assert dir_res['fingerprint_verification'] is None
    else:
        assert dir_res['fingerprint_verification'] is not None
        assert dir_res['fingerprint_verification']['valid'] is vec['expected_fingerprint_valid']
        if vec['expected_entries_added_since'] is not None:
            assert dir_res['fingerprint_verification']['entries_added_since'] == vec['expected_entries_added_since']
            assert dir_res['fingerprint_verification']['append_only'] is True
        if vec.get('expected_crossed_redacted_gaps'):
            assert dir_res['fingerprint_verification']['crossed_redacted_gaps'] is True
            assert dir_res['fingerprint_verification']['crossed_redacted_count'] >= 1
            assert 'withheld' in dir_res['fingerprint_verification']['message']
            assert 'across' in dir_res['report']['fingerprint']['summary']
        elif dir_res['fingerprint_verification'] is not None and dir_res['fingerprint_verification']['valid']:
            assert not dir_res['fingerprint_verification'].get('crossed_redacted_gaps')

    if vector_id == 'tampered_seal_seq_card_fail':
        assert dir_res['report']['seals'][0]['status'] == 'fail'
    if vector_id == 'tampered_seal_and_att_backing_entries':
        assert dir_res['report']['seals'][0]['status'] == 'fail'
        assert dir_res['report']['attachments'][0]['status'] == 'fail'
        assert len(dir_res['issues']) >= 2
    if vector_id == 'tampered_entry_content':
        assert dir_res['report']['chain']['verified_unredacted_count'] == 4

    if vec['expected_causes']:
        observed_causes = {iss['cause'] for iss in dir_res['issues']}
        for expected_cause in vec['expected_causes']:
            assert expected_cause in observed_causes, (vector_id, dir_res['issues'])

    cli_args = ['--root', str(tmp_path / 'unused-lib'), 'work-record', 'verify-bundle', str(bundle_dir)]
    if fp is not None:
        cli_args.extend(['--against', fp])
    code_json, out_json, err_json = _cli_main(monkeypatch, capsys, *cli_args, '--json')
    assert code_json == (0 if vec['expected_valid'] else 1), err_json
    parsed_cli = json.loads(out_json)
    assert parsed_cli['valid'] == dir_res['valid']
    assert parsed_cli['status'] == dir_res['status']
    assert parsed_cli['report']['overall']['verdict'] == ('PASS' if vec['expected_valid'] else 'FAIL')

    code_txt, out_txt, err_txt = _cli_main(monkeypatch, capsys, *cli_args)
    assert code_txt == (0 if vec['expected_valid'] else 1), err_txt
    for marker in (
        '1. Overall result',
        '2. Record integrity',
        '3. Seal and submitted file',
        '4. Each attachment',
        '5. Optional pasted Record stamp',
        '6. What could not be checked',
        '7. What this Record packet cannot prove',
        FIXED_BUNDLE_LIMITATIONS_STATEMENT,
    ):
        assert marker in out_txt
    for iss in dir_res['issues']:
        assert iss['message'] in out_txt


def test_verify_bundle_manifest_allows_redacted_last_entry_without_false_timestamp_mismatch():
    rec_id = 'proj_last_redacted'
    e1 = build_entry(
        record_id=rec_id,
        seq=1,
        prev_hash=GENESIS_HASH,
        actor=Actor.user('Author', 'author'),
        entry_type='author_note',
        category='author_work',
        attestation='user_attested',
        timestamp='2026-12-01T10:00:00+00:00',
        entry_id='wre_last_1',
        summary='First entry.',
    )
    e2 = build_entry(
        record_id=rec_id,
        seq=2,
        prev_hash=e1.content_hash,
        actor=Actor.user('Author', 'author'),
        entry_type='author_note',
        category='author_work',
        attestation='user_attested',
        timestamp='2026-12-01T11:00:00+00:00',
        entry_id='wre_last_2',
        summary='Last entry.',
    )
    head_obj = build_head(
        record_id=rec_id,
        entry_count=2,
        head_seq=2,
        head_hash=e2.content_hash,
        updated_at=e2.timestamp,
    )
    manifest = {
        'schema_version': 1,
        'bundle_format_version': 1,
        'record_id': rec_id,
        'export_scope': 'all',
        'content_withheld': True,
        'chain': {
            'genesis_hash': GENESIS_HASH,
            'entry_count': 2,
            'head_seq': 2,
            'head_hash': e2.content_hash,
            'head': head_obj,
            'entries': [
                {
                    'seq': 1,
                    'entry_id': e1.entry_id,
                    'redacted': False,
                    'prev_hash': e1.prev_hash,
                    'content_hash': e1.content_hash,
                    'entry': e1.to_dict(),
                },
                {
                    'seq': 2,
                    'entry_id': e2.entry_id,
                    'redacted': True,
                    'prev_hash': e2.prev_hash,
                    'content_hash': e2.content_hash,
                    'redaction_notice': REDACTED_BUNDLE_NOTICE,
                    'redaction_ids': ['wre_fake_red'],
                },
            ],
        },
        'files': [
            {'path': BUNDLE_HTML_FILENAME, 'role': 'bundle_html', 'media_type': 'text/html', 'byte_size': 1, 'sha256': 'a' * 64},
            {'path': 'index.md', 'role': 'bundle_markdown', 'media_type': 'text/markdown', 'byte_size': 1, 'sha256': 'b' * 64},
        ],
        'attachments': [],
        'submission_seals': [],
        'submission_seal': None,
    }
    # Force content_withheld=False to exercise chain.head timestamp check when last entry is redacted.
    manifest['content_withheld'] = False
    res = verify_bundle_manifest(manifest)
    assert not any(iss['code'] == 'head_timestamp_mismatch' for iss in res['issues'])


def test_real_synthetic_seal_and_export_bundle_verified_by_cli_and_excludes_verifier(
    tmp_path: Path,
    monkeypatch,
    capsys,
):
    root = tmp_path / 'books'
    src_docx = docx(root / 'Fixture' / 'Source.docx', [('Heading1', 'Chapter 1'), 'Copper birds by the river.'])
    lib = seed(root, [{'title': 'River Notes', 'author': 'J. Author', 'paths': [src_docx]}])
    course = lib.create_course(term='Spring 2027', title='Ethics Seminar', ai_policy='Disclose AI assistance.')
    proj = lib.create_project(title='CLI Parity Paper', course_id=course['id'])
    pid = proj['id']

    sub_docx = tmp_path / 'final.docx'
    docx(sub_docx, [('Heading1', 'Final'), 'Synthetic submitted essay text.'])

    code_seal, out_seal, err_seal = _cli_main(
        monkeypatch,
        capsys,
        '--root',
        str(root),
        'work-record',
        'seal-submission',
        pid,
        '--file',
        str(sub_docx),
        '--disclosure',
        'Synthetic disclosure statement.',
        '--json',
    )
    assert code_seal == 0, err_seal
    fp = json.loads(out_seal)['fingerprint']

    out_zip = tmp_path / 'bundle.zip'
    out_dir = tmp_path / 'bundle-dir'
    code_exp, _out_exp, err_exp = _cli_main(
        monkeypatch,
        capsys,
        '--root',
        str(root),
        'work-record',
        'export-bundle',
        pid,
        '--output',
        str(out_zip),
        '--output-dir',
        str(out_dir),
        '--json',
    )
    assert code_exp == 0, err_exp

    # Exported bundles never include the verifier HTML or any <script> tags.
    assert not (out_dir / 'work-record-verifier.html').exists()
    bundle_html = (out_dir / BUNDLE_HTML_FILENAME).read_text(encoding='utf-8')
    assert '<script' not in bundle_html.lower()

    for target in (out_dir, out_zip):
        for flag_args in ([str(target)], ['--bundle', str(target)], ['--file', str(target)]):
            code_v, out_v, err_v = _cli_main(
                monkeypatch,
                capsys,
                '--root',
                str(root),
                'work-record',
                'verify-bundle',
                *flag_args,
                '--against',
                fp,
                '--json',
            )
            assert code_v == 0, err_v
            ver = json.loads(out_v)
            assert ver['valid'] is True
            assert ver['fingerprint_verification']['valid'] is True
            assert ver['fingerprint_verification']['entries_added_since'] == 1
            assert ver['report']['overall']['verdict'] == 'PASS'
            assert ver['report']['overall']['files_checked'] is True
            assert '7. What this Record packet cannot prove' in format_bundle_verification_text(ver)

    manifest_only = verify_bundle_manifest(json.loads((out_dir / BUNDLE_MANIFEST_FILENAME).read_text(encoding='utf-8')))
    assert manifest_only['valid'] is True
    assert manifest_only['report']['overall']['files_checked'] is False
    assert 'manifest and record only' in manifest_only['report']['overall']['headline']


def test_verify_bundle_cli_enforces_agent_policy_and_handles_corrupt_zip_structurally(
    tmp_path: Path,
    monkeypatch,
    capsys,
):
    root = tmp_path / 'books'
    src_docx = docx(root / 'Fixture' / 'Source.docx', [('Heading1', 'Chapter 1'), 'Copper birds by the river.'])
    lib = seed(root, [{'title': 'River Notes', 'author': 'J. Author', 'paths': [src_docx]}])
    course = lib.create_course(term='Spring 2027', title='Ethics Seminar', ai_policy='Disclose AI assistance.')
    proj = lib.create_project(
        title='Policy Test Paper',
        course_id=course['id'],
        ai_policy_restrictions={'forbid_all_ai': True},
    )
    bundle = lib.export_submission_bundle(proj['id'], fmt='zip')
    ok_zip = tmp_path / 'ok.zip'
    ok_zip.write_bytes(build_bundle_zip_bytes(bundle['files']))

    monkeypatch.setenv('LIBRARY_PROJECT', proj['id'])
    code_refused, _out_ref, err_ref = _cli_main(
        monkeypatch,
        capsys,
        '--root',
        str(root),
        'work-record',
        'verify-bundle',
        '--bundle',
        str(ok_zip),
        '--agent-name',
        'codex-agent',
        '--json',
    )
    monkeypatch.delenv('LIBRARY_PROJECT', raising=False)
    assert code_refused == 1
    ref_payload = json.loads(err_ref)
    assert ref_payload['code'] == 'policy_refused'
    assert 'forbid_all_ai' in json.dumps(ref_payload)

    corrupt_zip = tmp_path / 'corrupt.zip'
    corrupt_zip.write_bytes(b'PK-NOT-A-VALID-ZIP-ARCHIVE')
    code_corrupt, out_corrupt, err_corrupt = _cli_main(
        monkeypatch,
        capsys,
        '--root',
        str(root),
        'work-record',
        'verify-bundle',
        str(corrupt_zip),
        '--json',
    )
    assert code_corrupt == 1, err_corrupt
    parsed_corrupt = json.loads(out_corrupt)
    assert parsed_corrupt['valid'] is False
    assert parsed_corrupt['issues'][0]['code'] == 'unreadable_bundle'
    assert parsed_corrupt['issues'][0]['cause'] == 'altered'
    assert parsed_corrupt['report']['overall']['verdict'] == 'FAIL'
    assert parsed_corrupt['limitations_statement'] == FIXED_BUNDLE_LIMITATIONS_STATEMENT


def test_verify_bundle_cli_rejects_symlinks_missing_and_non_zip(tmp_path: Path, monkeypatch, capsys):
    real_dir = tmp_path / 'real-dir'
    real_dir.mkdir()
    sym_dir = tmp_path / 'sym-dir'
    sym_dir.symlink_to(real_dir)

    code_sym, _out, err_sym = _cli_main(
        monkeypatch,
        capsys,
        '--root',
        str(tmp_path),
        'work-record',
        'verify-bundle',
        str(sym_dir),
        '--json',
    )
    assert code_sym == 1
    assert 'symbolic link' in err_sym

    txt_file = tmp_path / 'not-a-zip.txt'
    txt_file.write_text('hello', encoding='utf-8')
    code_txt, _out2, err_txt = _cli_main(
        monkeypatch,
        capsys,
        '--root',
        str(tmp_path),
        'work-record',
        'verify-bundle',
        str(txt_file),
        '--json',
    )
    assert code_txt == 1
    assert '.zip' in err_txt

    code_missing, _out3, err_missing = _cli_main(
        monkeypatch,
        capsys,
        '--root',
        str(tmp_path),
        'work-record',
        'verify-bundle',
        str(tmp_path / 'does-not-exist'),
        '--json',
    )
    assert code_missing == 1
    assert 'does not exist' in err_missing

    code_bad_against, _out4, err_bad_against = _cli_main(
        monkeypatch,
        capsys,
        '--root',
        str(tmp_path),
        'work-record',
        'show',
        'p1',
        '--against',
        'RRFP1',
    )
    assert code_bad_against == 1
    assert 'only supported on work-record verify' in err_bad_against


class _VerifierHtmlAuditParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.external_urls: list[str] = []
        self.csp_values: list[str] = []
        self.h1_count = 0
        self.script_count = 0
        self.style_count = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        attr_map = {k.lower(): (v or '') for k, v in attrs}
        if lower == 'h1':
            self.h1_count += 1
        elif lower == 'script':
            self.script_count += 1
            if 'src' in attr_map:
                self.external_urls.append(attr_map['src'])
        elif lower == 'style':
            self.style_count += 1
        elif lower == 'meta' and attr_map.get('http-equiv', '').lower() == 'content-security-policy':
            self.csp_values.append(attr_map.get('content', ''))
        for attr in ('href', 'src', 'action'):
            val = attr_map.get(attr, '').strip()
            if val.lower().startswith(('http://', 'https://', '//')):
                self.external_urls.append(val)


def test_verifier_html_is_self_contained_with_csp_and_matches_limitations_statement():
    html_text = VERIFIER_HTML_PATH.read_text(encoding='utf-8')
    inspector = _VerifierHtmlAuditParser()
    inspector.feed(html_text)
    assert inspector.h1_count == 1
    assert inspector.script_count == 1
    assert inspector.style_count == 1
    assert inspector.external_urls == []
    assert inspector.csp_values
    csp = inspector.csp_values[0].lower()
    assert "default-src 'none'" in csp
    assert "connect-src 'none'" in csp
    assert "img-src 'none'" in csp
    assert "base-uri 'none'" in csp
    assert "form-action 'none'" in csp
    assert FIXED_BUNDLE_LIMITATIONS_STATEMENT in html_text
    assert 'sha256PureJs' in html_text
    assert 'innerHTML' not in html_text
    assert 'outerHTML' not in html_text
    assert 'insertAdjacentHTML' not in html_text
