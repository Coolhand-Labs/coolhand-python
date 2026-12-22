"""Read access to the Squishling apprentice comparison endpoint.

Wraps `GET /api/v2/apprentice_comparisons`. It requires the client's **private** API key
— the public key is rejected exactly like an invalid one.
"""

from datetime import datetime
from typing import cast

from ._read_service import (
    QueryValue,
    ReadService,
    _pagination_from_headers,
    _timestamp_param,
    _with_query,
)
from .types import ApprenticeComparisonCategory, ApprenticeComparisonResponse

APPRENTICE_COMPARISONS_ENDPOINT = "/api/v2/apprentice_comparisons"


class ApprenticeComparisonService(ReadService):
    """Compare a Squishling apprentice with the Ruby implementation it shadows.

    Example:
        >>> from coolhand import ApprenticeComparisonService
        >>> service = ApprenticeComparisonService(api_key="your-private-api-key")
        >>> result = service.get_apprentice_comparison(workload_id="xwjm0lgsdmy4")
        >>> result["summary"]["comparison"]["verdict"]
    """

    _resource_label = "Apprentice comparison"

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
        """Compare the apprentice with its champion over a window.

        An apprentice is an LLM shadowing a Ruby implementation (the champion), which
        still answers every call. Each call is judged by what people did with the
        champion's answer. `summary.comparison.verdict` is the server's paired exact
        sign test; it is `insufficient_data` below `min_decisive` decisive calls.

        Args:
            workload_id: Workload hashid. An unknown workload is a `422`.
            since: Window start. A `datetime` (naive means UTC) or an ISO8601 string,
                which the server validates. Default: 30 days before `until`.
            until: Window end. Same formats as `since`. Default: now. `since` must be
                before `until`, at most 180 days apart.
            category: Only list `examples` with this outcome; `summary` is unaffected.
                An unknown value is a `422`.
            answer_key: The answer field that is compared. Default: the first field
                ending in `_id`.
            page: Page of `examples`, 1-based.
            per: Examples per page (default 25, max 100). Sent as `per`.

        Returns:
            A dict with `summary`, `examples` and `pagination`, the latter read from the
            `X-Page` / `X-Per-Page` / `X-Total-Count` / `X-Total-Pages` headers, which
            count `examples`, not `summary`. A window with no apprentice calls is a
            normal result with `summary["calls"] == 0` and no examples.

        Raises:
            ValueError: If `since` or `until` is neither a `datetime` nor a string,
                before any request is made.
            CoolhandAPIError: On a non-2xx response, with `status` set — `401` for a
                missing/invalid/public key, `422` for an unknown `category` or
                `workload_id` or a bad window, and `504` when the comparison timed out;
                shorten the window or pass `workload_id`. Also raised, with `status`
                left `None`, on a transport failure or a body that is not a JSON object.
        """
        filters: dict[str, QueryValue] = {
            "workload_id": workload_id,
            "since": _timestamp_param(since, "since"),
            "until": _timestamp_param(until, "until"),
            "category": category,
            "answer_key": answer_key,
            "page": page,
            "per": per,
        }
        url = _with_query(
            f"{self.config['base_url']}{APPRENTICE_COMPARISONS_ENDPOINT}", filters
        )

        body, headers = self._get_json_object(url, "Apprentice comparison")

        examples = body.get("examples")
        self._log(
            f"Fetched apprentice comparison with "
            f"{len(examples) if isinstance(examples, list) else 0} example(s)"
        )
        return cast(
            ApprenticeComparisonResponse,
            {**body, "pagination": _pagination_from_headers(headers, page, per)},
        )
