"""Versioned curated model catalog for the optional in-app AI assistant.

Prices, model identifiers, and tool-support confirmations are shipped as
versioned package data and validated strictly on load. Models are never
substituted silently when unavailable or retired.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from importlib import resources
import json
import re
from typing import Any

LEVELS = ('everyday', 'careful')
_PROVIDER_ID_RE = re.compile(r'^[a-z][a-z0-9_-]{0,31}$')
_MODEL_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}$')
_MAX_PRICE_PER_MILLION = Decimal('10000')


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f'Curated model catalog contains unsupported JSON constant {token!r}.')


def _require_str(raw: Any, field: str, *, max_len: int = 2000) -> str:
    if not isinstance(raw, str) or not raw.strip() or len(raw) > max_len:
        raise ValueError(f'Curated model catalog field {field!r} must be a non-empty string.')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError(f'Curated model catalog field {field!r} contains control characters.')
    try:
        raw.encode('utf-8')
    except UnicodeEncodeError as exc:
        raise ValueError(f'Curated model catalog field {field!r} contains invalid Unicode.') from exc
    return raw.strip()


def _require_https_url(raw: Any, field: str) -> str:
    value = _require_str(raw, field, max_len=500)
    if not value.startswith('https://'):
        raise ValueError(f'Curated model catalog field {field!r} must use https://.')
    return value


def _require_bool(raw: Any, field: str) -> bool:
    if type(raw) is not bool:
        raise ValueError(f'Curated model catalog field {field!r} must be true or false.')
    return raw


def _require_pos_int(raw: Any, field: str) -> int:
    if type(raw) is not int or raw <= 0:
        raise ValueError(f'Curated model catalog field {field!r} must be a positive integer.')
    return raw


def _require_iso_date(raw: Any, field: str) -> str:
    value = _require_str(raw, field, max_len=20)
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f'Curated model catalog field {field!r} must be an ISO YYYY-MM-DD date.') from exc
    return value


def validate_price_per_million(raw: Any, *, field_label: str = 'Price per million tokens') -> str:
    """Validate a nonnegative USD-per-million-tokens rate with at most 4 decimal places."""
    if isinstance(raw, bool) or raw is None:
        raise ValueError(f'{field_label} must be a nonnegative dollar amount.')
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            raise ValueError(f'{field_label} is required.')
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
            raise ValueError(f'{field_label} must be a valid dollar amount.')
        text_val = cleaned
    elif isinstance(raw, (int, Decimal)):
        text_val = str(raw)
    elif isinstance(raw, float):
        text_val = repr(raw)
    else:
        raise ValueError(f'{field_label} must be a nonnegative dollar amount.')
    try:
        amount = Decimal(text_val)
    except (InvalidOperation, ValueError):
        raise ValueError(f'{field_label} must be a nonnegative dollar amount (for example, 2.00).') from None
    if not amount.is_finite() or amount < 0:
        raise ValueError(f'{field_label} must be a nonnegative dollar amount.')
    if amount > _MAX_PRICE_PER_MILLION:
        raise ValueError(f'{field_label} must be at most ${_MAX_PRICE_PER_MILLION} per million tokens.')
    if amount.as_tuple().exponent < -4:
        raise ValueError(f'{field_label} must have at most four decimal places.')
    return format(amount, 'f')


def validate_custom_model_id(raw: Any) -> str:
    """Validate a user-entered custom provider model identifier."""
    if not isinstance(raw, str):
        raise ValueError('Custom model identifier must be a non-empty string.')
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError('Enter a custom model identifier.')
    if len(cleaned) > 160:
        raise ValueError('Custom model identifier must be 160 characters or fewer.')
    if any(ord(ch) < 33 or ord(ch) == 127 for ch in cleaned):
        raise ValueError('Custom model identifier must not contain spaces or control characters.')
    try:
        cleaned.encode('utf-8')
    except UnicodeEncodeError as exc:
        raise ValueError('Custom model identifier contains invalid Unicode.') from exc
    segments = cleaned.split('/')
    if not _MODEL_ID_RE.fullmatch(cleaned) or any(seg in ('', '.', '..') for seg in segments):
        raise ValueError(
            'Custom model identifier may contain letters, digits, dots, colons, slashes, underscores, and hyphens '
            '(without empty or relative path segments like "." or "..").'
        )
    return cleaned


def _require_decimal(raw: Any, field: str, *, allow_zero: bool = True) -> Decimal:
    if isinstance(raw, bool) or not isinstance(raw, (str, int, Decimal)):
        raise ValueError(f'Curated model catalog field {field!r} must be a decimal value.')
    try:
        val = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f'Curated model catalog field {field!r} must be a valid decimal value.') from exc
    if not val.is_finite() or (val < 0 if allow_zero else val <= 0):
        raise ValueError(f'Curated model catalog field {field!r} is out of range.')
    return val


@dataclass(frozen=True)
class CatalogModel:
    level: str
    label: str
    description: str
    model_id: str
    display_name: str
    input_usd_per_million: Decimal
    output_usd_per_million: Decimal
    cached_input_usd_per_million: Decimal | None
    long_context_threshold_tokens: int | None
    long_context_input_multiplier: Decimal
    long_context_output_multiplier: Decimal
    context_window_tokens: int
    default_max_output_tokens: int
    max_output_tokens: int
    tool_support_confirmed: bool
    structured_output_confirmed: bool
    price_check_date: str

    def to_public_dict(self) -> dict[str, Any]:
        return {
            'level': self.level,
            'label': self.label,
            'description': self.description,
            'model_id': self.model_id,
            'display_name': self.display_name,
            'input_usd_per_million': format(self.input_usd_per_million, 'f'),
            'output_usd_per_million': format(self.output_usd_per_million, 'f'),
            'cached_input_usd_per_million': (
                format(self.cached_input_usd_per_million, 'f')
                if self.cached_input_usd_per_million is not None
                else None
            ),
            'long_context_threshold_tokens': self.long_context_threshold_tokens,
            'long_context_input_multiplier': format(self.long_context_input_multiplier, 'f'),
            'long_context_output_multiplier': format(self.long_context_output_multiplier, 'f'),
            'context_window_tokens': self.context_window_tokens,
            'default_max_output_tokens': self.default_max_output_tokens,
            'max_output_tokens': self.max_output_tokens,
            'tool_support_confirmed': self.tool_support_confirmed,
            'structured_output_confirmed': self.structured_output_confirmed,
            'price_check_date': self.price_check_date,
        }


@dataclass(frozen=True)
class ProviderInfo:
    id: str
    display_name: str
    api_base_url: str
    data_use_terms_url: str
    pricing_url: str
    free_tier_training_warning: str
    billing_note: str
    env_var: str
    env_file_var: str | None
    config_env_file_key: str | None
    levels: dict[str, CatalogModel]

    def to_public_dict(self) -> dict[str, Any]:
        ratio = careful_relative_cost_multiple_for_provider(self)
        return {
            'id': self.id,
            'display_name': self.display_name,
            'data_use_terms_url': self.data_use_terms_url,
            'pricing_url': self.pricing_url,
            'free_tier_training_warning': self.free_tier_training_warning,
            'billing_note': self.billing_note,
            'env_var': self.env_var,
            'env_file_var': self.env_file_var,
            'config_env_file_key': self.config_env_file_key,
            'careful_relative_cost_multiple': ratio,
            'careful_cost_note': careful_cost_note_for_provider(self),
            'levels': {level: self.levels[level].to_public_dict() for level in LEVELS},
        }


@dataclass(frozen=True)
class ModelCatalog:
    schema_version: int
    catalog_version: str
    price_check_date: str
    custom_model_default_hold_usd: Decimal
    providers: dict[str, ProviderInfo]

    def to_public_dict(self) -> dict[str, Any]:
        return {
            'schema_version': self.schema_version,
            'catalog_version': self.catalog_version,
            'price_check_date': self.price_check_date,
            'custom_model_default_hold_usd': format(self.custom_model_default_hold_usd, 'f'),
            'providers': {pid: info.to_public_dict() for pid, info in self.providers.items()},
        }


def careful_relative_cost_multiple_for_provider(provider: ProviderInfo) -> str | None:
    """Return a clean human-readable relative cost multiplier of Careful vs Everyday."""
    everyday = provider.levels.get('everyday')
    careful = provider.levels.get('careful')
    if everyday is None or careful is None:
        return None
    if everyday.output_usd_per_million <= 0 or everyday.input_usd_per_million <= 0:
        return None
    # Weight 1:1 average of input and output multipliers (exact when ratios match).
    input_ratio = careful.input_usd_per_million / everyday.input_usd_per_million
    output_ratio = careful.output_usd_per_million / everyday.output_usd_per_million
    avg = (input_ratio + output_ratio) / Decimal('2')
    rounded = avg.quantize(Decimal('0.1'))
    if rounded == rounded.to_integral_value():
        return str(int(rounded))
    return format(rounded, 'f')


def careful_cost_note_for_provider(provider: ProviderInfo | str) -> str | None:
    """Return the plain-language Careful relative cost note derived from curated prices."""
    info = get_provider_info(provider) if isinstance(provider, str) else provider
    ratio = careful_relative_cost_multiple_for_provider(info)
    if ratio is None:
        return None
    return f'about {ratio}× the cost per message'


def _parse_catalog(raw: Any) -> ModelCatalog:
    if not isinstance(raw, dict):
        raise ValueError('Curated model catalog must be a JSON object.')
    schema_version = _require_pos_int(raw.get('schema_version'), 'schema_version')
    if schema_version != 1:
        raise ValueError(f'Unsupported curated model catalog schema_version: {schema_version}.')
    catalog_version = _require_str(raw.get('catalog_version'), 'catalog_version', max_len=64)
    price_check_date = _require_iso_date(raw.get('price_check_date'), 'price_check_date')
    default_hold = _require_decimal(raw.get('custom_model_default_hold_usd'), 'custom_model_default_hold_usd', allow_zero=False)
    raw_providers = raw.get('providers')
    if not isinstance(raw_providers, dict) or not raw_providers:
        raise ValueError('Curated model catalog must define at least one provider.')
    providers: dict[str, ProviderInfo] = {}
    for pid, entry in raw_providers.items():
        if not isinstance(pid, str) or not _PROVIDER_ID_RE.fullmatch(pid):
            raise ValueError(f'Invalid provider identifier in catalog: {pid!r}.')
        if not isinstance(entry, dict) or entry.get('id') != pid:
            raise ValueError(f'Provider catalog entry {pid!r} must be an object matching its key.')
        raw_levels = entry.get('levels')
        if not isinstance(raw_levels, dict):
            raise ValueError(f'Provider {pid!r} must define curated levels.')
        levels: dict[str, CatalogModel] = {}
        for level in LEVELS:
            m = raw_levels.get(level)
            if not isinstance(m, dict) or m.get('level') != level:
                raise ValueError(f'Provider {pid!r} is missing curated level {level!r}.')
            model_id = validate_custom_model_id(m.get('model_id'))
            cached_raw = m.get('cached_input_usd_per_million')
            cached_price = (
                None if cached_raw is None
                else _require_decimal(cached_raw, f'{pid}.{level}.cached_input_usd_per_million')
            )
            threshold_raw = m.get('long_context_threshold_tokens')
            threshold = (
                None if threshold_raw is None
                else _require_pos_int(threshold_raw, f'{pid}.{level}.long_context_threshold_tokens')
            )
            tool_ok = _require_bool(m.get('tool_support_confirmed'), f'{pid}.{level}.tool_support_confirmed')
            structured_ok = _require_bool(
                m.get('structured_output_confirmed'),
                f'{pid}.{level}.structured_output_confirmed',
            )
            if not tool_ok:
                raise ValueError(f'Curated model {model_id!r} must have confirmed tool support.')
            if not structured_ok:
                raise ValueError(f'Curated model {model_id!r} must have confirmed structured-output support.')
            levels[level] = CatalogModel(
                level=level,
                label=_require_str(m.get('label'), f'{pid}.{level}.label', max_len=64),
                description=_require_str(m.get('description'), f'{pid}.{level}.description', max_len=400),
                model_id=model_id,
                display_name=_require_str(m.get('display_name'), f'{pid}.{level}.display_name', max_len=120),
                input_usd_per_million=_require_decimal(
                    m.get('input_usd_per_million'), f'{pid}.{level}.input_usd_per_million'
                ),
                output_usd_per_million=_require_decimal(
                    m.get('output_usd_per_million'), f'{pid}.{level}.output_usd_per_million'
                ),
                cached_input_usd_per_million=cached_price,
                long_context_threshold_tokens=threshold,
                long_context_input_multiplier=_require_decimal(
                    m.get('long_context_input_multiplier', '1'),
                    f'{pid}.{level}.long_context_input_multiplier',
                    allow_zero=False,
                ),
                long_context_output_multiplier=_require_decimal(
                    m.get('long_context_output_multiplier', '1'),
                    f'{pid}.{level}.long_context_output_multiplier',
                    allow_zero=False,
                ),
                context_window_tokens=_require_pos_int(
                    m.get('context_window_tokens'), f'{pid}.{level}.context_window_tokens'
                ),
                default_max_output_tokens=_require_pos_int(
                    m.get('default_max_output_tokens'), f'{pid}.{level}.default_max_output_tokens'
                ),
                max_output_tokens=_require_pos_int(
                    m.get('max_output_tokens'), f'{pid}.{level}.max_output_tokens'
                ),
                tool_support_confirmed=tool_ok,
                structured_output_confirmed=structured_ok,
                price_check_date=_require_iso_date(
                    m.get('price_check_date'), f'{pid}.{level}.price_check_date'
                ),
            )
        env_file_var = entry.get('env_file_var')
        config_env_file_key = entry.get('config_env_file_key')
        providers[pid] = ProviderInfo(
            id=pid,
            display_name=_require_str(entry.get('display_name'), f'{pid}.display_name', max_len=80),
            api_base_url=_require_https_url(entry.get('api_base_url'), f'{pid}.api_base_url'),
            data_use_terms_url=_require_https_url(entry.get('data_use_terms_url'), f'{pid}.data_use_terms_url'),
            pricing_url=_require_https_url(entry.get('pricing_url'), f'{pid}.pricing_url'),
            free_tier_training_warning=_require_str(
                entry.get('free_tier_training_warning'), f'{pid}.free_tier_training_warning', max_len=1200
            ),
            billing_note=_require_str(entry.get('billing_note'), f'{pid}.billing_note', max_len=400),
            env_var=_require_str(entry.get('env_var'), f'{pid}.env_var', max_len=64),
            env_file_var=(
                None if env_file_var is None else _require_str(env_file_var, f'{pid}.env_file_var', max_len=64)
            ),
            config_env_file_key=(
                None
                if config_env_file_key is None
                else _require_str(config_env_file_key, f'{pid}.config_env_file_key', max_len=64)
            ),
            levels=levels,
        )
    return ModelCatalog(
        schema_version=schema_version,
        catalog_version=catalog_version,
        price_check_date=price_check_date,
        custom_model_default_hold_usd=default_hold,
        providers=providers,
    )


@lru_cache(maxsize=1)
def load_catalog() -> ModelCatalog:
    """Load and validate the versioned curated model catalog shipped with the package."""
    raw_bytes = resources.files(__package__).joinpath('models.json').read_bytes()
    data = json.loads(raw_bytes.decode('utf-8'), parse_constant=_reject_json_constant)
    return _parse_catalog(data)


def supported_providers() -> tuple[str, ...]:
    return tuple(load_catalog().providers.keys())


def get_provider_info(provider_id: str) -> ProviderInfo:
    if not isinstance(provider_id, str):
        raise ValueError('Choose a supported AI provider.')
    catalog = load_catalog()
    info = catalog.providers.get(provider_id)
    if info is None:
        supported = ', '.join(sorted(catalog.providers))
        raise ValueError(f'Unsupported AI provider {provider_id!r}. Supported providers: {supported}.')
    return info


def get_curated_model(provider_id: str, level: str) -> CatalogModel:
    info = get_provider_info(provider_id)
    if not isinstance(level, str) or level not in info.levels:
        raise ValueError('Choose Everyday or Careful for the model level.')
    return info.levels[level]


def other_curated_level(provider_id: str, current_level: str) -> CatalogModel:
    """Return the alternative curated level to offer when a model is unavailable."""
    info = get_provider_info(provider_id)
    target = 'careful' if current_level == 'everyday' else 'everyday'
    return info.levels[target]


def provider_article(display_name: str) -> str:
    """Return 'an' or 'a' for natural English messages across provider names."""
    cleaned = display_name.strip()
    if cleaned and cleaned[0].lower() in {'a', 'e', 'i', 'o', 'u'}:
        return 'an'
    return 'a'
