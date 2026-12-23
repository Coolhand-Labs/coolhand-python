"""Tests for ExperimentService: the private-key endpoints and `experiment_status`."""

import copy
import json
import os
import threading
import time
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

LIVE = {
    "as_of": "2026-12-09T14:02:31Z",
    "exposures": 120,
    "first_exposure_at": "2026-12-01T09:20:00Z",
    "latest_exposure_at": "2026-12-09T13:59:12Z",
    "calls": 118,
    "failures": 3,
    "cost": {"n": 112, "total": 0.4704, "mean": 0.0042, "coverage": 0.9739},
    "latency_ms": {"n": 115, "total": 212750, "mean": 1850, "coverage": 1},
}

NO_TRAFFIC_LIVE = {
    "as_of": "2026-12-09T14:02:31Z",
    "exposures": None,
    "first_exposure_at": None,
    "latest_exposure_at": None,
    "calls": 0,
    "failures": 0,
    "cost": {"n": 0, "total": None, "mean": None, "coverage": None},
    "latency_ms": {"n": 0, "total": None, "mean": None, "coverage": None},
}

DETAIL = {
    **EXPERIMENT,
    "arms": [{**ARM, "live": LIVE}],
    "result": {"window": {}},
    "revisions": [REVISION],
}

STATUS = {
    "key": EXPERIMENT["key"],
    "status": "running",
    "started_at": EXPERIMENT["started_at"],
    "evaluate_at": EXPERIMENT["evaluate_at"],
    "ended_at": None,
    "revisions": [REVISION],
}


BASE_SCORE_FIELDS = ["n", "value", "delta", "z", "confidence", "p_winner", "note"]


def rate(n, conversions, value, **rest):
    score = dict.fromkeys(BASE_SCORE_FIELDS)
    return {**score, "n": n, "conversions": conversions, "value": value, **rest}


def average(n, mean, stddev, **rest):
    score = dict.fromkeys(BASE_SCORE_FIELDS)
    return {**score, "n": n, "mean": mean, "stddev": stddev, "value": mean, **rest}


# What the server's Evaluator returns for a two-arm test (the definition's example).
EVALUATED = {
    "window": {"from": "2026-12-04T14:02:30Z", "to": "2026-12-09T14:02:31Z"},
    "metrics": {
        "correctness_pass_rate": {
            "champion": rate(400, 352, 0.88, p_winner=0.7879),
            "challenger": rate(
                380, 327, 0.860526, z=-0.81, delta=-0.019474, p_winner=0.2121
            ),
        },
        "feedback": {
            "champion": rate(120, 96, 0.8, p_winner=0.6935),
            "challenger": rate(
                110, 85, 0.772727, z=-0.505, delta=-0.027273, p_winner=0.3065
            ),
        },
        "failures": {
            "champion": rate(400, 6, 0.015, p_winner=0.419),
            "challenger": rate(
                380, 5, 0.013158, z=-0.218, delta=-0.001842, p_winner=0.581
            ),
        },
        "correctness_score": {
            "champion": average(400, 4.4, 0.7, p_winner=0.9676),
            "challenger": average(
                380, 4.3, 0.8, z=-1.854, delta=-0.1, p_winner=0.0324, confidence=0.9
            ),
        },
        "cost": {
            "champion": average(394, 0.0042, 0.0011, p_winner=0.0),
            "challenger": average(
                375,
                0.0009,
                0.0003,
                z=-57.35,
                delta=-0.0033,
                p_winner=1.0,
                confidence=0.99,
            ),
        },
        "latency": {
            "champion": average(394, 1850.0, 420.0, p_winner=0.0),
            "challenger": average(
                375,
                910.0,
                260.0,
                z=-37.511,
                delta=-940.0,
                p_winner=1.0,
                confidence=0.99,
            ),
        },
    },
}


