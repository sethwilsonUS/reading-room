"""Extensible data-driven citation style profiles for style-check notes (ADR 0010, ADR 0021).

Each citation style lives as a self-contained JSON data profile under
``src/book_library/citation_styles/profiles/<style_id>.json``. Adding another
citation style (such as Turabian or SBL) requires only adding a new JSON data
profile—no new Python interface, UI component, or citation formatter is needed.
Style-check findings produced from these profiles are always reviewable notes,
never silent rewrites.
"""
from __future__ import annotations

from dataclasses import dataclass
import errno
from functools import lru_cache
from importlib import resources
import json
import os
from pathlib import Path
import re
import stat
from typing import Any
from urllib.parse import urlsplit

_STYLE_ID_RE = re.compile(r'^[a-z][a-z0-9_]{1,47}$')
_RULE_ID_RE = re.compile(r'^[a-z][a-z0-9_-]{1,63}$')
_MAX_PROFILE_BYTES = 256 * 1024
_MAX_JSON_DEPTH = 32
_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)
_NONBLOCK = getattr(os, 'O_NONBLOCK', 0)


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f'Citation style profile contains unsupported JSON constant {token!r}.')


def _check_depth_and_utf8(value: Any, label: str, *, max_depth: int = _MAX_JSON_DEPTH) -> None:
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        current, depth = stack.pop()
        if depth > max_depth:
            raise ValueError(f'{label} exceeds maximum JSON nesting depth ({max_depth}).')
        if isinstance(current, str):
            try:
                current.encode('utf-8')
            except UnicodeEncodeError as exc:
                raise ValueError(f'{label} contains invalid Unicode.') from exc
        elif isinstance(current, dict):
            next_depth = depth + 1
            for k, v in current.items():
                stack.append((k, next_depth))
                stack.append((v, next_depth))
        elif isinstance(current, list):
            next_depth = depth + 1
            for item in current:
                stack.append((item, next_depth))


def _require_str(raw: Any, field: str, *, max_len: int = 2000, allow_multiline: bool = False) -> str:
    if not isinstance(raw, str):
        raise ValueError(f'Citation style profile field {field!r} must be a non-empty string.')
    if allow_multiline:
        normalized = raw.replace('\r\n', '\n').replace('\r', '\n')
        if any((ord(ch) < 32 and ch not in ('\n', '\t')) or ord(ch) == 127 for ch in normalized):
            raise ValueError(f'Citation style profile field {field!r} contains control characters.')
        cleaned = normalized.strip()
    else:
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
            raise ValueError(f'Citation style profile field {field!r} contains control characters.')
        cleaned = raw.strip()
    if not cleaned or len(cleaned) > max_len:
        raise ValueError(
            f'Citation style profile field {field!r} must be 1–{max_len} characters.'
        )
    return cleaned


def _require_https_url(raw: Any, field: str) -> str:
    value = _require_str(raw, field, max_len=500)
    parts = urlsplit(value)
    if parts.scheme != 'https' or not parts.netloc:
        raise ValueError(f'Citation style profile field {field!r} must be an https:// URL.')
    return value


@dataclass(frozen=True)
class OfficialRuleLink:
    title: str
    url: str
    description: str

    def to_public_dict(self) -> dict[str, str]:
        return {
            'title': self.title,
            'url': self.url,
            'description': self.description,
        }


@dataclass(frozen=True)
class StyleGuidanceRule:
    rule_id: str
    title: str
    guidance: str
    severity: str
    rule_url: str | None = None

    def to_public_dict(self) -> dict[str, Any]:
        return {
            'rule_id': self.rule_id,
            'title': self.title,
            'guidance': self.guidance,
            'severity': self.severity,
            'rule_url': self.rule_url,
        }


@dataclass(frozen=True)
class SyntheticStyleExample:
    example_id: str
    label: str
    input_sample: str
    expected_note_focus: str
    rule_id: str

    def to_public_dict(self) -> dict[str, str]:
        return {
            'example_id': self.example_id,
            'label': self.label,
            'input_sample': self.input_sample,
            'expected_note_focus': self.expected_note_focus,
            'rule_id': self.rule_id,
        }


