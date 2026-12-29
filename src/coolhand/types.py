"""Minimal type definitions for Coolhand."""

from datetime import datetime
from typing import Any, Literal

from typing_extensions import NotRequired, Required, TypedDict


class RequestData(TypedDict, total=False):
    """HTTP request data."""

    method: str
    url: str
    headers: dict[str, str]
    body: str | bytes | dict[str, Any] | None
    timestamp: float
    # Snapshot of the active `with_context` declaration, taken when the call was made.
    declared: dict[str, Any]
    # Seconds the call ran before it failed. Set only on the error path, where there
    # is no ResponseData to carry ``duration``.
    duration: float


class ResponseData(TypedDict, total=False):
    """HTTP response data."""

    status_code: int
    headers: dict[str, str]
    body: str | bytes | dict[str, Any] | None
    timestamp: float
    duration: float
    is_streaming: bool
    # Set by an interceptor that already truncated ``body`` to ``max_body_bytes``
    # (the streaming accumulator), so the client doesn't truncate it again.
    body_truncated: bool
    # Set by an interceptor when a streamed response was abandoned before it ended
    # and ``body`` holds only what had arrived (``raw_request.stream_incomplete``).
    stream_incomplete: bool


class Config(TypedDict, total=False):
    """Coolhand configuration."""

    api_key: str | None
    base_url: str
    silent: bool
    auto_submit: bool
    session_id: str | None
    intercept_addresses: list[str] | None
    exclude_api_patterns: list[str] | None
    # Max size in bytes of each captured request/response body. Larger bodies are
    # truncated and end with a "[truncated: N bytes, ...]" marker. ``None`` or 0
    # disables the limit. Defaults to 1 MiB.
    max_body_bytes: int | None
    # Max serialized bytes of captured bodies that may wait for delivery at once.
    # Once exceeded (for example while Coolhand is unreachable) new interactions
    # are dropped instead of queued, and counted in ``dropped_count``. ``None`` or
    # 0 disables the limit. Defaults to 16 MiB.
    max_queued_bytes: int | None
    # Timeout in seconds for every call to the Coolhand API: interaction delivery,
    # feedback submission, templates and feedback links. Defaults to 30. Must be a
    # finite number greater than zero and at most 2**31 - 1; anything else raises
    # ValueError at construction.
    # Applies to the connection and to each read, not to the whole request. Mirrors
    # coolhand-node's `requestTimeoutMs`.
    request_timeout: float
    # Older spelling of `request_timeout`, kept for backward compatibility. Ignored
    # when `request_timeout` is also set. Only read as input: the services resolve it
    # into `config["request_timeout"]` and no longer populate `config["timeout"]`.
    timeout: float


class FeedbackData(TypedDict, total=False):
    """Feedback data for LLM responses.

    At least one of the following must be provided to match the feedback
    to an LLM request log:
    - llm_request_log_id: Exact match via Coolhand log ID
    - llm_provider_unique_id: Exact match via provider's x-request-id
    - original_output: Fuzzy match via the original LLM response text
    - client_unique_id: Match via your internal identifier
    """

    # Matching fields (at least one required)
    # Either the raw integer FK or a hashid string (e.g. from a prior response's
    # llm_request_log_id) — the server accepts both on write.
    llm_request_log_id: int | str | None
    llm_provider_unique_id: str | None
    original_output: str | None
    client_unique_id: str | None

    # Feedback fields
    sentiment: Literal["like", "dislike", "neutral"] | None  # Preferred over `like`
    like: bool  # Deprecated — use `sentiment` instead
    explanation: str | None  # Why the response was good/bad
    revised_output: str | None  # User's corrected version
    creator_unique_id: str | None  # User who created the feedback
    creator_type: (
        Literal["human", "agent", "unknown"] | None
    )  # What kind of creator submitted the feedback
    collector: str | None  # Collection method / SDK version identifier
    workload_hashid: str | None  # Associate feedback with a specific workload


class FeedbackResponse(TypedDict, total=False):
    """Response from the feedback API."""

    id: str
    llm_request_log_id: str | None
    sentiment: Literal["like", "dislike", "neutral"] | None
    like: bool
    explanation: str | None
    revised_output: str | None
    llm_provider_unique_id: str | None
    original_output: str | None
    client_unique_id: str | None
    creator_type: Literal["human", "agent", "unknown"] | None
    workload_id: str | None
    # Short reference to quote when following up on a report. A proposed field: the
    # REST API does not return it yet (server proposal: Coolhand-Labs/coolhand#2713),
    # so it is typed-only and absent in practice until the server provides it.
    reference_number: str
    created_at: str
    updated_at: str


# The `status` values GET /api/v2/llm_request_templates accepts as a *filter*. The API
# definition enumerates them on the query parameter and returns 422 for anything else
# non-empty. Deliberately not reused for the `status` field on the response types below:
# the definition types that field as a plain nullable string, and narrowing it here
# would break callers the day the server adds a fourth status.
LlmRequestTemplateStatus = Literal["draft", "published", "failure"]


