"""Tests for the experiment service (`Coolhand.experiments`) and its delivery."""

import json
import logging
import queue
import threading
from collections import deque
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch
from urllib.error import URLError

import pytest

from coolhand import Coolhand, CoolhandClient
from coolhand import experiment_event_service as module
from coolhand.experiment_event_service import (
    MAX_BATCH_BYTES,
    MAX_EVENTS_PER_BATCH,
    ExperimentEventService,
    QueuedEvent,
    send_batch,
    serialize_event,
    take_batch,
)

from .fake_transport import http_error

BASE_URL = "https://test.coolhandlabs.com"
KEY = "TicketTriage#call/haiku_is_enough"


def registration(fingerprint="3f9a1c2b4d5e", **overrides):
    return {
        "type": "experiment.registered",
        "experiment_key": KEY,
        "fingerprint": fingerprint,
        "hypothesis": {"text": "cheaper and as good"},
        "window": {"ends_at": "2026-12-21T00:00:00Z"},
        "traffic_percent": 20,
        "challenger": {"changed": ["model"]},
        "sent_at": "2026-12-02T00:00:00Z",
        **overrides,
    }


def exposure(call_id="call-1", **overrides):
    return {
        "type": "experiment.exposure",
        "experiment_key": KEY,
        "fingerprint": "3f9a1c2b4d5e",
        "arm": "challenger",
        "unit_bucket": 1742,
        "traffic_percent": 20,
        "call_id": call_id,
        "occurred_at": "2026-12-02T00:00:00Z",
        **overrides,
    }


def ended(**overrides):
    return {
        "type": "experiment.ended",
        "experiment_key": KEY,
        "fingerprint": "3f9a1c2b4d5e",
        "ended_at": "2026-12-21T00:00:00Z",
        **overrides,
    }


def queued(capped=False, size=10, label="e"):
    return QueuedEvent(json="{}", bytes=size, capped=capped, label=label)


def response(body=b'{"results": []}', status=202):
    resp = MagicMock()
    resp.status = status
    resp.read.return_value = body
    resp.__enter__ = MagicMock(return_value=resp)
    resp.__exit__ = MagicMock(return_value=False)
    return resp


def results(*statuses, errors=None):
    return json.dumps(
        {
            "results": [
                {
                    "index": i,
                    "type": "experiment.exposure",
                    "status": status,
                    "errors": errors if status == "rejected" else None,
                }
                for i, status in enumerate(statuses)
            ]
        }
    ).encode()


@pytest.fixture(autouse=True)
def no_retry_delay(monkeypatch):
    sleeps = []
    monkeypatch.setattr(module.time, "sleep", sleeps.append)
    return sleeps


class TestSerializeEvent:
    def test_keeps_the_event_unchanged(self):
        event = exposure(facts={"squished": True})
        result = serialize_event("experiment.exposure", event)
        assert json.loads(result.json) == event
        assert result.bytes == len(result.json.encode("utf-8"))
        assert result.capped is False

    @pytest.mark.parametrize(
        "kind,event",
        [("experiment.registered", registration()), ("experiment.ended", ended())],
    )
    def test_registrations_and_endings_count_toward_the_cap(self, kind, event):
        assert serialize_event(kind, event).capped is True

    def test_snapshots_the_event_when_queued(self):
        event = exposure()
        result = serialize_event("experiment.exposure", event)
        event["arm"] = "champion"
        assert json.loads(result.json)["arm"] == "challenger"

    def test_datetimes_are_sent_as_iso8601_utc(self):
        when = datetime(2026, 12, 2, 10, 30, tzinfo=timezone.utc)
        result = serialize_event("experiment.exposure", exposure(occurred_at=when))
        assert json.loads(result.json)["occurred_at"] == "2026-12-02T10:30:00Z"

    @pytest.mark.parametrize(
        "event", [registration(), {"experiment_key": KEY}, None, "exposure", []]
    )
    def test_wrong_type_is_dropped_with_a_warning(self, event, caplog):
        assert serialize_event("experiment.exposure", event) is None
        assert "expected type 'experiment.exposure'" in caplog.text

    @pytest.mark.parametrize(
        "facts", [{"x": object()}, {"x": float("nan")}, {"x": {1, 2}}]
    )
    def test_unserializable_event_is_dropped_with_a_warning(self, facts, caplog):
        assert serialize_event("experiment.exposure", exposure(facts=facts)) is None
        assert "Dropped a experiment.exposure event" in caplog.text

    def test_event_over_the_request_limit_is_dropped(self, caplog):
        event = exposure(facts={"x": "a" * MAX_BATCH_BYTES})
        assert serialize_event("experiment.exposure", event) is None
        assert "10MB" in caplog.text

    def test_labels_name_the_event_not_its_index(self):
        assert serialize_event("experiment.exposure", exposure()).label == (
            f"experiment.exposure for {KEY!r} (call_id 'call-1')"
        )
        assert serialize_event("experiment.ended", ended()).label == (
            f"experiment.ended for {KEY!r} (fingerprint '3f9a1c2b4d5e')"
        )


