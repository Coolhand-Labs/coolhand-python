"""Read-only access to the optimization endpoints.

Wraps `GET /api/v2/optimizations` (list) and `GET /api/v2/optimizations/{id}` (show).
An optimization is one of Coolhand's recommendations for cheaper, faster or better
prompts and workflows. Both reads require the client's **private** API key; the public
key is rejected. There are no write endpoints here: linking feedback to an optimization
is `FeedbackLinkService`.
"""

from typing import cast

from ._read_service import (
    QueryValue,
    ReadService,
    _encode_path_id,
    _pagination_from_headers,
    _with_query,
)
from .types import (
    ListOptimizationsResponse,
    Optimization,
    OptimizationCategory,
    OptimizationDetail,
    OptimizationSortBy,
    OptimizationStatus,
    OptimizationType,
)

OPTIMIZATIONS_ENDPOINT = "/api/v2/optimizations"


class OptimizationService(ReadService):
    """Read the client's optimizations, and how each one was completed or dismissed.

    Example:
        >>> from coolhand import OptimizationService
        >>> service = OptimizationService(api_key="your-private-api-key")
        >>> result = service.list_optimizations(status="completed")
        >>> detail = service.get_optimization(result["optimizations"][0]["id"])
    """

    _resource_label = "Optimization"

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
        """List the client's optimizations, highest impact first by default.

        There is deliberately no `client_id`: the client is always derived from the
        authenticating API key.

        Args:
            status: Only optimizations in this status.
            optimization_type: Only this type.
            category: Only this category.
            template_id: Only optimizations on this template (hashid).
            workload_id: Only optimizations on templates in this workload (hashid).
            optimization_id: Only this optimization (hashid).
            search: Case-insensitive substring match against title, analysis or plan.
            days_back: Created (or reopened) within this many days.
            sort_by: "impact_desc" (default), "complexity_asc" or "created_at_desc".
            page: Page number, 1-based.
            per: Page size (default 25, max 100, both enforced server-side).

        Returns:
            A dict with `optimizations` and `pagination`, the latter read from the
            response headers rather than computed from the rows returned. Fields that do
            not apply to an optimization (e.g. `dismissed_at` on a proposed one) are
            absent from it, not `None`.

        Raises:
            CoolhandAPIError: On a non-2xx response, with `status` set — `401` for a
                missing/invalid/public key, `404` when `optimization_id`, `template_id`
                or `workload_id` is not this client's (the same as not existing), `422`
                for an invalid `sort_by`, `status`, `optimization_type`, `category` or
                `days_back`, and `504` when a query exceeds the server's statement
                timeout (retryable: narrow the filters). Also raised, with `status`
                left `None`, on a transport failure or a body that is not the JSON array
                this endpoint returns.
        """
        filters: dict[str, QueryValue] = {
            "status": status,
            "optimization_type": optimization_type,
            "category": category,
            "template_id": template_id,
            "workload_id": workload_id,
            "optimization_id": optimization_id,
            "search": search,
            "days_back": days_back,
            "sort_by": sort_by,
            "page": page,
            "per": per,
        }
        url = _with_query(f"{self.config['base_url']}{OPTIMIZATIONS_ENDPOINT}", filters)

        body, headers = self._get_json_array(url, "Optimization list")

        optimizations: list[Optimization] = body
        self._log(f"Fetched {len(optimizations)} optimization(s)")
        return {
            "optimizations": optimizations,
            "pagination": _pagination_from_headers(headers, page, per),
        }

    def get_optimization(self, optimization_id: str) -> OptimizationDetail:
        """Get one optimization by hashid.

        Args:
            optimization_id: The optimization hashid, i.e. the `id` field from
                `list_optimizations`.

        Returns:
            The optimization in the list shape, plus `agent_instructions` (a markdown
            brief) while it is "proposed".

        Raises:
            ValueError: If `optimization_id` is blank, not a string, or a relative path
                segment (`.`/`..`), before any request is made.
            CoolhandAPIError: On a non-2xx response, with `status` set — `401` for a
                missing/invalid/public key and `404` for an unknown id or one belonging
                to another client (existence is not disclosed). Also raised, with
                `status` left `None`, on a transport failure or a non-JSON-object body.
        """
        encoded_id = _encode_path_id(
            optimization_id, "optimization_id", "get_optimization"
        )
        url = f"{self.config['base_url']}{OPTIMIZATIONS_ENDPOINT}/{encoded_id}"

        body, _headers = self._get_json_object(url, "Optimization")

        optimization = cast(OptimizationDetail, body)
        self._log(f"Fetched optimization {optimization.get('id', 'unknown')}")
        return optimization
