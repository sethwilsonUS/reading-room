"""Public JSON contracts for the React interface.

The library's extensible evidence records remain JSON objects. Page-level fields
and the records used across screens have explicit schemas; extra source fields
are retained rather than silently discarded during presentation.
"""
from __future__ import annotations

from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter


class Record(BaseModel):
    model_config = ConfigDict(extra="allow")
    __pydantic_extra__: dict[str, JsonValue] = Field(init=False)


class Book(Record):
    id: str
    title: str = ""
    author: str = ""


class Focus(Record):
    id: str
    name: str = ""
    description: str = ""
    subjects: list[str] = Field(default_factory=list)
    forms: list[str] = Field(default_factory=list)
    books: list[str] = Field(default_factory=list)
    breadth: str = "balanced"


class SearchHit(Record):
    id: str
    title: str = ""
    text: str = ""
    attribution: str = ""
    location: str = ""
    reason: str = ""
    match_kind: str | None = None
    semantic_engine: str | None = None
    semantic_rank: int | None = None
    fusion: dict[str, JsonValue] | None = None


class SearchResult(Record):
    direct: list[SearchHit] = Field(default_factory=list)
    connections: list[SearchHit] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    coverage: dict[str, JsonValue] = Field(default_factory=dict)
    hybrid: dict[str, JsonValue] | None = None


class CatalogResult(Record):
    books: list[Book]
    total: int
    offset: int
    limit: int
    sort: str = "title"
    has_more: bool


class SourceBlock(Record):
    id: str = ""
    kind: str
    text: str = ""
    location: str | None = None
    attribution: str | None = None


class Reading(Record):
    blocks: list[SourceBlock] = Field(default_factory=list)


class Citation(Record):
    full_note: str = ""
    short_note: str = ""
    bibliography: str = ""
    warnings: list[str] = Field(default_factory=list)


class ReviewDraft(Record):
    target_id: str
    revision: str
    version: int
    changes: dict[str, JsonValue] = Field(default_factory=dict)
    suggestions: list[dict[str, JsonValue]] = Field(default_factory=list)
    stale: bool = False


class ReviewField(Record):
    key: str
    label: str
    kind: str
    current_display: str
    edit_value: str
    edit_evidence: str
    edit_verified: bool
    dom_id: str


class SearchData(Record):
    q: str
    selected_focus: str
    mode: str
    filters: dict[str, str]
    focuses: list[Focus]
    result: SearchResult | None
    engine: str


class BooksData(Record):
    books: list[Book]
    result: CatalogResult
    q: str
    facet: str
    sort: str
    next_url: str | None
    previous_url: str | None


class BookData(Record):
    work: Book
    section_offset: int
    outline: dict[str, JsonValue] | None
    ai_permission: dict[str, JsonValue] | None = None
    semantic_coverage: dict[str, JsonValue] | None = None
    message: str = ""
    error: str = ""
    permission_message: str = ""
    permission_error: str = ""
    refresh_failed: bool = False


class ReadData(Record):
    reading: Reading
    context: int
    saved: bool
    projects: list[dict[str, JsonValue]] = Field(default_factory=list)
    projects_error: str = ""


class UnitData(Record):
    reading: Reading
    saved: bool
    projects: list[dict[str, JsonValue]] = Field(default_factory=list)
    projects_error: str = ""


class SelectionData(Record):
    selection: dict[str, JsonValue]
    action: Literal["cite", "record"]
    saved: bool
    multiple_components: bool = False
    projects: list[dict[str, JsonValue]] = Field(default_factory=list)
    projects_error: str = ""


class SelectionResolveData(Record):
    query: str = ""
    resolution: dict[str, JsonValue] | None = None
    error: str = ""


class CitationData(Record):
    citation: Citation
    passage: dict[str, JsonValue]
    section: dict[str, JsonValue]
    locator: dict[str, JsonValue]
    locator_type: str
    locator_value: str
    saved: bool
    segment_id: str
    projects: list[dict[str, JsonValue]] = Field(default_factory=list)
    projects_error: str = ""
    message: str = ""
    page_witness: dict[str, JsonValue] | None = None
    witness_history: list[dict[str, JsonValue]] = Field(default_factory=list)
    witness_saved: bool = False
    witness_revoked: bool = False


