"""Tests for OptimizationService."""

from urllib.parse import urlparse

import pytest

from coolhand import Coolhand, CoolhandAPIError, OptimizationService
from coolhand.optimization_service import OPTIMIZATIONS_ENDPOINT

from .fake_transport import (
    BASE_URL,
    PAGINATION_HEADERS,
    FakeOpener,
    FakeResponse,
    query_of,
)
from .fake_transport import build_service as fake_build_service
from .fake_transport import http_error as fake_http_error

PERSON = {"name": "Ada Lovelace", "type": "user"}

PROPOSED = {
    "id": "opt1",
    "title": "Switch the summariser to a cheaper model",
    "status": "proposed",
    "optimization_type": "improvement",
    "category": "cost_reduction",
    "complexity": "low_complexity",
    "impact": "high_impact",
    "client_name": "Acme",
    "template_id": "tmpl1",
    "template_name": "Summarise",
    "workload_name": "Support bot",
    "created_at": "2026-12-01T10:00:00Z",
}

BARE = {
    **PROPOSED,
    "category": None,
    "complexity": None,
    "impact": None,
    "client_name": None,
    "template_id": None,
    "template_name": None,
    "workload_name": None,
}

COMPLETED = {
    **PROPOSED,
    "id": "opt2",
    "status": "completed",
    "completion_source": "merged_change_suggestion",
    "completed_at": "2026-12-03T09:30:00Z",
    "completed_by": PERSON,
    "work_item_url": "https://example.com/work/1",
    "completion_note": "Shipped",
    "pr_number": 12,
    "pr_url": "https://example.com/pr/12",
}

DISMISSED = {
    **PROPOSED,
    "id": "opt3",
    "status": "dismissed",
    "dismissed_at": "2026-12-04T08:00:00Z",
    "dismissed_by": {"name": "Coolhand", "type": "coolhand"},
    "reason_code": "not_now",
    "dismissal_explanation": "Next quarter",
    "reopen_explanation": "Priorities changed",
    "reopened_at": "2026-12-05T08:00:00Z",
}

WITH_ASSIGNMENT_AND_WARNINGS = {
    **PROPOSED,
    "optimization_thesis": "The summariser does not need a frontier model.",
    "assignment": {
        "assigned_to": PERSON,
        "assigned_at": "2026-12-02T08:00:00Z",
        "days_ago": 5,
        "stale": False,
        "work_item_url": "https://example.com/work/2",
    },
    "warnings": [
        {
            "kind": "cross_workload_link",
            "message": "Feedback linked from another workload",
            "created_at": "2026-12-02T08:00:00Z",
            "reason": "different workload",
            "feedback_ids": ["fb1"],
            "feedback_workload_ids": ["wl1"],
        },
        {
            "kind": "pr_closed_unmerged",
            "message": "The pull request was closed",
            "created_at": "2026-12-02T09:00:00Z",
            "pr_url": "https://example.com/pr/9",
        },
    ],
}

OPTIONAL_FIELDS = [
    "optimization_thesis",
    "dismissal_explanation",
    "reason_code",
    "dismissed_by",
    "dismissed_at",
    "reopen_explanation",
    "reopened_at",
    "warnings",
    "pr_number",
    "pr_url",
    "assignment",
    "work_item_url",
    "completion_note",
    "completed_by",
    "completion_source",
    "completed_at",
    "agent_instructions",
]


def build_service(body=None, headers=None, error=None, **config):
    return fake_build_service(OptimizationService, body, headers, error, **config)


def http_error(status, body):
    return fake_http_error(f"{BASE_URL}{OPTIMIZATIONS_ENDPOINT}", status, body)


class TestListOptimizationsRequest:
    def test_targets_the_list_endpoint_with_the_private_key(self):
        service = build_service([], PAGINATION_HEADERS)

        service.list_optimizations()

        request = service._opener.request
        parsed = urlparse(request.full_url)
        assert parsed.path == OPTIMIZATIONS_ENDPOINT
        assert parsed.query == ""
        assert request.get_method() == "GET"
        assert request.get_header("X-api-key") == "test-private-key"

    def test_maps_every_filter_onto_its_wire_param(self):
        service = build_service([], PAGINATION_HEADERS)

        service.list_optimizations(
            status="completed",
            optimization_type="error_fix",
            category="maintenance",
            template_id="tmpl1",
            workload_id="wl1",
            optimization_id="opt1",
            search="summar",
            days_back=30,
            sort_by="created_at_desc",
            page=2,
            per=10,
        )

        assert query_of(service._opener.request) == {
            "status": ["completed"],
            "optimization_type": ["error_fix"],
            "category": ["maintenance"],
            "template_id": ["tmpl1"],
            "workload_id": ["wl1"],
            "optimization_id": ["opt1"],
            "search": ["summar"],
            "days_back": ["30"],
            "sort_by": ["created_at_desc"],
            "page": ["2"],
            "per": ["10"],
        }

    def test_unset_filters_are_not_sent(self):
        service = build_service([], PAGINATION_HEADERS)

        service.list_optimizations(status="proposed")

        assert query_of(service._opener.request) == {"status": ["proposed"]}

    def test_sends_per_not_per_page_and_no_client_id(self):
        service = build_service([], PAGINATION_HEADERS)

        service.list_optimizations(per=10)

        query = query_of(service._opener.request)
        assert "per_page" not in query
        assert "client_id" not in query

    def test_zero_days_back_is_sent(self):
        service = build_service([], PAGINATION_HEADERS)

        service.list_optimizations(days_back=0)

        assert query_of(service._opener.request) == {"days_back": ["0"]}


