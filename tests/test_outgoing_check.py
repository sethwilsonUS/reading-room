"""Synthetic tests for outgoing-text checking, Withheld quotations, restore fidelity,
work-record events, security boundaries, HTTP API, and demo-size library performance.

All sources, drafts, messages, and notes use 100% invented synthetic prose.
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import time
from zipfile import ZipFile

from fastapi.testclient import TestClient
import pytest

from book_library import ai_permissions, outgoing_check
from book_library.service import Library
from book_library.web import create_app
from book_library.work_record import Actor
from book_library.work_records import verify_project_work_record
from test_quotation_check import _write_draft_docx, _write_epub
from test_service import docx as make_source_docx, seed

ORIGIN = 'http://127.0.0.1:18765'

LOCAL_QUOTE_A = 'Lantern keepers measure winter currents beside the limestone weir before sunrise.'
LOCAL_QUOTE_B = 'Salt weavers mend linen sails beneath cedar rafters whenever harbor winds subside.'
LOCAL_QUOTE_C = 'Orchard chroniclers catalog grafted quince branches across stone terraces in late October.'
LOCAL_QUOTE_DIACRITIC = 'Archivists inspect café ledgers beside the copper fountain during rainy afternoons.'
LOCAL_QUOTE_LIGATURE = 'Field binders examine ﬁnished portfolios beside the northern courtyard archway.'
EXTERNAL_QUOTE = 'Glassmakers cool cobalt vessels along brick benches after the evening furnace dims.'

CANARY_BEFORE = 'ZEBRAQUARTZ_BEFORE_CANARY'
CANARY_AFTER = 'VELVETCOMPASS_AFTER_CANARY'
CANARY_OMITTED = 'AMBERKESTREL'


def _build_synthetic_library(tmp_path: Path) -> tuple[Library, dict[str, str]]:
    """Build a synthetic library with two Local only books (EPUB w/ printed pages + DOCX) and one External allowed book."""
    root = tmp_path / 'books'

    epub_path = _write_epub(
        root / 'Local Harbor' / 'harbor-chronicles.epub',
        {
            'nav.xhtml': (
                '<nav epub:type="toc"><ol><li><a href="ch1.xhtml">Chapter 1: Limestone Weir</a></li></ol></nav>'
                '<nav epub:type="page-list"><ol>'
                '<li><a href="ch1.xhtml#p42">42</a></li>'
                '<li><a href="ch1.xhtml#p43">43</a></li>'
                '</ol></nav>'
            ),
            'ch1.xhtml': (
                '<h1>Chapter 1: Limestone Weir</h1>'
                f'<p><span id="p42" epub:type="pagebreak" title="42"></span>'
                f'{CANARY_BEFORE} {LOCAL_QUOTE_A} {CANARY_AFTER}</p>'
                f'<p>Early observers note {CANARY_OMITTED} weather patterns. {LOCAL_QUOTE_DIACRITIC}</p>'
                f'<p><span id="p43" epub:type="pagebreak" title="43"></span>'
                f'{LOCAL_QUOTE_B} {LOCAL_QUOTE_LIGATURE}</p>'
            ),
        },
        ['ch1.xhtml'],
        title='Harbor Chronicles',
        author='Clara North',
    )

    local_docx_path = make_source_docx(
        root / 'Local Orchard' / 'orchard-notes.docx',
        [
            ('Heading1', 'Orchard Ledger'),
            'Owen Reed',
            ('Heading1', 'Chapter 2: Autumn Terraces'),
            f'Unquoted preface sentence. {LOCAL_QUOTE_C} Trailing unquoted epilogue sentence.',
            'Ordinary phrases like in the beginning of the chapter or on the other hand we can see appear here too.',
        ],
    )

    external_docx_path = make_source_docx(
        root / 'External Craft' / 'glassmaking.docx',
        [
            ('Heading1', 'Glassmaking Notes'),
            'Hannah Shore',
            ('Heading1', 'Chapter 1: Furnaces'),
            f'Opening context sentence. {EXTERNAL_QUOTE} Closing context sentence.',
        ],
    )

    lib = seed(
        root,
        [
            {'title': 'Harbor Chronicles', 'author': 'Clara North', 'paths': [epub_path]},
            {'title': 'Orchard Ledger', 'author': 'Owen Reed', 'paths': [local_docx_path]},
            {'title': 'Glassmaking Notes', 'author': 'Hannah Shore', 'paths': [external_docx_path]},
        ],
    )

    works_by_title = {w['title']: wid for wid, w in lib._catalog()['works'].items()}
    ai_permissions.set_work_permission(
        lib,
        works_by_title['Harbor Chronicles'],
        permission='local_only',
        origin='institutional_license',
        reason='Licensed library e-resource',
    )
    ai_permissions.set_work_permission(
        lib,
        works_by_title['Orchard Ledger'],
        permission='local_only',
        origin='user_choice',
        reason='Kept on this computer',
    )
    return lib, works_by_title


def _api_post(client: TestClient, path: str, payload: dict, *, csrf: str | None = None, headers: dict | None = None):
    if csrf is None:
        csrf = client.get('/api/ui/bootstrap').json()['csrf']
    req_headers = {'Origin': ORIGIN, 'X-CSRF-Token': csrf}
    if headers:
        req_headers.update(headers)
    return client.post(path, json=payload, headers=req_headers)


# ---------------------------------------------------------------------------
# 1. Exact, typographic, scholarly, and near-exact matching + zero source leak
# ---------------------------------------------------------------------------


def test_exact_match_chat_work_note_and_zero_extra_source_wording(tmp_path):
    lib, work_ids = _build_synthetic_library(tmp_path)
    message = f'Could you check my framing? I pasted: “{LOCAL_QUOTE_A}” What follows next?'

    result = lib.check_outgoing_text(text=message, input_kind='chat_message')
    assert result['has_matches'] is True
    assert result['match_count'] == 1
    assert result['allow_send_anyway'] is False
    assert result['allowed_decisions'] == ['withhold', 'remove']
    assert result['coverage']['scope'] == 'indexed_local_only_quotations'
    assert result['coverage']['local_only_work_count'] == 2
    assert result['coverage']['indexed_local_only_work_count'] == 2
    assert result['coverage']['matches_paraphrase'] is False

    match = result['matches'][0]
    assert match['match_kind'] == 'exact'
    assert match['placeholder'] == '[Quotation 1, kept on this computer]'
    assert match['source']['work_id'] == work_ids['Harbor Chronicles']
    assert match['source']['work_title'] == 'Harbor Chronicles'
    assert match['source']['author'] == 'Clara North'
    assert match['source']['ai_permission'] == 'local_only'
    assert match['locator']['rung'] == 'printed_page'
    assert match['locator']['value'] == '42'
    assert match['span']['matched_text'] == LOCAL_QUOTE_A
    assert message[match['span']['start']:match['span']['end']] == LOCAL_QUOTE_A

    # Zero wording from the Local only source beyond what the author already supplied!
    serialized = json.dumps(result)
    assert CANARY_BEFORE not in serialized
    assert CANARY_AFTER not in serialized
    assert LOCAL_QUOTE_B not in serialized
    assert 'matched_source_text' not in serialized

    # Work notes supplied as context are also checked cleanly (even unquoted pastes)
    note_text = f'Reading note from Tuesday:\n\n{LOCAL_QUOTE_C}\n\nFollow up on irrigation history.'
    note_res = lib.check_outgoing_text(text=note_text, input_kind='work_note')
    assert note_res['has_matches'] is True
    assert note_res['input_kind'] == 'work_note'
    assert note_res['matches'][0]['source']['work_id'] == work_ids['Orchard Ledger']
    assert note_res['matches'][0]['locator']['rung'] == 'chapter_or_section'
    assert note_res['matches'][0]['span']['matched_text'] == LOCAL_QUOTE_C
    assert 'Unquoted preface sentence' not in json.dumps(note_res)
    assert 'Trailing unquoted epilogue sentence' not in json.dumps(note_res)


def test_typographic_normalization_and_scholarly_alterations(tmp_path):
    lib, _ = _build_synthetic_library(tmp_path)

    # Smart quotes, NBSP, soft hyphen, case fold, combining acute accent, ligature
    decomposed_quote = (
        'Archivists\u00a0inspect cafe\u0301 ledgers beside the copper\u00ad fountain during rainy afternoons.'
    )
    res_diac = lib.check_outgoing_text(text=f'Note: “{decomposed_quote}”', input_kind='chat_message')
    assert res_diac['has_matches'] is True
    assert res_diac['matches'][0]['match_kind'] == 'exact'
    # Exact slice preserves combining mark intact without splitting e + U+0301
    assert res_diac['matches'][0]['span']['matched_text'] == decomposed_quote

    # Plain ASCII "finished" matches source ligature "ﬁnished"
    ascii_lig = 'Field binders examine finished portfolios beside the northern courtyard archway.'
    res_lig = lib.check_outgoing_text(text=ascii_lig, input_kind='text')
    assert res_lig['has_matches'] is True
    assert res_lig['matches'][0]['match_kind'] == 'exact'

    # Scholarly alterations: affix bracket, bracketed insertion, and ellipsis
    altered = '[L]antern keepers measure [cold] winter currents ... before sunrise.'
    res_alt = lib.check_outgoing_text(text=f'The text notes "{altered}"', input_kind='text')
    assert res_alt['has_matches'] is True
    assert 'bracketed_insertions' in res_alt['matches'][0]['alterations_tolerated']
    assert 'ellipses' in res_alt['matches'][0]['alterations_tolerated']


def test_near_exact_matches_and_no_leak_of_omitted_source_word(tmp_path):
    lib, _ = _build_synthetic_library(tmp_path)

    # Single-word substitution (typo/slip) in Local only quote
    typo_quote = 'Lantern keepers measure winter currnts beside the limestone weir before sunrise.'
    res_typo = lib.check_outgoing_text(text=f'Draft line: {typo_quote}', input_kind='text')
    assert res_typo['has_matches'] is True
    assert res_typo['matches'][0]['match_kind'] == 'near_exact'
    assert res_typo['matches'][0]['span']['matched_text'] == typo_quote

    # Single-word omission without ellipsis — omitted source word MUST NOT leak into result!
    omitted_quote = (
        'Early observers note weather patterns. '
        'Archivists inspect café ledgers beside the copper fountain during rainy afternoons.'
    )
    res_omit = lib.check_outgoing_text(text=omitted_quote, input_kind='text')
    assert res_omit['has_matches'] is True
    assert CANARY_OMITTED not in json.dumps(res_omit)

    # Single-word insertion in Local only quote
    inserted_quote = 'Salt weavers carefully mend linen sails beneath cedar rafters whenever harbor winds subside.'
    res_ins = lib.check_outgoing_text(text=inserted_quote, input_kind='text')
    assert res_ins['has_matches'] is True
    assert res_ins['matches'][0]['match_kind'] == 'near_exact'


def test_thresholds_reject_ordinary_phrases_paraphrases_and_external_allowed_books(tmp_path):
    lib, _ = _build_synthetic_library(tmp_path)

    # 1. Ordinary phrases and stopword-heavy clauses present verbatim in Local only book must NOT trigger
    ordinary_text = (
        'In the beginning of the chapter, on the other hand we can see that '
        'ordinary phrases appear here too. Lantern keepers measure winter.'
    )
    res_ord = lib.check_outgoing_text(text=ordinary_text, input_kind='chat_message')
    assert res_ord['has_matches'] is False
    assert res_ord['matches'] == []
    assert res_ord['events'] == []

    # 2. Paraphrase AND close reordered paraphrase must NOT trigger
    paraphrase = (
        'Before dawn arrives, workers carrying lamps check cold river flows near a stone dam. '
        'Whenever coastal gusts calm down, linen rigging is stitched under timber beams by sail repairers. '
        'Across terraced stonework in autumn, orchard workers record grafted fruit limbs.'
    )
    res_para = lib.check_outgoing_text(text=paraphrase, input_kind='chat_message')
    assert res_para['has_matches'] is False

    # 3. Verbatim quotation from an External AI allowed source must NOT trigger
    external_msg = f'Comparing craft traditions: "{EXTERNAL_QUOTE}"'
    res_ext = lib.check_outgoing_text(text=external_msg, input_kind='chat_message')
    assert res_ext['has_matches'] is False


def test_unindexed_local_only_source_and_unbuilt_library_reported_plainly(tmp_path):
    # Unbuilt library (no exact index yet) with a cataloged Local only work
    root = tmp_path / 'unbuilt'
    doc_path = make_source_docx(
        root / 'Unbuilt Book' / 'book.docx',
        [('Heading1', 'Title'), LOCAL_QUOTE_A],
    )
    lib = Library(root)
    lib._initialize()
    from book_library.intake_registration import register_intake
    register_intake(lib, doc_path.parent, {'provider': 'local', 'title': 'Unbuilt Book', 'authors': ['A. Writer']})
    # Register a synthetic catalog entry without syncing exact index
    cat = lib._catalog()
    cat['works']['work-unindexed'] = {
        'id': 'work-unindexed',
        'title': 'Unindexed Restricted Volume',
        'author': 'M. Author',
        'files': [],
    }
    from book_library.storage import atomic_json
    atomic_json(lib.state / 'catalog.json', cat)
    ai_permissions.set_work_permission(
        lib,
        'work-unindexed',
        permission='local_only',
        origin='user_choice',
        reason='Restricted before sync',
    )

    res = lib.check_outgoing_text(text=LOCAL_QUOTE_A, input_kind='chat_message')
    assert res['has_matches'] is False
    assert res['coverage']['index_available'] is False
    assert res['coverage']['local_only_work_count'] == 1
    assert res['coverage']['indexed_local_only_work_count'] == 0
    assert res['coverage']['unindexed_local_only_work_count'] == 1
    assert any('not been built yet' in w for w in res['coverage']['warnings'])


# ---------------------------------------------------------------------------
# 2. Draft extraction (.docx body + footnotes + endnotes, .md body + footnotes)
# ---------------------------------------------------------------------------


def test_docx_body_blockquote_footnotes_and_endnotes_withhold_and_restore(tmp_path):
    lib, work_ids = _build_synthetic_library(tmp_path)
    docx_path = _write_draft_docx(
        tmp_path / 'paper.docx',
        body_paragraphs=[
            {'style': 'Heading1', 'runs': [{'text': 'Coastal Studies'}]},
            {
                'style': 'Normal',
                'runs': [
                    {'text': 'In the opening section, North writes, “'},
                    {'text': LOCAL_QUOTE_A},
                    {'text': '”'},
                    {'footnote_id': '1'},
                ],
            },
            {
                'style': 'Quote',
                'runs': [{'text': LOCAL_QUOTE_C}],
            },
            {
                'style': 'Normal',
                'runs': [
                    {'text': 'Glassmaking contrasts sharply: “'},
                    {'text': EXTERNAL_QUOTE},
                    {'text': '”'},
                    {'endnote_id': '1'},
                ],
            },
        ],
        footnotes=[
            ('1', f'Clara North, Harbor Chronicles, p. 42, also observes: “{LOCAL_QUOTE_B}”'),
        ],
        endnotes=[
            ('1', f'Compare Reed’s note: “{LOCAL_QUOTE_DIACRITIC}”'),
        ],
    )

    prep = lib.prepare_outgoing_text(
        file_path=docx_path,
        input_kind='draft',
        decision='withhold',
    )
    assert prep['ready_to_send'] is True
    assert prep['withheld_count'] == 4
    assert prep['removed_count'] == 0

    areas = [m['span']['area'] for m in prep['check']['matches']]
    assert areas == ['body', 'blockquote', 'footnote', 'endnote']
    assert prep['check']['matches'][2]['span']['note_id'] == '1'
    assert prep['check']['matches'][2]['span']['draft_location'] == 'Footnote 1'
    assert prep['check']['matches'][3]['span']['draft_location'] == 'Endnote 1'
    assert prep['check']['matches'][0]['source']['work_id'] == work_ids['Harbor Chronicles']
    assert prep['check']['matches'][1]['source']['work_id'] == work_ids['Orchard Ledger']

    # External allowed quote stays untouched in prepared_text; all 4 Local only quotes are withheld!
    prepared_text = prep['prepared_text']
    assert EXTERNAL_QUOTE in prepared_text
    for local_q in (LOCAL_QUOTE_A, LOCAL_QUOTE_B, LOCAL_QUOTE_C, LOCAL_QUOTE_DIACRITIC):
        assert local_q not in prepared_text
    for n in range(1, 5):
        assert f'[Quotation {n}, kept on this computer]' in prepared_text

    # Exact round-trip restore back to extracted_text
    restored = lib.restore_withheld_quotations(
        restore_map=prep['restore_map'],
        text=prepared_text,
    )
    assert restored['restored_text'] == prep['check']['extracted_text']
    assert restored['restored_numbers'] == [1, 2, 3, 4]
    assert restored['touches_withheld_quotations'] is False


def test_markdown_body_multiline_blockquote_inline_formatting_and_footnotes_roundtrip(tmp_path):
    lib, _ = _build_synthetic_library(tmp_path)
    md_text = (
        '# Coastal Notes\n\n'
        'As North writes, “*Lantern* keepers measure winter currents beside the limestone weir before sunrise.”[^1]\n\n'
        '> Salt weavers mend linen sails\n'
        '> beneath cedar rafters whenever harbor winds subside.\n\n'
        '[^1]: Further note:\n'
        f'    “{LOCAL_QUOTE_C}”\n'
    )

    prep = lib.prepare_outgoing_text(
        text=md_text,
        fmt='markdown',
        filename='draft.md',
        input_kind='draft',
        decision='withhold',
    )
    assert prep['ready_to_send'] is True
    assert prep['withheld_count'] == 3
    matches = prep['check']['matches']
    assert [m['span']['area'] for m in matches] == ['body', 'blockquote', 'footnote']
    assert matches[2]['span']['note_id'] == '1'
    assert matches[2]['span']['draft_location'] == 'Footnote 1'

    # Footnote reference marker [^1] remains intact outside the placeholder!
    assert '“[Quotation 1, kept on this computer]”[^1]' in prep['prepared_text']
    assert '> [Quotation 2, kept on this computer]' in prep['prepared_text']
    assert '    “[Quotation 3, kept on this computer]”' in prep['prepared_text']

    # Restoring round-trips byte-for-byte back to original Markdown including *emphasis*, > wrap, and indentation!
    restored = lib.restore_withheld_quotations(
        restore_map=prep['restore_map'],
        text=prep['prepared_text'],
    )
    assert restored['restored_text'] == md_text
    assert restored['restored_count'] == 3


# ---------------------------------------------------------------------------
# 3. Restore fidelity, placeholder collision avoidance, and structured proposals
# ---------------------------------------------------------------------------


def test_placeholder_collision_avoidance_and_single_pass_restore(tmp_path):
    lib, _ = _build_synthetic_library(tmp_path)
    literal_ph = '[Quotation 1, kept on this computer]'
    text = (
        f'My discussion of the marker {literal_ph} comes before the quote: '
        f'“{LOCAL_QUOTE_A}” and also “{LOCAL_QUOTE_B}”.'
    )

    prep = lib.prepare_outgoing_text(text=text, input_kind='text', decision='withhold')
    assert prep['ready_to_send'] is True
    # Must skip 1 because literal [Quotation 1, kept on this computer] is already in the author's text!
    nums = [e['number'] for e in prep['restore_map']['entries']]
    assert nums == [2, 3]
    assert literal_ph in prep['prepared_text']
    assert '[Quotation 2, kept on this computer]' in prep['prepared_text']
    assert '[Quotation 3, kept on this computer]' in prep['prepared_text']

    restored = lib.restore_withheld_quotations(
        restore_map=prep['restore_map'],
        text=prep['prepared_text'],
    )
    assert restored['restored_text'] == text
    assert restored['unmatched_placeholders'] == [literal_ph]


def test_structured_proposals_with_placeholder_positions_roundtrip_and_tamper_detection(tmp_path):
    lib, _ = _build_synthetic_library(tmp_path)
    original = (
        f'First, “{LOCAL_QUOTE_A}” however the argument continues. '
        f'Second, “{LOCAL_QUOTE_B}” therefor we conclude.'
    )

    prep = lib.prepare_outgoing_text(text=original, input_kind='draft', fmt='plain', decision='withhold')
    withheld = prep['prepared_text']
    rmap = prep['restore_map']
    ph1 = '[Quotation 1, kept on this computer]'
    ph2 = '[Quotation 2, kept on this computer]'
    assert ph1 in withheld and ph2 in withheld

    # Locate exact offsets inside withheld_text for 4 distinct proposal patterns:
    # 1) Spanning across ph1 (editing punctuation after quote)
    span1_before = f'First, “{ph1}” however'
    span1_start = withheld.index(span1_before)
    span1_end = span1_start + len(span1_before)

    # 2) Strictly after ph2 (spelling fix: therefor -> therefore) using offset + length AND start/end
    typo_word = 'therefor'
    typo_start = withheld.index(typo_word)
    typo_end = typo_start + len(typo_word)

    # 3) Exact placeholder boundary reference
    ph2_start = withheld.index(ph2)
    ph2_end = ph2_start + len(ph2)

    proposals = {
        'edits': [
            {
                'edit_id': 'edit_001',
                'category': 'punctuation',
                'before': span1_before,
                'after': f'First, “{ph1}”; however',
                'span': {'start': span1_start, 'end': span1_end},
                'context': f'{span1_before} the argument continues.',
                'note': f'Add semicolon after {ph1}.',
            },
            {
                'edit_id': 'edit_002',
                'category': 'spelling',
                'before': typo_word,
                'after': 'therefore',
                'start_offset': typo_start,
                'end_offset': typo_end,
                'offset': typo_start,
                'length': len(typo_word),
            },
        ],
        'comments': [
            {
                'comment_id': 'comment_001',
                'anchor': 'Paragraph 1',
                'position': ph2_start,
                'span': {'start': ph2_start, 'end': ph2_end},
                'comment': f'Verify the printed page citation supporting {ph2}.',
            },
        ],
    }

    restored = lib.restore_withheld_quotations(restore_map=rmap, proposals=proposals)
    assert restored['touches_withheld_quotations'] is False
    assert restored['altered_placeholders'] == []
    assert restored['warnings'] == []

    r_edits = restored['restored_proposals']['edits']
    e1 = r_edits[0]
    assert e1['before'] == f'First, “{LOCAL_QUOTE_A}” however'
    assert e1['after'] == f'First, “{LOCAL_QUOTE_A}”; however'
    # Restored character offsets MUST slice the EXACT original string!
    assert original[e1['span']['start']:e1['span']['end']] == e1['before']
    assert LOCAL_QUOTE_A in e1['context']
    assert LOCAL_QUOTE_A in e1['note']

    e2 = r_edits[1]
    assert original[e2['start_offset']:e2['end_offset']] == 'therefor'
    assert original[e2['offset']:e2['offset'] + e2['length']] == 'therefor'

    c1 = restored['restored_proposals']['comments'][0]
    assert original[c1['span']['start']:c1['span']['end']] == LOCAL_QUOTE_B
    assert c1['position'] == original.index(LOCAL_QUOTE_B)
    assert LOCAL_QUOTE_B in c1['comment']

    # Now verify detection when a proposal tries to edit INSIDE or DROP a withheld quotation!
    bad_proposals = {
        'edits': [
            {
                'edit_id': 'edit_bad_drop',
                'category': 'grammar',
                'before': f'First, “{ph1}”',
                'after': 'First, paraphrased summary',
                'span': {'start': withheld.index(ph1) + 4, 'end': withheld.index(ph1) + 12},
            },
        ],
    }
    bad_res = lib.restore_withheld_quotations(restore_map=rmap, proposals=bad_proposals)
    assert bad_res['touches_withheld_quotations'] is True
    reasons = {item['reason'] for item in bad_res['altered_placeholders']}
    assert 'placeholder_modified_or_removed_in_after' in reasons
    assert 'offset_inside_withheld_placeholder' in reasons
    assert bad_res['warnings']


# ---------------------------------------------------------------------------
# 4. Decisions (remove / withhold / mixed), zero "send anyway", & work-record events
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('bad_decision', ['send_anyway', 'bypass', 'ignore', 'allow', 'force', ''])
def test_no_send_anyway_bypass_allowed(tmp_path, bad_decision):
    lib, _ = _build_synthetic_library(tmp_path)
    msg = f'Context: “{LOCAL_QUOTE_A}”'
    with pytest.raises(outgoing_check.OutgoingCheckBypassProhibitedError):
        lib.prepare_outgoing_text(text=msg, input_kind='chat_message', decision=bad_decision)


def test_pending_remove_and_mixed_decisions_plus_project_work_record_events(tmp_path):
    lib, _ = _build_synthetic_library(tmp_path)
    text = f'First quote: “{LOCAL_QUOTE_A}” Middle commentary. Second quote: “{LOCAL_QUOTE_C}” End.'

    # 1. Pending (decision=None): neither silently sent nor silently blocked/mutated
    pending = lib.prepare_outgoing_text(text=text, input_kind='chat_message', decision=None)
    assert pending['ready_to_send'] is False
    assert pending['action_required'] is True
    assert pending['decision'] == 'pending'
    assert pending['prepared_text'] is None
    assert pending['restore_map'] is None
    assert len(pending['events']) == 1
    assert pending['events'][0]['event_type'] == 'outgoing_check_match_found'

    # 2. Remove all matches: prepared_text passes re-check with 0 matches!
    removed = lib.prepare_outgoing_text(text=text, input_kind='chat_message', decision='remove')
    assert removed['ready_to_send'] is True
    assert removed['decision'] == 'remove'
    assert removed['removed_count'] == 2
    assert removed['withheld_count'] == 0
    assert removed['restore_map'] is None
    assert LOCAL_QUOTE_A not in removed['prepared_text']
    assert LOCAL_QUOTE_C not in removed['prepared_text']
    assert 'Middle commentary.' in removed['prepared_text']
    assert lib.check_outgoing_text(text=removed['prepared_text'], input_kind='chat_message')['has_matches'] is False

    # 3. Incomplete match_decisions rejected (cannot leave a match unhandled)
    with pytest.raises(outgoing_check.OutgoingCheckBypassProhibitedError):
        lib.prepare_outgoing_text(
            text=text,
            input_kind='chat_message',
            match_decisions={'match_1': 'withhold'},
        )

    # 4. Mixed decisions (remove match_1, withhold match_2) + recording into enabled Project work record
    enabled_proj = lib.create_project(title='Harbor Essay', work_record_enabled=True)
    disabled_proj = lib.create_project(title='Disabled Essay', work_record_enabled=False)

    # Never-enabled project must not record or create work-record files
    disabled_prep = lib.prepare_outgoing_text(
        text=text,
        input_kind='chat_message',
        match_decisions={'match_1': 'remove', 'match_2': 'withhold'},
        project_id=disabled_proj['id'],
        record_events=True,
    )
    assert disabled_prep['recorded_entries'] == []
    assert not (lib.state / 'work-records' / disabled_proj['id']).exists()

    # Enabled project records match_found, text_removed, and text_withheld cleanly and idempotently
    mixed = lib.prepare_outgoing_text(
        text=text,
        input_kind='chat_message',
        match_decisions={'match_1': 'remove', 'match_2': 'withhold'},
        project_id=enabled_proj['id'],
        record_events=True,
        request_id='req-mixed-1',
    )
    assert mixed['ready_to_send'] is True
    assert mixed['decision'] == 'mixed'
    assert mixed['removed_count'] == 1
    assert mixed['withheld_count'] == 1
    assert LOCAL_QUOTE_A not in mixed['prepared_text']
    assert LOCAL_QUOTE_C not in mixed['prepared_text']
    assert '[Quotation 2, kept on this computer]' in mixed['prepared_text']

    # Restore on mixed output restores ONLY the withheld quote back onto the post-removal text
    restored_mixed = lib.restore_withheld_quotations(
        restore_map=mixed['restore_map'],
        text=mixed['prepared_text'],
    )
    assert LOCAL_QUOTE_C in restored_mixed['restored_text']
    assert LOCAL_QUOTE_A not in restored_mixed['restored_text']

    event_types = [e['entry_type'] for e in mixed['recorded_entries']]
    assert event_types == [
        'outgoing_check_match_found',
        'outgoing_text_removed',
        'outgoing_text_withheld',
    ]

    # Zero Local only wording stored in work-record entries!
    recorded_json = json.dumps(mixed['recorded_entries'])
    assert LOCAL_QUOTE_A not in recorded_json
    assert LOCAL_QUOTE_C not in recorded_json
    assert CANARY_BEFORE not in recorded_json

    # Idempotent retry with same request_id returns existing entries without duplicating
    retry = lib.prepare_outgoing_text(
        text=text,
        input_kind='chat_message',
        match_decisions={'match_1': 'remove', 'match_2': 'withhold'},
        project_id=enabled_proj['id'],
        record_events=True,
        request_id='req-mixed-1',
    )
    assert [e['entry_id'] for e in retry['recorded_entries']] == [e['entry_id'] for e in mixed['recorded_entries']]

    # Conflicting reuse of same request_id with different decision is rejected!
    with pytest.raises(outgoing_check.OutgoingCheckError):
        lib.prepare_outgoing_text(
            text=text,
            input_kind='chat_message',
            decision='remove',
            project_id=enabled_proj['id'],
            record_events=True,
            request_id='req-mixed-1',
        )

    # Hash chain verifies cleanly!
    verification = verify_project_work_record(lib, enabled_proj['id'])
    assert verification['valid'] is True
    assert verification['entry_count'] == 4  # work_record_enabled + 3 outgoing-check events


def test_work_record_model_rejects_agent_forgery_and_raw_source_text(tmp_path):
    lib, _ = _build_synthetic_library(tmp_path)
    proj = lib.create_project(title='Audit Project', work_record_enabled=True)
    from book_library.work_records import record_project_activity

    valid_details = {
        'check_id': 'ogc_test123',
        'input_kind': 'chat_message',
        'match_count': 1,
        'handled_count': 1,
        'decision': 'withhold',
        'matches': [{'match_id': 'match_1', 'work_id': 'w1'}],
    }

    # Agent actor cannot forge outgoing-check events
    with pytest.raises(ValueError, match='user actor'):
        record_project_activity(
            lib,
            proj['id'],
            actor=Actor.agent('codex'),
            entry_type='outgoing_text_withheld',
            summary='Forged event',
            details=valid_details,
            category='record_event',
        )

    # send_anyway decision rejected at model layer
    with pytest.raises(ValueError):
        record_project_activity(
            lib,
            proj['id'],
            actor=Actor.user(),
            entry_type='outgoing_text_withheld',
            summary='Bad decision',
            details={**valid_details, 'decision': 'send_anyway'},
            category='record_event',
        )

    # Raw source wording key rejected at model layer
    with pytest.raises(ValueError, match='cannot store raw text field'):
        record_project_activity(
            lib,
            proj['id'],
            actor=Actor.user(),
            entry_type='outgoing_check_match_found',
            summary='Leaked text',
            details={
                'check_id': 'ogc_test123',
                'input_kind': 'chat_message',
                'match_count': 1,
                'matches': [{'match_id': 'match_1', 'matched_source_text': LOCAL_QUOTE_A}],
            },
            category='record_event',
        )


# ---------------------------------------------------------------------------
# 5. Security, fail-closed permissions, restore validation, and HTTP API tests
# ---------------------------------------------------------------------------


def test_corrupt_ai_permissions_fails_closed(tmp_path):
    lib, _ = _build_synthetic_library(tmp_path)
    (lib.state / 'ai-permissions.json').write_text('{corrupt json', encoding='utf-8')

    with pytest.raises(outgoing_check.OutgoingCheckPermissionError):
        lib.check_outgoing_text(text='Any ordinary message', input_kind='chat_message')

    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url=ORIGIN) as client:
        resp = _api_post(client, '/api/outgoing-check/check', {'text': 'Any ordinary message', 'input_kind': 'chat_message'})
        assert resp.status_code == 409
        assert 'Cannot verify Local only source permissions' in resp.json()['error']


def test_docx_symlink_and_xxe_rejected_and_malformed_restore_map_rejected(tmp_path):
    lib, _ = _build_synthetic_library(tmp_path)
    real_doc = _write_draft_docx(
        tmp_path / 'real.docx',
        body_paragraphs=[{'style': 'Normal', 'runs': [{'text': LOCAL_QUOTE_A}]}],
    )
    link_doc = tmp_path / 'link.docx'
    os.symlink(real_doc, link_doc)
    with pytest.raises(outgoing_check.OutgoingCheckError, match='symlink'):
        lib.check_outgoing_text(file_path=link_doc, input_kind='draft')

    xxe_path = tmp_path / 'xxe.docx'
    with ZipFile(xxe_path, 'w') as zf:
        zf.writestr('word/document.xml', '<!DOCTYPE foo [<!ENTITY xxe "bad">]><w:document/>')
    with pytest.raises(outgoing_check.OutgoingCheckError, match='DOCTYPE'):
        lib.check_outgoing_text(file_path=xxe_path, input_kind='draft')

    # Malformed restore maps: bool instead of int, wrong sha256, deep nesting
    with pytest.raises(outgoing_check.OutgoingCheckError):
        lib.restore_withheld_quotations(
            restore_map={
                'schema_version': 1,
                'check_id': 'ogc_1',
                'original_length': True,
                'withheld_length': 10,
                'entries': [],
            },
            text='hello',
        )

    nested: dict = {}
    cur = nested
    for _ in range(140):
        nxt: dict = {}
        cur['a'] = nxt
        cur = nxt
    with pytest.raises(outgoing_check.OutgoingCheckError, match='nesting depth'):
        lib.restore_withheld_quotations(
            restore_map={
                'schema_version': 1,
                'check_id': 'ogc_1',
                'original_length': 5,
                'withheld_length': 5,
                'entries': [],
            },
            proposals=nested,
        )


def test_http_api_end_to_end_security_and_openapi_contract(tmp_path):
    lib, _ = _build_synthetic_library(tmp_path)
    proj = lib.create_project(title='HTTP Check Project', work_record_enabled=True)
    docx_path = _write_draft_docx(
        tmp_path / 'upload.docx',
        body_paragraphs=[{'style': 'Normal', 'runs': [{'text': f'Body quote: “{LOCAL_QUOTE_A}”'}]}],
        footnotes=[('1', f'Note quote: “{LOCAL_QUOTE_B}”')],
    )
    docx_b64 = base64.b64encode(docx_path.read_bytes()).decode('ascii')

    app = create_app(lib, enable_intake_worker=False)

    # OpenAPI contract checks: no phantom 422s and decision enum strictly withhold | remove
    schema = app.openapi()
    for api_path in (
        '/api/outgoing-check/check',
        '/api/outgoing-check/prepare',
        '/api/outgoing-check/restore',
        '/api/projects/{project_id}/outgoing-check/events',
    ):
        assert api_path in schema['paths']
        post_op = schema['paths'][api_path]['post']
        assert '422' not in post_op['responses']
        assert '400' in post_op['responses']
        assert '403' in post_op['responses']
    prep_schema = schema['paths']['/api/outgoing-check/prepare']['post']['requestBody']['content']['application/json']['schema']
    assert 'send_anyway' not in json.dumps(prep_schema)

    with TestClient(app, base_url=ORIGIN) as client:
        csrf = client.get('/api/ui/bootstrap').json()['csrf']

        # CSRF / origin / content-type / NaN boundaries
        bad_csrf = client.post(
            '/api/outgoing-check/check',
            json={'text': LOCAL_QUOTE_A},
            headers={'Origin': ORIGIN, 'X-CSRF-Token': '0' * 64},
        )
        assert bad_csrf.status_code == 403

        bad_ct = client.post(
            '/api/outgoing-check/check',
            content='text=hello',
            headers={'Origin': ORIGIN, 'X-CSRF-Token': csrf, 'Content-Type': 'text/plain'},
        )
        assert bad_ct.status_code == 415

        bad_nan = client.post(
            '/api/outgoing-check/check',
            content=b'{"text": NaN}',
            headers={'Origin': ORIGIN, 'X-CSRF-Token': csrf, 'Content-Type': 'application/json'},
        )
        assert bad_nan.status_code == 400

        # Streaming chunked oversized body rejected with 413
        def oversized_chunks():
            yield b'{"event_type":"outgoing_check_match_found","check_id":"ogc_1","matches":[],"draft_name":"'
            for _ in range(10):
                yield b'a' * 32768
            yield b'"}'

        too_big = client.post(
            f'/api/projects/{proj["id"]}/outgoing-check/events',
            content=oversized_chunks(),
            headers={'Origin': ORIGIN, 'X-CSRF-Token': csrf, 'Content-Type': 'application/json'},
        )
        assert too_big.status_code == 413

        # 1. Check .docx upload via HTTP API
        chk = _api_post(
            client,
            '/api/outgoing-check/check',
            {'draft_base64': docx_b64, 'filename': 'upload.docx', 'fmt': 'docx', 'input_kind': 'draft'},
            csrf=csrf,
        )
        assert chk.status_code == 200, chk.text
        chk_body = chk.json()
        assert chk_body['match_count'] == 2
        assert chk_body['allow_send_anyway'] is False
        assert CANARY_BEFORE not in chk.text

        # 2. Attempt send_anyway bypass via HTTP API -> rejected with 400
        bypass = _api_post(
            client,
            '/api/outgoing-check/prepare',
            {'text': f'Pasted: {LOCAL_QUOTE_A}', 'decision': 'send_anyway'},
            csrf=csrf,
        )
        assert bypass.status_code == 400
        assert 'cannot be sent as-is' in bypass.json()['error']

        # 3. Prepare with withhold + record events via HTTP API
        prep = _api_post(
            client,
            '/api/outgoing-check/prepare',
            {
                'draft_base64': docx_b64,
                'filename': 'upload.docx',
                'fmt': 'docx',
                'input_kind': 'draft',
                'decision': 'withhold',
                'project_id': proj['id'],
                'record_events': True,
                'request_id': 'http-req-1',
            },
            csrf=csrf,
        )
        assert prep.status_code == 200, prep.text
        prep_body = prep.json()
        assert prep_body['ready_to_send'] is True
        assert prep_body['withheld_count'] == 2
        assert LOCAL_QUOTE_A not in prep_body['prepared_text']
        assert LOCAL_QUOTE_B not in prep_body['prepared_text']
        assert len(prep_body['recorded_entries']) == 2

        # 4. Restore via HTTP API
        rest = _api_post(
            client,
            '/api/outgoing-check/restore',
            {
                'restore_map': prep_body['restore_map'],
                'text': prep_body['prepared_text'],
            },
            csrf=csrf,
        )
        assert rest.status_code == 200, rest.text
        assert rest.json()['restored_text'] == prep_body['check']['extracted_text']

        # 5. Explicit event recording endpoint + 404 on unknown project
        ev = prep_body['events'][0]
        rec_resp = _api_post(
            client,
            f'/api/projects/{proj["id"]}/outgoing-check/events',
            {
                'event_type': 'outgoing_check_match_found',
                'check_id': ev['details']['check_id'],
                'input_kind': 'draft',
                'draft_name': 'upload.docx',
                'matches': ev['details']['matches'],
                'request_id': 'explicit-ev-1',
            },
            csrf=csrf,
        )
        assert rec_resp.status_code == 200, rec_resp.text
        assert rec_resp.json()['recorded'] is True

        missing_proj = _api_post(
            client,
            '/api/projects/no-such-project/outgoing-check/events',
            {
                'event_type': 'outgoing_check_match_found',
                'check_id': 'ogc_missing',
                'input_kind': 'text',
                'matches': ev['details']['matches'],
            },
            csrf=csrf,
        )
        assert missing_proj.status_code == 404


# ---------------------------------------------------------------------------
# 6. Performance on a realistic synthetic demo-size library
# ---------------------------------------------------------------------------


def test_performance_on_demo_size_library(tmp_path):
    """Build a 12-book synthetic library (6 Local only + 6 External allowed, ~180 paragraphs)
    and verify checking both a chat message and a ~1,800-word draft with footnotes runs fast.
    """
    root = tmp_path / 'demo-books'
    specs = []
    target_quote_1 = 'Granite beacons guide coastal barges across tidal channels whenever autumn fog thickens.'
    target_quote_2 = 'Cedar joiners season curved ribs beside salt marshes before laying winter keels.'

    vocab_groups = [
        ('maritime', 'harbor', 'tide', 'anchor', 'compass', 'spar', 'jetty', 'shoal'),
        ('botanical', 'meadow', 'clover', 'willow', 'lichen', 'petal', 'canopy', 'acorn'),
        ('geological', 'basalt', 'quartz', 'canyon', 'strata', 'ridge', 'glacier', 'shale'),
        ('textile', 'spindle', 'bobbin', 'shuttle', 'warp', 'weft', 'flax', 'loom'),
        ('ceramic', 'kiln', 'glaze', 'stoneware', 'slip', 'potter', 'earthen', 'trowel'),
        ('musical', 'cadence', 'prelude', 'reed', 'viola', 'choral', 'canticle', 'drone'),
    ]

    for b_idx in range(12):
        words = vocab_groups[b_idx % len(vocab_groups)]
        paras: list[object] = [('Heading1', f'Synthetic Volume {b_idx + 1}'), f'Author {b_idx + 1}']
        for ch in range(3):
            paras.append(('Heading1', f'Chapter {ch + 1}: Field Studies'))
            for p_idx in range(5):
                sentence = (
                    f'Section {ch + 1} observation {p_idx + 1} in volume {b_idx + 1} records '
                    f'{words[0]} craft around {words[1]} and {words[2]} alongside {words[3]} tools '
                    f'while {words[4]} artisans adjust {words[5]} frames near {words[6]} and {words[7]} sites.'
                )
                if b_idx == 2 and ch == 1 and p_idx == 2:
                    sentence = f'{sentence} {target_quote_1}'
                if b_idx == 5 and ch == 2 and p_idx == 3:
                    sentence = f'{sentence} {target_quote_2}'
                paras.append(sentence)
        path = make_source_docx(root / f'Book_{b_idx + 1:02d}' / f'volume_{b_idx + 1:02d}.docx', paras)
        specs.append({'title': f'Synthetic Volume {b_idx + 1}', 'author': f'Author {b_idx + 1}', 'paths': [path]})

    lib = seed(root, specs)
    works = lib._catalog()['works']
    for wid, w in works.items():
        vol_num = int(w['title'].split()[-1])
        if vol_num <= 6:
            ai_permissions.set_work_permission(
                lib,
                wid,
                permission='local_only',
                origin='institutional_license',
                reason='Synthetic demo-size restricted volume',
            )

    # 1. Chat message check
    chat_msg = f'Can you help organize my outline? I want to respond to "{target_quote_1}" without summarizing.'
    t0 = time.perf_counter()
    chat_res = lib.check_outgoing_text(text=chat_msg, input_kind='chat_message')
    chat_elapsed = time.perf_counter() - t0
    assert chat_res['match_count'] == 1
    assert chat_res['matches'][0]['span']['matched_text'] == target_quote_1
    assert chat_elapsed < 2.0, f'Chat outgoing check took {chat_elapsed:.3f}s'

    # 2. Multi-page Markdown draft (~1,800 words) with footnotes containing 2 Local only quotations
    filler_para = (
        'In this independent analytical section, my own essay examines how historical craft workshops '
        'documented seasonal schedules, apprentice training notebooks, regional trade ledgers, and '
        'cooperative storage barns across several inland valleys over three decades of civic change. '
    ) * 3
    draft_parts = ['# Extended Synthetic Essay\n']
    for idx in range(18):
        draft_parts.append(f'## Part {idx + 1}\n\n{filler_para}\n')
        if idx == 5:
            draft_parts.append(f'As one restricted volume states, “{target_quote_1}”[^1]\n')
        if idx == 12:
            draft_parts.append('Original concluding reflection without any borrowed wording.\n')
    draft_parts.append(f'[^1]: Restricted note passage: “{target_quote_2}”\n')
    long_draft = '\n'.join(draft_parts)
    assert len(long_draft.split()) > 1500

    t1 = time.perf_counter()
    draft_prep = lib.prepare_outgoing_text(
        text=long_draft,
        fmt='markdown',
        filename='long_essay.md',
        input_kind='draft',
        decision='withhold',
    )
    draft_elapsed = time.perf_counter() - t1

    assert draft_prep['ready_to_send'] is True
    assert draft_prep['withheld_count'] == 2
    assert draft_elapsed < 3.0, f'Long draft outgoing check took {draft_elapsed:.3f}s'

    restored = lib.restore_withheld_quotations(
        restore_map=draft_prep['restore_map'],
        text=draft_prep['prepared_text'],
    )
    assert restored['restored_text'] == long_draft


def test_duplicate_quotes_non_reentrant_restore_and_nested_markdown_wrappers(tmp_path):
    lib, _ = _build_synthetic_library(tmp_path)

    # Same Local only quotation repeated twice with different typography + bold+quote Markdown wrapper
    md = (
        f'First mention: **“{LOCAL_QUOTE_A}”** and later repeated: '
        f'"{LOCAL_QUOTE_A.lower()}"'
    )
    prep = lib.prepare_outgoing_text(text=md, fmt='markdown', input_kind='draft', decision='withhold')
    assert prep['withheld_count'] == 2
    assert '**“[Quotation 1, kept on this computer]”**' in prep['prepared_text']
    assert '"[Quotation 2, kept on this computer]"' in prep['prepared_text']
    restored = lib.restore_withheld_quotations(restore_map=prep['restore_map'], text=prep['prepared_text'])
    assert restored['restored_text'] == md

    # Single-pass restore: entry 1's original_text contains entry 2's placeholder literally
    orig_1 = 'Quoted phrase mentioning [Quotation 2, kept on this computer] verbatim.'
    orig_2 = 'Second synthetic withheld sentence.'
    ph1 = '[Quotation 1, kept on this computer]'
    ph2 = '[Quotation 2, kept on this computer]'
    baseline = f'{orig_1} | {orig_2}'
    withheld = f'{ph1} | {ph2}'
    rmap = {
        'schema_version': 1,
        'check_id': 'ogc_singlepass',
        'original_length': len(baseline),
        'withheld_length': len(withheld),
        'entries': [
            {
                'number': 1,
                'placeholder': ph1,
                'original_text': orig_1,
                'original_span': {'start': 0, 'end': len(orig_1)},
                'withheld_span': {'start': 0, 'end': len(ph1)},
            },
            {
                'number': 2,
                'placeholder': ph2,
                'original_text': orig_2,
                'original_span': {'start': len(orig_1) + 3, 'end': len(baseline)},
                'withheld_span': {'start': len(ph1) + 3, 'end': len(withheld)},
            },
        ],
    }
    res_sp = outgoing_check.restore_withheld_quotations(restore_map=rmap, text=withheld)
    assert res_sp['restored_text'] == baseline
    assert res_sp['restored_count'] == 2


def test_unicode_non_ascii_local_only_text_and_work_record_export(tmp_path):
    root = tmp_path / 'unicode-books'
    greek_quote = 'Φωτεινοί φάροι καθοδηγούν πλοία διαμέσου χειμερινών κυμάτων προς ασφαλή λιμένα.'
    doc_path = make_source_docx(
        root / 'Unicode Book' / 'book.docx',
        [('Heading1', 'Maritime Glosses'), 'Eleni Shore', ('Heading1', 'Section 1'), greek_quote],
    )
    lib = seed(root, [{'title': 'Maritime Glosses', 'author': 'Eleni Shore', 'paths': [doc_path]}])
    wid = next(iter(lib._catalog()['works']))
    ai_permissions.set_work_permission(
        lib, wid, permission='local_only', origin='user_choice', reason='Kept local'
    )

    # record_events=True without project_id must fail explicitly
    with pytest.raises(outgoing_check.OutgoingCheckError, match='project_id'):
        lib.check_outgoing_text(text=greek_quote, input_kind='chat_message', record_events=True)

    proj = lib.create_project(title='Unicode Export Project', work_record_enabled=True)
    prep = lib.prepare_outgoing_text(
        text=f'Σημείωση: «{greek_quote}»',
        input_kind='chat_message',
        decision='withhold',
        project_id=proj['id'],
        record_events=True,
    )
    assert prep['withheld_count'] == 1
    assert prep['prepared_text'] == 'Σημείωση: «[Quotation 1, kept on this computer]»'
    rest = lib.restore_withheld_quotations(restore_map=prep['restore_map'], text=prep['prepared_text'])
    assert rest['restored_text'] == f'Σημείωση: «{greek_quote}»'

    # Export project work record in Markdown & HTML and verify labels render without leaking restricted prose
    from book_library.work_records import export_project_work_record
    md_export = export_project_work_record(lib, proj['id'], fmt='markdown')['content']
    html_export = export_project_work_record(lib, proj['id'], fmt='html')['content']
    assert 'Outgoing-text check match found' in md_export
    assert 'Outgoing text withheld' in md_export
    assert 'Outgoing text withheld' in html_export
    assert greek_quote not in md_export
    assert greek_quote not in html_export