class UnitCitationData(Record):
    citation: Citation
    scope: Literal["unit", "selection"]
    target_id: str
    target_title: str
    back_url: str
    locator: dict[str, JsonValue]
    multiple_components: bool = False
    projects: list[dict[str, JsonValue]] = Field(default_factory=list)
    projects_error: str = ""
    message: str = ""
    page_witness: dict[str, JsonValue] | None = None
    witness_history: list[dict[str, JsonValue]] = Field(default_factory=list)
    witness_saved: bool = False
    witness_revoked: bool = False


class BibliographyData(Record):
    target: dict[str, JsonValue]
    fields: dict[str, str]
    roles: list[str]
    inherited_translators: list[dict[str, JsonValue]]
    passage_id: str
    saved: bool
    unchanged: bool
    projects: list[dict[str, JsonValue]] = Field(default_factory=list)
    projects_error: str = ""


class ReviewData(Record):
    review: dict[str, JsonValue]
    target: dict[str, JsonValue]
    draft: ReviewDraft
    groups: dict[str, list[ReviewField]]
    field_map: dict[str, ReviewField]
    ai_permission: dict[str, JsonValue] | None = None
    guidance: list[dict[str, JsonValue]]
    current_recommendation: dict[str, JsonValue] | None
    pending: list[dict[str, JsonValue]]
    message: str
    error: str
    review_url: str
    request_id: str
    busy: bool
    projects: list[dict[str, JsonValue]] = Field(default_factory=list)
    projects_error: str = ""


class IntakeListData(Record):
    listing: dict[str, JsonValue]


class IntakeDetailData(Record):
    job: dict[str, JsonValue]
    ai_permission: dict[str, JsonValue] | None = None
    counts: dict[str, int]
    target_page: dict[str, JsonValue]
    change_page: dict[str, JsonValue]
    can_pause: bool
    can_request_review: bool = False
    can_resume: bool
    can_undo: bool
    refresh_url: str
    message: str
    error: str
    permission_message: str = ""
    permission_error: str = ""
    refresh_failed: bool = False


class TaxonomyData(Record):
    vocabulary: dict[str, JsonValue]
    next_url: str | None
    previous_url: str | None


class TaxonomyBooksData(Record):
    result: CatalogResult
    label: str
    sort: str
    first_page_url: str
    next_url: str | None
    previous_url: str | None


class TaxonomyTermData(Record):
    term: dict[str, JsonValue]
    relation_labels: dict[str, list[str]]
    creating: bool
    saved: bool
    error: str | None
    action: str


class FocusesData(Record):
    focuses: list[Focus]


class FocusData(Record):
    focus: dict[str, JsonValue]
    focus_id: str
    saved: bool


class FocusBooksData(Record):
    focus: Focus
    books: list[Book]
    result: CatalogResult
    q: str
    sort: str
    offset: int
    saved: bool
    next_url: str | None
    previous_url: str | None


class MetadataData(Record):
    work: Book
    target: dict[str, JsonValue]
    target_id: str
    fields: list[str]
    saved: bool
    section_offset: int
    suggestion_kinds: dict[str, str]
    text_types: list[str]
    projects: list[dict[str, JsonValue]] = Field(default_factory=list)
    projects_error: str = ""


class HistoryData(Record):
    entries: list[dict[str, JsonValue]]
    project_id: str = ""
    project: dict[str, JsonValue] | None = None


class ProjectsData(Record):
    courses: list[dict[str, JsonValue]] = Field(default_factory=list)
    series: list[dict[str, JsonValue]] = Field(default_factory=list)
    projects: list[dict[str, JsonValue]] = Field(default_factory=list)
    active_courses: list[dict[str, JsonValue]] = Field(default_factory=list)
    active_series: list[dict[str, JsonValue]] = Field(default_factory=list)
    show_archived: bool = False
    message: str = ""
    error: str = ""


