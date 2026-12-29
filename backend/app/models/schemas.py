from __future__ import annotations

import re
import urllib.parse
from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, Field, PrivateAttr, field_validator

SummaryLens = Literal["default", "concise", "deep", "study", "action", "critical", "chat_minutes", "translate"]
AiActionKind = Literal["checklist", "flashcards", "counter_questions"]
PromptStudioPreset = Literal["balanced", "concise", "research", "action", "study", "critical"]
AuditMode = Literal["balanced", "deep", "fast"]


class AiDirective(BaseModel):
    lens: SummaryLens = "default"
    modifiers: list[Literal["critical", "action", "study", "translate", "compare"]] = Field(
        default_factory=list
    )
    instruction: str = Field(default="", max_length=500)
    target_language: str | None = Field(default=None, max_length=32)
    collection_hint: str | None = Field(default=None, max_length=64)
    remind_hint: str | None = Field(default=None, max_length=64)
    raw_tokens: list[str] = Field(default_factory=list)


class PromptTuning(BaseModel):
    preset: PromptStudioPreset = "balanced"
    length: Literal["short", "normal", "long"] = "normal"
    preserve_numbers: bool = True
    preserve_quotes: bool = True
    detect_promotion: bool = True
    counterpoints: Literal["off", "auto", "always"] = "auto"
    todo_mode: Literal["off", "explicit", "suggest"] = "explicit"
    audit_mode: AuditMode = "balanced"
    instruction: str = Field(default="", max_length=2000)


class PromptStudioConfig(BaseModel):
    global_tuning: PromptTuning = Field(default_factory=PromptTuning)
    scenario_tunings: dict[str, PromptTuning] = Field(default_factory=dict)
    user_profile: str = Field(default="", max_length=1000)


class PromptStudioUpdateRequest(BaseModel):
    global_tuning: PromptTuning | None = None
    scenario_tunings: dict[str, PromptTuning] | None = None
    user_profile: str | None = Field(default=None, max_length=1000)


class PromptStudioResetRequest(BaseModel):
    scenario: str | None = Field(default=None, max_length=64)


class PromptStudioPreviewRequest(BaseModel):
    scenario: str = Field(default="text", min_length=1, max_length=64)
    tuning: PromptTuning = Field(default_factory=PromptTuning)
    user_profile: str = Field(default="", max_length=1000)


class PromptStudioPreviewResponse(BaseModel):
    scenario: str
    system_prompt: str
    user_prompt: str
    prompt_hash: str
    input_hash: str


# ==============================================================================
# Structured JSON Summary Block Protocol (schema_version = 1)
# ==============================================================================


class KeyPointsBlock(BaseModel):
    type: Literal["key_points"] = "key_points"
    title: str = "核心要点"
    items: list[str] = Field(default_factory=list)


class TimelineEntry(BaseModel):
    time_sec: int = Field(ge=0)
    time_label: str
    summary: str


class TimelineBlock(BaseModel):
    type: Literal["timeline"] = "timeline"
    title: str = "视频章节大纲"
    bvid: str | None = None
    youtube_id: str | None = None
    items: list[TimelineEntry] = Field(default_factory=list)


class CommentsInsightBlock(BaseModel):
    type: Literal["comments_insight"] = "comments_insight"
    title: str = "热评避坑与补充"
    sentiment: str = ""
    items: list[str] = Field(default_factory=list)


class EntityEntry(BaseModel):
    label: str
    value: str


class EntitiesBlock(BaseModel):
    type: Literal["entities"] = "entities"
    title: str = "关键信息提取"
    items: list[EntityEntry] = Field(default_factory=list)


class NoteHighlightBlock(BaseModel):
    type: Literal["note_highlight"] = "note_highlight"
    title: str = "个人批注与原味灵感"
    content: str = ""


class MarkdownFallbackBlock(BaseModel):
    type: Literal["markdown_fallback"] = "markdown_fallback"
    title: str = "AI 总结"
    markdown: str = ""


