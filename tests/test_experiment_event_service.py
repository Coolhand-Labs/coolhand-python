"""Tests for the experiment event service (`Coolhand.experiments`) and its delivery."""

import http.client
import json
import logging
import queue
import threading
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch
from urllib.error import URLError

import pytest

from coolhand import Coolhand, CoolhandClient
from coolhand import experiment_event_service as module
from coolhand.experiment_event_service import (
    MAX_BATCH_BYTES,
    MAX_EVENT_BYTES,
    MAX_EVENTS_PER_BATCH,
    MAX_REGISTRATIONS_AND_ENDINGS_PER_BATCH,
    ExperimentEventService,
    PendingEvents,
    QueuedEvent,
    send_batch,
    serialize_event,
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


def queued(capped=False, size=10, name="e"):
    return QueuedEvent(encoded=json.dumps({"name": name}), size=size, capped=capped)


def padded_exposure(size, pad="a", call_id="call-1"):
    """An exposure whose `facts.pad` repeats `pad` to make its serialized size `size`.

    `pad` must serialize to a fixed width that divides the padding needed.
    """
    width = len(json.dumps(pad)) - 2
    base = serialize_event("experiment.exposure", exposure(call_id, facts={"pad": ""}))
    count, remainder = divmod(size - base.size, width)
    assert remainder == 0
    return exposure(call_id, facts={"pad": pad * count})


def name_of(event):
    return json.loads(event.encoded)["name"]


def pending_of(events):
    pending = PendingEvents()
    for event in events:
        pending.append(event)
    return pending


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
        assert json.loads(result.encoded) == event
        assert result.size == len(result.encoded.encode("utf-8"))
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
        assert json.loads(result.encoded)["arm"] == "challenger"

    def test_datetimes_are_sent_as_iso8601_utc(self):
        when = datetime(2026, 12, 2, 10, 30, tzinfo=timezone.utc)
        result = serialize_event("experiment.exposure", exposure(occurred_at=when))
        assert json.loads(result.encoded)["occurred_at"] == "2026-12-02T10:30:00Z"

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
        # Control characters, which the server strips, so only the 10MB limit applies.
        event = exposure(facts={"x": "\x00" * (MAX_BATCH_BYTES // 6)})
        assert serialize_event("experiment.exposure", event) is None
        assert "10MB" in caplog.text
        assert "128KB" not in caplog.text

    def test_event_at_the_per_event_limit_is_queued(self, caplog):
        event = padded_exposure(MAX_EVENT_BYTES)
        assert serialize_event("experiment.exposure", event).size == MAX_EVENT_BYTES
        assert caplog.records == []

    def test_event_one_byte_over_the_per_event_limit_is_dropped(self, caplog):
        event = padded_exposure(MAX_EVENT_BYTES + 1, call_id="call-pub-key")
        with caplog.at_level(logging.WARNING):
            assert (
                serialize_event("experiment.exposure", event, api_key="pub-key") is None
            )
        assert caplog.messages == [
            f"Dropped experiment.exposure for {KEY!r} (call_id 'call-[REDACTED]'): "
            "larger than the server's 128KB per-event limit"
        ]

    @pytest.mark.parametrize(
        "pad,server_width",
        [
            ("\x00", 0),  # control characters are stripped before measuring
            ("\x0c", 0),
            ("\u00e9", 2),  # non-ASCII is measured raw, not as a \u escape
            ("\u4e2d", 3),
            ("\U0001f600", 4),
            ("\ud800", 0),  # a lone surrogate has no UTF-8 form
        ],
    )
    def test_the_limit_is_measured_as_the_server_measures(self, pad, server_width):
        # Over the limit as sent, under it as the server measures, so it is kept.
        count = MAX_EVENT_BYTES // max(server_width, 1) - 1000
        base = serialize_event("experiment.exposure", exposure(facts={"pad": ""}))
        result = serialize_event(
            "experiment.exposure", exposure(facts={"pad": pad * count})
        )
        assert result.size > MAX_EVENT_BYTES
        assert module._server_event_bytes(result.encoded) == (
            base.size + count * server_width
        )

    def test_nulls_in_arrays_are_not_counted(self):
        # Rails drops them when it parses the request.
        nulls = [None] * (MAX_EVENT_BYTES // 5)
        base = serialize_event("experiment.exposure", exposure(facts={"x": []}))
        result = serialize_event("experiment.exposure", exposure(facts={"x": nulls}))
        assert result.size > MAX_EVENT_BYTES
        assert module._server_event_bytes(result.encoded) == base.size

    def test_control_characters_in_keys_are_not_counted(self):
        base = serialize_event("experiment.exposure", exposure(facts={"k": 1}))
        key = "k" + "\x00" * 30_000
        result = serialize_event("experiment.exposure", exposure(facts={key: 1}))
        assert result.size > MAX_EVENT_BYTES
        assert module._server_event_bytes(result.encoded) == base.size

    def test_keys_that_stripping_merges_are_counted_once(self):
        base = serialize_event("experiment.exposure", exposure(facts={"k": 2}))
        facts = {"k": 1, "k" + "\x00" * 30_000: 2}
        result = serialize_event("experiment.exposure", exposure(facts=facts))
        assert module._server_event_bytes(result.encoded) == base.size

    @pytest.mark.parametrize(
        "facts",
        [{"x": [1e15] * 7000}, {f"k{i}": -1e15 for i in range(7000)}],
        ids=["in a list", "negative, as dict values"],
    )
    def test_floats_are_not_counted_longer_than_rails_writes_them(self, facts):
        # Rails writes 1e15 as `1e+15`, Python as `1000000000000000.0`.
        event = exposure(facts=facts)
        result = serialize_event("experiment.exposure", event)
        assert result is not None
        assert result.size > MAX_EVENT_BYTES

    @pytest.mark.parametrize(
        "text,width",
        [
            ("1000000000000000.0", 1),
            ("1.234e+15", 4),
            ("-0.5", 2),
            ("0.0", 1),
            ("1e-05", 1),
            ("123456789012345.6", 16),
        ],
    )
    def test_a_float_counts_its_significant_digits_and_sign(self, text, width):
        assert len(json.dumps(module._float_lower_bound(text))) == width

    def test_an_event_too_deep_to_measure_is_counted_as_sent(self, monkeypatch):
        monkeypatch.setattr(
            module, "_as_the_server_parses", MagicMock(side_effect=RecursionError)
        )
        # Under the limit as the server measures it, were it measured.
        event = exposure(facts={"pad": "\x00" * 30_000})
        assert serialize_event("experiment.exposure", event) is None

    @pytest.mark.parametrize("extra,queued", [(0, True), (1, False)])
    def test_the_boundary_is_exact_as_the_server_measures(self, extra, queued):
        # Over the limit as sent either way; the stripped NULs decide nothing.
        base = serialize_event("experiment.exposure", exposure(facts={"pad": ""}))
        ascii_pad = "a" * (MAX_EVENT_BYTES - base.size + extra)
        event = exposure(facts={"pad": ascii_pad + "\x00" * 1000})
        result = serialize_event("experiment.exposure", event)
        assert (result is not None) is queued

    def test_keys_written_twice_are_counted_once(self):
        # json.dumps writes both `1` and `"1"` as "1"; Rails keeps the last.
        event = exposure(facts={1: "a" * MAX_EVENT_BYTES, "1": "b"})
        result = serialize_event("experiment.exposure", event)
        assert result is not None
        assert result.size > MAX_EVENT_BYTES

    def test_escapes_and_nulls_the_server_keeps_skip_the_walk(self, monkeypatch):
        walk = MagicMock(side_effect=AssertionError("walked"))
        monkeypatch.setattr(module, "_as_the_server_parses", walk)
        event = exposure(error_message=None, facts={"pad": '\n\t"\\' * 40_000})
        encoded = json.dumps(event, separators=(",", ":"))
        assert module._server_event_bytes(encoded) == len(encoded)

    def test_events_are_serialized_compactly(self):
        # The server measures compact JSON; spaces here would count against the limit.
        encoded = serialize_event("experiment.exposure", exposure()).encoded
        assert encoded == json.dumps(exposure(), separators=(",", ":"))

    def test_labels_name_the_event_not_its_index(self):
        assert serialize_event("experiment.exposure", exposure()).label == (
            f"experiment.exposure for {KEY!r} (call_id 'call-1')"
        )
        assert serialize_event("experiment.ended", ended()).label == (
            f"experiment.ended for {KEY!r} (fingerprint '3f9a1c2b4d5e')"
        )


class TestTakeBatch:
    def test_at_most_500_events_per_request(self):
        pending = pending_of(queued() for _ in range(MAX_EVENTS_PER_BATCH + 1))
        assert len(pending.take_batch()) == MAX_EVENTS_PER_BATCH
        assert len(pending) == 1

    def test_registrations_and_endings_past_50_wait_in_order(self):
        capped = [queued(capped=True, name=f"r{i}") for i in range(52)]
        exposures = [queued(name=f"x{i}") for i in range(3)]
        pending = pending_of([*capped, *exposures])

        batch = pending.take_batch()

        assert [name_of(e) for e in batch] == [
            *(f"r{i}" for i in range(50)),
            "x0",
            "x1",
            "x2",
        ]
        assert [name_of(e) for e in pending.take_batch()] == ["r50", "r51"]

    def test_body_stays_under_the_byte_limit(self):
        half = MAX_BATCH_BYTES // 2
        pending = pending_of([queued(size=half), queued(size=half), queued(size=1)])
        assert len(pending.take_batch()) == 1
        assert len(pending) == 2

    def test_held_registrations_keep_their_place_among_exposures(self):
        pending = pending_of(
            [
                queued(name="x0"),
                *(queued(capped=True, name=f"r{i}") for i in range(52)),
                queued(name="x1"),
                queued(capped=True, name="r52"),
                queued(name="x2"),
            ]
        )

        batch = pending.take_batch()

        assert [name_of(e) for e in batch] == [
            "x0",
            *(f"r{i}" for i in range(50)),
            "x1",
            "x2",
        ]
        assert [name_of(e) for e in pending.take_batch()] == ["r50", "r51", "r52"]

    def test_held_registrations_are_not_scanned(self):
        held = 10_000
        pending = pending_of(
            [
                *(queued(capped=True) for _ in range(held)),
                *(queued(name="x") for _ in range(3)),
            ]
        )
        with patch.object(
            PendingEvents, "_next", autospec=True, side_effect=PendingEvents._next
        ) as step:
            batch = pending.take_batch()

        assert len(batch) == MAX_REGISTRATIONS_AND_ENDINGS_PER_BATCH + 3
        assert step.call_count == len(batch) + 1
        assert len(pending) == held - MAX_REGISTRATIONS_AND_ENDINGS_PER_BATCH

    def test_a_batch_keeps_the_order_queued(self):
        names = ["x0", "r0", "x1", "r1", "r2", "x2"]
        pending = pending_of(queued(capped=name[0] == "r", name=name) for name in names)
        assert len(pending) == 6
        assert [name_of(e) for e in pending.take_batch()] == names
        assert len(pending) == 0

    def test_empty_queue_is_an_empty_batch(self):
        assert PendingEvents().take_batch() == []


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
            http.client.IncompleteRead(b""),
            http.client.BadStatusLine(""),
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

    def test_a_batch_whose_response_breaks_twice_is_dropped_and_logged(self, caplog):
        opener = MagicMock()
        opener.open.side_effect = http.client.BadStatusLine("garbled")

        send([queued()], opener)

        assert opener.open.call_count == 2
        (record,) = caplog.records
        assert record.levelno == logging.ERROR
        assert record.getMessage().startswith("Dropped 1 experiment event(s): ")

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

    def test_the_key_is_masked_in_a_rejected_events_label(self, caplog):
        opener = MagicMock()
        opener.open.return_value = response(results("rejected"))

        send([serialize_event("experiment.exposure", exposure("pub-key"))], opener)

        (record,) = caplog.records
        assert "pub-key" not in record.getMessage()
        assert "(call_id '[REDACTED]')" in record.getMessage()

    @pytest.mark.parametrize("body", [b"", b"not json", b"[]"])
    def test_an_unreadable_result_is_warned_about(self, body, caplog):
        opener = MagicMock()
        opener.open.return_value = response(body)
        send([queued()], opener)

        (record,) = caplog.records
        assert record.levelno == logging.WARNING
        assert record.getMessage().startswith(
            "Sent 1 experiment event(s) but could not read the results"
        )

    def test_results_that_are_not_a_list_are_ignored(self, caplog):
        opener = MagicMock()
        opener.open.return_value = response(b'{"results": 5}')
        send([queued()], opener)

        assert caplog.records == []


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

    def test_a_log_queued_during_a_drain_goes_before_the_next_batch(self, opener):
        started, release = threading.Event(), threading.Event()
        urls = []

        def record(request, **_kwargs):
            urls.append(request.full_url.removeprefix(BASE_URL))
            if len(urls) == 1:
                started.set()
                release.wait(5)
            return response()

        opener.side_effect = record
        client = make_client(auto_submit=False)
        service = ExperimentEventService(client)
        for i in range(MAX_EVENTS_PER_BATCH + 1):
            service.expose(exposure(f"c{i}"))

        client.flush()
        assert started.wait(5)
        client.log_interaction(
            {"method": "POST", "url": "https://api.openai.com/v1/x", "body": "{}"},
            {"status_code": 200, "body": "{}"},
        )
        client.flush()
        release.set()
        client.shutdown()

        assert urls == [
            "/api/v2/experiment_events",
            "/api/v2/llm_request_logs",
            "/api/v2/experiment_events",
        ]
        assert [len(batch) for batch in sent_events(opener)] == [
            MAX_EVENTS_PER_BATCH,
            1,
        ]

    def test_without_auto_submit_events_wait_for_flush(self, opener):
        client = make_client(auto_submit=False)
        ExperimentEventService(client).expose(exposure())
        assert len(client._experiment_events) == 1
        assert sent_events(opener) == []

        client.flush()
        client.shutdown()
        assert len(sent_events(opener)) == 1

    def test_an_oversized_event_is_dropped_and_the_rest_of_the_batch_sent(
        self, opener, caplog
    ):
        client = make_client(auto_submit=False)
        service = ExperimentEventService(client)
        at_limit = padded_exposure(MAX_EVENT_BYTES, call_id="at-limit")
        too_big = padded_exposure(MAX_EVENT_BYTES + 1, call_id="pub-key-call")

        with caplog.at_level(logging.WARNING):
            service.register(registration())
            service.expose(too_big)
            service.expose(at_limit)
            service.ended(ended())
            client.flush()
            client.shutdown()

        assert sent_events(opener) == [[registration(), at_limit, ended()]]
        assert [r.getMessage() for r in caplog.records] == [
            f"Dropped experiment.exposure for {KEY!r} (call_id '[REDACTED]-call'): "
            "larger than the server's 128KB per-event limit"
        ]
        assert client._queued_bytes == 0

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

        assert len(client._experiment_events) == 2
        assert caplog.text.count("Experiment event queue is full") == 1

        client.flush()
        client.shutdown()
        assert [[e["call_id"] for e in batch] for batch in sent_events(opener)] == [
            ["c0", "c1"]
        ]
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
        (event,) = client._experiment_events.take_batch()
        assert client._queued_bytes == event.size

    def test_queued_events_count_against_flushed_interactions(self, opener):
        client = make_client(auto_submit=False, max_queued_bytes=1)
        ExperimentEventService(client).expose(exposure())
        event_bytes = client._queued_bytes
        client.log_interaction(
            {"method": "POST", "url": "https://api.openai.com/v1/x", "body": "{}"},
            {"status_code": 200, "body": "{}"},
        )
        # No worker runs, so nothing drains the events before the interaction.
        with patch.object(client, "_ensure_worker_locked", return_value=True):
            assert client.flush() is False

        assert client.get_stats()["logging"]["dropped_count"] == 1
        assert len(client._experiment_events) == 1
        assert client._queued_bytes == event_bytes
        client.shutdown()

    def test_interactions_awaiting_delivery_count_against_new_events(self, opener):
        client = make_client(auto_submit=False, max_queued_bytes=1)
        client.log_interaction(
            {"method": "POST", "url": "https://api.openai.com/v1/x", "body": "{}"},
            {"status_code": 200, "body": "{}"},
        )
        # No worker runs, so the interaction stays on the dispatch queue.
        with patch.object(client, "_ensure_worker_locked", return_value=True):
            assert client.flush() is True
        interaction_bytes = client._queued_bytes
        assert interaction_bytes > 0

        ExperimentEventService(client).expose(exposure())

        assert len(client._experiment_events) == 0
        # Experiment events are never counted in dropped_count.
        assert client.get_stats()["logging"]["dropped_count"] == 0
        assert client._queued_bytes == interaction_bytes
        client.shutdown()

    def test_a_drain_that_could_not_be_scheduled_is_retried_on_the_next_flush(
        self, opener
    ):
        client = make_client(auto_submit=False)
        ExperimentEventService(client).expose(exposure())
        with patch.object(client._dispatch_queue, "put_nowait", side_effect=queue.Full):
            client.flush()
        assert client._experiment_drain_pending is False

        client.shutdown()
        assert len(sent_events(opener)) == 1

    def test_the_worker_sends_every_unscheduled_event_at_shutdown(self, opener):
        client = make_client(auto_submit=False)
        service = ExperimentEventService(client)
        for i in range(MAX_EVENTS_PER_BATCH + 1):
            service.expose(exposure(f"c{i}"))
        assert client._ensure_worker() is True

        with patch.object(client, "_schedule_experiment_drain"):
            client.shutdown()

        assert [len(batch) for batch in sent_events(opener)] == [
            MAX_EVENTS_PER_BATCH,
            1,
        ]
        assert not client._experiment_events
        assert client._queued_bytes == 0

    def test_pending_delivery_leaves_out_the_drain_marker(self, opener):
        client = make_client(auto_submit=False)
        ExperimentEventService(client).expose(exposure())
        # No worker runs, so the drain marker stays on the dispatch queue.
        with patch.object(client, "_ensure_worker_locked", return_value=True):
            client.flush()
        assert client._dispatch_queue.qsize() == 1
        assert client.get_stats()["logging"]["pending_delivery"] == 0

        client._dispatch_queue.put_nowait({"_weight": 0})
        assert client.get_stats()["logging"]["pending_delivery"] == 1

        client.shutdown()
        assert client.get_stats()["logging"]["pending_delivery"] == 0
        assert len(sent_events(opener)) == 1

    def test_the_shutdown_drain_leaves_a_scheduled_marker_pending(self, opener):
        client = make_client(auto_submit=False)
        service = ExperimentEventService(client)
        service.expose(exposure("a"))
        # No worker runs, so the drain marker stays on the dispatch queue.
        with patch.object(client, "_ensure_worker_locked", return_value=True):
            client.flush()
        assert client._experiment_drain_pending is True

        client._deliver_experiment_events(drain_all=True)
        assert client._experiment_drain_pending is True

        service.expose(exposure("b"))
        with patch.object(client, "_ensure_worker_locked", return_value=True):
            client.flush()
        assert client._dispatch_queue.qsize() == 1

        client.shutdown()
        assert [[e["call_id"] for e in batch] for batch in sent_events(opener)] == [
            ["a"],
            ["b"],
        ]
        assert client._experiment_drain_pending is False

    def test_an_unexpected_drain_error_is_logged_and_frees_the_queue(
        self, opener, caplog
    ):
        client = make_client(auto_submit=False)
        service = ExperimentEventService(client)
        service.expose(exposure("lost"))
        client._experiment_drain_pending = True
        with patch("coolhand.client.send_batch", side_effect=RuntimeError("boom")):
            client._deliver_experiment_events()

        assert "Unexpected error delivering experiment events" in caplog.text
        assert client._queued_bytes == 0
        assert client._experiment_drain_pending is False

        service.expose(exposure("next"))
        # No worker runs, so the drain marker stays on the dispatch queue.
        with patch.object(client, "_ensure_worker_locked", return_value=True):
            client.flush()
        assert client._dispatch_queue.qsize() == 1

        client.shutdown()
        assert [[e["call_id"] for e in batch] for batch in sent_events(opener)] == [
            ["next"]
        ]

    def test_a_forked_child_drops_the_parents_events(self, opener, monkeypatch):
        client = make_client(auto_submit=False)
        ExperimentEventService(client).expose(exposure())
        client._queued_bytes = 1234
        client._experiment_drain_pending = True
        client._experiment_drain_queued = True
        monkeypatch.setattr(client, "_pid", -1)
        assert client._reset_after_fork() is True
        assert not client._experiment_events
        assert client._queued_bytes == 0
        assert client._experiment_drain_pending is False
        assert client._experiment_drain_queued is False


class TestCoolhandEntryPoint:
    def test_experiments_is_reachable_from_coolhand(
        self, reset_global_instance, opener
    ):
        instance = Coolhand(api_key="pub-key", base_url=BASE_URL, silent=True)
        instance.stop_monitoring()

        instance.experiments.expose(exposure())
        instance.shutdown()

        assert sent_events(opener) == [[exposure()]]
