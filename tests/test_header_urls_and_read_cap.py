"""URL-valued header redaction and the cap on REST response reads."""

import json
import logging
import time
from email.message import Message
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

import pytest

from coolhand import _read_service
from coolhand._read_service import (
    CoolhandAPIError,
    _error_body,
    _read_capped,
    _send_json,
)
from coolhand.client import _mask_value, _sanitize_headers
from coolhand.experiment_event_service import send_batch
from coolhand.feedback_link_service import FeedbackLinkService
from coolhand.feedback_service import FeedbackService
from coolhand.model_catalog import ModelCatalog
from coolhand.template_service import TemplateService

from .fake_transport import BASE_URL, FakeOpener, FakeResponse, build_service

KEY = "test-private-key"


# ---------------------------------------------------------------- header URLs


class TestUrlValuedHeaders:
    @pytest.mark.parametrize(
        "name,value,expected",
        [
            (
                "Location",
                "https://h.example/cb?api_key=SECRET&page=2",
                "https://h.example/cb?api_key=%5BREDACTED%5D&page=2",
            ),
            (
                "Content-Location",
                "https://h.example/x?token=SECRET",
                "https://h.example/x?token=%5BREDACTED%5D",
            ),
            (
                "Referer",
                "https://user:pw@h.example/p?access_token=SECRET",
                "https://h.example/p?access_token=%5BREDACTED%5D",
            ),
            (
                "Location",
                "https://h.example/cb#access_token=SECRET",
                "https://h.example/cb",
            ),
            ("X-Forwarded-Url", "http://h.example/a?password=SECRET", None),
            ("Origin", "https://h.example/?secret=SECRET", None),
        ],
    )
    def test_plain_url_credentials_are_redacted(self, name, value, expected):
        result = _sanitize_headers({name: value})[name]

        assert "SECRET" not in result
        assert "pw@" not in result
        if expected is not None:
            assert result == expected

    def test_link_header_with_several_entries(self):
        value = (
            '<https://h.example/x?token=S1>; rel="next", '
            '<https://h.example/y?page=3&api_key=S2>; rel="last", '
            '</rel?apikey=S3>; rel="prev"'
        )

        result = _sanitize_headers({"Link": value})["Link"]

        assert "S1" not in result and "S2" not in result and "S3" not in result
        assert 'rel="next"' in result and 'rel="last"' in result
        assert "page=3" in result

    def test_comma_separated_list_without_spaces(self):
        value = "https://a.example/?x=1,https://b.example/?token=SECRET"

        assert (
            "SECRET"
            not in _sanitize_headers({"X-Forwarded-Url": value})["X-Forwarded-Url"]
        )

    def test_url_embedded_in_text(self):
        value = "0; url=https://h.example/cb?client_secret=SECRET and more text"

        result = _sanitize_headers({"X-Redirect": value})["X-Redirect"]

        assert "SECRET" not in result
        assert result.startswith("0; url=https://h.example/cb?")
        assert result.endswith(" and more text")

    def test_relative_location(self):
        result = _sanitize_headers({"Location": "/cb?code=ok&api_key=SECRET"})
        assert "SECRET" not in result["Location"]
        assert "code=ok" in result["Location"]

    def test_uppercase_scheme(self):
        result = _sanitize_headers({"X-Next": "HTTPS://h.example/?token=SECRET"})
        assert "SECRET" not in result["X-Next"]

    @pytest.mark.parametrize(
        "name,value",
        [
            ("Content-Type", "application/json; charset=utf-8"),
            ("Location", "https://h.example/cb?page=2&sort=asc"),
            ("Location", "/relative/path?page=2"),
            ("Link", '<https://h.example/x?page=2>; rel="next"'),
            ("X-Request-Id", "req_123"),
            ("X-Ratelimit-Remaining-Tokens", "1000"),
            ("Referer", "https://h.example/a/b"),
            ("Server-Timing", 'db;dur=53, app;dur=47.2;desc="a://b"'),
            ("Date", "Tue, 15 Nov 1994 08:12:31 GMT"),
            ("Via", "1.1 vegur, 1.1 varnish"),
            ("X-Empty", ""),
            ("X-Odd", "http:// ,,, https://"),
        ],
    )
    def test_benign_headers_are_byte_identical(self, name, value):
        assert _sanitize_headers({name: value}) == {name: value}

    def test_non_string_values_pass_through(self):
        assert _sanitize_headers({"X-Count": 5}) == {"X-Count": 5}

    def test_sensitive_named_headers_are_still_masked_whole(self):
        value = "https://h.example/x?page=1"
        result = _sanitize_headers({"Authorization": value, "X-Api-Key": value})

        assert result["Authorization"] == _mask_value(value)
        assert result["X-Api-Key"] == _mask_value(value)

    @pytest.mark.parametrize(
        "value",
        [
            "https://h.example/?" + "a=1&" * 4000,
            "https://" + "a," * 6000,
            "<" * 8000 + "https://h.example/",
            "https://" * 2000,
            "x" * 15000 + "https://h.example/?token=S",
            ("https://h.example/?q=" + "%" * 100 + " ") * 150,
        ],
    )
    def test_long_values_stay_fast(self, value):
        started = time.perf_counter()
        _sanitize_headers({"Link": value, "X-Other": value, "Location": value})

        assert time.perf_counter() - started < 1.0

    def test_oversize_value_with_a_url_is_masked_not_forwarded(self):
        value = "x" * 20000 + " https://h.example/?token=SECRET"

        result = _sanitize_headers({"X-Other": value})["X-Other"]

        assert "SECRET" not in result

    def test_oversize_value_without_a_url_is_unchanged(self):
        value = "x" * 20000

        assert _sanitize_headers({"X-Other": value})["X-Other"] == value

    def test_failure_masks_the_value(self):
        value = "https://h.example/?token=SECRET"
        with patch("coolhand.client._sanitize_url", side_effect=RuntimeError("boom")):
            result = _sanitize_headers({"X-Other": value})["X-Other"]

        assert "SECRET" not in result
        assert result == _mask_value(value)

    def test_sanitized_headers_reach_the_submitted_record(self):
        from coolhand import CoolhandClient

        client = CoolhandClient(auto_submit=False)
        client.log_interaction(
            {
                "method": "GET",
                "url": "https://api.example/v1",
                "headers": {"Referer": "https://h.example/?token=REQSECRET"},
            },
            {
                "status_code": 302,
                "headers": {"Location": "https://h.example/cb?api_key=RESPSECRET"},
            },
        )

        record = json.dumps(client._queue[0])
        assert "REQSECRET" not in record
        assert "RESPSECRET" not in record


