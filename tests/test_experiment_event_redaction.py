"""Secrets in the free-form parts of experiment events are masked before queueing."""

import json
import logging
from unittest.mock import patch

import pytest

from coolhand import experiment_event_service as module
from coolhand.experiment_event_service import MAX_EVENT_BYTES, serialize_event

from .test_experiment_event_service import ended, exposure, registration

REDACTED = "[REDACTED]"
BEARER = "Bearer abcdefghijklmnop1234567890"


def wire(kind, event):
    return json.loads(serialize_event(kind, event).encoded)


class TestSettings:
    def test_masks_credentials_and_keeps_benign_settings(self):
        settings = {
            "model": "gpt-5-mini",
            "temperature": 0.2,
            "max_tokens": 512,
            "max_output_tokens": 1024,
            "api_key": "sk-live-abcdefghijklmnop",
            "client_secret": "shhh",
            "password": "hunter2",
            "authorization": BEARER,
            "stop": ["END"],
            "stream": False,
            "seed": None,
        }
        sent = wire(
            "experiment.registered",
            registration(challenger={"changed": ["model"], "settings": settings}),
        )
        assert sent["challenger"]["settings"] == {
            **settings,
            "api_key": REDACTED,
            "client_secret": REDACTED,
            "password": REDACTED,
            "authorization": REDACTED,
        }
        assert sent["challenger"]["changed"] == ["model"]

    def test_masks_nested_dicts_lists_and_headers(self):
        settings = {
            "client": {
                "retries": 3,
                "auth": [{"access_token": "tok-123", "scope": "read"}],
                "headers": {
                    "X-Custom-Auth": "opaque-credential",
                    "Content-Type": "application/json",
                },
            },
            "api_keys": ["a", "b"],
            "tokens": ["one", "two"],
        }
        sent = wire(
            "experiment.registered",
            registration(challenger={"settings": settings}),
        )["challenger"]["settings"]
        assert sent["client"]["retries"] == 3
        assert sent["client"]["auth"] == [{"access_token": REDACTED, "scope": "read"}]
        assert sent["client"]["headers"] == {
            "X-Custom-Auth": REDACTED,
            "Content-Type": "application/json",
        }
        assert sent["api_keys"] == REDACTED
        assert sent["tokens"] == ["one", "two"]

    def test_scrubs_strings(self):
        settings = {
            "base_url": "https://api.example.com/v1?api_key=SECRETVALUE&model=x",
            "proxy": "https://user:pw@proxy.example.com/",
            "note": f"call with {BEARER} now",
            "key_hint": "sk-abcdefghijklmnop",
            "plain": "a perfectly ordinary sentence",
        }
        sent = wire(
            "experiment.registered", registration(challenger={"settings": settings})
        )["challenger"]["settings"]
        assert "SECRETVALUE" not in sent["base_url"]
        assert "model=x" in sent["base_url"]
        assert "pw" not in sent["proxy"]
        assert "abcdefghijklmnop" not in sent["note"]
        assert sent["key_hint"] == REDACTED
        assert sent["plain"] == "a perfectly ordinary sentence"

    def test_hypothesis_and_name_are_scrubbed(self):
        sent = wire(
            "experiment.registered",
            registration(
                name="try api_key=SECRETVALUE",
                hypothesis={"text": f"works with {BEARER}", "holds": ["quality"]},
            ),
        )
        assert "SECRETVALUE" not in sent["name"]
        assert "abcdefghijklmnop" not in sent["hypothesis"]["text"]
        assert sent["hypothesis"]["holds"] == ["quality"]


class TestFacts:
    def test_masks_secrets_in_facts(self):
        facts = {
            "latency_ms": 412,
            "model": "haiku",
            "token": "abc",
            "request": {"url": "https://x.test/a?token=ZZZ&page=2", "attempts": [1, 2]},
            "trace": [f"Authorization: {BEARER}", "ok"],
        }
        sent = wire("experiment.exposure", exposure(facts=facts))["facts"]
        assert sent["latency_ms"] == 412
        assert sent["model"] == "haiku"
        assert sent["token"] == REDACTED
        assert "ZZZ" not in sent["request"]["url"]
        assert "page=2" in sent["request"]["url"]
        assert sent["request"]["attempts"] == [1, 2]
        assert "abcdefghijklmnop" not in json.dumps(sent["trace"])
        assert sent["trace"][1] == "ok"


class TestStructureUntouched:
    def test_structural_fields_are_not_altered(self):
        event = exposure(
            experiment_key="team/api_key=checkout",
            fingerprint="sk-abcdefghijklmnop",
            call_id="token=abc123",
            arm="secret",
            request_ids=["password=1", "req-2"],
            accepted_request_id="req-2",
            facts={"k": 1},
        )
        sent = wire("experiment.exposure", event)
        for key, value in event.items():
            if key != "facts":
                assert sent[key] == value

    def test_registered_keeps_shape(self):
        event = registration(
            window={"starts_at": None, "ends_at": "2026-12-21T00:00:00Z"},
            workload="wl_api_key",
            squawk_on_end=True,
            squishling_version="1.2.3",
            unit={"kind": "call", "name": "ticket"},
        )
        assert wire("experiment.registered", event) == event

    def test_events_without_secrets_serialize_identically(self):
        for kind, event in (
            ("experiment.registered", registration()),
            ("experiment.exposure", exposure(facts={"a": [1, {"b": "c"}]})),
            ("experiment.ended", ended()),
        ):
            assert serialize_event(kind, event).encoded == json.dumps(
                event, separators=(",", ":")
            )

    def test_callers_event_is_not_mutated(self):
        event = exposure(facts={"api_key": "sk-abcdefghijklmnop"})
        serialize_event("experiment.exposure", event)
        assert event["facts"] == {"api_key": "sk-abcdefghijklmnop"}