class TestListOptimizationsResponse:
    def test_returns_optimizations_and_pagination_from_headers(self):
        headers = {
            "X-Page": "2",
            "X-Per-Page": "10",
            "X-Total-Count": "25",
            "X-Total-Pages": "3",
        }
        service = build_service([PROPOSED, COMPLETED], headers)

        result = service.list_optimizations(page=2, per=10)

        assert [row["id"] for row in result["optimizations"]] == ["opt1", "opt2"]
        assert result["pagination"] == {
            "current_page": 2,
            "per_page": 10,
            "total_count": 25,
            "total_pages": 3,
            "has_next_page": True,
            "has_prev_page": True,
        }

    def test_a_non_array_body_raises(self):
        service = build_service({"optimizations": []}, PAGINATION_HEADERS)

        with pytest.raises(CoolhandAPIError, match="not a JSON array") as caught:
            service.list_optimizations()

        assert caught.value.status is None

    def test_required_fields_are_returned_and_nullable_ones_stay_none(self):
        service = build_service([PROPOSED, BARE], PAGINATION_HEADERS)

        proposed, bare = service.list_optimizations()["optimizations"]

        assert proposed["category"] == "cost_reduction"
        assert proposed["complexity"] == "low_complexity"
        assert proposed["impact"] == "high_impact"
        assert proposed["created_at"] == "2026-12-01T10:00:00Z"
        for field in [
            "category",
            "complexity",
            "impact",
            "client_name",
            "template_id",
            "template_name",
            "workload_name",
        ]:
            assert field in bare
            assert bare[field] is None

    def test_absent_optional_fields_stay_absent(self):
        service = build_service([PROPOSED], PAGINATION_HEADERS)

        row = service.list_optimizations()["optimizations"][0]

        for field in OPTIONAL_FIELDS:
            assert field not in row, field

    def test_a_completed_optimization_carries_source_and_completed_at_only(self):
        service = build_service([COMPLETED], PAGINATION_HEADERS)

        row = service.list_optimizations()["optimizations"][0]

        assert row["completion_source"] == "merged_change_suggestion"
        assert row["completed_at"] == "2026-12-03T09:30:00Z"
        assert row["completed_by"] == PERSON
        assert "dismissed_at" not in row

    def test_a_dismissed_optimization_carries_dismissed_at_only(self):
        service = build_service([DISMISSED], PAGINATION_HEADERS)

        row = service.list_optimizations()["optimizations"][0]

        assert row["dismissed_at"] == "2026-12-04T08:00:00Z"
        assert row["dismissed_by"] == {"name": "Coolhand", "type": "coolhand"}
        assert row["reason_code"] == "not_now"
        assert row["reopened_at"] == "2026-12-05T08:00:00Z"
        assert "completion_source" not in row
        assert "completed_at" not in row

    def test_assignment_and_warnings_pass_through_untouched(self):
        service = build_service([WITH_ASSIGNMENT_AND_WARNINGS], PAGINATION_HEADERS)

        row = service.list_optimizations()["optimizations"][0]

        assert row["assignment"]["stale"] is False
        assert row["assignment"]["work_item_url"] == "https://example.com/work/2"
        kinds = [warning["kind"] for warning in row["warnings"]]
        assert kinds == ["cross_workload_link", "pr_closed_unmerged"]
        assert "pr_url" not in row["warnings"][0]
        assert row["warnings"][1]["pr_url"] == "https://example.com/pr/9"

    def test_a_list_row_has_no_agent_instructions(self):
        service = build_service([PROPOSED], PAGINATION_HEADERS)

        row = service.list_optimizations()["optimizations"][0]

        assert "agent_instructions" not in row