class Pagination(TypedDict):
    """Pagination metadata for a paginated list response.

    Built from the `X-Page` / `X-Per-Page` / `X-Total-Count` / `X-Total-Pages` response
    headers, never from the length of the returned page.
    """

    current_page: int
    per_page: int
    total_count: int
    total_pages: int
    has_next_page: bool
    has_prev_page: bool


class LlmMetrics(TypedDict):
    """The `metrics` object on a workload or template.

    Computed by the same SQL as the dashboard, so tiered pricing, cached-token discounts
    and reasoning tokens are applied. Everything except `first_request_at` /
    `last_request_at` (lifetime) and `sentiment_score` / `revision_score` (all-time)
    covers the resolved `since`..`until` window over non-failed, directly-collected
    client logs.
    """

    days_back: int | None  # None when an explicit `since` defined the window
    since: str  # Resolved window start, ISO-8601 UTC
    until: str  # Resolved window end (exclusive), ISO-8601 UTC
    request_count: int
    failure_count: int  # Failed logs in the window
    error_rate: float | None  # None when `failure_count` is 0
    error_rate_change: float | None
    avg_cost_per_request: float | None
    total_cost: float | None  # USD; None when no log in the window could be priced
    # Non-failed logs with tokens whose model has pricing: the logs `total_cost` covers.
    priced_request_count: int
    # Priced logs that crossed their model's input-token pricing tier.
    long_context_request_count: int
    # Raw token columns summed over non-failed logs, not cache-adjusted.
    total_input_tokens: int
    total_output_tokens: int
    avg_input_tokens: int | None
    avg_output_tokens: int | None
    avg_latency_ms: float | None
    correctness_score: float | None
    sentiment_score: float | None
    revision_score: float | None  # 0-100
    first_request_at: str | None
    last_request_at: str | None


class LlmRequestTemplateSummary(TypedDict, total=False):
    """A template as rendered by `GET /api/v2/llm_request_templates`.

    Prompt patterns are not here — they come from `get_template` only.
    """

    id: str  # Hashid, never the integer primary key
    name: str  # Never null (NOT NULL column), but may be blank on a draft
    status: str | None  # "draft", "published" or "failure"
    version: str | None
    # Known values: "chat", "user_prompt", "user_prompt_with_system_prompt",
    # "embedding", "other". Left a plain string because the API definition does not
    # enumerate it on the response.
    group: str | None
    workload_id: str  # Workload hashid; never null
    workload_name: str  # Never null
    system_template: bool  # True for the "Unmatched" / "Ignored API Calls" buckets
    deprecated_at: str | None  # ISO-8601 UTC; non-null means superseded
    # Directly-collected client logs only — the same records
    # GET /api/v2/llm_request_logs?template_id=... returns. Excludes evals, bakeoff
    # comparisons and synthetic logs, which is why it can be lower than the count the
    # `search_templates` MCP tool reports.
    log_count: int
    created_at: str  # ISO-8601 UTC
    updated_at: str  # ISO-8601 UTC
    metrics: LlmMetrics  # Only with `include_metrics=True`


class LlmRequestTemplateDetail(LlmRequestTemplateSummary, total=False):
    """A template from `GET /api/v2/llm_request_templates/{id}`.

    Every field of `LlmRequestTemplateSummary` plus the full untruncated regexes the
    list endpoint omits. `metrics` is present unless `include_metrics=False` was
    passed, unlike on the list, where it is opt-in.
    """

    user_prompt_pattern: str | None
    system_prompt_pattern: str | None


class SearchTemplatesResponse(TypedDict):
    """Result of `TemplateService.search_templates`."""

    templates: list[LlmRequestTemplateSummary]
    pagination: Pagination


class OptimizationFeedbackLink(TypedDict):
    """A feedback-to-optimization link from `POST .../feedback_links` (single mode)."""

    id: str  # The link's hashid, not the feedback's; what `unlink_feedback` takes
    optimization_id: str
    feedback_id: str
    note: str | None
    created_at: str  # ISO-8601 UTC


class BulkLinkFeedbackResult(TypedDict):
    """Counts from `POST .../feedback_links` in bulk mode, summed across batches."""

    linked: int
    already_linked: int
    errored: int
    not_found: list[str]  # Unknown, malformed and other-client ids


OptimizationStatus = Literal["draft", "proposed", "dismissed", "completed", "queued"]

OptimizationType = Literal[
    "improvement",
    "suggestion",
    "setup",
    "error_fix",
    "operational",
    "wildcard_report",
]

OptimizationCategory = Literal[
    "cost_reduction",
    "quality_improvement",
    "maintenance",
    "feature_suggestion",
    "best_practices",
    "model_deprecation",
    "system_one_migration",
    "task_decomposition",
    "runtime_tool_install",
]

# How a completed optimization was completed: "detected" = seen in LLM traffic;
# "fixed_by_client" = an agent or person reported it, or the fix was found already
# merged in the client's repository; "merged_change_suggestion" = a Coolhand change
# suggestion was merged; "manual" = completed by hand.
OptimizationCompletionSource = Literal[
    "detected", "fixed_by_client", "merged_change_suggestion", "manual"
]

OptimizationSortBy = Literal["impact_desc", "complexity_asc", "created_at_desc"]