class TestFailClosed:
    def test_too_deep_event_is_dropped_with_one_warning(self, caplog):
        deep = current = {}
        for _ in range(150):
            current["n"] = {}
            current = current["n"]
        with caplog.at_level(logging.WARNING):
            assert serialize_event("experiment.exposure", exposure(facts=deep)) is None
        assert [r.levelno for r in caplog.records] == [logging.WARNING]
        assert "could not be redacted" in caplog.text

    def test_redaction_error_drops_without_raising_or_quoting(self, caplog):
        with (
            patch(
                "coolhand.client._scrub_secrets",
                side_effect=RuntimeError("boom sk-abcdefghijklmnop"),
            ),
            caplog.at_level(logging.WARNING),
        ):
            result = serialize_event(
                "experiment.exposure", exposure(facts={"note": "hello"})
            )
        assert result is None
        assert len(caplog.records) == 1
        assert "RuntimeError" in caplog.text
        assert "abcdefghijklmnop" not in caplog.text

    def test_cyclic_event_is_dropped(self):
        facts = {}
        facts["self"] = facts
        assert serialize_event("experiment.exposure", exposure(facts=facts)) is None

    def test_unexpected_redaction_error_drops_event(self):
        with patch.object(module, "_redact_event", side_effect=RuntimeError):
            assert serialize_event("experiment.ended", ended()) is None


class TestSizeCap:
    def test_size_is_measured_after_redaction(self):
        secret = "x" * (MAX_EVENT_BYTES + 1000)
        event = exposure(facts={"api_key": secret})
        queued = serialize_event("experiment.exposure", event)
        assert queued is not None
        assert queued.size == len(queued.encoded) < MAX_EVENT_BYTES
        assert secret not in queued.encoded

    def test_oversize_after_redaction_is_still_dropped(self, caplog):
        event = exposure(facts={"api_key": "k", "pad": "a" * (MAX_EVENT_BYTES + 10)})
        with caplog.at_level(logging.WARNING):
            assert serialize_event("experiment.exposure", event) is None
        assert "128KB" in caplog.text


@pytest.mark.parametrize("kind", ["experiment.registered", "experiment.exposure"])
def test_unknown_top_level_fields_are_treated_as_free_form(kind):
    base = registration() if kind == "experiment.registered" else exposure()
    sent = wire(kind, {**base, "extra": {"api_key": "sk-abcdefghijklmnop"}})
    assert sent["extra"] == {"api_key": REDACTED}


class TestProseIsNotOverMasked:
    """Free-form event text keeps ordinary sentences; credentials are still masked."""

    @pytest.mark.parametrize(
        "text",
        [
            "Cost per token: lower",
            "The key: a shorter prompt",
            "A basic instructions prompt lowers cost",
            "Basic prompt engineering beats tokenizer tweaks",
        ],
    )
    def test_ordinary_sentences_are_unchanged(self, text):
        from coolhand.experiment_event_service import _redact_open_ended

        assert _redact_open_ended(text) == text

    @pytest.mark.parametrize(
        "text",
        [
            "Bearer abcdefgh12345678",
            "api_key=SECRETVALUE1",
            "api_key: SECRETVALUE1",
            "password: hunter22",
            '"token": "SECRETVALUE1"',
            "sk-abcdefghijklmnop",
            "see https://h.example/x?api_key=SECRETVALUE1",
        ],
    )
    def test_credential_shapes_are_still_masked(self, text):
        from coolhand.experiment_event_service import _redact_open_ended

        assert "SECRETVALUE1" not in _redact_open_ended(text)
        assert "hunter22" not in _redact_open_ended(text)
        assert "abcdefgh12345678" not in _redact_open_ended(text)
        assert "abcdefghijklmnop" not in _redact_open_ended(text)

    @pytest.mark.parametrize(
        "name", ["top_keywords", "monkey", "tokenizer", "disaster", "max_tokens"]
    )
    def test_names_that_merely_contain_a_credential_word_are_kept(self, name):
        from coolhand.experiment_event_service import _redact_open_ended

        assert _redact_open_ended({name: "value"}) == {name: "value"}

    @pytest.mark.parametrize(
        "name",
        [
            "api_key",
            "apiKey",
            "clientSecret",
            "access_token",
            "client-secret",
            "password",
            "connection_string",
            "primary_key",
        ],
    )
    def test_credential_named_fields_are_masked(self, name):
        from coolhand.experiment_event_service import _redact_open_ended

        assert _redact_open_ended({name: "value"}) == {name: "[REDACTED]"}