SummaryBlock = Annotated[
    Union[
        KeyPointsBlock,
        TimelineBlock,
        CommentsInsightBlock,
        EntitiesBlock,
        NoteHighlightBlock,
        MarkdownFallbackBlock,
    ],
    Field(discriminator="type"),
]


class ExtractedTodo(BaseModel):
    title: str
    due_hint: str | None = None
    due_date: str | None = None
    priority: Literal["low", "normal", "high"] = "normal"


class SummaryOutput(BaseModel):
    schema_version: int = 1
    title: str = "未命名情报"
    category: str = "未分类"
    tags: list[str] = Field(default_factory=list)
    tldr: str = ""
    blocks: list[SummaryBlock] = Field(default_factory=list)
    extracted_todos: list[ExtractedTodo] = Field(default_factory=list)
    search_keywords: str = ""
    suggested_questions: list[str] = Field(default_factory=list)


class QualityAuditOutput(BaseModel):
    _skipped: bool = PrivateAttr(default=False)
    schema_version: int = 1
    quality_level: Literal["high", "normal", "low", "caution"] = "normal"
    signal_score: int = Field(default=3, ge=1, le=5)
    verdict_reason: str = ""
    red_flags: list[str] = Field(default_factory=list)
    fact_check: str = ""
    critical_counterpoints: list[str] = Field(default_factory=list)
    safety_warning: str = ""
    ad_promo_likelihood: Literal["none", "suspected", "confirmed"] = "none"
    evidence_scope: Literal["full", "partial", "summary_only", "visual"] | None = None
    blind_spots: list[str] = Field(default_factory=list)
    evidence_quotes: list[str] = Field(default_factory=list)


# ==============================================================================
# Structured JSON Digest Protocol (Daily / Weekly)
# ==============================================================================


class DigestCategoryStat(BaseModel):
    name: str
    count: int
    percent: int


class DigestStats(BaseModel):
    total_items: int = 0
    by_source: dict[str, int] = Field(default_factory=dict)
    by_category: list[DigestCategoryStat] = Field(default_factory=list)


class DigestTopPick(BaseModel):
    item_id: str
    title: str
    reason: str


class DigestThemeCluster(BaseModel):
    theme: str
    summary: str
    item_ids: list[str] = Field(default_factory=list)


class DigestTodoHighlight(BaseModel):
    todo_id: str | None = None
    title: str
    due_hint: str | None = None
    is_completed: bool = False


class DigestBlocks(BaseModel):
    schema_version: int = 1
    digest_type: Literal["daily", "weekly"] = "daily"
    title: str = ""
    overview: str = ""
    stats: DigestStats = Field(default_factory=DigestStats)
    top_picks: list[DigestTopPick] = Field(default_factory=list)
    theme_clusters: list[DigestThemeCluster] = Field(default_factory=list)
    todo_highlights: list[DigestTodoHighlight] = Field(default_factory=list)
    insights: list[dict[str, Any]] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)


# ==============================================================================
# REST API Request / Response Models
# ==============================================================================


class IngestRequest(BaseModel):
    connector: str = Field(default="app_manual", max_length=64)
    source_type: str | None = Field(default=None, max_length=32)
    raw_url: str | None = Field(default=None, max_length=4096)
    raw_text: str | None = Field(default=None, max_length=100_000)
    user_note: str | None = Field(default=None, max_length=4000)
    external_msg_id: str | None = Field(default=None, max_length=256)
    collection_id: str | None = Field(default=None, max_length=64)
    force_duplicate: bool = False
    append_note_on_duplicate: bool = False
    ai_directive: AiDirective | None = None

    @field_validator("raw_url")
    @classmethod
    def _validate_raw_url(cls, v: str | None) -> str | None:
        if v is None:
            return None
        s = v.strip()
        if not s:
            return None
        parsed = urllib.parse.urlparse(s)
        if (parsed.scheme or "").lower() not in ("http", "https") or not parsed.netloc:
            raise ValueError("链接必须是有效的 http:// 或 https:// 地址")
        return s


class IngestResponse(BaseModel):
    item_id: str
    status: str
    source_type: str
    deduplicated: bool = False
    existing_title: str | None = None
    existing_created_at: str | None = None
    note_appended: bool = False


