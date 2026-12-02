"""Tests for ExperimentService: the private-key endpoints and `experiment_status`."""

import json
import threading
from datetime import datetime, timezone
from urllib.error import URLError

import pytest

from coolhand import Coolhand, CoolhandAPIError, ExperimentService
from coolhand import experiment_service as module

from .fake_transport import (
    BASE_URL,
    PAGINATION_HEADERS,
    FakeOpener,
    FakeResponse,
    http_error,
    query_of,
)
from .fake_transport import build_service as fake_build_service

ARM = {
    "key": "control",
    "name": "control",
    "role": "champion",
    "arm_type": "template",
    "template_id": "tmpl1",
    "declared": None,
}

EXPERIMENT = {
    "id": "exp1",
    "key": "TicketTriage#call/haiku_is_enough",
    "name": "Haiku is enough",
    "hypothesis": None,
    "kind": "custom",
    "origin": "api",
    "status": "running",
    "primary_metric": "correctness_pass_rate",
    "workload_id": None,
    "started_at": "2026-12-01T00:00:00Z",
    "evaluate_at": "2026-12-21T00:00:00Z",
    "ended_at": None,
    "evaluated_at": None,
    "verdict": None,
    "recommended_arm_key": None,
    "arms": [ARM],
}

REVISION = {
    "fingerprint": "3f9a1c2b4d5e",
    "status": "running",
    "traffic_percent": 20.0,
    "registered_at": "2026-12-01T00:00:00Z",
    "ended_at": None,
}

DETAIL = {**EXPERIMENT, "result": {"window": {}}, "revisions": [REVISION]}

STATUS = {
    "key": EXPERIMENT["key"],
    "status": "running",
    "started_at": EXPERIMENT["started_at"],
    "evaluate_at": EXPERIMENT["evaluate_at"],
    "ended_at": None,
    "revisions": [REVISION],
}


def build_service(body=None, headers=None, error=None, status=200, **config):
    service = fake_build_service(ExperimentService, body, headers, error, **config)
    if service._opener.response is not None:
        service._opener.response.status = status
    return service


class CountingOpener:
    """Answers every request from `answer(request)`, counting the calls."""

    def __init__(self, answer):
        self.answer = answer
        self.calls = 0
        self.timeouts = []
        self.lock = threading.Lock()

    def open(self, request, timeout=None):
        with self.lock:
            self.calls += 1
            self.timeouts.append(timeout)
        result = self.answer(request)
        if isinstance(result, Exception):
            raise result
        return result


class TestListExperiments:
    def test_sends_filters_and_reads_pagination_from_headers(self):
        service = build_service(
            [EXPERIMENT], {**PAGINATION_HEADERS, "X-Total-Count": "30"}
        )

        result = service.list_experiments(
            status="running",
            origin="squishling",
            kind="model",
            workload_id="wl1",
            page=1,
            per=25,
        )

        request = service._opener.request
        assert request.full_url.startswith(f"{BASE_URL}/api/v2/experiments?")
        assert request.get_method() == "GET"
        assert request.get_header("X-api-key") == "test-private-key"
        assert query_of(request) == {
            "status": ["running"],
            "origin": ["squishling"],
            "kind": ["model"],
            "workload_id": ["wl1"],
            "page": ["1"],
            "per": ["25"],
        }
        assert result["experiments"] == [EXPERIMENT]
        assert result["pagination"]["total_count"] == 30

    def test_omits_unset_filters(self):
        service = build_service([], PAGINATION_HEADERS)
        service.list_experiments()
        assert service._opener.request.full_url == f"{BASE_URL}/api/v2/experiments"

    def test_unknown_filter_is_a_422(self):
        url = f"{BASE_URL}/api/v2/experiments"
        service = build_service(
            error=http_error(url, 422, '{"errors":{"status":["is not included"]}}')
        )
        with pytest.raises(CoolhandAPIError) as excinfo:
            service.list_experiments(status="paused")  # type: ignore[arg-type]
        assert excinfo.value.status == 422

    def test_non_array_body_raises(self):
        with pytest.raises(CoolhandAPIError):
            build_service({"experiments": []}).list_experiments()


class TestGetExperiment:
    def test_gets_by_hashid(self):
        service = build_service(DETAIL)
        assert service.get_experiment("exp1") == DETAIL
        assert service._opener.request.full_url == f"{BASE_URL}/api/v2/experiments/exp1"

    @pytest.mark.parametrize("bad", ["", "  ", ".", "..", None])
    def test_rejects_unusable_ids_before_sending(self, bad):
        service = build_service(DETAIL)
        with pytest.raises(ValueError):
            service.get_experiment(bad)
        assert service._opener.request is None

    def test_another_clients_id_is_a_404(self):
        url = f"{BASE_URL}/api/v2/experiments/nope"
        service = build_service(error=http_error(url, 404, '{"errors":{}}'))
        with pytest.raises(CoolhandAPIError) as excinfo:
            service.get_experiment("nope")
        assert excinfo.value.status == 404


