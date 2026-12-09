"""``raw_request.duration_ms`` is the real elapsed time of the call.

It must be measured with a monotonic clock, cover the whole stream for a streamed
response, and be the true time-to-failure (never 0) when the call fails with no
response. The backend stores it as ``latency_ms`` for the experiment latency signal.
"""

import asyncio
import importlib.util
import itertools
import time
from types import SimpleNamespace

import pytest
import requests
from requests.adapters import BaseAdapter

from coolhand import httpx_interceptor as interceptor
from coolhand.client import CoolhandClient

LLM_URL = "https://api.openai.com/v1/chat/completions"
DELAY = 0.15
DELAY_MS = DELAY * 1000
# Generous ceiling: only guards against the duration being wildly inflated.
CEILING_MS = 5000

CLIENTS = [
    pytest.param("httpx", id="httpx"),
    pytest.param(
        "httpx2",
        id="httpx2",
        marks=pytest.mark.skipif(
            importlib.util.find_spec("httpx2") is None, reason="httpx2 not installed"
        ),
    ),
]


@pytest.fixture
def logged(reset_global_instance):
    """Interactions as the client would queue them, i.e. what goes on the wire."""
    client = CoolhandClient(auto_submit=False, silent=True)
    interceptor.unpatch()
    interceptor.set_exclude_api_patterns(None)
    interceptor.set_handler(client.log_interaction)
    assert interceptor.patch() is True
    yield client._queue
    interceptor.unpatch()
    interceptor.set_handler(None)


def assert_plausible(interaction, minimum_ms=DELAY_MS):
    assert minimum_ms <= interaction["duration_ms"] < CEILING_MS


def _sse(module, chunks, fail_after=None):
    """A streamed response whose chunks arrive ``DELAY`` apart."""

    class SyncStream(module.SyncByteStream):
        def __iter__(self):
            for index, chunk in enumerate(chunks):
                time.sleep(DELAY)
                if index == fail_after:
                    raise module.ReadError("connection reset")
                yield chunk

    class AsyncStream(module.AsyncByteStream):
        async def __aiter__(self):
            for index, chunk in enumerate(chunks):
                await asyncio.sleep(DELAY)
                if index == fail_after:
                    raise module.ReadError("connection reset")
                yield chunk

    return SyncStream(), AsyncStream()


def _stream_response(module, sync_stream, async_stream, is_async):
    return module.Response(
        200,
        stream=async_stream if is_async else sync_stream,
        headers={"content-type": "text/event-stream"},
    )


