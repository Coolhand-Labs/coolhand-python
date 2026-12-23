"""End-to-end proof of the experiments API against a REAL Coolhand server.

Nothing here is mocked. Unlike the other live modules this one needs the ingest
(public) key, `COOLHAND_LIVE_INGEST_KEY`, alongside `COOLHAND_LIVE_BASE_URL`, and is
skipped without either: the experiment event service, the status read and experiment
tags on logs all work with that key. The private-key endpoints (list, get, get by key,
register, update) also need `COOLHAND_LIVE_API_KEY` and are skipped without it. Every
experiment reported here uses a fresh key, so re-runs never collide.
"""

import json
import logging
import os
import secrets
import time
from datetime import datetime, timedelta, timezone
from urllib.request import Request, urlopen

import pytest

from coolhand import CoolhandAPIError, CoolhandClient, ExperimentService
from coolhand.declared_context import attach_snapshot, with_context
from coolhand.experiment_event_service import ExperimentEventService

LIVE_BASE_URL = os.environ.get("COOLHAND_LIVE_BASE_URL", "")
LIVE_INGEST_KEY = os.environ.get("COOLHAND_LIVE_INGEST_KEY", "")
LIVE_API_KEY = os.environ.get("COOLHAND_LIVE_API_KEY", "")
if not LIVE_BASE_URL or not LIVE_INGEST_KEY:
    pytest.skip(
        "COOLHAND_LIVE_BASE_URL and COOLHAND_LIVE_INGEST_KEY (a public key) are both "
        "needed",
        allow_module_level=True,
    )
# Same ceiling as live_env.py, which cannot be imported here: it demands a private key.
LIVE_TIMEOUT_SECONDS = 120
INVALID_KEY = "ch_pub_definitely_not_a_real_key"


def fresh_key() -> str:
    return f"PyLive#call/run_{int(time.time())}_{secrets.token_hex(3)}"


def now() -> datetime:
    return datetime.now(timezone.utc)


def registration(key: str, fingerprint: str) -> dict:
    return {
        "type": "experiment.registered",
        "experiment_key": key,
        "name": "python live",
        "fingerprint": fingerprint,
        "hypothesis": {
            "text": "The challenger is as good for less",
            "lowers": ["cost"],
        },
        "window": {"starts_at": None, "ends_at": now() + timedelta(days=7)},
        "unit": {"kind": "call"},
        "traffic_percent": 20,
        "challenger": {"changed": ["model"], "settings": {"model": "claude-haiku-4-5"}},
        "squishling_version": "0.0.0-live",
        "sent_at": now(),
    }


def exposure(key: str, fingerprint: str, **overrides) -> dict:
    return {
        "type": "experiment.exposure",
        "experiment_key": key,
        "fingerprint": fingerprint,
        "arm": "challenger",
        "unit_bucket": 1742,
        "traffic_percent": 20,
        "call_id": f"call-{secrets.token_hex(6)}",
        "occurred_at": now(),
        "facts": {"squished": True, "latency_ms": 812},
        **overrides,
    }


def live_client(api_key: str = LIVE_INGEST_KEY) -> CoolhandClient:
    return CoolhandClient(
        api_key=api_key,
        base_url=LIVE_BASE_URL,
        silent=True,
        auto_submit=True,
        request_timeout=LIVE_TIMEOUT_SECONDS,
    )


def live_experiment_service(api_key: str = LIVE_INGEST_KEY) -> ExperimentService:
    return ExperimentService(
        api_key=api_key,
        base_url=LIVE_BASE_URL,
        silent=True,
        request_timeout=LIVE_TIMEOUT_SECONDS,
    )


def raw_get(path: str) -> dict:
    """The server's body for `path`, parsed with no SDK in between."""
    request = Request(
        f"{LIVE_BASE_URL}{path}",
        headers={"Accept": "application/json", "X-API-Key": LIVE_API_KEY},
    )
    with urlopen(request, timeout=LIVE_TIMEOUT_SECONDS) as response:
        assert response.status == 200
        return json.loads(response.read().decode("utf-8"))


def deliver(client: CoolhandClient) -> None:
    """Send everything queued and wait for the worker to finish; shutdown() alone gives
    up after 5 seconds, which a loaded local server can exceed."""
    client.shutdown()
    deadline = time.monotonic() + LIVE_TIMEOUT_SECONDS
    while client._worker_thread is not None and time.monotonic() < deadline:
        time.sleep(0.1)
    assert client._worker_thread is None, "delivery did not finish"


