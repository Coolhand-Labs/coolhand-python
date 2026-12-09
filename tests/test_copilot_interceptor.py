"""Tests for coolhand.copilot_interceptor module."""

import asyncio
import sys
import time
import types
from unittest.mock import AsyncMock, MagicMock

import pytest

# ---------------------------------------------------------------------------
# Helpers: build and inject a fake copilot SDK into sys.modules
# ---------------------------------------------------------------------------


def _make_fake_client_class():
    """Simulate github-copilot-sdk 0.1.x JsonRpcClient signature."""

    class FakeJsonRpcClient:
        async def request(self, method, params=None, timeout=None, **kwargs):
            return {"messageId": "msg-001"}

        def _handle_message(self, message):
            pass

    return FakeJsonRpcClient


def _make_fake_client_class_v1():
    """Simulate github-copilot-sdk 1.0.x JsonRpcClient signature.

    1.0.0 added ``on_response_inline`` as a keyword-only parameter to
    ``request()``.  Calls that pass it will raise TypeError against a wrapper
    that doesn't accept **kwargs — which is exactly the bug we're testing.
    """

    class FakeJsonRpcClientV1:
        # Track kwargs forwarded by the interceptor so tests can assert on them.
        last_kwargs: dict = {}

        async def request(
            self,
            method,
            params=None,
            timeout=None,
            *,
            on_response_inline=None,
        ):
            FakeJsonRpcClientV1.last_kwargs = {"on_response_inline": on_response_inline}
            return {"messageId": "msg-001"}

        def _handle_message(self, message):
            pass

    return FakeJsonRpcClientV1


def _make_fake_client_class_cloud(
    session_id="server-abc123", model="gpt-4o", include_session_id=True
):
    """Simulate a cloud/remote session (CopilotClient(enable_remote_sessions=True)):
    sessionId is server-assigned and absent from session.create request params,
    only appearing in the session.create response.

    `include_session_id=False` simulates a degenerate response that also omits
    sessionId, e.g. an error response or an SDK/server version mismatch.
    """

    class FakeCloudJsonRpcClient:
        async def request(self, method, params=None, timeout=None, **kwargs):
            if method == "session.create":
                response = {"model": model}
                if include_session_id:
                    response["sessionId"] = session_id
                return response
            return {"messageId": "msg-001"}

        def _handle_message(self, message):
            pass

    return FakeCloudJsonRpcClient


def _inject_fake_sdk(client_cls=None):
    """Inject minimal fake copilot._jsonrpc into sys.modules. Returns the class."""
    if client_cls is None:
        client_cls = _make_fake_client_class()

    copilot_mod = types.ModuleType("copilot")
    jsonrpc_mod = types.ModuleType("copilot._jsonrpc")
    jsonrpc_mod.JsonRpcClient = client_cls

    sys.modules["copilot"] = copilot_mod
    sys.modules["copilot._jsonrpc"] = jsonrpc_mod
    # Ensure legacy path does not accidentally resolve
    sys.modules.pop("copilot.jsonrpc", None)

    return client_cls


def _remove_fake_sdk():
    for key in ["copilot", "copilot._jsonrpc", "copilot.jsonrpc"]:
        sys.modules.pop(key, None)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def reset_copilot_interceptor():
    """Reset copilot_interceptor module state before and after each test."""
    from coolhand import copilot_interceptor

    saved = {
        "_patched": copilot_interceptor._patched,
        "_original_request": copilot_interceptor._original_request,
        "_original_handle_message": copilot_interceptor._original_handle_message,
        "_handler": copilot_interceptor._handler,
    }
    copilot_interceptor._patched = False
    copilot_interceptor._original_request = None
    copilot_interceptor._original_handle_message = None
    copilot_interceptor._handler = None
    with copilot_interceptor._lock:
        copilot_interceptor._pre_pending.clear()
        copilot_interceptor._session_params.clear()
        copilot_interceptor._session_models.clear()
        copilot_interceptor._session_usage.clear()

    yield

    for k, v in saved.items():
        setattr(copilot_interceptor, k, v)
    with copilot_interceptor._lock:
        copilot_interceptor._pre_pending.clear()
        copilot_interceptor._session_params.clear()
        copilot_interceptor._session_models.clear()
        copilot_interceptor._session_usage.clear()

    _remove_fake_sdk()


@pytest.fixture
def handler():
    return MagicMock()


@pytest.mark.parametrize("method", ["session.send", "session.sendAndWait"])
@pytest.mark.parametrize("failure", ["attach_snapshot", "_sanitize_session_body"])
@pytest.mark.parametrize("error_type", [None, OSError, asyncio.CancelledError])
@pytest.mark.asyncio
async def test_preamble_failure_bypasses_capture(
    monkeypatch, handler, method, failure, error_type
):
    from coolhand import copilot_interceptor

    cls = _inject_fake_sdk()
    copilot_interceptor.set_handler(handler)
    copilot_interceptor.patch()
    try:
        result = {"messageId": "msg-001"}
        error = error_type("provider failed") if error_type else None
        original = AsyncMock(return_value=result, side_effect=error)
        monkeypatch.setattr(copilot_interceptor, "_original_request", original)
        params = {"sessionId": "s1", "prompt": "hello"}
        client = cls()
        callback = MagicMock()
        with monkeypatch.context() as preparation:
            preparation.setattr(
                copilot_interceptor,
                failure,
                MagicMock(side_effect=ValueError("capture")),
            )
            if error_type:
                with pytest.raises(error_type) as raised:
                    await client.request(
                        method, params, 42, on_response_inline=callback
                    )
                assert raised.value is error
                assert raised.value.__context__ is None
            else:
                assert (
                    await client.request(
                        method, params, 42, on_response_inline=callback
                    )
                    is result
                )
        original.assert_awaited_once_with(
            client, method, params, 42, on_response_inline=callback
        )
        handler.assert_not_called()
        assert copilot_interceptor._pre_pending == {}

        # Failure must not leave a pending record that could consume a later turn.
        original.side_effect = None
        await client.request("session.send", params)
        assert len(copilot_interceptor._pre_pending["s1"]) == 1
    finally:
        copilot_interceptor.unpatch()


# ---------------------------------------------------------------------------
# TestPatchUnpatch
# ---------------------------------------------------------------------------


class TestPatchUnpatch:
    def test_returns_false_when_sdk_missing(self):
        from coolhand import copilot_interceptor

        _remove_fake_sdk()
        assert copilot_interceptor.patch() is False
        assert copilot_interceptor.is_patched() is False

    def test_returns_true_when_sdk_present(self):
        from coolhand import copilot_interceptor

        _inject_fake_sdk()
        assert copilot_interceptor.patch() is True
        assert copilot_interceptor.is_patched() is True

    def test_patch_is_idempotent(self):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        original_request = cls.request
        copilot_interceptor.patch()
        first_patched = cls.request
        copilot_interceptor.patch()
        assert cls.request is first_patched
        assert copilot_interceptor._original_request is original_request

    def test_unpatch_restores_methods(self):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        original_request = cls.request
        original_handle = cls._handle_message
        copilot_interceptor.patch()
        copilot_interceptor.unpatch()
        assert cls.request is original_request
        assert cls._handle_message is original_handle
        assert copilot_interceptor.is_patched() is False

    def test_unpatch_clears_state(self):
        from coolhand import copilot_interceptor

        _inject_fake_sdk()
        copilot_interceptor.patch()
        with copilot_interceptor._lock:
            copilot_interceptor._pre_pending["s1"] = [
                {"req_data": {}, "start": time.time()}
            ]
            copilot_interceptor._session_params["s1"] = {
                "params": {"systemMessage": "sys"},
                "start": time.time(),
            }
        copilot_interceptor.unpatch()
        assert copilot_interceptor._pre_pending == {}
        assert copilot_interceptor._session_params == {}

    @pytest.mark.asyncio
    async def test_unpatch_cancels_outstanding_fallback_timers(self):
        """unpatch() must cancel scheduled fallback timers, not just clear the
        dicts, so a stray callback doesn't hold a reference to req_data (and
        fire pointlessly) for up to COPILOT_INTERCEPTOR_FALLBACK_TIMEOUT after
        monitoring was supposedly turned off.
        """
        import asyncio

        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(MagicMock())
        copilot_interceptor.patch()

        instance = cls()
        await instance.request("session.send", {"sessionId": "s1", "prompt": "hi"})
        entry = copilot_interceptor._pre_pending["s1"][0]
        timer = entry["timer"]
        assert timer.cancelled() is False

        copilot_interceptor.unpatch()
        # call_soon_threadsafe schedules the cancel; give the loop a tick.
        await asyncio.sleep(0)

        assert timer.cancelled() is True

    def test_unpatch_when_not_patched_is_noop(self):
        from coolhand import copilot_interceptor

        # Should not raise
        copilot_interceptor.unpatch()
        assert copilot_interceptor.is_patched() is False

    def test_falls_back_to_legacy_import(self):
        from coolhand import copilot_interceptor

        cls = _make_fake_client_class()
        copilot_mod = types.ModuleType("copilot")
        legacy_mod = types.ModuleType("copilot.jsonrpc")
        legacy_mod.JsonRpcClient = cls
        sys.modules["copilot"] = copilot_mod
        sys.modules["copilot.jsonrpc"] = legacy_mod
        sys.modules.pop("copilot._jsonrpc", None)

        assert copilot_interceptor.patch() is True
        assert copilot_interceptor.is_patched() is True

    def test_unpatch_graceful_when_sdk_removed_after_patch(self):
        from coolhand import copilot_interceptor

        _inject_fake_sdk()
        copilot_interceptor.patch()
        _remove_fake_sdk()

        # SDK import fails during unpatch — should not raise
        copilot_interceptor.unpatch()
        assert copilot_interceptor.is_patched() is False
        assert copilot_interceptor._pre_pending == {}
        assert copilot_interceptor._session_params == {}