# ------------------------------------------------------------------ read cap


@pytest.fixture
def small_cap(monkeypatch):
    monkeypatch.setattr(_read_service, "MAX_RESPONSE_BYTES", 100)
    return 100


def json_of_size(size):
    """A valid JSON object whose encoded length is exactly `size` bytes."""
    overhead = len(json.dumps({"p": ""}))
    return json.dumps({"p": "a" * (size - overhead)})


def error_with_body(body, status=500):
    error = HTTPError(url=BASE_URL, code=status, msg="e", hdrs=Message(), fp=None)
    error.read = lambda amt=None: body[:amt]
    return error


class TestReadCapped:
    def test_default_cap_is_16_mib(self):
        assert _read_service.MAX_RESPONSE_BYTES == 16 * 1024 * 1024

    def test_body_exactly_at_the_cap_succeeds(self):
        cap = 16 * 1024 * 1024
        assert len(_read_capped(FakeResponse("a" * cap), "X")) == cap

    def test_body_one_byte_over_the_cap_raises(self):
        with pytest.raises(CoolhandAPIError, match="X response exceeded 1000 bytes"):
            _read_capped(FakeResponse("a" * 1001), "X", 1000)

    def test_reads_at_most_one_byte_past_the_cap(self):
        response = MagicMock()
        response.read.return_value = b""

        _read_capped(response, "X", 10)

        response.read.assert_called_once_with(11)


