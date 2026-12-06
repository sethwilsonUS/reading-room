"""Explicit and contextual Scripture reference parser and English-versification normalizer.

Pure-stdlib parser covering the 66 Protestant canonical books and standard
Episcopal/NRSV Apocrypha/Deuterocanonical books across full names, SBL,
Chicago, and traditional abbreviations.

Uses English Bible chapter and verse numbering exclusively; Hebrew and
Septuagint versification mapping and unmarked Scripture allusions remain
deferred.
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
SCRIPTURE_INDEX_VERSION = '3'
RESOLUTION_KINDS = ('explicit', 'inferred')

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
    chapter_verses: tuple[int, ...]
    is_single_chapter: bool = False
    min_chapter: int = 1

    @property
    def max_chapter(self) -> int:
        return len(self.chapter_verses)

    @property
    def max_verse(self) -> int:
        return max(self.chapter_verses)

    def max_verse_for_chapter(self, chapter: int) -> int | None:
        if 1 <= chapter <= len(self.chapter_verses):
            return self.chapter_verses[chapter - 1]
        return None


# Order: 39 OT + 27 NT + 18 Episcopal/NRSV Apocrypha/Deuterocanonical = 84 books.
# Per-chapter verse counts reflect English Bible versification (taking the
# upper count where standard English versions such as KJV and NRSV differ by
# one verse, e.g. 2 Cor 13:14, Rev 12:18, 3 John 15, Acts 19:41).
ENGLISH_BOOKS: tuple[BookSpec, ...] = (
    # Old Testament (1..39)
    BookSpec('Gen', 'Genesis', 'Gen', 1, 'OT', (31, 25, 24, 26, 32, 22, 24, 22, 29, 32, 32, 20, 18, 24, 21, 16, 27, 33, 38, 18, 34, 24, 20, 67, 34, 35, 46, 22, 35, 43, 55, 32, 20, 31, 29, 43, 36, 30, 23, 23, 57, 38, 34, 34, 28, 34, 31, 22, 33, 26)),
    BookSpec('Exod', 'Exodus', 'Exod', 2, 'OT', (22, 25, 22, 31, 23, 30, 25, 32, 35, 29, 10, 51, 22, 31, 27, 36, 16, 27, 25, 26, 36, 31, 33, 18, 40, 37, 21, 43, 46, 38, 18, 35, 23, 35, 35, 38, 29, 31, 43, 38)),
    BookSpec('Lev', 'Leviticus', 'Lev', 3, 'OT', (17, 16, 17, 35, 19, 30, 38, 36, 24, 20, 47, 8, 59, 57, 33, 34, 16, 30, 37, 27, 24, 33, 44, 23, 55, 46, 34)),
    BookSpec('Num', 'Numbers', 'Num', 4, 'OT', (54, 34, 51, 49, 31, 27, 89, 26, 23, 36, 35, 16, 33, 45, 41, 50, 13, 32, 22, 29, 35, 41, 30, 25, 18, 65, 23, 31, 40, 16, 54, 42, 56, 29, 34, 13)),
    BookSpec('Deut', 'Deuteronomy', 'Deut', 5, 'OT', (46, 37, 29, 49, 33, 25, 26, 20, 29, 22, 32, 32, 18, 29, 23, 22, 20, 22, 21, 20, 23, 30, 25, 22, 19, 19, 26, 68, 29, 20, 30, 52, 29, 12)),
    BookSpec('Josh', 'Joshua', 'Josh', 6, 'OT', (18, 24, 17, 24, 15, 27, 26, 35, 27, 43, 23, 24, 33, 15, 63, 10, 18, 28, 51, 9, 45, 34, 16, 33)),
    BookSpec('Judg', 'Judges', 'Judg', 7, 'OT', (36, 23, 31, 24, 31, 40, 25, 35, 57, 18, 40, 15, 25, 20, 20, 31, 13, 31, 30, 48, 25)),
    BookSpec('Ruth', 'Ruth', 'Ruth', 8, 'OT', (22, 23, 18, 22)),
    BookSpec('1Sam', '1 Samuel', '1 Sam', 9, 'OT', (28, 36, 21, 22, 12, 21, 17, 22, 27, 27, 15, 25, 23, 52, 35, 23, 58, 30, 24, 42, 15, 23, 29, 22, 44, 25, 12, 25, 11, 31, 13)),
    BookSpec('2Sam', '2 Samuel', '2 Sam', 10, 'OT', (27, 32, 39, 12, 25, 23, 29, 18, 13, 19, 27, 31, 39, 33, 37, 23, 29, 33, 43, 26, 22, 51, 39, 25)),
    BookSpec('1Kgs', '1 Kings', '1 Kgs', 11, 'OT', (53, 46, 28, 34, 18, 38, 51, 66, 28, 29, 43, 33, 34, 31, 34, 34, 24, 46, 21, 43, 29, 53)),
    BookSpec('2Kgs', '2 Kings', '2 Kgs', 12, 'OT', (18, 25, 27, 44, 27, 33, 20, 29, 37, 36, 21, 21, 25, 29, 38, 20, 41, 37, 37, 21, 26, 20, 37, 20, 30)),
    BookSpec('1Chr', '1 Chronicles', '1 Chr', 13, 'OT', (54, 55, 24, 43, 26, 81, 40, 40, 44, 14, 47, 40, 14, 17, 29, 43, 27, 17, 19, 8, 30, 19, 32, 31, 31, 32, 34, 21, 30)),
    BookSpec('2Chr', '2 Chronicles', '2 Chr', 14, 'OT', (17, 18, 17, 22, 14, 42, 22, 18, 31, 19, 23, 16, 22, 15, 19, 14, 19, 34, 11, 37, 20, 12, 21, 27, 28, 23, 9, 27, 36, 27, 21, 33, 25, 33, 27, 23)),
    BookSpec('Ezra', 'Ezra', 'Ezra', 15, 'OT', (11, 70, 13, 24, 17, 22, 28, 36, 15, 44)),
    BookSpec('Neh', 'Nehemiah', 'Neh', 16, 'OT', (11, 20, 32, 23, 19, 19, 73, 18, 38, 39, 36, 47, 31)),
    BookSpec('Esth', 'Esther', 'Esth', 17, 'OT', (22, 23, 15, 17, 14, 14, 10, 17, 32, 3)),
    BookSpec('Job', 'Job', 'Job', 18, 'OT', (22, 13, 26, 21, 27, 30, 21, 22, 35, 22, 20, 25, 28, 22, 35, 22, 16, 21, 29, 29, 34, 30, 17, 25, 6, 14, 23, 28, 25, 31, 40, 22, 33, 37, 16, 33, 24, 41, 30, 24, 34, 17)),
    BookSpec('Ps', 'Psalms', 'Ps', 19, 'OT', (6, 12, 8, 8, 12, 10, 17, 9, 20, 18, 7, 8, 6, 7, 5, 11, 15, 50, 14, 9, 13, 31, 6, 10, 22, 12, 14, 9, 11, 12, 24, 11, 22, 22, 28, 12, 40, 22, 13, 17, 13, 11, 5, 26, 17, 11, 9, 14, 20, 23, 19, 9, 6, 7, 23, 13, 11, 11, 17, 12, 8, 12, 11, 10, 13, 20, 7, 35, 36, 5, 24, 20, 28, 23, 10, 12, 20, 72, 13, 19, 16, 8, 18, 12, 13, 17, 7, 18, 52, 17, 16, 15, 5, 23, 11, 13, 12, 9, 9, 5, 8, 28, 22, 35, 45, 48, 43, 13, 31, 7, 10, 10, 9, 8, 18, 19, 2, 29, 176, 7, 8, 9, 4, 8, 5, 6, 5, 6, 8, 8, 3, 18, 3, 3, 21, 26, 9, 8, 24, 13, 10, 7, 12, 15, 21, 10, 20, 14, 9, 6)),
    BookSpec('Prov', 'Proverbs', 'Prov', 20, 'OT', (33, 22, 35, 27, 23, 35, 27, 36, 18, 32, 31, 28, 25, 35, 33, 33, 28, 24, 29, 30, 31, 29, 35, 34, 28, 28, 27, 28, 27, 33, 31)),
    BookSpec('Eccl', 'Ecclesiastes', 'Eccl', 21, 'OT', (18, 26, 22, 16, 20, 12, 29, 17, 18, 20, 10, 14)),
    BookSpec('Song', 'Song of Solomon', 'Song', 22, 'OT', (17, 17, 11, 16, 16, 13, 13, 14)),
    BookSpec('Isa', 'Isaiah', 'Isa', 23, 'OT', (31, 22, 26, 6, 30, 13, 25, 22, 21, 34, 16, 6, 22, 32, 9, 14, 14, 7, 25, 6, 17, 25, 18, 23, 12, 21, 13, 29, 24, 33, 9, 20, 24, 17, 10, 22, 38, 22, 8, 31, 29, 25, 28, 28, 25, 13, 15, 22, 26, 11, 23, 15, 12, 17, 13, 12, 21, 14, 21, 22, 11, 12, 19, 12, 25, 24)),
    BookSpec('Jer', 'Jeremiah', 'Jer', 24, 'OT', (19, 37, 25, 31, 31, 30, 34, 22, 26, 25, 23, 17, 27, 22, 21, 21, 27, 23, 15, 18, 14, 30, 40, 10, 38, 24, 22, 17, 32, 24, 40, 44, 26, 22, 19, 32, 21, 28, 18, 16, 18, 22, 13, 30, 5, 28, 7, 47, 39, 46, 64, 34)),
    BookSpec('Lam', 'Lamentations', 'Lam', 25, 'OT', (22, 22, 66, 22, 22)),
    BookSpec('Ezek', 'Ezekiel', 'Ezek', 26, 'OT', (28, 10, 27, 17, 17, 14, 27, 18, 11, 22, 25, 28, 23, 23, 8, 63, 24, 32, 14, 49, 32, 31, 49, 27, 17, 21, 36, 26, 21, 26, 18, 32, 33, 31, 15, 38, 28, 23, 29, 49, 26, 20, 27, 31, 25, 24, 23, 35)),
    BookSpec('Dan', 'Daniel', 'Dan', 27, 'OT', (21, 49, 30, 37, 31, 28, 28, 27, 27, 21, 45, 13)),
    BookSpec('Hos', 'Hosea', 'Hos', 28, 'OT', (11, 23, 5, 19, 15, 11, 16, 14, 17, 15, 12, 14, 16, 9)),
    BookSpec('Joel', 'Joel', 'Joel', 29, 'OT', (20, 32, 21)),
    BookSpec('Amos', 'Amos', 'Amos', 30, 'OT', (15, 16, 15, 13, 27, 14, 17, 14, 15)),
    BookSpec('Obad', 'Obadiah', 'Obad', 31, 'OT', (21,), is_single_chapter=True),
    BookSpec('Jonah', 'Jonah', 'Jonah', 32, 'OT', (17, 10, 10, 11)),
    BookSpec('Mic', 'Micah', 'Mic', 33, 'OT', (16, 13, 12, 13, 15, 16, 20)),
    BookSpec('Nah', 'Nahum', 'Nah', 34, 'OT', (15, 13, 19)),
    BookSpec('Hab', 'Habakkuk', 'Hab', 35, 'OT', (17, 20, 19)),
    BookSpec('Zeph', 'Zephaniah', 'Zeph', 36, 'OT', (18, 15, 20)),
    BookSpec('Hag', 'Haggai', 'Hag', 37, 'OT', (15, 23)),
    BookSpec('Zech', 'Zechariah', 'Zech', 38, 'OT', (21, 13, 10, 14, 11, 15, 14, 23, 17, 12, 17, 14, 9, 21)),
    BookSpec('Mal', 'Malachi', 'Mal', 39, 'OT', (14, 17, 18, 6)),
    # New Testament (40..66)
    BookSpec('Matt', 'Matthew', 'Matt', 40, 'NT', (25, 23, 17, 25, 48, 34, 29, 34, 38, 42, 30, 50, 58, 36, 39, 28, 27, 35, 30, 34, 46, 46, 39, 51, 46, 75, 66, 20)),
    BookSpec('Mark', 'Mark', 'Mark', 41, 'NT', (45, 28, 35, 41, 43, 56, 37, 38, 50, 52, 33, 44, 37, 72, 47, 20)),
    BookSpec('Luke', 'Luke', 'Luke', 42, 'NT', (80, 52, 38, 44, 39, 49, 50, 56, 62, 42, 54, 59, 35, 35, 32, 31, 37, 43, 48, 47, 38, 71, 56, 53)),
    BookSpec('John', 'John', 'John', 43, 'NT', (51, 25, 36, 54, 47, 71, 53, 59, 41, 42, 57, 50, 38, 31, 27, 33, 26, 40, 42, 31, 25)),
    BookSpec('Acts', 'Acts', 'Acts', 44, 'NT', (26, 47, 26, 37, 42, 15, 60, 40, 43, 48, 30, 25, 52, 28, 41, 40, 34, 28, 41, 38, 40, 30, 35, 27, 27, 32, 44, 31)),
    BookSpec('Rom', 'Romans', 'Rom', 45, 'NT', (32, 29, 31, 25, 21, 23, 25, 39, 33, 21, 36, 21, 14, 23, 33, 27)),
    BookSpec('1Cor', '1 Corinthians', '1 Cor', 46, 'NT', (31, 16, 23, 21, 13, 20, 40, 13, 27, 33, 34, 31, 13, 40, 58, 24)),
    BookSpec('2Cor', '2 Corinthians', '2 Cor', 47, 'NT', (24, 17, 18, 18, 21, 18, 16, 24, 15, 18, 33, 21, 14)),
    BookSpec('Gal', 'Galatians', 'Gal', 48, 'NT', (24, 21, 29, 31, 26, 18)),
    BookSpec('Eph', 'Ephesians', 'Eph', 49, 'NT', (23, 22, 21, 32, 33, 24)),
    BookSpec('Phil', 'Philippians', 'Phil', 50, 'NT', (30, 30, 21, 23)),
    BookSpec('Col', 'Colossians', 'Col', 51, 'NT', (29, 23, 25, 18)),
    BookSpec('1Thess', '1 Thessalonians', '1 Thess', 52, 'NT', (10, 20, 13, 18, 28)),
    BookSpec('2Thess', '2 Thessalonians', '2 Thess', 53, 'NT', (12, 17, 18)),
    BookSpec('1Tim', '1 Timothy', '1 Tim', 54, 'NT', (20, 15, 16, 16, 25, 21)),
    BookSpec('2Tim', '2 Timothy', '2 Tim', 55, 'NT', (18, 26, 17, 22)),
    BookSpec('Titus', 'Titus', 'Titus', 56, 'NT', (16, 15, 15)),
    BookSpec('Phlm', 'Philemon', 'Phlm', 57, 'NT', (25,), is_single_chapter=True),
    BookSpec('Heb', 'Hebrews', 'Heb', 58, 'NT', (14, 18, 19, 16, 14, 20, 28, 13, 28, 39, 40, 29, 25)),
    BookSpec('Jas', 'James', 'Jas', 59, 'NT', (27, 26, 18, 17, 20)),
    BookSpec('1Pet', '1 Peter', '1 Pet', 60, 'NT', (25, 25, 22, 19, 14)),
    BookSpec('2Pet', '2 Peter', '2 Pet', 61, 'NT', (21, 22, 18)),
    BookSpec('1John', '1 John', '1 John', 62, 'NT', (10, 29, 24, 21, 21)),
    BookSpec('2John', '2 John', '2 John', 63, 'NT', (13,), is_single_chapter=True),
    BookSpec('3John', '3 John', '3 John', 64, 'NT', (15,), is_single_chapter=True),
    BookSpec('Jude', 'Jude', 'Jude', 65, 'NT', (25,), is_single_chapter=True),
    BookSpec('Rev', 'Revelation', 'Rev', 66, 'NT', (20, 29, 22, 11, 14, 17, 17, 13, 21, 11, 19, 18, 18, 20, 8, 21, 18, 24, 21, 15, 27, 21)),
    # Episcopal / NRSV Apocrypha & Deuterocanonical (67..84)
    BookSpec('Tob', 'Tobit', 'Tob', 67, 'Apocrypha', (22, 14, 17, 21, 22, 18, 18, 21, 6, 13, 18, 22, 18, 15)),
    BookSpec('Jdt', 'Judith', 'Jdt', 68, 'Apocrypha', (16, 28, 10, 15, 24, 21, 32, 36, 14, 23, 23, 20, 20, 19, 13, 25)),
    BookSpec('AddEsth', 'Additions to Esther', 'Add Esth', 69, 'Apocrypha', (22, 23, 15, 17, 14, 14, 10, 17, 32, 13, 12, 6, 18, 19, 16, 24), min_chapter=1),
    BookSpec('Wis', 'Wisdom of Solomon', 'Wis', 70, 'Apocrypha', (16, 24, 19, 20, 23, 25, 30, 21, 18, 21, 26, 27, 19, 31, 19, 29, 21, 25, 22)),
    BookSpec('Sir', 'Sirach', 'Sir', 71, 'Apocrypha', (30, 18, 31, 31, 15, 37, 36, 19, 18, 31, 34, 18, 26, 27, 20, 30, 32, 33, 30, 32, 28, 27, 27, 34, 26, 29, 30, 26, 28, 25, 31, 24, 33, 31, 26, 31, 31, 34, 35, 30, 24, 25, 33, 23, 26, 20, 25, 25, 16, 29, 30)),
    BookSpec('Bar', 'Baruch', 'Bar', 72, 'Apocrypha', (22, 35, 37, 37, 9)),
    BookSpec('EpJer', 'Letter of Jeremiah', 'Ep Jer', 73, 'Apocrypha', (73,), is_single_chapter=True),
    BookSpec(
        'PrAzar',
        'Prayer of Azariah and the Song of the Three Jews',
        'Pr Azar',
        74,
        'Apocrypha',
        (68,),
        is_single_chapter=True,
    ),
    BookSpec('Sus', 'Susanna', 'Sus', 75, 'Apocrypha', (64,), is_single_chapter=True),
    BookSpec('Bel', 'Bel and the Dragon', 'Bel', 76, 'Apocrypha', (42,), is_single_chapter=True),
    BookSpec('1Macc', '1 Maccabees', '1 Macc', 77, 'Apocrypha', (64, 70, 60, 61, 68, 63, 50, 32, 73, 89, 74, 53, 53, 49, 41, 24)),
    BookSpec('2Macc', '2 Maccabees', '2 Macc', 78, 'Apocrypha', (36, 32, 40, 50, 27, 31, 42, 36, 29, 38, 38, 45, 26, 46, 39)),
    BookSpec('1Esd', '1 Esdras', '1 Esd', 79, 'Apocrypha', (58, 30, 24, 63, 73, 34, 15, 96, 55)),
    BookSpec('PrMan', 'Prayer of Manasseh', 'Pr Man', 80, 'Apocrypha', (15,), is_single_chapter=True),
    BookSpec('2Esd', '2 Esdras', '2 Esd', 81, 'Apocrypha', (40, 48, 36, 52, 56, 59, 140, 63, 47, 59, 46, 51, 58, 48, 63, 78)),
    BookSpec('3Macc', '3 Maccabees', '3 Macc', 82, 'Apocrypha', (29, 33, 30, 21, 51, 41, 23)),
    BookSpec('4Macc', '4 Maccabees', '4 Macc', 83, 'Apocrypha', (35, 24, 21, 26, 38, 35, 23, 29, 32, 21, 27, 19, 27, 20, 32, 25, 24, 24)),
    BookSpec('Ps151', 'Psalm 151', 'Ps 151', 84, 'Apocrypha', (7,), is_single_chapter=True),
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
                'chapter_verses': list(spec.chapter_verses),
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
_CONTINUATION_PROSE_FOLLOW_RE = re.compile(
    r'^\s+(?:reasons?|people|persons?|men|women|children|scholars?|authors?|commentators?|'
    r'ways?|times?|years?|yrs?|months?|weeks?|days?|hours?|hrs?|minutes?|mins?|seconds?|secs?|'
    r'pages?|pp?\.?|vols?\.?|nos?\.?|ed\.?|edition|items?|things?|verses?|chapters?|books?|'
    r'examples?|cases?|points?|percent|pct|ratio|odds|dollars?|cents?|miles?|km|kg|mg|cm|mm|ml|'
    r'million|billion|thousand|hundred)\b',
    re.I,
)
_EXPLICIT_CHAPTER_PREFIX_RE = re.compile(
    r'^(?:chapters?\s+|chaps?\.?\s*|chs?\.?\s*)',
    re.I,
)
_CHAPTER_PREFIX_RE = re.compile(
    r'^(?:chapters?\s+|chaps?\.\s*|chaps?(?=\s+\d|\s+[IVXLCDM])|chs?\.\s*|chs?(?=\s+\d|\s+[IVXLCDM]))\s*',
    re.I,
)
_VERSE_PREFIX_RE = re.compile(
    r'^(?:verses?\s+|vv\.\s*|vv(?=\s+\d)|v\.\s*|v(?=\s+\d))\s*',
    re.I,
)
_NUM_OR_ROMAN_RE = re.compile(r'^(?:(\d{1,3})(?!\d)|([IVXLCDMivxlcdm]{1,10})(?![A-Za-z0-9]))')
_VERSE_PART_RE = re.compile(r'^([a-d])(?![A-Za-z0-9])', re.I)
_OPEN_ENDED_RE = re.compile(r'^\s*(ff?\.?)(?![A-Za-z0-9])', re.I)
_RANGE_DASH_RE = re.compile(r'^\s*[-–—−]\s*')
_HEADING_BOOK_CUE_RE = re.compile(
    r'(?:(?:book|gospel|epistle|letter|prophecy|commentary|notes|studies|lectures|sermons|homilies)\s+(?:of|to|on|according\s+to)\s+(?:the\s+)?|according\s+to\s+)$',
    re.I,
)
_BOOK_ANCHOR_PRE_DISQUALIFY_RE = re.compile(
    r'(?:ancient|early|modern|classical|pagan|imperial|roman|greek)\s+$',
    re.I,
)
_BOOK_ANCHOR_GENTILIC_LEFT_RE = re.compile(
    r'(?:^|\s)(?:the|among|against|toward|with|for)\s+$',
    re.I,
)
_BOOK_ANCHOR_GENTILIC_RIGHT_RE = re.compile(
    r'^\s+(?:empire|imperial|republic|army|armies|legion|legions|law|laws|citizens?|citizenship|'
    r'rulers?|emperors?|provinces?|soldiers?|world|customs?|society|history|politics?|'
    r'in\s+(?:the|their|this|rome|greece|palestine|asia)|'
    r'and\s+(?:their|other|the\s+(?:greeks|jews|gentiles|christians|barbar)|'
    r'greeks|jews|gentiles|christians))\b',
    re.I,
)
_CONTEXT_MARKER_RE = re.compile(
    r'(?<![A-Za-z0-9_])(?:'
    r'(?P<ch>chapters?\s+|chaps?\.\s*|chaps?(?=\s+\d|\s+[IVXLCDM])|chs?\.\s*|chs?(?=\s+\d|\s+[IVXLCDM]))'
    r'|(?P<v>verses?\s+|vv\.\s*|vv(?=\s+\d)|v\.\s*|v(?=\s+\d))'
    r')',
    re.I,
)
_CONTEXT_PRE_DISQUALIFY_RE = re.compile(
    r'(?:vol\.?|ed\.?|rev\.?|no\.?|art\.?|sec\.?|§)\s+$',
    re.I,
)
_CONTEXT_TRAILING_QUALIFIER_RE = re.compile(
    r'^\s+(?:of|in|from)\s+(?:the\s+|this\s+|that\s+|our\s+|my\s+|his\s+|her\s+|their\s+|a\s+|an\s+)?'
    r'(?:'
    r'poem|stanza|canto|sonnet|hymn|ode|song|ballad|'
    r'book|volume|vol\.?|monograph|study|thesis|dissertation|work|treatise|essay|paper|article|report|guide|manual|'
    r'novel|story|play|act|scene|drama|dialogue|speech|sermon|homily|letter|epistle|'
    r'section|sec\.?|part|division|appendix|preface|introduction|prologue|epilogue|footnote|note|'
    r'code|statute|constitution|charter|bylaws?|rule|canon|decree|edict|law|'
    r'chapters?|chaps?\.?|chs?\.?'
    r')\b',
    re.I,
)
_CONTEXT_PREP_FOLLOW_RE = re.compile(r'^\s+(?:of|in|from)\s+(?:the\s+)?', re.I)
_CONTEXT_AND_NEXT_RE = re.compile(r'^\s*(?:,\s*and|and)\s+(?=\d)', re.I)
_CONTEXT_AND_CHAPTER_RE = re.compile(
    r'^\s*(?:,\s*and|and)\s+(?=(?:\d|[IVXLCDM]+(?![A-Za-z0-9])))',
    re.I,
)


@dataclass(frozen=True)
class ScriptureReference:
    """Normalized explicit or contextual Scripture reference span using English versification."""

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
    inferred_from_ref: str | None = None
    inferred_from_block_id: str | None = None
    inferred_from_heading: str | None = None
    inferred_chain_block_ids: tuple[str, ...] = ()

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
            **({'inferred_from_ref': self.inferred_from_ref} if self.inferred_from_ref is not None else {}),
            **({'inferred_from_block_id': self.inferred_from_block_id} if self.inferred_from_block_id is not None else {}),
            **({'inferred_from_heading': self.inferred_from_heading} if self.inferred_from_heading is not None else {}),
        }


@dataclass(frozen=True)
class ScriptureContextAnchor:
    """Preceding unambiguous book/chapter anchor within a section or reading unit."""

    book_code: str
    chapter: int | None
    ref_label: str
    block_id: str | None = None
    heading_text: str | None = None
    ancestor_block_ids: tuple[str, ...] = ()


def _merge_anchor_chain(anchor: ScriptureContextAnchor) -> tuple[str, ...]:
    """Return deduplicated upstream dependency block IDs anchored by ``anchor``."""
    chain: list[str] = []
    for bid in anchor.ancestor_block_ids:
        if bid and bid not in chain:
            chain.append(bid)
    if anchor.block_id and anchor.block_id not in chain:
        chain.append(anchor.block_id)
    return tuple(chain)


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
    # Period separator must not consume a numbered book starting the next sentence
    # (e.g., "See Gen 1. 1 John 4:8 also uses this image.").
    if sep == '.' and _BOOK_RE.match(text, idx):
        return None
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
        ps151_max = BOOKS_BY_CODE['Ps151'].chapter_verses[0]
        if sv is not None and (sv < 1 or sv > ps151_max):
            return False
        if ev is not None and (ev < 1 or ev > ps151_max):
            return False
        if sv is not None and ev is not None and ev < sv:
            return False
        return True
    if sc < spec.min_chapter or sc > spec.max_chapter:
        return False
    if ec < spec.min_chapter or ec > spec.max_chapter or ec < sc:
        return False
    if sv is not None:
        max_sv = spec.max_verse_for_chapter(sc)
        if max_sv is None or sv < 1 or sv > max_sv:
            return False
    if ev is not None:
        max_ev = spec.max_verse_for_chapter(ec)
        if max_ev is None or ev < 1 or ev > max_ev:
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
    used_roman_chapter: bool = False
    had_v_prefix: bool = False


def _parse_single_item(
    text: str,
    pos: int,
    spec: BookSpec,
    *,
    active_chapter: int | None,
    verse_mode: bool,
    is_continuation: bool,
    separator: str,
    prior_roman_chapter: bool = False,
    allow_compact_chapter: bool = True,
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
            ch_re = _EXPLICIT_CHAPTER_PREFIX_RE if allow_compact_chapter else _CHAPTER_PREFIX_RE
            cm = ch_re.match(text[cur:])
            if cm:
                cur += len(cm.group(0))
                had_ch_prefix = True
    else:
        skip_single_v_for_roman = (
            separator == ';'
            and not spec.is_single_chapter
            and prior_roman_chapter
            and text[cur:cur + 2].lower() == 'v.'
        )
        if not skip_single_v_for_roman:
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
    # val1 is already a verse (single-chapter book or verse-mode / explicit-v. continuation).
    first_vpart = ''
    pm1 = _VERSE_PART_RE.match(text[after1:])
    if pm1 and (
        (spec.is_single_chapter and not had_ch_prefix)
        or (is_continuation and ((verse_mode and separator == ',') or had_v_prefix))
    ):
        first_vpart = pm1.group(1).lower()
        after1 += len(pm1.group(1))

    # Check for chapter:verse separator after val1 (only if val1 had no verse part and no explicit v./verse prefix).
    sep_verse = None if (first_vpart or had_v_prefix) else _parse_sep_and_verse(text, after1)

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
                        e_vpart = pm2.group(1).lower() if pm2 else ''
                        if pm2:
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
                            pm2 = _VERSE_PART_RE.match(text[cur_end:])
                            e_vpart = pm2.group(1).lower() if pm2 else ''
                            if pm2:
                                cur_end += len(pm2.group(1))
            next_chapter = 1
            next_verse_mode = True
        elif is_continuation and active_chapter is not None and ((verse_mode and separator == ',') or had_v_prefix):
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
                        allow_cross_ch_colon = (
                            not spec.is_single_chapter
                            and (not had_v_prefix or (after2 < n and text[after2] == ':'))
                        )
                        sep2 = _parse_sep_and_verse(text, after2) if allow_cross_ch_colon else None
                        if sep2 is not None:
                            # Continuation like `8, vv. 31-9:2` or `8:1, 4-9:2` -> cross-chapter range.
                            ec = val2
                            ev, cur_end, e_vpart = sep2
                            explicit_verse_sep = True
                        elif val2 >= sv:
                            ev = val2
                            cur_end = after2
                            pm2 = _VERSE_PART_RE.match(text[cur_end:])
                            e_vpart = pm2.group(1).lower() if pm2 else ''
                            if pm2:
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
            used_roman_chapter=is_roman1,
            had_v_prefix=had_v_prefix,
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
        used_roman = first_span.used_roman_chapter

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
                prior_roman_chapter=used_roman,
            )
            if cont is None:
                break
            cont_span, active_chapter, verse_mode = cont
            used_roman = used_roman or cont_span.used_roman_chapter
            if (
                len(spans) == 1
                and sep_char == ','
                and cont_span.had_v_prefix
                and not spec.is_single_chapter
                and spans[0].start_verse is None
                and spans[0].start_chapter == spans[0].end_chapter
                and not spans[0].open_ended
            ):
                spans = [cont_span]
            else:
                spans.append(cont_span)
            span_end = cont_span.end_pos

        full_raw = text[book_start:span_end]
        for sp in spans:
            results.append(
                _build_ref_from_span(
                    spec,
                    sp,
                    raw_text=full_raw,
                    char_start=book_start,
                    char_end=span_end,
                    resolution_kind='explicit',
                )
            )
        pos = span_end

    return results


def _build_ref_from_span(
    spec: BookSpec,
    sp: _ParsedSpan,
    *,
    raw_text: str,
    char_start: int,
    char_end: int,
    resolution_kind: str,
    inferred_from_ref: str | None = None,
    inferred_from_block_id: str | None = None,
    inferred_from_heading: str | None = None,
    inferred_chain_block_ids: tuple[str, ...] = (),
) -> ScriptureReference:
    eff_spec = spec
    eff_sc = sp.start_chapter
    eff_ec = sp.end_chapter
    if spec.code == 'Ps' and eff_sc == 151 and eff_ec == 151:
        eff_spec = BOOKS_BY_CODE['Ps151']
        eff_sc = 1
        eff_ec = 1
    s_key, e_key = make_range_keys(eff_sc, sp.start_verse, eff_ec, sp.end_verse)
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
    return ScriptureReference(
        raw_text=raw_text,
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
        resolution_kind=resolution_kind,
        versification=VERSIFICATION,
        char_start=char_start,
        char_end=char_end,
        inferred_from_ref=inferred_from_ref,
        inferred_from_block_id=inferred_from_block_id,
        inferred_from_heading=inferred_from_heading,
        inferred_chain_block_ids=inferred_chain_block_ids,
    )


def _overlaps_spans(pos: int, covered: Sequence[tuple[int, int]]) -> bool:
    return any(start <= pos < end for start, end in covered)


def _extract_book_heading_anchors(
    text: str,
    covered_spans: Sequence[tuple[int, int]],
) -> list[tuple[int, int, str]]:
    """Return ``(char_start, char_end, book_code)`` for unambiguous book-only heading cues."""
    anchors: list[tuple[int, int, str]] = []
    pos = 0
    n = len(text)
    while pos < n:
        match = _BOOK_RE.search(text, pos)
        if not match:
            break
        b_start, b_end = match.start(), match.end()
        if _overlaps_spans(b_start, covered_spans) or _has_bad_left_boundary(text, b_start):
            pos = b_start + 1
            continue
        raw_book = match.group('book')
        lookup_key = re.sub(r'\s+', ' ', raw_book).replace('.', '').strip().upper()
        meta = _ALIAS_LOOKUP.get(lookup_key)
        if meta is None:
            pos = b_end
            continue
        book_code, tier, _req_period = meta
        left_ctx = text[max(0, b_start - 48):b_start]
        right_ctx = text[b_end:min(n, b_end + 48)]
        has_book_cue = bool(_HEADING_BOOK_CUE_RE.search(left_ctx))
        if tier == _TIER_PERIOD_VERSE:
            pos = b_end
            continue
        if tier == _TIER_CONTEXT:
            if not has_book_cue:
                pos = b_end
                continue
        else:
            if _BOOK_ANCHOR_PRE_DISQUALIFY_RE.search(left_ctx):
                pos = b_end
                continue
            if not has_book_cue and (
                _BOOK_ANCHOR_GENTILIC_LEFT_RE.search(left_ctx)
                or _BOOK_ANCHOR_GENTILIC_RIGHT_RE.search(right_ctx)
            ):
                pos = b_end
                continue
        anchors.append((b_start, b_end, book_code))
        pos = b_end
    if len({a[2] for a in anchors}) != 1:
        return []
    return anchors


def _contextual_disqualifier_skip_end(
    text: str,
    pos: int,
    anchor_book_code: str,
) -> tuple[bool, int | None]:
    """Return ``(disqualified, skip_until_pos)`` for trailing non-biblical qualifiers."""
    qm = _CONTEXT_TRAILING_QUALIFIER_RE.match(text[pos:])
    if qm:
        skip_end = pos + len(qm.group(0))
        if re.search(r'(?:chapters?|chaps?\.?|chs?\.?)$', qm.group(0), re.I):
            num_m = re.match(r'\s+(?:\d{1,3}|[IVXLCDMivxlcdm]{1,10})\b', text[skip_end:])
            if num_m:
                return True, skip_end + len(num_m.group(0))
        return True, None
    pm = _CONTEXT_PREP_FOLLOW_RE.match(text[pos:])
    if pm:
        after_prep = pos + len(pm.group(0))
        bm = _BOOK_RE.match(text, after_prep)
        if bm:
            raw_book = bm.group('book')
            lookup_key = re.sub(r'\s+', ' ', raw_book).replace('.', '').strip().upper()
            meta = _ALIAS_LOOKUP.get(lookup_key)
            if meta is not None and meta[0] != anchor_book_code:
                return True, None
    return False, None


def _parse_contextual_phrase(
    text: str,
    m_start: int,
    *,
    is_chapter_marker: bool,
    anchor: ScriptureContextAnchor,
) -> tuple[list[_ParsedSpan], int] | None:
    spec = BOOKS_BY_CODE.get(anchor.book_code)
    if spec is None:
        return None
    if _has_bad_left_boundary(text, m_start):
        return None
    left_ctx = text[max(0, m_start - 16):m_start]
    if _CONTEXT_PRE_DISQUALIFY_RE.search(left_ctx):
        return None

    n = len(text)
    if is_chapter_marker:
        if spec.is_single_chapter:
            return None
        first = _parse_single_item(
            text,
            m_start,
            spec,
            active_chapter=None,
            verse_mode=False,
            is_continuation=False,
            separator='',
            allow_compact_chapter=False,
        )
        if first is None:
            return None
        first_span, active_chapter, verse_mode = first
        disq, skip_end = _contextual_disqualifier_skip_end(text, first_span.end_pos, anchor.book_code)
        if disq:
            return ([], skip_end) if skip_end is not None else None
        if not first_span.explicit_verse_sep and _CONTINUATION_PROSE_FOLLOW_RE.match(text[first_span.end_pos:]):
            return None
        spans: list[_ParsedSpan] = [first_span]
        span_end = first_span.end_pos
        used_roman = first_span.used_roman_chapter
        while span_end < n:
            sep_m = re.match(r'^([,;])\s*', text[span_end:])
            if sep_m:
                sep_char = sep_m.group(1)
                next_start = span_end + len(sep_m.group(0))
                if next_start < n and not _starts_with_book_alias(text, next_start):
                    if not (_CONTEXT_MARKER_RE.match(text, next_start) and not _VERSE_PREFIX_RE.match(text[next_start:])):
                        cont = _parse_single_item(
                            text,
                            next_start,
                            spec,
                            active_chapter=active_chapter,
                            verse_mode=verse_mode,
                            is_continuation=True,
                            separator=sep_char,
                            prior_roman_chapter=used_roman,
                            allow_compact_chapter=False,
                        )
                        if cont is not None:
                            cont_span, active_chapter, verse_mode = cont
                            c_disq, c_skip = _contextual_disqualifier_skip_end(
                                text, cont_span.end_pos, anchor.book_code
                            )
                            if c_disq:
                                return ([], c_skip) if c_skip is not None else None
                            used_roman = used_roman or cont_span.used_roman_chapter
                            if (
                                len(spans) == 1
                                and sep_char == ','
                                and cont_span.had_v_prefix
                                and spans[0].start_verse is None
                                and spans[0].start_chapter == spans[0].end_chapter
                                and not spans[0].open_ended
                            ):
                                spans = [cont_span]
                            else:
                                spans.append(cont_span)
                            span_end = cont_span.end_pos
                            continue
                if sep_char == ',':
                    and_m = _CONTEXT_AND_CHAPTER_RE.match(text[span_end:])
                    if and_m:
                        next_start = span_end + len(and_m.group(0))
                        if next_start < n and not _starts_with_book_alias(text, next_start):
                            cont = _parse_single_item(
                                text,
                                next_start,
                                spec,
                                active_chapter=active_chapter,
                                verse_mode=verse_mode,
                                is_continuation=True,
                                separator=',',
                                prior_roman_chapter=used_roman,
                                allow_compact_chapter=False,
                            )
                            if cont is not None:
                                cont_span, active_chapter, verse_mode = cont
                                c_disq, c_skip = _contextual_disqualifier_skip_end(
                                    text, cont_span.end_pos, anchor.book_code
                                )
                                if c_disq:
                                    return ([], c_skip) if c_skip is not None else None
                                used_roman = used_roman or cont_span.used_roman_chapter
                                spans.append(cont_span)
                                span_end = cont_span.end_pos
                                continue
                break
            and_m = _CONTEXT_AND_CHAPTER_RE.match(text[span_end:])
            if and_m:
                next_start = span_end + len(and_m.group(0))
                if next_start < n and not _starts_with_book_alias(text, next_start):
                    cont = _parse_single_item(
                        text,
                        next_start,
                        spec,
                        active_chapter=active_chapter,
                        verse_mode=verse_mode,
                        is_continuation=True,
                        separator=',',
                        prior_roman_chapter=used_roman,
                        allow_compact_chapter=False,
                    )
                    if cont is not None:
                        cont_span, active_chapter, verse_mode = cont
                        c_disq, c_skip = _contextual_disqualifier_skip_end(
                            text, cont_span.end_pos, anchor.book_code
                        )
                        if c_disq:
                            return ([], c_skip) if c_skip is not None else None
                        used_roman = used_roman or cont_span.used_roman_chapter
                        spans.append(cont_span)
                        span_end = cont_span.end_pos
                        continue
            break
        return spans, span_end

    # Verse-only contextual marker (`v.`, `vv.`, `verse`, `verses`).
    if anchor.chapter is None:
        return None
    first = _parse_single_item(
        text,
        m_start,
        spec,
        active_chapter=anchor.chapter,
        verse_mode=True,
        is_continuation=True,
        separator=',',
    )
    if first is None:
        return None
    first_span, active_chapter, verse_mode = first
    if first_span.start_verse is None:
        return None
    disq, skip_end = _contextual_disqualifier_skip_end(text, first_span.end_pos, anchor.book_code)
    if disq:
        return ([], skip_end) if skip_end is not None else None
    if _CONTINUATION_PROSE_FOLLOW_RE.match(text[first_span.end_pos:]):
        return None
    spans = [first_span]
    span_end = first_span.end_pos
    while span_end < n:
        sep_m = re.match(r'^([,;])\s*', text[span_end:])
        if sep_m:
            sep_char = sep_m.group(1)
            next_start = span_end + len(sep_m.group(0))
            if next_start < n and not _starts_with_book_alias(text, next_start):
                if _CONTEXT_MARKER_RE.match(text, next_start) and not _VERSE_PREFIX_RE.match(text[next_start:]):
                    break
                cont = _parse_single_item(
                    text,
                    next_start,
                    spec,
                    active_chapter=active_chapter,
                    verse_mode=True,
                    is_continuation=True,
                    separator=',',
                )
                if cont is not None:
                    cont_span, active_chapter, verse_mode = cont
                    if cont_span.start_verse is not None and not _CONTINUATION_PROSE_FOLLOW_RE.match(text[cont_span.end_pos:]):
                        c_disq, c_skip = _contextual_disqualifier_skip_end(
                            text, cont_span.end_pos, anchor.book_code
                        )
                        if c_disq:
                            return ([], c_skip) if c_skip is not None else None
                        spans.append(cont_span)
                        span_end = cont_span.end_pos
                        continue
            # Also support ", and <verse>" at the tail of a comma list.
            if sep_char == ',':
                and_m = _CONTEXT_AND_NEXT_RE.match(text[span_end:])
                if and_m:
                    next_start = span_end + len(and_m.group(0))
                    if next_start < n and not _starts_with_book_alias(text, next_start):
                        cont = _parse_single_item(
                            text,
                            next_start,
                            spec,
                            active_chapter=active_chapter,
                            verse_mode=True,
                            is_continuation=True,
                            separator=',',
                        )
                        if cont is not None:
                            cont_span, active_chapter, verse_mode = cont
                            if cont_span.start_verse is not None and not _CONTINUATION_PROSE_FOLLOW_RE.match(text[cont_span.end_pos:]):
                                c_disq, c_skip = _contextual_disqualifier_skip_end(
                                    text, cont_span.end_pos, anchor.book_code
                                )
                                if c_disq:
                                    return ([], c_skip) if c_skip is not None else None
                                spans.append(cont_span)
                                span_end = cont_span.end_pos
                                continue
            break
        and_m = _CONTEXT_AND_NEXT_RE.match(text[span_end:])
        if and_m:
            next_start = span_end + len(and_m.group(0))
            if next_start < n and not _starts_with_book_alias(text, next_start):
                cont = _parse_single_item(
                    text,
                    next_start,
                    spec,
                    active_chapter=active_chapter,
                    verse_mode=True,
                    is_continuation=True,
                    separator=',',
                )
                if cont is not None:
                    cont_span, active_chapter, verse_mode = cont
                    if cont_span.start_verse is not None and not _CONTINUATION_PROSE_FOLLOW_RE.match(text[cont_span.end_pos:]):
                        c_disq, c_skip = _contextual_disqualifier_skip_end(
                            text, cont_span.end_pos, anchor.book_code
                        )
                        if c_disq:
                            return ([], c_skip) if c_skip is not None else None
                        spans.append(cont_span)
                        span_end = cont_span.end_pos
                        continue
        break
    return spans, span_end


def _anchor_chapter_from_ref(ref: ScriptureReference) -> int | None:
    if ref.start_chapter == ref.end_chapter:
        return ref.end_chapter
    spec = BOOKS_BY_CODE.get(ref.book_code)
    if spec is not None and spec.is_single_chapter:
        return 1
    return None


def extract_block_scripture_references(
    text: str,
    *,
    source_kind: str = 'paragraph',
    anchor: ScriptureContextAnchor | None = None,
    block_id: str | None = None,
    current_heading: str | None = None,
) -> tuple[list[ScriptureReference], ScriptureContextAnchor | None]:
    """Extract explicit and contextual ``inferred`` Scripture references from one block.

    Explicit references always retain ``resolution_kind='explicit'`` and update
    the active context anchor. Contextual references (``v. 25``, ``vv. 19-31``,
    ``verse 12``, ``verses 4-8``, ``ch. 5``, ``chap. 8:1-4``) resolve from the
    nearest preceding unambiguous anchor and carry ``resolution_kind='inferred'``
    with explicit ``inferred_from_*`` provenance.
    """
    if not isinstance(text, str) or not text.strip():
        return [], anchor

    explicit_refs = extract_scripture_references(text, source_kind=source_kind)
    explicit_spans = sorted({(r.char_start, r.char_end) for r in explicit_refs})
    explicit_by_start: dict[int, list[ScriptureReference]] = {}
    for ref in explicit_refs:
        explicit_by_start.setdefault(ref.char_start, []).append(ref)

    heading_label = (
        text.strip()
        if source_kind == 'heading'
        else (current_heading.strip() if isinstance(current_heading, str) and current_heading.strip() else None)
    )

    events: list[tuple[int, int, str, Any]] = []
    for start_pos, group in explicit_by_start.items():
        events.append((start_pos, 0, 'explicit', group))

    if source_kind == 'heading':
        for b_start, b_end, book_code in _extract_book_heading_anchors(text, explicit_spans):
            events.append((b_start, 1, 'book_heading', (b_end, book_code)))

    for m in _CONTEXT_MARKER_RE.finditer(text):
        m_start = m.start()
        if _overlaps_spans(m_start, explicit_spans):
            continue
        events.append((m_start, 2, 'context', bool(m.group('ch'))))

    events.sort(key=lambda item: (item[0], item[1]))

    results: list[ScriptureReference] = []
    cur_anchor = anchor
    consumed_until = -1
    heading_explicit_targets: set[tuple[str, int | None]] = set()
    heading_book_targets: set[str] = set()
    heading_ctx_ch_targets: set[tuple[str, int | None]] = set()

    for pos, _prio, kind, payload in events:
        if pos < consumed_until:
            continue
        if kind == 'explicit':
            group = payload
            for ref in group:
                results.append(ref)
                ch_target = _anchor_chapter_from_ref(ref)
                if source_kind == 'heading':
                    heading_explicit_targets.add((ref.book_code, ch_target))
                cur_anchor = ScriptureContextAnchor(
                    book_code=ref.book_code,
                    chapter=ch_target,
                    ref_label=ref.normalized_ref,
                    block_id=block_id,
                    heading_text=heading_label,
                    ancestor_block_ids=(),
                )
                consumed_until = max(consumed_until, ref.char_end)
        elif kind == 'book_heading':
            b_end, book_code = payload
            spec = BOOKS_BY_CODE[book_code]
            if source_kind == 'heading':
                heading_book_targets.add(book_code)
            cur_anchor = ScriptureContextAnchor(
                book_code=book_code,
                chapter=1 if spec.is_single_chapter else None,
                ref_label=spec.sbl_abbr,
                block_id=block_id,
                heading_text=heading_label,
                ancestor_block_ids=(),
            )
            consumed_until = max(consumed_until, b_end)
        elif kind == 'context':
            if cur_anchor is None:
                continue
            is_ch = bool(payload)
            parsed = _parse_contextual_phrase(
                text,
                pos,
                is_chapter_marker=is_ch,
                anchor=cur_anchor,
            )
            if parsed is None:
                continue
            spans, span_end = parsed
            if not spans:
                consumed_until = max(consumed_until, span_end)
                continue
            spec = BOOKS_BY_CODE[cur_anchor.book_code]
            raw_phrase = text[pos:span_end]
            dep_chain = _merge_anchor_chain(cur_anchor)
            last_inferred: ScriptureReference | None = None
            for sp in spans:
                ref = _build_ref_from_span(
                    spec,
                    sp,
                    raw_text=raw_phrase,
                    char_start=pos,
                    char_end=span_end,
                    resolution_kind='inferred',
                    inferred_from_ref=cur_anchor.ref_label,
                    inferred_from_block_id=cur_anchor.block_id,
                    inferred_from_heading=cur_anchor.heading_text,
                    inferred_chain_block_ids=dep_chain,
                )
                results.append(ref)
                if source_kind == 'heading' and is_ch:
                    heading_ctx_ch_targets.add((ref.book_code, _anchor_chapter_from_ref(ref)))
                last_inferred = ref
            consumed_until = span_end
            if is_ch and last_inferred is not None:
                cur_anchor = ScriptureContextAnchor(
                    book_code=last_inferred.book_code,
                    chapter=_anchor_chapter_from_ref(last_inferred),
                    ref_label=last_inferred.normalized_ref,
                    block_id=block_id,
                    heading_text=cur_anchor.heading_text or heading_label,
                    ancestor_block_ids=dep_chain,
                )

    if source_kind == 'heading':
        explicit_books = {bc for bc, _ch in heading_explicit_targets}
        ctx_ch_books = {bc for bc, _ch in heading_ctx_ch_targets}
        all_heading_books = explicit_books | heading_book_targets | ctx_ch_books
        combined_ch_targets = heading_explicit_targets | heading_ctx_ch_targets
        if len(all_heading_books) > 1 or len(combined_ch_targets) > 1:
            cur_anchor = None

    return results, cur_anchor


def validate_resolution_kind_filter(resolution_kind: str | None) -> str:
    """Validate and normalize ``resolution_kind`` filter (``'all'``, ``'explicit'``, or ``'inferred'``)."""
    if resolution_kind is None:
        return 'all'
    if not isinstance(resolution_kind, str):
        raise ValueError("Resolution kind must be 'all', 'explicit', or 'inferred'.")
    cleaned = resolution_kind.strip().lower()
    if not cleaned:
        return 'all'
    if cleaned not in ('all', 'explicit', 'inferred'):
        raise ValueError("Resolution kind must be 'all', 'explicit', or 'inferred'.")
    return cleaned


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
