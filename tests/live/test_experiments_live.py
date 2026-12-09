"""End-to-end proof of the experiment reads against a REAL Coolhand server.

Nothing here is mocked. Run it with `make test-live` (see the Makefile for the
environment it needs). The key's client needs at least one experiment; these tests read
it and never create one. Every request is read-only.
"""

import json
from urllib.request import Request, urlopen

import pytest

from coolhand import CoolhandAPIError, ExperimentService

from .live_env import LIVE_API_KEY, LIVE_BASE_URL, LIVE_TIMEOUT_SECONDS
from .live_env import live_service as _live_service

SUMMARY_FIELDS = [
    "id",
    "key",
    "name",
    "hypothesis",
    "kind",
    "origin",
    "status",
    "primary_metric",
    "workload_id",
    "started_at",
    "evaluate_at",
    "ended_at",
    "evaluated_at",
    "verdict",
    "recommended_arm_key",
    "arms",
]


def live_service(api_key: str = LIVE_API_KEY) -> ExperimentService:
    return _live_service(ExperimentService, api_key)


def first_experiment() -> dict:
    experiments = live_service().list_experiments(per=1)["experiments"]
    if not experiments:
        raise RuntimeError(
            "The live client has no experiments to read; these tests do not create one."
        )
    return experiments[0]


def raw_get(path: str) -> dict:
    request = Request(
        f"{LIVE_BASE_URL}{path}",
        headers={"Accept": "application/json", "X-API-Key": LIVE_API_KEY},
    )
    with urlopen(request, timeout=LIVE_TIMEOUT_SECONDS) as response:
        assert response.status == 200
        return json.loads(response.read().decode("utf-8"))


class TestListExperimentsLive:
    def test_lists_summaries_with_pagination_from_headers(self):
        result = live_service().list_experiments(per=1)

        assert len(result["experiments"]) == 1
        experiment = result["experiments"][0]
        for field in SUMMARY_FIELDS:
            assert field in experiment, field
        assert "result" not in experiment
        assert isinstance(experiment["id"], str)
        assert isinstance(experiment["arms"], list)
        pagination = result["pagination"]
        assert pagination["current_page"] == 1
        assert pagination["per_page"] == 1
        assert pagination["total_count"] >= 1

    def test_an_unknown_status_filter_is_a_422(self):
        with pytest.raises(CoolhandAPIError) as excinfo:
            live_service().list_experiments(status="paused")  # type: ignore[arg-type]

        assert excinfo.value.status == 422


class TestGetExperimentLive:
    def test_returns_the_server_body_unchanged(self):
        summary = first_experiment()

        path = f"/api/v2/experiments/{summary['id']}"
        experiment = live_service().get_experiment(summary["id"])
        raw = raw_get(path)
        # A nightly evaluation between the two reads changes the body; retry once.
        if raw["evaluated_at"] != experiment["evaluated_at"]:
            experiment = live_service().get_experiment(summary["id"])
            raw = raw_get(path)

        assert experiment == raw
        assert experiment["id"] == summary["id"]
        assert experiment["key"] == summary["key"]
        assert experiment["arms"] == summary["arms"]
        assert isinstance(experiment["result"], dict)
        assert isinstance(experiment["revisions"], list)

    def test_an_unknown_id_is_a_404(self):
        with pytest.raises(CoolhandAPIError) as excinfo:
            live_service().get_experiment("nosuchexperiment")

        assert excinfo.value.status == 404


class TestAuthenticationLive:
    def test_an_invalid_key_is_a_401_on_list_and_show(self):
        service = live_service(api_key="ch_priv_definitely_not_a_real_key")

        with pytest.raises(CoolhandAPIError) as list_error:
            service.list_experiments()
        with pytest.raises(CoolhandAPIError) as show_error:
            service.get_experiment("anything")

        assert list_error.value.status == 401
        assert show_error.value.status == 401