class TestGetJsonCap:
    def test_oversize_body_raises(self, small_cap):
        service = build_service(TemplateService, json_of_size(small_cap + 1))

        with pytest.raises(CoolhandAPIError) as caught:
            service.get_template("abc")

        assert str(caught.value) == f"Template response exceeded {small_cap} bytes"
        assert caught.value.status is None

    def test_body_at_the_cap_succeeds(self, small_cap):
        service = build_service(TemplateService, json_of_size(small_cap))

        assert service.get_template("abc")["p"] == "a" * (
            small_cap - len(json.dumps({"p": ""}))
        )

    def test_model_catalog_oversize_raises(self, small_cap):
        service = build_service(ModelCatalog, json_of_size(small_cap + 1))

        with pytest.raises(CoolhandAPIError, match="exceeded"):
            service.get_model("gpt-4o")

    def test_array_reader_oversize_raises(self, small_cap):
        service = build_service(ModelCatalog, "[" + "1," * small_cap + "1]")

        with pytest.raises(CoolhandAPIError, match="exceeded"):
            service.search_models()

    def test_oversize_message_never_contains_the_body_or_key(self, small_cap):
        body = json.dumps({"p": KEY * 30})
        service = build_service(TemplateService, body)

        with pytest.raises(CoolhandAPIError) as caught:
            service.get_template("abc")

        assert KEY not in str(caught.value)
        assert "aaaa" not in str(caught.value)

    def test_a_stream_that_never_ends_is_never_fully_read(self):
        reads = []

        class Endless:
            headers = Message()

            def read(self, amt=None):
                reads.append(amt)
                return b"a" * amt

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        service = build_service(TemplateService, "{}")
        service._opener = FakeOpener(response=Endless())

        with pytest.raises(CoolhandAPIError, match="exceeded"):
            service.get_template("abc")

        assert reads == [_read_service.MAX_RESPONSE_BYTES + 1]


class TestSendJsonCap:
    def send(self):
        opener = FakeOpener(
            response=type("R", (FakeResponse,), {"status": 200})(json_of_size(101))
        )
        return _send_json(
            opener,
            f"{BASE_URL}/x",
            {},
            method="PUT",
            api_key=KEY,
            timeout=1,
            label="Upsert",
        )

    def test_oversize_body_raises(self, small_cap):
        with pytest.raises(CoolhandAPIError, match="Upsert response exceeded 100"):
            self.send()

    def test_body_at_the_cap_succeeds(self, small_cap):
        opener = FakeOpener(
            response=type("R", (FakeResponse,), {"status": 200})(json_of_size(100))
        )
        status, body = _send_json(
            opener, f"{BASE_URL}/x", {}, method="PUT", api_key=KEY, timeout=1, label="U"
        )

        assert status == 200 and len(body["p"]) > 0


class TestFeedbackLinkCap:
    def test_oversize_body_raises(self, small_cap):
        service = FeedbackLinkService(api_key=KEY, base_url=BASE_URL, silent=True)
        service._opener = FakeOpener(response=FakeResponse(json_of_size(101)))

        with pytest.raises(CoolhandAPIError, match="Feedback link response exceeded"):
            service.link_feedback("opt123", "fb123")

    def test_body_at_the_cap_succeeds(self, monkeypatch):
        from .test_feedback_link_service import LINK_BODY

        body = json.dumps(LINK_BODY)
        monkeypatch.setattr(_read_service, "MAX_RESPONSE_BYTES", len(body))
        service = FeedbackLinkService(api_key=KEY, base_url=BASE_URL, silent=True)
        service._opener = FakeOpener(response=FakeResponse(body))

        assert service.link_feedback("opt123", "fb123")["id"] == LINK_BODY["id"]


class TestErrorBodyBound:
    def test_reads_only_a_few_kib(self):
        reads = []

        class Hostile(HTTPError):
            def read(self, amt=None):
                reads.append(amt)
                return b"e" * (amt or 10**9)

        error = Hostile(url=BASE_URL, code=500, msg="e", hdrs=Message(), fp=None)

        text = _error_body(error, KEY)

        assert reads == [_read_service._MAX_ERROR_READ_BYTES]
        assert _read_service._MAX_ERROR_READ_BYTES <= 16 * 1024
        assert len(text) == _read_service._MAX_ERROR_BODY_CHARS

    def test_key_is_masked_before_the_cut(self):
        body = ("x" * 1995 + KEY).encode()

        text = _error_body(error_with_body(body), KEY)

        assert KEY not in text
        assert "test-pri" not in text.replace("[REDACTED]", "")

    def test_unreadable_error_body_is_tolerated(self):
        error = error_with_body(b"")
        error.read = MagicMock(side_effect=OSError("closed"))

        assert _error_body(error, KEY) == ""

    def test_http_error_message_for_a_get(self):
        service = build_service(
            TemplateService, error=error_with_body(b"boom " + KEY.encode(), 502)
        )

        with pytest.raises(CoolhandAPIError) as caught:
            service.get_template("abc")

        assert caught.value.status == 502
        assert KEY not in str(caught.value)
        assert "boom" in str(caught.value)