class OptimizationPerson(TypedDict):
    """A user or Coolhand staff member (`coolhand`) named on an optimization."""

    name: str
    type: Literal["user", "coolhand"]


class OptimizationAssignment(TypedDict):
    """Who said they are working on a proposed optimization.

    Only a hint: check `stale` before relying on it.
    """

    assigned_to: OptimizationPerson
    assigned_at: str  # ISO-8601 UTC
    days_ago: int
    stale: bool  # True once unresolved for 7 days or more
    work_item_url: NotRequired[str]


class OptimizationWarning(TypedDict):
    """An annotation that needs a reviewer's attention.

    Only `kind`, `message` and `created_at` are always there; the rest depend on `kind`.
    `cross_workload_link` carries `reason`, `feedback_ids` and `feedback_workload_ids`;
    `pr_closed_unmerged` carries `pr_url`. The server may add kinds, so `kind` is not a
    closed set.
    """

    kind: str
    message: str
    created_at: str  # ISO-8601 UTC
    reason: NotRequired[str]
    feedback_ids: NotRequired[list[str]]  # Feedback hashids
    feedback_workload_ids: NotRequired[list[str]]  # Workload hashids
    pr_url: NotRequired[str]


class Optimization(TypedDict):
    """An optimization from `GET /api/v2/optimizations`.

    The always-present fields come first; the nullable ones are `None`, never absent.
    Every field after them is OMITTED from the JSON, never `None`, when it does not
    apply, so each is `NotRequired` rather than nullable.
    """

    id: str  # Hashid
    title: str
    status: OptimizationStatus
    optimization_type: OptimizationType
    category: OptimizationCategory | None
    complexity: str | None  # low_complexity, medium_complexity or high_complexity
    impact: str | None  # low_impact, medium_impact or high_impact
    client_name: str | None
    template_id: str | None  # Template hashid
    template_name: str | None
    workload_name: str | None
    created_at: str  # ISO-8601 UTC

    optimization_thesis: NotRequired[str]
    dismissal_explanation: NotRequired[str]
    # not_relevant, already_done, wrong_analysis, insufficient_context, too_risky,
    # not_now or other.
    reason_code: NotRequired[str]
    dismissed_by: NotRequired[OptimizationPerson]
    dismissed_at: NotRequired[str]  # ISO-8601 UTC; only while "dismissed"
    reopen_explanation: NotRequired[str]
    reopened_at: NotRequired[str]  # ISO-8601 UTC
    warnings: NotRequired[list[OptimizationWarning]]
    pr_number: NotRequired[int]
    pr_url: NotRequired[str]
    assignment: NotRequired[OptimizationAssignment]
    work_item_url: NotRequired[str]  # Only while "completed"
    completion_note: NotRequired[str]
    completed_by: NotRequired[OptimizationPerson]
    # Only while "completed".
    completion_source: NotRequired[OptimizationCompletionSource]
    completed_at: NotRequired[str]  # ISO-8601 UTC; only while "completed"


class OptimizationDetail(Optimization):
    """An optimization from `GET /api/v2/optimizations/{id}`, plus a brief."""

    agent_instructions: NotRequired[str]  # Markdown; only while "proposed"


class ListOptimizationsResponse(TypedDict):
    """Result of `OptimizationService.list_optimizations`."""

    optimizations: list[Optimization]
    pagination: Pagination


class WorkloadTemplate(TypedDict, total=False):
    """One of a workload's active templates, as embedded by `include_templates`."""

    id: str  # Hashid
    name: str
    status: str | None
    user_prompt_pattern: str | None
    system_prompt_pattern: str | None


WorkloadMaturity = Literal["development", "maturing", "stable", "dormant"]
# `maturity_override` is set in the dashboard and can never be `dormant`.
WorkloadMaturityOverride = Literal["development", "maturing", "stable"]


class WorkloadSummary(TypedDict, total=False):
    """A workload as rendered by the list and single-workload endpoints."""

    id: str  # The workload hashid (a string, never the integer primary key)
    # Name-derived, unique per client, case-insensitive. None until the server-side
    # backfill reaches the row, and it changes when the workload is renamed, so key on
    # `id`. Absent from a server that predates slugs.
    slug: str | None
    # Canonical absolute dashboard URL. Absent from a server that predates slugs.
    url: str
    name: str
    description: str | None
    external_key: str | None  # The key from `upsert`; null if never declared by key
    reporter: str | None
    archived: bool
    system: bool
    merged: bool
    maturity: WorkloadMaturity | None  # Null until first calculated
    maturity_override: WorkloadMaturityOverride | None  # Wins over `maturity`
    archive_suggested: bool  # True once dormant for over a week
    template_count: int  # Active templates
    draft_template_count: int
    # Every log attached to any of the workload's templates, all generators, so it can
    # exceed the sum of the templates' own `log_count`, which counts only
    # directly-collected client logs.
    log_count: int
    last_activity: str | None  # ISO-8601 UTC
    templates: list[WorkloadTemplate]  # Only with `include_templates=True`
    metrics: LlmMetrics  # Only with `include_metrics=True`


class SearchWorkloadsResponse(TypedDict):
    """Result of `WorkloadService.search_workloads`."""

    workloads: list[WorkloadSummary]
    pagination: Pagination


