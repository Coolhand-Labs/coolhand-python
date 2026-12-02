"""Capture preparation must never prevent the provider request from being sent."""

import asyncio
import importlib
from unittest.mock import AsyncMock, MagicMock

import pytest
import requests

from coolhand import httpx_interceptor as interceptor

URL = "https://api.openai.com/v1/chat/completions"

# Module globals holding each client's real ``send``, keyed by (module, is_async).
ORIGINAL_SEND = {
    ("httpx", False): "_original_send",
    ("httpx", True): "_original_async_send",
    ("httpx2", False): "_original_httpx2_send",
    ("httpx2", True): "_original_httpx2_async_send",
}


@pytest.fixture(autouse=True)
def reset_interceptor():
    interceptor.unpatch()
    interceptor.set_handler(None)
    yield
    interceptor.unpatch()
    interceptor.set_handler(None)


def fail_preparation(monkeypatch, request, failure):
    if failure == "headers":
        headers = MagicMock()
        headers.keys.side_effect = ValueError("cannot capture headers")
        monkeypatch.setattr(request, "headers", headers)
    else:
        monkeypatch.setattr(
            interceptor,
            "attach_snapshot",
            MagicMock(side_effect=ValueError("cannot snapshot context")),
        )


@pytest.mark.parametrize("client_module", ["httpx", "httpx2"])
@pytest.mark.parametrize("async_send", [False, True])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("failure", ["headers", "snapshot"])
@pytest.mark.asyncio
async def test_httpx_preamble_failure_preserves_response(
    monkeypatch, client_module, async_send, stream, failure
):
    module = importlib.import_module(client_module)
    response = module.Response(
        200,
        content=b"data: ready\n\n",
        headers={"content-type": "text/event-stream" if stream else "text/plain"},
    )
    request = module.Request("POST", URL)
    handler = MagicMock()
    interceptor.set_handler(handler)
    interceptor.patch()
    original = (
        AsyncMock(return_value=response)
        if async_send
        else MagicMock(return_value=response)
    )
    monkeypatch.setattr(interceptor, ORIGINAL_SEND[client_module, async_send], original)
    with monkeypatch.context() as preparation:
        fail_preparation(preparation, request, failure)
        if async_send:
            async with module.AsyncClient() as client:
                result = await client.send(request, stream=stream)
                assert [chunk async for chunk in result.aiter_bytes()] == [
                    b"data: ready\n\n"
                ]
                await result.aclose()
        else:
            with module.Client() as client:
                result = client.send(request, stream=stream)
                assert list(result.iter_bytes()) == [b"data: ready\n\n"]
                result.close()

    assert result is response
    assert response.is_closed
    original.assert_called_once_with(client, request, stream=stream)
    handler.assert_not_called()
    assert not interceptor._intercepting.get()

    # A failed preamble must not leave the next request's capture disabled.
    original.return_value = module.Response(200, json={"ok": True})
    if async_send:
        async with module.AsyncClient() as client:
            await client.send(module.Request("POST", URL))
    else:
        with module.Client() as client:
            client.send(module.Request("POST", URL))
    handler.assert_called_once()


@pytest.mark.parametrize("client_module", ["httpx", "httpx2"])
@pytest.mark.parametrize("async_send", [False, True])
@pytest.mark.parametrize("error_type", [OSError, asyncio.CancelledError])
@pytest.mark.asyncio
async def test_httpx_preamble_failure_preserves_transport_error(
    monkeypatch, client_module, async_send, error_type
):
    module = importlib.import_module(client_module)
    error = error_type("provider failed")
    original = (
        AsyncMock(side_effect=error) if async_send else MagicMock(side_effect=error)
    )
    interceptor.set_handler(handler := MagicMock())
    interceptor.patch()
    monkeypatch.setattr(interceptor, ORIGINAL_SEND[client_module, async_send], original)
    monkeypatch.setattr(
        interceptor, "attach_snapshot", MagicMock(side_effect=ValueError)
    )
    with pytest.raises(error_type) as raised:
        if async_send:
            async with module.AsyncClient() as client:
                await client.send(module.Request("POST", URL))
        else:
            with module.Client() as client:
                client.send(module.Request("POST", URL))
    assert raised.value is error
    # The provider error must not read as caused by the capture failure.
    assert raised.value.__context__ is None
    original.assert_called_once()
    handler.assert_not_called()
    assert not interceptor._intercepting.get()


