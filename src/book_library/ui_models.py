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


WelcomeStepId = Literal["books-folder", "display", "tour", "demo", "ai-assistant"]
WelcomeStatusKind = Literal["pending", "in_progress", "completed", "skipped", "unavailable"]


class WelcomePromptSummary(Record):
    should_auto_open: bool = False
    status: WelcomeStatusKind = "pending"
    current_step: WelcomeStepId = "books-folder"
    step_number: int = 1
    total_steps: int = 5
    first_run_settled: bool = False
    unavailable: bool = False


class SearchData(Record):
    q: str
    selected_focus: str
    mode: str
    filters: dict[str, str]
    focuses: list[Focus]
    result: SearchResult | None
    engine: str
    welcome_prompt: WelcomePromptSummary | None = None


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
    projects: list[dict[str, JsonValue]] = Field(default_factory=list)
    active_courses: list[dict[str, JsonValue]] = Field(default_factory=list)
    course_chats_by_course: dict[str, list[CourseChatLinkCandidate]] = Field(default_factory=dict)
    course_chats_unavailable: bool = False
    course_chats_error: str = ""
    show_archived: bool = False
    message: str = ""
    error: str = ""


class CourseData(Record):
    course: dict[str, JsonValue]
    projects: list[dict[str, JsonValue]] = Field(default_factory=list)
    course_chats: list[CourseChatSummary] = Field(default_factory=list)
    linked_course_chats: list[LinkedChatSummary] = Field(default_factory=list)
    course_chat_retention: CourseChatRetentionInfo | None = None
    course_chats_unavailable: bool = False
    course_chats_error: str = ""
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
    footnote_acknowledgments: list[dict[str, JsonValue]] = Field(default_factory=list)
    footnote_acknowledgments_unavailable: bool = False
    footnote_acknowledgments_error: str = ""
    draft_snapshots: list[dict[str, JsonValue]] = Field(default_factory=list)
    proofreading_passes: list[dict[str, JsonValue]] = Field(default_factory=list)
    assistant_status: dict[str, JsonValue] = Field(default_factory=dict)
    citation_style_profile: dict[str, JsonValue] | None = None
    upload_limits: dict[str, int] = Field(default_factory=dict)
    report: dict[str, JsonValue] | None = None
    footnote_report: dict[str, JsonValue] | None = None
    message: str = ""
    error: str = ""


class FinishSubmitStepItem(Record):
    id: Literal["ready_check", "disclosure", "stamp", "seal", "packet"]
    number: int
    title: str
    optional: bool = False
    status: Literal["done", "needs_attention", "skipped"]
    status_label: Literal["done", "needs attention", "skipped"]
    status_reason: str = ""
    skipped: bool = False


class FinishSubmitData(Record):
    project: dict[str, JsonValue]
    work_record_enabled: bool = False
    work_record_valid: bool = True
    work_record_status: str = "empty"
    work_record_entry_count: int = 0
    work_record_head_seq: int = 0
    work_record_verification_unavailable: bool = False
    work_record_error: str = ""
    state_unavailable: bool = False
    state_error: str = ""
    archived: bool = False
    steps: list[FinishSubmitStepItem] = Field(default_factory=list)
    completed_count: int = 0
    skipped_count: int = 0
    total_steps: int = 5
    resume_step: str = "ready_check"
    last_active_step: str = "ready_check"
    order_guidance: dict[str, JsonValue] = Field(default_factory=dict)
    ready_check: dict[str, JsonValue] = Field(default_factory=dict)
    disclosure: dict[str, JsonValue] = Field(default_factory=dict)
    stamp: dict[str, JsonValue] = Field(default_factory=dict)
    seal: dict[str, JsonValue] = Field(default_factory=dict)
    packet: dict[str, JsonValue] = Field(default_factory=dict)
    upload_limits: dict[str, int] = Field(default_factory=dict)
    message: str = ""
    error: str = ""


class FinishSubmitCheckResponse(Record):
    ok: bool = True
    message: str = ""
    report: dict[str, JsonValue]
    state: FinishSubmitData


class FinishSubmitMutationResponse(Record):
    ok: bool = True
    duplicate: bool = False
    message: str = ""
    entry: dict[str, JsonValue] | None = None
    state: FinishSubmitData


class FinishSubmitStampResponse(Record):
    ok: bool = True
    message: str = ""
    stamp: dict[str, JsonValue]
    state: FinishSubmitData


class FinishSubmitSealResponse(Record):
    ok: bool = True
    message: str = ""
    sealed: dict[str, JsonValue]
    state: FinishSubmitData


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


class ProjectPage(Page):
    page: Literal["project"]
    data: ProjectData


class QuotationCheckPage(Page):
    page: Literal["quotation_check"]
    data: QuotationCheckData


class StudioPage(Page):
    page: Literal["studio"]
    data: StudioData


class FinishSubmitPage(Page):
    page: Literal["finish_submit"]
    data: FinishSubmitData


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
    careful_cost_note: str | None = None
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


class AssistantBudgetRaiseRecord(Record):
    raise_id: str
    period: str
    amount_usd: str
    previous_limit_usd: str
    new_limit_usd: str
    reason: str
    created_at: str
    request_id: str | None = None