class BatchIngestRequest(BaseModel):
    items: list[IngestRequest] = Field(..., min_length=1, max_length=10)


class BatchIngestResponse(BaseModel):
    results: list[IngestResponse]


class IngestReceiptResponse(BaseModel):
    found: bool
    external_msg_id: str
    item_id: str | None = None
    status: str | None = None
    source_type: str | None = None


class PerspectiveRequest(BaseModel):
    force: bool = False
    instruction: str = ""
    include_images: bool | None = None


class PerspectiveResponse(BaseModel):
    result_id: str
    item_id: str
    lens: SummaryLens
    status: str
    cached: bool = False
    summary: SummaryOutput | None = None
    error_code: str | None = None
    updated_at: str | None = None


class PerspectiveListResponse(BaseModel):
    item_id: str
    default_lens: str = "default"
    perspectives: list[PerspectiveResponse] = Field(default_factory=list)
    actions: dict[str, dict[str, Any]] = Field(default_factory=dict)


class AiActionRequest(BaseModel):
    action: AiActionKind
    instruction: str = ""
    force: bool = False


class AiActionResponse(BaseModel):
    result_id: str
    item_id: str
    action: AiActionKind
    status: str
    cached: bool = False
    data: dict[str, Any] = Field(default_factory=dict)
    error_code: str | None = None
    updated_at: str | None = None


class TodoResponse(BaseModel):
    id: str
    is_manual: bool = False
    item_id: str | None = None
    item_title: str | None = None
    item_source_type: str | None = None
    title: str
    due_hint: str | None = None
    due_date: str | None = None
    priority: str = "normal"
    is_completed: bool = False
    completed_at: str | None = None
    created_at: str
    updated_at: str


