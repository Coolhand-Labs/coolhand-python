"""Tests for ApprenticeComparisonService."""

from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import pytest

from coolhand import ApprenticeComparisonService, Coolhand, CoolhandAPIError
from coolhand.apprentice_comparison_service import APPRENTICE_COMPARISONS_ENDPOINT

from .fake_transport import (
    BASE_URL,
    PAGINATION_HEADERS,
    FakeOpener,
    FakeResponse,
    query_of,
)
from .fake_transport import build_service as fake_build_service
from .fake_transport import http_error as fake_http_error

EXAMPLE = {
    "log_id": "abc123def456",
    "call_id": "call-1",
    "created_at": "2026-12-09T20:00:00Z",
    "category": "apprentice_right",
    "agree": False,
    "apprentice_answer": "42",
    "champion_answer": "17",
    "apprentice_confidence": 0.9,
    "human_answer": "42",
    "evidence": "structured",
    "human_feedback_id": "fb123",
}

BODY = {
    "summary": {
        "answer_key": "category_id",
        "window": {"from": "2026-11-09T20:00:00Z", "to": "2026-12-09T20:00:00Z"},
        "calls": 1,
        "calls_without_answer_key": 0,
        "agreement_rate": 0.0,
        "disagreements": 1,
        "label_coverage": 1.0,
        "truncated": False,
        "counts": {"apprentice_right": 1},
        "comparison": {
            "apprentice_right": 1,
            "champion_right": 0,
            "legacy_apprentice_right": 0,
            "decisive": 1,
            "min_decisive": 10,
            "p_value": 1.0,
            "verdict": "insufficient_data",
        },
        "by_champion_answer": {"17": {"calls": 1}},
        "by_apprentice_confidence": {},
    },
    "examples": [EXAMPLE],
}

EMPTY_BODY = {
    "summary": {
        **BODY["summary"],
        "answer_key": None,
        "calls": 0,
        "agreement_rate": None,
        "disagreements": 0,
        "label_coverage": None,
        "counts": {},
    },
    "examples": [],
}


def build_service(body=None, headers=None, error=None, **config):
    return fake_build_service(
        ApprenticeComparisonService, body, headers, error, **config
    )


def http_error(status, body):
    return fake_http_error(f"{BASE_URL}{APPRENTICE_COMPARISONS_ENDPOINT}", status, body)


class TestRequest:
    def test_gets_the_endpoint_with_the_private_key_and_no_query_by_default(self):
        service = build_service(BODY, PAGINATION_HEADERS)

        service.get_apprentice_comparison()

        request = service._opener.request
        parsed = urlparse(request.full_url)
        assert parsed.path == APPRENTICE_COMPARISONS_ENDPOINT
        assert parsed.query == ""
        assert request.get_method() == "GET"
        assert request.get_header("X-api-key") == "test-private-key"
        assert request.get_header("Accept") == "application/json"

    def test_sends_only_the_options_that_were_set_with_per_on_the_wire(self):
        service = build_service(BODY, PAGINATION_HEADERS)

        service.get_apprentice_comparison(
            workload_id="xwjm0lgsdmy4",
            category="apprentice_right",
            answer_key="category_id",
            page=2,
            per=50,
        )

        assert query_of(service._opener.request) == {
            "workload_id": ["xwjm0lgsdmy4"],
            "category": ["apprentice_right"],
            "answer_key": ["category_id"],
            "page": ["2"],
            "per": ["50"],
        }

    def test_omitted_options_are_absent_from_the_query(self):
        service = build_service(BODY, PAGINATION_HEADERS)

        service.get_apprentice_comparison(category="both_right")

        assert query_of(service._opener.request) == {"category": ["both_right"]}

    def test_a_datetime_is_sent_as_iso8601_utc(self):
        service = build_service(BODY, PAGINATION_HEADERS)
        eastern = timezone(timedelta(hours=-5))

        service.get_apprentice_comparison(
            since=datetime(2026, 12, 1, 7, 0, tzinfo=eastern),
            until=datetime(2026, 12, 9, 12, 0),
        )

        assert query_of(service._opener.request) == {
            "since": ["2026-12-01T12:00:00Z"],
            "until": ["2026-12-09T12:00:00Z"],
        }

    def test_a_string_with_an_offset_is_percent_encoded_not_turned_into_a_space(self):
        service = build_service(BODY, PAGINATION_HEADERS)

        service.get_apprentice_comparison(since="2026-12-01T07:00:00+05:00")

        url = service._opener.request.full_url
        assert "since=2026-12-01T07%3A00%3A00%2B05%3A00" in url
        assert query_of(service._opener.request) == {
            "since": ["2026-12-01T07:00:00+05:00"]
        }

    def test_a_bound_that_is_neither_a_datetime_nor_a_string_raises_before_a_request(
        self,
    ):
        service = build_service(BODY, PAGINATION_HEADERS)

        with pytest.raises(ValueError, match="since must be a datetime"):
            service.get_apprentice_comparison(since=123)  # type: ignore[arg-type]

        assert service._opener.request is None

    def test_has_no_per_page_keyword(self):
        service = build_service(BODY, PAGINATION_HEADERS)

        with pytest.raises(TypeError):
            service.get_apprentice_comparison(per_page=10)  # type: ignore[call-arg]