@dataclass(frozen=True)
class CitationStyleProfile:
    schema_version: int
    id: str
    name: str
    short_name: str
    edition: str
    system: str
    description: str
    profile_version: str
    official_rule_links: tuple[OfficialRuleLink, ...]
    style_check_guidance: tuple[StyleGuidanceRule, ...]
    prompt_guidance_summary: str
    synthetic_test_examples: tuple[SyntheticStyleExample, ...]

    def rule_by_id(self, rule_id: str) -> StyleGuidanceRule | None:
        cleaned = (rule_id or '').strip()
        for rule in self.style_check_guidance:
            if rule.rule_id == cleaned:
                return rule
        return None

    def format_prompt_block(self) -> str:
        """Render concise, deterministic style-check guidance for an in-app proofreading prompt."""
        lines = [
            f'Citation style profile: {self.name} (id={self.id}, version={self.profile_version}).',
            self.prompt_guidance_summary,
            'Rules to check (emit reviewable notes only; NEVER silent rewrites):',
        ]
        for rule in self.style_check_guidance:
            lines.append(f'- [{rule.rule_id}] {rule.title}: {rule.guidance}')
        return '\n'.join(lines)

    def to_option_dict(self) -> dict[str, str]:
        return {
            'id': self.id,
            'label': self.name,
            'description': self.description,
        }

    def to_public_dict(self) -> dict[str, Any]:
        return {
            'schema_version': self.schema_version,
            'id': self.id,
            'name': self.name,
            'short_name': self.short_name,
            'edition': self.edition,
            'system': self.system,
            'description': self.description,
            'profile_version': self.profile_version,
            'official_rule_links': [link.to_public_dict() for link in self.official_rule_links],
            'style_check_guidance': [rule.to_public_dict() for rule in self.style_check_guidance],
            'rule_count': len(self.style_check_guidance),
            'reviewable_notes_only': True,
        }


