"""Explicit Scripture reference parser and English-versification normalizer.

Pure-stdlib parser covering the 66 Protestant canonical books and standard
Episcopal/NRSV Apocrypha/Deuterocanonical books across full names, SBL,
Chicago, and traditional abbreviations.

Uses English Bible chapter and verse numbering exclusively; Hebrew and
Septuagint versification mapping and contextual/unmarked reference resolution
remain deferred.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import re
from typing import Any

VERSIFICATION = 'english'
VERSIFICATION_NOTE = (
    'Uses English Bible chapter and verse numbering; '
    'Hebrew and Septuagint versification mapping is deferred.'
)
SCRIPTURE_INDEX_VERSION = '1'

MAX_SCRIPTURE_QUERY_CHARS = 500
_MAX_GLOBAL_VERSE = 176
_ROMAN_HUNDREDS = ('', 'C', 'CC', 'CCC', 'CD', 'D', 'DC', 'DCC', 'DCCC', 'CM')
_ROMAN_TENS = ('', 'X', 'XX', 'XXX', 'XL', 'L', 'LX', 'LXX', 'LXXX', 'XC')
_ROMAN_ONES = ('', 'I', 'II', 'III', 'IV', 'V', 'VI', 'VII', 'VIII', 'IX')

_ROMAN_TABLE: dict[str, int] = {}
for _n in range(1, 151):
    _r = (
        _ROMAN_HUNDREDS[_n // 100]
        + _ROMAN_TENS[(_n % 100) // 10]
        + _ROMAN_ONES[_n % 10]
    )
    _ROMAN_TABLE[_r] = _n


def parse_roman_numeral(token: str) -> int | None:
    """Parse a canonical Roman numeral in 1..150, returning None otherwise."""
    if not isinstance(token, str) or not token:
        return None
    return _ROMAN_TABLE.get(token.upper())


@dataclass(frozen=True)
class BookSpec:
    """English-versification specification for one biblical or deuterocanonical book."""

    code: str
    name: str
    sbl_abbr: str
    canonical_order: int
    testament: str
    max_chapter: int
    max_verse: int
    is_single_chapter: bool = False
    min_chapter: int = 1


# Order: 39 OT + 27 NT + 18 Episcopal/NRSV Apocrypha/Deuterocanonical = 84 books.
# Per-book max_verse values reflect the longest chapter in standard English
# translations (KJV/RSV/NRSV/ESV) so no valid verse is ever dropped while still
# rejecting out-of-range numbers such as page numbers or years.
ENGLISH_BOOKS: tuple[BookSpec, ...] = (
    # Old Testament (1..39)
    BookSpec('Gen', 'Genesis', 'Gen', 1, 'OT', 50, 67),
    BookSpec('Exod', 'Exodus', 'Exod', 2, 'OT', 40, 51),
    BookSpec('Lev', 'Leviticus', 'Lev', 3, 'OT', 27, 59),
    BookSpec('Num', 'Numbers', 'Num', 4, 'OT', 36, 89),
    BookSpec('Deut', 'Deuteronomy', 'Deut', 5, 'OT', 34, 68),
    BookSpec('Josh', 'Joshua', 'Josh', 6, 'OT', 24, 63),
    BookSpec('Judg', 'Judges', 'Judg', 7, 'OT', 21, 57),
    BookSpec('Ruth', 'Ruth', 'Ruth', 8, 'OT', 4, 23),
    BookSpec('1Sam', '1 Samuel', '1 Sam', 9, 'OT', 31, 58),
    BookSpec('2Sam', '2 Samuel', '2 Sam', 10, 'OT', 24, 51),
    BookSpec('1Kgs', '1 Kings', '1 Kgs', 11, 'OT', 22, 66),
    BookSpec('2Kgs', '2 Kings', '2 Kgs', 12, 'OT', 25, 44),
    BookSpec('1Chr', '1 Chronicles', '1 Chr', 13, 'OT', 29, 81),
    BookSpec('2Chr', '2 Chronicles', '2 Chr', 14, 'OT', 36, 42),
    BookSpec('Ezra', 'Ezra', 'Ezra', 15, 'OT', 10, 70),
    BookSpec('Neh', 'Nehemiah', 'Neh', 16, 'OT', 13, 73),
    BookSpec('Esth', 'Esther', 'Esth', 17, 'OT', 10, 32),
    BookSpec('Job', 'Job', 'Job', 18, 'OT', 42, 42),
    BookSpec('Ps', 'Psalms', 'Ps', 19, 'OT', 150, 176),
    BookSpec('Prov', 'Proverbs', 'Prov', 20, 'OT', 31, 36),
    BookSpec('Eccl', 'Ecclesiastes', 'Eccl', 21, 'OT', 12, 29),
    BookSpec('Song', 'Song of Solomon', 'Song', 22, 'OT', 8, 17),
    BookSpec('Isa', 'Isaiah', 'Isa', 23, 'OT', 66, 38),
    BookSpec('Jer', 'Jeremiah', 'Jer', 24, 'OT', 52, 64),
    BookSpec('Lam', 'Lamentations', 'Lam', 25, 'OT', 5, 66),
    BookSpec('Ezek', 'Ezekiel', 'Ezek', 26, 'OT', 48, 63),
    BookSpec('Dan', 'Daniel', 'Dan', 27, 'OT', 12, 49),
    BookSpec('Hos', 'Hosea', 'Hos', 28, 'OT', 14, 23),
    BookSpec('Joel', 'Joel', 'Joel', 29, 'OT', 3, 32),
    BookSpec('Amos', 'Amos', 'Amos', 30, 'OT', 9, 27),
    BookSpec('Obad', 'Obadiah', 'Obad', 31, 'OT', 1, 21, is_single_chapter=True),
    BookSpec('Jonah', 'Jonah', 'Jonah', 32, 'OT', 4, 17),
    BookSpec('Mic', 'Micah', 'Mic', 33, 'OT', 7, 20),
    BookSpec('Nah', 'Nahum', 'Nah', 34, 'OT', 3, 19),
    BookSpec('Hab', 'Habakkuk', 'Hab', 35, 'OT', 3, 20),
    BookSpec('Zeph', 'Zephaniah', 'Zeph', 36, 'OT', 3, 20),
    BookSpec('Hag', 'Haggai', 'Hag', 37, 'OT', 2, 23),
    BookSpec('Zech', 'Zechariah', 'Zech', 38, 'OT', 14, 23),
    BookSpec('Mal', 'Malachi', 'Mal', 39, 'OT', 4, 18),
    # New Testament (40..66)
    BookSpec('Matt', 'Matthew', 'Matt', 40, 'NT', 28, 75),
    BookSpec('Mark', 'Mark', 'Mark', 41, 'NT', 16, 72),
    BookSpec('Luke', 'Luke', 'Luke', 42, 'NT', 24, 80),
    BookSpec('John', 'John', 'John', 43, 'NT', 21, 71),
    BookSpec('Acts', 'Acts', 'Acts', 44, 'NT', 28, 60),
    BookSpec('Rom', 'Romans', 'Rom', 45, 'NT', 16, 39),
    BookSpec('1Cor', '1 Corinthians', '1 Cor', 46, 'NT', 16, 58),
    BookSpec('2Cor', '2 Corinthians', '2 Cor', 47, 'NT', 13, 33),
    BookSpec('Gal', 'Galatians', 'Gal', 48, 'NT', 6, 31),
    BookSpec('Eph', 'Ephesians', 'Eph', 49, 'NT', 6, 33),
    BookSpec('Phil', 'Philippians', 'Phil', 50, 'NT', 4, 30),
    BookSpec('Col', 'Colossians', 'Col', 51, 'NT', 4, 29),
    BookSpec('1Thess', '1 Thessalonians', '1 Thess', 52, 'NT', 5, 28),
    BookSpec('2Thess', '2 Thessalonians', '2 Thess', 53, 'NT', 3, 18),
    BookSpec('1Tim', '1 Timothy', '1 Tim', 54, 'NT', 6, 21),
    BookSpec('2Tim', '2 Timothy', '2 Tim', 55, 'NT', 4, 26),
    BookSpec('Titus', 'Titus', 'Titus', 56, 'NT', 3, 16),
    BookSpec('Phlm', 'Philemon', 'Phlm', 57, 'NT', 1, 25, is_single_chapter=True),
    BookSpec('Heb', 'Hebrews', 'Heb', 58, 'NT', 13, 40),
    BookSpec('Jas', 'James', 'Jas', 59, 'NT', 5, 27),
    BookSpec('1Pet', '1 Peter', '1 Pet', 60, 'NT', 5, 25),
    BookSpec('2Pet', '2 Peter', '2 Pet', 61, 'NT', 3, 22),
    BookSpec('1John', '1 John', '1 John', 62, 'NT', 5, 29),
    BookSpec('2John', '2 John', '2 John', 63, 'NT', 1, 13, is_single_chapter=True),
    BookSpec('3John', '3 John', '3 John', 64, 'NT', 1, 15, is_single_chapter=True),
    BookSpec('Jude', 'Jude', 'Jude', 65, 'NT', 1, 25, is_single_chapter=True),
    BookSpec('Rev', 'Revelation', 'Rev', 66, 'NT', 22, 29),
    # Episcopal / NRSV Apocrypha & Deuterocanonical (67..84)
    BookSpec('Tob', 'Tobit', 'Tob', 67, 'Apocrypha', 14, 25),
    BookSpec('Jdt', 'Judith', 'Jdt', 68, 'Apocrypha', 16, 35),
    BookSpec('AddEsth', 'Additions to Esther', 'Add Esth', 69, 'Apocrypha', 16, 25, min_chapter=1),
    BookSpec('Wis', 'Wisdom of Solomon', 'Wis', 70, 'Apocrypha', 19, 32),
    BookSpec('Sir', 'Sirach', 'Sir', 71, 'Apocrypha', 51, 41),
    BookSpec('Bar', 'Baruch', 'Bar', 72, 'Apocrypha', 5, 38),
    BookSpec('EpJer', 'Letter of Jeremiah', 'Ep Jer', 73, 'Apocrypha', 1, 73, is_single_chapter=True),
    BookSpec(
        'PrAzar',
        'Prayer of Azariah and the Song of the Three Jews',
        'Pr Azar',
        74,
        'Apocrypha',
        1,
        68,
        is_single_chapter=True,
    ),
    BookSpec('Sus', 'Susanna', 'Sus', 75, 'Apocrypha', 1, 64, is_single_chapter=True),
    BookSpec('Bel', 'Bel and the Dragon', 'Bel', 76, 'Apocrypha', 1, 42, is_single_chapter=True),
    BookSpec('1Macc', '1 Maccabees', '1 Macc', 77, 'Apocrypha', 16, 74),
    BookSpec('2Macc', '2 Maccabees', '2 Macc', 78, 'Apocrypha', 15, 46),
    BookSpec('1Esd', '1 Esdras', '1 Esd', 79, 'Apocrypha', 9, 96),
    BookSpec('PrMan', 'Prayer of Manasseh', 'Pr Man', 80, 'Apocrypha', 1, 15, is_single_chapter=True),
    BookSpec('2Esd', '2 Esdras', '2 Esd', 81, 'Apocrypha', 16, 140),
    BookSpec('3Macc', '3 Maccabees', '3 Macc', 82, 'Apocrypha', 7, 51),
    BookSpec('4Macc', '4 Maccabees', '4 Macc', 83, 'Apocrypha', 18, 40),
    BookSpec('Ps151', 'Psalm 151', 'Ps 151', 84, 'Apocrypha', 1, 7, is_single_chapter=True),
)

BOOKS_BY_CODE: dict[str, BookSpec] = {spec.code: spec for spec in ENGLISH_BOOKS}
SINGLE_CHAPTER_BOOKS: frozenset[str] = frozenset(
    spec.code for spec in ENGLISH_BOOKS if spec.is_single_chapter
)


def english_versification_table() -> dict[str, dict[str, Any]]:
    """Return a JSON-serializable summary of the English versification table."""
    return {
        'versification': VERSIFICATION,
        'versification_note': VERSIFICATION_NOTE,
        'single_chapter_books': sorted(SINGLE_CHAPTER_BOOKS, key=lambda c: BOOKS_BY_CODE[c].canonical_order),
        'books': {
            spec.code: {
                'code': spec.code,
                'name': spec.name,
                'sbl_abbr': spec.sbl_abbr,
                'canonical_order': spec.canonical_order,
                'testament': spec.testament,
                'min_chapter': spec.min_chapter,
                'max_chapter': spec.max_chapter,
                'max_verse': spec.max_verse,
                'is_single_chapter': spec.is_single_chapter,
            }
            for spec in ENGLISH_BOOKS
        },
    }


def get_book_spec(book_code: str) -> BookSpec | None:
    """Return the BookSpec for a canonical book code, if known."""
    return BOOKS_BY_CODE.get(book_code)


# Ambiguity tiers control whether bare chapter references without `:verse`
# require biblical/citation context:
# - 'clear': distinctive biblical name or abbreviation (e.g., Rom, Isa, 1 Cor, Gen)
# - 'context_for_chapter': common word or personal name (e.g., Job, Mark, John, Acts, Sir, Wis, Bar)
# - 'period_and_verse': ultra-short English-word abbreviations (e.g., Is., Am., Ex., Est.)
_TIER_CLEAR = 'clear'
_TIER_CONTEXT = 'context_for_chapter'
_TIER_PERIOD_VERSE = 'period_and_verse'

# (book_code, alias, tier, requires_period_in_prose)
_RAW_ALIASES: list[tuple[str, str, str, bool]] = []


def _add_aliases(
    code: str,
    clear: Sequence[str] = (),
    *,
    context: Sequence[str] = (),
    period_verse: Sequence[str] = (),
) -> None:
    for alias in clear:
        _RAW_ALIASES.append((code, alias, _TIER_CLEAR, False))
    for alias in context:
        _RAW_ALIASES.append((code, alias, _TIER_CONTEXT, False))
    for alias in period_verse:
        _RAW_ALIASES.append((code, alias, _TIER_PERIOD_VERSE, True))


def _numbered_variants(
    num: int,
    roman: str,
    ordinal_word: str,
    stems: Sequence[str],
) -> list[str]:
    prefixes = (f'{num} ', f'{num}', f'{roman} ', f'{ordinal_word} ')
    out: list[str] = []
    for prefix in prefixes:
        for stem in stems:
            # Avoid compact forms like "1stCor" or "ICor" which look odd/noisy;
            # keep compact "1Cor" / "1Sam" for digits only.
            if prefix == f'{num}':
                out.append(f'{num}{stem}')
            else:
                out.append(f'{prefix}{stem}')
    return out


# Populate aliases covering full names, SBL, Chicago, and older/traditional forms.
_add_aliases('Gen', clear=('Genesis', 'Gen', 'Gn'))
_add_aliases('Exod', clear=('Exodus', 'Exod'), period_verse=('Ex',))
_add_aliases('Lev', clear=('Leviticus', 'Lev', 'Lv'))
_add_aliases('Num', context=('Numbers', 'Num', 'Nm'))
_add_aliases('Deut', clear=('Deuteronomy', 'Deut', 'Dt'))
_add_aliases('Josh', clear=('Joshua', 'Josh'))
_add_aliases('Judg', clear=('Judg',), context=('Judges', 'Jdg'))
_add_aliases('Ruth', context=('Ruth',))
_add_aliases('1Sam', clear=_numbered_variants(1, 'I', '1st', ('Samuel', 'Sam', 'Sa', 'Sm')))
_add_aliases('2Sam', clear=_numbered_variants(2, 'II', '2nd', ('Samuel', 'Sam', 'Sa', 'Sm')))
_add_aliases('1Kgs', clear=_numbered_variants(1, 'I', '1st', ('Kings', 'Kgs', 'Ki')))
_add_aliases('2Kgs', clear=_numbered_variants(2, 'II', '2nd', ('Kings', 'Kgs', 'Ki')))
_add_aliases('1Chr', clear=_numbered_variants(1, 'I', '1st', ('Chronicles', 'Chron', 'Chr', 'Ch')))
_add_aliases('2Chr', clear=_numbered_variants(2, 'II', '2nd', ('Chronicles', 'Chron', 'Chr', 'Ch')))
_add_aliases('Ezra', context=('Ezra', 'Ezr'))
_add_aliases('Neh', clear=('Nehemiah', 'Neh'))
_add_aliases('Esth', clear=('Esther', 'Esth'), period_verse=('Est',))
_add_aliases('Job', context=('Job',))
_add_aliases('Ps', clear=('Psalms', 'Psalm', 'Pss', 'Psa', 'Ps'))
_add_aliases('Prov', clear=('Proverbs', 'Prov', 'Prv'))
_add_aliases('Eccl', clear=('Ecclesiastes', 'Eccles', 'Eccl', 'Ecc', 'Qoheleth', 'Qoh'))
_add_aliases(
    'Song',
    clear=('Song of Songs', 'Song of Solomon', 'Song of Sol', 'Canticles', 'Cant'),
    context=('Song',),
)
_add_aliases('Isa', clear=('Isaiah', 'Isa'), period_verse=('Is',))
_add_aliases('Jer', clear=('Jeremiah', 'Jer'))
_add_aliases('Lam', clear=('Lamentations', 'Lam'))
_add_aliases('Ezek', clear=('Ezekiel', 'Ezek', 'Eze'))
_add_aliases('Dan', clear=('Daniel', 'Dan'))
_add_aliases('Hos', clear=('Hosea', 'Hos'))
_add_aliases('Joel', context=('Joel',))
_add_aliases('Amos', context=('Amos',), period_verse=('Am',))
_add_aliases('Obad', clear=('Obadiah', 'Obad', 'Ob'))
_add_aliases('Jonah', context=('Jonah', 'Jon'))
_add_aliases('Mic', clear=('Micah', 'Mic'))
_add_aliases('Nah', clear=('Nahum', 'Nah'))
_add_aliases('Hab', clear=('Habakkuk', 'Hab'))
_add_aliases('Zeph', clear=('Zephaniah', 'Zeph'))
_add_aliases('Hag', clear=('Haggai', 'Hag'))
_add_aliases('Zech', clear=('Zechariah', 'Zech'))
_add_aliases('Mal', clear=('Malachi', 'Mal'))

_add_aliases('Matt', clear=('Matthew', 'Matt'), period_verse=('Mt',))
_add_aliases('Mark', context=('Mark', 'Mk', 'Mrk'))
_add_aliases('Luke', context=('Luke', 'Lk', 'Luk'))
_add_aliases('John', context=('John', 'Jn', 'Jno'))
_add_aliases('Acts', clear=('Acts of the Apostles',), context=('Acts',))
_add_aliases('Rom', clear=('Romans', 'Rom'))
_add_aliases('1Cor', clear=_numbered_variants(1, 'I', '1st', ('Corinthians', 'Cor', 'Co')))
_add_aliases('2Cor', clear=_numbered_variants(2, 'II', '2nd', ('Corinthians', 'Cor', 'Co')))
_add_aliases('Gal', clear=('Galatians', 'Gal'))
_add_aliases('Eph', clear=('Ephesians', 'Eph'))
_add_aliases('Phil', clear=('Philippians', 'Phil', 'Php'))
_add_aliases('Col', clear=('Colossians', 'Col'))
_add_aliases('1Thess', clear=_numbered_variants(1, 'I', '1st', ('Thessalonians', 'Thess', 'Thes', 'Th')))
_add_aliases('2Thess', clear=_numbered_variants(2, 'II', '2nd', ('Thessalonians', 'Thess', 'Thes', 'Th')))
_add_aliases('1Tim', clear=_numbered_variants(1, 'I', '1st', ('Timothy', 'Tim', 'Ti')))
_add_aliases('2Tim', clear=_numbered_variants(2, 'II', '2nd', ('Timothy', 'Tim', 'Ti')))
_add_aliases('Titus', context=('Titus', 'Tit'))
_add_aliases('Phlm', clear=('Philemon', 'Philem', 'Phlm', 'Phm'))
_add_aliases('Heb', clear=('Hebrews', 'Heb'))
_add_aliases('Jas', clear=('Jas',), context=('James',))
_add_aliases('1Pet', clear=_numbered_variants(1, 'I', '1st', ('Peter', 'Pet', 'Pt', 'Pe')))
_add_aliases('2Pet', clear=_numbered_variants(2, 'II', '2nd', ('Peter', 'Pet', 'Pt', 'Pe')))
_add_aliases('1John', clear=_numbered_variants(1, 'I', '1st', ('John', 'Jn', 'Jno')))
_add_aliases('2John', clear=_numbered_variants(2, 'II', '2nd', ('John', 'Jn', 'Jno')))
_add_aliases('3John', clear=_numbered_variants(3, 'III', '3rd', ('John', 'Jn', 'Jno')))
_add_aliases('Jude', context=('Jude',))
_add_aliases('Rev', clear=('Revelation', 'Rev', 'Apocalypse', 'Apoc'))

# Apocrypha / Deuterocanonical books
_add_aliases('Tob', clear=('Tobit', 'Tob'))
_add_aliases('Jdt', clear=('Judith', 'Jdt', 'Jdth'))
_add_aliases(
    'AddEsth',
    clear=(
        'Additions to Esther',
        'Add Esth',
        'Add. Esth',
        'AddEsth',
        'Rest of Esther',
        'Greek Esther',
    ),
)
_add_aliases('Wis', clear=('Wisdom of Solomon', 'Wisd', 'Wisd. of Sol'), context=('Wisdom', 'Wis'))
_add_aliases('Sir', clear=('Sirach', 'Ecclesiasticus', 'Ecclus', 'Ben Sira'), context=('Sir',))
_add_aliases('Bar', clear=('Baruch',), context=('Bar',))
_add_aliases(
    'EpJer',
    clear=(
        'Letter of Jeremiah',
        'Let Jer',
        'Let. Jer',
        'Ltr Jer',
        'Epistle of Jeremiah',
        'Epistle of Jeremy',
        'Ep Jer',
        'Ep. Jer',
        'EpJer',
    ),
)
_add_aliases(
    'PrAzar',
    clear=(
        'Prayer of Azariah and the Song of the Three Jews',
        'Prayer of Azariah',
        'Pr Azar',
        'Pr. Azar',
        'PrAzar',
        'Song of the Three Jews',
        'Song of Three Jews',
        'Song of the Three Young Men',
        'Song of the Three Children',
        'Song of Three Children',
        'Sg Three',
        'Sg. Three',
        'SgThree',
    ),
)
_add_aliases('Sus', clear=('Susanna',), context=('Sus',))
_add_aliases('Bel', clear=('Bel and the Dragon',), context=('Bel',))
_add_aliases('1Macc', clear=_numbered_variants(1, 'I', '1st', ('Maccabees', 'Macc', 'Mac')))
_add_aliases('2Macc', clear=_numbered_variants(2, 'II', '2nd', ('Maccabees', 'Macc', 'Mac')))
_add_aliases('3Macc', clear=_numbered_variants(3, 'III', '3rd', ('Maccabees', 'Macc', 'Mac')))
_add_aliases('4Macc', clear=_numbered_variants(4, 'IV', '4th', ('Maccabees', 'Macc', 'Mac')))
_add_aliases('1Esd', clear=_numbered_variants(1, 'I', '1st', ('Esdras', 'Esd')))
_add_aliases('2Esd', clear=_numbered_variants(2, 'II', '2nd', ('Esdras', 'Esd')))
_add_aliases('PrMan', clear=('Prayer of Manasseh', 'Pr Man', 'Pr. Man', 'PrMan', 'Pr. of Man'))
_add_aliases('Ps151', clear=('AddPs', 'Ps151'))


def _compile_alias_pattern(alias: str) -> str:
    """Compile an alias into a case-aware regex fragment.

    - Numbered Roman prefixes (I, II, III, IV) stay case-sensitive uppercase so
      ordinary lowercase words never act as Roman volume prefixes.
    - Book words require an uppercase first letter (allowing ALL CAPS or Title
      Case, never lowercase words like 'is', 'am', 'job', 'mark', 'acts').
    """
    tokens = alias.split(' ')
    parts: list[str] = []
    for idx, tok in enumerate(tokens):
        if idx > 0:
            parts.append(r'\s+')
        if tok in {'I', 'II', 'III', 'IV'}:
            parts.append(re.escape(tok))
            continue
        if tok in {'1', '2', '3', '4', '1st', '2nd', '3rd', '4th', '151'}:
            parts.append(re.escape(tok))
            continue
        # Handle compact digit+stem like '1Cor' or '2Esd'
        m = re.fullmatch(r'(\d+)([A-Za-z]+)', tok)
        if m:
            digits, stem = m.groups()
            first = stem[0]
            rest = stem[1:]
            frag = (
                f'(?:{re.escape(first.upper())}{re.escape(rest)}'
                f'|{re.escape(stem.upper())})'
            )
            parts.append(re.escape(digits) + frag)
            continue
        # Handle lowercase connectors in multi-word titles ('of', 'the', 'and', 'to')
        if tok in {'of', 'the', 'and', 'to'}:
            parts.append(f'(?:{re.escape(tok)}|{re.escape(tok.upper())})')
            continue
        # Handle embedded period inside e.g. 'Pr. Azar'
        subparts = tok.split('.')
        compiled_subs: list[str] = []
        for s_idx, sub in enumerate(subparts):
            if not sub:
                continue
            first = sub[0]
            rest = sub[1:]
            if rest:
                sub_frag = (
                    f'(?:{re.escape(first.upper())}{re.escape(rest)}'
                    f'|{re.escape(sub.upper())})'
                )
            else:
                sub_frag = re.escape(first.upper())
            compiled_subs.append(sub_frag)
            if s_idx < len(subparts) - 1:
                compiled_subs.append(r'\.')
        parts.append(''.join(compiled_subs))
    return ''.join(parts)


# Deduplicate aliases keeping longest/most specific first.
_ALIAS_META: dict[str, tuple[str, str, bool]] = {}
for _code, _alias, _tier, _req_dot in _RAW_ALIASES:
    _norm_alias = ' '.join(_alias.split()).casefold()
    # Keep first registration for exact normalized string (longest/most specific).
    _ALIAS_META.setdefault(_alias, (_code, _tier, _req_dot))

_SORTED_ALIASES = sorted(_ALIAS_META.keys(), key=lambda s: (-len(s), s))
_ALIAS_PATTERN = '|'.join(_compile_alias_pattern(a) for a in _SORTED_ALIASES)

# Map uppercase normalized key (with periods stripped) to (code, tier, requires_period_in_prose).
_ALIAS_LOOKUP: dict[str, tuple[str, str, bool]] = {}
for _alias_text, _meta in _ALIAS_META.items():
    _k = re.sub(r'\s+', ' ', _alias_text).replace('.', '').strip().upper()
    _ALIAS_LOOKUP.setdefault(_k, _meta)

_BOOK_RE = re.compile(
    rf'(?<![A-Za-z0-9_])(?P<book>{_ALIAS_PATTERN})(?P<dot>\.?)(?![A-Za-z0-9_])'
)

# Pre-context / post-context guards against prose, times, dates, titles, ratios.
_PRE_REGNAL_RE = re.compile(
    r'(?:Pope|King|Queen|Prince|Princess|Saint|St\.?|Emperor|Tsar|Duke|Brother|Sister|Father|Fr\.?|Pastor|Dr\.?|Mr\.?|Mrs\.?|Ms\.?|Prof\.?)\s+$',
    re.I,
)
_PRE_CITATION_CUE_RE = re.compile(
    r'(?:'
    r'[\(\[]\s*(?:(?:see|cf\.?|compare|e\.g\.?,?|i\.e\.?,?|read|in|from|and)\s+)*'
    r'|\b(?:see|cf\.?|compare|read|reads|reading|in|from|book\s+of|gospel\s+of|epistle\s+of|letter\s+of|chapters?|chs?\.?)\s+'
    r'|[;]\s*'
    r')$',
    re.I,
)
_POST_DISQUALIFY_RE = re.compile(
    r'^(?:'
    r'(?:st|nd|rd|th)\b'
    r'|\s*(?:a\.?\s*m\.?|p\.?\s*m\.?)(?![A-Za-z0-9])'
    r'|\s*(?:ratio|odds|percent|pct|deg|mg|kg|km|cm|mm|ml|mph|fps|hz|khz|mhz|ghz|kb|mb|gb|tb|px|pt|em|rem|years?|yrs?|months?|weeks?|days?|hours?|hrs?|minutes?|mins?|seconds?|secs?|dollars?|cents?|items?|people|times|million|billion|thousand|hundred|pages?|vols?\.?|nos?\.?|ed\.?|edition|series|version|grade|score)\b'
    r'|\s*[%°/]'
    r'|\s*:\s*\d'
    r')',
    re.I,
)
_CONTINUATION_PROSE_FOLLOW_RE = re.compile(r'^\s+[a-z]{2,}(?![A-Za-z0-9]*:)')
_CHAPTER_PREFIX_RE = re.compile(r'^(?:chapters?|chap\.?|chs?\.?)\s*', re.I)
_VERSE_PREFIX_RE = re.compile(r'^(?:vv?\.?)\s*', re.I)
_NUM_OR_ROMAN_RE = re.compile(r'^(?:(\d{1,3})(?!\d)|([IVXLCDMivxlcdm]{1,10})(?![A-Za-z0-9]))')
_VERSE_PART_RE = re.compile(r'^([a-d])(?![A-Za-z0-9])', re.I)
_OPEN_ENDED_RE = re.compile(r'^\s*(ff?\.?)(?![A-Za-z0-9])', re.I)
_RANGE_DASH_RE = re.compile(r'^\s*[-–—−]\s*')


@dataclass(frozen=True)
class ScriptureReference:
    """Normalized explicit Scripture reference span using English versification."""

    raw_text: str
    normalized_ref: str
    book_code: str
    book_name: str
    start_chapter: int
    start_verse: int | None
    end_chapter: int
    end_verse: int | None
    start_key: int
    end_key: int
    open_ended: bool = False
    open_ended_marker: str = ''
    start_verse_part: str = ''
    end_verse_part: str = ''
    resolution_kind: str = 'explicit'
    versification: str = VERSIFICATION
    char_start: int = 0
    char_end: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            'raw_text': self.raw_text,
            'normalized_ref': self.normalized_ref,
            'book_code': self.book_code,
            'book_name': self.book_name,
            'start_chapter': self.start_chapter,
            'start_verse': self.start_verse,
            'end_chapter': self.end_chapter,
            'end_verse': self.end_verse,
            'start_key': self.start_key,
            'end_key': self.end_key,
            'open_ended': self.open_ended,
            **({'open_ended_marker': self.open_ended_marker} if self.open_ended_marker else {}),
            **({'start_verse_part': self.start_verse_part} if self.start_verse_part else {}),
            **({'end_verse_part': self.end_verse_part} if self.end_verse_part else {}),
            'resolution_kind': self.resolution_kind,
            'versification': self.versification,
        }


def make_range_keys(
    start_chapter: int,
    start_verse: int | None,
    end_chapter: int,
    end_verse: int | None,
) -> tuple[int, int]:
    """Compute integer B-tree covering keys from normalized English chapter/verse bounds."""
    s_key = start_chapter * 1000 + (start_verse if start_verse is not None else 0)
    e_key = end_chapter * 1000 + (end_verse if end_verse is not None else 999)
    return s_key, e_key


def _format_normalized_ref(
    spec: BookSpec,
    start_chapter: int,
    start_verse: int | None,
    end_chapter: int,
    end_verse: int | None,
    *,
    start_verse_part: str = '',
    end_verse_part: str = '',
    open_ended_marker: str = '',
) -> str:
    prefix = spec.sbl_abbr
    if spec.code == 'Ps151':
        if start_verse is None:
            return f'Ps 151{open_ended_marker}'
        s_str = f'{start_verse}{start_verse_part}'
        if end_verse == start_verse:
            body = f'{s_str}-{end_verse_part}' if (end_verse_part and end_verse_part != start_verse_part) else s_str
        else:
            body = f'{s_str}-{end_verse}{end_verse_part}'
        return f'Ps 151:{body}{open_ended_marker}'
    if spec.is_single_chapter and start_verse is not None and end_verse is not None:
        s_str = f'{start_verse}{start_verse_part}'
        if end_verse == start_verse:
            if end_verse_part and end_verse_part != start_verse_part:
                body = f'{s_str}-{end_verse_part}'
            else:
                body = s_str
        else:
            body = f'{s_str}-{end_verse}{end_verse_part}'
    elif start_verse is None and end_verse is None:
        body = f'{start_chapter}' if end_chapter == start_chapter else f'{start_chapter}-{end_chapter}'
    elif start_chapter == end_chapter:
        s_str = f'{start_verse}{start_verse_part}'
        if end_verse == start_verse:
            if end_verse_part and end_verse_part != start_verse_part:
                body = f'{start_chapter}:{s_str}-{end_verse_part}'
            else:
                body = f'{start_chapter}:{s_str}'
        else:
            body = f'{start_chapter}:{s_str}-{end_verse}{end_verse_part}'
    else:
        s_str = f'{start_chapter}:{start_verse}{start_verse_part}' if start_verse is not None else f'{start_chapter}'
        e_str = f'{end_chapter}:{end_verse}{end_verse_part}' if end_verse is not None else f'{end_chapter}'
        body = f'{s_str}-{e_str}'
    return f'{prefix} {body}{open_ended_marker}'


def _parse_num_token(text: str, pos: int, *, allow_roman: bool) -> tuple[int, int, bool] | None:
    """Parse decimal (1..999) or Roman (1..150) numeral at ``pos``."""
    m = _NUM_OR_ROMAN_RE.match(text[pos:])
    if not m:
        return None
    dec_tok, rom_tok = m.group(1), m.group(2)
    if dec_tok is not None:
        val = int(dec_tok)
        if val <= 0:
            return None
        return val, pos + len(dec_tok), False
    if allow_roman and rom_tok is not None:
        val = parse_roman_numeral(rom_tok)
        if val is None:
            return None
        return val, pos + len(rom_tok), True
    return None


def _parse_sep_and_verse(text: str, pos: int) -> tuple[int, int, str] | None:
    """Parse ``:<verse>`` or ``.<verse>`` at ``pos``, returning (verse, next_pos, verse_part)."""
    n = len(text)
    if pos >= n or text[pos] not in (':', '.'):
        return None
    sep = text[pos]
    idx = pos + 1
    while idx < n and text[idx] in (' ', '\t'):
        idx += 1
    # Period separator requires digits right after optional spaces (avoid consuming
    # end-of-sentence periods like "Gen 1. Next" or "Rom 8. 2024").
    if sep == '.':
        num = _parse_num_token(text, idx, allow_roman=False)
    else:
        num = _parse_num_token(text, idx, allow_roman=False)
    if num is None:
        return None
    verse, next_pos, _ = num
    vpart = ''
    pm = _VERSE_PART_RE.match(text[next_pos:])
    if pm:
        vpart = pm.group(1).lower()
        next_pos += len(pm.group(1))
    return verse, next_pos, vpart


def _validate_bounds(
    spec: BookSpec,
    sc: int,
    sv: int | None,
    ec: int,
    ev: int | None,
) -> bool:
    if spec.code == 'Ps' and sc == 151 and ec == 151:
        ps151 = BOOKS_BY_CODE['Ps151']
        if sv is not None and (sv < 1 or sv > ps151.max_verse):
            return False
        if ev is not None and (ev < 1 or ev > ps151.max_verse):
            return False
        if sv is not None and ev is not None and ev < sv:
            return False
        return True
    if sc < spec.min_chapter or sc > spec.max_chapter:
        return False
    if ec < spec.min_chapter or ec > spec.max_chapter or ec < sc:
        return False
    if sv is not None:
        if sv < 1 or sv > spec.max_verse:
            return False
    if ev is not None:
        if ev < 1 or ev > spec.max_verse:
            return False
    if sc == ec and sv is not None and ev is not None and ev < sv:
        return False
    return True


def _normalize_open_ended(marker: str) -> str:
    low = marker.lower().rstrip('.')
    return 'ff.' if low == 'ff' else 'f.'


def _has_bad_left_boundary(text: str, start: int) -> bool:
    if start <= 0:
        return False
    prev = text[start - 1]
    if prev in ('/', '@', '#', '$', '£', '€', ':'):
        return True
    if prev == '.' and start >= 2 and text[start - 2].isalnum():
        return True
    return False


def _starts_with_book_alias(text: str, pos: int) -> bool:
    m = _BOOK_RE.match(text, pos)
    if not m:
        return False
    # Check that something number-like follows, or let main loop inspect it.
    return True


@dataclass(frozen=True)
class _ParsedSpan:
    start_chapter: int
    start_verse: int | None
    end_chapter: int
    end_verse: int | None
    start_verse_part: str
    end_verse_part: str
    open_ended: bool
    open_ended_marker: str
    end_pos: int
    explicit_verse_sep: bool


def _parse_single_item(
    text: str,
    pos: int,
    spec: BookSpec,
    *,
    active_chapter: int | None,
    verse_mode: bool,
    is_continuation: bool,
    separator: str,
) -> tuple[_ParsedSpan, int, bool] | None:
    """Parse one span item starting at ``pos``.

    Returns ``(span, next_active_chapter, next_verse_mode)`` or ``None``.
    """
    n = len(text)
    cur = pos
    had_ch_prefix = False
    had_v_prefix = False

    if not is_continuation:
        if spec.is_single_chapter:
            vm = _VERSE_PREFIX_RE.match(text[cur:])
            if vm:
                cur += len(vm.group(0))
                had_v_prefix = True
        else:
            cm = _CHAPTER_PREFIX_RE.match(text[cur:])
            if cm:
                cur += len(cm.group(0))
                had_ch_prefix = True
    else:
        vm = _VERSE_PREFIX_RE.match(text[cur:])
        if vm:
            cur += len(vm.group(0))
            had_v_prefix = True

    if cur >= n or text[cur] == '\n':
        return None

    first_num = _parse_num_token(text, cur, allow_roman=not verse_mode or separator == ';')
    if first_num is None:
        return None
    val1, after1, is_roman1 = first_num

    # If a verse part directly follows the first number, it is only valid when
    # val1 is already a verse (single-chapter book or comma verse continuation).
    first_vpart = ''
    pm1 = _VERSE_PART_RE.match(text[after1:])
    if pm1 and ((spec.is_single_chapter and not had_ch_prefix) or (is_continuation and verse_mode and separator == ',')):
        first_vpart = pm1.group(1).lower()
        after1 += len(pm1.group(1))

    # Check for chapter:verse separator after val1 (only if val1 had no verse part).
    sep_verse = None if first_vpart else _parse_sep_and_verse(text, after1)

    if sep_verse is not None:
        # Explicit chapter:verse item!
        sc = val1
        sv, cur_end, s_vpart = sep_verse
        ec, ev, e_vpart = sc, sv, s_vpart
        explicit_verse_sep = True
        dash_m = _RANGE_DASH_RE.match(text[cur_end:])
        if dash_m:
            after_dash = cur_end + len(dash_m.group(0))
            # Check for `a-b` on same verse (e.g., 15a-b).
            if s_vpart:
                pm_only = _VERSE_PART_RE.match(text[after_dash:])
                if pm_only:
                    e_vpart = pm_only.group(1).lower()
                    cur_end = after_dash + len(pm_only.group(1))
                    dash_m = None
            if dash_m is not None:
                num2 = _parse_num_token(text, after_dash, allow_roman=True)
                if num2 is not None:
                    val2, after2, is_roman2 = num2
                    pm2 = _VERSE_PART_RE.match(text[after2:])
                    sep2 = _parse_sep_and_verse(text, after2)
                    if sep2 is not None and not first_vpart:
                        ec = val2
                        ev, cur_end, e_vpart = sep2
                    elif not is_roman2:
                        ec = sc
                        ev = val2
                        if pm2:
                            e_vpart = pm2.group(1).lower()
                            after2 += len(pm2.group(1))
                        cur_end = after2
        next_chapter = ec
        next_verse_mode = True
    else:
        # No `:verse` after first number.
        explicit_verse_sep = False
        if spec.is_single_chapter:
            if is_roman1:
                return None
            sc = 1
            sv = val1
            s_vpart = first_vpart
            ec, ev, e_vpart = 1, sv, s_vpart
            cur_end = after1
            dash_m = _RANGE_DASH_RE.match(text[cur_end:])
            if dash_m:
                after_dash = cur_end + len(dash_m.group(0))
                if s_vpart and (pm_only := _VERSE_PART_RE.match(text[after_dash:])):
                    e_vpart = pm_only.group(1).lower()
                    cur_end = after_dash + len(pm_only.group(1))
                else:
                    num2 = _parse_num_token(text, after_dash, allow_roman=False)
                    if num2 is not None:
                        val2, after2, _ = num2
                        if val2 >= sv:
                            ev = val2
                            cur_end = after2
                            if pm2 := _VERSE_PART_RE.match(text[cur_end:]):
                                e_vpart = pm2.group(1).lower()
                                cur_end += len(pm2.group(1))
            next_chapter = 1
            next_verse_mode = True
        elif is_continuation and verse_mode and active_chapter is not None and (separator == ',' or had_v_prefix):
            # Verse continuation inside active_chapter (e.g., Rom 8:1, 4, 28-30).
            if is_roman1:
                return None
            sc = active_chapter
            sv = val1
            s_vpart = first_vpart
            ec, ev, e_vpart = active_chapter, sv, s_vpart
            cur_end = after1
            dash_m = _RANGE_DASH_RE.match(text[cur_end:])
            if dash_m:
                after_dash = cur_end + len(dash_m.group(0))
                if s_vpart and (pm_only := _VERSE_PART_RE.match(text[after_dash:])):
                    e_vpart = pm_only.group(1).lower()
                    cur_end = after_dash + len(pm_only.group(1))
                else:
                    num2 = _parse_num_token(text, after_dash, allow_roman=False)
                    if num2 is not None:
                        val2, after2, _ = num2
                        sep2 = _parse_sep_and_verse(text, after2)
                        if sep2 is not None:
                            # Continuation like `8:1, 4-9:2` (rare) -> treat as ch:v range
                            ec = val2
                            ev, cur_end, e_vpart = sep2
                        elif val2 >= sv:
                            ev = val2
                            cur_end = after2
                            if pm2 := _VERSE_PART_RE.match(text[cur_end:]):
                                e_vpart = pm2.group(1).lower()
                                cur_end += len(pm2.group(1))
            next_chapter = ec
            next_verse_mode = True
        else:
            # Whole chapter or chapter range (e.g., Isa 40, Ps 22-23, Ps xxiii).
            if is_continuation and separator == ',' and not verse_mode:
                # Guard against prose like "Isa 40, 200 people".
                if _CONTINUATION_PROSE_FOLLOW_RE.match(text[after1:]):
                    return None
            sc = val1
            sv = None
            s_vpart = ''
            ec = val1
            ev = None
            e_vpart = ''
            cur_end = after1
            dash_m = _RANGE_DASH_RE.match(text[cur_end:])
            if dash_m:
                after_dash = cur_end + len(dash_m.group(0))
                num2 = _parse_num_token(text, after_dash, allow_roman=True)
                if num2 is not None:
                    val2, after2, _ = num2
                    sep2 = _parse_sep_and_verse(text, after2)
                    if sep2 is not None:
                        # Cross-chapter from start of sc to ec:ev (e.g., Gen 1-2:3).
                        sv = 1
                        ec = val2
                        ev, cur_end, e_vpart = sep2
                        explicit_verse_sep = True
                    elif val2 >= sc:
                        ec = val2
                        cur_end = after2
            next_chapter = ec
            next_verse_mode = ev is not None

    # Check open-ended suffix (`f.` / `ff.`).
    open_ended = False
    open_ended_marker = ''
    om = _OPEN_ENDED_RE.match(text[cur_end:])
    if om:
        open_ended = True
        open_ended_marker = _normalize_open_ended(om.group(1))
        cur_end += len(om.group(0))

    if not _validate_bounds(spec, sc, sv, ec, ev):
        return None
    if _POST_DISQUALIFY_RE.match(text[cur_end:]):
        return None
    if is_continuation and separator == ',' and not explicit_verse_sep and sv == ev and not open_ended:
        # Guard bare comma-separated continuation numbers followed directly by prose nouns
        # (e.g., "In Rom 8:1, 5 reasons exist").
        if _CONTINUATION_PROSE_FOLLOW_RE.match(text[cur_end:]):
            # Permit "and"/"or" only if not immediately ruining prose; safest is reject bare prose nouns.
            return None

    return (
        _ParsedSpan(
            start_chapter=sc,
            start_verse=sv,
            end_chapter=ec,
            end_verse=ev,
            start_verse_part=s_vpart,
            end_verse_part=e_vpart,
            open_ended=open_ended,
            open_ended_marker=open_ended_marker,
            end_pos=cur_end,
            explicit_verse_sep=explicit_verse_sep or had_ch_prefix or had_v_prefix,
        ),
        next_chapter,
        next_verse_mode,
    )


def extract_scripture_references(
    text: str,
    *,
    source_kind: str = 'paragraph',
    query_mode: bool = False,
) -> list[ScriptureReference]:
    """Extract and normalize explicit Scripture references from text.

    Args:
        text: Source heading, paragraph, or query string.
        source_kind: ``'heading'`` or ``'paragraph'`` (headings provide positive
            context for chapter-only common-word book names such as ``Mark 4``).
        query_mode: When True, treats the entire string as an explicit Scripture
            lookup query, permitting unambiguous standalone chapter queries such
            as ``Mark 4`` or ``Job 38``.
    """
    if not isinstance(text, str) or not text.strip():
        return []

    results: list[ScriptureReference] = []
    pos = 0
    n = len(text)
    while pos < n:
        match = _BOOK_RE.search(text, pos)
        if not match:
            break
        book_start = match.start()
        book_end = match.end()
        if _has_bad_left_boundary(text, book_start):
            pos = book_start + 1
            continue

        raw_book = match.group('book')
        has_dot = bool(match.group('dot'))
        lookup_key = re.sub(r'\s+', ' ', raw_book).replace('.', '').strip().upper()
        meta = _ALIAS_LOOKUP.get(lookup_key)
        if meta is None:
            pos = book_end
            continue
        book_code, tier, req_period = meta
        spec = BOOKS_BY_CODE[book_code]

        # Enforce period requirement in prose for ultra-short English-word
        # abbreviations like `Is.`, `Am.`, `Ex.`, `Est.`, `Mt.`.
        if req_period and not has_dot and not query_mode:
            pos = book_end
            continue

        cur = book_end
        while cur < n and text[cur] in (' ', '\t'):
            cur += 1
        if cur >= n:
            break

        # Must have whitespace or a chapter/verse prefix between book and number
        # (unless compact prefix like `1Cor` followed by space already consumed).
        if cur == book_end and not text[cur - 1].isspace():
            # e.g., "Mark3:16" without space -> require whitespace or dot before number.
            pos = book_end
            continue

        first = _parse_single_item(
            text,
            cur,
            spec,
            active_chapter=None,
            verse_mode=False,
            is_continuation=False,
            separator='',
        )
        if first is None:
            pos = book_end
            continue

        first_span, active_chapter, verse_mode = first

        # Precision checks on the anchor item.
        if not query_mode:
            left_ctx = text[max(0, book_start - 48):book_start]
            if tier == _TIER_PERIOD_VERSE:
                # Must have explicit :verse (or .verse) in addition to period.
                if not first_span.explicit_verse_sep or first_span.start_verse is None:
                    pos = book_end
                    continue
            elif tier == _TIER_CONTEXT:
                # Single-chapter books `Sus` and `Bel` without full name require
                # period or `1:` or citation context to avoid false positives.
                if spec.is_single_chapter:
                    if book_code in ('Sus', 'Bel') and lookup_key in ('SUS', 'BEL'):
                        if not has_dot and not first_span.explicit_verse_sep and not _PRE_CITATION_CUE_RE.search(left_ctx):
                            pos = book_end
                            continue
                    # For Jude, guard against regnal/title prefix ("St. Jude 2")
                    if _PRE_REGNAL_RE.search(left_ctx) and not first_span.explicit_verse_sep:
                        pos = book_end
                        continue
                else:
                    # Multi-chapter common-word / personal-name books without `:verse`:
                    if first_span.start_verse is None:
                        if _PRE_REGNAL_RE.search(left_ctx):
                            pos = book_end
                            continue
                        has_cue = (
                            source_kind == 'heading'
                            or first_span.explicit_verse_sep  # e.g. `Mark ch. 4`
                            or bool(_PRE_CITATION_CUE_RE.search(left_ctx))
                        )
                        if not has_cue:
                            pos = book_end
                            continue

        spans: list[_ParsedSpan] = [first_span]
        span_end = first_span.end_pos

        # Parse comma / semicolon continuations belonging to the same book.
        while span_end < n:
            sep_m = re.match(r'^([,;])\s*', text[span_end:])
            if not sep_m:
                break
            sep_char = sep_m.group(1)
            next_start = span_end + len(sep_m.group(0))
            if next_start >= n or _starts_with_book_alias(text, next_start):
                break
            cont = _parse_single_item(
                text,
                next_start,
                spec,
                active_chapter=active_chapter,
                verse_mode=verse_mode,
                is_continuation=True,
                separator=sep_char,
            )
            if cont is None:
                break
            cont_span, active_chapter, verse_mode = cont
            spans.append(cont_span)
            span_end = cont_span.end_pos

        full_raw = text[book_start:span_end]
        for sp in spans:
            eff_spec = spec
            eff_sc = sp.start_chapter
            eff_ec = sp.end_chapter
            if spec.code == 'Ps' and eff_sc == 151 and eff_ec == 151:
                eff_spec = BOOKS_BY_CODE['Ps151']
                eff_sc = 1
                eff_ec = 1
            s_key, e_key = make_range_keys(
                eff_sc, sp.start_verse, eff_ec, sp.end_verse
            )
            norm_ref = _format_normalized_ref(
                eff_spec,
                eff_sc,
                sp.start_verse,
                eff_ec,
                sp.end_verse,
                start_verse_part=sp.start_verse_part,
                end_verse_part=sp.end_verse_part,
                open_ended_marker=sp.open_ended_marker,
            )
            results.append(
                ScriptureReference(
                    raw_text=full_raw,
                    normalized_ref=norm_ref,
                    book_code=eff_spec.code,
                    book_name=eff_spec.name,
                    start_chapter=eff_sc,
                    start_verse=sp.start_verse,
                    end_chapter=eff_ec,
                    end_verse=sp.end_verse,
                    start_key=s_key,
                    end_key=e_key,
                    open_ended=sp.open_ended,
                    open_ended_marker=sp.open_ended_marker,
                    start_verse_part=sp.start_verse_part,
                    end_verse_part=sp.end_verse_part,
                    resolution_kind='explicit',
                    versification=VERSIFICATION,
                    char_start=book_start,
                    char_end=span_end,
                )
            )
        pos = span_end

    return results


def validate_scripture_query_text(query: str) -> str:
    """Validate an explicit Scripture reference query string cleanly."""
    if not isinstance(query, str):
        raise ValueError('Scripture reference must be a string.')
    try:
        query.encode('utf-8')
    except UnicodeEncodeError:
        raise ValueError('Scripture reference must contain valid UTF-8 text.') from None
    if any((ord(ch) < 32 and ch != '\t') or ord(ch) == 127 for ch in query):
        raise ValueError('Scripture reference cannot contain control characters.')
    cleaned = ' '.join(query.split()).strip()
    if not cleaned or len(cleaned) > MAX_SCRIPTURE_QUERY_CHARS:
        raise ValueError(
            f'Enter a Scripture reference between 1 and {MAX_SCRIPTURE_QUERY_CHARS} characters.'
        )
    return cleaned


def parse_scripture_query(query: str) -> dict[str, Any]:
    """Parse and normalize a user/CLI Scripture reference query."""
    cleaned = validate_scripture_query_text(query)
    refs = extract_scripture_references(cleaned, query_mode=True)
    if not refs:
        raise ValueError(
            f'Unrecognized or out-of-range Scripture reference: {cleaned!r}. '
            f'{VERSIFICATION_NOTE}'
        )
    # Require the parsed span(s) to cover the whole query string (aside from
    # surrounding parentheses/brackets or trailing punctuation) and allow only
    # comma/semicolon/whitespace separators between spans so malformed text like
    # "John 3:16 banana Rom 8:28" is rejected cleanly instead of silently ignored.
    stripped_query = cleaned.strip('()[] .;')
    covered_end = max(r.char_end for r in refs)
    covered_start = min(r.char_start for r in refs)
    prefix_rem = cleaned[:covered_start].strip('()[] ')
    suffix_rem = cleaned[covered_end:].strip('()[] .;')
    bad_gap = False
    ordered_spans = sorted({(r.char_start, r.char_end) for r in refs})
    for idx in range(len(ordered_spans) - 1):
        gap = cleaned[ordered_spans[idx][1]:ordered_spans[idx + 1][0]]
        if gap.strip(' \t,;()[]'):
            bad_gap = True
            break
    if prefix_rem or suffix_rem or bad_gap or not stripped_query:
        raise ValueError(
            f'Could not parse the entire query as a valid explicit Scripture reference: {cleaned!r}. '
            f'{VERSIFICATION_NOTE}'
        )
    return {
        'raw_text': cleaned,
        'normalized_ref': ', '.join(r.normalized_ref for r in refs),
        'spans': [r.to_dict() for r in refs],
        'versification': VERSIFICATION,
        'versification_note': VERSIFICATION_NOTE,
    }