class WorkloadSavings(TypedDict):
    """One row of `RealizedSavings["workloads"]`. All five keys are always present."""

    id: str  # Workload hashid, the same `id` as `WorkloadSummary`; rows join on it
    name: str
    savings: float  # USD saved on this workload, rounded to 4 decimals
    # USD the same requests would have cost on the deprecated versions they replaced
    cost_at_previous_versions: float
    active_requests: int


class RealizedSavings(TypedDict):
    """The realized-savings figure for the authenticating client.

    From `GET /api/v2/savings`. The comparison window (deprecations in the last three
    months) is fixed server-side and not tied to any request window, so there is no
    `days_back`. Money values are USD floats rounded to 4 decimals.
    """

    total: float  # USD saved by switching templates or models
    cost_at_previous_versions: float  # The baseline `total` is measured against
    percent: float  # `total` as a share of the baseline, one decimal; 0.0 when it is 0
    # Only workloads with a template deprecated in the last three months. Empty for a
    # client with nothing to compare, which is real zero savings.
    workloads: list[WorkloadSavings]


# How one apprentice call turned out, judged from what people did with the champion's
# (the Ruby implementation's) answer. A type alias rather than a runtime check, so a new
# server-side category does not break callers.
ApprenticeComparisonCategory = Literal[
    "both_right",
    "apprentice_right",
    "champion_right",
    "both_wrong",
    "weak_negative",
    "unresolved_disagreement",
    "agreement_unlabelled",
]

# `insufficient_data` until `decisive` reaches `min_decisive`.
ApprenticeComparisonVerdict = Literal[
    "insufficient_data", "no_difference", "apprentice_better", "champion_better"
]


# The comparison window, both bounds ISO-8601 UTC. Functional form because `from` is a
# reserved word.
ApprenticeComparisonWindow = TypedDict(
    "ApprenticeComparisonWindow", {"from": str, "to": str}
)


class ApprenticeComparisonResult(TypedDict):
    """The server's paired exact sign test over calls where the two answers differed and
    a person's action showed which was right. The SDK never recomputes it."""

    apprentice_right: int
    champion_right: int
    # Wording-based evidence that the apprentice was right; reported, not tested.
    legacy_apprentice_right: int
    decisive: int  # apprentice_right + champion_right
    min_decisive: int
    p_value: float
    verdict: ApprenticeComparisonVerdict


class ApprenticeComparisonSummary(TypedDict):
    """The `summary` object; covers every call in the window, not one page."""

    answer_key: str | None  # The answer field compared; None when no call carried one
    window: ApprenticeComparisonWindow
    calls: int
    calls_without_answer_key: int  # Calls whose answer lacks `answer_key`
    agreement_rate: float | None
    disagreements: int
    label_coverage: float | None  # The share of disagreements a person's action settled
    # The server's call cap was hit, so `summary` covers only the newest calls.
    truncated: bool
    counts: dict[str, int]  # Calls per `ApprenticeComparisonCategory`
    comparison: ApprenticeComparisonResult
    # The definition leaves both breakdowns open-ended (`additionalProperties: true`).
    by_champion_answer: dict[str, Any]
    by_apprentice_confidence: dict[str, Any]


class ApprenticeComparisonExample(TypedDict):
    """One apprentice call. Every key is always present."""

    log_id: str  # Request log hashid
    call_id: str
    created_at: str  # ISO-8601 UTC
    category: ApprenticeComparisonCategory
    agree: bool
    apprentice_answer: str | None
    champion_answer: str | None
    apprentice_confidence: float | None
    human_answer: str | None  # The answer a person chose, when their action showed one
    evidence: Literal["structured", "legacy"] | None
    human_feedback_id: str | None  # Feedback hashid


class ApprenticeComparisonResponse(TypedDict):
    """Result of `ApprenticeComparisonService.get_apprentice_comparison`."""

    summary: ApprenticeComparisonSummary
    examples: list[ApprenticeComparisonExample]  # One page; `summary` is not paged
    # Counts `examples`, read from the response headers.
    pagination: Pagination


# `article_kind` on the help center endpoints; a type alias rather than a runtime check,
# so a new server-side kind does not break callers.
HelpArticleKind = Literal[
    "reference",
    "concept",
    "how_to",
    "troubleshooting",
    "faq_answer",
    "release_note",
]


class _HelpArticleFields(TypedDict):
    """Fields shared by an article as listed and as fetched."""

    slug: str  # URL-safe identifier; also the article's path under /help
    title: str
    answer: str | None  # Short, self-contained answer the article addresses
    article_kind: HelpArticleKind
    tags: list[str]
    category: str  # Slug of the section the article belongs to
    url: str  # Public HTML page
    markdown_url: str  # Markdown twin of the same page
    reading_time_minutes: int | None
    published_at: str | None  # ISO-8601 UTC
    updated_content_at: str | None  # When the prose last changed


class HelpArticleSummary(_HelpArticleFields):
    """An article as listed by `GET /api/v2/public_content`. Bodies are omitted."""

    # On a relevance search, the matching passage with <mark> tags around matched terms;
    # None on a plain listing.
    search_headline: str | None


