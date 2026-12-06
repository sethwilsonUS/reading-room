"""Tests for explicit Scripture reference parsing, English versification, exact indexing, and CLI queries.

All fixtures use invented synthetic prose and synthetic EPUB/DOCX packages.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import shlex

import pytest

from book_library import cli, disk_guard, exact_index, scripture_refs
from book_library.service import Library
from book_library.storage import SCHEMA, atomic_json, open_sqlite
from test_block_records_characterization import _synthetic_docx, _synthetic_epub


def test_english_versification_table_completeness():
    table = scripture_refs.english_versification_table()
    assert table['versification'] == 'english'
    assert 'Hebrew and Septuagint' in table['versification_note']
    assert 'deferred' in table['versification_note'].lower()

    books = table['books']
    # 39 OT + 27 NT + 18 Episcopal/NRSV Apocrypha = 84 books
    assert len(books) == 84
    assert sum(1 for b in books.values() if b['testament'] == 'OT') == 39
    assert sum(1 for b in books.values() if b['testament'] == 'NT') == 27
    assert sum(1 for b in books.values() if b['testament'] == 'Apocrypha') == 18

    orders = [b['canonical_order'] for b in books.values()]
    assert len(orders) == len(set(orders))

    expected_single = {
        'Obad',
        'Phlm',
        '2John',
        '3John',
        'Jude',
        'EpJer',
        'PrAzar',
        'Sus',
        'Bel',
        'PrMan',
        'Ps151',
    }
    assert expected_single <= set(table['single_chapter_books'])
    for code in expected_single:
        assert books[code]['is_single_chapter'] is True
        assert books[code]['max_chapter'] == 1


def test_single_chapter_and_syntax_variants():
    # Single-chapter normalization across short & 1:N forms
    for raw, expected_code, sc, sv, ec, ev in [
        ('Jude 24', 'Jude', 1, 24, 1, 24),
        ('Jude 1:24', 'Jude', 1, 24, 1, 24),
        ('Phlm 1:4-7', 'Phlm', 1, 4, 1, 7),
        ('Phlm 4-7', 'Phlm', 1, 4, 1, 7),
        ('3 John 11', '3John', 1, 11, 1, 11),
        ('III John 11', '3John', 1, 11, 1, 11),
        ('2 John 9', '2John', 1, 9, 1, 9),
        ('Obad 15', 'Obad', 1, 15, 1, 15),
        ('Letter of Jeremiah 12', 'EpJer', 1, 12, 1, 12),
        ('Ep. Jer. 1:12', 'EpJer', 1, 12, 1, 12),
        ('Prayer of Azariah 29', 'PrAzar', 1, 29, 1, 29),
        ('Song of the Three Jews 29', 'PrAzar', 1, 29, 1, 29),
        ('Sg. Three 29', 'PrAzar', 1, 29, 1, 29),
        ('Susanna 23', 'Sus', 1, 23, 1, 23),
        ('Sus 1:23', 'Sus', 1, 23, 1, 23),
        ('Bel and the Dragon 14', 'Bel', 1, 14, 1, 14),
        ('Bel 1:14', 'Bel', 1, 14, 1, 14),
        ('Prayer of Manasseh 12', 'PrMan', 1, 12, 1, 12),
        ('Pr. Man. 1:12', 'PrMan', 1, 12, 1, 12),
        ('Ps 151:1-7', 'Ps151', 1, 1, 1, 7),
    ]:
        refs = scripture_refs.extract_scripture_references(raw)
        assert len(refs) == 1, f'Failed on {raw!r}: {refs}'
        r = refs[0]
        assert (r.book_code, r.start_chapter, r.start_verse, r.end_chapter, r.end_verse) == (
            expected_code, sc, sv, ec, ev
        )
        assert r.versification == 'english'
        assert r.resolution_kind == 'explicit'

    # Cross-chapter range
    cross = scripture_refs.extract_scripture_references('Gen 1:26-2:3')
    assert len(cross) == 1
    assert cross[0].book_code == 'Gen'
    assert (cross[0].start_chapter, cross[0].start_verse, cross[0].end_chapter, cross[0].end_verse) == (1, 26, 2, 3)
    assert cross[0].start_key == 1026 and cross[0].end_key == 2003

    # Comma/semicolon list and continuations
    listed = scripture_refs.extract_scripture_references('Rom 8:1, 4, 28-30; 12:1-2')
    assert [(r.book_code, r.normalized_ref, r.start_key, r.end_key) for r in listed] == [
        ('Rom', 'Rom 8:1', 8001, 8001),
        ('Rom', 'Rom 8:4', 8004, 8004),
        ('Rom', 'Rom 8:28-30', 8028, 8030),
        ('Rom', 'Rom 12:1-2', 12001, 12002),
    ]

    # Whole chapters and chapter ranges
    ch_refs = scripture_refs.extract_scripture_references('See Ps 22-23 and Isa 40.')
    assert [(r.book_code, r.start_chapter, r.start_verse, r.end_chapter, r.end_verse, r.start_key, r.end_key) for r in ch_refs] == [
        ('Ps', 22, None, 23, None, 22000, 23999),
        ('Isa', 40, None, 40, None, 40000, 40999),
    ]

    # Roman numeral prefixes, Roman chapters, and dot separators
    rom_refs = scripture_refs.extract_scripture_references('Compare II Cor. iv. 7 and 1 Kgs viii:12-21.')
    assert [(r.book_code, r.normalized_ref, r.start_key, r.end_key) for r in rom_refs] == [
        ('2Cor', '2 Cor 4:7', 4007, 4007),
        ('1Kgs', '1 Kgs 8:12-21', 8012, 8021),
    ]

    # Open-ended f. / ff. flagged cleanly without inventing false verses
    open_refs = scripture_refs.extract_scripture_references('Read John 3:16f. and Rom 8:28ff.')
    assert len(open_refs) == 2
    assert open_refs[0].open_ended is True
    assert open_refs[0].open_ended_marker == 'f.'
    assert open_refs[0].end_verse == 16
    assert open_refs[0].normalized_ref == 'John 3:16f.'
    assert open_refs[1].open_ended is True
    assert open_refs[1].open_ended_marker == 'ff.'
    assert open_refs[1].end_verse == 28
    assert open_refs[1].normalized_ref == 'Rom 8:28ff.'

    # Verse parts 15a / 15b
    part_refs = scripture_refs.extract_scripture_references('Notice Rom 8:15a and Gal 3:16a-b and 1 Cor 15:20b-21a.')
    assert [(r.normalized_ref, r.start_verse, r.end_verse, r.start_verse_part, r.end_verse_part) for r in part_refs] == [
        ('Rom 8:15a', 15, 15, 'a', 'a'),
        ('Gal 3:16a-b', 16, 16, 'a', 'b'),
        ('1 Cor 15:20b-21a', 20, 21, 'b', 'a'),
    ]


def test_synthetic_corpus_measured_recall_precision_and_fp_rate():
    """Measure recall, precision, and false-positive rate on a synthetic reference corpus."""
    positive_corpus: list[tuple[str, str, list[tuple[str, int, int]]]] = [
        # (text, source_kind, [(book_code, start_key, end_key), ...])
        ('See Genesis 1:1 and Exod. 20:1-17.', 'paragraph', [('Gen', 1001, 1001), ('Exod', 20001, 20017)]),
        ('Leviticus 19:18 is echoed in Deut 6:4-5.', 'paragraph', [('Lev', 19018, 19018), ('Deut', 6004, 6005)]),
        ('Compare Num. 6:24-26 with Josh 1:9.', 'paragraph', [('Num', 6024, 6026), ('Josh', 1009, 1009)]),
        ('In Judges 4:4 and Ruth 1:16-17, leadership shifts.', 'paragraph', [('Judg', 4004, 4004), ('Ruth', 1016, 1017)]),
        ('1 Sam 3:10; 2 Sam 7:12-16', 'paragraph', [('1Sam', 3010, 3010), ('2Sam', 7012, 7016)]),
        ('1 Kgs viii:12-21 and II Kgs. 2:9', 'paragraph', [('1Kgs', 8012, 8021), ('2Kgs', 2009, 2009)]),
        ('I Chron. 16:34 and 2 Chr 7:14', 'paragraph', [('1Chr', 16034, 16034), ('2Chr', 7014, 7014)]),
        ('Ezra 7:10; Neh. 8:8; Esth 4:14; Est. 4:16', 'paragraph', [('Ezra', 7010, 7010), ('Neh', 8008, 8008), ('Esth', 4014, 4014), ('Esth', 4016, 4016)]),
        ('Job 19:25 and (Job 38-41)', 'paragraph', [('Job', 19025, 19025), ('Job', 38000, 41999)]),
        ('Ps 22-23 and Psa. xxiii. 1-6', 'paragraph', [('Ps', 22000, 23999), ('Ps', 23001, 23006)]),
        ('Prov 3:5-6; Eccl 3:1-8; Qoh 12:13', 'paragraph', [('Prov', 3005, 3006), ('Eccl', 3001, 3008), ('Eccl', 12013, 12013)]),
        ('Song of Songs 2:1 and Cant. 8:6', 'paragraph', [('Song', 2001, 2001), ('Song', 8006, 8006)]),
        ('Isa 40 and Is. 53:4-6 and Isaiah 6:1-8', 'paragraph', [('Isa', 40000, 40999), ('Isa', 53004, 53006), ('Isa', 6001, 6008)]),
        ('Jer 31:31-34; Lam 3:22-23; Ezek 37:1-14', 'paragraph', [('Jer', 31031, 31034), ('Lam', 3022, 3023), ('Ezek', 37001, 37014)]),
        ('Dan 7:13-14; Hos 6:6; Joel 2:28-32', 'paragraph', [('Dan', 7013, 7014), ('Hos', 6006, 6006), ('Joel', 2028, 2032)]),
        ('Amos 5:24; Am. 8:11; Obad 15; Jonah 2:2', 'paragraph', [('Amos', 5024, 5024), ('Amos', 8011, 8011), ('Obad', 1015, 1015), ('Jonah', 2002, 2002)]),
        ('Mic 6:8; Nah 1:7; Hab 2:4; Zeph 3:17', 'paragraph', [('Mic', 6008, 6008), ('Nah', 1007, 1007), ('Hab', 2004, 2004), ('Zeph', 3017, 3017)]),
        ('Hag 2:9; Zech 9:9; Mal 4:2', 'paragraph', [('Hag', 2009, 2009), ('Zech', 9009, 9009), ('Mal', 4002, 4002)]),
        ('Matt 5:1-12; Mt. 28:19-20; Mark 10:45', 'paragraph', [('Matt', 5001, 5012), ('Matt', 28019, 28020), ('Mark', 10045, 10045)]),
        ('Mark 4', 'heading', [('Mark', 4000, 4999)]),
        ('Luke 1:26-2:20 and Lk 15:11-32', 'paragraph', [('Luke', 1026, 2020), ('Luke', 15011, 15032)]),
        ('John 1:1-14 and Jn. 3:16f.', 'paragraph', [('John', 1001, 1014), ('John', 3016, 3016)]),
        ('Acts 2:38 and (Acts 15)', 'paragraph', [('Acts', 2038, 2038), ('Acts', 15000, 15999)]),
        ('Rom 8:1, 4, 28-30; 12:1-2', 'paragraph', [('Rom', 8001, 8001), ('Rom', 8004, 8004), ('Rom', 8028, 8030), ('Rom', 12001, 12002)]),
        ('1 Cor 13:4-7 and II Cor. iv. 7', 'paragraph', [('1Cor', 13004, 13007), ('2Cor', 4007, 4007)]),
        ('Gal 5:22-23; Eph 2:8-9; Phil 2:5-11; Col 1:15-20', 'paragraph', [('Gal', 5022, 5023), ('Eph', 2008, 2009), ('Phil', 2005, 2011), ('Col', 1015, 1020)]),
        ('1 Thess 4:13-18; 2 Thess 3:3; 1 Tim 2:5; 2 Tim 3:16', 'paragraph', [('1Thess', 4013, 4018), ('2Thess', 3003, 3003), ('1Tim', 2005, 2005), ('2Tim', 3016, 3016)]),
        ('Titus 2:11; Phlm 1:4-7; Heb 11:1; Jas 1:5', 'paragraph', [('Titus', 2011, 2011), ('Phlm', 1004, 1007), ('Heb', 11001, 11001), ('Jas', 1005, 1005)]),
        ('1 Pet 2:9; 2 Pet 1:4; 1 John 4:8; 2 John 6; 3 John 11; Jude 24; Rev 21:1-5', 'paragraph', [
            ('1Pet', 2009, 2009),
            ('2Pet', 1004, 1004),
            ('1John', 4008, 4008),
            ('2John', 1006, 1006),
            ('3John', 1011, 1011),
            ('Jude', 1024, 1024),
            ('Rev', 21001, 21005),
        ]),
        # Apocrypha / Deuterocanonical
        ('Tob 4:7; Jdt 8:14; Add Esth 13:8-11; Wis 7:26; Sir 24:1-4; Bar 3:9', 'paragraph', [
            ('Tob', 4007, 4007),
            ('Jdt', 8014, 8014),
            ('AddEsth', 13008, 13011),
            ('Wis', 7026, 7026),
            ('Sir', 24001, 24004),
            ('Bar', 3009, 3009),
        ]),
        ('Ep Jer 12; Pr Azar 29; Sus. 23; Bel. 14; 1 Macc 2:19; 2 Macc 7:9; 1 Esd 4:38; Pr Man 1; 2 Esd 7:120; 3 Macc 6:18; 4 Macc 1:1', 'paragraph', [
            ('EpJer', 1012, 1012),
            ('PrAzar', 1029, 1029),
            ('Sus', 1023, 1023),
            ('Bel', 1014, 1014),
            ('1Macc', 2019, 2019),
            ('2Macc', 7009, 7009),
            ('1Esd', 4038, 4038),
            ('PrMan', 1001, 1001),
            ('2Esd', 7120, 7120),
            ('3Macc', 6018, 6018),
            ('4Macc', 1001, 1001),
        ]),
        ('Ex. 3:14 and Gen. 1.1 and Rom 8:15a', 'paragraph', [
            ('Exod', 3014, 3014),
            ('Gen', 1001, 1001),
            ('Rom', 8015, 8015),
        ]),
    ]

    negative_corpus: list[tuple[str, str]] = [
        ('Is 3:15 good for our committee meeting?', 'paragraph'),
        ('Am 8:10 departures usually arrive by noon.', 'paragraph'),
        ('Am 1:15 calls are difficult to schedule.', 'paragraph'),
        ('Is 10:30 too late for lunch?', 'paragraph'),
        ('Ex. 3 illustrates the sample calculation on p. 42.', 'paragraph'),
        ('Est. 1998 in a small coastal town.', 'paragraph'),
        ('Est. 15 minutes for delivery.', 'paragraph'),
        ('Job 1 failed to complete before 3:15 p.m.', 'paragraph'),
        ('Job 2024 was archived in the warehouse.', 'paragraph'),
        ('Mark 12:30 p.m. on the printed schedule.', 'paragraph'),
        ('Mark 4 was a major hardware revision.', 'paragraph'),
        ('Mark IV prototypes sailed from the harbor.', 'paragraph'),
        ('Mark 3:1 ratio yielded three parts water.', 'paragraph'),
        ('Luke 2:1 odds seemed unlikely.', 'paragraph'),
        ('Luke 2024 remained unopened.', 'paragraph'),
        ('John 2024 annual ledger, pp. 12-15.', 'paragraph'),
        ('John 3rd edition appeared in 1999.', 'paragraph'),
        ('King James 1 authorized the printing.', 'paragraph'),
        ('Pope John 23 convened the council.', 'paragraph'),
        ('St. Jude 2 was listed on the directory.', 'paragraph'),
        ('Acts 2 and 3 of the drama unfold slowly.', 'paragraph'),
        ('Numbers 1-10 are printed in boldface on page 15.', 'paragraph'),
        ('Judges 3 through 5 scored the exhibition.', 'paragraph'),
        ('Song 4 in the evening hymnal had four stanzas.', 'paragraph'),
        ('Ruth 2 years later moved across town.', 'paragraph'),
        ('Sir 12 remained on the roster.', 'paragraph'),
        ('Bar 2 closed before midnight.', 'paragraph'),
        ('Wis 3 failed validation.', 'paragraph'),
        ('Sus 4 and Bel 2 were unlabeled specimen jars.', 'paragraph'),
        ('Mt. 14 rises above the valley.', 'paragraph'),
        ('I John saw the distant beacon at 4:45 a.m.', 'paragraph'),
        ('Commentary on Romans, vol. 2, p. 145.', 'paragraph'),
        ('1 Corinthians: A Historical Introduction (2010), p. 88.', 'paragraph'),
        ('See https://example.org/john.3.16 or doi:10.1234/rom.8.28.', 'paragraph'),
        ('Genesis 55:1 does not exist in English versification.', 'paragraph'),
        ('John 3:99 is out of verse bounds.', 'paragraph'),
        ('Jude 30 exceeds the single-chapter verse count.', 'paragraph'),
        ('Obad 25 exceeds Obadiah.', 'paragraph'),
        ('Ps 152:1 is out of chapter bounds.', 'paragraph'),
        ('The train leaves at 3:15 and arrives at 4:20 on 2024-12-06.', 'paragraph'),
        ('Ratios of 4:1 and 3:2 appeared in table 15.', 'paragraph'),
        ('is 3:15 or am 8:10 or job 1:1 or mark 4:1 lowercase prose.', 'paragraph'),
    ]

    expected_total = 0
    matched_expected = 0
    false_positives_on_pos = 0
    for text, kind, expected_spans in positive_corpus:
        refs = scripture_refs.extract_scripture_references(text, source_kind=kind)
        actual_keys = [(r.book_code, r.start_key, r.end_key) for r in refs]
        expected_total += len(expected_spans)
        for item in expected_spans:
            if item in actual_keys:
                matched_expected += 1
        for item in actual_keys:
            if item not in expected_spans:
                false_positives_on_pos += 1

    neg_false_positives = 0
    neg_hits: list[tuple[str, list[str]]] = []
    for text, kind in negative_corpus:
        refs = scripture_refs.extract_scripture_references(text, source_kind=kind)
        if refs:
            neg_false_positives += len(refs)
            neg_hits.append((text, [r.normalized_ref for r in refs]))

    total_predicted = matched_expected + false_positives_on_pos + neg_false_positives
    recall = matched_expected / expected_total
    precision = matched_expected / total_predicted if total_predicted else 0.0
    fp_rate = (false_positives_on_pos + neg_false_positives) / len(negative_corpus)

    print(
        f'\n[Scripture Corpus Metrics] expected={expected_total} matched={matched_expected} '
        f'recall={recall:.4f} precision={precision:.4f} '
        f'neg_cases={len(negative_corpus)} neg_fp={neg_false_positives} fp_rate={fp_rate:.4f}'
    )
    assert recall == 1.0, f'Expected 100% recall on synthetic positive corpus, got {recall:.4f}'
    assert neg_false_positives == 0, f'Unexpected false positives on negative corpus: {neg_hits}'
    assert precision == 1.0


def _build_scripture_test_library(root: Path) -> tuple[Library, dict[str, str]]:
    root.mkdir(parents=True, exist_ok=True)
    (root / '.catalog').mkdir(exist_ok=True)

    epub_path = _synthetic_epub(
        root / 'GospelNotes' / 'gospel-notes.epub',
        {
            'chapter1.xhtml': (
                '<h1 id="ch1">Chapter 1: Creation and Word</h1>'
                '<span epub:type="pagebreak" id="p42" title="42"/>'
                '<p id="p42a">Opening commentary engages Gen 1:26-2:3 and John 1:1-14.</p>'
                '<span epub:type="pagebreak" id="p43" title="43"/>'
                '<p id="p43a">A closing reflection cites Jude 1:20-25 and Phlm 1:4-7.</p>'
            ),
        },
        ['chapter1.xhtml'],
    )
    docx_path = _synthetic_docx(
        root / 'ProphetsGuide' / 'prophets-guide.docx',
        [
            ('Heading1', 'Isa 40'),
            'Comfort motifs run through Ps 22-23 and II Cor. iv. 7.',
            'Additional discussion treats Rom 8:1, 4, 28-30; 12:1-2 and 1 Kgs viii:12-21.',
            'Ordinary prose mentions a meeting at 3:15 and Est. 1998 without false hits.',
        ],
    )

    (root / '.catalog' / 'library.json').write_text(
        json.dumps({
            'books': [
                {
                    'title': 'Synthetic Gospel Notes',
                    'author': 'Hannah Albright',
                    'folder': str(epub_path.parent),
                    'files': [{'path': str(epub_path), 'name': epub_path.name, 'format': 'epub'}],
                },
                {
                    'title': 'Synthetic Prophets Guide',
                    'author': 'Caleb Vance',
                    'folder': str(docx_path.parent),
                    'files': [{'path': str(docx_path), 'name': docx_path.name, 'format': 'docx'}],
                },
            ]
        }),
        encoding='utf-8',
    )
    lib = Library(root)
    sync_res = lib.sync(semantic=False)
    assert sync_res['changed'] is True
    by_title = {b['title']: b['id'] for b in lib.books()}
    return lib, by_title


def test_exact_index_covering_queries_honest_locators_and_incremental_rebuild(tmp_path):
    lib, by_title = _build_scripture_test_library(tmp_path / 'books')
    gospel_id = by_title['Synthetic Gospel Notes']
    prophets_id = by_title['Synthetic Prophets Guide']

    # Covering queries: verse inside multi-chapter range, whole chapter, single-chapter, Roman numeral
    gen_res = lib.scripture_passage('Gen 1:28')
    assert gen_res['versification'] == 'english'
    assert 'Hebrew and Septuagint' in gen_res['versification_note']
    assert gen_res['index_available'] is True
    assert gen_res['total_matches'] == 1
    assert gen_res['books'][0]['work_id'] == gospel_id
    gen_match = gen_res['books'][0]['matches'][0]
    assert gen_match['normalized_ref'] == 'Gen 1:26-2:3'
    assert gen_match['resolution_kind'] == 'explicit'
    assert gen_match['source_kind'] == 'paragraph'
    assert gen_match['locator']['rung'] == 'printed_page'
    assert gen_match['locator']['type'] == 'page'
    assert gen_match['locator']['value'] in {'42', '43'}
    assert gen_match['passage_id']

    isa_res = lib.scripture_passage('Isa 40:5')
    assert isa_res['total_matches'] == 1
    isa_match = isa_res['books'][0]['matches'][0]
    assert isa_match['work_id'] == prophets_id
    assert isa_match['source_kind'] == 'heading'
    assert isa_match['normalized_ref'] == 'Isa 40'
    # DOCX lacks printed pages -> falls back to chapter_or_section, never extraction ordinals
    assert isa_match['locator']['rung'] == 'chapter_or_section'
    assert 'ordinal' not in str(isa_match['locator'].get('value') or '').lower()

    ps_res = lib.scripture_passage('Ps 23:4')
    assert ps_res['total_matches'] == 1
    assert ps_res['books'][0]['matches'][0]['normalized_ref'] == 'Ps 22-23'

    cor_res = lib.scripture_passage('2 Cor 4:7')
    assert cor_res['total_matches'] == 1
    assert cor_res['books'][0]['matches'][0]['raw_text'] == 'II Cor. iv. 7'

    kgs_res = lib.scripture_passage('1 Kgs 8:15')
    assert kgs_res['total_matches'] == 1
    assert kgs_res['books'][0]['matches'][0]['normalized_ref'] == '1 Kgs 8:12-21'

    rom_res = lib.scripture_passage('Rom 8:29')
    assert rom_res['total_matches'] == 1
    assert rom_res['books'][0]['matches'][0]['normalized_ref'] == 'Rom 8:28-30'

    jude_res = lib.scripture_passage('Jude 24')
    assert jude_res['total_matches'] == 1
    assert jude_res['books'][0]['matches'][0]['normalized_ref'] == 'Jude 20-25'

    phlm_res = lib.scripture_passage('Phlm 5')
    assert phlm_res['total_matches'] == 1
    assert phlm_res['books'][0]['matches'][0]['normalized_ref'] == 'Phlm 4-7'

    # False positive prose inside DOCX ("3:15", "Est. 1998") must NOT match
    assert lib.scripture_passage('Esth 1:1')['total_matches'] == 0

    # Book filter & source-kind filter
    assert lib.scripture_passage('Isa 40:5', source_kind='paragraph')['total_matches'] == 0
    assert lib.scripture_passage('Isa 40:5', source_kind='heading')['total_matches'] == 1
    assert lib.scripture_passage('Gen 1:28', book='Prophets')['total_matches'] == 0
    assert lib.scripture_passage('Gen 1:28', book=gospel_id)['total_matches'] == 1

    # Verify compute_work_signature incorporates scripture_index_version
    sig_v1 = exact_index.compute_work_signature(
        gospel_id, {'id': gospel_id, 'title': 'T'}, [], (), lib.state,
        index_version='8', extract_version='3', structure_version='9',
        block_format='normalized_v1', scripture_index_version='1',
    )
    sig_v2 = exact_index.compute_work_signature(
        gospel_id, {'id': gospel_id, 'title': 'T'}, [], (), lib.state,
        index_version='8', extract_version='3', structure_version='9',
        block_format='normalized_v1', scripture_index_version='2',
    )
    assert sig_v1 != sig_v2

    # Incremental shard reuse when nothing changed
    assert disk_guard.exact_build_needed(lib) is False
    noop = lib.sync(semantic=False)
    assert noop['changed'] is False

    # Simulate an existing sharded generation built before scripture_index_version
    active = lib._active()
    manifest_path = lib.state / 'generations' / active['manifest']
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    manifest.pop('scripture_index_version', None)
    for work_entry in manifest['works'].values():
        work_entry['work_signature'] = '0' * 64
    atomic_json(manifest_path, manifest)
    old_active = dict(active)
    old_active.pop('scripture_index_version', None)
    atomic_json(lib.state / 'current.json', old_active)

    assert lib.status()['index_pending'] is True
    assert disk_guard.exact_build_needed(lib) is True
    upgraded = lib.sync(semantic=False)
    assert upgraded['changed'] is True
    assert upgraded['rebuilt_works'] == 2
    assert upgraded['reused_works'] == 0
    assert lib._active()['scripture_index_version'] == scripture_refs.SCRIPTURE_INDEX_VERSION

    # Subsequent sync reuses all shards incrementally
    assert disk_guard.exact_build_needed(lib) is False
    assert lib.sync(semantic=False)['changed'] is False


def test_legacy_sqlite_and_graceful_degradation_without_scripture_table(tmp_path):
    lib, _ = _build_scripture_test_library(tmp_path / 'books')

    # 1. Pre-existing legacy index WITHOUT scripture_refs degrades gracefully
    legacy_no_scripture = tmp_path / 'legacy_without_scripture.sqlite3'
    with open_sqlite(legacy_no_scripture) as db:
        db.executescript(SCHEMA)
        db.commit()
    with open_sqlite(legacy_no_scripture) as db:
        res = exact_index.query_scripture_refs(db, 'John 3:16')
        assert res['index_available'] is False
        assert res['total_matches'] == 0
        assert res['books'] == []
        assert res['versification'] == 'english'
        assert res['warnings']

    # 2. Legacy SQLite DB WITH scripture_refs works identically
    legacy_with_scripture = tmp_path / 'legacy_with_scripture.sqlite3'
    with open_sqlite(legacy_with_scripture) as db:
        db.executescript(exact_index.SHARD_SCHEMA)
        with lib._db() as src:
            for table in exact_index._EXACT_TABLES:
                rows = src.execute(f'SELECT * FROM "{table}"').fetchall()
                if rows:
                    placeholders = ','.join('?' for _ in rows[0])
                    db.executemany(
                        f'INSERT INTO "{table}" VALUES({placeholders})',
                        [tuple(r) for r in rows],
                    )
        db.commit()
    with open_sqlite(legacy_with_scripture) as db:
        res = exact_index.query_scripture_refs(db, 'Gen 1:28')
        assert res['index_available'] is True
        assert res['total_matches'] == 1
        assert res['books'][0]['matches'][0]['normalized_ref'] == 'Gen 1:26-2:3'


def test_cli_scripture_passage_validation_and_docs_parity(tmp_path, capsys, monkeypatch):
    lib, by_title = _build_scripture_test_library(tmp_path / 'books')
    p = cli.parser()

    # Run JSON query via cli.run
    args = p.parse_args(['--root', str(lib.root), 'scripture', 'passage', 'Rom 8:29', '--json'])
    out = cli.run(args)
    assert out['versification'] == 'english'
    assert out['total_matches'] == 1
    assert out['books'][0]['work_id'] == by_title['Synthetic Prophets Guide']

    # Run plain-text CLI output via cli.main
    monkeypatch.setattr(
        'sys.argv',
        ['library', '--root', str(lib.root), 'scripture', 'passage', 'Gen 1:28'],
    )
    rc = cli.main()
    assert rc == 0
    captured = capsys.readouterr().out
    assert 'Scripture reading:' in captured
    assert 'Versification: english' in captured
    assert 'Hebrew and Septuagint' in captured
    assert 'Synthetic Gospel Notes' in captured
    assert 'Gen 1:26-2:3' in captured

    # Negative input boundary tests
    for bad_ref in (
        '',
        '   ',
        'John 3:16 banana',
        'John 3:16 banana Rom 8:28',
        'Gen 99:1',
        'NotABook 1:1',
        'John\x00 3:16',
    ):
        with pytest.raises(ValueError):
            lib.scripture_passage(bad_ref)
    # Multi-book query works cleanly when separated by semicolon
    multi_book = lib.scripture_passage('Gen 1:28; Isa 40:5')
    assert multi_book['total_matches'] == 2
    assert multi_book['total_books'] == 2

    # Unindexed library fails clearly
    empty_root = tmp_path / 'unindexed'
    empty_root.mkdir()
    with pytest.raises(ValueError, match='No index yet'):
        Library(empty_root).scripture_passage('John 3:16')
    with pytest.raises(ValueError):
        lib.scripture_passage('John 3:16', limit=0)
    with pytest.raises(ValueError):
        lib.scripture_passage('John 3:16', limit=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        lib.scripture_passage('John 3:16', source_kind='footnote')

    # Verify all fenced ./bin/library commands in docs/using-the-library.md parse cleanly
    doc_path = Path(__file__).resolve().parent.parent / 'docs' / 'using-the-library.md'
    doc_text = doc_path.read_text(encoding='utf-8')
    parsed_scripture_cmds = 0
    for block in re.findall(r'```sh\n(.*?)```', doc_text, flags=re.DOTALL):
        for raw_line in block.splitlines():
            line = raw_line.strip()
            if not line or not line.startswith('./bin/library '):
                continue
            tokens = shlex.split(line)[1:]
            ns = p.parse_args(tokens)
            if ns.command == 'scripture':
                parsed_scripture_cmds += 1
    assert parsed_scripture_cmds >= 3


def test_scripture_parser_audit_edge_cases():
    # Per-chapter verse bounds (Apocrypha high chapters & strict OT/NT bounds)
    assert [m.normalized_ref for m in scripture_refs.extract_scripture_references('See 1 Macc 10:89 and 2 Esd 7:140.')] == [
        '1 Macc 10:89',
        '2 Esd 7:140',
    ]
    assert scripture_refs.extract_scripture_references('Invalid Gen 1:67 and Gen 1:32.') == []
    with pytest.raises(ValueError):
        scripture_refs.parse_scripture_query('Gen 1:67')

    # Single-chapter comma/semicolon continuations with explicit verse prefix and verse parts
    assert [m.normalized_ref for m in scripture_refs.extract_scripture_references('Compare Gen 1, vv. 2-4 here.')] == [
        'Gen 1:2-4',
    ]
    assert [m.normalized_ref for m in scripture_refs.extract_scripture_references('Compare Gen 1, vv. 2a-4 here.')] == [
        'Gen 1:2a-4',
    ]
    assert [m.normalized_ref for m in scripture_refs.extract_scripture_references('Compare Gen 1; vv. 2a-4b here.')] == [
        'Gen 1',
        'Gen 1:2a-4b',
    ]
    assert [m.normalized_ref for m in scripture_refs.extract_scripture_references('See Gen 1, vv. 2a-b and Rom 8:1; v. 4a.')] == [
        'Gen 1:2a-b',
        'Rom 8:1',
        'Rom 8:4a',
    ]

    # Semicolon + Roman numeral chapter continuation (including Roman 'v.')
    assert [m.normalized_ref for m in scripture_refs.extract_scripture_references('Read II Cor. iv. 7; vi. 3.')] == [
        '2 Cor 4:7',
        '2 Cor 6:3',
    ]
    assert [m.normalized_ref for m in scripture_refs.extract_scripture_references('Read II Cor. iv. 7; v. 3.')] == [
        '2 Cor 4:7',
        '2 Cor 5:3',
    ]

    # Start-verse part must not leak onto bare end verse
    assert [m.normalized_ref for m in scripture_refs.extract_scripture_references('Compare John 3:16a-17.')] == [
        'John 3:16a-17',
    ]

    # Sentence period before numbered book does not absorb the book prefix as a verse
    assert [
        m.normalized_ref
        for m in scripture_refs.extract_scripture_references('See Gen 1. 1 John 4:8 teaches love.')
    ] == ['Gen 1', '1 John 4:8']

    # Verb-initial prose after verse continuation does not drop valid verses,
    # while explicit counted nouns do drop spurious numbers
    assert [
        m.normalized_ref
        for m in scripture_refs.extract_scripture_references('John 3:16, 18 are examples.')
    ] == ['John 3:16', 'John 3:18']
    assert [
        m.normalized_ref
        for m in scripture_refs.extract_scripture_references('In Rom 8:1, 5 reasons exist.')
    ] == ['Rom 8:1']


def test_scripture_query_across_more_than_max_open_shards(tmp_path):
    books_dir = tmp_path / 'books_many'
    (books_dir / '.catalog').mkdir(parents=True, exist_ok=True)
    catalog_books: list[dict[str, object]] = []
    for idx in range(1, 19):  # > MAX_OPEN_SHARDS (16)
        epub_path = _synthetic_epub(
            books_dir / f'Vol{idx:02d}' / f'book_{idx:02d}.epub',
            {
                'chapter1.xhtml': (
                    f'<h1 id="ch1">Chapter {idx}</h1>'
                    f'<p id="p1">Synthetic note {idx} engages Rom 8:28 carefully.</p>'
                )
            },
            ['chapter1.xhtml'],
        )
        catalog_books.append({
            'title': f'Synthetic Volume {idx:02d}',
            'author': 'Survey Author',
            'folder': str(epub_path.parent),
            'files': [{'path': str(epub_path), 'name': epub_path.name, 'format': 'epub'}],
        })
    (books_dir / '.catalog' / 'library.json').write_text(
        json.dumps({'books': catalog_books}),
        encoding='utf-8',
    )
    lib = Library(books_dir)
    lib.sync(semantic=False)

    full = lib.scripture_passage('Rom 8:28', limit=100)
    assert full['total_books'] == 18
    assert full['total_matches'] == 18
    assert full['truncated'] is False

    limited = lib.scripture_passage('Rom 8:28', limit=5)
    assert limited['total_matches'] == 5
    assert limited['total_books'] == 5
    assert limited['truncated'] is True


def test_scripture_stale_files_live_curation_and_witnesses(tmp_path, monkeypatch):
    lib, by_title = _build_scripture_test_library(tmp_path / 'books')

    # Live passage curation (Rung 3 section -> Rung 2 standard_reference) and
    # post-index page witness (Rung 2 -> Rung 1 printed_page) without rebuild
    before = lib.scripture_passage('Rom 8:29')
    match = before['books'][0]['matches'][0]
    passage_id = match['passage_id']
    assert passage_id
    assert match['locator']['rung'] == 'chapter_or_section'

    lib.annotate(
        passage_id,
        {
            'field': 'bibliography',
            'value': {
                'standard_reference': 'PG §1.1',
            },
            'origin': 'user',
            'status': 'confirmed',
            'evidence': 'Confirmed standard section reference on passage.',
        },
    )
    with_std_ref = lib.scripture_passage('Rom 8:29')
    s_loc = with_std_ref['books'][0]['matches'][0]['locator']
    assert s_loc['rung'] == 'standard_reference'
    assert s_loc['value'] == 'PG §1.1'
    assert s_loc['verified'] is True

    lib.record_page_witness({
        'target_scope': 'passage',
        'target_id': passage_id,
        'page': '214',
        'witness_identity': 'Synthetic Print Desk Copy',
        'witness_kind': 'print_copy',
        'edition_evidence': 'Matched synthetic 1st printing.',
        'same_edition': True,
        'checked_by': 'Reviewer A',
        'checked_at': '2026-12-06',
    })
    with_witness = lib.scripture_passage('Rom 8:29')
    w_loc = with_witness['books'][0]['matches'][0]['locator']
    assert w_loc['rung'] == 'printed_page'
    assert w_loc['origin'] == 'page_witness'
    assert w_loc['value'] == '214'

    # Stale/modified source file is hidden cleanly with warning while intact source stays visible
    gospel_epub = tmp_path / 'books' / 'GospelNotes' / 'gospel-notes.epub'
    gospel_epub.write_bytes(gospel_epub.read_bytes() + b'modified')
    stale_res = lib.scripture_passage('Gen 1:28; Rom 8:29')
    assert [b['work_id'] for b in stale_res['books']] == [by_title['Synthetic Prophets Guide']]
    assert any('changed or disappeared' in w for w in stale_res['warnings'])

    # Pre-hydration limit truncation: hydration only runs on winning limited rows
    multi_root = tmp_path / 'books_multi'
    (multi_root / '.catalog').mkdir(parents=True, exist_ok=True)
    multi_docx = _synthetic_docx(
        multi_root / 'MultiRef' / 'multi-refs.docx',
        [
            ('Heading1', 'Psalms Notes'),
            'First note on Ps 23:1.',
            'Second note on Ps 23:2.',
            'Third note on Ps 23:3.',
            'Fourth note on Ps 23:4.',
        ],
    )
    (multi_root / '.catalog' / 'library.json').write_text(
        json.dumps({
            'books': [{
                'title': 'Synthetic Multi Ref',
                'author': 'Reader B',
                'folder': str(multi_docx.parent),
                'files': [{'path': str(multi_docx), 'name': multi_docx.name, 'format': 'docx'}],
            }]
        }),
        encoding='utf-8',
    )
    lib2 = Library(multi_root)
    lib2.sync(semantic=False)
    hydrated_calls = 0
    orig_resolver = exact_index._resolve_live_match_locator

    def _spy_resolver(*args, **kwargs):
        nonlocal hydrated_calls
        hydrated_calls += 1
        return orig_resolver(*args, **kwargs)

    monkeypatch.setattr(exact_index, '_resolve_live_match_locator', _spy_resolver)
    lim_res = lib2.scripture_passage('Ps 23', limit=2)
    assert lim_res['total_matches'] == 2
    assert lim_res['truncated'] is True
    assert [m['normalized_ref'] for m in lim_res['books'][0]['matches']] == ['Ps 23:1', 'Ps 23:2']
    assert hydrated_calls == 2


def test_scripture_cli_agent_policy_bounds_and_text_status(tmp_path, capsys, monkeypatch):
    from book_library import scripture_cli
    from book_library.agent_checkpoint import PolicyRefusalError

    books_dir = tmp_path / 'books_agent'
    (books_dir / '.catalog').mkdir(parents=True, exist_ok=True)
    agent_epub = _synthetic_epub(
        books_dir / 'AgentNotes' / 'agent-notes.epub',
        {
            'chapter1.xhtml': (
                '<h1 id="ch1">Very Long Section Heading Designed To Exceed One Hundred Characters When Combined With Reference Metadata In Bounded Agent Output</h1>'
                '<p id="p1">First block discusses Rom 8:28 with plenty of synthetic commentary prose around the reference.</p>'
                '<p id="p2">Second distinct block discusses Rom 8:29 with additional synthetic commentary prose that should be exhausted.</p>'
            ),
        },
        ['chapter1.xhtml'],
    )
    (books_dir / '.catalog' / 'library.json').write_text(
        json.dumps({
            'books': [{
                'title': 'Synthetic Excerpt Bounds',
                'author': 'Agent Test Author',
                'folder': str(agent_epub.parent),
                'files': [{'path': str(agent_epub), 'name': agent_epub.name, 'format': 'epub'}],
            }]
        }),
        encoding='utf-8',
    )
    lib = Library(books_dir)
    lib.sync(semantic=False)
    work_id = lib.books()[0]['id']
    lib.set_ai_permission(
        work_id,
        'local_only',
        reason='Synthetic license restricts excerpt length.',
    )
    lib.configure_agent_policy(local_only_max_excerpt_chars=100, local_only_max_blocks=1)

    proj_allowed = lib.create_project(title='Allowed Research')
    proj_no_search = lib.create_project(
        title='No Search',
        ai_policy_restrictions={'forbid_search': True},
    )
    proj_no_ai = lib.create_project(
        title='No AI',
        ai_policy_restrictions={'forbid_all_ai': True},
    )

    p = cli.parser()
    monkeypatch.setenv('LIBRARY_AGENT_NAME', 'agent-tester')

    # forbid_search refusal
    monkeypatch.setenv('LIBRARY_PROJECT', proj_no_search['id'])
    with pytest.raises(PolicyRefusalError) as exc_search:
        cli.run(p.parse_args(['--root', str(lib.root), 'scripture', 'passage', 'Rom 8', '--json']))
    assert exc_search.value.refusal['rule'] == 'forbid_search'

    # forbid_all_ai refusal + CLI non-zero exit
    monkeypatch.setenv('LIBRARY_PROJECT', proj_no_ai['id'])
    with pytest.raises(PolicyRefusalError) as exc_ai:
        cli.run(p.parse_args(['--root', str(lib.root), 'scripture', 'passage', 'Rom 8', '--json']))
    assert exc_ai.value.refusal['rule'] == 'forbid_all_ai'
    monkeypatch.setattr(
        'sys.argv',
        ['library', '--root', str(lib.root), 'scripture', 'passage', 'Rom 8', '--json'],
    )
    assert cli.main() != 0
    capsys.readouterr()

    # local_only excerpt bounds across raw_text, section_title, locator.evidence, and max_excerpt_blocks=1
    monkeypatch.setenv('LIBRARY_PROJECT', proj_allowed['id'])
    bounded = cli.run(p.parse_args(['--root', str(lib.root), 'scripture', 'passage', 'Rom 8', '--json']))
    assert bounded['bounded'] is True
    assert bounded['bound_reason']
    matches = bounded['books'][0]['matches']
    assert len(matches) == 2
    first, second = matches
    assert first['bounded'] is True
    assert first['excerpt_exhausted'] is False
    first_loc = first['locator']
    assert first_loc['rung'] == 'chapter_or_section'
    assert (
        len(first['raw_text'])
        + len(first['section_title'])
        + len(first_loc.get('evidence') or '')
        + len(first_loc.get('display') or '')
        + len(first_loc.get('value') or '')
        <= 100
    )
    assert second['bounded'] is True
    assert second['excerpt_exhausted'] is True
    assert second['raw_text'] == ''
    assert second['section_title'] == ''
    assert second['locator']['rung'] == 'chapter_or_section'
    assert (second['locator'].get('evidence') or '') == ''
    assert (second['locator'].get('display') or '') == ''
    assert (second['locator'].get('value') or '') == ''
    assert second['normalized_ref'] == 'Rom 8:29'

    # Heading/source-derived locator.display and locator.value also obey shared char budget even when section_title is empty
    from book_library.agent_checkpoint import AgentCheckpoint
    from book_library.work_record import Actor

    cp = AgentCheckpoint(lib, actor=Actor.agent('agent-tester'), project=proj_allowed)
    direct_bounded = cp.apply_scripture_passage_bounds({
        'books': [{
            'work_id': work_id,
            'matches': [{
                'id': 'm1',
                'block_id': 'b1',
                'raw_text': 'Rom 8:28',
                'section_title': '',
                'normalized_ref': 'Rom 8:28',
                'locator': {
                    'rung': 'chapter_or_section',
                    'display': 'Long Section Heading ' * 10,
                    'value': 'Long Section Heading ' * 10,
                    'evidence': '',
                },
            }],
        }],
    })
    d_match = direct_bounded['books'][0]['matches'][0]
    d_loc = d_match['locator']
    assert (
        len(d_match['raw_text']) + len(d_loc.get('display') or '') + len(d_loc.get('value') or '')
        <= 100
    )
    assert d_loc['display'] != ''
    assert (d_loc.get('value') or '') == ''

    # Plain-text locator verification status rendering
    rendered = scripture_cli.format_passage_text({
        'query': {'normalized_ref': 'John 3:16'},
        'versification': 'english',
        'versification_note': 'English versification.',
        'total_matches': 3,
        'total_books': 1,
        'books': [
            {
                'work_id': 'w1',
                'title': 'Synthetic Status Volume',
                'author': 'Tester',
                'match_count': 3,
                'matches': [
                    {
                        'normalized_ref': 'John 3:16',
                        'source_kind': 'paragraph',
                        'resolution_kind': 'explicit',
                        'raw_text': 'John 3:16',
                        'locator': {
                            'rung': 'printed_page',
                            'display': '42',
                            'verified': True,
                            'status': 'verified',
                            'origin_label': 'Source page markers',
                        },
                    },
                    {
                        'normalized_ref': 'John 3:16',
                        'source_kind': 'paragraph',
                        'resolution_kind': 'explicit',
                        'raw_text': 'John 3:16',
                        'locator': {
                            'rung': 'printed_page',
                            'display': '43',
                            'verified': False,
                            'status': 'pending_verification',
                            'origin_label': 'PDF page labels (pending verification)',
                        },
                    },
                    {
                        'normalized_ref': 'John 3:16',
                        'source_kind': 'heading',
                        'resolution_kind': 'explicit',
                        'raw_text': 'John 3:16',
                        'locator': {
                            'rung': 'section',
                            'display': 'Part I',
                            'verified': False,
                            'status': 'unverified',
                        },
                    },
                ],
            }
        ],
        'warnings': [],
    })
    assert 'locator (printed_page, verified; Source page markers): 42' in rendered
    assert 'locator (printed_page, pending verification; PDF page labels (pending verification)): 43' in rendered
    assert 'locator (section, unverified): Part I' in rendered