class TestExperimentEventCap:
    def send(self, body, caplog):
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.side_effect = lambda amt=None: body[:amt]
        opener = MagicMock()
        opener.open.return_value = response
        from coolhand.experiment_event_service import serialize_event

        event = serialize_event(
            "experiment.exposure",
            {
                "type": "experiment.exposure",
                "experiment_key": "k",
                "arm": "a",
                "subject_id": "s",
                "occurred_at": "2026-01-01T00:00:00Z",
            },
        )
        with caplog.at_level(logging.WARNING):
            send_batch(
                [event], opener=opener, base_url=BASE_URL, api_key=KEY, timeout=1
            )
        return response

    def test_oversize_reply_is_ignored_with_one_warning(self, caplog):
        self.send(b"a" * (2 * 1024 * 1024), caplog)

        assert "response exceeded" in caplog.text
        assert "could not read the results" not in caplog.text
        assert "Dropped" not in caplog.text

    def test_normal_reply_is_unchanged(self, caplog):
        body = json.dumps({"results": [{"index": 0, "status": "accepted"}]}).encode()

        self.send(body, caplog)

        assert caplog.text == ""


class TestFeedbackServiceCap:
    def test_oversize_reply_is_not_buffered_and_is_still_a_success(
        self, small_cap, caplog
    ):
        from coolhand import feedback_service as module

        service = FeedbackService(
            config={
                "api_key": KEY,
                "base_url": BASE_URL,
                "silent": True,
                "request_timeout": 1,
            }
        )
        response = MagicMock()
        response.status = 201
        response.read.side_effect = lambda amt=None: b"a" * 101
        response.__enter__.return_value = response
        response.__exit__.return_value = False
        feedback = {"llm_request_log_id": 1, "sentiment": "like"}
        with patch.object(module._opener, "open", return_value=response):
            with caplog.at_level(logging.WARNING):
                result = service.create_feedback(feedback)

        # The server accepted the feedback, so an oversize reply is success with no
        # response data, never a logged failure that invites a duplicating retry.
        assert result is None
        assert "Unexpected error" not in caplog.text
        assert "Failed" not in caplog.text
        assert KEY not in caplog.text
        response.read.assert_called_once_with(101)


class TestSubmissionWarningsCap:
    def test_oversize_reply_is_ignored_without_raising(self, caplog):
        from coolhand.client import _log_response_warnings

        response = MagicMock()
        response.read.side_effect = lambda amt=None: b"a" * amt

        with caplog.at_level(logging.WARNING):
            _log_response_warnings(response)

        response.read.assert_called_once_with(1024 * 1024 + 1)
        assert "Coolhand warning" not in caplog.text


class TestReadBeforeDeadline:
    def test_reads_in_small_chunks_and_keeps_the_cap_semantics(self):
        cap = 20000
        deadline = time.monotonic() + 5
        assert len(_read_capped(FakeResponse("a" * cap), "X", cap, deadline)) == cap
        with pytest.raises(CoolhandAPIError, match="X response exceeded 1000 bytes"):
            _read_capped(FakeResponse("a" * 1001), "X", 1000, time.monotonic() + 5)

    def test_each_read_is_at_most_one_chunk(self):
        response = MagicMock()
        response.read1.side_effect = [b"a" * 8192, b"b" * 1808, b""]
        body = _read_capped(response, "X", 100000, time.monotonic() + 5)
        assert len(body) == 10000
        assert [call.args[0] for call in response.read1.call_args_list] == [
            8192,
            8192,
            8192,
        ]

    def test_an_expired_deadline_raises_timeout_error(self):
        with pytest.raises(TimeoutError):
            _read_capped(FakeResponse("{}"), "X", None, time.monotonic() - 1)

    def test_a_deadline_that_passes_mid_body_raises_timeout_error(self):
        deadline = time.monotonic() + 0.2

        class Drip:
            def read1(self, amt):
                time.sleep(0.1)
                return b"x"

        with pytest.raises(TimeoutError):
            _read_capped(Drip(), "X", None, deadline)