def parse_citation_style_profile(raw: Any, *, expected_id: str | None = None) -> CitationStyleProfile:
    """Validate and construct a CitationStyleProfile strictly from parsed JSON."""
    _check_depth_and_utf8(raw, 'Citation style profile')
    if not isinstance(raw, dict):
        raise ValueError('Citation style profile must be a JSON object.')
    schema_version = raw.get('schema_version')
    if type(schema_version) is not int or schema_version != 1:
        raise ValueError('Citation style profile schema_version must be integer 1.')
    style_id = _require_str(raw.get('id'), 'id', max_len=48)
    if not _STYLE_ID_RE.fullmatch(style_id):
        raise ValueError(f'Citation style profile id {style_id!r} must be lowercase snake_case.')
    if expected_id is not None and style_id != expected_id:
        raise ValueError(
            f'Citation style profile filename stem {expected_id!r} does not match id {style_id!r}.'
        )
    name = _require_str(raw.get('name'), 'name', max_len=120)
    short_name = _require_str(raw.get('short_name'), 'short_name', max_len=64)
    edition = _require_str(raw.get('edition'), 'edition', max_len=64)
    system = _require_str(raw.get('system'), 'system', max_len=64)
    description = _require_str(raw.get('description'), 'description', max_len=400)
    profile_version = _require_str(raw.get('profile_version'), 'profile_version', max_len=64)
    prompt_summary = _require_str(
        raw.get('prompt_guidance_summary'),
        'prompt_guidance_summary',
        max_len=3000,
        allow_multiline=True,
    )

    raw_links = raw.get('official_rule_links')
    if not isinstance(raw_links, list):
        raise ValueError('Citation style profile official_rule_links must be a JSON list.')
    links: list[OfficialRuleLink] = []
    for idx, item in enumerate(raw_links, start=1):
        if not isinstance(item, dict):
            raise ValueError(f'Citation style profile official_rule_links[{idx}] must be an object.')
        links.append(
            OfficialRuleLink(
                title=_require_str(item.get('title'), f'official_rule_links[{idx}].title', max_len=200),
                url=_require_https_url(item.get('url'), f'official_rule_links[{idx}].url'),
                description=_require_str(
                    item.get('description'),
                    f'official_rule_links[{idx}].description',
                    max_len=400,
                ),
            )
        )

    raw_guidance = raw.get('style_check_guidance')
    if not isinstance(raw_guidance, list) or not raw_guidance:
        raise ValueError('Citation style profile style_check_guidance must be a non-empty list.')
    guidance: list[StyleGuidanceRule] = []
    seen_rules: set[str] = set()
    for idx, item in enumerate(raw_guidance, start=1):
        if not isinstance(item, dict):
            raise ValueError(f'Citation style profile style_check_guidance[{idx}] must be an object.')
        rule_id = _require_str(item.get('rule_id'), f'style_check_guidance[{idx}].rule_id', max_len=64)
        if not _RULE_ID_RE.fullmatch(rule_id):
            raise ValueError(f'Invalid citation style rule_id {rule_id!r}.')
        if rule_id in seen_rules:
            raise ValueError(f'Duplicate citation style rule_id {rule_id!r}.')
        seen_rules.add(rule_id)
        severity = _require_str(
            item.get('severity', 'note'),
            f'style_check_guidance[{idx}].severity',
            max_len=24,
        )
        if severity != 'note':
            raise ValueError(
                f'Citation style rule {rule_id!r} severity must be "note" (style checks never silently rewrite).'
            )
        raw_url = item.get('rule_url')
        rule_url = (
            _require_https_url(raw_url, f'style_check_guidance[{idx}].rule_url')
            if raw_url is not None and str(raw_url).strip()
            else None
        )
        guidance.append(
            StyleGuidanceRule(
                rule_id=rule_id,
                title=_require_str(item.get('title'), f'style_check_guidance[{idx}].title', max_len=200),
                guidance=_require_str(
                    item.get('guidance'),
                    f'style_check_guidance[{idx}].guidance',
                    max_len=1200,
                    allow_multiline=True,
                ),
                severity=severity,
                rule_url=rule_url,
            )
        )

    raw_examples = raw.get('synthetic_test_examples')
    if not isinstance(raw_examples, list) or not raw_examples:
        raise ValueError('Citation style profile synthetic_test_examples must be a non-empty list.')
    examples: list[SyntheticStyleExample] = []
    seen_examples: set[str] = set()
    for idx, item in enumerate(raw_examples, start=1):
        if not isinstance(item, dict):
            raise ValueError(f'Citation style profile synthetic_test_examples[{idx}] must be an object.')
        ex_id = _require_str(
            item.get('example_id'), f'synthetic_test_examples[{idx}].example_id', max_len=64
        )
        if not _RULE_ID_RE.fullmatch(ex_id):
            raise ValueError(f'Invalid synthetic_test_examples example_id {ex_id!r}.')
        if ex_id in seen_examples:
            raise ValueError(f'Duplicate synthetic_test_examples example_id {ex_id!r}.')
        seen_examples.add(ex_id)
        ex_rule = _require_str(item.get('rule_id'), f'synthetic_test_examples[{idx}].rule_id', max_len=64)
        if ex_rule not in seen_rules:
            raise ValueError(
                f'Synthetic example {ex_id!r} references unknown rule_id {ex_rule!r}.'
            )
        examples.append(
            SyntheticStyleExample(
                example_id=ex_id,
                label=_require_str(item.get('label'), f'synthetic_test_examples[{idx}].label', max_len=200),
                input_sample=_require_str(
                    item.get('input_sample'),
                    f'synthetic_test_examples[{idx}].input_sample',
                    max_len=1200,
                    allow_multiline=True,
                ),
                expected_note_focus=_require_str(
                    item.get('expected_note_focus'),
                    f'synthetic_test_examples[{idx}].expected_note_focus',
                    max_len=800,
                    allow_multiline=True,
                ),
                rule_id=ex_rule,
            )
        )

    return CitationStyleProfile(
        schema_version=schema_version,
        id=style_id,
        name=name,
        short_name=short_name,
        edition=edition,
        system=system,
        description=description,
        profile_version=profile_version,
        official_rule_links=tuple(links),
        style_check_guidance=tuple(guidance),
        prompt_guidance_summary=prompt_summary,
        synthetic_test_examples=tuple(examples),
    )


def _read_regular_json_file(path: Path) -> Any:
    try:
        link_st = os.lstat(path)
    except OSError as exc:
        raise ValueError(f'Could not inspect citation style profile ({exc.strerror or "error"}).') from None
    if stat.S_ISLNK(link_st.st_mode) or not stat.S_ISREG(link_st.st_mode):
        raise ValueError('Citation style profile must be an ordinary regular JSON file.')
    flags = os.O_RDONLY | _NOFOLLOW | _NONBLOCK
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENXIO):
            raise ValueError('Citation style profile must be an ordinary regular JSON file.') from None
        raise ValueError(f'Could not open citation style profile ({exc.strerror or "error"}).') from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError('Citation style profile must be an ordinary regular JSON file.')
        if st.st_size > _MAX_PROFILE_BYTES:
            raise ValueError('Citation style profile exceeds maximum size.')
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65_536)
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_PROFILE_BYTES:
                raise ValueError('Citation style profile exceeds maximum size.')
            chunks.append(chunk)
        raw_bytes = b''.join(chunks)
    finally:
        os.close(fd)
    try:
        decoded = raw_bytes.decode('utf-8')
    except UnicodeDecodeError:
        raise ValueError('Citation style profile must be valid UTF-8.') from None
    try:
        return json.loads(decoded, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f'Citation style profile contains invalid JSON ({exc}).') from None