def detail(**overrides):
    return {**copy.deepcopy(DETAIL), **overrides}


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

    def test_sends_q_alone_and_with_other_filters(self):
        service = build_service([], PAGINATION_HEADERS)
        service.list_experiments(q="haiku")
        assert query_of(service._opener.request) == {"q": ["haiku"]}

        service.list_experiments(q="a b&c#d", status="running", page=2)
        assert query_of(service._opener.request) == {
            "q": ["a b&c#d"],
            "status": ["running"],
            "page": ["2"],
        }

    def test_listed_arms_do_not_carry_live(self):
        service = build_service([EXPERIMENT], PAGINATION_HEADERS)
        arms = service.list_experiments()["experiments"][0]["arms"]
        assert arms == [ARM]
        assert "live" not in arms[0]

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

    def test_returns_each_arms_live_traffic(self):
        arms = build_service(DETAIL).get_experiment("exp1")["arms"]
        live = arms[0]["live"]
        assert live == LIVE
        assert live["cost"] == {
            "n": 112,
            "total": 0.4704,
            "mean": 0.0042,
            "coverage": 0.9739,
        }
        assert live["latency_ms"]["mean"] == 1850

    def test_keeps_the_nullable_live_fields_as_none(self):
        detail = {**DETAIL, "arms": [{**ARM, "live": NO_TRAFFIC_LIVE}]}
        live = build_service(detail).get_experiment("exp1")["arms"][0]["live"]
        assert live == NO_TRAFFIC_LIVE
        assert live["exposures"] is None
        assert live["first_exposure_at"] is None
        assert live["cost"]["coverage"] is None
        assert live["latency_ms"]["total"] is None

    def test_zero_exposures_is_not_none(self):
        detail = {**DETAIL, "arms": [{**ARM, "live": {**LIVE, "exposures": 0}}]}
        live = build_service(detail).get_experiment("exp1")["arms"][0]["live"]
        assert live["exposures"] == 0

    def test_keeps_fields_the_definition_does_not_declare_on_live(self):
        live = {**LIVE, "p95_ms": 4100, "cost": {**LIVE["cost"], "currency": "USD"}}
        detail = {**DETAIL, "arms": [{**ARM, "live": live}]}
        got = build_service(detail).get_experiment("exp1")["arms"][0]["live"]
        assert got == live
        assert got["p95_ms"] == 4100
        assert got["cost"]["currency"] == "USD"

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


class TestExperimentResult:
    """The statistical guide: `result` on the detail, passed through unchanged."""

    def test_returns_the_evaluation_with_each_metric_scored_per_arm(self):
        body = detail(
            result=EVALUATED,
            evaluated_at="2026-12-09T14:02:31Z",
            verdict="equivalent",
        )
        service = build_service(body)

        experiment = service.get_experiment("exp1")

        assert experiment == body
        result = experiment["result"]
        assert result["window"] == {
            "from": "2026-12-04T14:02:30Z",
            "to": "2026-12-09T14:02:31Z",
        }
        metrics = result["metrics"]
        assert sorted(metrics) == [
            "correctness_pass_rate",
            "correctness_score",
            "cost",
            "failures",
            "feedback",
            "latency",
        ]
        for name in ("correctness_pass_rate", "feedback", "failures"):
            for score in metrics[name].values():
                assert sorted(score) == sorted([*BASE_SCORE_FIELDS, "conversions"])
        for name in ("correctness_score", "cost", "latency"):
            for score in metrics[name].values():
                assert sorted(score) == sorted([*BASE_SCORE_FIELDS, "mean", "stddev"])
        assert metrics["correctness_pass_rate"]["champion"]["conversions"] == 352
        assert metrics["cost"]["challenger"]["mean"] == 0.0009
        assert metrics["cost"]["challenger"]["confidence"] == 0.99
        assert metrics["cost"]["champion"]["delta"] is None

    def test_returns_an_empty_result_for_an_experiment_not_evaluated_yet(self):
        service = build_service(detail(result={}))

        result = service.get_experiment("exp1")["result"]

        assert result == {}
        assert "metrics" not in result
        assert "window" not in result

    def test_returns_revisions(self):
        revision = {
            "fingerprint": "3f9a1c2b4d5e",
            "status": "running",
            "traffic_percent": 20,
            "registered_at": "2026-12-01T09:14:02Z",
            "ended_at": None,
        }
        service = build_service(detail(revisions=[revision]))

        assert service.get_experiment("exp1")["revisions"] == [revision]

    def test_keeps_fields_the_definition_does_not_declare_at_every_level(self):
        evaluated = copy.deepcopy(EVALUATED)
        evaluated["checks"] = [{"name": "sample_ratio", "ok": True}]
        evaluated["metrics"]["cost"]["champion"]["interval"] = [0.0041, 0.0043]
        evaluated["metrics"]["agreement_rate"] = {
            "challenger": {"n": 12, "value": 0.75}
        }
        body = detail(assessment={"opinion": "keep_running"}, result=evaluated)
        service = build_service(body)

        experiment = service.get_experiment("exp1")

        assert experiment == body
        assert experiment["assessment"] == {"opinion": "keep_running"}
        result = experiment["result"]
        assert result["checks"] == [{"name": "sample_ratio", "ok": True}]
        assert result["metrics"]["cost"]["champion"]["interval"] == [0.0041, 0.0043]
        assert result["metrics"]["agreement_rate"]["challenger"]["value"] == 0.75

    def test_does_not_reject_enum_values_it_does_not_know(self):
        body = detail(kind=None, primary_metric="agreement_rate", verdict="promote")
        service = build_service(body)

        assert service.get_experiment("exp1") == body

    def test_the_evaluation_is_also_on_the_by_key_read(self):
        body = detail(result=EVALUATED)
        service = build_service(body)

        assert service.get_experiment_by_key("k")["result"] == EVALUATED

    def test_encodes_the_id_as_one_path_segment(self):
        service = build_service(detail())

        service.get_experiment("a/b?c")

        assert service._opener.request.full_url == (
            f"{BASE_URL}/api/v2/experiments/a%2Fb%3Fc"
        )


