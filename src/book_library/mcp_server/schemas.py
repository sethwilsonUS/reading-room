"""Strict Pydantic v2 input/output schemas for the Reading Room stdio MCP server."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, field_validator, model_validator

from ..work_records import _combined_ai_policy

MAX_TOKEN_CHARS = 4096
MIN_PAGE_CHARS = 500
MAX_PAGE_CHARS = 100_000
DEFAULT_PAGE_CHARS = 16_000
DEFAULT_PAGE_SIZE = 10
MAX_PAGE_SIZE = 40


class MCPToolError(Exception):
    """Structured, non-fatal tool execution error surfaced with `isError=True`."""

    def __init__(self, code: str, message: str, *, fields: list[str] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.fields = fields

    def to_payload(self) -> dict[str, Any]:
        error: dict[str, Any] = {'code': self.code, 'message': self.message}
        if self.fields:
            error['fields'] = list(self.fields)
        return {'error': error}


def _assert_utf8_encodable(value: str, label: str) -> str:
    try:
        value.encode('utf-8')
    except UnicodeEncodeError:
        raise ValueError(f'{label} must contain valid Unicode text without unpaired surrogates.') from None
    return value


def _reject_line_control_chars(value: str, label: str) -> str:
    _assert_utf8_encodable(value, label)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f'{label} cannot contain control characters or line breaks.')
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f'{label} is required.')
    return cleaned


def _reject_token_control_or_space(value: str, label: str) -> str:
    _assert_utf8_encodable(value, label)
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f'{label} cannot contain whitespace or control characters.')
    return value


def _validate_query_text(value: str) -> str:
    _assert_utf8_encodable(value, 'Query')
    normalized = value.replace('\r\n', '\n').replace('\r', '\n')
    if any((ord(ch) < 32 and ch not in ('\n', '\t')) or ord(ch) == 127 for ch in normalized):
        raise ValueError('Query cannot contain control characters.')
    if not normalized.strip():
        raise ValueError('Enter a query of 1–1500 characters.')
    if len(normalized) > 1500:
        raise ValueError('Enter a query of 1–1500 characters.')
    return normalized


class ListProjectsInput(BaseModel):
    """Arguments for `list_projects`."""

    model_config = ConfigDict(extra='forbid')

    course_id: StrictStr | None = Field(
        default=None,
        min_length=1,
        max_length=160,
        description='Optional Course ID filter.',
    )
    series_id: StrictStr | None = Field(
        default=None,
        min_length=1,
        max_length=160,
        description='Optional Series ID filter.',
    )
    standalone: StrictBool = Field(
        default=False,
        description='If true, return only standalone projects outside any Course or Series.',
    )
    include_archived: StrictBool = Field(
        default=False,
        description='If true, include archived projects alongside active projects.',
    )
    limit: StrictInt = Field(
        default=50,
        ge=1,
        le=200,
        description='Maximum number of projects returned in this page (1–200).',
    )
    offset: StrictInt = Field(
        default=0,
        ge=0,
        le=100_000,
        description='Zero-based starting index into the sorted project list.',
    )

    @field_validator('course_id', 'series_id')
    @classmethod
    def _clean_optional_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _reject_line_control_chars(value, 'Identifier')

    @model_validator(mode='after')
    def _exclusive_scope_filter(self) -> ListProjectsInput:
        if sum(bool(item) for item in (self.course_id, self.series_id, self.standalone)) > 1:
            raise ValueError('Filter projects by at most one of course_id, series_id, or standalone.')
        return self


class OpenProjectInput(BaseModel):
    """Arguments for `open_project`."""

    model_config = ConfigDict(extra='forbid')

    project_id: StrictStr = Field(
        min_length=1,
        max_length=160,
        description='Active Project ID from `list_projects`.',
    )
    agent_name: StrictStr | None = Field(
        default=None,
        min_length=1,
        max_length=160,
        description='Optional explicit agent name for Project work record attribution. Defaults to server --agent-name if configured, otherwise clientInfo.name or "MCP agent".',
    )

    @field_validator('project_id')
    @classmethod
    def _clean_project_id(cls, value: str) -> str:
        return _reject_line_control_chars(value, 'Project ID')

    @field_validator('agent_name')
    @classmethod
    def _clean_agent_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _reject_line_control_chars(value, 'Agent name')


class SearchFiltersInput(BaseModel):
    """Optional search filters matching the CLI's `--filter key=value` keys."""

    model_config = ConfigDict(extra='forbid')

    subject: StrictStr | None = Field(default=None, min_length=1, max_length=200)
    form: StrictStr | None = Field(default=None, min_length=1, max_length=200)
    book: StrictStr | None = Field(default=None, min_length=1, max_length=240)
    author: StrictStr | None = Field(default=None, min_length=1, max_length=240)
    scripture: StrictStr | None = Field(default=None, min_length=1, max_length=200)
    text_type: StrictStr | None = Field(default=None, min_length=1, max_length=80)

    @field_validator('subject', 'form', 'book', 'author', 'scripture', 'text_type')
    @classmethod
    def _clean_filter_value(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _reject_line_control_chars(value, 'Filter value')

    def to_service_dict(self) -> dict[str, str]:
        return {
            key: value
            for key, value in (
                ('subject', self.subject),
                ('form', self.form),
                ('book', self.book),
                ('author', self.author),
                ('scripture', self.scripture),
                ('text_type', self.text_type),
            )
            if value is not None
        }


class SearchInput(BaseModel):
    """Arguments for `search`."""

    model_config = ConfigDict(extra='forbid')

    project_handle: StrictStr = Field(
        min_length=1,
        max_length=MAX_TOKEN_CHARS,
        description='Server-issued project handle returned by `open_project`.',
    )
    query: StrictStr = Field(
        min_length=1,
        max_length=1500,
        description='Search query text (1–1500 characters). Quote a phrase for exact phrase matching.',
    )
    focus: StrictStr | None = Field(
        default=None,
        min_length=1,
        max_length=160,
        description='Optional saved research focus ID.',
    )
    mode: Literal['focused', 'balanced', 'exploratory'] | None = Field(
        default=None,
        description='Optional search breadth mode matching the CLI `--mode` flag.',
    )
    filters: SearchFiltersInput | None = Field(
        default=None,
        description='Optional search filters matching the CLI `--filter` keys.',
    )
    limit: StrictInt = Field(
        default=12,
        ge=1,
        le=30,
        description='Maximum direct hits requested from the search service (1–30, matching CLI `--limit`).',
    )
    connections: StrictInt = Field(
        default=5,
        ge=0,
        le=10,
        description='Maximum possible-connection hits requested from the search service (0–10, matching CLI `--connections`).',
    )
    exact: StrictBool = Field(
        default=True,
        description='When true (default), run wholly local exact-text search without calling any semantic provider.',
    )
    page_size: StrictInt = Field(
        default=DEFAULT_PAGE_SIZE,
        ge=1,
        le=MAX_PAGE_SIZE,
        description='Maximum total hits returned in one response page before issuing a continuation handle (1–40).',
    )
    max_chars: StrictInt = Field(
        default=DEFAULT_PAGE_CHARS,
        ge=MIN_PAGE_CHARS,
        le=MAX_PAGE_CHARS,
        description='Soft character budget per response page across hits (500–100000); at least one hit is always returned when results remain.',
    )

    @field_validator('project_handle')
    @classmethod
    def _clean_handle(cls, value: str) -> str:
        return _reject_token_control_or_space(value, 'Project handle')

    @field_validator('query')
    @classmethod
    def _clean_query(cls, value: str) -> str:
        return _validate_query_text(value)

    @field_validator('focus')
    @classmethod
    def _clean_focus(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _reject_line_control_chars(value, 'Focus')


class ContinueSearchInput(BaseModel):
    """Arguments for `continue_search`."""

    model_config = ConfigDict(extra='forbid')

    project_handle: StrictStr = Field(
        min_length=1,
        max_length=MAX_TOKEN_CHARS,
        description='Server-issued project handle matching the original search call.',
    )
    continuation: StrictStr = Field(
        min_length=1,
        max_length=MAX_TOKEN_CHARS,
        description='Opaque continuation handle returned by a prior `search` or `continue_search` call.',
    )

    @field_validator('project_handle')
    @classmethod
    def _clean_handle(cls, value: str) -> str:
        return _reject_token_control_or_space(value, 'Project handle')

    @field_validator('continuation')
    @classmethod
    def _clean_continuation(cls, value: str) -> str:
        return _reject_token_control_or_space(value, 'Continuation handle')


class ActorOutput(BaseModel):
    """Agent attribution recorded in Project work records."""

    model_config = ConfigDict(extra='forbid')

    kind: Literal['agent'] = 'agent'
    id: str
    name: str


class ProjectSummaryOutput(BaseModel):
    """Structured summary of a private Reading Room Project."""

    model_config = ConfigDict(extra='forbid')

    id: str
    title: str
    description: str
    parent_type: Literal['course', 'series'] | None
    parent_id: str | None
    parent_title: str
    parent_term: str
    archived: bool
    work_record_enabled: bool
    work_record_source: str
    ai_policy: str
    course_ai_policy: str
    effective_ai_policy: str


class ListProjectsOutput(BaseModel):
    """Structured output for `list_projects`."""

    model_config = ConfigDict(extra='forbid')

    projects: list[ProjectSummaryOutput]
    total: int
    offset: int
    limit: int
    has_more: bool


class OpenProjectOutput(BaseModel):
    """Structured output for `open_project`."""

    model_config = ConfigDict(extra='forbid')

    project_handle: str
    project: ProjectSummaryOutput
    actor: ActorOutput
    issued_at: str


class SearchHitOutput(BaseModel):
    """Structured search hit preserving CLI/service provenance, locators, and match label."""

    model_config = ConfigDict(extra='forbid')

    match_kind: Literal['direct', 'possible_connection']
    id: str
    work_id: str
    section_id: str
    title: str
    edition: str | None = None
    attribution: str
    attribution_scope: str
    location: str
    text: str
    reason: str
    limitations: list[str]
    source_paths: list[str]
    heading: str
    score: float
    text_type: str
    text_types: list[str]
    text_type_status: str
    segments: list[dict[str, Any]]
    notes: str | None = None
    excerpt_start: int | None = None
    excerpt_end: int | None = None
    read_offset: int | None = None
    matched_terms: list[str] | None = None
    semantic_window: dict[str, Any] | None = None
    unit_id: str | None = None
    source_ranges: list[dict[str, Any]] | None = None
    read_url: str | None = None


class SearchPaginationOutput(BaseModel):
    """Bounded pagination metadata for `search` and `continue_search`."""

    model_config = ConfigDict(extra='forbid')

    page_index: int
    page_size: int
    max_chars: int
    used_chars: int
    returned_direct: int
    total_direct: int
    returned_connections: int
    total_connections: int
    direct_offset: int
    connections_offset: int
    has_more: bool


class SearchOutput(BaseModel):
    """Structured output for `search` and `continue_search`."""

    model_config = ConfigDict(extra='forbid')

    project_id: str
    query: str
    focus: str | None
    mode: str | None
    direct: list[SearchHitOutput]
    connections: list[SearchHitOutput]
    coverage: dict[str, Any]
    warnings: list[str]
    holdings_gap: str | None
    pagination: SearchPaginationOutput
    continuation: str | None
    work_record_recorded: bool
    work_record_entry_id: str | None


def project_summary_from_record(project: dict[str, Any]) -> ProjectSummaryOutput:
    """Convert a decorated `Library.project(...)` dict to a typed summary."""
    parent_type = project.get('parent_type')
    if parent_type not in ('course', 'series', None):
        parent_type = None
    return ProjectSummaryOutput(
        id=str(project['id']),
        title=str(project.get('title') or ''),
        description=str(project.get('description') or ''),
        parent_type=parent_type,
        parent_id=str(project['parent_id']) if project.get('parent_id') else None,
        parent_title=str(project.get('parent_title') or ''),
        parent_term=str(project.get('parent_term') or ''),
        archived=bool(project.get('archived', False)),
        work_record_enabled=bool(project.get('work_record_enabled', False)),
        work_record_source=str(project.get('work_record_source') or 'default'),
        ai_policy=str(project.get('ai_policy') or ''),
        course_ai_policy=str(project.get('course_ai_policy') or ''),
        effective_ai_policy=_combined_ai_policy(project),
    )


def search_hit_from_service(
    hit: dict[str, Any],
    *,
    match_kind: Literal['direct', 'possible_connection'],
) -> SearchHitOutput:
    """Convert a `Library.search(...)` hit dictionary into a typed `SearchHitOutput`."""
    return SearchHitOutput(
        match_kind=match_kind,
        id=str(hit['id']),
        work_id=str(hit['work_id']),
        section_id=str(hit['section_id']),
        title=str(hit['title']),
        edition=str(hit['edition']) if hit.get('edition') is not None else None,
        attribution=str(hit.get('attribution') or ''),
        attribution_scope=str(hit.get('attribution_scope') or 'section'),
        location=str(hit.get('location') or ''),
        text=str(hit.get('text') or ''),
        reason=str(hit.get('reason') or ''),
        limitations=[str(item) for item in hit.get('limitations') or []],
        source_paths=[str(item) for item in hit.get('source_paths') or []],
        heading=str(hit.get('heading') or ''),
        score=float(hit.get('score', 0.0)),
        text_type=str(hit.get('text_type') or 'unknown'),
        text_types=[str(item) for item in hit.get('text_types') or [hit.get('text_type') or 'unknown']],
        text_type_status=str(hit.get('text_type_status') or 'unknown'),
        segments=list(hit.get('segments') or []),
        notes=str(hit['notes']) if 'notes' in hit and hit['notes'] is not None else None,
        excerpt_start=int(hit['excerpt_start']) if 'excerpt_start' in hit and hit['excerpt_start'] is not None else None,
        excerpt_end=int(hit['excerpt_end']) if 'excerpt_end' in hit and hit['excerpt_end'] is not None else None,
        read_offset=int(hit['read_offset']) if 'read_offset' in hit and hit['read_offset'] is not None else None,
        matched_terms=[str(t) for t in hit['matched_terms']] if 'matched_terms' in hit and hit['matched_terms'] is not None else None,
        semantic_window=dict(hit['semantic_window']) if 'semantic_window' in hit and hit['semantic_window'] is not None else None,
        unit_id=str(hit['unit_id']) if hit.get('unit_id') is not None else None,
        source_ranges=list(hit['source_ranges']) if 'source_ranges' in hit and hit['source_ranges'] is not None else None,
        read_url=str(hit['read_url']) if hit.get('read_url') is not None else None,
    )