class AssistantBudgetMeter(Record):
    accepted: bool = False
    accepted_at: str | None = None
    approval_evidence: str | None = None
    suggested_monthly_usd: str = "10"
    base_monthly_usd: str = "10"
    raised_this_month_usd: str = "0"
    effective_limit_usd: str = "10"
    spent_or_reserved_usd: str = "0"
    remaining_usd: str = "10"
    spent_display: str = "$0.00"
    limit_display: str = "$10"
    remaining_display: str = "$10.00"
    percent_used: float = 0.0
    threshold_level: Literal["normal", "warning_80", "limit_100"] = "normal"
    at_limit: bool = False
    can_spend: bool = False
    paused_reason: str | None = None
    summary_text: str = ""
    announcement_text: str | None = None
    announcement_key: str | None = None
    period: str = ""
    timezone: str = "UTC"
    timezone_inherited: bool = True
    resets_at: str = ""
    requests: int = 0
    actual_tokens: int = 0
    uncertain_reservations: int = 0
    estimated_holds: int = 0
    raises: list[AssistantBudgetRaiseRecord] = Field(default_factory=list)
    suggested_raise_usd: str = "5"
    can_raise: bool = False
    tool_step_cap: int = 8
    careful_cost_note: str | None = None
    unavailable: bool = False
    error: str | None = None


class AssistantBudgetRaiseResponse(Record):
    ok: bool = True
    message: str
    raise_record: AssistantBudgetRaiseRecord
    meter: AssistantBudgetMeter


class AiSettingsData(Record):
    assistant: AiAssistantState
    active_model: AiActiveModel
    credential: AiCredentialStatus
    catalog: AiModelCatalog
    budget: AssistantBudgetMeter
    test_result: AiConnectionTestResult | None = None
    chat_available: bool = True
    message: str = ""
    error: str = ""


class AiSettingsPage(Page):
    page: Literal["ai_settings"]
    data: AiSettingsData


ChatLevelOptionKind = Literal["everyday", "careful", "custom"]


class ChatLevelOption(Record):
    level: ChatLevelOptionKind
    label: str
    description: str
    model_id: str
    display_name: str
    input_usd_per_million: str | None = None
    output_usd_per_million: str | None = None
    cost_note: str | None = None


class ChatAssistantInfo(Record):
    enabled: bool = False
    provider: str = "openai"
    provider_display_name: str = "OpenAI"
    default_level: ChatLevelOptionKind = "everyday"
    credential_present: bool = False
    credential_source_label: str = "Not configured"
    keychain_error: str | None = None
    can_chat: bool = False
    blocker_reason: str = ""
    careful_cost_note: str | None = None
    level_options: list[ChatLevelOption] = Field(default_factory=list)
    instruction_version: str = ""
    instruction_doc_path: str = ""
    catalog_version: str = ""


class ChatToolCallRecord(Record):
    step_number: int
    tool_name: str
    call_id: str | None = None
    status: Literal["completed", "refused", "error"] = "completed"
    status_line: str = ""
    summary: str = ""
    mode: str | None = None
    semantic_active: bool | None = None
    direct_count: int | None = None
    connections_count: int | None = None
    explicit_matches: int | None = None
    inferred_matches: int | None = None
    pointer_count: int = 0
    rule: str | None = None
    policy_source: str | None = None
    work_record_entry_id: str | None = None
    work_record_seq: int | None = None


class ChatPassagePointerLocator(Record):
    kind: str = ""
    value: str = ""
    display: str = ""


class ChatPassagePointer(Record):
    handle: str
    target_kind: str = "passage"
    work_id: str = ""
    passage_id: str | None = None
    unit_id: str | None = None
    selection_id: str | None = None
    section_id: str | None = None
    title: str = ""
    authors: list[str] = Field(default_factory=list)
    heading: str | None = None
    locator: ChatPassagePointerLocator | None = None
    ai_permission: str = "local_only"
    pointer_only: bool = True
    match_kind: str | None = None
    match_label: str | None = None
    scripture_provenance: str | None = None
    scripture_label: str | None = None
    tool_name: str | None = None
    referenced_in_reply: bool = False
    available_locally: bool = False
    read_url: str | None = None
    bookshare_reader_url: str | None = None
    bookshare_id: str | None = None


class ChatSelectionSuggestion(Record):
    id: str
    chat_id: str
    turn_id: str = ""
    home_kind: Literal["private", "project"] = "private"
    project_id: str | None = None
    status: Literal["pending", "confirmed", "dismissed"] = "pending"
    work_id: str = ""
    work_title: str = ""
    unit_id: str = ""
    unit_title: str = ""
    passage_id: str | None = None
    pointer_handle: str | None = None
    ai_permission: str = "local_only"
    pointer_only: bool = True
    reason: str = ""
    available_locally: bool = False
    unavailable_reason: str | None = None
    preview_text: str = ""
    char_count: int = 0
    block_count: int = 0
    locator: ChatPassagePointerLocator | None = None
    attribution: str = ""
    warnings: list[str] = Field(default_factory=list)
    read_url: str | None = None
    bookshare_reader_url: str | None = None
    bookshare_id: str | None = None
    selection_id: str | None = None
    receipt_id: str | None = None
    selection_url: str | None = None
    citation_url: str | None = None
    provenance: str | None = None
    dismiss_reason: str | None = None
    suggestion_work_record_entry_id: str | None = None
    suggestion_work_record_seq: int | None = None
    decision_work_record_entry_id: str | None = None
    decision_work_record_seq: int | None = None
    work_record_entry_id: str | None = None
    work_record_seq: int | None = None
    created_at: str = ""
    decided_at: str | None = None