# The definition types a toc entry only as `object`; the server sends
# {id, text, level, children} (h3s nested under their h2), but that is not part of the
# definition, so it stays open-ended here.
HelpArticleTocEntry = dict[str, Any]


class HelpArticle(_HelpArticleFields):
    """One article from `GET /api/v2/public_content/{slug}`.

    The summary fields minus `search_headline`, plus the markdown body.
    """

    body: str  # Full markdown source
    noindex: bool
    toc: list[HelpArticleTocEntry]


class HelpCategory(TypedDict):
    """A section articles are filed under (`GET /api/v2/public_content/categories`)."""

    slug: str  # Pass as `category` to `search_help_articles`
    name: str
    description: str
    url_prefix: Literal["/help", "/updates"]  # Where the section's articles are served
    # The only tags the section accepts: None means any tag, an empty list means none.
    allowed_tags: list[str] | None


class SearchHelpArticlesResponse(TypedDict):
    """Result of `HelpCenterDocs.search_help_articles`."""

    articles: list[HelpArticleSummary]
    pagination: Pagination


class ModelCatalogEntry(TypedDict, total=False):
    """A model as listed by `GET /api/v2/inference_apis`.

    Only the fields the SDK knows about are typed; the server may send more, and a
    field other than `slug` may be absent or `None` for a model it does not apply to.
    """

    slug: Required[str]  # Always present on a listed row; pass to `get_model`
    source_api: str  # The inference API the model is served by
    provider: str | None
    model: str
    display_name: str | None
    model_type: str | None
    size_tier: str | None
    context_window: int | None
    max_output_tokens: int | None
    per_input_cost_per_token: float | None  # USD
    per_output_cost_per_token: float | None  # USD
    weights_access: str | None
    weights_license: str | None
    knowledge_cutoff: str | None
    deprecated_at: str | None  # ISO-8601 UTC; None for a current model
    updated_at: str | None


class ModelDetail(ModelCatalogEntry, total=False):
    """One model from `GET /api/v2/inference_apis/{slug}`.

    The listing fields plus the full record. The nested shapes are not pinned down by
    the SDK, so they stay open-ended.
    """

    pricing_tiers: list[dict[str, Any]]  # e.g. long-context rates
    edge_model: dict[str, Any] | None
    downstep_model: dict[str, Any] | None
    history: list[dict[str, Any]]


# The only `order` value GET /api/v2/llm_request_logs accepts; anything else is a 422.
LlmRequestLogOrder = Literal["cost_desc"]


class LlmRequestLogCostBreakdown(TypedDict):
    """Per-component USD cost of one log, from `GET /api/v2/llm_request_logs/{id}`."""

    total_cost: float
    input_cost: float
    output_cost: float
    cached_input_cost: float
    cache_creation_input_cost: float
    reasoning_output_cost: float


class LlmRequestLogSummary(TypedDict):
    """A log as rendered by `GET /api/v2/llm_request_logs`."""

    id: str  # Hashid
    collector: str | None
    source_api: str | None
    source_application: str | None
    metadata: dict[str, Any]
    source_api_result: str | None
    model: str | None
    template_id: str | None  # Hashid; None when the log is unmatched
    template_name: str | None
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: int | None
    created_at: str  # ISO-8601 UTC
    updated_at: str  # ISO-8601 UTC
    ingest_evidence: dict[str, Any]
    # USD, priced by the same SQL as the dashboard. None when the log has no tokens or
    # its model has no pricing.
    cost: float | None
    # Only with `include_prompts=True`, truncated to 500 characters.
    system_prompt: NotRequired[str | None]
    user_prompt: NotRequired[str | None]


class LogPagination(TypedDict):
    """Pagination metadata for `LogService.search_logs`.

    `X-Total-Count` / `X-Total-Pages` are only sent when `include_total=True`, because
    they cost a `COUNT(*)` server-side. Without them `total_count` and `total_pages` are
    `None` rather than a guess, and `has_next_page` is true when the page came back full
    (there may be one more, possibly empty, page).
    """

    current_page: int
    per_page: int
    total_count: int | None
    total_pages: int | None
    has_next_page: bool
    has_prev_page: bool


class SearchLogsResponse(TypedDict):
    """Result of `LogService.search_logs`."""

    logs: list[LlmRequestLogSummary]
    pagination: LogPagination


# Who the fix belongs to, as `GET /api/v2/llm_request_logs/failure_summary` sorts it.
FailureCategory = Literal[
    "client_error",
    "rate_limit",
    "server_error",
    "provider_error",
    "relayed_upstream",
]


class FailureErrorPattern(TypedDict):
    """One entry of `FailureSummaryResponse["error_breakdown"]`."""

    error_pattern: str  # Pass as `error_contains` to `search_logs` to list its logs
    source_api: str | None
    count: int
    first_seen_at: str  # ISO-8601 UTC
    last_seen_at: str  # ISO-8601 UTC
    category: FailureCategory
    example_error_details: str
    example_log_ids: list[str]  # Up to 3
    example_log_urls: list[str]


