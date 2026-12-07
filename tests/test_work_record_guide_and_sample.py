"""Tests for the student/instructor work-record guide, limitations parity, and synthetic sample Record packet."""
from __future__ import annotations

from html.parser import HTMLParser
import importlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sys
import typing

import pytest

from book_library.cli import main as cli_main, parser as cli_parser
from book_library.work_record import (
    Actor,
    BUNDLE_HOW_TO_CHECK_FILENAME,
    BUNDLE_HTML_FILENAME,
    BUNDLE_MANIFEST_FILENAME,
    BUNDLE_MARKDOWN_FILENAME,
    DISCLOSURE_REFERENCE_PREFIX,
    ExportContext,
    FIXED_BUNDLE_LIMITATIONS_STATEMENT,
    REDACTED_BUNDLE_NOTICE,
    WorkRecordStore,
    build_guided_disclosure_template,
    compute_ai_activity_tallies,
    render_html,
    render_markdown,
    summarize_entries,
    verify_bundle_directory,
    verify_bundle_zip,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
GUIDE_PATH = REPO_ROOT / 'docs' / 'work-record-guide.md'
FORMAT_DOC_PATH = REPO_ROOT / 'docs' / 'work-record-bundle-format.md'
LIMITATIONS_DOC_PATH = REPO_ROOT / 'docs' / 'limitations.md'
QUICKSTART_DOC_PATH = REPO_ROOT / 'docs' / 'quickstart.md'
USING_DOC_PATH = REPO_ROOT / 'docs' / 'using-the-library.md'
README_PATH = REPO_ROOT / 'README.md'
VERIFIER_HTML_PATH = REPO_ROOT / 'examples' / 'work-record-verifier.html'
SAMPLE_PACKET_DIR = REPO_ROOT / 'examples' / 'work-record-sample-packet'
SAMPLE_MODULE_PATH = REPO_ROOT / 'src' / 'book_library' / 'sample_packet.py'

_STAMP_RE = re.compile(
    r'RRFP1 rec=[0-9a-f]{16} seq=[1-9][0-9]* sha256=[0-9a-f]{64} utc=\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z'
)


class _SampleHtmlSafetyParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.script_count = 0
        self.external_urls: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == 'script':
            self.script_count += 1
        for key, value in attrs:
            if key.lower() in {'href', 'src', 'action'}:
                val = (value or '').strip().lower()
                if val.startswith(('http://', 'https://', '//')):
                    self.external_urls.append(value or '')


def _cli_main(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *argv: str,
) -> tuple[int, str, str]:
    monkeypatch.setattr(sys, 'argv', ['library', *argv])
    code = cli_main()
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _extract_guide_sections(markdown_text: str) -> tuple[str, str, str]:
    students_marker = '\n## For students\n'
    instructors_marker = '\n## For instructors\n'
    sample_marker = '\n## Try the synthetic sample Record packet\n'
    s_idx = markdown_text.index(students_marker)
    i_idx = markdown_text.index(instructors_marker)
    t_idx = markdown_text.index(sample_marker)
    assert s_idx >= 0 and i_idx >= 0 and t_idx >= 0
    assert s_idx < i_idx < t_idx
    return markdown_text[s_idx:i_idx], markdown_text[i_idx:t_idx], markdown_text[t_idx:]


def test_cannot_prove_wording_parity_across_code_verifier_and_all_docs() -> None:
    guide_text = GUIDE_PATH.read_text(encoding='utf-8')
    students_part, instructors_part, _sample_part = _extract_guide_sections(guide_text)

    assert FIXED_BUNDLE_LIMITATIONS_STATEMENT in students_part
    assert FIXED_BUNDLE_LIMITATIONS_STATEMENT in instructors_part
    assert FIXED_BUNDLE_LIMITATIONS_STATEMENT in VERIFIER_HTML_PATH.read_text(encoding='utf-8')
    assert FIXED_BUNDLE_LIMITATIONS_STATEMENT in FORMAT_DOC_PATH.read_text(encoding='utf-8')
    assert FIXED_BUNDLE_LIMITATIONS_STATEMENT in LIMITATIONS_DOC_PATH.read_text(encoding='utf-8')
    assert FIXED_BUNDLE_LIMITATIONS_STATEMENT in USING_DOC_PATH.read_text(encoding='utf-8')
    assert FIXED_BUNDLE_LIMITATIONS_STATEMENT in (
        SAMPLE_PACKET_DIR / BUNDLE_HOW_TO_CHECK_FILENAME
    ).read_text(encoding='utf-8')


def test_guide_structure_accessibility_privacy_glossary_and_cli_examples() -> None:
    guide_text = GUIDE_PATH.read_text(encoding='utf-8')
    students_part, instructors_part, sample_part = _extract_guide_sections(guide_text)

    # Single h1 and monotonic heading hierarchy (never skipping levels) outside code fences.
    stripped = re.sub(r'```.*?```', '', guide_text, flags=re.S)
    headings = [
        (len(match.group(1)), match.group(2).strip())
        for match in re.finditer(r'^(#{1,6})\s+(.+)$', stripped, flags=re.M)
    ]
    assert sum(1 for lvl, _ in headings if lvl == 1) == 1
    assert headings[0][0] == 1
    for prev, curr in zip(headings, headings[1:]):
        assert curr[0] <= prev[0] + 1, f'Skipped heading level from {prev} to {curr}'

    # Plain-language glossary terms appear cleanly across the guide.
    for term in (
        'Project work record',
        'Record stamp',
        'work record reference',
        'Record packet',
        'Ready-to-submit check',
        'Assistant chat',
        'Submission seal',
        'Assistive technology',
        'Check & Proofread Studio',
        'Finish and submit',
        'Course chat',
        'Passage pointer',
        'suggested by the assistant, accepted by the author',
    ):
        assert term.lower() in guide_text.lower(), f'Missing domain term {term!r} in guide'

    # Privacy, assistive technology, two-minute instructor path, verdicts, and causes.
    lower = guide_text.lower()
    assert 'stored **project work record** stays in private storage on your own computer' in lower
    assert 'private, non-synced folder' in lower
    assert 'optional cloud ai feature' in lower
    assert '--export-scope all' in students_part
    assert 'select that matching export scope before exporting' in lower
    assert "stays on the student's own computer" in lower
    assert 'opaque record tag' in lower
    assert REDACTED_BUNDLE_NOTICE in guide_text
    assert 'content withheld in this record packet; not checkable here' in lower
    for term in ('read-aloud', 'text recognition', 'screen readers', 'magnification', 'speech-to-text'):
        assert term in lower
    assert 'never needs to name a disability, diagnosis, or accommodation' in lower

    # Instructor two-minute path covers all four required steps in order.
    step_markers = (
        '1. **Read the one-page Hybrid Process Summary:**',
        '2. **Open the no-install verifier page and pick the Record packet folder:**',
        "3. **Optionally paste the work record reference (Record stamp) from the paper's AI disclosure:**",
        '4. **Open the Evidence Appendix only if a question remains:**',
    )
    positions = [instructors_part.find(marker) for marker in step_markers]
    assert all(pos >= 0 for pos in positions), f'Missing instructor two-minute steps: {positions}'
    assert positions == sorted(positions)

    # All plain-language verifier verdicts and causes documented.
    for verdict in (
        '`PASS`',
        '`PASS (with redacted gaps)`',
        '`PASS (across N redacted gap(s))`',
        '`WITHHELD`',
        '`FAIL`',
    ):
        assert verdict in instructors_part, f'Missing verifier verdict {verdict} in instructor guide'
    for cause in ('altered', 'missing', 'rebuilt', 'not in this Record packet', 'not in this bundle'):
        assert f'`{cause}`' in instructors_part, f'Missing failure cause {cause} in instructor guide'

    # Every fenced `./bin/library ...` command in the guide parses cleanly against cli.parser().
    p = cli_parser()
    parsed_commands = 0
    for block in re.findall(r'```sh\n(.*?)```', guide_text, flags=re.S):
        for raw_line in block.splitlines():
            line = raw_line.strip()
            if not line or line.startswith('#'):
                continue
            for segment in line.split('&&'):
                seg = segment.strip()
                if not seg.startswith('./bin/library '):
                    continue
                tokens = shlex.split(seg)[1:]
                # Placeholder "$d" in one-liner represents a temp path argument.
                tokens = ['/tmp/sample-tampered' if tok == '$d' else tok for tok in tokens]
                p.parse_args(tokens)
                parsed_commands += 1
    assert parsed_commands >= 12, f'Expected >= 12 verified CLI commands in guide, found {parsed_commands}'

    # Linked from README and user docs at real scope.
    assert 'docs/work-record-guide.md' in README_PATH.read_text(encoding='utf-8')
    assert 'examples/work-record-sample-packet/index.html' in README_PATH.read_text(encoding='utf-8')
    assert 'work-record-guide.md' in QUICKSTART_DOC_PATH.read_text(encoding='utf-8')
    assert 'work-record-guide.md' in USING_DOC_PATH.read_text(encoding='utf-8')
    assert 'examples/work-record-sample-packet/index.html' in USING_DOC_PATH.read_text(encoding='utf-8')
    assert 'work-record-guide.md' in LIMITATIONS_DOC_PATH.read_text(encoding='utf-8')
    assert 'work-record-guide.md' in FORMAT_DOC_PATH.read_text(encoding='utf-8')
    assert 'examples/work-record-sample-packet/index.html' in FORMAT_DOC_PATH.read_text(encoding='utf-8')

    # Sample section cites two distinct non-placeholder Record stamps and a one-line tampering recipe.
    stamps = list(dict.fromkeys(_STAMP_RE.findall(sample_part)))
    assert len(stamps) == 2
    assert 'sample-tampered' in sample_part
    assert 'work-record sample-packet' in sample_part

    # Public hygiene: zero internal roadmap or issue-tracker labels in public guide/sample code.
    internal_label_re = re.compile(r'\b(?:Phase\s+[A-Z]\d*|Ticket\s+\d+|PR\s+#\d+)\b')
    for path in (GUIDE_PATH, SAMPLE_MODULE_PATH):
        content = path.read_text(encoding='utf-8')
        assert internal_label_re.search(content) is None, f'Internal roadmap label found in {path.name}'


def test_checked_in_synthetic_sample_packet_contents_safety_and_verification(tmp_path: Path) -> None:
    assert SAMPLE_PACKET_DIR.is_dir()
    for required in (
        BUNDLE_MANIFEST_FILENAME,
        BUNDLE_HTML_FILENAME,
        BUNDLE_MARKDOWN_FILENAME,
        BUNDLE_HOW_TO_CHECK_FILENAME,
    ):
        assert (SAMPLE_PACKET_DIR / required).is_file(), f'Missing {required} in sample Record packet'

    # Both HTML pages must contain zero <script> tags and zero external URLs.
    for html_name in (BUNDLE_HTML_FILENAME, BUNDLE_HOW_TO_CHECK_FILENAME):
        parser = _SampleHtmlSafetyParser()
        parser.feed((SAMPLE_PACKET_DIR / html_name).read_text(encoding='utf-8'))
        assert parser.script_count == 0, f'Found <script> tag in {html_name}'
        assert parser.external_urls == [], f'Found external URLs in {html_name}: {parser.external_urls}'

    # Rendered Markdown report has zero trailing whitespace and hydrates Citation draft + Suggested selection pointers.
    index_md = (SAMPLE_PACKET_DIR / BUNDLE_MARKDOWN_FILENAME).read_text(encoding='utf-8')
    trailing_ws_lines = [
        idx for idx, line in enumerate(index_md.splitlines(), start=1) if line != line.rstrip(' \t')
    ]
    assert trailing_ws_lines == [], f'Trailing whitespace in index.md lines: {trailing_ws_lines}'
    assert '(Citation draft)' in index_md
    assert '(Direct match, Local only — Passage pointer)' in index_md
    assert 'Assistant drafted Chicago 18 citation' in index_md
    assert 'Assistant suggested selection' in index_md
    assert '**Agent CLI source lookups & actions:** 1 (search: 1, read: 0, selection: 0, citation: 0, action: 0)' in index_md
    assert '**In-app assistant library tools:** 4 (search: 2, read: 0, citation: 1, suggested selection: 1)' in index_md
    assert '1 Agent CLI action' in index_md
    assert '4 library tool calls' in index_md
    assert 'Agent CLI citation drafting' not in index_md

    # Zero host filesystem paths, synthetic keys, or redacted personal details anywhere in checked-in sample.
    for file_path in SAMPLE_PACKET_DIR.rglob('*'):
        if not file_path.is_file():
            continue
        assert not file_path.is_symlink()
        text = file_path.read_text(encoding='utf-8')
        for leak in (
            '/Users/',
            '/var/folders/',
            '/private/var/',
            '/tmp/',
            'synthetic-sample-packet-key',
            'dentist appointment',
            'call family after class',
        ):
            assert leak not in text, f'Unexpected string {leak!r} in {file_path}'

    # Manifest exercises the full workflow: work notes, read-aloud, native Assistant chat with
    # activity-rule decline + Regenerate branch, Studio proofreading pass with withheld Local-only
    # quotation + Chicago 18 style note + confirmed decisions, Ready-to-submit check, redactions,
    # finalized disclosure with Work record reference, and Submission seal.
    manifest = json.loads((SAMPLE_PACKET_DIR / BUNDLE_MANIFEST_FILENAME).read_text(encoding='utf-8'))
    chain_items = manifest['chain']['entries']
    unredacted = [item['entry'] for item in chain_items if not item.get('redacted')]
    redacted_entries = [item for item in chain_items if item.get('redacted')]
    entry_types = {e['entry_type'] for e in unredacted}

    for expected_type in (
        'reading_marked',
        'selection_created',
        'quotation_verified',
        'work_note',
        'work_note_confirmed',
        'read_aloud',
        'evidence_attached',
        'assistant_chat_linked',
        'assistant_chat_user_turn',
        'assistant_chat_assistant_turn',
        'agent_search',
        'agent_citation',
        'agent_policy_refusal',
        'selection_suggested',
        'outgoing_check_match_found',
        'outgoing_text_withheld',
        'draft_snapshot',
        'ai_revision',
        'editorial_decision',
        'pre_submission_check',
        'ai_disclosure_finalized',
        'record_fingerprint_shared',
        'submission_seal',
        'redaction',
    ):
        assert expected_type in entry_types, f'Missing {expected_type!r} in sample Record packet'

    # Linked Course chat (whole-chat link preserving original timestamps + reading-room-course-v1).
    link_entries = [e for e in unredacted if e['entry_type'] == 'assistant_chat_linked']
    assert len(link_entries) == 1
    assert link_entries[0]['details']['source_home_kind'] == 'course'
    assert link_entries[0]['details']['turn_count'] == 2
    linked_turns = [
        e for e in unredacted
        if e['entry_type'] in ('assistant_chat_user_turn', 'assistant_chat_assistant_turn')
        and e['details'].get('linked_after_the_fact') is True
    ]
    assert len(linked_turns) == 2
    assert all(t['details'].get('instruction_version') == 'reading-room-course-v1' for t in linked_turns)

    # Native Project Assistant chat (reading-room-project-v4) includes Regenerate branch,
    # activity-rule decline, wording-free library research tools + Local-only Passage pointer,
    # and assistant-suggested selection accepted by the author.
    asst_turns = [e for e in unredacted if e['entry_type'] == 'assistant_chat_assistant_turn']
    live_asst_turns = [t for t in asst_turns if not t['details'].get('linked_after_the_fact')]
    assert len(live_asst_turns) >= 3
    assert all(t['details'].get('instruction_version') == 'reading-room-project-v4' for t in live_asst_turns)
    assert any(t['details'].get('regenerates_turn_id') for t in live_asst_turns)
    assert any(t['details'].get('policy_decline_entry_ids') for t in live_asst_turns)
    assert any(
        any(p.get('pointer_only') is True and p.get('source_permission') == 'local_only'
            for p in (t['details'].get('passage_pointers') or []))
        for t in live_asst_turns
    )
    accepted_sugg_selections = [
        e for e in unredacted
        if e['entry_type'] == 'selection_created'
        and e['actor']['kind'] == 'user'
        and e['details'].get('provenance') == 'suggested by the assistant, accepted by the author'
    ]
    assert len(accepted_sugg_selections) == 1

    # Zero Local-only source wording inside any AI/chat/tool/withheld entry.
    for e in unredacted:
        if e['entry_type'] in ('selection_created', 'quotation_verified'):
            continue
        blob = json.dumps(e).lower()
        assert 'shared tables turn passing acquaintances' not in blob, (
            f'Local-only wording leaked into {e["entry_type"]} entry #{e["seq"]}'
        )
        assert 'lantern beacons shine across the quiet channel' not in blob, (
            f'Local-only channel text leaked into {e["entry_type"]} entry #{e["seq"]}'
        )

    # Studio proofreading pass uses Careful level + in-app studio producer + Local-only withheld event.
    studio_revisions = [
        e for e in unredacted
        if e['entry_type'] == 'ai_revision' and e.get('producer') == 'reading_room_studio_ai'
    ]
    assert len(studio_revisions) >= 1
    assert studio_revisions[0]['details'].get('level') == 'careful'

    # Ready-to-submit check passed cleanly with 2 quotations and 2 footnotes verified.
    rts_entries = [e for e in unredacted if e['entry_type'] == 'pre_submission_check']
    assert rts_entries[-1]['details']['ready'] is True
    assert rts_entries[-1]['details']['quotation_count'] == 2
    assert rts_entries[-1]['details']['quotation_open_discrepancies'] == 0
    assert rts_entries[-1]['details']['footnote_count'] == 2
    assert rts_entries[-1]['details']['footnote_open_mismatches'] == 0

    # Visible redactions: 1 redacted chain entry and 1 redacted attachment with hash-only notices.
    assert len(redacted_entries) == 1
    assert redacted_entries[0]['redaction_notice'] == REDACTED_BUNDLE_NOTICE
    redacted_atts = [att for att in manifest['attachments'] if att.get('redacted')]
    assert len(redacted_atts) == 1
    assert redacted_atts[0]['redaction_notice'] == REDACTED_BUNDLE_NOTICE

    # Finalized AI disclosure embeds the pre-seal Work record reference line.
    disc_entries = [e for e in unredacted if e['entry_type'] == 'ai_disclosure_finalized']
    assert DISCLOSURE_REFERENCE_PREFIX in disc_entries[-1]['details']['disclosure_text']

    # Verify checked-in sample packet against BOTH stamps quoted in docs/work-record-guide.md.
    guide_text = GUIDE_PATH.read_text(encoding='utf-8')
    _s, _i, sample_part = _extract_guide_sections(guide_text)
    early_stamp, disclosure_stamp = list(dict.fromkeys(_STAMP_RE.findall(sample_part)))

    ver_early = verify_bundle_directory(SAMPLE_PACKET_DIR, fingerprint=early_stamp)
    assert ver_early['valid'] is True, ver_early['issues']
    assert ver_early['fingerprint_verification']['valid'] is True
    assert ver_early['fingerprint_verification']['crossed_redacted_gaps'] is False
    assert 'Append-only since sequence #' in ver_early['report']['fingerprint']['summary']

    ver_disclosure = verify_bundle_directory(SAMPLE_PACKET_DIR, fingerprint=disclosure_stamp)
    assert ver_disclosure['valid'] is True, ver_disclosure['issues']
    assert ver_disclosure['fingerprint_verification']['valid'] is True
    assert ver_disclosure['fingerprint_verification']['crossed_redacted_gaps'] is True
    assert 'across 1 redacted' in ver_disclosure['report']['fingerprint']['summary']

    # Applying the documented one-line tamper mutation to a temp copy triggers FAIL (altered).
    tampered_copy = tmp_path / 'sample-tampered'
    shutil.copytree(SAMPLE_PACKET_DIR, tampered_copy)
    m_path = tampered_copy / BUNDLE_MANIFEST_FILENAME
    m_obj = json.loads(m_path.read_text(encoding='utf-8'))
    m_obj['chain']['entries'][0]['entry']['summary'] += ' (tampered)'
    m_path.write_text(json.dumps(m_obj, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    ver_tampered = verify_bundle_directory(tampered_copy, fingerprint=early_stamp)
    assert ver_tampered['valid'] is False
    assert 'altered' in ver_tampered['report']['overall']['causes']


def test_sample_packet_cli_generation_tampering_guards_isolation_and_aliases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out_dir = tmp_path / 'generated-sample'
    out_zip = tmp_path / 'generated-sample.zip'
    tampered_dir = tmp_path / 'generated-tampered'

    code, out, err = _cli_main(
        monkeypatch,
        capsys,
        'work-record',
        'sample-packet',
        '--output-dir',
        str(out_dir),
        '--output',
        str(out_zip),
        '--tampered-dir',
        str(tampered_dir),
        '--json',
    )
    assert code == 0, err
    payload = json.loads(out)
    assert payload['verification']['valid'] is True
    assert payload['disclosure_stamp_verification']['valid'] is True
    assert payload['tampered_verification']['valid'] is False
    assert 'altered' in payload['tampered_verification']['causes']
    assert payload['active_redaction_count'] == 2
    assert payload['withheld_quotation_count'] >= 1
    assert payload['disclosure_reference_line'].startswith(DISCLOSURE_REFERENCE_PREFIX)

    assert verify_bundle_directory(out_dir, fingerprint=payload['early_stamp'])['valid'] is True
    assert verify_bundle_directory(out_dir, fingerprint=payload['disclosure_stamp'])['valid'] is True
    assert verify_bundle_zip(out_zip, fingerprint=payload['early_stamp'])['valid'] is True
    assert verify_bundle_directory(tampered_dir, fingerprint=payload['early_stamp'])['valid'] is False

    # CLI verify-packet passes on clean copy and fails (exit 1) on tampered copy.
    code_ok, _out_ok, err_ok = _cli_main(
        monkeypatch,
        capsys,
        'work-record',
        'verify-packet',
        str(out_dir),
        '--against',
        payload['disclosure_stamp'],
    )
    assert code_ok == 0, err_ok

    code_bad, out_bad, _err_bad = _cli_main(
        monkeypatch,
        capsys,
        'work-record',
        'verify-packet',
        str(tampered_dir),
    )
    assert code_bad == 1
    assert 'FAIL' in out_bad
    assert 'altered' in out_bad

    # Legacy alias `sample-bundle` works identically.
    alias_dir = tmp_path / 'alias-sample'
    code_alias, out_alias, err_alias = _cli_main(
        monkeypatch,
        capsys,
        'work-record',
        'sample-bundle',
        '--output-dir',
        str(alias_dir),
        '--json',
    )
    assert code_alias == 0, err_alias
    assert json.loads(out_alias)['verification']['valid'] is True

    # Missing all destination flags is rejected.
    code_none, _out_none, err_none = _cli_main(
        monkeypatch,
        capsys,
        'work-record',
        'sample-packet',
        '--json',
    )
    assert code_none == 1
    assert '--output-dir' in err_none

    # Unexpected positional project_id is rejected cleanly.
    code_pos, _out_pos, err_pos = _cli_main(
        monkeypatch,
        capsys,
        'work-record',
        'sample-packet',
        'proj_unexpected',
        '--output-dir',
        str(tmp_path / 'unused-pos'),
        '--json',
    )
    assert code_pos == 1
    assert 'project_id' in err_pos
    assert not (tmp_path / 'unused-pos').exists()

    # --tampered-dir is rejected on non-sample actions.
    code_wrong, _out_wrong, err_wrong = _cli_main(
        monkeypatch,
        capsys,
        'work-record',
        'verify-packet',
        str(out_dir),
        '--tampered-dir',
        str(tmp_path / 'unused'),
    )
    assert code_wrong == 1
    assert '--tampered-dir' in err_wrong

    # Existing destination is rejected without overwriting.
    code_dup, _out_dup, err_dup = _cli_main(
        monkeypatch,
        capsys,
        'work-record',
        'sample-packet',
        '--output-dir',
        str(out_dir),
        '--json',
    )
    assert code_dup == 1
    assert 'already exists' in err_dup

    # Symlink destination is rejected without touching target.
    sym_dest = tmp_path / 'symlink-dest'
    sym_dest.symlink_to(tmp_path / 'nonexistent-target')
    code_sym, _out_sym, err_sym = _cli_main(
        monkeypatch,
        capsys,
        'work-record',
        'sample-packet',
        '--output-dir',
        str(sym_dest),
        '--json',
    )
    assert code_sym == 1
    assert 'symlink' in err_sym

    # Duplicate destinations rejected upfront with zero partial output.
    dup_dir = tmp_path / 'dup-dir'
    code_same, _out_same, err_same = _cli_main(
        monkeypatch,
        capsys,
        'work-record',
        'sample-packet',
        '--output-dir',
        str(dup_dir),
        '--tampered-dir',
        str(dup_dir),
        '--json',
    )
    assert code_same == 1
    assert 'distinct' in err_same
    assert not dup_dir.exists()

    # Nested destinations rejected in BOTH directions with zero partial output.
    nested_parent = tmp_path / 'nested-parent'
    nested_child = nested_parent / 'tampered'
    for first_flag, first_path, second_flag, second_path in (
        ('--output-dir', nested_parent, '--tampered-dir', nested_child),
        ('--output-dir', nested_child, '--tampered-dir', nested_parent),
        ('--output', tmp_path / 'sample.zip', '--output-dir', tmp_path / 'sample.zip' / 'nested'),
    ):
        code_nested, _out_nested, err_nested = _cli_main(
            monkeypatch,
            capsys,
            'work-record',
            'sample-packet',
            first_flag,
            str(first_path),
            second_flag,
            str(second_path),
            '--json',
        )
        assert code_nested == 1
        assert 'nested' in err_nested
        assert not first_path.exists()
        assert not second_path.exists()

    # Non-.zip --output path is rejected upfront before writing anything.
    bad_zip_path = tmp_path / 'sample.packet'
    code_bad_zip, _out_bad_zip, err_bad_zip = _cli_main(
        monkeypatch,
        capsys,
        'work-record',
        'sample-packet',
        '--output',
        str(bad_zip_path),
        '--json',
    )
    assert code_bad_zip == 1
    assert '.zip' in err_bad_zip
    assert not bad_zip_path.exists()

    # Volume-aware case-insensitivity check: probe actual tmp_path filesystem behavior rather than sys.platform.
    probe_lower = tmp_path / 'case_probe_marker'
    probe_upper = tmp_path / 'CASE_PROBE_MARKER'
    probe_lower.write_text('probe', encoding='utf-8')
    is_case_insensitive_fs = probe_upper.exists() and os.path.samefile(probe_lower, probe_upper)
    probe_lower.unlink()
    if is_case_insensitive_fs:
        case_a = tmp_path / 'CasePacket'
        case_b = tmp_path / 'casepacket' / 'tampered'
        code_case, _out_case, err_case = _cli_main(
            monkeypatch,
            capsys,
            'work-record',
            'sample-packet',
            '--output-dir',
            str(case_a),
            '--tampered-dir',
            str(case_b),
            '--json',
        )
        assert code_case == 1
        assert 'nested' in err_case
        assert not case_a.exists()

    # Symlinked TMPDIR resolves cleanly without tripping the attachment symlink guard.
    real_tmpdir = tmp_path / 'real-tmp'
    real_tmpdir.mkdir()
    sym_tmpdir = tmp_path / 'sym-tmp'
    sym_tmpdir.symlink_to(real_tmpdir)
    monkeypatch.setenv('TMPDIR', str(sym_tmpdir))
    sym_tmp_out = tmp_path / 'sample-from-sym-tmpdir'
    code_sym_tmp, out_sym_tmp, err_sym_tmp = _cli_main(
        monkeypatch,
        capsys,
        'work-record',
        'sample-packet',
        '--output-dir',
        str(sym_tmp_out),
        '--json',
    )
    monkeypatch.delenv('TMPDIR', raising=False)
    assert code_sym_tmp == 0, err_sym_tmp
    assert json.loads(out_sym_tmp)['verification']['valid'] is True

    # Pre-check rejects if ANY destination already exists before creating sibling outputs.
    partial_new = tmp_path / 'partial-new'
    code_partial, _out_partial, err_partial = _cli_main(
        monkeypatch,
        capsys,
        'work-record',
        'sample-packet',
        '--output-dir',
        str(partial_new),
        '--tampered-dir',
        str(out_dir),
        '--json',
    )
    assert code_partial == 1
    assert 'already exists' in err_partial
    assert not partial_new.exists()

    # Caller LIBRARY_PROJECT / LIBRARY_AGENT_NAME / provider / downloads env vars never leak or break generation.
    monkeypatch.setenv('LIBRARY_PROJECT', 'some-real-project')
    monkeypatch.setenv('LIBRARY_AGENT_NAME', 'external-agent')
    monkeypatch.setenv('OPENAI_API_KEY', 'caller-env-value-unused')
    monkeypatch.setenv('LIBRARY_DOWNLOADS_DIR', str(tmp_path / 'missing-downloads'))
    isolated_dir = tmp_path / 'isolated-sample'
    code_iso, out_iso, err_iso = _cli_main(
        monkeypatch,
        capsys,
        'work-record',
        'sample-packet',
        '--output-dir',
        str(isolated_dir),
        '--json',
    )
    assert code_iso == 0, err_iso
    assert json.loads(out_iso)['verification']['valid'] is True
    assert os.environ.get('LIBRARY_PROJECT') == 'some-real-project'
    assert os.environ.get('LIBRARY_AGENT_NAME') == 'external-agent'
    assert os.environ.get('OPENAI_API_KEY') == 'caller-env-value-unused'
    assert os.environ.get('LIBRARY_DOWNLOADS_DIR') == str(tmp_path / 'missing-downloads')
    for var in ('LIBRARY_PROJECT', 'LIBRARY_AGENT_NAME', 'OPENAI_API_KEY', 'LIBRARY_DOWNLOADS_DIR'):
        monkeypatch.delenv(var, raising=False)

    # Plain-text output prints clear human-readable summary with stamps and disclosure reference line.
    out_dir_2 = tmp_path / 'generated-sample-2'
    code_txt, out_txt, err_txt = _cli_main(
        monkeypatch,
        capsys,
        'work-record',
        'sample-packet',
        '--output-dir',
        str(out_dir_2),
    )
    assert code_txt == 0, err_txt
    assert 'Earlier milestone Record stamp:' in out_txt
    assert 'Paper AI disclosure line: Work record reference:' in out_txt
    assert 'Post-seal Record stamp:' in out_txt

    # run_library permits sample-packet, sample-bundle, verify-packet, and verify-bundle with missing binding root.
    spec = importlib.util.spec_from_file_location('run_library_mod', REPO_ROOT / 'scripts' / 'run_library.py')
    assert spec is not None and spec.loader is not None
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)
    binding_checkout = tmp_path / 'checkout'
    (binding_checkout / '.reading-room').mkdir(parents=True)
    missing_root = tmp_path / 'missing-books'
    (binding_checkout / '.reading-room' / 'local.json').write_text(
        json.dumps({'library_root': str(missing_root)}),
        encoding='utf-8',
    )
    for argv_pair in (
        ['work-record', 'sample-packet', '--output-dir', str(tmp_path / 'x')],
        ['--json', 'work-record', 'sample-packet', '--output-dir', str(tmp_path / 'x')],
        ['work-record', 'sample-bundle', '--output-dir', str(tmp_path / 'x')],
        ['work-record', 'verify-packet', str(out_dir)],
        ['work-record', 'verify-bundle', str(out_dir)],
    ):
        env_out = launcher.environment(binding_checkout, argv_pair, {})
        assert env_out['LIBRARY_ROOT'] == str(missing_root)

    # Type hints resolve cleanly on new/modified Python modules.
    for mod_name in (
        'book_library.sample_packet',
        'book_library.work_record_cli',
        'book_library.cli',
    ):
        mod = importlib.import_module(mod_name)
        for obj in vars(mod).values():
            if getattr(obj, '__module__', '') == mod_name and callable(obj) and not isinstance(obj, type):
                typing.get_type_hints(obj)


def test_in_app_assistant_tool_entries_stay_separate_from_agent_cli_tallies_and_disclosure(
    tmp_path: Path,
) -> None:
    """In-app assistant library tools count under in-app assistant activity, never external Agent CLI."""
    store = WorkRecordStore(tmp_path / 'wr')
    pid = 'project_inapp_sep'
    store.append(
        pid,
        actor=Actor.user(),
        entry_type='work_record_enabled',
        category='record_event',
        attestation='user_attested',
        producer='reading_room',
        summary='Enabled project work record.',
    )
    store.append(
        pid,
        actor=Actor.agent('openai'),
        entry_type='agent_search',
        category='ai_assistance',
        attestation='system_recorded',
        producer='in_app_assistant',
        summary='Assistant search (exact) for "harbor" (1 direct, 0 connections).',
        details={'engine': 'exact', 'query': 'harbor', 'hit_count': 1},
    )
    store.append(
        pid,
        actor=Actor.agent('openai'),
        entry_type='agent_citation',
        category='ai_assistance',
        attestation='system_recorded',
        producer='in_app_assistant',
        summary='Assistant drafted Chicago 18 citation for passage passage_abc (ready: no, warnings: 2).',
        details={'cli_command': 'cite', 'target_scope': 'passage', 'target_id': 'passage_abc', 'ready': False, 'warning_count': 2},
    )
    store.append(
        pid,
        actor=Actor.agent('openai'),
        entry_type='selection_suggested',
        category='ai_assistance',
        attestation='system_recorded',
        producer='in_app_assistant',
        summary='Assistant suggested selection sugs_0123456789abcdef0123 from "Harbor Guide" (sec. "Ch 1") (awaiting author confirmation).',
        details={
            'suggestion_id': 'sugs_0123456789abcdef0123',
            'work_id': 'work_1',
            'unit_id': 'unit_1',
            'work_title': 'Harbor Guide',
            'location': 'sec. "Ch 1"',
        },
    )

    entries_only_in_app = store.entries(pid)
    tallies_only = compute_ai_activity_tallies(entries_only_in_app)
    assert tallies_only['has_ai_assistance'] is True
    assert tallies_only['agent_cli_action_count'] == 0
    assert tallies_only['agent_cli_breakdown'] == {'search': 0, 'read': 0, 'selection': 0, 'citation': 0, 'action': 0}
    assert tallies_only['in_app_tool_action_count'] == 3
    assert tallies_only['in_app_tool_breakdown']['search'] == 1
    assert tallies_only['in_app_tool_breakdown']['citation'] == 1
    assert tallies_only['in_app_tool_breakdown']['selection_suggested'] == 1
    stats_only = summarize_entries(entries_only_in_app)
    assert stats_only['agent_cli_action_count'] == 0
    assert stats_only['in_app_tool_action_count'] == 3

    disc_only = build_guided_disclosure_template(
        project={'id': pid, 'title': 'Test Paper'},
        entries=entries_only_in_app,
        work_record_enabled=True,
        include_assistive_technology_disclosure=False,
    )
    assert 'in-app assistant library tools' in disc_only['text']
    assert 'Agent CLI' not in disc_only['text']

    # Adding one genuine external Agent CLI search counts strictly as 1 Agent CLI action.
    store.append(
        pid,
        actor=Actor.agent('codex'),
        entry_type='agent_search',
        category='ai_assistance',
        attestation='system_recorded',
        producer='agent_cli',
        summary='Agent CLI ran exact search for "channel".',
        details={'engine': 'exact', 'query': 'channel', 'hit_count': 1},
    )
    entries_mixed = store.entries(pid)
    tallies_mixed = compute_ai_activity_tallies(entries_mixed)
    assert tallies_mixed['agent_cli_action_count'] == 1
    assert tallies_mixed['agent_cli_breakdown']['search'] == 1
    assert tallies_mixed['agent_cli_breakdown']['citation'] == 0
    assert tallies_mixed['in_app_tool_action_count'] == 3
    assert tallies_mixed['named_agents'] == ['codex']

    disc_mixed = build_guided_disclosure_template(
        project={'id': pid, 'title': 'Test Paper'},
        entries=entries_mixed,
        work_record_enabled=True,
        include_assistive_technology_disclosure=False,
    )
    assert '1 Agent CLI action' in disc_mixed['text']
    assert 'Agent CLI library search' in disc_mixed['text']
    assert 'Agent CLI citation drafting' not in disc_mixed['text']


def test_field_redactions_on_agent_citation_and_selection_suggested_mask_hydrated_pointers_and_summaries(
    tmp_path: Path,
) -> None:
    """Redacting target_id/work_title/location on in-app tool entries masks hydrated pointers and summaries."""
    store = WorkRecordStore(tmp_path / 'wr_red')
    pid = 'project_ptr_red'
    store.append(
        pid,
        actor=Actor.user(),
        entry_type='work_record_enabled',
        category='record_event',
        attestation='user_attested',
        producer='reading_room',
        summary='Enabled project work record.',
    )
    chat_id = 'chat_0123456789abcdef0123'
    u_turn_id = 'turn_0123456789abcdef0123'
    a_turn_id = 'turn_fedcba9876543210fedc'
    cite_handle = 'pp_0123456789abcdef01234567'
    sugg_handle = 'pp_fedcba9876543210fedcba98'
    store.append(
        pid,
        actor=Actor.user(),
        entry_type='assistant_chat_user_turn',
        category='ai_assistance',
        attestation='system_recorded',
        producer='in_app_assistant',
        summary='User prompt in Project chat.',
        details={
            'chat_id': chat_id,
            'turn_id': u_turn_id,
            'turn_index': 1,
            'chat_title': 'Research Chat',
            'role': 'user',
            'content': 'Find and cite the secret passage.',
            'provider': 'openai',
            'model': 'gpt-6.2-sol',
            'requested_model': 'gpt-6.2-sol',
            'level': 'everyday',
            'instruction_version': 'reading-room-project-v4',
            'status': 'sent',
            'request_id': 'req_ptr_red_01',
        },
    )
    sugg_entry = store.append(
        pid,
        actor=Actor.agent('openai'),
        entry_type='selection_suggested',
        category='ai_assistance',
        attestation='system_recorded',
        producer='in_app_assistant',
        summary=(
            'Assistant suggested selection sugs_11112222333344445555 '
            'from "Secret Harbor Book" (sec. "Private Bay") (awaiting author confirmation).'
        ),
        details={
            'chat_id': chat_id,
            'parent_turn_id': u_turn_id,
            'request_id': 'req_ptr_red_01',
            'suggestion_id': 'sugs_11112222333344445555',
            'work_id': 'work_secret_harbor',
            'unit_id': 'unit_secret_harbor',
            'work_title': 'Secret Harbor Book',
            'location': 'sec. "Private Bay"',
            'pointer_handle': sugg_handle,
            'passage_pointers': [
                {
                    'handle': sugg_handle,
                    'source_title': 'Secret Harbor Book',
                    'locator_display': 'sec. "Private Bay"',
                    'match_kind': 'suggested_selection',
                    'pointer_only': True,
                    'source_permission': 'local_only',
                    'work_id': 'work_secret_harbor',
                }
            ],
        },
    )
    cite_entry = store.append(
        pid,
        actor=Actor.agent('openai'),
        entry_type='agent_citation',
        category='ai_assistance',
        attestation='system_recorded',
        producer='in_app_assistant',
        summary=(
            'Assistant drafted Chicago 18 citation for passage passage_secret_999 '
            '(ready: no, warnings: 1).'
        ),
        details={
            'cli_command': 'cite',
            'chat_id': chat_id,
            'parent_turn_id': u_turn_id,
            'request_id': 'req_ptr_red_01',
            'target_scope': 'passage',
            'target_id': 'passage_secret_999',
            'work_id': 'work_secret_river',
            'ready': False,
            'warning_count': 1,
            'passage_pointers': [
                {
                    'handle': cite_handle,
                    'source_title': 'Secret River Volume',
                    'locator_display': 'sec. "Hidden Bend"',
                    'match_kind': 'citation_draft',
                    'pointer_only': False,
                    'source_permission': 'external_allowed',
                    'work_id': 'work_secret_river',
                }
            ],
        },
    )
    store.append(
        pid,
        actor=Actor.agent('openai'),
        entry_type='assistant_chat_assistant_turn',
        category='ai_assistance',
        attestation='system_recorded',
        producer='in_app_assistant',
        summary='Assistant reply in Project chat.',
        details={
            'chat_id': chat_id,
            'turn_id': a_turn_id,
            'turn_index': 2,
            'chat_title': 'Research Chat',
            'role': 'assistant',
            'parent_turn_id': u_turn_id,
            'content': 'Please inspect the referenced passages locally.',
            'provider': 'openai',
            'model': 'gpt-6.2-sol',
            'requested_model': 'gpt-6.2-sol',
            'level': 'everyday',
            'instruction_version': 'reading-room-project-v4',
            'status': 'completed',
            'reply_received': True,
            'request_id': 'req_ptr_red_01',
            'tool_calls': [
                {
                    'step_number': 1,
                    'tool_name': 'suggest_selection',
                    'status': 'completed',
                    'pointer_count': 1,
                    'work_record_entry_id': sugg_entry.entry_id,
                    'work_record_seq': sugg_entry.seq,
                },
                {
                    'step_number': 2,
                    'tool_name': 'draft_citation',
                    'status': 'completed',
                    'pointer_count': 1,
                    'work_record_entry_id': cite_entry.entry_id,
                    'work_record_seq': cite_entry.seq,
                },
            ],
            'passage_pointers': [
                {'handle': sugg_handle, 'scope': 'passage', 'source_permission': 'local_only', 'pointer_only': True},
                {'handle': cite_handle, 'scope': 'passage', 'source_permission': 'external_allowed', 'pointer_only': False},
            ],
        },
    )

    # Redact details.target_id on agent_citation and details.work_title + details.location on selection_suggested.
    store.redact_entry(
        pid,
        entry_id=cite_entry.entry_id,
        field='details.target_id',
        start=0,
        end=len('passage_secret_999'),
        reason='Hide citation target identifier',
    )
    store.redact_entry(
        pid,
        entry_id=sugg_entry.entry_id,
        field='details.work_title',
        start=0,
        end=len('Secret Harbor Book'),
        reason='Hide suggested book title',
    )
    store.redact_entry(
        pid,
        entry_id=sugg_entry.entry_id,
        field='details.location',
        start=0,
        end=len('sec. "Private Bay"'),
        reason='Hide suggested location',
    )

    entries = store.entries(pid)
    ver = store.verify(pid)
    ctx = ExportContext(project_id=pid, project_title='Redaction Probe')
    md = render_markdown(entries, ver, context=ctx)
    html = render_html(entries, ver, context=ctx)
    for rendered in (md, html):
        assert 'passage_secret_999' not in rendered
        assert 'Secret River Volume' not in rendered
        assert 'Hidden Bend' not in rendered
        assert 'Secret Harbor Book' not in rendered
        assert 'Private Bay' not in rendered
        assert 'Source metadata redacted — see linked research tool entry' in rendered
        assert 'Redacted — see linked research tool entry' in rendered