# ---------------------------------------------------------------------------
# TestRequestInterception
# ---------------------------------------------------------------------------


class TestRequestInterception:
    @pytest.mark.asyncio
    async def test_pre_pending_populated_before_await(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        # Intercept just after the pre_pending push, before the await returns
        pushed_before_await = []
        original_orig = copilot_interceptor._original_request

        async def slow_original(self_inner, method, params=None, timeout=None):
            # By the time we enter here, the pre_pending push has already happened
            pushed_before_await.append(
                list(copilot_interceptor._pre_pending.get("s1", []))
            )
            return await original_orig(self_inner, method, params, timeout)

        copilot_interceptor._original_request = slow_original

        instance = cls()
        await instance.request("session.send", {"sessionId": "s1", "prompt": "hi"})

        assert len(pushed_before_await) == 1
        assert len(pushed_before_await[0]) == 1

    @pytest.mark.asyncio
    async def test_snapshots_declared_context_at_request_time(self, handler):
        from coolhand import copilot_interceptor, with_context

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        with with_context(workload={"key": "Copilot#chat"}):
            await instance.request("session.send", {"sessionId": "s9", "prompt": "hi"})

        # The entry outlives the block; its declaration must not depend on it.
        entry = copilot_interceptor._pre_pending["s9"][0]
        assert entry["req_data"]["declared"] == {"workload": {"key": "Copilot#chat"}}

    @pytest.mark.asyncio
    async def test_no_declared_key_without_context(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        await cls().request("session.send", {"sessionId": "s8", "prompt": "hi"})

        assert "declared" not in copilot_interceptor._pre_pending["s8"][0]["req_data"]

    @pytest.mark.asyncio
    async def test_stores_pending_entry_for_session_send(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        result = await instance.request(
            "session.send",
            {"sessionId": "s1", "prompt": "hello", "mode": "immediate"},
        )

        assert result == {"messageId": "msg-001"}
        # Entry lives in _pre_pending until assistant.message is received;
        # messageId from the send result is not used for correlation.
        assert "s1" in copilot_interceptor._pre_pending
        entry = copilot_interceptor._pre_pending["s1"][0]
        assert entry["req_data"]["body"]["prompt"] == "hello"
        assert entry["req_data"]["body"]["sessionId"] == "s1"
        assert entry["req_data"]["body"]["mode"] == "immediate"
        assert entry["req_data"]["url"] == "copilot://session.send"
        assert entry["req_data"]["method"] == "POST"

    @pytest.mark.asyncio
    async def test_session_create_credentials_are_redacted_in_captured_body(
        self, handler
    ):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        await instance.request(
            "session.create",
            {
                "sessionId": "s1",
                "model": "gpt-5",
                "gitHubToken": "ghp_SECRETTOKEN",
                "provider": {
                    "type": "openai",
                    "baseUrl": "https://example.com/v1?api_key=URLSECRET",
                    "apiKey": "sk-SECRETKEY",
                    "bearerToken": "bt-SECRET",
                    "headers": {"Authorization": "Bearer HDRSECRET"},
                },
                "mcpServers": {
                    "gh": {
                        "command": "npx",
                        "env": {"GH_PAT": "ENVSECRET"},
                        "headers": {"X-Custom": "MCPSECRET"},
                    }
                },
            },
        )
        await instance.request("session.send", {"sessionId": "s1", "prompt": "hello"})

        body = copilot_interceptor._pre_pending["s1"][0]["req_data"]["body"]
        assert body["gitHubToken"] == "[REDACTED]"
        assert body["provider"]["apiKey"] == "[REDACTED]"
        assert body["provider"]["bearerToken"] == "[REDACTED]"
        assert body["provider"]["headers"] == {"Authorization": "[REDACTED]"}
        assert "URLSECRET" not in body["provider"]["baseUrl"]
        assert body["mcpServers"]["gh"]["env"] == {"GH_PAT": "[REDACTED]"}
        assert body["mcpServers"]["gh"]["headers"] == {"X-Custom": "[REDACTED]"}
        # Non-secret session config and the prompt stay verbatim.
        assert body["provider"]["type"] == "openai"
        assert body["mcpServers"]["gh"]["command"] == "npx"
        assert body["model"] == "gpt-5"
        assert body["prompt"] == "hello"
        assert "SECRET" not in str(body)

    def test_sanitize_session_body_fails_closed(self, monkeypatch):
        from coolhand import copilot_interceptor

        def boom(_value):
            raise RuntimeError("redaction broke")

        monkeypatch.setattr(copilot_interceptor, "_redact_session_config", boom)

        result = copilot_interceptor._sanitize_session_body(
            {"provider": {"apiKey": "sk-SECRET"}, "prompt": "hi"}
        )

        assert result == {"provider": "[REDACTED]", "prompt": "hi"}

    @pytest.mark.asyncio
    async def test_passthrough_for_non_session_send(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        await instance.request("models.list", {})

        assert copilot_interceptor._pre_pending == {}
        handler.assert_not_called()

    @pytest.mark.asyncio
    async def test_calls_handler_on_exception_and_reraises(self, handler):
        from coolhand import copilot_interceptor

        class ErrorClient:
            async def request(self, method, params=None, timeout=None):
                raise RuntimeError("connection failed")

            def _handle_message(self, message):
                pass

        _inject_fake_sdk(ErrorClient)
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = ErrorClient()
        with pytest.raises(RuntimeError, match="connection failed"):
            await instance.request("session.send", {"sessionId": "s1", "prompt": "hi"})

        handler.assert_called_once()
        req_data, res_data, err = handler.call_args[0]
        assert res_data is None
        assert "connection failed" in err
        assert copilot_interceptor._pre_pending == {}

    @pytest.mark.asyncio
    async def test_no_duplicate_handler_call_when_entry_already_consumed(self, handler):
        """If _handle_message consumes the entry (success) before the underlying
        request raises (e.g. read timeout after notification), the error path
        must not invoke the handler a second time."""
        from coolhand import copilot_interceptor

        consumed_by_handle_message = []

        class RaceClient:
            async def request(self_inner, method, params=None, timeout=None):
                # Simulate: notification arrives and is processed synchronously
                # before this coroutine raises.
                entry = copilot_interceptor._pre_pending.get("s1", [None])[0]
                if entry:
                    with copilot_interceptor._lock:
                        q = copilot_interceptor._pre_pending.get("s1", [])
                        if q:
                            consumed_by_handle_message.append(q.pop(0))
                            if not q:
                                del copilot_interceptor._pre_pending["s1"]
                raise RuntimeError("timeout after notification")

            def _handle_message(self, message):
                pass

        _inject_fake_sdk(RaceClient)
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = RaceClient()
        with pytest.raises(RuntimeError, match="timeout after notification"):
            await instance.request("session.send", {"sessionId": "s1", "prompt": "hi"})

        # Entry was consumed before the raise — handler must not be called
        assert len(consumed_by_handle_message) == 1
        handler.assert_not_called()

    @pytest.mark.asyncio
    async def test_fallback_not_scheduled_when_entry_already_consumed(self, handler):
        """Mirror of test_no_duplicate_handler_call_when_entry_already_consumed
        for the success path: if _handle_message delivers the response and
        consumes the entry before this coroutine resumes from the await, no
        fallback timer should be scheduled for the now-orphaned entry.
        """
        from coolhand import copilot_interceptor

        consumed_by_handle_message = []

        class RaceClient:
            async def request(self_inner, method, params=None, timeout=None):
                with copilot_interceptor._lock:
                    q = copilot_interceptor._pre_pending.get("s1", [])
                    if q:
                        entry = q.pop(0)
                        consumed_by_handle_message.append(entry)
                        if not q:
                            del copilot_interceptor._pre_pending["s1"]
                handler(entry["req_data"], {"body": {"content": "hi"}}, None)
                return {"messageId": "msg-001"}

            def _handle_message(self, message):
                pass

        _inject_fake_sdk(RaceClient)
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = RaceClient()
        await instance.request("session.send", {"sessionId": "s1", "prompt": "hi"})

        handler.assert_called_once()
        assert copilot_interceptor._pre_pending == {}
        # No fallback timer scheduled for an entry already delivered by the race.
        assert consumed_by_handle_message[0].get("timer") is None

    @pytest.mark.asyncio
    async def test_no_pending_entry_when_handler_is_none(self):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.patch()  # handler not set

        instance = cls()
        await instance.request("session.send", {"sessionId": "s1", "prompt": "hi"})
        assert copilot_interceptor._pre_pending == {}

    @pytest.mark.asyncio
    async def test_captures_request_headers_and_attachments(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        await instance.request(
            "session.send",
            {
                "sessionId": "s1",
                "prompt": "hello",
                "attachments": [{"type": "file", "path": "/tmp/x"}],
                "requestHeaders": {"X-Custom": "value"},
            },
        )

        entry = copilot_interceptor._pre_pending["s1"][0]
        assert entry["req_data"]["headers"] == {"X-Custom": "value"}
        assert entry["req_data"]["body"]["attachments"] == [
            {"type": "file", "path": "/tmp/x"}
        ]

    @pytest.mark.asyncio
    async def test_session_send_no_assistant_message_event_still_logs(
        self, handler, monkeypatch
    ):
        """When _original_request returns but no assistant.message notification
        fires (e.g. the copilot model rejected the request silently), the fallback
        scheduled via call_later must log the interaction as an error.
        """
        import asyncio

        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        # Zero timeout: fallback fires on the next event-loop iteration
        monkeypatch.setattr(
            copilot_interceptor, "COPILOT_INTERCEPTOR_FALLBACK_TIMEOUT", 0
        )

        instance = cls()
        # session.send returns (RPC ack) but no assistant.message fires
        await instance.request("session.send", {"sessionId": "s1", "prompt": "hi"})
        handler.assert_not_called()  # fallback not yet fired

        # call_later(0, ...) moves to the ready queue on the first cycle and
        # fires on the second — two yields guarantee it runs.
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        handler.assert_called_once()
        req_data, res_data, err = handler.call_args[0]
        assert res_data is None
        assert "no assistant.message" in err
        assert req_data["url"] == "copilot://session.send"
        assert req_data["body"]["prompt"] == "hi"
        # The entry is reported, not evicted — a legitimately slow response
        # arriving after the fallback fires must still be deliverable.
        assert copilot_interceptor._pre_pending["s1"][0]["logged"] is True

    @pytest.mark.asyncio
    async def test_late_assistant_message_after_fallback_still_delivered(
        self, handler, monkeypatch
    ):
        """A response that legitimately arrives after the fallback timeout must
        still be delivered as a success, not silently dropped. The fallback only
        reports a not-yet-answered request; it doesn't evict the pending entry.
        """
        import asyncio

        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        monkeypatch.setattr(
            copilot_interceptor, "COPILOT_INTERCEPTOR_FALLBACK_TIMEOUT", 0
        )

        instance = cls()
        await instance.request("session.send", {"sessionId": "s1", "prompt": "hi"})

        # Let the fallback fire first (simulating a response slower than the
        # configured fallback timeout).
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        handler.assert_called_once()
        assert handler.call_args[0][1] is None  # the fallback's error report

        # The real assistant.message notification arrives late.
        instance._handle_message(
            _assistant_message_notification("s1", "msg-001", "world")
        )

        assert handler.call_count == 2
        req_data, res_data, err = handler.call_args[0]
        assert err is None
        assert res_data["body"]["content"] == "world"
        assert copilot_interceptor._pre_pending == {}

    @pytest.mark.asyncio
    async def test_fallback_then_ttl_sweep_reports_only_once(
        self, handler, monkeypatch
    ):
        """If assistant.message never arrives at all, the fallback reports the
        error at COPILOT_INTERCEPTOR_FALLBACK_TIMEOUT and entry["logged"] must
        stop _sweep_stale's later COPILOT_INTERCEPTOR_PENDING_TTL_SECONDS
        eviction from reporting the same entry a second time.
        """
        import asyncio

        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        monkeypatch.setattr(
            copilot_interceptor, "COPILOT_INTERCEPTOR_FALLBACK_TIMEOUT", 0
        )

        instance = cls()
        await instance.request("session.send", {"sessionId": "s1", "prompt": "hi"})

        # Fallback fires.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        handler.assert_called_once()

        # Backdate the entry past the pending TTL and force a sweep — as
        # _handle_message does unconditionally on every notification.
        entry = copilot_interceptor._pre_pending["s1"][0]
        entry["start"] = time.time() - (
            copilot_interceptor.COPILOT_INTERCEPTOR_PENDING_TTL_SECONDS + 1
        )
        copilot_interceptor._sweep_stale()

        assert copilot_interceptor._pre_pending == {}
        handler.assert_called_once()  # still just the one report, not two

    def test_remove_from_pre_pending_returns_false_when_not_found(self):
        from coolhand import copilot_interceptor

        other_entry = {"req_data": {}, "start": time.time()}
        absent_entry = {"req_data": {}, "start": time.time()}
        with copilot_interceptor._lock:
            copilot_interceptor._pre_pending["s1"] = [other_entry]
            result = copilot_interceptor._remove_from_pre_pending("s1", absent_entry)

        assert result is False
        assert copilot_interceptor._pre_pending["s1"] == [other_entry]


# ---------------------------------------------------------------------------
# TestSessionCreate
# ---------------------------------------------------------------------------


class TestSessionCreate:
    @pytest.mark.asyncio
    async def test_session_create_stores_params(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        await instance.request(
            "session.create",
            {
                "sessionId": "s1",
                "systemMessage": {"content": "You are a helpful assistant."},
                "model": "gpt-4o",
            },
        )

        assert "s1" in copilot_interceptor._session_params
        stored = copilot_interceptor._session_params["s1"]["params"]
        assert stored["systemMessage"] == {"content": "You are a helpful assistant."}
        assert stored["model"] == "gpt-4o"
        handler.assert_not_called()

    @pytest.mark.asyncio
    async def test_session_create_skipped_when_no_handler(self):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.patch()  # no handler

        instance = cls()
        await instance.request(
            "session.create",
            {"sessionId": "s1", "systemMessage": {"content": "sys"}},
        )

        assert copilot_interceptor._session_params == {}

    @pytest.mark.asyncio
    async def test_session_send_merges_session_create_params(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        await instance.request(
            "session.create",
            {
                "sessionId": "s1",
                "systemMessage": {"content": "You are a music expert."},
                "model": "gpt-4o",
            },
        )
        await instance.request(
            "session.send",
            {"sessionId": "s1", "prompt": "hello"},
        )

        entry = copilot_interceptor._pre_pending["s1"][0]
        body = entry["req_data"]["body"]
        assert body["prompt"] == "hello"
        assert body["systemMessage"] == {"content": "You are a music expert."}
        assert body["system"] == "You are a music expert."
        assert body["model"] == "gpt-4o"

    @pytest.mark.asyncio
    async def test_session_send_without_system_message_has_no_system_field(
        self, handler
    ):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        await instance.request(
            "session.create",
            {"sessionId": "s1", "model": "gpt-4o"},
        )
        await instance.request(
            "session.send",
            {"sessionId": "s1", "prompt": "hi"},
        )

        body = copilot_interceptor._pre_pending["s1"][0]["req_data"]["body"]
        assert "system" not in body

    @pytest.mark.asyncio
    async def test_session_send_with_malformed_system_message_is_ignored(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        await instance.request(
            "session.create",
            {"sessionId": "s1", "systemMessage": "not-a-dict"},
        )
        await instance.request(
            "session.send",
            {"sessionId": "s1", "prompt": "hi"},
        )

        body = copilot_interceptor._pre_pending["s1"][0]["req_data"]["body"]
        assert "system" not in body

    @pytest.mark.asyncio
    async def test_session_send_with_non_string_system_content_is_ignored(
        self, handler
    ):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        await instance.request(
            "session.create",
            {"sessionId": "s1", "systemMessage": {"content": ["not", "a", "string"]}},
        )
        await instance.request(
            "session.send",
            {"sessionId": "s1", "prompt": "hi"},
        )

        body = copilot_interceptor._pre_pending["s1"][0]["req_data"]["body"]
        assert "system" not in body

    @pytest.mark.asyncio
    async def test_session_send_params_take_precedence(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        await instance.request(
            "session.create",
            {"sessionId": "s1", "model": "gpt-4o"},
        )
        await instance.request(
            "session.send",
            {"sessionId": "s1", "prompt": "hi", "model": "gpt-4o-mini"},
        )

        body = copilot_interceptor._pre_pending["s1"][0]["req_data"]["body"]
        assert body["model"] == "gpt-4o-mini"

    @pytest.mark.asyncio
    async def test_unpatch_clears_session_params(self, handler):
        from coolhand import copilot_interceptor

        _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()
        with copilot_interceptor._lock:
            copilot_interceptor._session_params["s1"] = {
                "params": {"systemMessage": "sys"},
                "start": time.time(),
            }
        copilot_interceptor.unpatch()
        assert copilot_interceptor._session_params == {}

    @pytest.mark.asyncio
    async def test_session_create_without_session_id_buffers_under_pending_key(
        self, handler
    ):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        await instance.request(
            "session.create",
            {"systemMessage": {"content": "sys"}},  # no sessionId
        )

        assert len(copilot_interceptor._session_params) == 1
        pending_key, entry = next(iter(copilot_interceptor._session_params.items()))
        assert pending_key.startswith("__pending__")
        assert entry["params"]["systemMessage"] == {"content": "sys"}
        handler.assert_not_called()


# ---------------------------------------------------------------------------
# TestCloudSessionReKeying
# ---------------------------------------------------------------------------


class TestCloudSessionReKeying:
    """Covers issue #51: session.create has no sessionId when
    CopilotClient(enable_remote_sessions=True) is used — the server-assigned
    id only appears in the session.create response.
    """

    @pytest.mark.asyncio
    async def test_session_create_rekeys_to_server_assigned_session_id(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk(_make_fake_client_class_cloud())
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        await instance.request(
            "session.create",
            {"systemMessage": {"content": "You are a QA assistant."}},
        )

        assert list(copilot_interceptor._session_params.keys()) == ["server-abc123"]
        stored = copilot_interceptor._session_params["server-abc123"]["params"]
        assert stored["systemMessage"] == {"content": "You are a QA assistant."}

    @pytest.mark.asyncio
    async def test_session_send_after_cloud_create_merges_system_prompt(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk(_make_fake_client_class_cloud())
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        await instance.request(
            "session.create",
            {"systemMessage": {"content": "You are a QA assistant."}},
        )
        await instance.request(
            "session.send",
            {"sessionId": "server-abc123", "prompt": "hello"},
        )

        entry = copilot_interceptor._pre_pending["server-abc123"][0]
        body = entry["req_data"]["body"]
        assert body["systemMessage"] == {"content": "You are a QA assistant."}
        assert body["system"] == "You are a QA assistant."

    @pytest.mark.asyncio
    async def test_session_create_caches_model_for_cloud_session(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk(_make_fake_client_class_cloud())
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        await instance.request(
            "session.create",
            {"systemMessage": {"content": "sys"}},
        )

        assert copilot_interceptor._session_models["server-abc123"]["model"] == "gpt-4o"

    @pytest.mark.asyncio
    async def test_session_create_response_missing_session_id_stays_pending(
        self, handler
    ):
        """Degenerate case: the session.create response also omits sessionId (e.g.
        an error response or SDK/server mismatch). The entry must stay parked under
        its pending key — not crash, not get silently dropped, not leak into some
        other session — until the TTL sweep eventually evicts it.
        """
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk(_make_fake_client_class_cloud(include_session_id=False))
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        await instance.request(
            "session.create",
            {"systemMessage": {"content": "You are a QA assistant."}},
        )

        assert len(copilot_interceptor._session_params) == 1
        (pending_key,) = copilot_interceptor._session_params.keys()
        assert pending_key.startswith("__pending__")
        stored = copilot_interceptor._session_params[pending_key]["params"]
        assert stored["systemMessage"] == {"content": "You are a QA assistant."}
        assert copilot_interceptor._session_models == {}


# ---------------------------------------------------------------------------
# TestSessionModelChange
# ---------------------------------------------------------------------------


def _model_change_notification(session_id, model):
    return {
        "method": "session.event",
        "params": {
            "sessionId": session_id,
            "event": {
                "type": "session.model_change",
                "data": {"newModel": model},
            },
        },
    }


class TestSessionModelChange:
    def test_model_change_stores_model(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        instance._handle_message(_model_change_notification("s1", "gpt-4o"))

        assert "s1" in copilot_interceptor._session_models
        assert copilot_interceptor._session_models["s1"]["model"] == "gpt-4o"
        handler.assert_not_called()

    def test_model_change_updates_on_subsequent_change(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        instance._handle_message(_model_change_notification("s1", "gpt-4o"))
        instance._handle_message(_model_change_notification("s1", "o3"))

        assert copilot_interceptor._session_models["s1"]["model"] == "o3"

    def test_cached_model_included_in_response_body(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        instance._handle_message(_model_change_notification("s1", "gpt-4o"))

        # Prime a pending entry then fire assistant.message
        start = time.time() - 0.1
        req_data = {
            "method": "POST",
            "url": "copilot://session.send",
            "headers": {},
            "body": {"prompt": "hi", "sessionId": "s1"},
            "timestamp": start,
        }
        with copilot_interceptor._lock:
            copilot_interceptor._pre_pending.setdefault("s1", []).append(
                {"req_data": req_data, "start": start}
            )

        instance._handle_message(
            _assistant_message_notification("s1", "msg-001", "hello")
        )

        handler.assert_called_once()
        _, res_data, _ = handler.call_args[0]
        assert res_data["body"]["model"] == "gpt-4o"

    def test_data_model_takes_precedence_over_cache(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        instance._handle_message(_model_change_notification("s1", "gpt-4o"))

        start = time.time() - 0.1
        req_data = {
            "method": "POST",
            "url": "copilot://session.send",
            "headers": {},
            "body": {"prompt": "hi", "sessionId": "s1"},
            "timestamp": start,
        }
        with copilot_interceptor._lock:
            copilot_interceptor._pre_pending.setdefault("s1", []).append(
                {"req_data": req_data, "start": start}
            )

        # Notification carries its own model value
        msg = _assistant_message_notification("s1", "msg-001", "hello")
        msg["params"]["event"]["data"]["model"] = "o3-mini"
        instance._handle_message(msg)

        _, res_data, _ = handler.call_args[0]
        assert res_data["body"]["model"] == "o3-mini"

    def test_model_change_missing_model_field_is_noop(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        instance._handle_message(
            {
                "method": "session.event",
                "params": {
                    "sessionId": "s1",
                    "event": {"type": "session.model_change", "data": {}},
                },
            }
        )

        assert copilot_interceptor._session_models == {}
        handler.assert_not_called()

    def test_stale_model_entries_evicted(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        with copilot_interceptor._lock:
            copilot_interceptor._session_models["s-old"] = {
                "model": "gpt-4o",
                "start": time.time() - 400,
            }

        instance = cls()
        instance._handle_message(
            {
                "method": "session.event",
                "params": {
                    "sessionId": "s1",
                    "event": {"type": "session.idle", "data": {}},
                },
            }
        )

        assert "s-old" not in copilot_interceptor._session_models

    def test_unpatch_clears_session_models(self, handler):
        from coolhand import copilot_interceptor

        _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        with copilot_interceptor._lock:
            copilot_interceptor._session_models["s1"] = {
                "model": "gpt-4o",
                "start": time.time(),
            }
        copilot_interceptor.unpatch()
        assert copilot_interceptor._session_models == {}


# ---------------------------------------------------------------------------
# TestHandleMessageInterception
# ---------------------------------------------------------------------------


def _assistant_message_notification(
    session_id, message_id, content, model=None, output_tokens=None
):
    return {
        "method": "session.event",
        "params": {
            "sessionId": session_id,
            "event": {
                "type": "assistant.message",
                "data": {
                    "messageId": message_id,
                    "content": content,
                    "model": model,
                    "outputTokens": output_tokens,
                },
            },
        },
    }


class TestHandleMessageInterception:
    def _prime_pending(self, copilot_interceptor, session_id, prompt="hello"):
        start = time.time() - 0.1
        req_data = {
            "method": "POST",
            "url": "copilot://session.send",
            "headers": {},
            "body": {"prompt": prompt, "sessionId": session_id},
            "timestamp": start,
        }
        with copilot_interceptor._lock:
            copilot_interceptor._pre_pending.setdefault(session_id, []).append(
                {"req_data": req_data, "start": start}
            )

    def test_handler_called_with_correct_data(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()
        self._prime_pending(copilot_interceptor, "s1", "hello")

        instance = cls()
        instance._handle_message(
            _assistant_message_notification(
                "s1", "msg-001", "world", model="gpt-4o", output_tokens=42
            )
        )

        handler.assert_called_once()
        req_data, res_data, err = handler.call_args[0]
        assert err is None
        assert req_data["url"] == "copilot://session.send"
        assert req_data["body"]["prompt"] == "hello"
        assert res_data["status_code"] == 200
        assert res_data["body"]["content"] == "world"
        assert res_data["body"]["messageId"] == "msg-001"
        assert res_data["body"]["sessionId"] == "s1"
        assert res_data["body"]["model"] == "gpt-4o"
        assert res_data["body"]["outputTokens"] == 42
        assert res_data["duration"] > 0
        assert res_data["is_streaming"] is False

    def test_pending_entry_removed_after_match(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()
        self._prime_pending(copilot_interceptor, "s1")

        instance = cls()
        instance._handle_message(
            _assistant_message_notification("s1", "msg-001", "world")
        )

        assert "s1" not in copilot_interceptor._pre_pending

    def test_original_always_called_first(self, handler):
        from coolhand import copilot_interceptor

        call_order = []

        class OrderedClient:
            def request(self, method, params=None, timeout=None):
                pass

            def _handle_message(self, message):
                call_order.append("original")

        _inject_fake_sdk(OrderedClient)
        original_handler = MagicMock(
            side_effect=lambda *a: call_order.append("coolhand")
        )
        copilot_interceptor.set_handler(original_handler)
        copilot_interceptor.patch()
        self._prime_pending(copilot_interceptor, "s1")

        instance = OrderedClient()
        instance._handle_message(
            _assistant_message_notification("s1", "msg-001", "world")
        )

        assert call_order == ["original", "coolhand"]

    def test_non_session_event_method_skips_handler(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        instance._handle_message({"method": "session.lifecycle", "params": {}})
        handler.assert_not_called()

    def test_non_assistant_event_type_skips_handler(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        instance._handle_message(
            {
                "method": "session.event",
                "params": {
                    "sessionId": "s1",
                    "event": {"type": "session.idle", "data": {}},
                },
            }
        )
        handler.assert_not_called()

    def test_response_message_with_id_skips_handler(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        instance._handle_message(
            {
                "id": "rpc-uuid-123",
                "result": {"messageId": "msg-001"},
            }
        )
        handler.assert_not_called()

    def test_no_pending_entry_skips_handler_but_original_called(self, handler):
        from coolhand import copilot_interceptor

        original_called = []

        class TrackingClient:
            async def request(self, method, params=None, timeout=None):
                return {}

            def _handle_message(self, message):
                original_called.append(True)

        _inject_fake_sdk(TrackingClient)
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = TrackingClient()
        instance._handle_message(
            _assistant_message_notification("s1", "unknown-id", "world")
        )

        handler.assert_not_called()
        assert original_called == [True]

    def test_handler_exception_does_not_break_dispatch(self, handler):
        from coolhand import copilot_interceptor

        original_called = []

        class TrackingClient:
            async def request(self, method, params=None, timeout=None):
                return {}

            def _handle_message(self, message):
                original_called.append(True)

        _inject_fake_sdk(TrackingClient)
        handler.side_effect = RuntimeError("boom")
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()
        self._prime_pending(copilot_interceptor, "s1")

        instance = TrackingClient()
        # Should not raise despite handler error
        instance._handle_message(
            _assistant_message_notification("s1", "msg-001", "world")
        )

        assert original_called == [True]

    def test_race_notification_before_patched_request_resumes(self, handler):
        """Notification arrives (via _handle_message) before patched_request stores
        the entry in _pending.  The entry lives in _pre_pending at that moment and
        must be found there so the interaction is not silently dropped."""
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        # Manually simulate the pre-await state: push to _pre_pending directly
        start = time.time() - 0.05
        req_data = {
            "method": "POST",
            "url": "copilot://session.send",
            "headers": {},
            "body": {"prompt": "hello", "sessionId": "s1"},
            "timestamp": start,
        }
        entry = {"req_data": req_data, "start": start}
        with copilot_interceptor._lock:
            copilot_interceptor._pre_pending.setdefault("s1", []).append(entry)
        # _pre_pending has the entry; _handle_message must find it there

        instance = cls()
        instance._handle_message(
            _assistant_message_notification("s1", "msg-001", "response")
        )

        # Handler must have been called despite no _pending entry
        handler.assert_called_once()
        req_d, res_d, err = handler.call_args[0]
        assert err is None
        assert req_d["body"]["prompt"] == "hello"
        assert res_d["body"]["content"] == "response"
        # pre_pending entry was consumed
        assert "s1" not in copilot_interceptor._pre_pending

    def test_stale_entries_evicted_on_any_notification(self, handler):
        """Stale cleanup runs unconditionally on every _handle_message call,
        not only when an assistant.message event is processed."""
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        stale_start = time.time() - 400
        with copilot_interceptor._lock:
            copilot_interceptor._pre_pending["s-stale"] = [
                {"req_data": {}, "start": stale_start}
            ]

        instance = cls()
        # Send a session.idle notification — NOT assistant.message
        instance._handle_message(
            {
                "method": "session.event",
                "params": {
                    "sessionId": "s1",
                    "event": {"type": "session.idle", "data": {}},
                },
            }
        )

        assert "s-stale" not in copilot_interceptor._pre_pending
        # Stale entry is now logged via handler rather than silently dropped
        handler.assert_called_once()
        req_d, res_d, err = handler.call_args[0]
        assert res_d is None
        assert "no assistant.message" in err

    def test_stale_entries_evicted_and_logged_alongside_live(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        # Insert a stale pre-pending entry alongside a live one
        stale_start = time.time() - 400
        with copilot_interceptor._lock:
            copilot_interceptor._pre_pending["s-stale"] = [
                {"req_data": {}, "start": stale_start}
            ]

        self._prime_pending(copilot_interceptor, "s1")

        instance = cls()
        instance._handle_message(
            _assistant_message_notification("s1", "msg-001", "world")
        )

        # Stale entry gone and logged; live entry also logged
        assert "s-stale" not in copilot_interceptor._pre_pending
        assert handler.call_count == 2
        # One call is the stale error, one is the live response
        errors = [c[0][2] for c in handler.call_args_list]
        assert any("no assistant.message" in (e or "") for e in errors)
        assert any(e is None for e in errors)

    def test_stale_session_params_evicted(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        stale_start = time.time() - 400
        with copilot_interceptor._lock:
            copilot_interceptor._session_params["s-old"] = {
                "params": {"systemMessage": "sys"},
                "start": stale_start,
            }

        instance = cls()
        instance._handle_message(
            {
                "method": "session.event",
                "params": {
                    "sessionId": "s1",
                    "event": {"type": "session.idle", "data": {}},
                },
            }
        )

        assert "s-old" not in copilot_interceptor._session_params
        handler.assert_not_called()

    def test_malformed_event_does_not_raise(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        # Missing nested keys — should not raise
        instance._handle_message({"method": "session.event", "params": None})
        handler.assert_not_called()


# ---------------------------------------------------------------------------
# TestEndToEnd
# ---------------------------------------------------------------------------


class TestEndToEnd:
    @pytest.mark.asyncio
    async def test_full_roundtrip(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        await instance.request(
            "session.send",
            {"sessionId": "s1", "prompt": "what is 2+2?"},
        )
        instance._handle_message(
            _assistant_message_notification("s1", "msg-001", "4", output_tokens=5)
        )

        handler.assert_called_once()
        req_data, res_data, err = handler.call_args[0]
        assert err is None
        assert req_data["body"]["prompt"] == "what is 2+2?"
        assert res_data["body"]["content"] == "4"
        assert res_data["body"]["outputTokens"] == 5
        assert res_data["status_code"] == 200
        assert res_data["duration"] > 0
        assert copilot_interceptor._pre_pending == {}

    @pytest.mark.asyncio
    async def test_multiple_concurrent_sessions(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()

        # Two different sessions with different messageIds
        async def fake_request(self, method, params=None, timeout=None):
            sid = (params or {}).get("sessionId")
            return {"messageId": f"msg-{sid}"}

        cls.request = fake_request
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        i1 = cls()
        i2 = cls()
        await i1.request("session.send", {"sessionId": "sA", "prompt": "ping"})
        await i2.request("session.send", {"sessionId": "sB", "prompt": "pong"})

        i1._handle_message(_assistant_message_notification("sA", "msg-sA", "reply-A"))
        i2._handle_message(_assistant_message_notification("sB", "msg-sB", "reply-B"))

        assert handler.call_count == 2
        contents = {c[0][1]["body"]["content"] for c in handler.call_args_list}
        assert contents == {"reply-A", "reply-B"}
        assert copilot_interceptor._pre_pending == {}


# ---------------------------------------------------------------------------
# TestGetStats
# ---------------------------------------------------------------------------


class TestGetStats:
    def test_includes_copilot_entries_when_patched(self):
        from coolhand import copilot_interceptor
        from coolhand.client import CoolhandClient

        _inject_fake_sdk()
        copilot_interceptor.patch()

        client = CoolhandClient(
            {"api_key": "test-key", "silent": True, "auto_submit": False}
        )
        stats = client.get_stats()
        libs = stats["monitoring"]["patched_libraries"]
        assert "JsonRpcClient.request" in libs
        assert "JsonRpcClient._handle_message" in libs

    def test_excludes_copilot_entries_when_not_patched(self):
        from coolhand.client import CoolhandClient

        client = CoolhandClient(
            {"api_key": "test-key", "silent": True, "auto_submit": False}
        )
        stats = client.get_stats()
        libs = stats["monitoring"]["patched_libraries"]
        assert "JsonRpcClient.request" not in libs
        assert "JsonRpcClient._handle_message" not in libs


# ---------------------------------------------------------------------------
# TestKwargsForwarding — SDK 1.0 compatibility: on_response_inline forwarding
# ---------------------------------------------------------------------------


class TestKwargsForwarding:
    """Verify that patched_request forwards **kwargs to _original_request.

    github-copilot-sdk 1.0 added the keyword-only parameter on_response_inline
    to JsonRpcClient.request. The patch must forward it (and any future kwargs)
    transparently so callers don't receive a TypeError.
    """

    def _make_recording_client(self):
        """Fake client that records the kwargs passed to request()."""
        recorded = []

        class RecordingClient:
            async def request(self_inner, method, params=None, timeout=None, **kwargs):
                recorded.append(kwargs)
                return {"messageId": "msg-001"}

            def _handle_message(self_inner, message):
                pass

        return RecordingClient, recorded

    @pytest.mark.asyncio
    async def test_kwargs_forwarded_no_handler(self):
        from coolhand import copilot_interceptor

        cls, recorded = self._make_recording_client()
        _inject_fake_sdk(cls)
        copilot_interceptor.patch()

        sentinel = object()
        instance = cls()
        await instance.request("session.send", {}, on_response_inline=sentinel)

        assert len(recorded) == 1
        assert recorded[0].get("on_response_inline") is sentinel

    @pytest.mark.asyncio
    async def test_kwargs_forwarded_session_create(self, handler):
        from coolhand import copilot_interceptor

        cls, recorded = self._make_recording_client()
        _inject_fake_sdk(cls)
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        sentinel = object()
        instance = cls()
        await instance.request(
            "session.create",
            {"sessionId": "s1"},
            on_response_inline=sentinel,
        )

        assert len(recorded) == 1
        assert recorded[0].get("on_response_inline") is sentinel

    @pytest.mark.asyncio
    async def test_kwargs_forwarded_other_method(self, handler):
        from coolhand import copilot_interceptor

        cls, recorded = self._make_recording_client()
        _inject_fake_sdk(cls)
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        sentinel = object()
        instance = cls()
        await instance.request("models.list", {}, on_response_inline=sentinel)

        assert len(recorded) == 1
        assert recorded[0].get("on_response_inline") is sentinel

    @pytest.mark.asyncio
    async def test_kwargs_forwarded_session_send(self, handler):
        from coolhand import copilot_interceptor

        cls, recorded = self._make_recording_client()
        _inject_fake_sdk(cls)
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        sentinel = object()
        instance = cls()
        await instance.request(
            "session.send",
            {"sessionId": "s1", "prompt": "hi"},
            on_response_inline=sentinel,
        )

        assert len(recorded) == 1
        assert recorded[0].get("on_response_inline") is sentinel
        assert "s1" in copilot_interceptor._pre_pending


# ---------------------------------------------------------------------------
# TestSDKVersionCompatibility
#
# Verifies that the patched_request wrapper correctly forwards unknown keyword
# arguments (specifically on_response_inline, added in github-copilot-sdk 1.0)
# to the original method, and that both SDK generations produce identical logs.
# ---------------------------------------------------------------------------


class TestSDKVersionCompatibility:
    @pytest.mark.asyncio
    async def test_v1_session_create_with_on_response_inline_does_not_raise(
        self, handler
    ):
        """patched_request must not raise TypeError when called with on_response_inline.

        Copilot SDK 1.0 passes on_response_inline on every session.create call.
        Without **kwargs forwarding in patched_request this raises TypeError.
        """
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk(_make_fake_client_class_v1())
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        await instance.request(
            "session.create",
            {"sessionId": "s1", "systemMessage": {"content": "sys"}},
            on_response_inline=lambda x: None,
        )

        handler.assert_not_called()  # session.create never calls handler directly

    @pytest.mark.asyncio
    async def test_v1_session_send_with_extra_kwargs_does_not_raise(self, handler):
        """Extra kwargs on session.send are forwarded without error."""
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk(_make_fake_client_class_v1())
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        await instance.request(
            "session.send",
            {"sessionId": "s1", "prompt": "hello"},
            on_response_inline=lambda x: None,
        )

        assert "s1" in copilot_interceptor._pre_pending

    @pytest.mark.asyncio
    async def test_v1_on_response_inline_forwarded_to_original(self, handler):
        """The on_response_inline callback reaches the original request method."""
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk(_make_fake_client_class_v1())
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        sentinel = object()
        instance = cls()
        await instance.request(
            "session.create",
            {"sessionId": "s1"},
            on_response_inline=sentinel,
        )

        assert cls.last_kwargs["on_response_inline"] is sentinel

    @pytest.mark.asyncio
    async def test_v1_no_handler_passthrough_forwards_kwargs(self):
        """Fast-path (no handler) also forwards kwargs to the original method."""
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk(_make_fake_client_class_v1())
        copilot_interceptor.patch()  # no handler set

        sentinel = object()
        instance = cls()
        await instance.request(
            "session.create",
            {"sessionId": "s1"},
            on_response_inline=sentinel,
        )

        assert cls.last_kwargs["on_response_inline"] is sentinel

    @pytest.mark.asyncio
    async def test_v1_error_path_forwards_kwargs(self, handler):
        """kwargs are forwarded even when the original raises, and handler is called."""
        from coolhand import copilot_interceptor

        received_kwargs = {}

        class ErrorClientV1:
            async def request(
                self, method, params=None, timeout=None, *, on_response_inline=None
            ):
                received_kwargs["on_response_inline"] = on_response_inline
                raise RuntimeError("rpc failed")

            def _handle_message(self, message):
                pass

        _inject_fake_sdk(ErrorClientV1)
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        sentinel = object()
        instance = ErrorClientV1()
        with pytest.raises(RuntimeError, match="rpc failed"):
            await instance.request(
                "session.send",
                {"sessionId": "s1", "prompt": "hi"},
                on_response_inline=sentinel,
            )

        assert received_kwargs["on_response_inline"] is sentinel
        handler.assert_called_once()
        _, res_data, err = handler.call_args[0]
        assert res_data is None
        assert "rpc failed" in err

    @pytest.mark.asyncio
    async def test_v0_and_v1_produce_identical_logs(self):
        """Both SDK generations must emit structurally identical request/response logs.

        The on_response_inline kwarg is an SDK-internal callback; it must not
        leak into or alter the captured log data.
        """
        from coolhand import copilot_interceptor

        def _reset_interceptor():
            copilot_interceptor._patched = False
            copilot_interceptor._original_request = None
            copilot_interceptor._original_handle_message = None
            copilot_interceptor._handler = None
            with copilot_interceptor._lock:
                copilot_interceptor._pre_pending.clear()
                copilot_interceptor._session_params.clear()
                copilot_interceptor._session_models.clear()

        # --- v0 (0.1.x) run ---
        _reset_interceptor()
        captured_v0: dict = {}

        def capture_v0(req, res, err):
            captured_v0["req"] = req
            captured_v0["res"] = res

        cls_v0 = _inject_fake_sdk(_make_fake_client_class())
        copilot_interceptor.set_handler(capture_v0)
        copilot_interceptor.patch()

        inst_v0 = cls_v0()
        await inst_v0.request(
            "session.create",
            {"sessionId": "s1", "systemMessage": {"content": "sys"}, "model": "gpt-4o"},
        )
        await inst_v0.request("session.send", {"sessionId": "s1", "prompt": "hello"})
        inst_v0._handle_message(
            _assistant_message_notification("s1", "msg-001", "world", model="gpt-4o")
        )

        _remove_fake_sdk()

        # --- v1 (1.0.x) run ---
        _reset_interceptor()
        captured_v1: dict = {}

        def capture_v1(req, res, err):
            captured_v1["req"] = req
            captured_v1["res"] = res

        cls_v1 = _inject_fake_sdk(_make_fake_client_class_v1())
        copilot_interceptor.set_handler(capture_v1)
        copilot_interceptor.patch()

        inst_v1 = cls_v1()
        # SDK 1.0 passes on_response_inline on session.create
        await inst_v1.request(
            "session.create",
            {"sessionId": "s1", "systemMessage": {"content": "sys"}, "model": "gpt-4o"},
            on_response_inline=lambda x: None,
        )
        await inst_v1.request("session.send", {"sessionId": "s1", "prompt": "hello"})
        inst_v1._handle_message(
            _assistant_message_notification("s1", "msg-001", "world", model="gpt-4o")
        )

        req_v0 = captured_v0["req"]
        req_v1 = captured_v1["req"]
        res_v0 = captured_v0["res"]
        res_v1 = captured_v1["res"]

        assert req_v0["url"] == req_v1["url"]
        assert req_v0["method"] == req_v1["method"]
        assert req_v0["body"]["prompt"] == req_v1["body"]["prompt"]
        assert req_v0["body"]["sessionId"] == req_v1["body"]["sessionId"]
        assert req_v0["body"]["systemMessage"] == req_v1["body"]["systemMessage"]
        assert req_v0["body"]["model"] == req_v1["body"]["model"]
        assert res_v0["status_code"] == res_v1["status_code"]
        assert res_v0["body"]["content"] == res_v1["body"]["content"]
        assert res_v0["body"]["messageId"] == res_v1["body"]["messageId"]
        assert res_v0["body"]["sessionId"] == res_v1["body"]["sessionId"]
        assert res_v0["body"]["model"] == res_v1["body"]["model"]
        assert res_v0["is_streaming"] == res_v1["is_streaming"]


# ---------------------------------------------------------------------------
# TestNewEventTypes
#
# Verifies that event types added in github-copilot-sdk 1.0 pass through the
# _handle_message interceptor without errors and without spuriously calling the
# handler (they are not assistant.message completions).
# ---------------------------------------------------------------------------


class TestNewEventTypes:
    def _make_v1_notification(self, session_id, event_type, data=None):
        return {
            "method": "session.event",
            "params": {
                "sessionId": session_id,
                "event": {
                    "type": event_type,
                    "data": data or {},
                },
            },
        }

    def test_assistant_reasoning_event_does_not_call_handler(self, handler):
        """assistant.reasoning is a new 1.0 event type; interceptor must ignore it."""
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        instance._handle_message(
            self._make_v1_notification(
                "s1", "assistant.reasoning", {"content": "thinking step"}
            )
        )

        handler.assert_not_called()

    def test_assistant_reasoning_delta_does_not_call_handler(self, handler):
        """assistant.reasoning.delta (streaming chunk) must not trigger handler."""
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        instance._handle_message(
            self._make_v1_notification(
                "s1", "assistant.reasoning.delta", {"delta": "..."}
            )
        )

        handler.assert_not_called()

    def test_assistant_message_delta_does_not_call_handler(self, handler):
        """assistant.message.delta (streaming chunk) must not trigger handler."""
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        instance._handle_message(
            self._make_v1_notification(
                "s1", "assistant.message.delta", {"delta": "partial"}
            )
        )

        handler.assert_not_called()

    def test_unknown_event_type_does_not_raise(self, handler):
        """Any future unknown event type must not raise."""
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        instance._handle_message(
            self._make_v1_notification("s1", "future.unknown.event.type", {})
        )

        handler.assert_not_called()

    def test_external_tool_requested_does_not_call_handler(self, handler):
        """external_tool.requested is a new v3-protocol event in SDK 1.0."""
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        instance._handle_message(
            self._make_v1_notification(
                "s1", "external_tool.requested", {"toolName": "bash", "input": "ls"}
            )
        )

        handler.assert_not_called()

    def test_new_event_types_do_not_corrupt_pending_state(self, handler):
        """Interleaved new-event-type notifications must not drain _pre_pending."""
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        start = time.time() - 0.05
        req_data = {
            "method": "POST",
            "url": "copilot://session.send",
            "headers": {},
            "body": {"prompt": "hi", "sessionId": "s1"},
            "timestamp": start,
        }
        with copilot_interceptor._lock:
            copilot_interceptor._pre_pending.setdefault("s1", []).append(
                {"req_data": req_data, "start": start}
            )

        instance = cls()
        noise_events = (
            "assistant.reasoning",
            "assistant.message.delta",
            "session.idle",
        )
        for event_type in noise_events:
            instance._handle_message(self._make_v1_notification("s1", event_type, {}))

        assert "s1" in copilot_interceptor._pre_pending
        handler.assert_not_called()

        instance._handle_message(
            _assistant_message_notification("s1", "msg-001", "done")
        )

        handler.assert_called_once()
        assert "s1" not in copilot_interceptor._pre_pending


# ---------------------------------------------------------------------------
# TestAssistantUsageEvent
# ---------------------------------------------------------------------------


def _assistant_usage_notification(
    session_id,
    input_tokens=0,
    output_tokens=0,
    cache_read_tokens=0,
    cache_write_tokens=0,
    reasoning_tokens=0,
    cost=0.0,
):
    return {
        "method": "session.event",
        "params": {
            "sessionId": session_id,
            "event": {
                "type": "assistant.usage",
                "data": {
                    "inputTokens": input_tokens,
                    "outputTokens": output_tokens,
                    "cacheReadTokens": cache_read_tokens,
                    "cacheWriteTokens": cache_write_tokens,
                    "reasoningTokens": reasoning_tokens,
                    "cost": cost,
                },
            },
        },
    }


class TestAssistantUsageEvent:
    def _prime_pending(self, copilot_interceptor, session_id, prompt="hello"):
        start = time.time() - 0.1
        req_data = {
            "method": "POST",
            "url": "copilot://session.send",
            "headers": {},
            "body": {"prompt": prompt, "sessionId": session_id},
            "timestamp": start,
        }
        with copilot_interceptor._lock:
            copilot_interceptor._pre_pending.setdefault(session_id, []).append(
                {"req_data": req_data, "start": start}
            )

    def test_usage_event_merged_into_message_body(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()
        self._prime_pending(copilot_interceptor, "s1")

        instance = cls()
        instance._handle_message(
            _assistant_usage_notification(
                "s1",
                input_tokens=8441,
                output_tokens=134,
                cache_read_tokens=0,
                cache_write_tokens=8431,
                reasoning_tokens=102,
                cost=0.33,
            )
        )
        instance._handle_message(
            _assistant_message_notification("s1", "msg-001", "world", output_tokens=134)
        )

        handler.assert_called_once()
        _, res_data, err = handler.call_args[0]
        assert err is None
        assert res_data["body"]["inputTokens"] == 8441
        assert res_data["body"]["outputTokens"] == 134
        assert res_data["body"]["cacheReadTokens"] == 0
        assert res_data["body"]["cacheWriteTokens"] == 8431
        assert res_data["body"]["reasoningTokens"] == 102
        assert res_data["body"]["cost"] == 0.33
        assert res_data["body"]["content"] == "world"

    def test_usage_event_consumed_after_merge(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()
        self._prime_pending(copilot_interceptor, "s1")

        instance = cls()
        instance._handle_message(_assistant_usage_notification("s1", input_tokens=100))
        instance._handle_message(
            _assistant_message_notification("s1", "msg-001", "world")
        )

        with copilot_interceptor._lock:
            assert "s1" not in copilot_interceptor._session_usage

    def test_message_without_preceding_usage_still_works(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()
        self._prime_pending(copilot_interceptor, "s1")

        instance = cls()
        instance._handle_message(
            _assistant_message_notification(
                "s1", "msg-001", "response", output_tokens=50
            )
        )

        handler.assert_called_once()
        _, res_data, err = handler.call_args[0]
        assert err is None
        assert res_data["body"]["content"] == "response"
        assert res_data["body"]["outputTokens"] == 50
        assert "inputTokens" not in res_data["body"]

    def test_usage_not_applied_to_wrong_session(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()
        self._prime_pending(copilot_interceptor, "s2")

        instance = cls()
        # Usage arrives for s1, but message arrives for s2
        instance._handle_message(_assistant_usage_notification("s1", input_tokens=999))
        instance._handle_message(
            _assistant_message_notification("s2", "msg-002", "hello")
        )

        handler.assert_called_once()
        _, res_data, _ = handler.call_args[0]
        assert "inputTokens" not in res_data["body"]

    def test_stale_usage_evicted_by_sweep(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        # Inject a stale usage entry directly
        with copilot_interceptor._lock:
            copilot_interceptor._session_usage["s-stale"] = {
                "data": {"inputTokens": 1},
                "start": time.time()
                - (copilot_interceptor.COPILOT_INTERCEPTOR_PENDING_TTL_SECONDS + 1),
            }

        # Any notification triggers _sweep_stale()
        instance = cls()
        instance._handle_message(
            _assistant_message_notification("s-other", "msg-x", "hi")
        )

        with copilot_interceptor._lock:
            assert "s-stale" not in copilot_interceptor._session_usage


class TestRedTeamHardening:
    """Findings from the v0.7.2 whole-package review."""

    @pytest.mark.asyncio
    async def test_request_headers_not_duplicated_unmasked_in_body(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        instance = cls()
        await instance.request(
            "session.send",
            {
                "sessionId": "s1",
                "prompt": "hi",
                "requestHeaders": {"Authorization": "Bearer sk-live-secret-value"},
            },
        )

        req_data = copilot_interceptor._pre_pending["s1"][0]["req_data"]
        assert req_data["headers"] == {"Authorization": "Bearer sk-live-secret-value"}
        # The raw values still reach the handler via "headers" (masked downstream by
        # log_interaction) but must not ride along a second time inside the body.
        assert "requestHeaders" not in req_data["body"]
        assert req_data["body"]["prompt"] == "hi"

    @pytest.mark.asyncio
    async def test_raising_handler_does_not_mask_sdk_error(self):
        from coolhand import copilot_interceptor

        class FailingClient:
            async def request(self, method, params=None, timeout=None, **kwargs):
                raise ConnectionError("sdk transport down")

            def _handle_message(self, message):
                pass

        _inject_fake_sdk(FailingClient)
        copilot_interceptor.set_handler(
            MagicMock(side_effect=RuntimeError("handler bug"))
        )
        copilot_interceptor.patch()

        with pytest.raises(ConnectionError, match="sdk transport down"):
            await FailingClient().request("session.send", {"sessionId": "s1"})

    def test_sweep_failure_does_not_break_message_handling(self, handler, monkeypatch):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()
        monkeypatch.setattr(
            copilot_interceptor,
            "_sweep_stale",
            MagicMock(side_effect=RuntimeError("sweep bug")),
        )

        # Must not raise on the SDK's reader thread
        cls()._handle_message(_assistant_message_notification("s1", "m1", "hi"))


# ---------------------------------------------------------------------------
# send_and_wait (session.sendAndWait): one record per model call in the turn
# ---------------------------------------------------------------------------


def _make_send_and_wait_client(messages, session_id="s1"):
    """A fake client whose sendAndWait emits assistant.message events while the
    RPC is still open, like the runtime does for a tool loop."""

    class SendAndWaitClient:
        async def request(self, method, params=None, timeout=None, **kwargs):
            if method == "session.sendAndWait":
                for i, content in enumerate(messages):
                    # Dispatch through the (patched) class attribute, as the
                    # SDK's reader does.
                    self._handle_message(
                        _assistant_message_notification(
                            session_id, f"msg-{i}", content, model="gpt-4o"
                        )
                    )
            return {"messageId": "msg-ack"}

        def _handle_message(self, message):
            pass

    return SendAndWaitClient


class TestSendAndWait:
    @pytest.mark.asyncio
    async def test_send_and_wait_is_captured(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk(_make_send_and_wait_client(["the plan"]))
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        await cls().request("session.sendAndWait", {"sessionId": "s1", "prompt": "go"})

        handler.assert_called_once()
        req_data, res_data, err = handler.call_args[0]
        assert err is None
        assert req_data["url"] == "copilot://session.send"
        assert req_data["body"]["prompt"] == "go"
        assert res_data["body"]["content"] == "the plan"
        assert res_data["body"]["sessionId"] == "s1"
        assert "s1" not in copilot_interceptor._pre_pending

    @pytest.mark.asyncio
    async def test_every_assistant_message_in_the_turn_is_logged(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk(_make_send_and_wait_client(["one", "two", "the plan"]))
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        await cls().request("session.sendAndWait", {"sessionId": "s1", "prompt": "go"})

        assert handler.call_count == 3
        contents = [c[0][1]["body"]["content"] for c in handler.call_args_list]
        assert contents == ["one", "two", "the plan"]
        assert all(c[0][2] is None for c in handler.call_args_list)
        assert all(c[0][0]["body"]["prompt"] == "go" for c in handler.call_args_list)
        # Later calls are timed from the previous message, not the request.
        first_req, first_res, _ = handler.call_args_list[0][0]
        _, second_res, _ = handler.call_args_list[1][0]
        second_req = handler.call_args_list[1][0][0]
        assert first_req["timestamp"] <= first_res["timestamp"]
        assert second_req["timestamp"] == first_res["timestamp"]
        assert second_res["duration"] == pytest.approx(
            second_res["timestamp"] - first_res["timestamp"]
        )
        assert "s1" not in copilot_interceptor._pre_pending

    @pytest.mark.asyncio
    async def test_plain_session_send_still_logs_only_first_message(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()
        instance = cls()

        await instance.request("session.send", {"sessionId": "s1", "prompt": "go"})
        instance._handle_message(_assistant_message_notification("s1", "m1", "one"))
        instance._handle_message(_assistant_message_notification("s1", "m2", "two"))

        handler.assert_called_once()

    @pytest.mark.asyncio
    async def test_response_body_exposes_message_id_as_id(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk(_make_send_and_wait_client(["the plan"]))
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        await cls().request("session.sendAndWait", {"sessionId": "s1", "prompt": "go"})

        body = handler.call_args[0][1]["body"]
        assert body["id"] == "msg-0"
        assert body["messageId"] == "msg-0"

    def test_existing_id_is_not_overwritten(self, handler):
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()
        TestHandleMessageInterception()._prime_pending(copilot_interceptor, "s1")
        msg = _assistant_message_notification("s1", "msg-001", "hi")
        msg["params"]["event"]["data"]["id"] = "provider-id"

        cls()._handle_message(msg)

        assert handler.call_args[0][1]["body"]["id"] == "provider-id"

    @pytest.mark.asyncio
    async def test_no_message_logs_error_via_fallback(self, handler, monkeypatch):
        import asyncio

        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk(_make_send_and_wait_client([]))
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()
        monkeypatch.setattr(
            copilot_interceptor, "COPILOT_INTERCEPTOR_FALLBACK_TIMEOUT", 0
        )

        await cls().request("session.sendAndWait", {"sessionId": "s1", "prompt": "hi"})
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        handler.assert_called_once()
        _, res_data, err = handler.call_args[0]
        assert res_data is None
        assert "no assistant.message" in err

    @pytest.mark.asyncio
    async def test_late_message_after_fallback_is_delivered_once(
        self, handler, monkeypatch
    ):
        import asyncio

        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk(_make_send_and_wait_client([]))
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()
        monkeypatch.setattr(
            copilot_interceptor, "COPILOT_INTERCEPTOR_FALLBACK_TIMEOUT", 0
        )
        instance = cls()

        await instance.request(
            "session.sendAndWait", {"sessionId": "s1", "prompt": "hi"}
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        instance._handle_message(_assistant_message_notification("s1", "m1", "late"))
        instance._handle_message(_assistant_message_notification("s1", "m2", "extra"))

        # error record, then exactly one success record; the entry is consumed
        assert handler.call_count == 2
        assert handler.call_args_list[1][0][1]["body"]["content"] == "late"
        assert "s1" not in copilot_interceptor._pre_pending

    @pytest.mark.asyncio
    async def test_cancelled_turn_does_not_absorb_the_next_turns_messages(
        self, handler
    ):
        import asyncio

        from coolhand import copilot_interceptor

        class Cancellable:
            async def request(self, method, params=None, timeout=None, **kwargs):
                if params["prompt"] == "cancel-me":
                    raise asyncio.CancelledError()
                self._handle_message(
                    _assistant_message_notification("s1", "m1", "answer")
                )
                return {"messageId": "ack"}

            def _handle_message(self, message):
                pass

        _inject_fake_sdk(Cancellable)
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        with pytest.raises(asyncio.CancelledError):
            await Cancellable().request(
                "session.sendAndWait", {"sessionId": "s1", "prompt": "cancel-me"}
            )
        assert "s1" not in copilot_interceptor._pre_pending

        await Cancellable().request(
            "session.sendAndWait", {"sessionId": "s1", "prompt": "next"}
        )

        handler.assert_called_once()
        assert handler.call_args[0][0]["body"]["prompt"] == "next"
        assert handler.call_args[0][1]["body"]["content"] == "answer"

    def test_server_url_query_secrets_are_redacted_in_session_config(self):
        from coolhand import copilot_interceptor

        redacted = copilot_interceptor._redact_session_config(
            {"mcpServers": {"s": {"serverUrl": "https://m.example/sse?api_key=SECRET"}}}
        )
        assert "SECRET" not in str(redacted)

    @pytest.mark.asyncio
    async def test_empty_turn_does_not_consume_the_next_turns_message(self, handler):
        from coolhand import copilot_interceptor

        class EmptyThenAnswer:
            async def request(self, method, params=None, timeout=None, **kwargs):
                if params["prompt"] == "B":
                    self._handle_message(
                        _assistant_message_notification("s1", "mB", "answer to B")
                    )
                return {"messageId": "ack"}

            def _handle_message(self, message):
                pass

        _inject_fake_sdk(EmptyThenAnswer)
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()
        client = EmptyThenAnswer()

        # Turn A returns without a single assistant.message.
        await client.request("session.sendAndWait", {"sessionId": "s1", "prompt": "A"})
        await client.request("session.sendAndWait", {"sessionId": "s1", "prompt": "B"})

        calls = [
            (c[0][0]["body"]["prompt"], c[0][1], c[0][2])
            for c in handler.call_args_list
        ]
        # A is reported as unanswered; B's message is logged against B, not A.
        assert calls[0] == ("A", None, "no assistant.message event received")
        assert calls[1][0] == "B"
        assert calls[1][1]["body"]["content"] == "answer to B"
        assert calls[1][2] is None
        assert len(calls) == 2

    def test_stdio_mcp_args_are_redacted(self):
        from coolhand import copilot_interceptor

        redacted = copilot_interceptor._redact_session_config(
            {
                "mcpServers": {
                    "s": {
                        "command": "npx",
                        "args": [
                            "-y",
                            "some-mcp",
                            "--token",
                            "ARG1",
                            "--api-key=ARG2",
                            "--password",
                            "ARG3",
                            "--header",
                            "Authorization: Bearer ARG4",
                            "--url",
                            "https://u:ARG5@m.example/sse?access_key=ARG6&ok=1",
                            "--port",
                            "8080",
                        ],
                    }
                }
            }
        )
        args = redacted["mcpServers"]["s"]["args"]
        assert "ARG" not in str(args)
        # Non-secret arguments survive.
        assert args[:2] == ["-y", "some-mcp"]
        assert "8080" in args
        assert "ok=1" in str(args)
        assert "--header" in args

    @pytest.mark.asyncio
    async def test_abandoned_turn_already_reported_by_fallback_is_not_reported_twice(
        self, handler, monkeypatch
    ):
        import asyncio

        from coolhand import copilot_interceptor

        class Silent:
            async def request(self, method, params=None, timeout=None, **kwargs):
                return {"messageId": "ack"}

            def _handle_message(self, message):
                pass

        _inject_fake_sdk(Silent)
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()
        monkeypatch.setattr(
            copilot_interceptor, "COPILOT_INTERCEPTOR_FALLBACK_TIMEOUT", 0
        )
        client = Silent()
        await client.request("session.sendAndWait", {"sessionId": "s1", "prompt": "A"})
        await asyncio.sleep(0.01)  # fallback fires: A reported once
        await client.request("session.sendAndWait", {"sessionId": "s1", "prompt": "B"})

        prompts = [c[0][0]["body"]["prompt"] for c in handler.call_args_list]
        assert prompts.count("A") == 1

    def test_stdio_args_other_forms_are_redacted(self):
        from coolhand import copilot_interceptor

        args = copilot_interceptor._redact_args(
            [
                "--header=Authorization: Bearer ARG1",
                "--url=https://user:ARG2@host/x",
                "--server-url=https://h/x?token=ARG3",
                "-e",
                "GITHUB_TOKEN=ARG4",
                "--env",
                "API_KEY=ARG5",
                "TOKEN=ARG6",
                "-e",
                "LOG_LEVEL=debug",
            ]
        )
        assert "ARG" not in str(args)
        assert "LOG_LEVEL=debug" in args

    def test_stdio_arg_secret_starting_with_a_dash_is_redacted(self):
        from coolhand import copilot_interceptor

        args = copilot_interceptor._redact_args(
            ["--password", "-abc123SECRET", "--api-key", "-x9y8SECRET", "--port", "1"]
        )
        assert "SECRET" not in str(args)
        assert args[-2:] == ["--port", "1"]

    def test_stdio_args_counters_and_boolean_flags_are_not_swallowed(self):
        from coolhand import copilot_interceptor

        args = copilot_interceptor._redact_args(
            [
                "--max-tokens",
                "100",
                "--tokenizer",
                "gpt2",
                "--use-token",
                "--port",
                "8080",
            ]
        )
        assert args == [
            "--max-tokens",
            "100",
            "--tokenizer",
            "gpt2",
            "--use-token",
            "--port",
            "8080",
        ]

    @pytest.mark.asyncio
    async def test_failure_after_messages_does_not_log_request_error(self, handler):
        from coolhand import copilot_interceptor

        class FailingAfterMessages:
            async def request(self, method, params=None, timeout=None, **kwargs):
                self._handle_message(_assistant_message_notification("s1", "m1", "x"))
                raise TimeoutError("turn timed out")

            def _handle_message(self, message):
                pass

        _inject_fake_sdk(FailingAfterMessages)
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        with pytest.raises(TimeoutError):
            await FailingAfterMessages().request(
                "session.sendAndWait", {"sessionId": "s1", "prompt": "go"}
            )

        handler.assert_called_once()
        assert handler.call_args[0][2] is None
        assert "s1" not in copilot_interceptor._pre_pending

    @pytest.mark.asyncio
    async def test_failure_before_any_message_logs_error(self, handler):
        from coolhand import copilot_interceptor

        class FailingClient:
            async def request(self, method, params=None, timeout=None, **kwargs):
                raise ConnectionError("down")

            def _handle_message(self, message):
                pass

        _inject_fake_sdk(FailingClient)
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        with pytest.raises(ConnectionError):
            await FailingClient().request(
                "session.sendAndWait", {"sessionId": "s1", "prompt": "go"}
            )

        handler.assert_called_once()
        assert handler.call_args[0][2] == "down"

    def test_long_turn_is_not_evicted_while_messages_keep_arriving(
        self, handler, monkeypatch
    ):
        """An open sendAndWait entry older than the TTL survives the stale sweep
        as long as it produced a message recently, and is not reported as
        unanswered when finally evicted."""
        from coolhand import copilot_interceptor

        cls = _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()
        ttl = copilot_interceptor.COPILOT_INTERCEPTOR_PENDING_TTL_SECONDS
        now = time.time()
        entry = {
            "req_data": {"body": {"prompt": "go"}, "timestamp": now - ttl - 60},
            "start": now - ttl - 60,
            "last_end": now - 1,
            "multi": True,
            "messages": 5,
            "logged": False,
        }
        with copilot_interceptor._lock:
            copilot_interceptor._pre_pending["s1"] = [entry]

        cls()._handle_message(
            {"method": "session.event", "params": {"sessionId": "x", "event": {}}}
        )
        assert copilot_interceptor._pre_pending["s1"] == [entry]

        entry["last_end"] = now - ttl - 1
        cls()._handle_message(
            {"method": "session.event", "params": {"sessionId": "x", "event": {}}}
        )
        assert "s1" not in copilot_interceptor._pre_pending
        handler.assert_not_called()


class TestErrorPathDuration:
    """A failed or unanswered call reports the time it ran, never 0."""

    @pytest.mark.asyncio
    async def test_request_failure_reports_the_elapsed_time(self, handler):
        from coolhand import copilot_interceptor

        class FailingClient:
            async def request(self, method, params=None, timeout=None, **kwargs):
                await asyncio.sleep(0.15)
                raise ConnectionError("connection reset")

            def _handle_message(self, message):
                pass

        cls = _inject_fake_sdk(FailingClient)
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        with pytest.raises(ConnectionError):
            await cls().request("session.send", {"sessionId": "s1", "prompt": "hi"})

        req_data, res_data, err = handler.call_args[0]
        assert res_data is None
        assert "connection reset" in err
        assert 0.15 <= req_data["duration"] < 5

    def test_unanswered_entry_reports_the_time_it_waited(self, handler):
        from coolhand import copilot_interceptor

        _inject_fake_sdk()
        copilot_interceptor.set_handler(handler)
        copilot_interceptor.patch()

        copilot_interceptor._log_no_response(
            {
                "req_data": {"url": "copilot://session.send"},
                "started": time.perf_counter() - 2,
            }
        )

        req_data, res_data, err = handler.call_args[0]
        assert res_data is None
        assert "no assistant.message" in err
        assert 2 <= req_data["duration"] < 7