@pytest.mark.parametrize("module_name", CLIENTS)
def test_sync_transport_error_reports_the_elapsed_time(logged, module_name):
    module = __import__(module_name)

    def slow_failure(request):
        time.sleep(DELAY)
        raise module.ConnectTimeout("timed out")

    with module.Client(transport=module.MockTransport(slow_failure)) as client:
        with pytest.raises(module.ConnectTimeout):
            client.post(LLM_URL, json={})

    assert len(logged) == 1
    assert logged[0]["status_code"] == 0
    assert "timed out" in logged[0]["error"]
    assert_plausible(logged[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("module_name", CLIENTS)
async def test_async_transport_error_reports_the_elapsed_time(logged, module_name):
    module = __import__(module_name)

    async def slow_failure(request):
        await asyncio.sleep(DELAY)
        raise module.ConnectTimeout("timed out")

    async with module.AsyncClient(transport=module.MockTransport(slow_failure)) as c:
        with pytest.raises(module.ConnectTimeout):
            await c.post(LLM_URL, json={})

    assert len(logged) == 1
    assert logged[0]["status_code"] == 0
    assert_plausible(logged[0])


class _SlowFailingAdapter(BaseAdapter):
    def send(self, request, **kwargs):
        time.sleep(DELAY)
        raise requests.exceptions.ConnectionError("connection refused")

    def close(self):
        pass


def test_requests_transport_error_reports_the_elapsed_time(logged):
    session = requests.Session()
    session.mount("https://", _SlowFailingAdapter())

    with pytest.raises(requests.exceptions.ConnectionError):
        session.post(LLM_URL, json={})

    assert len(logged) == 1
    assert logged[0]["status_code"] == 0
    assert_plausible(logged[0])


@pytest.mark.parametrize("module_name", CLIENTS)
def test_sync_success_reports_the_elapsed_time(logged, module_name):
    module = __import__(module_name)

    def slow_ok(request):
        time.sleep(DELAY)
        return module.Response(200, json={"id": "x"})

    with module.Client(transport=module.MockTransport(slow_ok)) as client:
        client.post(LLM_URL, json={})

    assert len(logged) == 1
    assert_plausible(logged[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("module_name", CLIENTS)
async def test_async_success_reports_the_elapsed_time(logged, module_name):
    module = __import__(module_name)

    async def slow_ok(request):
        await asyncio.sleep(DELAY)
        return module.Response(200, json={"id": "x"})

    async with module.AsyncClient(transport=module.MockTransport(slow_ok)) as client:
        await client.post(LLM_URL, json={})

    assert len(logged) == 1
    assert_plausible(logged[0])


def test_requests_success_reports_the_elapsed_time(logged):
    class SlowOkAdapter(BaseAdapter):
        def send(self, request, **kwargs):
            time.sleep(DELAY)
            response = requests.Response()
            response.status_code = 200
            response._content = b'{"id": "x"}'
            response.headers["content-type"] = "application/json"
            response.request = request
            return response

        def close(self):
            pass

    session = requests.Session()
    session.mount("https://", SlowOkAdapter())
    session.post(LLM_URL, json={})

    assert len(logged) == 1
    assert_plausible(logged[0])


@pytest.mark.parametrize("module_name", CLIENTS)
def test_sync_stream_duration_runs_to_the_end_of_the_stream(logged, module_name):
    module = __import__(module_name)
    sync_stream, async_stream = _sse(module, [b"data: a\n\n", b"data: b\n\n"])
    transport = module.MockTransport(
        lambda request: _stream_response(module, sync_stream, async_stream, False)
    )

    with module.Client(transport=transport) as client:
        with client.stream("POST", LLM_URL, json={}) as response:
            for _ in response.iter_bytes():
                pass

    assert len(logged) == 1
    assert logged[0]["is_streaming"] is True
    assert "stream_incomplete" not in logged[0]
    # Headers arrive straight away, so only a measurement taken at the end of the
    # stream includes both chunk delays.
    assert_plausible(logged[0], minimum_ms=2 * DELAY_MS)


@pytest.mark.asyncio
@pytest.mark.parametrize("module_name", CLIENTS)
async def test_async_stream_duration_runs_to_the_end_of_the_stream(logged, module_name):
    module = __import__(module_name)
    sync_stream, async_stream = _sse(module, [b"data: a\n\n", b"data: b\n\n"])
    transport = module.MockTransport(
        lambda request: _stream_response(module, sync_stream, async_stream, True)
    )

    async with module.AsyncClient(transport=transport) as client:
        async with client.stream("POST", LLM_URL, json={}) as response:
            async for _ in response.aiter_bytes():
                pass

    assert len(logged) == 1
    assert logged[0]["is_streaming"] is True
    assert_plausible(logged[0], minimum_ms=2 * DELAY_MS)


@pytest.mark.parametrize("module_name", CLIENTS)
def test_sync_stream_failing_midway_reports_the_time_to_the_failure(
    logged, module_name
):
    module = __import__(module_name)
    sync_stream, async_stream = _sse(
        module, [b"data: a\n\n", b"data: b\n\n"], fail_after=1
    )
    transport = module.MockTransport(
        lambda request: _stream_response(module, sync_stream, async_stream, False)
    )

    with module.Client(transport=transport) as client:
        with client.stream("POST", LLM_URL, json={}) as response:
            with pytest.raises(module.ReadError):
                for _ in response.iter_bytes():
                    pass

    assert len(logged) == 1
    assert logged[0]["stream_incomplete"] is True
    assert_plausible(logged[0], minimum_ms=2 * DELAY_MS)


@pytest.mark.asyncio
@pytest.mark.parametrize("module_name", CLIENTS)
async def test_async_stream_failing_midway_reports_the_time_to_the_failure(
    logged, module_name
):
    module = __import__(module_name)
    sync_stream, async_stream = _sse(
        module, [b"data: a\n\n", b"data: b\n\n"], fail_after=1
    )
    transport = module.MockTransport(
        lambda request: _stream_response(module, sync_stream, async_stream, True)
    )

    async with module.AsyncClient(transport=transport) as client:
        async with client.stream("POST", LLM_URL, json={}) as response:
            with pytest.raises(module.ReadError):
                async for _ in response.aiter_bytes():
                    pass

    assert len(logged) == 1
    assert logged[0]["stream_incomplete"] is True
    assert_plausible(logged[0], minimum_ms=2 * DELAY_MS)


@pytest.fixture
def stepping_back_wall_clock(monkeypatch):
    """Every ``time.time()`` read in the interceptor is an hour earlier than the last,
    as after an NTP step; the other clocks are untouched."""
    wall = itertools.count(100_000, -3600)
    monkeypatch.setattr(
        interceptor,
        "time",
        SimpleNamespace(
            time=lambda: next(wall),
            perf_counter=time.perf_counter,
            monotonic=time.monotonic,
            sleep=time.sleep,
        ),
    )


@pytest.mark.parametrize("module_name", CLIENTS)
def test_duration_ignores_the_wall_clock_stepping_backwards(
    logged, module_name, stepping_back_wall_clock
):
    """An NTP step mid-call must not turn the duration negative."""
    module = __import__(module_name)

    def slow_ok(request):
        time.sleep(DELAY)
        return module.Response(200, json={"id": "x"})

    with module.Client(transport=module.MockTransport(slow_ok)) as client:
        client.post(LLM_URL, json={})

    assert len(logged) == 1
    assert_plausible(logged[0])


@pytest.mark.parametrize("module_name", CLIENTS)
def test_stream_duration_ignores_the_wall_clock_stepping_backwards(
    logged, module_name, stepping_back_wall_clock
):
    module = __import__(module_name)
    sync_stream, async_stream = _sse(module, [b"data: a\n\n", b"data: b\n\n"])
    transport = module.MockTransport(
        lambda request: _stream_response(module, sync_stream, async_stream, False)
    )

    with module.Client(transport=transport) as client:
        with client.stream("POST", LLM_URL, json={}) as response:
            for _ in response.iter_bytes():
                pass

    assert len(logged) == 1
    assert_plausible(logged[0], minimum_ms=2 * DELAY_MS)


def test_error_without_a_known_duration_omits_duration_ms(reset_global_instance):
    client = CoolhandClient(auto_submit=False, silent=True)

    client.log_interaction({"method": "POST", "url": LLM_URL}, None, "boom")

    assert "duration_ms" not in client._queue[0]


def test_error_duration_comes_from_the_request(reset_global_instance):
    client = CoolhandClient(auto_submit=False, silent=True)

    client.log_interaction(
        {"method": "POST", "url": LLM_URL, "duration": 1.234}, None, "boom"
    )

    assert client._queue[0]["duration_ms"] == 1234.0
