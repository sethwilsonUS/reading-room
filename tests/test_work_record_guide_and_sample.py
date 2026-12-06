"""Tests for the student/instructor work-record guide, limitations parity, and synthetic sample bundle."""
from __future__ import annotations

from html.parser import HTMLParser
import importlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sys
import tempfile
import typing

import pytest

from book_library.cli import main as cli_main, parser as cli_parser
from book_library.work_record import (
    BUNDLE_HTML_FILENAME,
    BUNDLE_MANIFEST_FILENAME,
    BUNDLE_MARKDOWN_FILENAME,
    FIXED_BUNDLE_LIMITATIONS_STATEMENT,
    REDACTED_BUNDLE_NOTICE,
    verify_bundle_directory,
    verify_bundle_zip,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
GUIDE_PATH = REPO_ROOT / 'docs' / 'work-record-guide.md'
FORMAT_DOC_PATH = REPO_ROOT / 'docs' / 'work-record-bundle-format.md'
LIMITATIONS_DOC_PATH = REPO_ROOT / 'docs' / 'limitations.md'
USING_DOC_PATH = REPO_ROOT / 'docs' / 'using-the-library.md'
README_PATH = REPO_ROOT / 'README.md'
VERIFIER_HTML_PATH = REPO_ROOT / 'examples' / 'work-record-verifier.html'
SAMPLE_BUNDLE_DIR = REPO_ROOT / 'examples' / 'work-record-sample-bundle'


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


def _cli_main(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    monkeypatch.setattr(sys, 'argv', ['library', *argv])
    code = cli_main()
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _extract_guide_sections(markdown_text: str) -> tuple[str, str]:
    students_marker = '\n## For students\n'
    instructors_marker = '\n## For instructors\n'
    sample_marker = '\n## Try the synthetic sample bundle\n'
    s_idx = markdown_text.index(students_marker)
    i_idx = markdown_text.index(instructors_marker)
    t_idx = markdown_text.index(sample_marker)
    assert s_idx < i_idx < t_idx
    return markdown_text[s_idx:i_idx], markdown_text[i_idx:t_idx]


def test_cannot_prove_wording_parity_across_code_verifier_and_all_docs():
    guide_text = GUIDE_PATH.read_text(encoding='utf-8')
    students_part, instructors_part = _extract_guide_sections(guide_text)

    assert FIXED_BUNDLE_LIMITATIONS_STATEMENT in students_part
    assert FIXED_BUNDLE_LIMITATIONS_STATEMENT in instructors_part
    assert FIXED_BUNDLE_LIMITATIONS_STATEMENT in VERIFIER_HTML_PATH.read_text(encoding='utf-8')
    assert FIXED_BUNDLE_LIMITATIONS_STATEMENT in FORMAT_DOC_PATH.read_text(encoding='utf-8')
    assert FIXED_BUNDLE_LIMITATIONS_STATEMENT in LIMITATIONS_DOC_PATH.read_text(encoding='utf-8')
    assert FIXED_BUNDLE_LIMITATIONS_STATEMENT in USING_DOC_PATH.read_text(encoding='utf-8')


def test_guide_structure_accessibility_privacy_and_cli_examples():
    guide_text = GUIDE_PATH.read_text(encoding='utf-8')
    students_part, instructors_part = _extract_guide_sections(guide_text)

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

    # Required domain coverage: privacy, assistive technology, two-minute path, all 4 failure causes, and redactions.
    lower = guide_text.lower()
    assert 'stays in private storage on your own computer' in lower
    assert 'stays on the student\'s own computer' in lower
    assert 'opaque record tag' in lower
    assert REDACTED_BUNDLE_NOTICE in guide_text
    for term in ('read-aloud', 'text recognition', 'screen readers', 'magnification', 'speech-to-text'):
        assert term in lower
    assert 'never needs to name a disability, diagnosis, or accommodation' in lower
    for cause in ('altered', 'missing', 'rebuilt', 'not in this bundle'):
        assert f'`{cause}`' in instructors_part
    assert '1. **Read the one-page Hybrid Process Summary:**' in instructors_part
    assert 'open `index.md` as plain text' in instructors_part.lower()
    assert 'wait to open `index.html` in a browser until step 2 verifies' in instructors_part.lower()
    assert '2. **Open the verifier and pick the unzipped bundle folder:**' in instructors_part
    assert '3. **Optionally paste the Record fingerprint the student shared earlier:**' in instructors_part
    assert '4. **Open the Full Evidence Appendix only if a question remains:**' in instructors_part
    assert 'manifest.files' in instructors_part
    assert 'chain.entries' in instructors_part
    assert 'work-record-guide.md' in README_PATH.read_text(encoding='utf-8')
    assert 'work-record-guide.md' in USING_DOC_PATH.read_text(encoding='utf-8')
    assert 'work-record-guide.md' in FORMAT_DOC_PATH.read_text(encoding='utf-8')
    assert 'work-record-guide.md' in LIMITATIONS_DOC_PATH.read_text(encoding='utf-8')

    # Root .gitattributes pins LF / -text for the checked-in sample bundle across platforms.
    gitattributes = (REPO_ROOT / '.gitattributes').read_text(encoding='utf-8')
    assert 'examples/work-record-sample-bundle/** -text' in gitattributes

    # Every `./bin/library ...` command documented in the guide must parse cleanly via cli.parser().
    cli_p = cli_parser()
    parsed_commands = 0
    for block in re.findall(r'```sh\n(.*?)```', guide_text, flags=re.S):
        for raw_line in block.splitlines():
            line = raw_line.strip()
            if not line or line.startswith('#'):
                continue
            for segment in line.split('&&'):
                segment = segment.strip()
                if segment.startswith('./bin/library '):
                    tokens = shlex.split(segment)[1:]
                    cli_p.parse_args(tokens)
                    parsed_commands += 1
    assert parsed_commands >= 12
    assert 'sample-bundle' in students_part or 'sample-bundle' in guide_text


def test_checked_in_sample_bundle_verifies_and_tampered_copy_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    assert SAMPLE_BUNDLE_DIR.is_dir()
    for required in (BUNDLE_HTML_FILENAME, BUNDLE_MARKDOWN_FILENAME, BUNDLE_MANIFEST_FILENAME):
        assert (SAMPLE_BUNDLE_DIR / required).is_file()
    assert not (SAMPLE_BUNDLE_DIR / 'work-record-verifier.html').exists()

    # Check repo hygiene inside the checked-in sample bundle (no symlinks, scripts, external URLs, temp paths, or binary docs).
    temp_markers = ('/var/folders/', '/private/var/', 'reading-room-sample-bundle-', tempfile.gettempdir())
    for item in SAMPLE_BUNDLE_DIR.rglob('*'):
        assert not item.is_symlink()
        if item.is_file():
            assert item.suffix.lower() not in {'.docx', '.pdf', '.zip', '.sqlite', '.sqlite3', '.db'}
            if item.name in {BUNDLE_MANIFEST_FILENAME, BUNDLE_MARKDOWN_FILENAME, BUNDLE_HTML_FILENAME}:
                text = item.read_text(encoding='utf-8')
                for marker in temp_markers:
                    assert marker not in text, f'{item.name} disclosed host temp path {marker!r}'

    inspector = _SampleHtmlSafetyParser()
    inspector.feed((SAMPLE_BUNDLE_DIR / BUNDLE_HTML_FILENAME).read_text(encoding='utf-8'))
    assert inspector.script_count == 0
    assert inspector.external_urls == []

    # Extract both documented RRFP1 fingerprints from the guide and verify against the checked-in bundle.
    guide_text = GUIDE_PATH.read_text(encoding='utf-8')
    fps = re.findall(r'RRFP1 rec=[0-9a-f]{16} seq=[1-9][0-9]* sha256=[0-9a-f]{64} utc=\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z', guide_text)
    unique_fps = [fp for fp in dict.fromkeys(fps) if '0123456789abcdef' not in fp]
    assert len(unique_fps) == 2

    early_fp, post_seal_fp = unique_fps
    res_early = verify_bundle_directory(SAMPLE_BUNDLE_DIR, fingerprint=early_fp)
    assert res_early['valid'] is True
    assert len(res_early['redacted_gaps']) == 2
    assert res_early['limitations_statement'] == FIXED_BUNDLE_LIMITATIONS_STATEMENT
    assert res_early['fingerprint_verification']['valid'] is True
    assert res_early['fingerprint_verification']['append_only'] is True
    assert res_early['fingerprint_verification']['crossed_redacted_gaps'] is False
    assert any(s['status'] == 'pass' for s in res_early['report']['seals'])
    assert any(a['status'] == 'pass' for a in res_early['report']['attachments'])
    assert any(a['status'] == 'withheld' for a in res_early['report']['attachments'])

    res_post_seal = verify_bundle_directory(SAMPLE_BUNDLE_DIR, fingerprint=post_seal_fp)
    assert res_post_seal['valid'] is True
    assert res_post_seal['fingerprint_verification']['valid'] is True
    assert res_post_seal['fingerprint_verification']['crossed_redacted_gaps'] is True

    code_ok, out_ok, err_ok = _cli_main(
        monkeypatch,
        capsys,
        '--root',
        str(tmp_path / 'unused'),
        'work-record',
        'verify-bundle',
        str(SAMPLE_BUNDLE_DIR),
        '--against',
        early_fp,
        '--json',
    )
    assert code_ok == 0, err_ok
    assert json.loads(out_ok)['valid'] is True

    # Tampered copy demo catches alteration with cause 'altered'.
    tampered_dir = tmp_path / 'sample-tampered'
    shutil.copytree(SAMPLE_BUNDLE_DIR, tampered_dir)
    m_path = tampered_dir / BUNDLE_MANIFEST_FILENAME
    m_obj = json.loads(m_path.read_text(encoding='utf-8'))
    m_obj['chain']['entries'][0]['entry']['summary'] += ' (tampered)'
    m_path.write_text(json.dumps(m_obj, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')

    code_bad, out_bad, err_bad = _cli_main(
        monkeypatch,
        capsys,
        '--root',
        str(tmp_path / 'unused'),
        'work-record',
        'verify-bundle',
        str(tampered_dir),
        '--against',
        early_fp,
        '--json',
    )
    assert code_bad == 1, err_bad
    bad_payload = json.loads(out_bad)
    assert bad_payload['valid'] is False
    assert 'altered' in bad_payload['report']['overall']['causes']


def test_sample_bundle_cli_command_and_no_clobber_and_launcher(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    out_dir = tmp_path / 'generated-sample'
    out_zip = tmp_path / 'generated-sample.zip'
    tampered_dir = tmp_path / 'generated-tampered'

    code, out_json, err = _cli_main(
        monkeypatch,
        capsys,
        '--root',
        str(tmp_path / 'unused-lib'),
        'work-record',
        'sample-bundle',
        '--output-dir',
        str(out_dir),
        '--output',
        str(out_zip),
        '--tampered-dir',
        str(tampered_dir),
        '--json',
    )
    assert code == 0, err
    summary = json.loads(out_json)
    assert summary['verification']['valid'] is True
    assert summary['tampered_verification']['valid'] is False
    assert 'altered' in summary['tampered_verification']['causes']
    assert summary['active_redaction_count'] >= 2

    assert not (out_dir / 'work-record-verifier.html').exists()
    html_text = (out_dir / BUNDLE_HTML_FILENAME).read_text(encoding='utf-8')
    md_text = (out_dir / BUNDLE_MARKDOWN_FILENAME).read_text(encoding='utf-8')
    manifest_text = (out_dir / BUNDLE_MANIFEST_FILENAME).read_text(encoding='utf-8')
    for marker in ('/var/folders/', '/private/var/', 'reading-room-sample-bundle-', tempfile.gettempdir(), str(tmp_path)):
        assert marker not in manifest_text
        assert marker not in md_text
        assert marker not in html_text
    assert '<script' not in html_text.lower()
    assert REDACTED_BUNDLE_NOTICE in md_text
    assert '1 quotation(s) checked, 0 open discrepancy/ies, status: Ready (soft gate)' in md_text
    assert 'Listened to "A gathering" using Read aloud' in md_text
    assert 'Chicago Punctuation Check' in md_text

    dir_res = verify_bundle_directory(out_dir, fingerprint=summary['early_fingerprint'])
    zip_res = verify_bundle_zip(out_zip, fingerprint=summary['post_seal_fingerprint'])
    assert dir_res['valid'] is True
    assert zip_res['valid'] is True
    assert zip_res['fingerprint_verification']['crossed_redacted_gaps'] is True

    tampered_res = verify_bundle_directory(tampered_dir, fingerprint=summary['early_fingerprint'])
    assert tampered_res['valid'] is False
    assert 'altered' in tampered_res['report']['overall']['causes']

    # No-clobber guard refuses overwriting existing destinations and nested/duplicate targets upfront with zero partial output.
    code_dup, _out_dup, err_dup = _cli_main(
        monkeypatch,
        capsys,
        'work-record',
        'sample-bundle',
        '--output-dir',
        str(out_dir),
        '--json',
    )
    assert code_dup == 1
    assert 'already exists' in err_dup

    nested_parent = tmp_path / 'nested-parent'
    nested_child = nested_parent / 'tampered'
    code_nested, _out_nested, err_nested = _cli_main(
        monkeypatch,
        capsys,
        'work-record',
        'sample-bundle',
        '--output-dir',
        str(nested_parent),
        '--tampered-dir',
        str(nested_child),
        '--json',
    )
    assert code_nested == 1
    assert 'nested' in err_nested
    assert not nested_parent.exists()

    partial_new = tmp_path / 'partial-new'
    code_partial, _out_partial, err_partial = _cli_main(
        monkeypatch,
        capsys,
        'work-record',
        'sample-bundle',
        '--output-dir',
        str(partial_new),
        '--tampered-dir',
        str(out_dir),
        '--json',
    )
    assert code_partial == 1
    assert 'already exists' in err_partial
    assert not partial_new.exists()

    dup_dir = tmp_path / 'dup-dir'
    code_same, _out_same, err_same = _cli_main(
        monkeypatch,
        capsys,
        'work-record',
        'sample-bundle',
        '--output-dir',
        str(dup_dir),
        '--tampered-dir',
        str(dup_dir),
        '--json',
    )
    assert code_same == 1
    assert 'distinct' in err_same
    assert not dup_dir.exists()

    # Bidirectional nesting between --output (.zip) and --output-dir is rejected upfront with zero partial output.
    zip_as_parent = tmp_path / 'sample.zip'
    nested_under_zip = zip_as_parent / 'bundle'
    code_zip_nested, _out_zn, err_zn = _cli_main(
        monkeypatch,
        capsys,
        'work-record',
        'sample-bundle',
        '--output',
        str(zip_as_parent),
        '--output-dir',
        str(nested_under_zip),
        '--json',
    )
    assert code_zip_nested == 1
    assert 'nested' in err_zn
    assert not zip_as_parent.exists()

    # Caller LIBRARY_PROJECT / LIBRARY_AGENT_NAME env vars never leak into or break synthetic generation.
    monkeypatch.setenv('LIBRARY_PROJECT', 'some-real-project')
    monkeypatch.setenv('LIBRARY_AGENT_NAME', 'external-agent')
    isolated_dir = tmp_path / 'isolated-sample'
    code_iso, out_iso, err_iso = _cli_main(
        monkeypatch,
        capsys,
        'work-record',
        'sample-bundle',
        '--output-dir',
        str(isolated_dir),
        '--json',
    )
    assert code_iso == 0, err_iso
    iso_payload = json.loads(out_iso)
    assert iso_payload['verification']['valid'] is True
    assert os.environ.get('LIBRARY_PROJECT') == 'some-real-project'
    assert os.environ.get('LIBRARY_AGENT_NAME') == 'external-agent'
    monkeypatch.delenv('LIBRARY_PROJECT', raising=False)
    monkeypatch.delenv('LIBRARY_AGENT_NAME', raising=False)

    # Plain-text output mode prints clear human-readable summary.
    out_dir_2 = tmp_path / 'generated-sample-2'
    code_txt, out_txt, err_txt = _cli_main(
        monkeypatch,
        capsys,
        'work-record',
        'sample-bundle',
        '--output-dir',
        str(out_dir_2),
    )
    assert code_txt == 0, err_txt
    assert 'Earlier Record fingerprint:' in out_txt
    assert 'Post-seal Record fingerprint:' in out_txt

    # run_library permits `work-record sample-bundle` and `work-record verify-bundle` with missing binding root.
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
    assert launcher.environment(binding_checkout, ['work-record', 'sample-bundle', '--output-dir', str(tmp_path / 'x')], {})['LIBRARY_ROOT'] == str(missing_root)
    assert launcher.environment(binding_checkout, ['work-record', 'verify-bundle', str(out_dir)], {})['LIBRARY_ROOT'] == str(missing_root)

    # Type hints resolve cleanly on new/modified Python modules.
    for mod_name in ('book_library.sample_bundle', 'book_library.work_record_cli', 'book_library.cli'):
        mod = importlib.import_module(mod_name)
        for obj in vars(mod).values():
            if getattr(obj, '__module__', '') == mod_name and callable(obj) and not isinstance(obj, type):
                typing.get_type_hints(obj)