class ChatCitationDraftComponent(Record):
    citation_id: str = ""
    segment_id: str | None = None
    full_note: str = ""
    short_note: str = ""
    bibliography: str = ""
    ready: bool = False
    needs_review: bool = True
    missing_fields: list[str] = Field(default_factory=list)
    review_fields: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class ChatCitationDraft(Record):
    citation_id: str = ""
    style: str = "chicago-18-notes-bibliography"
    style_name: str = "Chicago 18th edition (Notes and Bibliography)"
    target_scope: str = "passage"
    target_id: str = ""
    segment_id: str | None = None
    work_id: str = ""
    work_title: str = ""
    pointer_handle: str | None = None
    pointer_only: bool = False
    full_note: str = ""
    short_note: str = ""
    bibliography: str = ""
    ready: bool = False
    needs_review: bool = True
    missing_fields: list[str] = Field(default_factory=list)
    review_fields: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    locator: ChatPassagePointerLocator | None = None
    supplied_locator: str | None = None
    local_citation_url: str = ""
    total_component_count: int = 0
    components_truncated: bool = False
    components: list[ChatCitationDraftComponent] = Field(default_factory=list)


class ChatStepCapDecision(Record):
    allowed: bool
    ask_to_continue: bool
    can_continue: bool
    hard_limit_reached: bool
    next_step_number: int
    steps_taken: int
    step_limit: int
    active_ceiling: int
    continuations_granted: int
    max_total_steps: int
    remaining_in_window: int
    remaining_total: int
    prompt_message: str = ""


class ChatPendingContinuation(Record):
    id: str
    chat_id: str
    home_kind: Literal["private", "project"]
    project_id: str | None = None
    request_id: str
    user_turn_id: str | None = None
    provider: str
    requested_model: str
    reported_model: str
    level: ChatLevelOptionKind
    level_label: str
    steps_taken: int
    decision: ChatStepCapDecision
    tool_calls: list[ChatToolCallRecord] = Field(default_factory=list)
    passage_pointers: list[ChatPassagePointer] = Field(default_factory=list)
    suggested_selections: list[ChatSelectionSuggestion] = Field(default_factory=list)
    citation_drafts: list[ChatCitationDraft] = Field(default_factory=list)
    created_at: str
    updated_at: str


class PrivateChatSummary(Record):
    id: str
    home_kind: Literal["private"] = "private"
    title: str
    title_custom: bool = False
    level: ChatLevelOptionKind = "everyday"
    level_label: str = "Everyday"
    turn_count: int = 0
    belongs_to_work_record: Literal[False] = False
    deletable: Literal[True] = True
    created_at: str
    updated_at: str


class PrivateChatTurn(Record):
    id: str
    chat_id: str
    turn_index: int
    role: Literal["user", "assistant"]
    content: str
    provider: str
    model: str
    requested_model: str
    level: ChatLevelOptionKind
    level_label: str
    instruction_version: str
    status: Literal["completed", "stopped", "error"] = "completed"
    finish_reason: str | None = None
    request_id: str | None = None
    usage: dict[str, JsonValue] | None = None
    cost_usd: str | None = None
    cost_basis: str | None = None
    outgoing_check: dict[str, JsonValue] | None = None
    has_restored_withheld: bool = False
    tool_calls: list[ChatToolCallRecord] = Field(default_factory=list)
    passage_pointers: list[ChatPassagePointer] = Field(default_factory=list)
    suggested_selections: list[ChatSelectionSuggestion] = Field(default_factory=list)
    citation_drafts: list[ChatCitationDraft] = Field(default_factory=list)
    created_at: str


class PrivateChatDetail(PrivateChatSummary):
    turns: list[PrivateChatTurn] = Field(default_factory=list)
    pending_continuation: ChatPendingContinuation | None = None


class ChatLinkTargetProject(Record):
    id: str
    title: str
    course_id: str | None = None
    course_title: str | None = None
    work_record_enabled: bool = False


class ChatLinkTargetCourse(Record):
    id: str
    title: str
    term: str = ""


class LinkedChatSummary(Record):
    id: str
    origin_home_kind: Literal["private", "course"]
    source_course_id: str | None = None
    title: str
    level: ChatLevelOptionKind = "everyday"
    level_label: str = "Everyday"
    turn_count: int = 0
    linked_project_id: str
    linked_project_title: str
    linked_at: str
    link_entry_id: str | None = None
    started_project_from_chat: bool = False
    work_record_recorded: bool = False
    deletable: Literal[False] = False
    delete_blocked_reason: str = ""
    created_at: str
    updated_at: str


class CourseChatRetentionInfo(Record):
    retain_until: str | None = None
    evaluated_date: str
    window_state: Literal["active", "elapsed", "unset"]
    deletion_blocked: bool = True
    block_code: str | None = None
    block_reason: str = ""
    status_summary: str = ""
    auto_delete: Literal[False] = False


class CourseChatLinkCandidate(Record):
    id: str
    course_id: str
    title: str
    level: ChatLevelOptionKind = "everyday"
    level_label: str = "Everyday"
    turn_count: int = 0
    created_at: str
    updated_at: str


class ChatWorkspaceResponse(Record):
    chats: list[PrivateChatSummary] = Field(default_factory=list)
    linked_chats: list[LinkedChatSummary] = Field(default_factory=list)
    linkable_projects: list[ChatLinkTargetProject] = Field(default_factory=list)
    linkable_courses: list[ChatLinkTargetCourse] = Field(default_factory=list)
    projects_unavailable: bool = False
    projects_error: str = ""
    active_chat: PrivateChatDetail | None = None
    chats_unavailable: bool = False
    chats_error: str = ""
    assistant: ChatAssistantInfo
    budget: AssistantBudgetMeter