class TestGetExperimentByKey:
    def test_encodes_each_segment_and_keeps_slashes(self):
        service = build_service(DETAIL)
        service.get_experiment_by_key("TicketTriage#call/x?")
        assert service._opener.request.full_url == (
            f"{BASE_URL}/api/v2/experiments/by_key/TicketTriage%23call/x%3F"
        )

    @pytest.mark.parametrize("bad", ["a/", "a//b", "a/../b", "./a", "", "/a"])
    def test_refuses_unaddressable_keys_before_sending(self, bad):
        service = build_service(DETAIL)
        with pytest.raises(ValueError):
            service.get_experiment_by_key(bad)
        assert service._opener.request is None


class TestRegisterExperiment:
    ARMS = [
        {"key": "control", "role": "champion", "template_id": "tmpl1"},
        {"key": "short", "role": "challenger"},
    ]

    def test_posts_given_fields_and_serializes_datetimes(self):
        service = build_service(DETAIL, status=201)

        result = service.register_experiment(
            key="checkout-copy",
            name="Shorter checkout copy",
            evaluate_at=datetime(2026, 12, 21, tzinfo=timezone.utc),
            arms=self.ARMS,
            primary_metric="feedback",
            started_at="2026-12-01T00:00:00Z",
        )

        request = service._opener.request
        assert request.get_method() == "POST"
        assert request.full_url == f"{BASE_URL}/api/v2/experiments"
        assert request.get_header("Content-type") == "application/json"
        assert json.loads(request.data) == {
            "experiment": {
                "key": "checkout-copy",
                "name": "Shorter checkout copy",
                "evaluate_at": "2026-12-21T00:00:00Z",
                "arms": self.ARMS,
                "primary_metric": "feedback",
                "started_at": "2026-12-01T00:00:00Z",
            }
        }
        assert result == DETAIL

    def test_invalid_body_is_a_422_with_its_errors(self):
        url = f"{BASE_URL}/api/v2/experiments"
        service = build_service(
            error=http_error(url, 422, '{"errors":{"arms":["need one champion"]}}')
        )
        with pytest.raises(CoolhandAPIError) as excinfo:
            service.register_experiment(
                key="k", name="n", evaluate_at="2026-12-21", arms=[]
            )
        assert excinfo.value.status == 422
        assert "need one champion" in str(excinfo.value)

    def test_rejects_a_non_timestamp_before_sending(self):
        service = build_service(DETAIL)
        with pytest.raises(ValueError):
            service.register_experiment(
                key="k",
                name="n",
                evaluate_at=12,  # type: ignore[arg-type]
                arms=self.ARMS,
            )
        assert service._opener.request is None


class TestUpdateExperiment:
    def test_patches_only_the_given_fields(self):
        service = build_service({**DETAIL, "status": "concluded"})

        result = service.update_experiment("exp1", status="concluded")

        request = service._opener.request
        assert request.get_method() == "PATCH"
        assert request.full_url == f"{BASE_URL}/api/v2/experiments/exp1"
        assert json.loads(request.data) == {"experiment": {"status": "concluded"}}
        assert result["status"] == "concluded"

    def test_serializes_evaluate_at(self):
        service = build_service(DETAIL)
        service.update_experiment(
            "exp1", name="n", evaluate_at=datetime(2026, 12, 25, 12, 30)
        )
        assert json.loads(service._opener.request.data) == {
            "experiment": {"name": "n", "evaluate_at": "2026-12-25T12:30:00Z"}
        }

    def test_reopening_is_a_422(self):
        url = f"{BASE_URL}/api/v2/experiments/exp1"
        service = build_service(error=http_error(url, 422, '{"errors":{}}'))
        with pytest.raises(CoolhandAPIError) as excinfo:
            service.update_experiment("exp1", status="cancelled")
        assert excinfo.value.status == 422

    def test_rejects_a_blank_id_before_sending(self):
        service = build_service(DETAIL)
        with pytest.raises(ValueError):
            service.update_experiment(" ", name="n")
        assert service._opener.request is None


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    return now