def _load_profiles_from_directory(directory: Path) -> dict[str, CitationStyleProfile]:
    profiles: dict[str, CitationStyleProfile] = {}
    entries: list[tuple[str, Path]] = []
    with os.scandir(directory) as it:
        for entry in it:
            if not entry.name.endswith('.json') or entry.name.startswith('.'):
                continue
            entries.append((entry.name, Path(entry.path)))
    entries.sort(key=lambda item: item[0])
    for filename, path in entries:
        stem = Path(filename).stem
        parsed = _read_regular_json_file(path)
        profile = parse_citation_style_profile(parsed, expected_id=stem)
        if profile.id in profiles:
            raise ValueError(f'Duplicate citation style profile id {profile.id!r}.')
        profiles[profile.id] = profile
    if not profiles:
        raise ValueError('No citation style profiles were found.')
    return profiles


@lru_cache(maxsize=1)
def _load_bundled_profiles() -> dict[str, CitationStyleProfile]:
    profiles: dict[str, CitationStyleProfile] = {}
    profiles_traversable = resources.files(__package__).joinpath('profiles')
    json_items = sorted(
        (
            item
            for item in profiles_traversable.iterdir()
            if item.name.endswith('.json') and not item.name.startswith('.')
        ),
        key=lambda item: item.name,
    )
    for item in json_items:
        raw_bytes = item.read_bytes()
        if len(raw_bytes) > _MAX_PROFILE_BYTES:
            raise ValueError(f'Citation style profile {item.name!r} exceeds maximum size.')
        try:
            parsed = json.loads(raw_bytes.decode('utf-8'), parse_constant=_reject_json_constant)
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise ValueError(f'Citation style profile {item.name!r} contains invalid JSON ({exc}).') from None
        stem = Path(item.name).stem
        profile = parse_citation_style_profile(parsed, expected_id=stem)
        if profile.id in profiles:
            raise ValueError(f'Duplicate citation style profile id {profile.id!r}.')
        profiles[profile.id] = profile
    if not profiles:
        raise ValueError('No bundled citation style profiles were found.')
    return profiles


def load_citation_style_profiles(
    *,
    profiles_dir: Path | None = None,
) -> dict[str, CitationStyleProfile]:
    """Load and validate all citation style data profiles (bundled or from a custom directory)."""
    if profiles_dir is not None:
        return _load_profiles_from_directory(Path(profiles_dir))
    return dict(_load_bundled_profiles())


def get_citation_style_profile(
    style_id: str,
    *,
    profiles_dir: Path | None = None,
) -> CitationStyleProfile | None:
    """Return the CitationStyleProfile matching ``style_id``, or None if not registered."""
    if not isinstance(style_id, str) or not style_id.strip():
        return None
    profiles = load_citation_style_profiles(profiles_dir=profiles_dir)
    return profiles.get(style_id.strip().lower())


def supported_citation_style_ids(*, profiles_dir: Path | None = None) -> tuple[str, ...]:
    """Return registered citation style IDs in deterministic order (chicago_18 first when present)."""
    profiles = load_citation_style_profiles(profiles_dir=profiles_dir)
    ordered = sorted(profiles.keys(), key=lambda sid: (0 if sid == 'chicago_18' else 1, sid))
    return tuple(ordered)


def citation_style_options(*, profiles_dir: Path | None = None) -> tuple[dict[str, str], ...]:
    """Return UI/CLI option dictionaries derived strictly from loaded citation style profiles."""
    profiles = load_citation_style_profiles(profiles_dir=profiles_dir)
    return tuple(profiles[sid].to_option_dict() for sid in supported_citation_style_ids(profiles_dir=profiles_dir))


__all__ = [
    'CitationStyleProfile',
    'OfficialRuleLink',
    'StyleGuidanceRule',
    'SyntheticStyleExample',
    'citation_style_options',
    'get_citation_style_profile',
    'load_citation_style_profiles',
    'parse_citation_style_profile',
    'supported_citation_style_ids',
]