class FailureTemplateBreakdown(TypedDict):
    """One entry of `FailureSummaryResponse["by_template"]`."""

    template_id: str | None  # Hashid; None for logs with no assigned template
    template_name: str
    failed_count: int
    # The definition types the items only as `object`; `category`, `count`, `error`
    # and `source_api` are what the server sends today.
    error_patterns: list[dict[str, Any]]
    example_log_ids: list[str]
    example_log_urls: list[str]


class FailureActionableSummary(TypedDict):
    """`client_fixable_count` / `server_side_count` across every pattern."""

    client_fixable_count: int
    server_side_count: int


class FailureSummaryResponse(TypedDict):
    """Result of `LogService.failure_summary`."""

    client_id: str
    client_name: str
    days_analyzed: int
    total_failed_count: int
    provider_outage_excluded_count: int
    error_breakdown: list[FailureErrorPattern]  # The 50 most frequent patterns
    by_template: list[FailureTemplateBreakdown]
    actionable_summary: FailureActionableSummary


class LlmRequestLogTurnMetric(TypedDict):
    """One user message of a captured agent session and the work done in response.

    Carries no content, so it survives the content scrub.
    """

    index: int
    human: bool
    started_at: str | None
    ended_at: str | None
    assistant_requests: int
    tool_calls: int
    input_tokens: int | None
    output_tokens: int | None
    cache_read_tokens: int | None
    cache_creation_tokens: int | None


class LlmRequestLogContent(TypedDict, total=False):
    """A log from `GET /api/v2/llm_request_logs/{id}`.

    Without `search_query` the content fields (`system_prompt`, `user_prompt`, `output`,
    plus `truncated` / `total_chars` on a partial fetch) are present; with it, `matches`
    and `search_query` come back instead.
    """

    id: str  # Hashid
    url: str
    collector: str | None
    metadata: dict[str, Any]
    model: str | None
    source_api: str | None
    source_application: str | None
    source_api_result: str | None
    template_id: str | None
    template_name: str | None
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: int | None
    cost: float | None
    cost_breakdown: LlmRequestLogCostBreakdown | None
    created_at: str
    updated_at: str
    ingest_evidence: dict[str, Any]
    system_prompt: str | None
    user_prompt: str | None
    output: str | None
    truncated: bool
    total_chars: dict[str, int]  # Keys: system_prompt, user_prompt, output
    search_query: str
    matches: dict[str, list[str]]  # Keys: system_prompt, user_prompt, output
    # Only with `include_thinking=True`; the server returns an array of blocks.
    thinking_response: list[str] | None
    # Only with `include_turn_metrics=True` (the key is omitted otherwise); `None` when
    # the log is not a captured agent session.
    turn_metrics: NotRequired[list[LlmRequestLogTurnMetric] | None]


# The `step_type` values `GET /api/v2/step_templates` accepts as a filter; anything else
# is a 422.
StepTemplateType = Literal["prompt_step", "tool_step"]


class StepTemplateToolStat(TypedDict):
    """Share of runs using one tool, and its average calls per run."""

    name: str
    pct_of_runs: float
    avg_per_run: float


class StepTemplateTurnStats(TypedDict):
    """User turns per run."""

    avg: float
    median: float
    high: int
    single_turn_pct: float | None


class StepTemplateEfficiencyCohort(TypedDict):
    """One cohort of runs, measured from the invocation onward.

    The token figures are `None` (and `tokens_available` false) when no run in the
    cohort has token data.
    """

    runs: int
    avg_turns_after: float
    avg_tool_calls: float
    avg_requests: float
    token_runs: int
    tokens_available: bool
    median_tokens: int | None
    p90_tokens: int | None
    tokens_per_tool_call: int | None


class StepTemplateEfficiency(TypedDict):
    """Runs split into `interactive` (the user kept typing) and `automated` cohorts."""

    # Each cohort is `None` when it has no runs.
    interactive: StepTemplateEfficiencyCohort | None
    automated: StepTemplateEfficiencyCohort | None
    all: StepTemplateEfficiencyCohort | None
    # Runs with no per-turn snapshot; they are in none of the cohorts.
    unavailable_runs: int


class StepTemplateMetrics(TypedDict):
    """The `metrics` object on a step template.

    Says where data is missing rather than leaving gaps to be guessed at: `notes`
    explains, in plain sentences, each gap that applies.
    """

    total_runs: int
    tool_stats: list[StepTemplateToolStat] | None  # `None`: nothing to show
    turn_stats: StepTemplateTurnStats | None  # `None`: nothing to show
    # `None` for tool steps and for step templates with no recorded runs.
    efficiency: StepTemplateEfficiency | None
    notes: list[str]


class StepTemplate(TypedDict):
    """A step template from `GET /api/v2/step_templates` and `.../{id}`."""

    id: int  # The integer primary key, unlike the hashids on logs and templates
    name: str
    # "prompt_step" matches a user prompt such as a slash command; "tool_step" matches
    # tool usage.
    step_type: StepTemplateType
    status: str
    user_turn_pattern: str | None
    created_at: str  # ISO-8601 UTC
    updated_at: str  # ISO-8601 UTC
    sessions_count: int  # Distinct sessions it appeared in
    occurrences_count: int
    last_seen_at: str | None  # ISO-8601 UTC
    # Only with `include_metrics=True` on the list; present by default on the show.
    metrics: NotRequired[StepTemplateMetrics]