class TestTakeBatch:
    def test_at_most_500_events_per_request(self):
        pending = deque(queued() for _ in range(MAX_EVENTS_PER_BATCH + 1))
        assert len(take_batch(pending)) == MAX_EVENTS_PER_BATCH
        assert len(pending) == 1

    def test_registrations_and_endings_past_50_wait_in_order(self):
        capped = [queued(capped=True, label=f"r{i}") for i in range(52)]
        exposures = [queued(label=f"x{i}") for i in range(3)]
        pending = deque([*capped, *exposures])

        batch = take_batch(pending)

        assert [e.label for e in batch] == [
            *(f"r{i}" for i in range(50)),
            "x0",
            "x1",
            "x2",
        ]
        assert [e.label for e in pending] == ["r50", "r51"]
        assert [e.label for e in take_batch(pending)] == ["r50", "r51"]

    def test_body_stays_under_the_byte_limit(self):
        half = MAX_BATCH_BYTES // 2
        pending = deque([queued(size=half), queued(size=half), queued(size=1)])
        assert len(take_batch(pending)) == 1
        assert len(pending) == 2

    def test_empty_queue_is_an_empty_batch(self):
        assert take_batch(deque()) == []


def send(batch, opener):
    send_batch(batch, opener=opener, base_url=BASE_URL, api_key="pub-key", timeout=3)


class TestSendBatch:
    def test_posts_the_events_with_the_configured_key(self):
        opener = MagicMock()
        opener.open.return_value = response(results("accepted", "duplicate"))
        batch = [
            serialize_event("experiment.exposure", exposure("a")),
            serialize_event("experiment.exposure", exposure("b")),
        ]

        send(batch, opener)

        request = opener.open.call_args.args[0]
        assert request.full_url == f"{BASE_URL}/api/v2/experiment_events"
        assert request.get_method() == "POST"
        assert request.get_header("X-api-key") == "pub-key"
        assert json.loads(request.data) == {"events": [exposure("a"), exposure("b")]}
        assert opener.open.call_args.kwargs["timeout"] == 3

    @pytest.mark.parametrize(
        "error",
        [
            http_error(BASE_URL, 500, "boom"),
            http_error(BASE_URL, 503, "busy"),
            http_error(BASE_URL, 429, "slow down"),
            URLError("refused"),
            TimeoutError("timed out"),
        ],
    )
    def test_retries_once_after_a_second(self, error, no_retry_delay):
        opener = MagicMock()
        opener.open.side_effect = [error, response()]

        send([queued()], opener)

        assert opener.open.call_count == 2
        assert no_retry_delay == [1.0]

    @pytest.mark.parametrize("status", [400, 401, 413, 422])
    def test_other_4xx_is_not_retried_and_is_logged_as_an_error(self, status, caplog):
        opener = MagicMock()
        opener.open.side_effect = http_error(BASE_URL, status, "nope")

        send([queued(), queued()], opener)

        assert opener.open.call_count == 1
        (record,) = caplog.records
        assert record.levelno == logging.ERROR
        assert record.getMessage() == f"Dropped 2 experiment event(s): ({status}) nope"

    def test_a_batch_that_fails_twice_is_dropped_and_logged(self, caplog):
        opener = MagicMock()
        opener.open.side_effect = URLError("refused")

        send([queued()], opener)

        assert opener.open.call_count == 2
        assert caplog.records[-1].levelno == logging.ERROR
        assert "refused" in caplog.text

    def test_a_malformed_header_error_does_not_echo_the_key(self, caplog):
        opener = MagicMock()
        opener.open.side_effect = ValueError("Invalid header value b'pub-key\\n'")

        send([queued()], opener)

        assert opener.open.call_count == 1
        assert "pub-key" not in caplog.text
        assert "ValueError" in caplog.text

    def test_the_key_is_masked_in_an_echoed_error_body(self, caplog):
        opener = MagicMock()
        opener.open.side_effect = http_error(BASE_URL, 401, "bad key pub-key")
        send([queued()], opener)
        assert "pub-key" not in caplog.text

    def test_each_rejected_event_is_logged_by_name(self, caplog):
        opener = MagicMock()
        opener.open.return_value = response(
            results("accepted", "rejected", errors={"unit_bucket": ["out of range"]})
        )
        batch = [
            serialize_event("experiment.exposure", exposure("ok")),
            serialize_event("experiment.exposure", exposure("bad")),
        ]

        send(batch, opener)

        (record,) = caplog.records
        assert record.levelno == logging.WARNING
        assert record.getMessage() == (
            f"experiment.exposure for {KEY!r} (call_id 'bad') was rejected: "
            '{"unit_bucket": ["out of range"]}'
        )

    @pytest.mark.parametrize("body", [b"", b"not json", b"[]", b'{"results": 5}'])
    def test_an_unreadable_result_never_raises(self, body):
        opener = MagicMock()
        opener.open.return_value = response(body)
        send([queued()], opener)