class TestGetExperimentByKey:
    def test_encodes_each_segment_and_keeps_slashes(self):
        service = build_service(DETAIL)
        service.get_experiment_by_key("TicketTriage#call/x?")
        assert service._opener.request.full_url == (
            f"{BASE_URL}/api/v2/experiments/by_key/TicketTriage%23call/x%3F"
        )

    def test_returns_each_arms_live_traffic(self):
        service = build_service(DETAIL)
        detail = service.get_experiment_by_key("TicketTriage#call/x")
        assert detail["arms"][0]["live"] == LIVE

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
        assert result["arms"][0]["live"] == LIVE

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
        assert result["arms"][0]["live"] == LIVE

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

    def test_rejects_an_update_with_no_fields_before_sending(self):
        service = build_service(DETAIL)
        with pytest.raises(ValueError, match="at least one field"):
            service.update_experiment("exp1")
        assert service._opener.request is None


class CountingEvent(threading.Event):
    """An Event that counts its waiters; with `answer_wait=False`, waiting times out."""

    def __init__(self, answer_wait=True):
        super().__init__()
        self.answer_wait = answer_wait
        self.waiting = 0
        self.timeouts = []
        self._count_lock = threading.Lock()

    def wait(self, timeout=None):
        with self._count_lock:
            self.waiting += 1
            self.timeouts.append(timeout)
        return super().wait(timeout) if self.answer_wait else False


def record_status_entries(monkeypatch, answer_wait=True):
    """Give each status cache entry a `CountingEvent`; return the entries made."""
    entries = []

    class Entry(module._StatusEntry):
        def __init__(self, expires_at):
            super().__init__(expires_at)
            self.done = CountingEvent(answer_wait)
            entries.append(self)

    monkeypatch.setattr(module, "_StatusEntry", Entry)
    return entries