class ListStepTemplatesResponse(TypedDict):
    """Result of `StepTemplateService.list_step_templates`."""

    step_templates: list[StepTemplate]
    pagination: Pagination


# --- Experiments (A/B tests) ---

ExperimentStatus = Literal["running", "concluded", "cancelled"]
ExperimentOrigin = Literal["detected", "bakeoff", "api", "admin", "squishling"]
ExperimentKind = Literal[
    "model", "temperature", "provider", "mixed", "prompt", "bakeoff", "custom"
]
# `bakeoff` is listed on responses but can't be registered.
RegisterExperimentKind = Literal[
    "model", "temperature", "provider", "mixed", "prompt", "custom"
]
ExperimentPrimaryMetric = Literal[
    "correctness_pass_rate",
    "feedback",
    "failures",
    "correctness_score",
    "cost",
    "latency",
]
ExperimentVerdict = Literal["winner", "equivalent", "inconclusive"]
ExperimentArmRole = Literal["champion", "challenger"]
ExperimentEndStatus = Literal["concluded", "cancelled"]
ExperimentArmType = Literal[
    "template", "metadata_tag", "bakeoff_champion", "bakeoff_challenger"
]


class DeclaredExperiment(TypedDict):
    """The `experiment` tag `with_context` sends on captured logs."""

    key: str
    arm: str
    fingerprint: NotRequired[str | None]  # `None` counts as not given


class ExperimentArmDeclared(TypedDict):
    """Send this as `declared` on each log of an arm scored on tagged logs."""

    experiment: DeclaredExperiment


class ExperimentArm(TypedDict):
    key: str
    name: str
    role: ExperimentArmRole
    arm_type: ExperimentArmType
    template_id: str | None  # Hashid of the template whose traffic is this arm
    declared: ExperimentArmDeclared | None


class ExperimentLiveStat(TypedDict):
    """What one metric of `ExperimentArmLive` counted."""

    n: int  # Calls counted: successful ones with a price (cost) or a latency
    total: float | None  # Sum over those calls; None when there are none
    mean: float | None
    # Share (0 to 1) of the arm's successful calls that carry the value, so a gap in
    # what was captured shows here; None when there are no successful calls
    coverage: float | None


class ExperimentArmLive(TypedDict):
    """An arm's traffic so far, counted from its logs the way the next score will.

    Only the experiment detail carries it (ISO-8601 UTC timestamps), not the list.
    """

    as_of: str  # When this was computed
    # Exposures Squishling reported for the arm: None unless the experiment comes from
    # Squishling, and 0 means registered but none received yet
    exposures: int | None
    first_exposure_at: str | None
    latest_exposure_at: str | None
    calls: int  # The arm's logs as the score counts them
    failures: int
    cost: ExperimentLiveStat
    latency_ms: ExperimentLiveStat


class ExperimentDetailArm(ExperimentArm):
    """An arm as the experiment detail returns it, with its `live` traffic."""

    live: ExperimentArmLive


class _ExperimentFields(TypedDict):
    id: str  # Hashid
    key: str
    name: str
    hypothesis: str | None
    kind: ExperimentKind
    origin: ExperimentOrigin
    status: ExperimentStatus
    primary_metric: ExperimentPrimaryMetric
    workload_id: str | None
    started_at: str
    evaluate_at: str
    ended_at: str | None
    evaluated_at: str | None
    verdict: ExperimentVerdict | None
    recommended_arm_key: str | None


class ExperimentSummary(_ExperimentFields):
    """An experiment as `GET /api/v2/experiments` lists it (ISO-8601 UTC timestamps).

    Its arms do not carry `live`; the detail's do.
    """

    arms: list[ExperimentArm]


class ExperimentRevision(TypedDict):
    """One challenger of a Squishling experiment, per fingerprint."""

    fingerprint: str
    status: ExperimentStatus
    traffic_percent: float | None  # The challenger's latest share of traffic
    registered_at: str | None  # The first registration's `sent_at`
    ended_at: str | None


class ExperimentArmScore(TypedDict):
    """One arm's score on one metric."""

    n: int  # Requests (or votes, or evals) the arm was scored on
    value: float | None  # The arm's rate or mean; None when `n` is 0
    delta: float | None  # `value` minus the champion's; None for the champion
    z: float | None  # z-score against the champion; None for the champion or untested
    # The highest confidence level `z` reaches: 0.9, 0.95, 0.99, or None. A float
    # because `Literal` cannot hold floats.
    confidence: float | None
    # Probability this arm is best; None until every arm has data.
    p_winner: float | None
    # Why the difference wasn't tested: "needs_participants", "needs_conversions" or
    # "no_variance".
    note: str | None


class ExperimentRateScore(ExperimentArmScore):
    """A score on a rate metric (`correctness_pass_rate`, `feedback`, `failures`)."""

    conversions: int  # How many of `n` counted


class ExperimentAverageScore(ExperimentArmScore):
    """A score on an average metric (`correctness_score`, `cost`, `latency`)."""

    mean: float | None
    stddev: float | None  # Sample standard deviation