class CourseData(Record):
    course: dict[str, JsonValue]
    projects: list[dict[str, JsonValue]] = Field(default_factory=list)
    message: str = ""
    error: str = ""


class SeriesData(Record):
    series: dict[str, JsonValue]
    projects: list[dict[str, JsonValue]] = Field(default_factory=list)
    message: str = ""
    error: str = ""


class ProjectData(Record):
    project: dict[str, JsonValue]
    usage_entries: list[dict[str, JsonValue]] = Field(default_factory=list)
    work_record: dict[str, JsonValue] = Field(default_factory=dict)
    quotation_acknowledgments: list[dict[str, JsonValue]] = Field(default_factory=list)
    pre_submission_report: dict[str, JsonValue] | None = None
    produced_fingerprint: dict[str, JsonValue] | None = None
    fingerprint_verification: dict[str, JsonValue] | None = None
    message: str = ""
    error: str = ""


class QuotationCheckData(Record):
    project: dict[str, JsonValue]
    acknowledgments: list[dict[str, JsonValue]] = Field(default_factory=list)
    report: dict[str, JsonValue] | None = None
    message: str = ""
    error: str = ""


class StudioData(Record):
    project: dict[str, JsonValue]
    work_record_enabled: bool = False
    work_record_valid: bool = True
    work_record_status: str = "empty"
    work_record_verification_unavailable: bool = False
    work_record_error: str = ""
    acknowledgments: list[dict[str, JsonValue]] = Field(default_factory=list)
    acknowledgments_unavailable: bool = False
    acknowledgments_error: str = ""
    draft_snapshots: list[dict[str, JsonValue]] = Field(default_factory=list)
    proofreading_passes: list[dict[str, JsonValue]] = Field(default_factory=list)
    upload_limits: dict[str, int] = Field(default_factory=dict)
    report: dict[str, JsonValue] | None = None
    message: str = ""
    error: str = ""


class StatusData(Record):
    status: dict[str, JsonValue]
    synced: bool
    error: str = ""


class EvaluationData(Record):
    status: dict[str, JsonValue]
    filter_status: str
    filter_query_type: str
    query_types: list[dict[str, JsonValue]]
    queue_total: int
    queue_index: int
    queue: list[dict[str, JsonValue]]
    current_query: dict[str, JsonValue] | None
    previous_url: str | None
    next_url: str | None
    version: int
    baseline: dict[str, JsonValue] | None
    latest_report: dict[str, JsonValue] | None
    saved: bool
    message: str
    error: str


class IllustrationData(Record):
    illustration: dict[str, JsonValue]


class ErrorData(Record):
    message: str


class Page(BaseModel):
    title: str
    nav: str = ""


# Each discriminator ties a view to its actual data contract in generated TS.
class SearchPage(Page):
    page: Literal["search"]
    data: SearchData


class BooksPage(Page):
    page: Literal["books"]
    data: BooksData


class BookPage(Page):
    page: Literal["book"]
    data: BookData


class ReadPage(Page):
    page: Literal["read"]
    data: ReadData


class UnitPage(Page):
    page: Literal["unit"]
    data: UnitData


class SelectionPage(Page):
    page: Literal["selection"]
    data: SelectionData


class SelectionResolvePage(Page):
    page: Literal["selection_resolve"]
    data: SelectionResolveData


class CitationPage(Page):
    page: Literal["citation"]
    data: CitationData


class UnitCitationPage(Page):
    page: Literal["unit_citation"]
    data: UnitCitationData


class BibliographyPage(Page):
    page: Literal["bibliography"]
    data: BibliographyData


class ReviewPage(Page):
    page: Literal["review"]
    data: ReviewData


class IntakeListPage(Page):
    page: Literal["intake_list"]
    data: IntakeListData


class IntakeDetailPage(Page):
    page: Literal["intake_detail"]
    data: IntakeDetailData


class TaxonomyPage(Page):
    page: Literal["taxonomy"]
    data: TaxonomyData