class ChatPageData(ChatWorkspaceResponse):
    message: str = ""
    error: str = ""


class ChatPage(Page):
    page: Literal["chat"]
    data: ChatPageData


class ProjectChatScopeInfo(Record):
    id: str
    title: str
    archived: bool = False
    course_id: str | None = None
    course_title: str | None = None
    work_record_enabled: bool = False
    work_record_valid: bool = True
    work_record_status: str = "empty"
    work_record_entry_count: int = 0
    work_record_error: str = ""
    recording_notice: str = ""


class ProjectChatSummary(Record):
    id: str
    home_kind: Literal["project"] = "project"
    origin_home_kind: Literal["project", "course", "private"] = "project"
    project_id: str
    linked_from_course_id: str | None = None
    linked_from_course_title: str | None = None
    linked_at: str | None = None
    link_entry_id: str | None = None
    started_project_from_chat: bool = False
    title: str
    title_custom: bool = False
    level: ChatLevelOptionKind = "everyday"
    level_label: str = "Everyday"
    turn_count: int = 0
    latest_path_turn_count: int = 0
    recorded_turn_count: int = 0
    branch_count: int = 0
    work_record_enabled: bool = False
    belongs_to_work_record: bool = False
    deletable: bool = False
    delete_blocked_reason: str = ""
    created_at: str
    updated_at: str


class ProjectChatActivityRuleDetail(Record):
    key: Literal["brainstorming_and_qa", "outlining", "draft_feedback", "writing_paper_text"]
    label: str
    description: str
    allowed: bool
    course_allowed: bool | None = None
    project_allowed: bool | None = None
    source: Literal["course", "project", "course_and_project", "overridden", "none"]
    source_label: str
    enforcement: Literal["instruction"] = "instruction"
    enforcement_label: str
    blocked_by_forbid_all_ai: bool = False


class ProjectChatPolicyInfo(Record):
    scope_kind: Literal["project", "course"] = "project"
    scope_id: str
    scope_title: str
    course_id: str | None = None
    course_title: str | None = None
    forbid_all_ai: bool = False
    forbid_all_ai_source: Literal["course", "project", "course_and_project", "overridden", "none"] = "none"
    forbid_all_ai_source_label: str = "None"
    forbid_all_ai_reason: str | None = None
    forbid_proofreading: bool = False
    forbid_proofreading_source: Literal["course", "project", "course_and_project", "overridden", "none"] = "none"
    forbid_proofreading_source_label: str = "None"
    tool_rule_enforcement_label: str
    activity_rule_enforcement_label: str
    activity_rule_enforcement_note: str
    activity_rules: list[ProjectChatActivityRuleDetail] = Field(default_factory=list)
    effective_activity_rules: dict[str, bool] = Field(default_factory=dict)
    activity_rule_sources: dict[str, str] = Field(default_factory=dict)
    disallowed_activity_rules: list[str] = Field(default_factory=list)
    allowed_activity_rules: list[str] = Field(default_factory=list)
    syllabus_ai_statement: str = ""
    project_ai_policy_text: str = ""
    effective_citation_style: str = "turabian"
    effective_citation_style_label: str = "Turabian"
    active_override_count: int = 0
    active_override_rules: list[str] = Field(default_factory=list)


class ProjectChatPolicyDecline(Record):
    rule: str
    rule_label: str
    policy_source: str
    policy_source_label: str
    enforcement: Literal["instruction", "code"] = "instruction"
    enforcement_label: str
    reason: str
    offered_alternative: str = ""
    syllabus_statement_present: bool = False
    syllabus_statement_quoted: bool = False
    tool_call_id: str | None = None
    work_record_entry_id: str | None = None
    work_record_seq: int | None = None


class ProjectChatTurn(Record):
    id: str
    chat_id: str
    turn_index: int
    role: Literal["user", "assistant"]
    content: str
    provider: str
    model: str
    requested_model: str
    level: ChatLevelOptionKind
    level_label: str
    instruction_version: str
    status: Literal["completed", "stopped", "failed", "interrupted", "error"] = "completed"
    reply_received: bool = True
    status_reason: str | None = None
    finish_reason: str | None = None
    request_id: str | None = None
    parent_turn_id: str | None = None
    replaces_turn_id: str | None = None
    regenerates_turn_id: str | None = None
    work_record_entry_id: str | None = None
    work_record_seq: int | None = None
    work_record_recorded: bool = False
    linked_after_the_fact: bool = False
    linked_at: str | None = None
    link_entry_id: str | None = None
    usage: dict[str, JsonValue] | None = None
    cost_usd: str | None = None
    cost_basis: str | None = None
    outgoing_check: dict[str, JsonValue] | None = None
    has_restored_withheld: bool = False
    policy_declines: list[ProjectChatPolicyDecline] = Field(default_factory=list)
    tool_calls: list[ChatToolCallRecord] = Field(default_factory=list)
    passage_pointers: list[ChatPassagePointer] = Field(default_factory=list)
    suggested_selections: list[ChatSelectionSuggestion] = Field(default_factory=list)
    citation_drafts: list[ChatCitationDraft] = Field(default_factory=list)
    created_at: str
    branch_index: int = 1
    branch_count: int = 1
    sibling_turn_ids: list[str] = Field(default_factory=list)
    on_latest_path: bool = True
    has_assistant_reply: bool = False