class TestResponse:
    def test_returns_summary_and_examples_untouched_with_header_pagination(self):
        headers = {
            "X-Page": "2",
            "X-Per-Page": "10",
            "X-Total-Count": "35",
            "X-Total-Pages": "4",
        }
        service = build_service(BODY, headers)

        result = service.get_apprentice_comparison(page=2, per=10)

        assert result["summary"] == BODY["summary"]
        assert result["examples"] == BODY["examples"]
        assert result["pagination"] == {
            "current_page": 2,
            "per_page": 10,
            "total_count": 35,
            "total_pages": 4,
            "has_next_page": True,
            "has_prev_page": True,
        }

    def test_the_server_verdict_is_passed_through_not_recomputed(self):
        body = {
            "summary": {
                **BODY["summary"],
                "comparison": {
                    **BODY["summary"]["comparison"],
                    "decisive": 99,
                    "verdict": "champion_better",
                },
            },
            "examples": [],
        }
        service = build_service(body, PAGINATION_HEADERS)

        result = service.get_apprentice_comparison()

        assert result["summary"]["comparison"]["verdict"] == "champion_better"
        assert result["summary"]["comparison"]["decisive"] == 99

    def test_a_window_with_no_calls_is_a_normal_result(self):
        headers = {
            "X-Page": "1",
            "X-Per-Page": "25",
            "X-Total-Count": "0",
            "X-Total-Pages": "1",
        }
        service = build_service(EMPTY_BODY, headers, silent=False)

        result = service.get_apprentice_comparison()

        assert result["summary"]["calls"] == 0
        assert result["summary"]["answer_key"] is None
        assert result["summary"]["agreement_rate"] is None
        assert result["examples"] == []
        assert result["pagination"]["total_count"] == 0
        assert result["pagination"]["has_next_page"] is False

    def test_missing_pagination_headers_fall_back_to_the_request(self):
        service = build_service(BODY)

        result = service.get_apprentice_comparison(page=3, per=500)

        assert result["pagination"]["current_page"] == 3
        assert result["pagination"]["per_page"] == 100
        assert result["pagination"]["total_count"] == 0

    def test_a_non_object_body_raises_without_a_status(self):
        service = build_service([])

        with pytest.raises(CoolhandAPIError, match="not a JSON object") as caught:
            service.get_apprentice_comparison()

        assert caught.value.status is None

    def test_a_non_json_body_raises_without_a_status(self):
        service = build_service("<html>502 Bad Gateway</html>")

        with pytest.raises(CoolhandAPIError, match="not valid JSON") as caught:
            service.get_apprentice_comparison()

        assert caught.value.status is None


class TestErrors:
    def test_a_504_raises_with_the_status_and_body(self):
        body = '{"errors":{"system":["The comparison timed out. Please retry."]}}'
        service = build_service(error=http_error(504, body))

        with pytest.raises(CoolhandAPIError, match="timed out") as caught:
            service.get_apprentice_comparison()

        assert caught.value.status == 504

    def test_a_422_raises_with_the_status_and_field_errors(self):
        body = '{"errors":{"category":["is not included in the list"]}}'
        service = build_service(error=http_error(422, body))

        with pytest.raises(CoolhandAPIError) as caught:
            service.get_apprentice_comparison(category="bogus")  # type: ignore[arg-type]

        assert caught.value.status == 422
        assert body in str(caught.value)

    @pytest.mark.parametrize(
        "body", ['{"error":"API key is required"}', '{"error":"Invalid API key"}']
    )
    def test_a_401_raises_with_the_status_and_body(self, body):
        service = build_service(error=http_error(401, body))

        with pytest.raises(CoolhandAPIError) as caught:
            service.get_apprentice_comparison()

        assert caught.value.status == 401
        assert body in str(caught.value)

    def test_error_body_with_the_key_is_masked(self):
        service = build_service(
            error=http_error(401, '{"error":"Invalid key test-private-key"}')
        )

        with pytest.raises(CoolhandAPIError) as caught:
            service.get_apprentice_comparison()

        assert "test-private-key" not in str(caught.value)
        assert "[REDACTED]" in str(caught.value)

    def test_a_malformed_key_never_reaches_the_error_text(self):
        key = "bad\nsecret-key-123"
        service = build_service(BODY, api_key=key)
        service._opener = FakeOpener(error=ValueError(f"Invalid header value {key!r}"))

        with pytest.raises(CoolhandAPIError) as caught:
            service.get_apprentice_comparison()

        assert "secret-key-123" not in str(caught.value)
        assert caught.value.status is None


class TestCoolhandDelegation:
    def test_exposes_the_service(self, mock_config, reset_global_instance):
        instance = Coolhand(config=mock_config)

        assert isinstance(
            instance.apprentice_comparison_service, ApprenticeComparisonService
        )

    def test_get_apprentice_comparison_delegates_to_the_service(
        self, mock_config, reset_global_instance
    ):
        instance = Coolhand(config=mock_config)
        service = instance._apprentice_comparison_service
        service._opener = FakeOpener(response=FakeResponse(BODY, PAGINATION_HEADERS))

        result = instance.get_apprentice_comparison(
            workload_id="xwjm0lgsdmy4", per=5, category="both_wrong"
        )

        assert urlparse(service._opener.request.full_url).path == (
            APPRENTICE_COMPARISONS_ENDPOINT
        )
        assert query_of(service._opener.request) == {
            "workload_id": ["xwjm0lgsdmy4"],
            "per": ["5"],
            "category": ["both_wrong"],
        }
        assert result["summary"] == BODY["summary"]
