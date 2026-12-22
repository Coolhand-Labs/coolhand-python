"""End-to-end proof of `get_apprentice_comparison` against a REAL Coolhand server.

Nothing here is mocked. Run it with `make test-live` (the environment it needs is
described in `test_templates_live.py`). The server must hold the seeded apprentice call:
one apprentice call, judged `apprentice_right`. Every request is read-only.
"""

import pytest

from coolhand import ApprenticeComparisonService, CoolhandAPIError

from .live_env import LIVE_API_KEY
from .live_env import live_service as _live_service

EXAMPLE_FIELDS = [
    "agree",
    "apprentice_answer",
    "apprentice_confidence",
    "call_id",
    "category",
    "champion_answer",
    "created_at",
    "evidence",
    "human_answer",
    "human_feedback_id",
    "log_id",
]


def live_service(api_key: str = LIVE_API_KEY) -> ApprenticeComparisonService:
    return _live_service(ApprenticeComparisonService, api_key)


class TestGetApprenticeComparisonLive:
    def test_returns_the_summary_the_examples_and_header_pagination(self):
        result = live_service().get_apprentice_comparison()

        assert sorted(result) == ["examples", "pagination", "summary"]
        summary = result["summary"]
        assert summary["calls"] == 1
        assert summary["comparison"]["apprentice_right"] == 1
        assert summary["comparison"]["verdict"] in {
            "insufficient_data",
            "no_difference",
            "apprentice_better",
            "champion_better",
        }
        assert sorted(summary["window"]) == ["from", "to"]
        assert isinstance(summary["truncated"], bool)
        assert isinstance(summary["counts"], dict)
        assert isinstance(summary["by_champion_answer"], dict)
        assert isinstance(summary["by_apprentice_confidence"], dict)

        assert len(result["examples"]) == 1
        example = result["examples"][0]
        assert sorted(example) == EXAMPLE_FIELDS
        assert example["category"] == "apprentice_right"
        assert isinstance(example["log_id"], str)
        assert isinstance(example["agree"], bool)

        pagination = result["pagination"]
        assert pagination["current_page"] == 1
        assert pagination["per_page"] == 25
        assert pagination["total_count"] == 1
        assert pagination["has_next_page"] is False

    def test_the_category_filter_narrows_examples_but_not_the_summary(self):
        service = live_service()

        matching = service.get_apprentice_comparison(category="apprentice_right")
        other = service.get_apprentice_comparison(category="champion_right")

        assert len(matching["examples"]) == 1
        assert other["examples"] == []
        assert other["summary"]["calls"] == matching["summary"]["calls"] == 1
        assert other["pagination"]["total_count"] == 0

    def test_per_is_the_page_size_on_the_wire(self):
        result = live_service().get_apprentice_comparison(per=1, page=1)

        assert result["pagination"]["per_page"] == 1

    def test_an_unknown_category_is_a_422(self):
        with pytest.raises(CoolhandAPIError) as excinfo:
            live_service().get_apprentice_comparison(category="bogus")  # type: ignore[arg-type]

        assert excinfo.value.status == 422


class TestAuthenticationLive:
    def test_no_api_key_is_a_401(self):
        with pytest.raises(CoolhandAPIError) as excinfo:
            live_service(api_key="").get_apprentice_comparison()

        assert excinfo.value.status == 401

    def test_an_invalid_api_key_is_a_401(self):
        with pytest.raises(CoolhandAPIError) as excinfo:
            live_service(
                api_key="ch_priv_definitely_not_a_real_key"
            ).get_apprentice_comparison()

        assert excinfo.value.status == 401