class ProjectChatDetail(ProjectChatSummary):
    turns: list[ProjectChatTurn] = Field(default_factory=list)
    all_turns: list[ProjectChatTurn] = Field(default_factory=list)
    latest_path_turn_ids: list[str] = Field(default_factory=list)
    pending_continuation: ChatPendingContinuation | None = None


class ProjectChatWorkspaceResponse(Record):
    project: ProjectChatScopeInfo
    policy: ProjectChatPolicyInfo
    chats: list[ProjectChatSummary] = Field(default_factory=list)
    active_chat: ProjectChatDetail | None = None
    chats_unavailable: bool = False
    chats_error: str = ""
    assistant: ChatAssistantInfo
    budget: AssistantBudgetMeter


class ProjectChatPageData(ProjectChatWorkspaceResponse):
    message: str = ""
    error: str = ""


class ProjectChatPage(Page):
    page: Literal["project_chat"]
    data: ProjectChatPageData


class CourseChatScopeInfo(Record):
    id: str
    title: str
    term: str = ""
    archived: bool = False
    retain_until: str | None = None
    retention: CourseChatRetentionInfo


class CourseChatSummary(Record):
    id: str
    home_kind: Literal["course"] = "course"
    origin_home_kind: Literal["course"] = "course"
    course_id: str
    title: str
    title_custom: bool = False
    level: ChatLevelOptionKind = "everyday"
    level_label: str = "Everyday"
    turn_count: int = 0
    latest_path_turn_count: int = 0
    branch_count: int = 0
    deletable: bool = False
    delete_blocked_reason: str = ""
    retention_window_state: Literal["active", "elapsed", "unset"] = "unset"
    retain_until: str | None = None
    created_at: str
    updated_at: str


class CourseChatDetail(CourseChatSummary):
    turns: list[ProjectChatTurn] = Field(default_factory=list)
    all_turns: list[ProjectChatTurn] = Field(default_factory=list)
    latest_path_turn_ids: list[str] = Field(default_factory=list)


class CourseChatWorkspaceResponse(Record):
    course: CourseChatScopeInfo
    policy: ProjectChatPolicyInfo
    chats: list[CourseChatSummary] = Field(default_factory=list)
    linked_chats: list[LinkedChatSummary] = Field(default_factory=list)
    course_projects: list[ChatLinkTargetProject] = Field(default_factory=list)
    active_chat: CourseChatDetail | None = None
    chats_unavailable: bool = False
    chats_error: str = ""
    assistant: ChatAssistantInfo
    budget: AssistantBudgetMeter


class CourseChatPageData(CourseChatWorkspaceResponse):
    message: str = ""
    error: str = ""


class CourseChatPage(Page):
    page: Literal["course_chat"]
    data: CourseChatPageData


class StatusPage(Page):
    page: Literal["status"]
    data: StatusData


class EvaluationPage(Page):
    page: Literal["evaluation"]
    data: EvaluationData


class IllustrationPage(Page):
    page: Literal["illustration"]
    data: IllustrationData


class WelcomeStepItem(Record):
    id: WelcomeStepId
    number: int
    title: str
    short_title: str
    summary: str
    completed: bool = False
    current: bool = False


class WelcomeBooksFolderInfo(Record):
    current_path: str
    chosen_path: str
    pending_switch: bool = False
    exists: bool = False
    writable: bool = False
    confirmed: bool = False
    book_count: int | None = None
    root_source: str = "default"
    binding_available: bool = False
    env_override_active: bool = False


class WelcomeAssistantSummary(Record):
    enabled: bool = False
    provider: str = "openai"
    budget_accepted: bool = False
    unavailable: bool = False
    all_paid_features_off: bool = True
    settings_url: str = "/settings/ai"


class WelcomeData(Record):
    status: Literal["pending", "in_progress", "completed", "skipped"] = "pending"
    first_run_settled: bool = False
    should_auto_open: bool = False
    existing_library: bool = False
    is_demo: bool = False
    current_step: WelcomeStepId = "books-folder"
    step_number: int = 1
    total_steps: int = 5
    completed_steps: list[WelcomeStepId] = Field(default_factory=list)
    steps: list[WelcomeStepItem] = Field(default_factory=list)
    completed_at: str | None = None
    skipped_at: str | None = None
    state_unavailable: bool = False
    state_error: str = ""
    books_folder: WelcomeBooksFolderInfo
    assistant: WelcomeAssistantSummary


class WelcomePage(Page):
    page: Literal["welcome"]
    data: WelcomeData


class HelpData(Record):
    welcome: WelcomeData
    books_folder_path: str
    book_count: int | None = None
    assistant_enabled: bool = False
    all_paid_features_off: bool = True


class HelpPage(Page):
    page: Literal["help"]
    data: HelpData


class WelcomeMutationResponse(Record):
    ok: bool = True
    message: str
    welcome: WelcomeData


class WelcomeDemoBookInfo(Record):
    id: str = ""
    title: str
    author: str
    description: str


class WelcomeDemoOverviewResponse(Record):
    read_only: Literal[True] = True
    paid_features_off: Literal[True] = True
    notice: str
    book: WelcomeDemoBookInfo
    sample_queries: list[str] = Field(default_factory=list)


class WelcomeDemoMatch(Record):
    id: str
    title: str
    attribution: str = ""
    location: str = ""
    text: str