class TestGetOptimization:
    def test_targets_the_show_endpoint_without_a_query(self):
        service = build_service(PROPOSED)

        service.get_optimization("opt1")

        request = service._opener.request
        parsed = urlparse(request.full_url)
        assert parsed.path == f"{OPTIMIZATIONS_ENDPOINT}/opt1"
        assert parsed.query == ""
        assert request.get_header("X-api-key") == "test-private-key"

    def test_returns_agent_instructions_while_proposed(self):
        service = build_service({**PROPOSED, "agent_instructions": "# Do this"})

        optimization = service.get_optimization("opt1")

        assert optimization["agent_instructions"] == "# Do this"

    def test_returns_the_completed_fields(self):
        service = build_service(COMPLETED)

        optimization = service.get_optimization("opt2")

        assert optimization["completion_source"] == "merged_change_suggestion"
        assert optimization["completed_at"] == "2026-12-03T09:30:00Z"
        assert "agent_instructions" not in optimization

    def test_percent_encodes_the_id_as_a_single_path_segment(self):
        service = build_service(PROPOSED)

        service.get_optimization("a/b c")

        assert urlparse(service._opener.request.full_url).path == (
            f"{OPTIMIZATIONS_ENDPOINT}/a%2Fb%20c"
        )

    @pytest.mark.parametrize("bad_id", ["", "   ", ".", "..", " . ", None, 12])
    def test_rejects_a_bad_id_before_any_request(self, bad_id):
        service = build_service(PROPOSED)

        with pytest.raises(ValueError, match="optimization_id"):
            service.get_optimization(bad_id)

        assert service._opener.request is None

    def test_a_non_object_body_raises(self):
        service = build_service([])

        with pytest.raises(CoolhandAPIError, match="not a JSON object") as caught:
            service.get_optimization("opt1")

        assert caught.value.status is None


class TestErrors:
    @pytest.mark.parametrize(
        ("status", "body"),
        [
            (401, '{"error":"Unauthorized"}'),
            (404, '{"errors":{"template_id":["not found"]}}'),
            (422, '{"errors":{"sort_by":["is invalid"]}}'),
            (504, '{"errors":{"system":["timed out"]}}'),
        ],
    )
    def test_list_raises_with_the_status_and_body(self, status, body):
        service = build_service(error=http_error(status, body))

        with pytest.raises(CoolhandAPIError) as caught:
            service.list_optimizations(sort_by="nonsense")

        assert caught.value.status == status
        assert body in str(caught.value)

    @pytest.mark.parametrize("status", [401, 404])
    def test_show_raises_with_the_status(self, status):
        service = build_service(error=http_error(status, '{"error":"nope"}'))

        with pytest.raises(CoolhandAPIError) as caught:
            service.get_optimization("missing")

        assert caught.value.status == status

    def test_the_api_key_never_appears_in_an_error_message(self):
        service = build_service(
            error=http_error(401, '{"error":"bad key test-private-key"}')
        )

        with pytest.raises(CoolhandAPIError) as caught:
            service.list_optimizations()

        assert "test-private-key" not in str(caught.value)


class TestCoolhandDelegation:
    def test_exposes_the_optimization_service(self, mock_config, reset_global_instance):
        instance = Coolhand(config=mock_config)

        assert isinstance(instance.optimization_service, OptimizationService)

    def test_list_optimizations_delegates_every_filter(
        self, mock_config, reset_global_instance
    ):
        instance = Coolhand(config=mock_config)
        instance._optimization_service._opener = FakeOpener(
            response=FakeResponse([PROPOSED], PAGINATION_HEADERS)
        )

        result = instance.list_optimizations(
            status="proposed",
            optimization_type="improvement",
            category="cost_reduction",
            template_id="tmpl1",
            workload_id="wl1",
            optimization_id="opt1",
            search="x",
            days_back=7,
            sort_by="impact_desc",
            page=1,
            per=5,
        )

        assert query_of(instance._optimization_service._opener.request) == {
            "status": ["proposed"],
            "optimization_type": ["improvement"],
            "category": ["cost_reduction"],
            "template_id": ["tmpl1"],
            "workload_id": ["wl1"],
            "optimization_id": ["opt1"],
            "search": ["x"],
            "days_back": ["7"],
            "sort_by": ["impact_desc"],
            "page": ["1"],
            "per": ["5"],
        }
        assert result["optimizations"] == [PROPOSED]

    def test_get_optimization_delegates(self, mock_config, reset_global_instance):
        instance = Coolhand(config=mock_config)
        instance._optimization_service._opener = FakeOpener(
            response=FakeResponse(PROPOSED)
        )

        optimization = instance.get_optimization("opt1")

        assert optimization["id"] == "opt1"
        request = instance._optimization_service._opener.request
        assert urlparse(request.full_url).path == f"{OPTIMIZATIONS_ENDPOINT}/opt1"

    def test_get_optimization_validates_before_any_request(
        self, mock_config, reset_global_instance
    ):
        instance = Coolhand(config=mock_config)
        instance._optimization_service._opener = FakeOpener(
            response=FakeResponse(PROPOSED)
        )

        with pytest.raises(ValueError, match="optimization_id"):
            instance.get_optimization("..")

        assert instance._optimization_service._opener.request is None
