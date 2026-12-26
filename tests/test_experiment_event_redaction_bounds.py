"""Redaction of experiment events is bounded, so it cannot stall the caller's thread.

The timing tests use generous limits (the fix is orders of magnitude under them; the
unbounded code took seconds to minutes), so they stay stable on a slow CI machine.
"""

import base64
import json
import logging
import random
import re
import time
from unittest.mock import patch

import pytest

from coolhand import client as client_module
from coolhand import experiment_event_service as module
from coolhand.experiment_event_service import (
    MAX_EVENT_BYTES,
    MAX_PRE_REDACTION_BYTES,
    MAX_SCRUB_STRING_CHARS,
    serialize_event,
)

from .test_experiment_event_service import exposure, registration

REDACTED = "[REDACTED]"
TIME_LIMIT = 0.5


def timed(kind, event):
    started = time.perf_counter()
    result = serialize_event(kind, event)
    return result, time.perf_counter() - started


def wire(kind, event):
    return json.loads(serialize_event(kind, event).encoded)


def a_blob(size):
    return base64.b64encode(random.Random(7).randbytes(size * 3 // 4)).decode()


class TestNoStall:
    def test_a_one_megabyte_string_returns_quickly(self, caplog):
        with caplog.at_level(logging.WARNING):
            result, seconds = timed(
                "experiment.registered", registration(facts={"blob": a_blob(1 << 20)})
            )
        assert result is None
        assert seconds < TIME_LIMIT
        assert len(caplog.records) == 1

    def test_a_dense_key_run_returns_quickly(self):
        # "key-" * N was the worst case: about 100 microseconds per character.
        facts = {"note": "key-" * 16384}
        result, seconds = timed("experiment.registered", registration(facts=facts))
        assert seconds < TIME_LIMIT
        assert json.loads(result.encoded)["facts"] == facts  # nothing to mask

    def test_a_dense_key_run_with_a_separator_is_masked_quickly(self):
        facts = {"note": "key-" * 16384 + ": x"}
        result, seconds = timed("experiment.registered", registration(facts=facts))
        assert seconds < TIME_LIMIT
        assert json.loads(result.encoded)["facts"] == {"note": REDACTED}

    def test_many_medium_strings_are_bounded_in_total(self, caplog):
        # 5,000 x 10KB: past the pre-redaction bound, so dropped before any scrubbing.
        facts = {"notes": ["a: " + "key-" * 2500 for _ in range(5000)]}
        with caplog.at_level(logging.WARNING):
            result, seconds = timed("experiment.registered", registration(facts=facts))
        assert result is None
        assert seconds < 2.0  # serializing 50MB is most of it
        assert len(caplog.records) == 1

    def test_many_medium_strings_under_the_pre_redaction_bound(self):
        # ~600KB of dense, separator-bearing 10KB strings: the scanning budget runs out
        # and the event is dropped as over the limit, in bounded time.
        notes = ["key-:" * 2000 for _ in range(60)]
        result, seconds = timed("experiment.registered", registration(facts=notes))
        assert result is None
        assert seconds < 3.0

    def test_many_small_strings_returns_quickly(self):
        facts = {"notes": ["k=v"] * 100_000}
        _, seconds = timed("experiment.registered", registration(facts=facts))
        assert seconds < 2.0

    def test_a_huge_key_returns_quickly(self):
        facts = {"k" * 500_000: 1}
        _, seconds = timed("experiment.registered", registration(facts=facts))
        assert seconds < TIME_LIMIT


class TestPreRedactionSizeCheck:
    def test_over_the_bound_is_dropped_once_without_scrubbing(self, caplog):
        event = exposure(facts={"pad": "a" * (MAX_PRE_REDACTION_BYTES + 1)})
        with (
            patch("coolhand.client._scrub_secrets") as scrub,
            caplog.at_level(logging.WARNING),
        ):
            assert serialize_event("experiment.exposure", event) is None
        scrub.assert_not_called()
        assert len(caplog.records) == 1
        assert "128KB" in caplog.text
        assert "aaaa" not in caplog.text

    def test_under_the_bound_but_over_the_limit_is_still_dropped_after_redaction(
        self, caplog
    ):
        event = exposure(facts={"pad": "a" * (MAX_EVENT_BYTES + 1000)})
        with caplog.at_level(logging.WARNING):
            assert serialize_event("experiment.exposure", event) is None
        assert len(caplog.records) == 1
        assert "128KB" in caplog.text

    def test_redaction_growth_does_not_drop_an_event_that_fits(self):
        # `token=1` (7 bytes) becomes `token=[REDACTED]` (16): an event of 100KB as
        # sent is 230KB redacted, over the limit, so dropped there, not before; one
        # of 40KB as sent grows but fits.
        notes = ["token=1 " * 1000 for _ in range(5)]
        sent = len(json.dumps(notes))
        result = serialize_event("experiment.exposure", exposure(facts=notes))
        assert sent < MAX_EVENT_BYTES
        assert result is not None
        assert result.size > sent
        assert "token=1" not in result.encoded

    def test_never_raises(self):
        class Hostile:
            def __repr__(self):
                raise RuntimeError("no")

        for facts in ({"x": object()}, {"x": Hostile()}, {"x": "a" * 1_000_000}):
            assert serialize_event("experiment.exposure", exposure(facts=facts)) is None


class TestPerStringBound:
    def test_an_oversize_string_that_could_hold_a_secret_is_masked(self):
        secret = "token=sk-abcdefghijklmnop " + "x" * (MAX_SCRUB_STRING_CHARS + 1)
        sent = wire(
            "experiment.registered",
            registration(
                hypothesis={"text": "keep me"},
                facts={"long": secret, "short": "ok: fine", "n": 3},
            ),
        )
        assert sent["facts"] == {"long": REDACTED, "short": "ok: fine", "n": 3}
        assert sent["hypothesis"] == {"text": "keep me"}
        assert sent["experiment_key"] == registration()["experiment_key"]

    def test_the_bound_applies_to_strings_nested_anywhere(self):
        big = "a=" + "x" * MAX_SCRUB_STRING_CHARS
        facts = {"a": [{"b": [big, "fine"]}], "c": {"d": {"e": big}}}
        sent = wire("experiment.exposure", exposure(facts=facts))
        assert sent["facts"] == {
            "a": [{"b": [REDACTED, "fine"]}],
            "c": {"d": {"e": REDACTED}},
        }

    def test_the_bound_applies_to_unknown_top_level_fields(self):
        sent = wire(
            "experiment.exposure",
            {**exposure(), "extra": "a: " + "x" * MAX_SCRUB_STRING_CHARS},
        )
        assert sent["extra"] == REDACTED

    def test_a_string_at_the_bound_is_still_scanned(self):
        text = "password=hunter22 " + "x" * (MAX_SCRUB_STRING_CHARS - 18)
        assert len(text) == MAX_SCRUB_STRING_CHARS
        sent = wire("experiment.exposure", exposure(facts={"note": text}))
        assert "hunter22" not in sent["facts"]["note"]
        assert sent["facts"]["note"] != REDACTED

    def test_a_long_string_with_nothing_to_scrub_is_kept(self):
        # The scrubber would not change it, so masking it would only lose data.
        text = "plain words with no separator " * 2000
        assert len(text) > MAX_SCRUB_STRING_CHARS
        sent = wire("experiment.exposure", exposure(facts={"note": text}))
        assert sent["facts"]["note"] == text

    def test_masking_a_long_string_does_not_rescue_an_oversize_event(self, caplog):
        event = exposure(facts={"a": "k=" + "x" * (MAX_EVENT_BYTES + 100)})
        with caplog.at_level(logging.WARNING):
            assert serialize_event("experiment.exposure", event) is None
        assert len(caplog.records) == 1
        assert "128KB" in caplog.text

    def test_the_total_scanning_budget_masks_the_strings_past_it(self):
        each = "a: " + "x" * 9_000
        count = MAX_EVENT_BYTES // len(each)  # 14 fit; the rest are over budget
        facts = {"notes": [each] * (count + 3)}
        # Over the limit as sent, so dropped; a smaller event is untouched.
        assert serialize_event("experiment.exposure", exposure(facts=facts)) is None
        facts = {"notes": [each] * (count - 1)}
        sent = wire("experiment.exposure", exposure(facts=facts))
        assert sent["facts"] == facts


class TestNormalEventsAreUnchanged:
    @pytest.mark.parametrize(
        "facts",
        [
            {"note": "Cost per token: lower", "n": 2},
            {"settings": {"model": "gpt-5-mini", "max_tokens": 512}},
            {"text": "a" * 5000, "list": ["x: y"] * 200},
            {"url": "https://example.com/a?api_key=SECRETVALUE&x=1"},
            {"s": "Bearer abcdefghijklmnop1234567890 and password=hunter22"},
        ],
    )
    def test_matches_the_unbounded_redaction(self, facts):
        event = exposure(facts=facts)
        encoded = json.dumps(event, separators=(",", ":"))
        with patch.object(module, "MAX_SCRUB_STRING_CHARS", 10**9):
            with patch.object(module, "MAX_SCRUB_TOTAL_CHARS", 10**9):
                unbounded = module._redact_event(encoded, event)
        assert serialize_event("experiment.exposure", event).encoded == unbounded


class TestScrubberSpeedupsKeepBehavior:
    """`_may_hold_secret` and the pair-regex lookahead are speed-only changes."""

    ATOMS = [
        "key", "token", "secret", "password", "signature", "jwt", "a", "B", "-", "_",
        "1", " ", "=", ":", "'", '"', "&", "sk-", "Bearer ", "basic ", "x" * 30,
        "y" * 70, "http://h/p?token=", "max_tokens", "\n", "}", "K", "\u017f",
        "header value ", "Illegal ",
    ]  # fmt: skip

    def texts(self, count=20_000):
        rng = random.Random(3)
        for _ in range(count):
            yield "".join(rng.choice(self.ATOMS) for _ in range(rng.randint(1, 30)))

    @pytest.mark.parametrize("prose", [True, False])
    def test_a_text_that_cannot_hold_a_secret_is_returned_as_is(self, prose):
        checked = 0
        for text in self.texts():
            if client_module._may_hold_secret(text, prose=prose):
                continue
            checked += 1
            # With the early return switched off, the patterns still change nothing.
            with patch.object(client_module, "_may_hold_secret", return_value=True):
                assert client_module._scrub_secrets(text, prose=prose) == text
        assert checked > 100

    def test_the_pair_pattern_matches_what_it_did_without_the_lookahead(self):
        pattern = client_module._ERROR_PAIR_RE.pattern
        lookahead = pattern[: pattern.index("(?P<name>")]
        assert lookahead.startswith("(?=")
        old = re.compile(pattern[len(lookahead) :], re.IGNORECASE)
        new = client_module._ERROR_PAIR_RE
        for text in self.texts(4000):
            assert old.sub("<\\g<0>>", text) == new.sub("<\\g<0>>", text), text
        for before in (0, 1, 63, 64, 65, 128, 137, 138):
            for after in (0, 1, 64, 65, 70):
                for word in ("key", "signature", "jwt"):
                    for tail in ("=v", ":v", "'=v", '" : v', " v"):
                        text = "a" * before + word + "b" * after + tail
                        assert old.sub("<\\g<0>>", text) == new.sub("<\\g<0>>", text)

    def test_error_scrubbing_is_unchanged(self):
        message = (
            "failed: api_key=sk-abcdefghijklmnop Bearer abcdefghijklmnop "
            "https://u:p@h/x?token=T max_tokens=100"
        )
        out = client_module._sanitize_error(message)
        assert "abcdefghijklmnop" not in out
        assert "u:p" not in out
        assert "max_tokens=100" in out