class TaxonomyBooksPage(Page):
    page: Literal["taxonomy_books"]
    data: TaxonomyBooksData


class TaxonomyTermPage(Page):
    page: Literal["taxonomy_term"]
    data: TaxonomyTermData


class FocusesPage(Page):
    page: Literal["focuses"]
    data: FocusesData


class FocusPage(Page):
    page: Literal["focus"]
    data: FocusData


class FocusBooksPage(Page):
    page: Literal["focus-books"]
    data: FocusBooksData


class MetadataPage(Page):
    page: Literal["metadata"]
    data: MetadataData


class HistoryPage(Page):
    page: Literal["history"]
    data: HistoryData


class ProjectsPage(Page):
    page: Literal["projects"]
    data: ProjectsData


class CoursePage(Page):
    page: Literal["course"]
    data: CourseData


class SeriesPage(Page):
    page: Literal["series"]
    data: SeriesData


class ProjectPage(Page):
    page: Literal["project"]
    data: ProjectData


class QuotationCheckPage(Page):
    page: Literal["quotation_check"]
    data: QuotationCheckData


class StudioPage(Page):
    page: Literal["studio"]
    data: StudioData


class ScriptureLocator(Record):
    type: str | None = None
    value: str | None = None
    display: str = ""
    verified: bool = False
    status: str | None = None
    origin: str = ""
    origin_label: str = ""
    rung: str = "unavailable"
    ladder_reason: str = ""
    evidence: str = ""


class ScriptureMatch(Record):
    id: str
    work_id: str
    section_id: str
    section_title: str = ""
    block_id: str
    passage_id: str | None = None
    unit_id: str | None = None
    source_kind: Literal["heading", "paragraph"]
    resolution_kind: Literal["explicit", "inferred"]
    raw_text: str
    normalized_ref: str
    book_code: str
    start_chapter: int
    start_verse: int | None = None
    end_chapter: int
    end_verse: int | None = None
    open_ended: bool = False
    text_type: str = "unknown"
    text_type_label: str = "Unknown"
    text_type_status: str = "unknown"
    inferred_from_ref: str | None = None
    inferred_from_block_id: str | None = None
    inferred_from_heading: str | None = None
    spot_check_url: str = ""
    bookshare_reader_url: str | None = None
    bookshare_reader_href: str | None = None
    bookshare_reader_scope: str | None = None
    bookshare_reader_label: str | None = None
    locator: ScriptureLocator


class ScriptureTextTypeGroup(Record):
    text_type: str
    text_type_label: str
    match_count: int = 0
    explicit_count: int = 0
    inferred_count: int = 0
    matches: list[ScriptureMatch] = Field(default_factory=list)


class ScriptureBookMatches(Record):
    work_id: str
    title: str = ""
    author: str = ""
    edition: str | None = None
    match_count: int = 0
    explicit_count: int = 0
    inferred_count: int = 0
    bookshare_reader_url: str | None = None
    matches: list[ScriptureMatch] = Field(default_factory=list)
    text_type_groups: list[ScriptureTextTypeGroup] = Field(default_factory=list)


class ScripturePassageQueryInfo(Record):
    raw_text: str = ""
    normalized_ref: str = ""
    spans: list[dict[str, JsonValue]] = Field(default_factory=list)
    versification: str = "english"
    versification_note: str = ""


class ScripturePassageResponse(Record):
    query: ScripturePassageQueryInfo
    versification: str = "english"
    versification_note: str = ""
    resolution_kinds: list[str] = Field(default_factory=list)
    resolution_kind_filter: str = "all"
    text_type_filter: str | None = None
    source_kind_filter: str | None = None
    index_available: bool = True
    total_matches: int = 0
    explicit_matches: int = 0
    inferred_matches: int = 0
    total_books: int = 0
    truncated: bool = False
    books: list[ScriptureBookMatches] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class ScriptureData(Record):
    ref: str = ""
    book: str = ""
    work_id: str = ""
    source_kind: str = ""
    text_type: str = ""
    resolution_kind: str = "all"
    versification: str = "english"
    versification_note: str = ""
    text_types: list[dict[str, str]] = Field(default_factory=list)


