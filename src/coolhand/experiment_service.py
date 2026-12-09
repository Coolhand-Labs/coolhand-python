"""Read-only access to the experiment (A/B test) endpoints.

Wraps `GET /api/v2/experiments` (list) and `GET /api/v2/experiments/{id}` (show). Both
require the client's **private** API key; the public key is rejected.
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
    ExperimentDetail,
    ExperimentKind,
    ExperimentOrigin,
    ExperimentStatus,
    ExperimentSummary,
    ListExperimentsResponse,
)

EXPERIMENTS_ENDPOINT = "/api/v2/experiments"


class ExperimentService(ReadService):
    """Read your A/B tests (experiments) and their statistical evaluation.

    Both methods return the parsed body unchanged, so fields the server adds later reach
    the caller without an SDK release.

    Example:
        >>> from coolhand import ExperimentService
        >>> service = ExperimentService(api_key="your-private-api-key")
        >>> result = service.list_experiments(status="running")
        >>> detail = service.get_experiment(result["experiments"][0]["id"])
        >>> detail["result"].get("metrics")
    """

    _resource_label = "Experiment"

    def list_experiments(
        self,
        *,
        status: ExperimentStatus | None = None,
        origin: ExperimentOrigin | None = None,
        kind: ExperimentKind | None = None,
        workload_id: str | None = None,
        page: int | None = None,
        per: int | None = None,
    ) -> ListExperimentsResponse:
        """List the client's experiments, newest first.

        Detected, bakeoff, API-registered, admin and Squishling experiments alike.
        There is deliberately no `client_id`: the client is derived from the API key.
        Per-metric scores are only on `get_experiment`.

        Args:
            status: "running", "concluded" or "cancelled".
            origin: "detected", "bakeoff", "api", "admin" or "squishling".
            kind: "model", "temperature", "provider", "mixed", "prompt", "bakeoff" or
                "custom".
            workload_id: Workload hashid, e.g. an `id` from `search_workloads`.
            page: Page number, 1-based.
            per: Page size (default 25, max 100, both enforced server-side).

        Returns:
            A dict with `experiments` (newest first) and `pagination`, the latter read
            from the response headers rather than computed from the rows returned.

        Raises:
            CoolhandAPIError: On a non-2xx response, with `status` set — `401` for a
                missing/invalid/public key, `422` for a filter value outside its enum
                or a `workload_id` that is not one of the client's workloads. Also
                raised, with `status` left `None`, on a transport failure or a body
                that is not the JSON array this endpoint returns.
        """
        filters: dict[str, QueryValue] = {
            "status": status,
            "origin": origin,
            "kind": kind,
            "workload_id": workload_id,
            "page": page,
            "per": per,
        }
        url = _with_query(f"{self.config['base_url']}{EXPERIMENTS_ENDPOINT}", filters)

        body, headers = self._get_json_array(url, "Experiment list")

        experiments: list[ExperimentSummary] = body
        self._log(f"Fetched {len(experiments)} experiment(s)")
        return {
            "experiments": experiments,
            "pagination": _pagination_from_headers(headers, page, per),
        }

    def get_experiment(self, experiment_id: str) -> ExperimentDetail:
        """Get one experiment by hashid, with its last evaluation and revisions.

        Args:
            experiment_id: The experiment hashid, i.e. the `id` from `list_experiments`.

        Returns:
            The experiment: the list fields plus `result` and `revisions`. `result` is
            `{}` until the first evaluation has run, then has `window` and `metrics`
            (each metric a dict of arm key to score).

        Raises:
            ValueError: If `experiment_id` is not a non-empty string, or is `.` or
                `..`, before any request is made.
            CoolhandAPIError: On a non-2xx response, with `status` set — `401` for a
                missing/invalid/public key, `404` for an unknown id or another
                client's experiment. Also raised, with `status` left `None`, on a
                transport failure or a non-JSON-object body.
        """
        encoded = _encode_path_id(experiment_id, "experiment_id", "get_experiment")
        url = f"{self.config['base_url']}{EXPERIMENTS_ENDPOINT}/{encoded}"

        body, _headers = self._get_json_object(url, "Experiment")

        experiment = cast(ExperimentDetail, body)
        self._log(f"Fetched experiment {experiment.get('id', 'unknown')}")
        return experiment