@pytest.fixture
def opener():
    with patch("coolhand.client._opener.open") as mock:
        mock.return_value = response()
        yield mock


def make_client(**config):
    settings = {
        "api_key": "pub-key",
        "base_url": BASE_URL,
        "silent": True,
        "auto_submit": True,
    }
    settings.update(config)
    return CoolhandClient(**settings)


def sent_events(opener):
    return [
        json.loads(call.args[0].data)["events"]
        for call in opener.call_args_list
        if call.args[0].full_url.endswith("/api/v2/experiment_events")
    ]


class TestClientDelivery:
    def test_events_are_delivered_by_the_worker_and_shutdown(self, opener):
        client = make_client()
        service = ExperimentEventService(client)

        service.register(registration())
        service.expose(exposure())
        service.ended(ended())
        client.shutdown()

        assert [e for batch in sent_events(opener) for e in batch] == [
            registration(),
            exposure(),
            ended(),
        ]
        assert client._queued_bytes == 0

    def test_events_queued_while_a_batch_is_in_flight_go_out_together(self, opener):
        started, release = threading.Event(), threading.Event()

        def slow(*_args, **_kwargs):
            started.set()
            release.wait(5)
            return response()

        opener.side_effect = slow
        client = make_client()
        service = ExperimentEventService(client)

        service.expose(exposure("first"))
        assert started.wait(5)
        for i in range(3):
            service.expose(exposure(f"later-{i}"))
        release.set()
        client.shutdown()

        assert [[e["call_id"] for e in batch] for batch in sent_events(opener)] == [
            ["first"],
            ["later-0", "later-1", "later-2"],
        ]

    def test_without_auto_submit_events_wait_for_flush(self, opener):
        client = make_client(auto_submit=False)
        ExperimentEventService(client).expose(exposure())
        assert list(client._experiment_events)
        assert sent_events(opener) == []

        client.flush()
        client.shutdown()
        assert len(sent_events(opener)) == 1

    def test_without_an_api_key_nothing_is_queued(self, opener):
        client = make_client(api_key=None)
        ExperimentEventService(client).expose(exposure())
        assert not client._experiment_events

    def test_never_raises_into_the_caller(self, opener):
        client = make_client(auto_submit=False)
        service = ExperimentEventService(client)
        with patch.object(
            module, "json", MagicMock(dumps=MagicMock(side_effect=RuntimeError))
        ):
            service.expose(exposure())
        service.expose("not an event")  # type: ignore[arg-type]
        service.register(exposure())  # type: ignore[arg-type]
        assert not client._experiment_events

    def test_a_full_queue_drops_new_events_and_warns_once_until_drained(
        self, opener, monkeypatch, caplog
    ):
        monkeypatch.setattr("coolhand.client.MAX_QUEUED_EVENTS", 2)
        client = make_client(auto_submit=False)
        service = ExperimentEventService(client)

        for i in range(4):
            service.expose(exposure(f"c{i}"))

        assert [json.loads(e.json)["call_id"] for e in client._experiment_events] == [
            "c0",
            "c1",
        ]
        assert caplog.text.count("Experiment event queue is full") == 1

        client.flush()
        client.shutdown()
        service.expose(exposure("c4"))
        service.expose(exposure("c5"))
        service.expose(exposure("c6"))
        assert caplog.text.count("Experiment event queue is full") == 2

    def test_the_shared_byte_budget_bounds_the_queue(self, opener):
        client = make_client(auto_submit=False, max_queued_bytes=1)
        service = ExperimentEventService(client)
        service.expose(exposure("a"))
        service.expose(exposure("b"))
        assert len(client._experiment_events) == 1
        assert client._queued_bytes == client._experiment_events[0].bytes

    def test_events_are_sent_even_when_the_drain_could_not_be_scheduled(self, opener):
        client = make_client(auto_submit=False)
        ExperimentEventService(client).expose(exposure())
        with patch.object(client._dispatch_queue, "put_nowait", side_effect=queue.Full):
            client.flush()
        assert client._experiment_drain_pending is False

        client.shutdown()
        assert len(sent_events(opener)) == 1

    def test_a_forked_child_drops_the_parents_events(self, opener, monkeypatch):
        client = make_client(auto_submit=False)
        ExperimentEventService(client).expose(exposure())
        monkeypatch.setattr(client, "_pid", -1)
        assert client._reset_after_fork() is True
        assert not client._experiment_events


class TestCoolhandEntryPoint:
    def test_experiments_is_reachable_from_coolhand(
        self, reset_global_instance, opener
    ):
        instance = Coolhand(api_key="pub-key", base_url=BASE_URL, silent=True)
        instance.stop_monitoring()

        instance.experiments.expose(exposure())
        instance.shutdown()

        assert sent_events(opener) == [[exposure()]]
