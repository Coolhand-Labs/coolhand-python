"""Regressions for the v0.14.0 pre-release security review."""

import pytest

from coolhand import CoolhandAPIError
from coolhand._read_service import _MAX_ERROR_BODY_CHARS, _masked_snippet, _send_json
from coolhand.client import _is_sensitive_query_param, _sanitize_error, _sanitize_url
from coolhand.httpx_interceptor import _should_capture_url

from .fake_transport import FakeOpener, FakeResponse

KEY = "ck_live_0123456789abcdef0123456789abcdef"


class TestKeyIsMaskedBeforeTheMessageIsCut:
    def test_a_key_straddling_the_limit_is_masked_whole(self):
        body = "x" * (_MAX_ERROR_BODY_CHARS - 10) + KEY + "tail"

        snippet = _masked_snippet(body, KEY)

        assert KEY not in snippet
        assert KEY[:10] not in snippet
        assert "[REDACTED]" in snippet
        assert len(snippet) <= _MAX_ERROR_BODY_CHARS

    def test_a_write_that_gets_a_non_object_body_masks_the_key(self):
        response = FakeResponse([KEY])
        response.status = 200
        opener = FakeOpener(response=response)

        with pytest.raises(CoolhandAPIError) as caught:
            _send_json(
                opener,
                "https://h.example/api/v2/x",
                {},
                method="PUT",
                api_key=KEY,
                timeout=5,
                label="Thing",
            )

        assert KEY not in str(caught.value)
        assert "[REDACTED]" in str(caught.value)


class TestInvalidHeaderValueIsRedacted:
    @pytest.mark.parametrize("word", ["Illegal", "Invalid", "invalid"])
    def test_both_http_stacks_wordings_hide_the_value(self, word):
        message = f"ValueError: {word} header value b'{KEY}\\n'"

        assert KEY not in _sanitize_error(message)


class TestBracketedQueryParams:
    @pytest.mark.parametrize(
        "name", ["key[]", "q[key]", "auth[token]", "auth%5Bkey%5D", "api_key[0]"]
    )
    def test_a_credential_inside_brackets_is_sensitive(self, name):
        assert _is_sensitive_query_param(name)

    @pytest.mark.parametrize("name", ["page[size]", "filter[name]", "limit", "ids[]"])
    def test_benign_bracketed_names_stay_readable(self, name):
        assert not _is_sensitive_query_param(name)

    def test_the_value_is_redacted_in_a_url(self):
        out = _sanitize_url("https://h.example/p?auth%5Bkey%5D=SECRET&q[key]=S2&ok=1")

        assert "SECRET" not in out
        assert "S2" not in out
        assert "ok=1" in out


class TestCredentialMintingEndpointsAreNotCaptured:
    @pytest.mark.parametrize(
        "url",
        [
            "https://api.anthropic.com/v1/files/file_1/content",
            "https://api.anthropic.com/v1/organizations/api_keys",
            "https://openrouter.ai/api/v1/keys",
            "https://openrouter.ai/api/v1/auth/keys",
            "https://api.elevenlabs.io/v1/single-use-token/realtime_scribe",
            "https://generativelanguage.googleapis.com/upload/v1beta/files",
            "https://generativelanguage.googleapis.com/v1beta/cachedContents",
        ],
    )
    def test_excluded(self, url):
        assert not _should_capture_url(url)

    @pytest.mark.parametrize(
        "url",
        [
            "https://api.anthropic.com/v1/messages",
            "https://openrouter.ai/api/v1/chat/completions",
            "https://generativelanguage.googleapis.com/v1beta/models/g:generateContent",
        ],
    )
    def test_inference_still_captured(self, url):
        assert _should_capture_url(url)
