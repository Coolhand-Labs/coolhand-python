"""End-to-end proof of the optimization reads against a REAL Coolhand server.

Nothing here is mocked, and every request is read-only. Needs `COOLHAND_LIVE_BASE_URL`.
Unlike the other live modules this one does not import `live_env.py` (which demands a
key at import time), because the authentication tests must run without one:

    COOLHAND_LIVE_BASE_URL=http://127.0.0.1:3111 \\
    COOLHAND_LIVE_API_KEY=<your private key> \\
    uv run pytest tests/live/test_optimizations_live.py

Without `COOLHAND_LIVE_API_KEY` the authenticated tests are skipped and only the
`401` checks run.
"""

import os

import pytest

from coolhand import CoolhandAPIError, OptimizationService

LIVE_BASE_URL = os.environ.get("COOLHAND_LIVE_BASE_URL", "")
LIVE_API_KEY = os.environ.get("COOLHAND_LIVE_API_KEY", "")
if not LIVE_BASE_URL:
    raise RuntimeError(
        "Live tests need COOLHAND_LIVE_BASE_URL in the environment. "
        "Set it and re-run `make test-live`."
    )
# Same ceiling as live_env.py.
LIVE_TIMEOUT_SECONDS = 120

STATUSES = {"draft", "proposed", "dismissed", "completed", "queued"}
TYPES = {
    "improvement",
    "suggestion",
    "setup",
    "error_fix",
    "operational",
    "wildcard_report",
}
COMPLETION_SOURCES = {
    "detected",
    "fixed_by_client",
    "merged_change_suggestion",
    "manual",
}
NULLABLE_FIELDS = [
    "category",
    "complexity",
    "impact",
    "client_name",
    "template_id",
    "template_name",
    "workload_name",
]
OPTIONAL_FIELDS = [
    "optimization_thesis",
    "dismissal_explanation",
    "reason_code",
    "dismissed_by",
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
    "dismissed_at",
    "agent_instructions",
]

needs_key = pytest.mark.skipif(
    not LIVE_API_KEY, reason="COOLHAND_LIVE_API_KEY is not set"
)


def live_service(api_key: str) -> OptimizationService:
    return OptimizationService(
        api_key=api_key,
        base_url=LIVE_BASE_URL,
        silent=True,
        timeout=LIVE_TIMEOUT_SECONDS,
    )


@pytest.fixture(autouse=True)
def no_ambient_key(monkeypatch):
    # The environment fallback would otherwise make a "no key" client send one.
    monkeypatch.delenv("COOLHAND_API_KEY", raising=False)


def assert_optimization_shape(row: dict) -> None:
    assert isinstance(row["id"], str)
    assert isinstance(row["title"], str)
    assert row["status"] in STATUSES
    assert row["optimization_type"] in TYPES
    for field in NULLABLE_FIELDS:
        assert field in row, field
        assert row[field] is None or isinstance(row[field], str)
    assert isinstance(row["created_at"], str)

    for field in OPTIONAL_FIELDS:
        assert row.get(field, "absent") is not None, field

    if row["status"] == "completed":
        assert "dismissed_at" not in row
        if "completion_source" in row:
            assert row["completion_source"] in COMPLETION_SOURCES
    else:
        assert "completion_source" not in row
        assert "completed_at" not in row
    if row["status"] != "dismissed":
        assert "dismissed_at" not in row
    if row["status"] != "proposed":
        assert "agent_instructions" not in row


@needs_key
class TestListOptimizationsLive:
    def test_lists_rows_with_pagination_from_headers(self):
        result = live_service(LIVE_API_KEY).list_optimizations(per=5)

        pagination = result["pagination"]
        assert pagination["per_page"] == 5
        assert pagination["total_count"] >= len(result["optimizations"])
        assert len(result["optimizations"]) <= 5
        for row in result["optimizations"]:
            assert_optimization_shape(row)
            assert "agent_instructions" not in row

    def test_status_filter_narrows_the_rows(self):
        rows = live_service(LIVE_API_KEY).list_optimizations(
            status="completed", per=10
        )["optimizations"]

        assert all(row["status"] == "completed" for row in rows)

    def test_an_invalid_sort_by_is_a_422(self):
        with pytest.raises(CoolhandAPIError) as excinfo:
            live_service(LIVE_API_KEY).list_optimizations(sort_by="nonsense")  # type: ignore[arg-type]

        assert excinfo.value.status == 422

    def test_an_unknown_template_id_is_a_404(self):
        with pytest.raises(CoolhandAPIError) as excinfo:
            live_service(LIVE_API_KEY).list_optimizations(
                template_id="definitely-not-a-template"
            )

        assert excinfo.value.status == 404


@needs_key
class TestGetOptimizationLive:
    def test_get_matches_the_list_row_and_adds_instructions_only_while_proposed(self):
        service = live_service(LIVE_API_KEY)
        rows = service.list_optimizations(per=5)["optimizations"]
        if not rows:
            pytest.skip("this client has no optimizations")

        for row in rows:
            detail = service.get_optimization(row["id"])
            assert_optimization_shape(detail)
            assert detail["id"] == row["id"]
            assert detail["status"] == row["status"]

    def test_an_unknown_id_is_a_404(self):
        with pytest.raises(CoolhandAPIError) as excinfo:
            live_service(LIVE_API_KEY).get_optimization("definitely-not-an-id")

        assert excinfo.value.status == 404

    def test_a_blank_id_raises_before_any_request(self):
        with pytest.raises(ValueError):
            live_service(LIVE_API_KEY).get_optimization(" ")


class TestAuthenticationLive:
    def test_no_key_is_a_401_on_list_and_show(self):
        service = live_service("")

        with pytest.raises(CoolhandAPIError) as list_error:
            service.list_optimizations()
        with pytest.raises(CoolhandAPIError) as show_error:
            service.get_optimization("anything")

        assert list_error.value.status == 401
        assert show_error.value.status == 401

    def test_an_invalid_key_is_a_401_on_list_and_show(self):
        service = live_service("ch_priv_definitely_not_a_real_key")

        with pytest.raises(CoolhandAPIError) as list_error:
            service.list_optimizations()
        with pytest.raises(CoolhandAPIError) as show_error:
            service.get_optimization("anything")

        assert list_error.value.status == 401
        assert show_error.value.status == 401