class WelcomeDemoSearchResponse(Record):
    query: str
    engine: Literal["exact"] = "exact"
    read_only: Literal[True] = True
    paid_features_off: Literal[True] = True
    matches: list[WelcomeDemoMatch] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class WelcomeDemoBlock(Record):
    id: str = ""
    kind: str = "paragraph"
    text: str = ""
    location: str = ""
    selected: bool = False


class WelcomeDemoReadResponse(Record):
    passage_id: str
    title: str = ""
    attribution: str = ""
    location: str = ""
    text: str = ""
    blocks: list[WelcomeDemoBlock] = Field(default_factory=list)
    read_only: Literal[True] = True


class WelcomeDemoCiteResponse(Record):
    passage_id: str
    full_note: str = ""
    short_note: str = ""
    bibliography: str = ""
    warnings: list[str] = Field(default_factory=list)
    read_only: Literal[True] = True


class ErrorPage(Page):
    page: Literal["error"]
    data: ErrorData


UiPage = Annotated[Union[
    SearchPage, BooksPage, BookPage, ReadPage, UnitPage, SelectionPage,
    SelectionResolvePage,
    CitationPage, UnitCitationPage, BibliographyPage, ReviewPage,
    IntakeListPage, IntakeDetailPage, TaxonomyPage, TaxonomyBooksPage,
    TaxonomyTermPage, FocusesPage, FocusPage, FocusBooksPage, MetadataPage,
    HistoryPage, ProjectsPage, CoursePage, ProjectPage,
    QuotationCheckPage, StudioPage, FinishSubmitPage, ScripturePage, AiSettingsPage, ChatPage,
    ProjectChatPage, CourseChatPage,
    StatusPage, EvaluationPage, IllustrationPage, WelcomePage, HelpPage, ErrorPage,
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
    footnote_report: dict[str, JsonValue]
    acknowledgments: list[dict[str, JsonValue]] = Field(default_factory=list)
    acknowledgments_unavailable: bool = False
    acknowledgments_error: str = ""
    footnote_acknowledgments: list[dict[str, JsonValue]] = Field(default_factory=list)
    footnote_acknowledgments_unavailable: bool = False
    footnote_acknowledgments_error: str = ""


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


class StudioProofreadResponse(BaseModel):
    ok: bool
    message: str
    pass_id: str
    proofread_pass: dict[str, JsonValue]
    withheld_quotation_count: int = 0
    dropped_quotation_edits_count: int = 0
    chunk_count: int = 1
    warnings: list[str] = Field(default_factory=list)
    token_usage: dict[str, JsonValue] = Field(default_factory=dict)
    cost_usd: str = ""
    replayed: bool = False
    refresh_failed: bool = False
    draft_snapshots: list[dict[str, JsonValue]] = Field(default_factory=list)
    proofreading_passes: list[dict[str, JsonValue]] = Field(default_factory=list)


class StudioProofreadDecisionResponse(BaseModel):
    ok: bool
    message: str
    pass_id: str
    proofread_pass: dict[str, JsonValue]
    entry: dict[str, JsonValue]
    replayed: bool = False
    refresh_failed: bool = False
    proofreading_passes: list[dict[str, JsonValue]] = Field(default_factory=list)


class StudioProofreadReconcileResponse(BaseModel):
    ok: bool
    message: str
    pass_id: str
    reconciliation: dict[str, JsonValue]
    proofread_pass: dict[str, JsonValue]
    entry: dict[str, JsonValue]
    replayed: bool = False
    refresh_failed: bool = False
    proofreading_passes: list[dict[str, JsonValue]] = Field(default_factory=list)


class StudioProofreadConfirmResponse(BaseModel):
    ok: bool
    message: str
    pass_id: str
    confirmed_count: int
    unresolved_count: int
    proofread_pass: dict[str, JsonValue]
    entry: dict[str, JsonValue]
    replayed: bool = False
    refresh_failed: bool = False
    proofreading_passes: list[dict[str, JsonValue]] = Field(default_factory=list)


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


OutgoingInputKind = Literal["chat_message", "work_note", "draft", "text"]
OutgoingFormat = Literal["auto", "plain", "txt", "markdown", "md", "docx"]
OutgoingDecision = Literal["withhold", "remove"]
OutgoingEventType = Literal[
    "outgoing_check_match_found",
    "outgoing_text_removed",
    "outgoing_text_withheld",
]


class OutgoingCheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: str | None = None
    draft_base64: str | None = None
    fmt: OutgoingFormat = "auto"
    filename: str = ""
    input_kind: OutgoingInputKind = "text"
    project_id: str | None = None
    record_events: bool = False
    request_id: str | None = None


class OutgoingPrepareRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: str | None = None
    draft_base64: str | None = None
    fmt: OutgoingFormat = "auto"
    filename: str = ""
    input_kind: OutgoingInputKind = "text"
    decision: OutgoingDecision | None = None
    match_decisions: dict[str, OutgoingDecision] | None = None
    project_id: str | None = None
    record_events: bool = False
    request_id: str | None = None


class OutgoingRestoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    restore_map: dict[str, JsonValue]
    text: str | None = None
    proposals: JsonValue | None = None


class OutgoingEventRecordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    event_type: OutgoingEventType
    check_id: str
    input_kind: OutgoingInputKind = "text"
    draft_name: str = ""
    matches: list[dict[str, JsonValue]]
    total_match_count: int | None = None
    handled_count: int | None = None
    matches_truncated: bool = False
    receipt: str
    request_id: str | None = None
    require_enabled: bool = False


class OutgoingSegment(BaseModel):
    area: str
    index: int
    note_id: str | None = None
    draft_location: str
    start: int
    end: int


class OutgoingMatchSource(BaseModel):
    work_id: str
    work_title: str
    author: str
    editors: str = ""
    contributor_role: Literal["author", "editor", "unknown"] = "author"
    section_id: str
    section_title: str
    passage_id: str
    ai_permission: Literal["local_only"]
    permission_origin: str
    permission_reason: str


class OutgoingMatchLocator(BaseModel):
    rung: str
    display: str
    value: str
    origin: str
    origin_label: str
    uses_page_witness: bool
    verified: bool | None = None


class OutgoingMatchSpan(BaseModel):
    start: int
    end: int
    length: int
    area: str
    paragraph_index: int | None = None
    note_id: str | None = None
    draft_location: str
    segment_start: int
    segment_end: int
    matched_text: str
    matched_text_sha256: str


class OutgoingAdditionalSource(BaseModel):
    source: OutgoingMatchSource
    locator: OutgoingMatchLocator
    span_start: int
    span_end: int


class OutgoingMatch(BaseModel):
    match_id: str
    number: int
    placeholder: str
    match_kind: Literal["exact", "near_exact"]
    matched_word_count: int
    similarity: float
    alterations_tolerated: list[str] = Field(default_factory=list)
    source: OutgoingMatchSource
    locator: OutgoingMatchLocator
    additional_sources: list[OutgoingAdditionalSource] = Field(default_factory=list)
    span: OutgoingMatchSpan


class OutgoingCoverage(BaseModel):
    scope: Literal["indexed_local_only_quotations"]
    local_only_work_count: int
    indexed_local_only_work_count: int
    unindexed_local_only_work_count: int
    stale_local_only_work_count: int = 0
    index_available: bool
    incomplete: bool = False
    matches_paraphrase: Literal[False]
    scope_note: str
    warnings: list[str] = Field(default_factory=list)


class OutgoingEventPayload(BaseModel):
    event_type: OutgoingEventType
    category: Literal["record_event"]
    attestation: Literal["system_recorded"]
    summary: str
    details: dict[str, JsonValue]
    receipt: str | None = None


class OutgoingRestoreSpan(BaseModel):
    start: int
    end: int


class OutgoingRestoreEntry(BaseModel):
    number: int
    placeholder: str
    original_text: str
    original_sha256: str
    original_span: OutgoingRestoreSpan
    withheld_span: OutgoingRestoreSpan
    area: str
    draft_location: str
    source_work_id: str
    source_passage_id: str


class OutgoingRestoreMap(BaseModel):
    schema_version: Literal[1]
    check_id: str
    original_sha256: str
    withheld_sha256: str
    original_length: int
    withheld_length: int
    entries: list[OutgoingRestoreEntry] = Field(default_factory=list)


class OutgoingCheckResponse(BaseModel):
    check_id: str
    input_kind: OutgoingInputKind
    draft_format: str
    draft_name: str
    checked_text_sha256: str
    checked_char_count: int
    checked_word_count: int
    extracted_text: str
    segments: list[OutgoingSegment] = Field(default_factory=list)
    has_matches: bool
    match_count: int
    truncated: bool = False
    matches: list[OutgoingMatch] = Field(default_factory=list)
    allowed_decisions: list[OutgoingDecision] = Field(default_factory=list)
    allow_send_anyway: Literal[False] = False
    coverage: OutgoingCoverage
    events: list[OutgoingEventPayload] = Field(default_factory=list)
    recorded_entries: list[dict[str, JsonValue]] = Field(default_factory=list)


class OutgoingPrepareResponse(BaseModel):
    ready_to_send: bool
    action_required: bool
    decision: Literal["clear", "pending", "withhold", "remove", "mixed"]
    allow_send_anyway: Literal[False] = False
    prepared_text: str | None = None
    withheld_count: int = 0
    removed_count: int = 0
    restore_map: OutgoingRestoreMap | None = None
    check: OutgoingCheckResponse
    events: list[OutgoingEventPayload] = Field(default_factory=list)
    recorded_entries: list[dict[str, JsonValue]] = Field(default_factory=list)


class OutgoingAlteredPlaceholder(BaseModel):
    path: str
    number: int | None = None
    placeholder: str
    reason: str


class OutgoingRestoreResponse(BaseModel):
    restored_text: str | None = None
    restored_proposals: JsonValue | None = None
    restored_count: int = 0
    restored_numbers: list[int] = Field(default_factory=list)
    unmatched_placeholders: list[str] = Field(default_factory=list)
    altered_placeholders: list[OutgoingAlteredPlaceholder] = Field(default_factory=list)
    touches_withheld_quotations: bool = False
    warnings: list[str] = Field(default_factory=list)


class OutgoingEventRecordResponse(BaseModel):
    recorded: bool
    project_id: str
    project_title: str = ""
    work_record_enabled: bool
    event_type: OutgoingEventType
    message: str
    entry: dict[str, JsonValue] | None = None


class ChatCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    title: str | None = None
    level: ChatLevelOptionKind | None = None


class ChatRenameRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    title: str


class ChatLevelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    level: ChatLevelOptionKind


class ChatDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    confirmed: bool


class ChatDeleteResponse(Record):
    ok: bool = True
    deleted_id: str
    deleted_title: str
    message: str


class ChatCancelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    request_id: str


class ChatCancelResponse(Record):
    ok: bool = True
    found: bool
    cancelled: bool
    request_id: str
    chat_id: str


class ChatSendRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    message: str
    level: ChatLevelOptionKind | None = None
    outgoing_decision: OutgoingDecision | None = None
    match_decisions: dict[str, OutgoingDecision] | None = None
    request_id: str | None = None


class ChatOutgoingPrompt(Record):
    check_id: str
    match_count: int
    matches: list[OutgoingMatch] = Field(default_factory=list)
    allowed_decisions: list[OutgoingDecision] = Field(default_factory=list)
    allow_send_anyway: Literal[False] = False
    scope_note: str
    coverage: OutgoingCoverage


ChatContinueAction = Literal["continue", "finish_now", "stop"]


class ChatContinueRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    continuation_id: str
    action: ChatContinueAction = "continue"
    request_id: str | None = None


class ChatSendResponse(Record):
    status: Literal["completed", "stopped", "outgoing_check_required", "ask_to_continue"]
    allow_send_anyway: Literal[False] = False
    outgoing_check: ChatOutgoingPrompt | None = None
    pending_continuation: ChatPendingContinuation | None = None
    request_id: str = ""
    chat: PrivateChatDetail | None = None
    user_turn: PrivateChatTurn | None = None
    assistant_turn: PrivateChatTurn | None = None
    budget: AssistantBudgetMeter | None = None
    settlement: dict[str, JsonValue] | None = None
    message: str = ""


class ProjectChatSendRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    message: str
    level: ChatLevelOptionKind | None = None
    parent_turn_id: str | None = None
    replaces_turn_id: str | None = None
    outgoing_decision: OutgoingDecision | None = None
    match_decisions: dict[str, OutgoingDecision] | None = None
    request_id: str | None = None


class ProjectChatRegenerateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    turn_id: str
    level: ChatLevelOptionKind | None = None
    outgoing_decision: OutgoingDecision | None = None
    match_decisions: dict[str, OutgoingDecision] | None = None
    request_id: str | None = None


class ProjectChatSendResponse(Record):
    status: Literal["completed", "stopped", "failed", "outgoing_check_required", "ask_to_continue"]
    allow_send_anyway: Literal[False] = False
    outgoing_check: ChatOutgoingPrompt | None = None
    pending_continuation: ChatPendingContinuation | None = None
    request_id: str = ""
    chat: ProjectChatDetail | None = None
    user_turn: ProjectChatTurn | None = None
    assistant_turn: ProjectChatTurn | None = None
    budget: AssistantBudgetMeter | None = None
    policy: ProjectChatPolicyInfo | None = None
    settlement: dict[str, JsonValue] | None = None
    message: str = ""


class ChatSuggestionConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    request_id: str | None = None


class ChatSuggestionDismissRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    reason: str | None = None
    request_id: str | None = None


class PrivateChatSuggestionDecisionResponse(Record):
    ok: bool = True
    status: Literal["confirmed", "dismissed"]
    already_decided: bool = False
    suggestion: ChatSelectionSuggestion
    selection: dict[str, JsonValue] | None = None
    chat: PrivateChatDetail
    message: str = ""


class ProjectChatSuggestionDecisionResponse(Record):
    ok: bool = True
    status: Literal["confirmed", "dismissed"]
    already_decided: bool = False
    suggestion: ChatSelectionSuggestion
    selection: dict[str, JsonValue] | None = None
    chat: ProjectChatDetail
    message: str = ""


class CourseChatSendResponse(Record):
    status: Literal["completed", "stopped", "failed", "outgoing_check_required"]
    allow_send_anyway: Literal[False] = False
    outgoing_check: ChatOutgoingPrompt | None = None
    request_id: str = ""
    chat: CourseChatDetail | None = None
    user_turn: ProjectChatTurn | None = None
    assistant_turn: ProjectChatTurn | None = None
    budget: AssistantBudgetMeter | None = None
    policy: ProjectChatPolicyInfo | None = None
    settlement: dict[str, JsonValue] | None = None
    message: str = ""


class ChatLinkToProjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    project_id: str
    request_id: str | None = None


class CourseChatStartProjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    title: str
    description: str = ""
    ai_policy: str = ""
    work_record_enabled: bool | None = None
    retain_until: str | None = None
    request_id: str | None = None


class PrivateChatStartProjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    title: str
    course_id: str | None = None
    description: str = ""
    ai_policy: str = ""
    work_record_enabled: bool | None = None
    retain_until: str | None = None
    request_id: str | None = None


class ChatProjectLinkInfo(Record):
    chat_id: str
    project_id: str
    source_home_kind: Literal["course", "private"]
    source_course_id: str | None = None
    linked_at: str
    started_project_from_chat: bool = False
    work_record_recorded: bool = False
    link_entry_id: str | None = None
    link_entry_seq: int | None = None
    linked_turn_count: int = 0
    replayed: bool = False


class ChatLinkResponse(Record):
    ok: bool = True
    replayed: bool = False
    message: str
    project_id: str
    project_title: str
    course_id: str | None = None
    work_record_enabled: bool = False
    chat: ProjectChatDetail
    link: ChatProjectLinkInfo


class ChatStartProjectResponse(Record):
    ok: bool = True
    replayed: bool = False
    message: str
    project: dict[str, JsonValue]
    project_id: str
    project_title: str
    course_id: str | None = None
    work_record_enabled: bool = False
    chat: ProjectChatDetail
    link: ChatProjectLinkInfo


ProjectsData.model_rebuild()
CourseData.model_rebuild()
UiResponse = Union[UiPage, UiRedirect]