def problems(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


class TestExperimentServiceLive:
    def test_registers_through_the_service_and_reads_the_status_back(self, caplog):
        key, fingerprint = fresh_key(), secrets.token_hex(6)
        client = live_client()
        events = ExperimentEventService(client)

        events.register(registration(key, fingerprint))
        events.expose(exposure(key, fingerprint))
        events.expose(exposure(key, fingerprint, arm="champion", unit_bucket=9000))
        deliver(client)

        assert problems(caplog) == []
        status = live_experiment_service().experiment_status(key)
        assert status is not None
        assert sorted(status) == sorted(
            ["key", "status", "started_at", "evaluate_at", "ended_at", "revisions"]
        )
        assert status["key"] == key
        assert status["status"] == "running"
        assert status["ended_at"] is None
        assert isinstance(status["started_at"], str)
        assert isinstance(status["evaluate_at"], str)
        (revision,) = status["revisions"]
        assert revision["fingerprint"] == fingerprint
        assert revision["status"] == "running"
        assert revision["traffic_percent"] == 20
        assert isinstance(revision["registered_at"], str)
        assert revision["ended_at"] is None

    def test_resending_is_safe_a_repeat_is_a_duplicate_not_a_rejection(self, caplog):
        key, fingerprint = fresh_key(), secrets.token_hex(6)
        client = live_client()
        events = ExperimentEventService(client)
        once = exposure(key, fingerprint)

        events.register(registration(key, fingerprint))
        events.expose(once)
        deliver(client)
        events.expose(once)
        events.register(registration(key, fingerprint))
        deliver(client)

        assert problems(caplog) == []

    def test_records_an_ending_against_the_fingerprint(self):
        key, fingerprint = fresh_key(), secrets.token_hex(6)
        client = live_client()
        events = ExperimentEventService(client)

        events.register(registration(key, fingerprint))
        events.ended(
            {
                "type": "experiment.ended",
                "experiment_key": key,
                "fingerprint": fingerprint,
                "ended_at": now(),
                "noticed_at": now(),
            }
        )
        deliver(client)

        status = live_experiment_service().experiment_status(key)
        assert status is not None
        (revision,) = status["revisions"]
        assert revision["ended_at"] is not None

    def test_a_rejected_event_is_logged_by_name_and_spares_the_rest(self, caplog):
        key, fingerprint = fresh_key(), secrets.token_hex(6)
        client = live_client()
        events = ExperimentEventService(client)
        bad = exposure(key, fingerprint, unit_bucket=20_000)

        events.register(registration(key, fingerprint))
        events.expose(bad)
        deliver(client)

        (message,) = problems(caplog)
        assert message.startswith(
            f"experiment.exposure for {key!r} (call_id {bad['call_id']!r}) "
            "was rejected:"
        )
        assert "unit_bucket" in message
        assert live_experiment_service().experiment_status(key) is not None

    def test_status_of_an_unknown_key_is_none(self):
        assert live_experiment_service().experiment_status(fresh_key()) is None

    def test_the_ingest_key_is_refused_the_private_key_list(self):
        with pytest.raises(CoolhandAPIError) as excinfo:
            live_experiment_service().list_experiments()
        assert excinfo.value.status == 401

    def test_an_experiment_tag_rides_on_a_captured_log(self, caplog):
        client = live_client()
        tag = {"key": fresh_key(), "arm": "challenger", "fingerprint": "abc123"}
        with with_context(experiment=tag):
            request = {
                "method": "POST",
                "url": "https://api.openai.com/v1/chat/completions",
                "headers": {},
                "body": {"model": "gpt-4o-mini", "messages": []},
                "timestamp": time.time(),
            }
            attach_snapshot(request)
        assert request["declared"] == {"experiment": tag}

        client.log_interaction(
            request,
            {"status_code": 200, "headers": {}, "body": {"choices": []}},
        )
        deliver(client)

        assert client.get_stats()["logging"]["delivery_failure_count"] == 0
        assert problems(caplog) == []


class TestAuthenticationLive:
    def test_a_batch_refused_with_401_is_logged_as_an_error_not_raised(self, caplog):
        client = live_client(INVALID_KEY)
        ExperimentEventService(client).expose(exposure(fresh_key(), "abc123"))
        deliver(client)

        (record,) = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert "(401)" in record.getMessage()

    def test_status_with_an_invalid_key_is_none(self):
        service = live_experiment_service(INVALID_KEY)
        assert service.experiment_status("anything") is None

    def test_an_invalid_key_is_a_401_on_the_private_reads(self):
        service = live_experiment_service(INVALID_KEY)

        with pytest.raises(CoolhandAPIError) as list_error:
            service.list_experiments()
        with pytest.raises(CoolhandAPIError) as show_error:
            service.get_experiment("anything")

        assert list_error.value.status == 401
        assert show_error.value.status == 401


@pytest.mark.skipif(
    not LIVE_API_KEY, reason="COOLHAND_LIVE_API_KEY (a private key) is not set"
)
class TestPrivateKeyLive:
    def test_lists_experiments_with_pagination_from_the_headers(self):
        result = live_experiment_service(LIVE_API_KEY).list_experiments(per=2)
        assert len(result["experiments"]) <= 2
        assert result["pagination"]["per_page"] == 2

    def test_q_searches_the_key_and_name_and_listed_arms_have_no_live(self):
        service = live_experiment_service(LIVE_API_KEY)
        listed = service.list_experiments(per=1)["experiments"]
        if not listed:
            pytest.fail("The live client has no experiments to read.")
        summary = listed[0]

        found = service.list_experiments(q=summary["key"].upper())["experiments"]
        assert summary["id"] in [experiment["id"] for experiment in found]
        for experiment in found:
            for arm in experiment["arms"]:
                assert "live" not in arm

        missing = f"no-such-experiment-{secrets.token_hex(6)}"
        assert service.list_experiments(q=missing)["experiments"] == []

    def test_the_detail_carries_each_arms_live_traffic_by_id_and_by_key(self):
        service = live_experiment_service(LIVE_API_KEY)
        listed = service.list_experiments(per=1)["experiments"]
        if not listed:
            pytest.fail("The live client has no experiments to read.")
        summary = listed[0]

        for detail in (
            service.get_experiment(summary["id"]),
            service.get_experiment_by_key(summary["key"]),
        ):
            assert detail["arms"]
            for arm in detail["arms"]:
                live = arm["live"]
                assert isinstance(live["as_of"], str)
                assert live["exposures"] is None or isinstance(live["exposures"], int)
                assert isinstance(live["calls"], int)
                assert isinstance(live["failures"], int)
                for stat in (live["cost"], live["latency_ms"]):
                    assert isinstance(stat["n"], int)
                    for field in ("total", "mean", "coverage"):
                        assert stat[field] is None or isinstance(
                            stat[field], (int, float)
                        )

    def test_the_detail_is_the_server_body_unchanged_with_its_evaluation(self):
        service = live_experiment_service(LIVE_API_KEY)
        listed = service.list_experiments(per=1)["experiments"]
        if not listed:
            pytest.fail("The live client has no experiments to read.")
        summary = listed[0]
        path = f"/api/v2/experiments/{summary['id']}"

        experiment = service.get_experiment(summary["id"])
        raw = raw_get(path)
        # `live.as_of` moves and a nightly evaluation can land between the two reads.
        if raw != experiment:
            experiment = service.get_experiment(summary["id"])
            raw = raw_get(path)

        assert "result" not in summary
        assert experiment["id"] == summary["id"]
        assert isinstance(experiment["revisions"], list)
        result = experiment["result"]
        assert isinstance(result, dict)
        assert result == raw["result"]
        # `{}` until the first evaluation; after it, a window and per-arm scores.
        if result:
            assert set(result["window"]) >= {"from", "to"}
            for scores in result["metrics"].values():
                for score in scores.values():
                    assert isinstance(score["n"], int)
                    for field in ("value", "delta", "z", "confidence", "p_winner"):
                        assert score[field] is None or isinstance(
                            score[field], (int, float)
                        )

    def test_an_unknown_id_is_a_404(self):
        with pytest.raises(CoolhandAPIError) as excinfo:
            live_experiment_service(LIVE_API_KEY).get_experiment("nosuchexperiment")
        assert excinfo.value.status == 404

    def test_an_unknown_status_filter_is_a_422(self):
        with pytest.raises(CoolhandAPIError) as excinfo:
            live_experiment_service(LIVE_API_KEY).list_experiments(
                status="paused"  # type: ignore[arg-type]
            )
        assert excinfo.value.status == 422

    def test_registers_reads_by_id_and_key_and_cancels_an_experiment(self):
        service = live_experiment_service(LIVE_API_KEY)
        key = fresh_key()

        registered = service.register_experiment(
            key=key,
            name=f"python live {key}",
            evaluate_at=now() + timedelta(days=7),
            arms=[
                {"key": "control", "role": "champion"},
                {"key": "variant", "role": "challenger"},
            ],
        )

        experiment_id = registered["id"]
        cancelled, cancel_error = None, None
        # Cancel even when an assertion fails: a running test holds one of the
        # client's 50 running slots for the 7 days until `evaluate_at`.
        try:
            assert registered["key"] == key
            assert registered["origin"] == "api"
            assert registered["status"] == "running"
            fetched = service.get_experiment(experiment_id)
            assert (fetched["id"], fetched["key"]) == (experiment_id, key)
            assert service.get_experiment_by_key(key)["id"] == experiment_id
        finally:
            try:
                cancelled = service.update_experiment(experiment_id, status="cancelled")
            except CoolhandAPIError as error:
                cancel_error = error
        assert cancelled is not None, f"cancel failed: {cancel_error}"
        assert cancelled["status"] == "cancelled"
        with pytest.raises(CoolhandAPIError) as excinfo:
            service.update_experiment(experiment_id, status="concluded")
        assert excinfo.value.status == 422