class TodoCreateRequest(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    item_id: str | None = None
    due_hint: str | None = Field(default=None, max_length=120)
    due_date: str | None = Field(default=None, max_length=32)
    priority: Literal["low", "normal", "high"] = "normal"

    @field_validator("title")
    @classmethod
    def _non_blank_title(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("待办内容不能为空")
        return s


class ReplacedTodo(BaseModel):
    id: str
    item_id: str
    item_title: str | None
    title: str
    due_hint: str | None
    due_date: str | None
    priority: str
    created_at: str
    replaced_at: str
    origin: Literal["summary", "snapshot"]


class TodoUpdateRequest(BaseModel):
    keep: Literal[True] | None = None
    title: str | None = Field(default=None, max_length=300)
    due_hint: str | None = Field(default=None, max_length=120)
    due_date: str | None = Field(default=None, max_length=32)
    priority: Literal["low", "normal", "high"] | None = None
    is_completed: bool | None = None

    @field_validator("title")
    @classmethod
    def _non_blank_opt_title(cls, v: str | None) -> str | None:
        if v is None:
            return None
        s = v.strip()
        if not s:
            raise ValueError("待办内容不能为空")
        return s


class ItemListItem(BaseModel):
    id: str
    connector: str
    source_type: str
    status: str
    degraded_reason: str | None = None
    summary_degraded_reason: str | None = None
    audit_status: str | None = None
    audit_attempts: int = 0
    audit_next_retry_at: str | None = None
    audit_error: str | None = None
    audit_input_fingerprint: str | None = None
    error_message: str | None = None
    raw_url: str | None = None
    canonical_url: str | None = None
    user_note: str | None = None
    thumb_path: str | None = None
    parsed_title: str | None = None
    summary_tldr: str | None = None
    category: str = "未分类"
    tags: list[str] = Field(default_factory=list)
    is_read: bool = False
    is_starred: bool = False
    is_archived: bool = False
    remind_at: str | None = None
    last_reviewed_at: str | None = None
    review_count: int = 0
    has_snapshot: bool = False
    quality_level: str | None = None
    signal_score: int | None = None
    verdict_reason: str | None = None
    red_flags: list[str] = Field(default_factory=list)
    quality_override: bool = False
    created_at: str
    updated_at: str


class ItemListResponse(BaseModel):
    items: list[ItemListItem]
    total: int
    page: int
    page_size: int


class SemanticSearchHit(BaseModel):
    item: ItemListItem
    score: int = 0
    reason: str = ""


class SemanticSearchResponse(BaseModel):
    query: str
    used_ai: bool = True
    expanded_terms: list[str] = Field(default_factory=list)
    hits: list[SemanticSearchHit] = Field(default_factory=list)
    fallback_note: str | None = None


class ItemChatMessage(BaseModel):
    id: str
    item_id: str
    role: Literal["user", "assistant"]
    content: str
    created_at: str


class ItemChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    include_images: bool | None = None  # None = auto (always for screenshots, keyword-triggered for galleries)


class ItemChatResponse(BaseModel):
    user_message: ItemChatMessage
    assistant_message: ItemChatMessage
    used_vision: bool = False


class ItemDetail(ItemListItem):
    ai_directive: dict[str, Any] | None = None
    available_lenses: list[str] = Field(default_factory=list)
    group_id: str | None = None
    raw_text: str | None = None
    media_path: str | None = None
    snapshot_path: str | None = None
    parsed_content: str | None = None
    parsed_meta: dict[str, Any] = Field(default_factory=dict)
    summary_blocks: dict[str, Any] | None = None
    quality_audit: QualityAuditOutput | None = None
    todos: list[TodoResponse] = Field(default_factory=list)
    chat_messages: list[ItemChatMessage] = Field(default_factory=list)
    related_items: list[ItemListItem] = Field(default_factory=list)
    collection_ids: list[str] = Field(default_factory=list)


class KbCitedItem(BaseModel):
    id: str
    title: str
    source_type: str
    category: str = "未分类"


class KbChatMessage(BaseModel):
    id: str
    role: Literal["user", "assistant"]
    content: str
    cited_items: list[KbCitedItem] = Field(default_factory=list)
    created_at: str


class KbChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    collection_id: str | None = None
    source_type: str | None = None
    include_quarantined: bool = False


class KbChatResponse(BaseModel):
    user_message: KbChatMessage
    assistant_message: KbChatMessage


class CollectionCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    description: str = Field(default="", max_length=240)
    color: str = Field(default="#2563eb", max_length=20)

    @field_validator("name")
    @classmethod
    def _non_blank_name(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("专题名称不能为空")
        return s

    @field_validator("color")
    @classmethod
    def _valid_hex_color(cls, v: str) -> str:
        s = (v or "").strip()
        if re.fullmatch(r"#[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{5})?", s):
            return s
        return "#2563eb"


class CollectionResponse(BaseModel):
    id: str
    name: str
    description: str = ""
    color: str = "#2563eb"
    item_count: int = 0
    created_at: str
    updated_at: str


class ItemUpdateRequest(BaseModel):
    is_read: bool | None = None
    is_starred: bool | None = None
    is_archived: bool | None = None
    parsed_title: str | None = Field(default=None, max_length=200)
    user_note: str | None = None
    tags: list[str] | None = None
    category: str | None = None
    remind_at: str | None = Field(default=None, max_length=64)
    clear_remind_at: bool = False
    quality_level: Literal["high", "normal", "low", "caution"] | None = None
    quality_override: bool | None = None


class FacetEntry(BaseModel):
    name: str
    count: int


class ItemFacetsResponse(BaseModel):
    categories: list[FacetEntry] = Field(default_factory=list)
    tags: list[FacetEntry] = Field(default_factory=list)
    quarantine_count: int = 0
    caution_count: int = 0
    low_count: int = 0
    unaudited_count: int = 0


class AuditBackfillResponse(BaseModel):
    queued: int = 0
    already_audited: int = 0
    message: str = ""


class BatchArchiveQuarantineRequest(BaseModel):
    level: Literal["all", "low", "caution"] = "low"


class ReviewResponse(BaseModel):
    date_key: str
    due_reminders: list[ItemListItem] = Field(default_factory=list)
    upcoming_reminders: list[ItemListItem] = Field(default_factory=list)
    daily_picks: list[ItemListItem] = Field(default_factory=list)


class ReviewMarkRequest(BaseModel):
    clear_reminder: bool = True
    snooze_hours: int | None = Field(default=None, ge=1, le=720)
    spaced_next: bool = False  # Ebbinghaus forgetting-curve auto interval (3d -> 7d -> 14d -> 30d)


class BatchItemsRequest(BaseModel):
    item_ids: list[str] = Field(min_length=1, max_length=100)
    action: Literal[
        "star",
        "unstar",
        "read",
        "unread",
        "archive",
        "unarchive",
        "delete",
        "add_collection",
        "add_tag",
        "set_quality",
    ]
    collection_id: str | None = None
    tag: str | None = Field(default=None, max_length=40)
    quality_level: Literal["high", "normal", "low", "caution"] | None = None


class BatchItemsResponse(BaseModel):
    action: str
    affected: int
    total_requested: int


class CollectionSuggestion(BaseModel):
    key: str
    name: str
    description: str
    color: str
    item_ids: list[str] = Field(default_factory=list)
    item_count: int = 0
    sample_titles: list[str] = Field(default_factory=list)
    already_exists: bool = False


class ApplyCollectionSuggestionRequest(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    description: str = Field(default="", max_length=240)
    color: str = Field(default="#1a73e8", max_length=20)
    item_ids: list[str] = Field(min_length=1, max_length=200)


class PollEventItem(BaseModel):
    kind: Literal["reminder_due", "item_completed", "digest_ready"]
    id: str
    title: str
    subtitle: str = ""
    source_type: str = ""
    timestamp: str = ""


class PollEventsResponse(BaseModel):
    server_time: str
    events: list[PollEventItem] = Field(default_factory=list)
    open_todos_count: int = 0


class AppVersionResponse(BaseModel):
    has_release: bool = False
    has_update: bool = False
    version_code: int = 0
    version_name: str = ""
    apk_filename: str = ""
    download_url: str = ""
    sha256: str = ""
    size_bytes: int = 0
    changelog: str = ""
    force_update: bool = False
    published_at: str = ""


class RetryRequest(BaseModel):
    reparse: bool = True


class DigestListItem(BaseModel):
    id: str
    digest_type: str
    period_key: str
    period_start: str
    period_end: str
    item_count: int
    title: str
    overview: str = ""
    status: str
    error_message: str | None = None
    created_at: str
    updated_at: str


class DigestDetail(DigestListItem):
    item_ids: list[str] = Field(default_factory=list)
    blocks: dict[str, Any] = Field(default_factory=dict)
    markdown_cache: str | None = None


class GenerateDigestRequest(BaseModel):
    digest_type: Literal["daily", "weekly"] = "daily"
    period_key: str | None = None
    force: bool = True


class LlmSlotConfig(BaseModel):
    api_key: str | None = None  # None or "" preserves existing key on update
    base_url: str = "https://api.openai.com/v1"
    model: str = "gpt-4o-mini"


class LlmSettingsUpdate(BaseModel):
    text: LlmSlotConfig | None = None
    vision: LlmSlotConfig | None = None
    asr: LlmSlotConfig | None = None
    max_article_images: int | None = Field(default=None, ge=0, le=12)


class CookieSettingsUpdate(BaseModel):
    bilibili_sessdata: str | None = None
    heybox_cookie: str | None = None
    douyin_cookie: str | None = None
    xiaohongshu_cookie: str | None = None
    zhihu_cookie: str | None = None


class PromptSettingsUpdate(BaseModel):
    prompts: dict[str, str]


class DigestScheduleUpdate(BaseModel):
    daily_enabled: bool = True
    daily_hour: int = Field(default=22, ge=0, le=23)
    daily_minute: int = Field(default=0, ge=0, le=59)
    weekly_enabled: bool = True
    weekly_day_of_week: Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"] = "sun"
    weekly_hour: int = Field(default=22, ge=0, le=23)
    weekly_minute: int = Field(default=0, ge=0, le=59)
    wecom_push_enabled: bool = False
    wecom_push_url: str = Field(default="", max_length=512)


class TestConnectionRequest(BaseModel):
    target: Literal[
        "llm_text",
        "llm_vision",
        "asr",
        "cookie_bilibili",
        "cookie_heybox",
        "cookie_douyin",
        "cookie_xiaohongshu",
        "cookie_zhihu",
    ]


class TestConnectionResponse(BaseModel):
    ok: bool
    target: str
    message: str
    status: Literal["valid", "invalid", "restricted", "unknown", "unconfigured"] = "unknown"


# ==============================================================================
# V4.0 Intelligence Graph, Telemetry Analytics, Dossiers, Signal Radar & Rules
# ==============================================================================


class GraphNode(BaseModel):
    id: str
    kind: Literal["item", "entity", "category"]
    label: str
    source_type: str | None = None
    category: str | None = None
    quality_level: str | None = None
    signal_score: int | None = None
    degree: int = 1
    weight: float = 1.0
    entity_type: str | None = None
    item_id: str | None = None


class GraphEdge(BaseModel):
    source: str
    target: str
    kind: Literal["mentions", "co_occurs", "category"] = "mentions"
    weight: float = 1.0


class KnowledgeGraphSummary(BaseModel):
    total_nodes: int = 0
    total_edges: int = 0
    item_nodes: int = 0
    entity_nodes: int = 0
    top_hubs: list[dict[str, Any]] = Field(default_factory=list)
    isolated_items: int = 0
    density: float = 0.0


class KnowledgeGraphResponse(BaseModel):
    nodes: list[GraphNode] = Field(default_factory=list)
    edges: list[GraphEdge] = Field(default_factory=list)
    summary: KnowledgeGraphSummary = Field(default_factory=KnowledgeGraphSummary)


class PlatformTelemetryStat(BaseModel):
    source_type: str
    total_items: int = 0
    audited_items: int = 0
    high_count: int = 0
    normal_count: int = 0
    low_count: int = 0
    caution_count: int = 0
    avg_signal_score: float = 0.0
    high_ratio: float = 0.0
    quarantine_ratio: float = 0.0


class DailyActivityPoint(BaseModel):
    date: str
    count: int = 0
    high_count: int = 0


class TelemetryAnalyticsResponse(BaseModel):
    total_active_items: int = 0
    total_all_items: int = 0
    audited_items: int = 0
    avg_signal_score: float = 0.0
    signal_to_noise_ratio: float = 0.0
    high_signal_count: int = 0
    quarantine_count: int = 0
    entity_count: int = 0
    dossier_count: int = 0
    radar_feed_count: int = 0
    active_rule_count: int = 0
    platform_leaderboard: list[PlatformTelemetryStat] = Field(default_factory=list)
    activity_30d: list[DailyActivityPoint] = Field(default_factory=list)
    top_categories: list[FacetEntry] = Field(default_factory=list)
    top_entities: list[FacetEntry] = Field(default_factory=list)


class DossierConsensusItem(BaseModel):
    claim: str
    evidence: str = ""
    citation_indices: list[int] = Field(default_factory=list)


class DossierConflictItem(BaseModel):
    topic: str
    position_a: str
    position_b: str
    citations_a: list[int] = Field(default_factory=list)
    citations_b: list[int] = Field(default_factory=list)
    verdict: str = ""
    severity: Literal["high", "medium", "low"] = "medium"


class DossierActionStep(BaseModel):
    step: str
    priority: Literal["high", "normal", "low"] = "normal"
    expected_impact: str = ""


class DossierComparisonMatrix(BaseModel):
    columns: list[str] = Field(default_factory=list)
    rows: list[list[str]] = Field(default_factory=list)


class DossierContent(BaseModel):
    title: str = "跨源决策研报"
    executive_summary: str = ""
    confidence_score: int = Field(default=75, ge=1, le=100)
    consensus_points: list[DossierConsensusItem] = Field(default_factory=list)
    contradictions: list[DossierConflictItem] = Field(default_factory=list)
    comparison_matrix: DossierComparisonMatrix = Field(default_factory=DossierComparisonMatrix)
    action_playbook: list[DossierActionStep] = Field(default_factory=list)
    blind_spots: list[str] = Field(default_factory=list)


class DossierGenerateRequest(BaseModel):
    dossier_mode: Literal["decision", "comparison", "howto_guide", "timeline"] = "decision"
    custom_criteria: str = Field(default="", max_length=500)
    topic: str = Field(min_length=1, max_length=160)
    collection_id: str | None = None
    item_ids: list[str] | None = Field(default=None, max_length=20)
    tag: str | None = None
    source_type: str | None = None
    include_quarantined: bool = False
    max_items: int = Field(default=12, ge=2, le=20)


class DossierListItem(BaseModel):
    id: str
    title: str
    topic: str
    collection_id: str | None = None
    item_count: int = 0
    conflict_count: int = 0
    avg_signal_score: float | None = None
    confidence_score: int = 75
    executive_summary: str = ""
    created_at: str
    updated_at: str


class DossierDetail(DossierListItem):
    cited_items: list[KbCitedItem] = Field(default_factory=list)
    content: DossierContent = Field(default_factory=DossierContent)
    markdown_cache: str = ""


class RadarFeedCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    feed_url: str = Field(min_length=8, max_length=1024)
    feed_type: Literal["rss", "atom", "github_releases"] = "rss"
    keyword_include: str = Field(default="", max_length=400)
    keyword_exclude: str = Field(default="", max_length=400)
    collection_id: str | None = None
    poll_interval_min: int = Field(default=60, ge=10, le=1440)
    max_items_per_poll: int = Field(default=5, ge=1, le=15)

    @field_validator("feed_url")
    @classmethod
    def _validate_feed_url(cls, v: str) -> str:
        s = v.strip()
        parsed = urllib.parse.urlparse(s)
        if (parsed.scheme or "").lower() not in ("http", "https") or not parsed.netloc:
            raise ValueError("订阅源必须是有效的 http:// 或 https:// URL")
        return s


class RadarFeedUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    keyword_include: str | None = Field(default=None, max_length=400)
    keyword_exclude: str | None = Field(default=None, max_length=400)
    collection_id: str | None = None
    is_enabled: bool | None = None
    poll_interval_min: int | None = Field(default=None, ge=10, le=1440)
    max_items_per_poll: int | None = Field(default=None, ge=1, le=15)


class RadarFeedResponse(BaseModel):
    id: str
    name: str
    feed_url: str
    feed_type: str = "rss"
    keyword_include: str = ""
    keyword_exclude: str = ""
    collection_id: str | None = None
    is_enabled: bool = True
    poll_interval_min: int = 60
    max_items_per_poll: int = 5
    last_checked_at: str | None = None
    last_status: str = "idle"
    last_error: str | None = None
    total_ingested: int = 0
    created_at: str
    updated_at: str


class RadarPollResult(BaseModel):
    feed_id: str
    feed_name: str
    ok: bool
    status: Literal["ok", "partial", "error"] = "ok"
    fetched_entries: int = 0
    matched_entries: int = 0
    ingested_count: int = 0
    skipped_duplicates: int = 0
    not_modified: bool = False
    error: str | None = None


RadarPlatformId = Literal["heybox", "perfectworld", "bilibili", "xiaohongshu", "douyin"]


class RadarPlatformInfo(BaseModel):
    id: str
    label: str
    icon: str
    description: str
    needs_cookie: bool
    cookie_configured: bool = False


class RadarQueryCreateRequest(BaseModel):
    name: str = Field(default="", max_length=120)
    keywords: str = Field(min_length=1, max_length=300)
    keyword_exclude: str = Field(default="", max_length=300)
    platforms: list[RadarPlatformId] = Field(
        default_factory=lambda: ["heybox", "perfectworld", "bilibili", "xiaohongshu", "douyin"],
        min_length=1,
    )
    collection_id: str | None = Field(default=None, max_length=64)
    poll_interval_min: int = Field(default=60, ge=5, le=1440)
    max_items_per_platform: int = Field(default=5, ge=1, le=15)

    @field_validator("keywords")
    @classmethod
    def _non_blank_keywords(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("监控关键词不能为空")
        return s

    @field_validator("platforms")
    @classmethod
    def _dedupe_platforms(cls, v: list[RadarPlatformId]) -> list[RadarPlatformId]:
        return list(dict.fromkeys(v))


class RadarQueryUpdateRequest(BaseModel):
    name: str | None = Field(default=None, max_length=120)
    keywords: str | None = Field(default=None, min_length=1, max_length=300)
    keyword_exclude: str | None = Field(default=None, max_length=300)
    platforms: list[RadarPlatformId] | None = Field(default=None, min_length=1)
    collection_id: str | None = Field(default=None, max_length=64)
    is_enabled: bool | None = None
    poll_interval_min: int | None = Field(default=None, ge=5, le=1440)
    max_items_per_platform: int | None = Field(default=None, ge=1, le=15)

    @field_validator("keywords")
    @classmethod
    def _non_blank_opt_keywords(cls, v: str | None) -> str | None:
        if v is None:
            return None
        s = v.strip()
        if not s:
            raise ValueError("监控关键词不能为空")
        return s

    @field_validator("platforms")
    @classmethod
    def _dedupe_opt_platforms(
        cls, v: list[RadarPlatformId] | None
    ) -> list[RadarPlatformId] | None:
        if v is None:
            return None
        return list(dict.fromkeys(v))


class RadarPlatformProbeStats(BaseModel):
    platform: str
    ok: bool
    fetched: int = 0
    matched: int = 0
    ingested: int = 0
    skipped_duplicates: int = 0
    error: str | None = None
    checked_at: str | None = None


class RadarQueryResponse(BaseModel):
    id: str
    name: str
    keywords: str
    keyword_exclude: str = ""
    platforms: list[str] = Field(default_factory=list)
    collection_id: str | None = None
    is_enabled: bool = True
    poll_interval_min: int = 60
    max_items_per_platform: int = 5
    last_checked_at: str | None = None
    last_status: str = "idle"
    last_error: str | None = None
    platform_status: dict[str, dict[str, Any]] = Field(default_factory=dict)
    total_ingested: int = 0
    created_at: str
    updated_at: str


class RadarQueryProbeResult(BaseModel):
    query_id: str
    query_name: str
    ok: bool
    status: Literal["ok", "partial", "error"] = "ok"
    total_fetched: int = 0
    total_ingested: int = 0
    skipped_duplicates: int = 0
    platforms: list[RadarPlatformProbeStats] = Field(default_factory=list)
    error: str | None = None


class AutoRuleConditions(BaseModel):
    source_types: list[str] = Field(default_factory=list)
    categories: list[str] = Field(default_factory=list)
    quality_levels: list[str] = Field(default_factory=list)
    min_signal_score: int | None = Field(default=None, ge=1, le=5)
    keywords: list[str] = Field(default_factory=list)


class AutoRuleActions(BaseModel):
    add_collection_id: str | None = None
    add_tags: list[str] = Field(default_factory=list)
    set_starred: bool | None = None
    set_archived: bool | None = None
    push_wecom: bool = False

    def has_non_collection_action(self) -> bool:
        return (
            any(tag.strip().lstrip("#") for tag in self.add_tags)
            or self.set_starred is not None or self.set_archived is not None or self.push_wecom
        )


class AutoRuleCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    is_enabled: bool = True
    priority: int = Field(default=10, ge=1, le=100)
    conditions: AutoRuleConditions = Field(default_factory=AutoRuleConditions)
    actions: AutoRuleActions = Field(default_factory=AutoRuleActions)


class AutoRuleUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    is_enabled: bool | None = None
    priority: int | None = Field(default=None, ge=1, le=100)
    conditions: AutoRuleConditions | None = None
    actions: AutoRuleActions | None = None


class AutoRuleResponse(BaseModel):
    id: str
    name: str
    is_enabled: bool = True
    priority: int = 10
    conditions: AutoRuleConditions
    actions: AutoRuleActions
    hit_count: int = 0
    last_hit_at: str | None = None
    created_at: str
    updated_at: str