class ExperimentResultMetrics(TypedDict):
    """Every metric of an evaluation, each a map of arm key to that arm's score.

    Metrics the server adds later are present at runtime but untyped.
    """

    correctness_pass_rate: dict[str, ExperimentRateScore]  # Higher is better
    feedback: dict[str, ExperimentRateScore]  # Share of positive feedback
    failures: dict[str, ExperimentRateScore]  # Lower is better
    correctness_score: dict[str, ExperimentAverageScore]  # Higher is better
    cost: dict[str, ExperimentAverageScore]  # Per request, lower is better
    latency: dict[str, ExperimentAverageScore]  # Milliseconds, lower is better


# Functional syntax because `from` is a keyword.
ExperimentResultWindow = TypedDict("ExperimentResultWindow", {"from": str, "to": str})


class ExperimentResult(TypedDict, total=False):
    """An experiment's last evaluation.

    `{}` until the first evaluation has run; after it, both `window` (the traffic it
    scored) and `metrics` are present. The body is returned as is, so keys the server
    adds later are in the dict even though they are not declared here.
    """

    window: ExperimentResultWindow
    metrics: ExperimentResultMetrics


class ExperimentDetail(_ExperimentFields):
    """One experiment with its last evaluation and each arm's `live` traffic."""

    arms: list[ExperimentDetailArm]

    result: ExperimentResult
    revisions: list[ExperimentRevision]  # Oldest first; empty unless Squishling's


class ExperimentStatusInfo(TypedDict):
    """Whether an experiment, and each of its fingerprints, should still run.

    What the ingest key reads from `GET /api/v2/experiments/by_key/{key}`, and a subset
    of `ExperimentDetail`, so it reads the same whichever key the SDK holds.
    """

    key: str
    status: ExperimentStatus
    started_at: str
    evaluate_at: str
    ended_at: str | None
    revisions: list[ExperimentRevision]


class ListExperimentsResponse(TypedDict):
    """Result of `ExperimentService.list_experiments`."""

    experiments: list[ExperimentSummary]
    pagination: Pagination


class RegisterExperimentArm(TypedDict):
    """An arm to register. Without a template it is scored on logs tagged with it."""

    key: str
    role: ExperimentArmRole
    name: NotRequired[str]
    template_id: NotRequired[str]  # Hashid
    template_external_key: NotRequired[str]


class ExperimentHypothesis(TypedDict):
    text: str
    lowers: NotRequired[list[str]]
    raises: NotRequired[list[str]]
    holds: NotRequired[list[str]]


class ExperimentWindow(TypedDict):
    starts_at: NotRequired[str | datetime | None]  # `None`: first registration/exposure
    ends_at: str | datetime


class ExperimentUnit(TypedDict, total=False):
    kind: Literal["call", "input", "rule"]
    name: str


class ExperimentChallenger(TypedDict, total=False):
    changed: list[str]
    settings: dict[str, Any]  # The challenger's own configuration


# Squishling's experiment reports, sent through `Coolhand.experiments` exactly as given.
# Field rules are in the API definition (`POST /api/v2/experiment_events`).


class ExperimentRegisteredEvent(TypedDict):
    """Sent the first time a process reports an exposure at a fingerprint and share."""

    type: Literal["experiment.registered"]
    experiment_key: str
    name: NotRequired[str]
    workload: NotRequired[str]  # The declared workload key
    fingerprint: str
    hypothesis: ExperimentHypothesis
    window: ExperimentWindow
    unit: NotRequired[ExperimentUnit]
    traffic_percent: float
    challenger: ExperimentChallenger
    squawk_on_end: NotRequired[bool]
    squishling_version: NotRequired[str]
    sent_at: str | datetime


class ExperimentExposureEvent(TypedDict):
    """One exposed call, on either arm."""

    type: Literal["experiment.exposure"]
    experiment_key: str
    fingerprint: str
    arm: str
    unit_bucket: int  # 0-9999
    traffic_percent: float
    call_id: str
    request_ids: NotRequired[list[str]]  # The call's logs' `client_unique_id`s
    accepted_request_id: NotRequired[str | None]
    occurred_at: str | datetime
    facts: NotRequired[dict[str, Any]]  # Up to 8KB of per-call facts


class ExperimentEndedEvent(TypedDict):
    """Sent the first time a process finds the experiment's window closed."""

    type: Literal["experiment.ended"]
    experiment_key: str
    fingerprint: str
    ended_at: str | datetime
    noticed_at: NotRequired[str | datetime]


ExperimentEventType = Literal[
    "experiment.registered", "experiment.exposure", "experiment.ended"
]


class ExperimentEventResult(TypedDict):
    """The server's verdict on one event of a batch, in the batch's order.

    Describes the per-event result `POST /api/v2/experiment_events` returns; no SDK
    method returns it. `Coolhand.experiments` (the experiment event service) only logs
    rejected events, by name.
    """

    index: int
    type: ExperimentEventType | None  # `None` when the event had no known type
    status: Literal["accepted", "duplicate", "rejected"]  # duplicate: already stored
    errors: dict[str, list[str]] | None  # For a rejected event: field => messages
