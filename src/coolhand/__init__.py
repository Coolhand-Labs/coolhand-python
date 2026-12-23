"""
Coolhand Python SDK - Automatic monitoring for LLM API calls.

Usage:
    import coolhand  # Auto-initializes and starts monitoring

    # Or configure manually:
    coolhand.Coolhand(api_key="your-key", debug=True)
"""

import logging
from collections.abc import Mapping
from datetime import datetime

from . import copilot_interceptor, httpx_interceptor
from ._read_service import QueryValue
from .apprentice_comparison_service import ApprenticeComparisonService
from .client import CoolhandClient, get_instance, initialize, set_instance
from .declared_context import with_context
from .experiment_event_service import ExperimentEventService
from .experiment_service import ExperimentService
from .feedback_link_service import FeedbackLinkService
from .feedback_service import (
    FeedbackService,
    acreate_feedback,
    create_feedback,
    get_feedback_service,
)
from .help_center_docs import HelpCenterDocs
from .httpx_interceptor import DEFAULT_EXCLUDE_API_PATTERNS, DEFAULT_INTERCEPT_ADDRESSES
from .log_service import LogService
from .model_catalog import ModelCatalog
from .optimization_service import OptimizationService
from .savings_service import SavingsService
from .step_template_service import StepTemplateService
from .template_service import CoolhandAPIError, TemplateService, get_template_service
from .types import (
    ApprenticeComparisonCategory,
    ApprenticeComparisonExample,
    ApprenticeComparisonResponse,
    ApprenticeComparisonResult,
    ApprenticeComparisonSummary,
    ApprenticeComparisonVerdict,
    ApprenticeComparisonWindow,
    BulkLinkFeedbackResult,
    Config,
    DeclaredExperiment,
    ExperimentArm,
    ExperimentArmDeclared,
    ExperimentArmLive,
    ExperimentArmRole,
    ExperimentArmScore,
    ExperimentArmType,
    ExperimentAverageScore,
    ExperimentChallenger,
    ExperimentDetail,
    ExperimentDetailArm,
    ExperimentEndedEvent,
    ExperimentEndStatus,
    ExperimentEventResult,
    ExperimentEventType,
    ExperimentExposureEvent,
    ExperimentHypothesis,
    ExperimentKind,
    ExperimentLiveStat,
    ExperimentOrigin,
    ExperimentPrimaryMetric,
    ExperimentRateScore,
    ExperimentRegisteredEvent,
    ExperimentResult,
    ExperimentResultMetrics,
    ExperimentResultWindow,
    ExperimentRevision,
    ExperimentStatus,
    ExperimentStatusInfo,
    ExperimentSummary,
    ExperimentUnit,
    ExperimentVerdict,
    ExperimentWindow,
    FailureActionableSummary,
    FailureCategory,
    FailureErrorPattern,
    FailureSummaryResponse,
    FailureTemplateBreakdown,
    FeedbackData,
    FeedbackResponse,
    HelpArticle,
    HelpArticleKind,
    HelpArticleSummary,
    HelpArticleTocEntry,
    HelpCategory,
    ListExperimentsResponse,
    ListOptimizationsResponse,
    ListStepTemplatesResponse,
    LlmMetrics,
    LlmRequestLogContent,
    LlmRequestLogCostBreakdown,
    LlmRequestLogOrder,
    LlmRequestLogSummary,
    LlmRequestLogTurnMetric,
    LlmRequestTemplateDetail,
    LlmRequestTemplateStatus,
    LlmRequestTemplateSummary,
    LogPagination,
    ModelCatalogEntry,
    ModelDetail,
    Optimization,
    OptimizationAssignment,
    OptimizationCategory,
    OptimizationCompletionSource,
    OptimizationDetail,
    OptimizationFeedbackLink,
    OptimizationPerson,
    OptimizationSortBy,
    OptimizationStatus,
    OptimizationType,
    OptimizationWarning,
    Pagination,
    RealizedSavings,
    RegisterExperimentArm,
    RegisterExperimentKind,
    RequestData,
    ResponseData,
    SearchHelpArticlesResponse,
    SearchLogsResponse,
    SearchTemplatesResponse,
    SearchWorkloadsResponse,
    StepTemplate,
    StepTemplateEfficiency,
    StepTemplateEfficiencyCohort,
    StepTemplateMetrics,
    StepTemplateToolStat,
    StepTemplateTurnStats,
    StepTemplateType,
    WorkloadMaturity,
    WorkloadMaturityOverride,
    WorkloadSavings,
    WorkloadSummary,
    WorkloadTemplate,
)
from .version import __version__
from .workload_service import WorkloadService

logger = logging.getLogger(__name__)