class ScripturePage(Page):
    page: Literal["scripture"]
    data: ScriptureData


class AiCatalogModel(Record):
    level: Literal["everyday", "careful"]
    label: str
    description: str
    model_id: str
    display_name: str
    input_usd_per_million: str
    output_usd_per_million: str
    cached_input_usd_per_million: str | None = None
    long_context_threshold_tokens: int | None = None
    long_context_input_multiplier: str = "1"
    long_context_output_multiplier: str = "1"
    context_window_tokens: int
    default_max_output_tokens: int
    max_output_tokens: int
    tool_support_confirmed: bool
    structured_output_confirmed: bool
    price_check_date: str


class AiCatalogProvider(Record):
    id: str
    display_name: str
    data_use_terms_url: str
    pricing_url: str
    free_tier_training_warning: str
    billing_note: str
    env_var: str
    env_file_var: str | None = None
    config_env_file_key: str | None = None
    careful_relative_cost_multiple: str | None = None
    levels: dict[str, AiCatalogModel] = Field(default_factory=dict)


class AiModelCatalog(Record):
    schema_version: int
    catalog_version: str
    price_check_date: str
    custom_model_default_hold_usd: str
    providers: dict[str, AiCatalogProvider] = Field(default_factory=dict)


class AiCustomModel(Record):
    model_id: str
    pricing_mode: Literal["per_million", "conservative_hold"]
    input_usd_per_million: str | None = None
    output_usd_per_million: str | None = None
    conservative_hold_accepted: bool = False
    conservative_hold_usd: str | None = None


class AiAssistantState(Record):
    version: int = 1
    enabled: bool = False
    consent_recorded_at: str | None = None
    consent_evidence: str | None = None
    disabled_at: str | None = None
    provider: str = "openai"
    default_level: Literal["everyday", "careful"] = "everyday"
    custom_model: AiCustomModel | None = None
    updated_at: str | None = None
    state: Literal["ready_on", "enabled_no_key", "ready_off", "not_configured"] = "not_configured"
    state_label: str = ""
    can_send_requests: bool = False


class AiActiveModel(Record):
    provider: str
    level: Literal["everyday", "careful", "custom"]
    level_label: str
    model_id: str
    display_name: str
    is_custom: bool = False
    pricing_mode: Literal["curated", "per_million", "conservative_hold"]
    input_usd_per_million: str | None = None
    output_usd_per_million: str | None = None
    conservative_hold_usd: str | None = None
    price_check_date: str | None = None
    tool_support_confirmed: bool = False


class AiCredentialStatus(Record):
    provider: str
    present: bool = False
    active_source: Literal["keychain", "env", "env_file_override", "config_env_file", "none"] = "none"
    active_source_label: str = "Not configured"
    last_four: str | None = None
    keychain_available: bool = False
    keychain_present: bool = False
    keychain_last_four: str | None = None
    keychain_error: str | None = None
    fallback_present: bool = False
    fallback_source: Literal["env", "env_file_override", "config_env_file", "none"] = "none"
    fallback_source_label: str = "Not configured"
    fallback_last_four: str | None = None
    fallback_error: str | None = None


class AiConnectionTestResult(Record):
    ok: bool
    outcome: Literal[
        "ok",
        "key_rejected",
        "model_unavailable",
        "network_unavailable",
        "rate_limited",
        "timeout",
        "provider_error",
        "not_configured",
    ]
    provider: str
    model: str
    level: str
    billable: bool = False
    message: str
    suggested_level: str | None = None
    suggested_model_id: str | None = None
    suggested_model_label: str | None = None
    checked_at: str


class AiSettingsData(Record):
    assistant: AiAssistantState
    active_model: AiActiveModel
    credential: AiCredentialStatus
    catalog: AiModelCatalog
    test_result: AiConnectionTestResult | None = None
    chat_available: bool = False
    message: str = ""
    error: str = ""