def wait_until(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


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

    def test_null_revisions_read_as_empty_list(self):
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

    def test_expired_entries_for_other_keys_are_evicted(self, clock):
        service = build_service()
        service._opener = CountingOpener(lambda _r: FakeResponse(STATUS))

        service.experiment_status("a")
        clock[0] += 61
        service.experiment_status("b")
        assert "a" not in service._status_cache
        assert "b" in service._status_cache

    def test_cached_value_is_a_copy(self):
        service = build_service()
        service._opener = CountingOpener(lambda _r: FakeResponse(STATUS))
        service.experiment_status("k")["revisions"].clear()
        assert service.experiment_status("k") == STATUS

    def test_concurrent_calls_for_one_key_share_a_request(self, monkeypatch):
        entries = record_status_entries(monkeypatch)
        started, release = threading.Event(), threading.Event()

        def answer(_request):
            started.set()
            release.wait(5)
            return FakeResponse(STATUS)

        service = build_service()
        service._opener = CountingOpener(answer)
        results = []

        def call():
            results.append(service.experiment_status("k"))

        owner = threading.Thread(target=call)
        owner.start()
        assert started.wait(5)
        waiters = [threading.Thread(target=call) for _ in range(4)]
        for thread in waiters:
            thread.start()
        (entry,) = entries
        assert wait_until(lambda: entry.done.waiting == 4)
        release.set()
        for thread in [owner, *waiters]:
            thread.join(5)

        assert service._opener.calls == 1
        assert results == [STATUS] * 5

    def test_a_caller_stops_waiting_on_a_stuck_request(self, monkeypatch):
        entries = record_status_entries(monkeypatch, answer_wait=False)
        started, release = threading.Event(), threading.Event()

        def answer(_request):
            started.set()
            release.wait(5)
            return FakeResponse(STATUS)

        service = build_service()
        service._opener = CountingOpener(answer)
        owner = threading.Thread(target=service.experiment_status, args=("k",))
        owner.start()
        try:
            assert started.wait(5)
            assert service.experiment_status("k") is None
            (entry,) = entries
            assert entry.done.timeouts == [module._STATUS_TIMEOUT_SECONDS + 1]
        finally:
            release.set()
            owner.join(5)
        assert service._opener.calls == 1

    def test_an_interrupted_fetch_is_not_cached(self):
        class Interrupted(BaseException):
            pass

        def answer(_request):
            if service._opener.calls == 1:
                raise Interrupted()
            return FakeResponse(STATUS)

        service = build_service()
        service._opener = CountingOpener(answer)

        with pytest.raises(Interrupted):
            service.experiment_status("k")
        assert service.experiment_status("k") == STATUS
        assert service._opener.calls == 2

    @pytest.mark.skipif(not hasattr(os, "fork"), reason="requires os.fork")
    # Forking from a multi-threaded pytest process is the scenario under test.
    @pytest.mark.filterwarnings("ignore:.*multi-threaded.*:DeprecationWarning")
    def test_a_forked_child_starts_with_a_fresh_status_cache(self):
        service = build_service()
        # A fetch in flight in the parent, holding the lock, that the child never ends.
        service._status_cache["k"] = module._StatusEntry(time.monotonic() + 60)
        service._status_lock.acquire()
        try:
            pid = os.fork()
            if pid == 0:  # child
                code = 1
                try:
                    fresh = service._status_cache == {}
                    unlocked = service._status_lock.acquire(blocking=False)
                    code = 0 if fresh and unlocked else 2
                finally:
                    os._exit(code)
            _pid, status = os.waitpid(pid, 0)
        finally:
            service._status_lock.release()

        assert os.waitstatus_to_exitcode(status) == 0
        assert "k" in service._status_cache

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

        instance.experiment_service._opener = FakeOpener(
            response=FakeResponse([EXPERIMENT], PAGINATION_HEADERS)
        )
        instance.list_experiments(q="haiku")
        assert query_of(instance.experiment_service._opener.request) == {"q": ["haiku"]}

        instance.experiment_service._opener = FakeOpener(response=FakeResponse(STATUS))
        assert instance.experiment_status("k") == STATUS

    def test_status_is_none_on_error(self, instance):
        instance.experiment_service._opener = FakeOpener(error=URLError("down"))
        assert instance.experiment_status("k") is None

    def _answer(self, instance, body, status=200):
        response = FakeResponse(body)
        response.status = status
        instance.experiment_service._opener = FakeOpener(response=response)
        return instance.experiment_service._opener

    def test_get_experiment(self, instance):
        opener = self._answer(instance, DETAIL)
        assert instance.get_experiment("exp1") == DETAIL
        assert opener.request.get_method() == "GET"
        assert opener.request.full_url == f"{BASE_URL}/api/v2/experiments/exp1"
        assert opener.request.data is None

    def test_get_experiment_by_key(self, instance):
        opener = self._answer(instance, DETAIL)
        assert instance.get_experiment_by_key("checkout-copy") == DETAIL
        assert opener.request.get_method() == "GET"
        assert opener.request.full_url == (
            f"{BASE_URL}/api/v2/experiments/by_key/checkout-copy"
        )
        assert opener.request.data is None

    def test_register_experiment(self, instance):
        opener = self._answer(instance, DETAIL, status=201)
        arms = [
            {"key": "control", "role": "champion"},
            {"key": "short", "role": "challenger"},
        ]

        result = instance.register_experiment(
            key="checkout-copy",
            name="Shorter copy",
            evaluate_at=datetime(2026, 12, 21, tzinfo=timezone.utc),
            arms=arms,
            hypothesis="shorter is better",
            primary_metric="feedback",
            kind="prompt",
            started_at="2026-12-01T00:00:00Z",
            workload_id="wl1",
        )

        assert result == DETAIL
        assert opener.request.get_method() == "POST"
        assert opener.request.full_url == f"{BASE_URL}/api/v2/experiments"
        assert json.loads(opener.request.data) == {
            "experiment": {
                "key": "checkout-copy",
                "name": "Shorter copy",
                "evaluate_at": "2026-12-21T00:00:00Z",
                "arms": arms,
                "hypothesis": "shorter is better",
                "primary_metric": "feedback",
                "kind": "prompt",
                "started_at": "2026-12-01T00:00:00Z",
                "workload_id": "wl1",
            }
        }

    def test_update_experiment(self, instance):
        opener = self._answer(instance, {**DETAIL, "status": "cancelled"})

        result = instance.update_experiment(
            "exp1",
            name="n",
            hypothesis="h",
            primary_metric="cost",
            evaluate_at="2026-12-25T00:00:00Z",
            status="cancelled",
        )

        assert result["status"] == "cancelled"
        assert opener.request.get_method() == "PATCH"
        assert opener.request.full_url == f"{BASE_URL}/api/v2/experiments/exp1"
        assert json.loads(opener.request.data) == {
            "experiment": {
                "name": "n",
                "hypothesis": "h",
                "primary_metric": "cost",
                "evaluate_at": "2026-12-25T00:00:00Z",
                "status": "cancelled",
            }
        }

    @pytest.mark.asyncio
    async def test_aexperiment_status(self, instance):
        opener = self._answer(instance, STATUS)
        assert await instance.aexperiment_status(STATUS["key"]) == STATUS
        assert opener.request.get_method() == "GET"
        assert opener.request.full_url == (
            f"{BASE_URL}/api/v2/experiments/by_key/TicketTriage%23call/haiku_is_enough"
        )
        assert opener.request.data is None