class Coolhand(CoolhandClient):
    """Main Coolhand class - monitors LLM API calls automatically."""

    def __init__(self, config=None, **kwargs):
        super().__init__(config, **kwargs)

        # Set as global instance
        set_instance(self)

        # Initialize feedback and read services with same config
        self._feedback_service = FeedbackService(self.config)
        self._template_service = TemplateService(self.config)
        self._step_template_service = StepTemplateService(self.config)
        self._optimization_service = OptimizationService(self.config)
        self._workload_service = WorkloadService(self.config)
        self._savings_service = SavingsService(self.config)
        self._apprentice_comparison_service = ApprenticeComparisonService(self.config)
        self._feedback_link_service = FeedbackLinkService(self.config)
        self._log_service = LogService(self.config)
        self._help_center_docs = HelpCenterDocs(self.config)
        self._experiment_service = ExperimentService(self.config)
        self._experiments = ExperimentEventService(self)
        self._model_catalog = ModelCatalog(self.config)

        # Start monitoring
        self.start_monitoring()

        # Note: shutdown() is already registered with atexit by
        # CoolhandClient.__init__ (via super().__init__() above).

        logger.info(f"Coolhand initialized (session: {self.session_id})")

    def start_monitoring(self):
        """Start HTTP monitoring."""
        # Set unconditionally. These are module-level globals shared by every
        # instance in the process, so an omitted intercept_addresses key must
        # actively restore the defaults (None) rather than inherit a previous
        # instance's override. exclude_api_patterns is always present in the
        # default config, so it is passed through for symmetry.
        httpx_interceptor.set_intercept_addresses(
            self.config.get("intercept_addresses")
        )
        httpx_interceptor.set_exclude_api_patterns(
            self.config.get("exclude_api_patterns")
        )
        httpx_interceptor.set_max_body_bytes(self.config.get("max_body_bytes"))
        httpx_interceptor.set_handler(self.log_interaction)
        httpx_interceptor.patch()
        copilot_interceptor.set_handler(self.log_interaction)
        copilot_interceptor.patch()
        logger.info("HTTP monitoring started")

    def stop_monitoring(self):
        """Stop HTTP monitoring."""
        httpx_interceptor.unpatch()
        copilot_interceptor.unpatch()
        logger.info("HTTP monitoring stopped")

    @property
    def feedback_service(self) -> FeedbackService:
        """Get the feedback service instance."""
        return self._feedback_service

    def create_feedback(self, feedback: FeedbackData) -> FeedbackResponse | None:
        """Submit feedback for an LLM response.

        Args:
            feedback: Feedback data. All fields are optional. Provide at least
                one matching field (llm_request_log_id, llm_provider_unique_id,
                original_output, or client_unique_id) to link the feedback to a
                log. For sentiment, prefer `sentiment` ("like"/"dislike"/"neutral")
                over the deprecated boolean `like`.

        Returns:
            FeedbackResponse with created feedback details, or None on error
            (including the rare case of a 2xx response with no body).

        Example:
            >>> # llm_request_log_id: hashid from a prior response (a raw
            >>> # integer FK also still works)
            >>> coolhand_instance.create_feedback({
            ...     "llm_request_log_id": "abc123def456",
            ...     "sentiment": "like",
            ...     "explanation": "Accurate and helpful response"
            ... })
        """
        return self._feedback_service.create_feedback(feedback)

    async def acreate_feedback(self, feedback: FeedbackData) -> FeedbackResponse | None:
        """Async equivalent of `create_feedback`.

        Runs the blocking HTTP call on a worker thread via `asyncio.to_thread`
        so it never blocks the caller's event loop. See `create_feedback` for
        argument and return value details.
        """
        return await self._feedback_service.acreate_feedback(feedback)

    @property
    def template_service(self) -> TemplateService:
        """Get the template service instance."""
        return self._template_service

    def search_templates(
        self,
        *,
        search: str | None = None,
        workload_id: str | None = None,
        status: LlmRequestTemplateStatus | None = None,
        include_deprecated: bool | None = None,
        include_system: bool | None = None,
        include_metrics: bool | None = None,
        days_back: int | None = None,
        since: datetime | str | None = None,
        until: datetime | str | None = None,
        page: int | None = None,
        per: int | None = None,
    ) -> SearchTemplatesResponse:
        """List the LLM request templates your logs are matched against.

        Requires the **private** API key. Search is a parameter on the list endpoint
        rather than a route of its own, so this is one method and not a list/search
        pair. The "Unmatched" / "Ignored API Calls" system buckets are hidden unless
        `include_system=True`. `include_metrics=True` adds a `metrics` object per
        template over a rolling `days_back` window or an explicit `since` / `until`
        one (`datetime` or ISO8601 string).

        See `TemplateService.search_templates` for the full filter and error reference.

        Returns:
            A dict with `templates` (newest first) and `pagination`, the latter read
            from the response headers.

        Raises:
            CoolhandAPIError: On a non-2xx response, with the HTTP status on `status`.
                A `504` is expected and retryable rather than a bug.
        """
        return self._template_service.search_templates(
            search=search,
            workload_id=workload_id,
            status=status,
            include_deprecated=include_deprecated,
            include_system=include_system,
            include_metrics=include_metrics,
            days_back=days_back,
            since=since,
            until=until,
            page=page,
            per=per,
        )

    def get_template(
        self,
        template_id: str,
        *,
        include_metrics: bool | None = None,
        days_back: int | None = None,
        since: datetime | str | None = None,
        until: datetime | str | None = None,
    ) -> LlmRequestTemplateDetail:
        """Get a single template by hashid, including both prompt patterns.

        Requires the **private** API key. Deprecated and system templates are reachable
        here by id with no opt-in flag, unlike the list. `metrics` is returned by
        default, over `days_back` or an explicit `since` / `until` window.

        Args:
            template_id: The template hashid, i.e. the `id` field from
                `search_templates`.
            include_metrics: Pass `False` to omit `metrics` (server default is true),
                which also skips validating the window.
            days_back: Rolling metrics window in days. Ignored when `since` is given.
            since: Metrics window start, inclusive (`datetime` or ISO8601 string).
            until: Metrics window end, exclusive; defaults to now.

        Raises:
            ValueError: If `template_id` is blank, not a string, or a relative path
                segment, or if `since`/`until` is neither a `datetime` nor a string.
            CoolhandAPIError: On a non-2xx response, with the HTTP status on `status`
                (`404` for an unknown id or one belonging to another client).
        """
        return self._template_service.get_template(
            template_id,
            include_metrics=include_metrics,
            days_back=days_back,
            since=since,
            until=until,
        )

    @property
    def step_template_service(self) -> StepTemplateService:
        """Get the step template service instance."""
        return self._step_template_service

    def list_step_templates(
        self,
        *,
        search: str | None = None,
        step_type: StepTemplateType | None = None,
        include_metrics: bool | None = None,
        page: int | None = None,
        per: int | None = None,
    ) -> ListStepTemplatesResponse:
        """List the skills and recurring steps detected in your captured agent sessions.

        Requires the **private** API key. `include_metrics=True` adds a `metrics` object
        per step template and makes the server cap `per` at 25.

        See `StepTemplateService.list_step_templates` for the full filter and error
        reference.

        Returns:
            A dict with `step_templates` (newest first) and `pagination`, the latter
            read from the response headers.

        Raises:
            CoolhandAPIError: On a non-2xx response, with the HTTP status on `status`
                (`422` for an unknown `step_type`). A `504` is expected and retryable
                rather than a bug.
        """
        return self._step_template_service.list_step_templates(
            search=search,
            step_type=step_type,
            include_metrics=include_metrics,
            page=page,
            per=per,
        )

    def get_step_template(
        self,
        step_template_id: int,
        *,
        include_metrics: bool | None = None,
    ) -> StepTemplate:
        """Get one step template by its integer id.

        Requires the **private** API key. `metrics` is returned by default, unlike on
        the list; pass `include_metrics=False` to skip the metrics queries.

        Args:
            step_template_id: The integer `id` from `list_step_templates`.
            include_metrics: Pass `False` to omit `metrics` (server default is true).

        Raises:
            ValueError: If `step_template_id` is not a positive integer.
            CoolhandAPIError: On a non-2xx response, with the HTTP status on `status`
                (`404` for an unknown id, a draft or failed step template, or one
                belonging to another client).
        """
        return self._step_template_service.get_step_template(
            step_template_id, include_metrics=include_metrics
        )

    @property
    def optimization_service(self) -> OptimizationService:
        """Get the optimization service instance."""
        return self._optimization_service

    def list_optimizations(
        self,
        *,
        status: OptimizationStatus | None = None,
        optimization_type: OptimizationType | None = None,
        category: OptimizationCategory | None = None,
        template_id: str | None = None,
        workload_id: str | None = None,
        optimization_id: str | None = None,
        search: str | None = None,
        days_back: int | None = None,
        sort_by: OptimizationSortBy | None = None,
        page: int | None = None,
        per: int | None = None,
    ) -> ListOptimizationsResponse:
        """List your optimizations, Coolhand's recommendations, highest impact first.

        Requires the **private** API key. Fields that do not apply to an optimization
        (e.g. `completed_at` on a proposed one) are absent, not `None`.

        See `OptimizationService.list_optimizations` for the full filter and error
        reference.

        Returns:
            A dict with `optimizations` and `pagination`, the latter read from the
            response headers.

        Raises:
            CoolhandAPIError: On a non-2xx response, with the HTTP status on `status`
                (`404` for an id filter that is not yours, `422` for an invalid filter
                value). A `504` is expected and retryable rather than a bug.
        """
        return self._optimization_service.list_optimizations(
            status=status,
            optimization_type=optimization_type,
            category=category,
            template_id=template_id,
            workload_id=workload_id,
            optimization_id=optimization_id,
            search=search,
            days_back=days_back,
            sort_by=sort_by,
            page=page,
            per=per,
        )

    def get_optimization(self, optimization_id: str) -> OptimizationDetail:
        """Get one optimization by hashid.

        Requires the **private** API key. Same shape as a list item, plus
        `agent_instructions` while it is "proposed".

        Args:
            optimization_id: The `id` from `list_optimizations`.

        Raises:
            ValueError: If `optimization_id` is blank or a relative path segment.
            CoolhandAPIError: On a non-2xx response, with the HTTP status on `status`
                (`404` for an unknown id or one belonging to another client).
        """
        return self._optimization_service.get_optimization(optimization_id)

    @property
    def workload_service(self) -> WorkloadService:
        """Get the workload service instance."""
        return self._workload_service

    def search_workloads(
        self,
        *,
        search: str | None = None,
        include_archived: bool | None = None,
        include_system: bool | None = None,
        include_templates: bool | None = None,
        include_metrics: bool | None = None,
        days_back: int | None = None,
        since: datetime | str | None = None,
        until: datetime | str | None = None,
        page: int | None = None,
        per: int | None = None,
    ) -> SearchWorkloadsResponse:
        """List your workloads, optionally with cost and performance metrics.

        Requires the **private** API key. A workload's `id` is its hashid, the value the
        `workload_id` filter on `search_templates` and `search_logs` expects.

        See `WorkloadService.search_workloads` for the full filter and error reference.

        Raises:
            ValueError: If `since`/`until` is neither a `datetime` nor a string.
            CoolhandAPIError: On a non-2xx response, with the HTTP status on `status`.
                A `504` is expected and retryable rather than a bug.
        """
        return self._workload_service.search_workloads(
            search=search,
            include_archived=include_archived,
            include_system=include_system,
            include_templates=include_templates,
            include_metrics=include_metrics,
            days_back=days_back,
            since=since,
            until=until,
            page=page,
            per=per,
        )

    def get_workload(self, workload_id: str) -> WorkloadSummary:
        """Get a single workload by hashid.

        Requires the **private** API key. Archived and system workloads are reachable
        here by id with no opt-in flag. Returns the same fields as a `search_workloads`
        row, without `metrics` or `templates`.

        Args:
            workload_id: The workload hashid, i.e. the `id` field from
                `search_workloads`.

        Raises:
            ValueError: If `workload_id` is blank, not a string, or a relative path
                segment.
            CoolhandAPIError: On a non-2xx response, with the HTTP status on `status`
                (`404` for an unknown id or one belonging to another client; `504`
                is retryable as is).
        """
        return self._workload_service.get_workload(workload_id)

    @property
    def savings_service(self) -> SavingsService:
        """Get the savings service instance."""
        return self._savings_service

    def get_realized_savings(self) -> RealizedSavings:
        """Get the savings this client has realized by switching templates or models.

        Requires the **private** API key and takes no parameters: the client is derived
        from the key and the comparison window (deprecations in the last three months)
        is fixed server-side. Each workload row's `id` is the workload hashid, so rows
        join to `search_workloads` on `id`. The savings are NOT windowed by `days_back`,
        unlike a workload's `metrics`, so a workload's `savings` can exceed its
        windowed cost.

        See `SavingsService.get_realized_savings` for the response and error reference.

        Returns:
            A dict with `total`, `cost_at_previous_versions`, `percent` and `workloads`;
            zeros and an empty list for a client with nothing to compare.

        Raises:
            CoolhandAPIError: On a non-2xx response, with the HTTP status on `status`
                (`401` for a missing/invalid/public key; `503` when the comparison could
                not be computed, which is retryable and not the same as zero savings).
        """
        return self._savings_service.get_realized_savings()

    @property
    def apprentice_comparison_service(self) -> ApprenticeComparisonService:
        """Get the apprentice comparison service instance."""
        return self._apprentice_comparison_service

    def get_apprentice_comparison(
        self,
        *,
        workload_id: str | None = None,
        since: datetime | str | None = None,
        until: datetime | str | None = None,
        category: ApprenticeComparisonCategory | None = None,
        answer_key: str | None = None,
        page: int | None = None,
        per: int | None = None,
    ) -> ApprenticeComparisonResponse:
        """Compare a Squishling apprentice with the Ruby implementation it shadows.

        Requires the **private** API key. Calls are judged by what people did with the
        Ruby (champion) answers; `summary.comparison.verdict` is the server's sign test.
        `per` is the page size of `examples` (the wire name is `per`, not `per_page`).

        See `ApprenticeComparisonService.get_apprentice_comparison` for the full filter
        and error reference.

        Returns:
            A dict with `summary`, `examples` and `pagination`, the latter read from the
            response headers and counting `examples`.

        Raises:
            ValueError: If `since`/`until` is neither a `datetime` nor a string.
            CoolhandAPIError: On a non-2xx response, with the HTTP status on `status`
                (`422` for an unknown `category` or `workload_id` or a bad window; `504`
                is retryable with a shorter window or a `workload_id`).
        """
        return self._apprentice_comparison_service.get_apprentice_comparison(
            workload_id=workload_id,
            since=since,
            until=until,
            category=category,
            answer_key=answer_key,
            page=page,
            per=per,
        )

    @property
    def log_service(self) -> LogService:
        """Get the log read service instance."""
        return self._log_service

    def search_logs(
        self,
        *,
        template_id: str | None = None,
        workload_id: str | None = None,
        system_prompt_contains: str | None = None,
        user_prompt_contains: str | None = None,
        error_contains: str | None = None,
        model: str | None = None,
        source_api: str | None = None,
        source_api_result: str | None = None,
        source_application: str | None = None,
        project_path: str | None = None,
        experiment_key: str | None = None,
        experiment_arm: str | None = None,
        unmatched_only: bool | None = None,
        days_back: int | None = None,
        since: datetime | str | None = None,
        until: datetime | str | None = None,
        min_cost: float | None = None,
        order: LlmRequestLogOrder | None = None,
        include_prompts: bool | None = None,
        sort: str | None = None,
        include_total: bool | None = None,
        page: int | None = None,
        per: int | None = None,
    ) -> SearchLogsResponse:
        """Search the logs Coolhand has collected, with per-log `cost`.

        Requires the **private** API key. `since` / `until` bound `created_at` and
        replace `days_back`; `min_cost` and `order="cost_desc"` limit the result to logs
        that can be priced.

        See `LogService.search_logs` for the full filter and error reference.

        Raises:
            ValueError: If `since`/`until` is neither a `datetime` nor a string.
            CoolhandAPIError: On a non-2xx response, with the HTTP status on `status`.
        """
        return self._log_service.search_logs(
            template_id=template_id,
            workload_id=workload_id,
            system_prompt_contains=system_prompt_contains,
            user_prompt_contains=user_prompt_contains,
            error_contains=error_contains,
            model=model,
            source_api=source_api,
            source_api_result=source_api_result,
            source_application=source_application,
            project_path=project_path,
            experiment_key=experiment_key,
            experiment_arm=experiment_arm,
            unmatched_only=unmatched_only,
            days_back=days_back,
            since=since,
            until=until,
            min_cost=min_cost,
            order=order,
            include_prompts=include_prompts,
            sort=sort,
            include_total=include_total,
            page=page,
            per=per,
        )

    def failure_summary(
        self, *, days_back: int | None = None
    ) -> FailureSummaryResponse:
        """Summarize your failed requests by error pattern and by template.

        Requires the **private** API key. Pass an entry's `error_pattern` as
        `error_contains` to `search_logs` to list the logs behind it.

        See `LogService.failure_summary` for the response and error reference.

        Raises:
            CoolhandAPIError: On a non-2xx response, with the HTTP status on `status`
                (`422` for a non-positive `days_back`; `504` is retryable with a
                smaller one).
        """
        return self._log_service.failure_summary(days_back=days_back)

    def get_log(
        self,
        log_id: str,
        *,
        section: str | None = None,
        max_chars: int | None = None,
        search_query: str | None = None,
        include_thinking: bool | None = None,
        include_turn_metrics: bool | None = None,
    ) -> LlmRequestLogContent:
        """Get one log's content, `cost` and `cost_breakdown` by hashid.

        Requires the **private** API key. `include_turn_metrics=True` adds
        `turn_metrics`, the per-turn breakdown of a captured agent session (`None` for
        any other log).

        Raises:
            ValueError: If `log_id` is blank, not a string, or a relative path segment,
                or if `search_query` is given but blank.
            CoolhandAPIError: On a non-2xx response, with the HTTP status on `status`
                (`404` for an unknown id or one belonging to another client).
        """
        return self._log_service.get_log(
            log_id,
            section=section,
            max_chars=max_chars,
            search_query=search_query,
            include_thinking=include_thinking,
            include_turn_metrics=include_turn_metrics,
        )

    @property
    def help_center_docs(self) -> HelpCenterDocs:
        """Get the help center service instance."""
        return self._help_center_docs

    def search_help_articles(
        self,
        *,
        query: str | None = None,
        category: str | None = None,
        page: int | None = None,
        per_page: int | None = None,
    ) -> SearchHelpArticlesResponse:
        """Search or list the Coolhand help center, sending this client's key.

        The reads need no key; to use them without a `Coolhand` instance, construct
        `HelpCenterDocs()` directly. See
        `HelpCenterDocs.search_help_articles` for the parameters, the category
        filter and the errors.

        Returns:
            A dict with `articles` and `pagination`, the latter read from the response
            headers.
        """
        return self._help_center_docs.search_help_articles(
            query=query, category=category, page=page, per_page=per_page
        )

    def get_help_article(self, slug: str) -> HelpArticle:
        """Fetch one help center article by slug, with its markdown `body`.

        Raises:
            ValueError: If `slug` is blank, not a string, or a relative path segment.
            CoolhandAPIError: On a non-2xx response, with the HTTP status on `status`
                (`404` for an unknown or unpublished slug).
        """
        return self._help_center_docs.get_help_article(slug)

    def list_help_categories(self) -> list[HelpCategory]:
        """List the help center sections, for use as `category` in a search.

        Raises:
            CoolhandAPIError: On a non-2xx response, with the HTTP status on `status`.
        """
        return self._help_center_docs.list_help_categories()

    @property
    def model_catalog(self) -> ModelCatalog:
        """Get the model catalog service instance."""
        return self._model_catalog

    def search_models(
        self,
        *,
        source_api: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        model_type: str | None = None,
        sort: str | None = None,
        capability: str | list[str] | None = None,
        input_modality: str | list[str] | None = None,
        output_modality: str | list[str] | None = None,
        available_for_bakeoff: bool | None = None,
        include_deprecated: bool | None = None,
        predicates: Mapping[str, QueryValue] | None = None,
    ) -> list[ModelCatalogEntry]:
        """Search the model and pricing catalog, sending this client's key.

        The reads need no key (anonymous callers get 1 request per minute per IP; only a
        private key lifts that, a public key does not). To use them without a `Coolhand`
        instance, construct `ModelCatalog()` directly. See `ModelCatalog.search_models`
        for the filters and the errors.
        """
        return self._model_catalog.search_models(
            source_api=source_api,
            provider=provider,
            model=model,
            model_type=model_type,
            sort=sort,
            capability=capability,
            input_modality=input_modality,
            output_modality=output_modality,
            available_for_bakeoff=available_for_bakeoff,
            include_deprecated=include_deprecated,
            predicates=predicates,
        )

    def get_model(self, slug: str) -> ModelDetail:
        """Fetch one catalog model by slug, with its full pricing record.

        Raises:
            ValueError: If `slug` is blank, not a string, or a relative path segment.
            CoolhandAPIError: On a non-2xx response, with the HTTP status on `status`
                (`404` for an unknown slug).
        """
        return self._model_catalog.get_model(slug)

    @property
    def feedback_link_service(self) -> FeedbackLinkService:
        """Get the feedback link service instance."""
        return self._feedback_link_service

    def link_feedback(
        self,
        optimization_id: str,
        feedback_id: str,
        *,
        note: str | None = None,
    ) -> OptimizationFeedbackLink:
        """Link one feedback to an optimization as evidence.

        Requires the **private** API key. The returned `id` is the link's hashid,
        which `unlink_feedback` takes. See `FeedbackLinkService.link_feedback`.

        Raises:
            ValueError: If an id is blank.
            CoolhandAPIError: On a non-2xx response, with the HTTP status on `status`
                (`422` already linked, `404` unknown optimization or feedback).
        """
        return self._feedback_link_service.link_feedback(
            optimization_id, feedback_id, note=note
        )

    def bulk_link_feedback(
        self,
        optimization_id: str,
        feedback_ids: list[str] | tuple[str, ...],
        *,
        note: str | None = None,
    ) -> BulkLinkFeedbackResult:
        """Link many feedbacks to an optimization, 100 ids per request.

        Requires the **private** API key. Counts are summed and `not_found`
        concatenated across batches; already-linked ids are counted, not errors. See
        `FeedbackLinkService.bulk_link_feedback`.

        Raises:
            ValueError: If `feedback_ids` is empty or has a blank id; raised before
                any request is sent.
            CoolhandAPIError: On a non-2xx response; earlier batches stay applied.
        """
        return self._feedback_link_service.bulk_link_feedback(
            optimization_id, feedback_ids, note=note
        )

    def unlink_feedback(self, optimization_id: str, link_id: str) -> None:
        """Remove a feedback link (by the link's hashid, not the feedback's).

        Requires the **private** API key.

        Raises:
            ValueError: If an id is blank.
            CoolhandAPIError: On a non-2xx response (`404` if the link does not exist).
        """
        self._feedback_link_service.unlink_feedback(optimization_id, link_id)

    @property
    def experiment_service(self) -> ExperimentService:
        """Get the experiment service instance (`ExperimentService`: the private-key
        reads and writes, and `experiment_status`). The experiment event service is
        `experiments`."""
        return self._experiment_service

    @property
    def experiments(self) -> ExperimentEventService:
        """The experiment event service (`ExperimentEventService`).

        `register`, `expose` and `ended` queue Squishling's experiment events and
        return at once. They are batched to Coolhand with this instance's key (the
        ingest key is enough) and never raise. Pending events are sent by `flush()`
        and at process exit. Not to be confused with `experiment_service`, which holds
        the private-key reads and writes.
        """
        return self._experiments

    def experiment_status(self, key: str) -> ExperimentStatusInfo | None:
        """Whether an experiment, and each of its fingerprints, should still run.

        Works with the ingest key, which reads only experiments Squishling reported.
        Cached per key for 60 seconds (a 404 or failure for 5). See
        `ExperimentService.experiment_status`.

        Returns:
            The status, or `None` for an unknown key, any error or a timeout. Never
            raises.
        """
        return self._experiment_service.experiment_status(key)

    async def aexperiment_status(self, key: str) -> ExperimentStatusInfo | None:
        """Async `experiment_status`, run on a worker thread via `asyncio.to_thread`."""
        return await self._experiment_service.aexperiment_status(key)

    def list_experiments(
        self,
        *,
        status: ExperimentStatus | None = None,
        origin: ExperimentOrigin | None = None,
        kind: ExperimentKind | None = None,
        workload_id: str | None = None,
        q: str | None = None,
        page: int | None = None,
        per: int | None = None,
    ) -> ListExperimentsResponse:
        """List your experiments (A/B tests), newest first.

        Requires the **private** API key. See `ExperimentService.list_experiments`.

        Returns:
            A dict with `experiments` and `pagination`, the latter read from the
            response headers.

        Raises:
            CoolhandAPIError: On a non-2xx response, with the HTTP status on `status`
                (`401` for a public key, `422` for an unknown filter value).
        """
        return self._experiment_service.list_experiments(
            status=status,
            origin=origin,
            kind=kind,
            workload_id=workload_id,
            q=q,
            page=page,
            per=per,
        )

    def get_experiment(self, experiment_id: str) -> ExperimentDetail:
        """Get one experiment by hashid, with its last evaluation (`result`).

        Requires the **private** API key.

        Raises:
            ValueError: If `experiment_id` is blank or a relative path segment.
            CoolhandAPIError: On a non-2xx response (`404` for an unknown id or another
                client's).
        """
        return self._experiment_service.get_experiment(experiment_id)

    def get_experiment_by_key(self, key: str) -> ExperimentDetail:
        """Get one experiment by the key it was registered with.

        Requires the **private** API key; with the ingest key use `experiment_status`.

        Raises:
            ValueError: If `key` is blank or has an empty, `.` or `..` path segment.
            CoolhandAPIError: On a non-2xx response (`404` for an unknown key).
        """
        return self._experiment_service.get_experiment_by_key(key)

    def register_experiment(
        self,
        *,
        key: str,
        name: str,
        evaluate_at: datetime | str,
        arms: list[RegisterExperimentArm],
        hypothesis: str | None = None,
        kind: RegisterExperimentKind | None = None,
        primary_metric: ExperimentPrimaryMetric | None = None,
        started_at: datetime | str | None = None,
        workload_id: str | None = None,
    ) -> ExperimentDetail:
        """Register an A/B test for Coolhand to score: 2-10 `arms`, one `champion`.

        Requires the **private** API key. See `ExperimentService.register_experiment`.

        Raises:
            CoolhandAPIError: On a non-2xx response (`422` with
                `{"errors": {field: [messages]}}` for an invalid experiment).
            ValueError: If `evaluate_at` or `started_at` is neither a `datetime`
                nor a string.
        """
        return self._experiment_service.register_experiment(
            key=key,
            name=name,
            evaluate_at=evaluate_at,
            arms=arms,
            hypothesis=hypothesis,
            kind=kind,
            primary_metric=primary_metric,
            started_at=started_at,
            workload_id=workload_id,
        )

    def update_experiment(
        self,
        experiment_id: str,
        *,
        name: str | None = None,
        hypothesis: str | None = None,
        primary_metric: ExperimentPrimaryMetric | None = None,
        evaluate_at: datetime | str | None = None,
        status: ExperimentEndStatus | None = None,
    ) -> ExperimentDetail:
        """Change an experiment, or end it with `status="concluded"` / `"cancelled"`.

        Requires the **private** API key. Only the fields given are sent.

        Raises:
            ValueError: If `experiment_id` is blank or a relative path segment, no
                field is given, or `evaluate_at` is neither a `datetime` nor a string.
            CoolhandAPIError: On a non-2xx response (`422` for reopening an ended test,
                `404` for an unknown id).
        """
        return self._experiment_service.update_experiment(
            experiment_id,
            name=name,
            hypothesis=hypothesis,
            primary_metric=primary_metric,
            evaluate_at=evaluate_at,
            status=status,
        )