class AiSettingsPage(Page):
    page: Literal["ai_settings"]
    data: AiSettingsData


class StatusPage(Page):
    page: Literal["status"]
    data: StatusData


class EvaluationPage(Page):
    page: Literal["evaluation"]
    data: EvaluationData


class IllustrationPage(Page):
    page: Literal["illustration"]
    data: IllustrationData


class ErrorPage(Page):
    page: Literal["error"]
    data: ErrorData


UiPage = Annotated[Union[
    SearchPage, BooksPage, BookPage, ReadPage, UnitPage, SelectionPage,
    SelectionResolvePage,
    CitationPage, UnitCitationPage, BibliographyPage, ReviewPage,
    IntakeListPage, IntakeDetailPage, TaxonomyPage, TaxonomyBooksPage,
    TaxonomyTermPage, FocusesPage, FocusPage, FocusBooksPage, MetadataPage,
    HistoryPage, ProjectsPage, CoursePage, SeriesPage, ProjectPage,
    QuotationCheckPage, StudioPage, ScripturePage, AiSettingsPage,
    StatusPage, EvaluationPage, IllustrationPage, ErrorPage,
], Field(discriminator="page")]
PAGE_ADAPTER = TypeAdapter(UiPage)


class UiRedirect(BaseModel):
    redirect: str


class UiBootstrap(BaseModel):
    csrf: str


class UiAction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    fields: dict[str, str | list[str]] = Field(default_factory=dict, max_length=200)


class UiError(BaseModel):
    error: str


class WorkRecordActivityResponse(BaseModel):
    recorded: bool
    project_id: str
    project_title: str = ""
    work_record_enabled: bool
    scope: str
    target_id: str
    message: str
    entry: dict[str, JsonValue] | None = None


class QuotationCheckAckResponse(BaseModel):
    ok: bool
    message: str
    acknowledgment: dict[str, JsonValue] | None = None
    acknowledgments: list[dict[str, JsonValue]] = Field(default_factory=list)
    work_record_entry: dict[str, JsonValue] | None = None


class StudioDownloadCandidate(BaseModel):
    filename: str
    draft_format: Literal["docx", "md"]
    byte_size: int
    size_limit_bytes: int
    oversized: bool
    modified_at: str
    mtime_ns: str


class StudioLatestDownloadResponse(BaseModel):
    status: Literal["found", "empty", "permission_denied", "folder_missing", "unreadable"]
    message: str
    explanation: str = ""
    candidate: StudioDownloadCandidate | None = None


class StudioQuotationCheckResponse(BaseModel):
    ok: bool
    message: str
    report: dict[str, JsonValue]
    acknowledgments: list[dict[str, JsonValue]] = Field(default_factory=list)
    acknowledgments_unavailable: bool = False
    acknowledgments_error: str = ""


class StudioSnapshotResponse(BaseModel):
    ok: bool
    message: str
    snapshot_id: str
    draft_format: Literal["docx", "md", "txt"]
    filename: str
    byte_size: int
    content_sha256: str
    captured_at: str
    snapshot_date: str
    body_paragraph_count: int
    footnote_count: int
    already_archived: bool = False
    replayed: bool = False
    refresh_failed: bool = False
    entry: dict[str, JsonValue]
    draft_snapshots: list[dict[str, JsonValue]] = Field(default_factory=list)


class PreSubmissionCheckResponse(Record):
    project_id: str
    project_title: str = ""
    ready: bool
    ready_status: str
    soft_gate: bool = True
    blocks_submission: bool = False
    soft_gate_notice: str = ""
    counts: dict[str, JsonValue] = Field(default_factory=dict)
    findings: list[dict[str, JsonValue]] = Field(default_factory=list)
    sections: dict[str, JsonValue] = Field(default_factory=dict)
    disclosure_draft: dict[str, JsonValue] = Field(default_factory=dict)
    spoken_summary: str = ""
    work_record_recorded: bool = False
    work_record_entry: dict[str, JsonValue] | None = None


UiResponse = Union[UiPage, UiRedirect]
