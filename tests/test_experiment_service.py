"""Tests for ExperimentService."""

import copy
from urllib.parse import urlparse

import pytest

from coolhand import Coolhand, CoolhandAPIError, ExperimentService
from coolhand.experiment_service import EXPERIMENTS_ENDPOINT

from .fake_transport import (
    BASE_URL,
    PAGINATION_HEADERS,
    FakeOpener,
    FakeResponse,
    query_of,
)
from .fake_transport import build_service as fake_build_service
from .fake_transport import http_error as fake_http_error

SUMMARY = {
    "id": "yepkmpms9kgv",
    "key": "TicketTriage#call/haiku_is_enough",
    "name": "Haiku is enough",
    "hypothesis": "Haiku triages as well as Sonnet, for less.",
    "kind": "custom",
    "origin": "api",
    "status": "running",
    "primary_metric": "correctness_pass_rate",
    "workload_id": None,
    "started_at": "2026-12-04T14:02:30Z",
    "evaluate_at": "2026-12-24T14:02:30Z",
    "ended_at": None,
    "evaluated_at": None,
    "verdict": None,
    "recommended_arm_key": None,
    "arms": [
        {
            "key": "champion",
            "name": "Sonnet",
            "role": "champion",
            "arm_type": "template",
            "template_id": "3ld1kyvcz94w",
            "declared": None,
        },
        {
            "key": "challenger",
            "name": "Haiku",
            "role": "challenger",
            "arm_type": "metadata_tag",
            "template_id": None,
            "declared": {
                "experiment": {
                    "key": "TicketTriage#call/haiku_is_enough",
                    "arm": "challenger",
                }
            },
        },
    ],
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
    return {**copy.deepcopy(SUMMARY), "result": {}, "revisions": [], **overrides}


def build_service(body=None, headers=None, error=None, **config):
    return fake_build_service(ExperimentService, body, headers, error, **config)


def http_error(status, body):
    return fake_http_error(f"{BASE_URL}{EXPERIMENTS_ENDPOINT}", status, body)


class TestListExperimentsRequest:
    def test_targets_the_list_endpoint_with_the_private_key(self):
        service = build_service([], PAGINATION_HEADERS)

        service.list_experiments()

        request = service._opener.request
        parsed = urlparse(request.full_url)
        assert parsed.path == EXPERIMENTS_ENDPOINT
        assert parsed.query == ""
        assert request.get_method() == "GET"
        assert request.get_header("X-api-key") == "test-private-key"

    def test_maps_every_filter_onto_its_wire_param(self):
        service = build_service([], PAGINATION_HEADERS)

        service.list_experiments(
            status="concluded",
            origin="squishling",
            kind="model",
            workload_id="dn5nqxsqzk5g",
            page=2,
            per=10,
        )

        assert query_of(service._opener.request) == {
            "status": ["concluded"],
            "origin": ["squishling"],
            "kind": ["model"],
            "workload_id": ["dn5nqxsqzk5g"],
            "page": ["2"],
            "per": ["10"],
        }


class TestListExperimentsResponse:
    def test_returns_experiments_and_pagination_from_headers(self):
        headers = {
            "X-Page": "2",
            "X-Per-Page": "1",
            "X-Total-Count": "3",
            "X-Total-Pages": "3",
        }
        service = build_service([SUMMARY], headers)

        result = service.list_experiments(page=2, per=1)

        assert result["experiments"] == [SUMMARY]
        assert result["pagination"] == {
            "current_page": 2,
            "per_page": 1,
            "total_count": 3,
            "total_pages": 3,
            "has_next_page": True,
            "has_prev_page": True,
        }

    def test_a_non_array_body_raises(self):
        service = build_service({"experiments": []}, PAGINATION_HEADERS)

        with pytest.raises(CoolhandAPIError, match="not a JSON array") as caught:
            service.list_experiments()

        assert caught.value.status is None


class TestGetExperiment:
    def test_targets_the_show_endpoint(self):
        service = build_service(detail())

        service.get_experiment("yepkmpms9kgv")

        request = service._opener.request
        parsed = urlparse(request.full_url)
        assert parsed.path == f"{EXPERIMENTS_ENDPOINT}/yepkmpms9kgv"
        assert parsed.query == ""
        assert request.get_header("X-api-key") == "test-private-key"

    def test_returns_the_evaluation_with_each_metric_scored_per_arm(self):
        body = detail(
            result=EVALUATED,
            evaluated_at="2026-12-09T14:02:31Z",
            verdict="equivalent",
        )
        service = build_service(body)

        experiment = service.get_experiment("yepkmpms9kgv")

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

        result = service.get_experiment("yepkmpms9kgv")["result"]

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

        assert service.get_experiment("yepkmpms9kgv")["revisions"] == [revision]

    def test_keeps_fields_the_definition_does_not_declare_at_every_level(self):
        evaluated = copy.deepcopy(EVALUATED)
        evaluated["checks"] = [{"name": "sample_ratio", "ok": True}]
        evaluated["metrics"]["cost"]["champion"]["interval"] = [0.0041, 0.0043]
        evaluated["metrics"]["agreement_rate"] = {
            "challenger": {"n": 12, "value": 0.75}
        }
        body = detail(assessment={"opinion": "keep_running"}, result=evaluated)
        service = build_service(body)

        experiment = service.get_experiment("yepkmpms9kgv")

        assert experiment == body
        assert experiment["assessment"] == {"opinion": "keep_running"}
        result = experiment["result"]
        assert result["checks"] == [{"name": "sample_ratio", "ok": True}]
        assert result["metrics"]["cost"]["champion"]["interval"] == [0.0041, 0.0043]
        assert result["metrics"]["agreement_rate"]["challenger"]["value"] == 0.75

    def test_does_not_reject_enum_values_it_does_not_know(self):
        body = detail(kind=None, primary_metric="agreement_rate", verdict="promote")
        service = build_service(body)

        assert service.get_experiment("yepkmpms9kgv") == body

    def test_encodes_the_id_as_one_path_segment(self):
        service = build_service(detail())

        service.get_experiment("a/b?c")

        parsed = urlparse(service._opener.request.full_url)
        assert parsed.path == f"{EXPERIMENTS_ENDPOINT}/a%2Fb%3Fc"
        assert parsed.query == ""

    @pytest.mark.parametrize("bad_id", ["", "  ", ".", "..", None, 42])
    def test_rejects_an_unusable_id_before_sending(self, bad_id):
        service = build_service(detail())

        with pytest.raises(ValueError, match="get_experiment: experiment_id"):
            service.get_experiment(bad_id)

        assert service._opener.request is None

    def test_a_non_object_body_raises(self):
        service = build_service([])

        with pytest.raises(CoolhandAPIError, match="not a JSON object"):
            service.get_experiment("yepkmpms9kgv")


class TestErrors:
    @pytest.mark.parametrize(
        ("status", "body"),
        [
            (401, '{"error":"Invalid API key"}'),
            (422, '{"errors":{"status":["must be one of: running, concluded"]}}'),
            (422, '{"errors":{"workload_id":["Workload not found"]}}'),
        ],
    )
    def test_list_raises_with_the_status_and_body(self, status, body):
        service = build_service(error=http_error(status, body))

        with pytest.raises(CoolhandAPIError) as caught:
            service.list_experiments(status="running")

        assert caught.value.status == status
        assert body in str(caught.value)

    @pytest.mark.parametrize(
        ("status", "body"),
        [
            (401, '{"error":"API key is required"}'),
            (
                404,
                '{"errors":{"experiment":["Couldn\'t locate the Experiment record"]}}',
            ),
        ],
    )
    def test_show_raises_with_the_status_and_body(self, status, body):
        service = build_service(error=http_error(status, body))

        with pytest.raises(CoolhandAPIError) as caught:
            service.get_experiment("nosuchexperiment")

        assert caught.value.status == status
        assert body in str(caught.value)


class TestCoolhandDelegation:
    def test_exposes_the_experiment_service(self, mock_config, reset_global_instance):
        instance = Coolhand(config=mock_config)

        assert isinstance(instance.experiment_service, ExperimentService)

    def test_list_experiments_delegates_every_filter(
        self, mock_config, reset_global_instance
    ):
        instance = Coolhand(config=mock_config)
        instance._experiment_service._opener = FakeOpener(
            response=FakeResponse([SUMMARY], PAGINATION_HEADERS)
        )

        result = instance.list_experiments(
            status="running",
            origin="api",
            kind="custom",
            workload_id="dn5nqxsqzk5g",
            page=1,
            per=5,
        )

        assert query_of(instance._experiment_service._opener.request) == {
            "status": ["running"],
            "origin": ["api"],
            "kind": ["custom"],
            "workload_id": ["dn5nqxsqzk5g"],
            "page": ["1"],
            "per": ["5"],
        }
        assert result["experiments"] == [SUMMARY]

    def test_get_experiment_delegates(self, mock_config, reset_global_instance):
        body = detail(result=EVALUATED)
        instance = Coolhand(config=mock_config)
        instance._experiment_service._opener = FakeOpener(response=FakeResponse(body))

        experiment = instance.get_experiment("yepkmpms9kgv")

        assert experiment == body
        request = instance._experiment_service._opener.request
        assert urlparse(request.full_url).path == f"{EXPERIMENTS_ENDPOINT}/yepkmpms9kgv"

    def test_get_experiment_validates_before_any_request(
        self, mock_config, reset_global_instance
    ):
        instance = Coolhand(config=mock_config)
        instance._experiment_service._opener = FakeOpener(
            response=FakeResponse(detail())
        )

        with pytest.raises(ValueError, match="experiment_id"):
            instance.get_experiment(" ")

        assert instance._experiment_service._opener.request is None