# Module-level convenience functions
def status() -> dict:
    """Get status of global instance."""
    instance = get_instance()
    if instance:
        return instance.get_stats()
    return {"error": "Not initialized"}


def start_monitoring():
    """Start monitoring on global instance."""
    instance = get_instance()
    if instance and hasattr(instance, "start_monitoring"):
        instance.start_monitoring()


def stop_monitoring():
    """Stop monitoring on global instance."""
    instance = get_instance()
    if instance and hasattr(instance, "stop_monitoring"):
        instance.stop_monitoring()


def shutdown():
    """Shutdown global instance."""
    instance = get_instance()
    if instance:
        instance.shutdown()


def get_global_instance():
    """Get global instance (for compatibility)."""
    return get_instance()


# Auto-initialize on import
try:
    if get_instance() is None:
        _instance = Coolhand()
        logger.info("Coolhand auto-initialized with global monitoring enabled")
except Exception as e:
    logger.debug(f"Auto-initialization skipped: {e}")


__all__ = [
    "__version__",
    "Coolhand",
    "Config",
    "DEFAULT_EXCLUDE_API_PATTERNS",
    "DEFAULT_INTERCEPT_ADDRESSES",
    "RequestData",
    "ResponseData",
    "FailureActionableSummary",
    "FailureCategory",
    "FailureErrorPattern",
    "FailureSummaryResponse",
    "FailureTemplateBreakdown",
    "FeedbackData",
    "FeedbackResponse",
    "FeedbackService",
    "get_feedback_service",
    "create_feedback",
    "acreate_feedback",
    "CoolhandAPIError",
    "ApprenticeComparisonCategory",
    "ApprenticeComparisonExample",
    "ApprenticeComparisonResponse",
    "ApprenticeComparisonResult",
    "ApprenticeComparisonService",
    "ApprenticeComparisonSummary",
    "ApprenticeComparisonVerdict",
    "ApprenticeComparisonWindow",
    "BulkLinkFeedbackResult",
    "DeclaredExperiment",
    "ExperimentArm",
    "ExperimentArmDeclared",
    "ExperimentArmLive",
    "ExperimentArmRole",
    "ExperimentArmScore",
    "ExperimentArmType",
    "ExperimentAverageScore",
    "ExperimentChallenger",
    "ExperimentDetail",
    "ExperimentDetailArm",
    "ExperimentEndedEvent",
    "ExperimentEndStatus",
    "ExperimentEventResult",
    "ExperimentEventService",
    "ExperimentEventType",
    "ExperimentExposureEvent",
    "ExperimentHypothesis",
    "ExperimentKind",
    "ExperimentLiveStat",
    "ExperimentOrigin",
    "ExperimentPrimaryMetric",
    "ExperimentRateScore",
    "ExperimentRegisteredEvent",
    "ExperimentResult",
    "ExperimentResultMetrics",
    "ExperimentResultWindow",
    "ExperimentRevision",
    "ExperimentService",
    "ExperimentStatus",
    "ExperimentStatusInfo",
    "ExperimentSummary",
    "ExperimentUnit",
    "ExperimentVerdict",
    "ExperimentWindow",
    "ListExperimentsResponse",
    "RegisterExperimentArm",
    "RegisterExperimentKind",
    "FeedbackLinkService",
    "Optimization",
    "OptimizationAssignment",
    "OptimizationCategory",
    "OptimizationCompletionSource",
    "OptimizationDetail",
    "OptimizationFeedbackLink",
    "OptimizationPerson",
    "OptimizationService",
    "OptimizationSortBy",
    "OptimizationStatus",
    "OptimizationType",
    "OptimizationWarning",
    "HelpArticle",
    "HelpArticleKind",
    "HelpArticleSummary",
    "HelpArticleTocEntry",
    "HelpCategory",
    "LlmMetrics",
    "LlmRequestLogContent",
    "LlmRequestLogCostBreakdown",
    "LlmRequestLogOrder",
    "LlmRequestLogSummary",
    "LlmRequestLogTurnMetric",
    "LlmRequestTemplateDetail",
    "LlmRequestTemplateStatus",
    "LlmRequestTemplateSummary",
    "ListOptimizationsResponse",
    "ListStepTemplatesResponse",
    "LogPagination",
    "LogService",
    "Pagination",
    "HelpCenterDocs",
    "ModelCatalog",
    "ModelCatalogEntry",
    "ModelDetail",
    "RealizedSavings",
    "SavingsService",
    "SearchHelpArticlesResponse",
    "SearchLogsResponse",
    "SearchTemplatesResponse",
    "SearchWorkloadsResponse",
    "StepTemplate",
    "StepTemplateEfficiency",
    "StepTemplateEfficiencyCohort",
    "StepTemplateMetrics",
    "StepTemplateService",
    "StepTemplateToolStat",
    "StepTemplateTurnStats",
    "StepTemplateType",
    "TemplateService",
    "WorkloadMaturity",
    "WorkloadMaturityOverride",
    "WorkloadSavings",
    "WorkloadService",
    "WorkloadSummary",
    "WorkloadTemplate",
    "get_template_service",
    "with_context",
    "initialize",
    "get_instance",
    "get_global_instance",
    "status",
    "start_monitoring",
    "stop_monitoring",
    "shutdown",
]