@pytest.mark.parametrize("failure", ["headers", "snapshot"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("transport_error", [False, True])
def test_requests_preamble_failure_preserves_transport(
    monkeypatch, failure, stream, transport_error
):
    request = requests.Request("POST", URL, json={"model": "stub"}).prepare()
    response = requests.Response()
    response.status_code = 200
    response._content = b"ready"
    response._content_consumed = True
    error = OSError("provider failed")
    original = MagicMock(
        return_value=response, side_effect=error if transport_error else None
    )
    interceptor.set_handler(handler := MagicMock())
    interceptor.patch()
    monkeypatch.setattr(interceptor, "_original_requests_send", original)
    with monkeypatch.context() as preparation:
        fail_preparation(preparation, request, failure)
        with requests.Session() as session:
            if transport_error:
                with pytest.raises(OSError) as raised:
                    session.send(request, stream=stream)
                assert raised.value is error
                assert raised.value.__context__ is None
            else:
                result = session.send(request, stream=stream)
                assert result is response
                assert list(result.iter_content()) == [bytes([b]) for b in b"ready"]
    original.assert_called_once_with(session, request, stream=stream)
    handler.assert_not_called()
    assert not interceptor._intercepting.get()

    # A failed preamble must not leave the next request's capture disabled.
    if not transport_error:
        with requests.Session() as session:
            session.send(request, stream=stream)
        handler.assert_called_once()


@pytest.mark.parametrize("client_module", ["httpx", "httpx2"])
@pytest.mark.parametrize("async_send", [False, True])
@pytest.mark.asyncio
async def test_snapshot_failure_preserves_lazy_stream(
    monkeypatch, client_module, async_send
):
    module = importlib.import_module(client_module)
    closed = []
    sent = []

    class SyncStream(module.SyncByteStream):
        def __iter__(self):
            yield b"data: ready\n\n"

        def close(self):
            closed.append(True)

    class AsyncStream(module.AsyncByteStream):
        async def __aiter__(self):
            yield b"data: ready\n\n"

        async def aclose(self):
            closed.append(True)

    def handle(request):
        sent.append(request)
        return module.Response(
            200,
            stream=AsyncStream() if async_send else SyncStream(),
            headers={"content-type": "text/event-stream"},
        )

    interceptor.set_handler(handler := MagicMock())
    interceptor.patch()
    monkeypatch.setattr(
        interceptor, "attach_snapshot", MagicMock(side_effect=ValueError)
    )
    request = module.Request("POST", URL)
    transport = module.MockTransport(handle)
    if async_send:
        async with module.AsyncClient(transport=transport) as client:
            response = await client.send(request, stream=True)
            assert not response.is_stream_consumed
            assert [chunk async for chunk in response.aiter_bytes()] == [
                b"data: ready\n\n"
            ]
            await response.aclose()
    else:
        with module.Client(transport=transport) as client:
            response = client.send(request, stream=True)
            assert not response.is_stream_consumed
            assert list(response.iter_bytes()) == [b"data: ready\n\n"]
            response.close()
    assert sent == [request]
    assert closed == [True]
    handler.assert_not_called()
    assert not interceptor._intercepting.get()


@pytest.mark.parametrize("kind", ["httpx", "httpx_async", "requests"])
@pytest.mark.parametrize("preamble_fails", [True, False])
@pytest.mark.asyncio
async def test_intercept_count_only_counts_armed_captures(
    monkeypatch, kind, preamble_fails
):
    import httpx

    interceptor.set_handler(MagicMock())
    interceptor.patch()
    if preamble_fails:
        monkeypatch.setattr(
            interceptor, "attach_snapshot", MagicMock(side_effect=ValueError)
        )
    before = interceptor.get_intercept_count()
    if kind == "requests":
        response = requests.Response()
        response.status_code = 200
        response._content = b"ok"
        response._content_consumed = True
        monkeypatch.setattr(
            interceptor, "_original_requests_send", MagicMock(return_value=response)
        )
        request = requests.Request("POST", URL, json={}).prepare()
        with requests.Session() as session:
            session.send(request)
    elif kind == "httpx_async":
        response = httpx.Response(200, content=b"ok")
        monkeypatch.setattr(
            interceptor, "_original_async_send", AsyncMock(return_value=response)
        )
        async with httpx.AsyncClient() as client:
            await client.send(httpx.Request("POST", URL))
    else:
        response = httpx.Response(200, content=b"ok")
        monkeypatch.setattr(
            interceptor, "_original_send", MagicMock(return_value=response)
        )
        with httpx.Client() as client:
            client.send(httpx.Request("POST", URL))
    assert interceptor.get_intercept_count() - before == (0 if preamble_fails else 1)