class TestExperimentStatus:
    def test_returns_the_ingest_key_status_body(self):
        service = build_service(STATUS)
        assert service.experiment_status(STATUS["key"]) == STATUS
        assert service._opener.request.full_url == (
            f"{BASE_URL}/api/v2/experiments/by_key/TicketTriage%23call/haiku_is_enough"
        )

    def test_projects_the_private_key_detail_body(self):
        assert build_service(DETAIL).experiment_status(STATUS["key"]) == STATUS

    def test_missing_revisions_read_as_none(self):
        body = {**STATUS, "revisions": None}
        assert build_service(body).experiment_status("k")["revisions"] == []

    @pytest.mark.parametrize(
        "body",
        [
            {**STATUS, "status": "paused"},
            {**STATUS, "started_at": None},
            {**STATUS, "key": 1},
            {**STATUS, "revisions": [{"fingerprint": "a", "status": "nope"}]},
        ],
    )
    def test_unexpected_shape_is_none(self, body, caplog):
        assert build_service(body).experiment_status("k") is None
        assert "unexpected response shape" in caplog.text

    @pytest.mark.parametrize(
        "error",
        [
            http_error(f"{BASE_URL}/x", 404, '{"errors":{}}'),
            http_error(f"{BASE_URL}/x", 401, '{"error":"Invalid API key"}'),
            http_error(f"{BASE_URL}/x", 500, "boom"),
            URLError("refused"),
            TimeoutError("timed out"),
        ],
    )
    def test_any_failure_is_none_never_raised(self, error):
        assert build_service(error=error).experiment_status("k") is None

    def test_a_404_is_not_warned_about(self, caplog):
        error = http_error(f"{BASE_URL}/x", 404, '{"errors":{}}')
        build_service(error=error).experiment_status("k")
        assert caplog.text == ""

    @pytest.mark.parametrize("bad", ["a//b", "a/../b", "", None])
    def test_unaddressable_key_is_none_without_a_request(self, bad):
        service = build_service(STATUS)
        assert service.experiment_status(bad) is None
        assert service._opener.request is None

    def test_times_out_after_five_seconds_or_the_lower_request_timeout(self):
        service = build_service(STATUS)
        service.experiment_status("k")
        assert service._opener.timeout == 5.0

        service = build_service(STATUS, request_timeout=2)
        service.experiment_status("k")
        assert service._opener.timeout == 2.0

    def test_success_is_cached_for_sixty_seconds(self, clock):
        service = build_service()
        service._opener = CountingOpener(lambda _r: FakeResponse(STATUS))

        service.experiment_status("k")
        clock[0] += 59
        service.experiment_status("k")
        assert service._opener.calls == 1
        clock[0] += 1
        service.experiment_status("k")
        assert service._opener.calls == 2

    def test_failure_is_cached_for_five_seconds(self, clock):
        service = build_service()
        error = http_error(f"{BASE_URL}/x", 404, "{}")
        service._opener = CountingOpener(lambda _r: error)

        service.experiment_status("k")
        clock[0] += 4.9
        service.experiment_status("k")
        assert service._opener.calls == 1
        clock[0] += 0.1
        service.experiment_status("k")
        assert service._opener.calls == 2

    def test_cache_is_per_key(self):
        service = build_service()
        service._opener = CountingOpener(lambda _r: FakeResponse(STATUS))
        service.experiment_status("a")
        service.experiment_status("b")
        assert service._opener.calls == 2

    def test_cached_value_is_a_copy(self):
        service = build_service()
        service._opener = CountingOpener(lambda _r: FakeResponse(STATUS))
        service.experiment_status("k")["revisions"].clear()
        assert service.experiment_status("k") == STATUS

    def test_concurrent_calls_for_one_key_share_a_request(self):
        release = threading.Event()

        def answer(_request):
            release.wait(5)
            return FakeResponse(STATUS)

        service = build_service()
        service._opener = CountingOpener(answer)
        results = []
        threads = [
            threading.Thread(
                target=lambda: results.append(service.experiment_status("k"))
            )
            for _ in range(5)
        ]
        for thread in threads:
            thread.start()
        release.set()
        for thread in threads:
            thread.join(5)

        assert service._opener.calls == 1
        assert results == [STATUS] * 5

    @pytest.mark.asyncio
    async def test_async_variant(self):
        assert await build_service(STATUS).aexperiment_status("k") == STATUS


class TestCoolhandDelegation:
    @pytest.fixture
    def instance(self, reset_global_instance):
        instance = Coolhand(api_key="k", base_url=BASE_URL, silent=True)
        instance.stop_monitoring()
        return instance

    def test_methods_reach_the_experiment_service(self, instance):
        instance.experiment_service._opener = FakeOpener(
            response=FakeResponse([EXPERIMENT], PAGINATION_HEADERS)
        )
        assert instance.list_experiments(per=1)["experiments"] == [EXPERIMENT]

        instance.experiment_service._opener = FakeOpener(response=FakeResponse(STATUS))
        assert instance.experiment_status("k") == STATUS

    def test_status_is_none_on_error(self, instance):
        instance.experiment_service._opener = FakeOpener(error=URLError("down"))
        assert instance.experiment_status("k") is None
