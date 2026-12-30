"""Tests for with_context: nesting, validation, and delivery in the payload."""

import asyncio
import contextvars
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

import httpx
import pytest
import requests

from coolhand import CoolhandClient, httpx_interceptor, with_context
from coolhand.declared_context import snapshot

LLM_URL = "https://api.openai.com/v1/chat/completions"


@pytest.fixture(autouse=True)
def fresh_identity_warning():
    """The invalid-declaration warning fires once per process; reset it per test."""
    from coolhand import declared_context

    declared_context._warned_invalid_identity.clear()
    yield
    declared_context._warned_invalid_identity.clear()


class TestNesting:
    def test_no_context_snapshot_is_none(self):
        assert snapshot() is None

    def test_declares_inside_and_restores_after(self):
        with with_context(reporter="app", workload={"key": "W"}):
            assert snapshot() == {"reporter": "app", "workload": {"key": "W"}}
        assert snapshot() is None

    def test_restored_after_exception(self):
        with pytest.raises(RuntimeError):
            with with_context(workload={"key": "W"}):
                raise RuntimeError("boom")
        assert snapshot() is None

    def test_innermost_wins_per_field(self):
        with with_context(reporter="outer", workload={"key": "W"}):
            with with_context(reporter="inner"):
                assert snapshot() == {"reporter": "inner", "workload": {"key": "W"}}

    def test_workload_replaced_wholesale_never_merged(self):
        with with_context(workload={"id": "x", "name": "Old"}):
            with with_context(workload={"key": "y"}):
                assert snapshot() == {"workload": {"key": "y"}}

    def test_template_replaced_wholesale(self):
        with with_context(workload={"key": "W"}, template={"id": "t1", "name": "N"}):
            with with_context(template={"key": "t2"}):
                assert snapshot()["template"] == {"key": "t2"}

    def test_workload_without_template_clears_outer_template(self):
        with with_context(workload={"key": "A"}, template={"key": "A/t"}):
            with with_context(workload={"key": "B"}):
                assert snapshot() == {"workload": {"key": "B"}}
            assert snapshot()["template"] == {"key": "A/t"}

    def test_template_alone_inherits_outer_workload(self):
        with with_context(workload={"key": "W"}):
            with with_context(template={"key": "W/t"}):
                assert snapshot() == {
                    "workload": {"key": "W"},
                    "template": {"key": "W/t"},
                }

    def test_only_permitted_fields_forwarded(self):
        with with_context(
            workload={"key": "W", "name": "n", "description": "d", "extra": 1},
            template={"id": "t", "name": "tn", "description": "ignored"},
        ):
            declared = snapshot()
        assert declared["workload"] == {"key": "W", "name": "n", "description": "d"}
        assert declared["template"] == {"id": "t", "name": "tn"}

    def test_blank_id_counts_as_not_given(self):
        with with_context(workload={"id": "  ", "key": "W"}):
            assert snapshot()["workload"] == {"key": "W"}

    def test_snapshot_is_a_copy(self):
        with with_context(workload={"key": "W"}):
            snapshot()["workload"]["key"] = "mutated"
            assert snapshot()["workload"] == {"key": "W"}

    def test_empty_context_declares_nothing(self):
        with with_context():
            assert snapshot() is None

    def test_decorator_sync(self):
        @with_context(workload={"key": "W"})
        def run():
            return snapshot()

        assert run() == {"workload": {"key": "W"}}
        assert snapshot() is None

    @pytest.mark.asyncio
    async def test_decorator_async(self):
        @with_context(workload={"key": "W"})
        async def run():
            await asyncio.sleep(0)
            return snapshot()

        assert await run() == {"workload": {"key": "W"}}
        assert snapshot() is None

    @pytest.mark.asyncio
    async def test_propagates_into_asyncio_tasks(self):
        async def child():
            return snapshot()

        with with_context(workload={"key": "W"}):
            assert await asyncio.create_task(child()) == {"workload": {"key": "W"}}

    def test_does_not_propagate_into_plain_thread(self):

        seen = []
        with with_context(workload={"key": "W"}):
            thread = threading.Thread(target=lambda: seen.append(snapshot()))
            thread.start()
            thread.join()
        assert seen == [None]


class TestScopeReuseAndConcurrency:
    def test_scope_object_can_be_reentered_sequentially(self):
        scope = with_context(workload={"key": "W"})
        for _ in range(2):
            with scope:
                assert snapshot() == {"workload": {"key": "W"}}
            assert snapshot() is None

    def test_scope_object_can_be_nested_in_itself(self):
        scope = with_context(workload={"key": "W"})
        with scope:
            with scope:
                assert snapshot() == {"workload": {"key": "W"}}
            assert snapshot() == {"workload": {"key": "W"}}
        assert snapshot() is None

    @pytest.mark.asyncio
    async def test_one_scope_shared_by_interleaved_tasks(self):
        scope = with_context(workload={"key": "W"})
        entered, release = asyncio.Event(), asyncio.Event()

        async def holder():
            with scope:
                entered.set()
                await release.wait()
                return snapshot()

        async def quick():
            await entered.wait()
            with scope:
                seen = snapshot()
            release.set()
            return seen

        held, quick_seen = await asyncio.gather(holder(), quick())
        assert held == quick_seen == {"workload": {"key": "W"}}
        assert snapshot() is None

    @pytest.mark.asyncio
    async def test_concurrent_calls_of_one_decorated_function(self):
        @with_context(reporter="app")
        async def run(name):
            await asyncio.sleep(0)
            with with_context(workload={"key": name}):
                await asyncio.sleep(0)
                return snapshot()["workload"]["key"]

        assert await asyncio.gather(*(run(f"w{i}") for i in range(5))) == [
            f"w{i}" for i in range(5)
        ]
        assert snapshot() is None

    def test_decorated_generator_holds_context_across_iteration(self):
        @with_context(workload={"key": "W"})
        def numbers():
            for _ in range(2):
                yield snapshot()

        assert list(numbers()) == [{"workload": {"key": "W"}}] * 2
        assert snapshot() is None

    def test_decorated_generator_is_not_declared_while_suspended(self):
        @with_context(workload={"key": "W"})
        def numbers():
            yield snapshot()
            yield snapshot()

        gen = numbers()
        assert next(gen) == {"workload": {"key": "W"}}
        assert snapshot() is None  # the consumer's own calls are not attributed
        assert next(gen) == {"workload": {"key": "W"}}
        gen.close()
        assert snapshot() is None

    def test_decorated_generator_passes_through_send_and_return(self):
        @with_context(workload={"key": "W"})
        def echo():
            received = yield 1
            return received

        gen = echo()
        assert next(gen) == 1
        with pytest.raises(StopIteration) as stop:
            gen.send("hello")
        assert stop.value.value == "hello"

    @pytest.mark.asyncio
    async def test_decorated_async_generator_is_not_declared_while_suspended(self):
        @with_context(workload={"key": "W"})
        async def numbers():
            yield snapshot()
            yield snapshot()

        gen = numbers()
        assert await gen.__anext__() == {"workload": {"key": "W"}}
        assert snapshot() is None
        await gen.aclose()
        assert snapshot() is None

    def test_exit_without_matching_enter_is_harmless(self):

        scope = with_context(workload={"key": "W"})
        contextvars.copy_context().run(scope.__exit__, None, None, None)
        assert snapshot() is None

    def test_many_blocks_do_not_grow_the_context(self):

        before = len(contextvars.copy_context())
        for _ in range(200):
            with with_context(workload={"key": "W"}):
                pass

            @with_context(workload={"key": "W"})
            def decorated():
                pass

            decorated()
        assert len(contextvars.copy_context()) == before

    @pytest.mark.asyncio
    async def test_decorated_async_generator_holds_context_across_iteration(self):
        @with_context(workload={"key": "W"})
        async def numbers():
            for _ in range(2):
                await asyncio.sleep(0)
                yield snapshot()

        assert [item async for item in numbers()] == [{"workload": {"key": "W"}}] * 2
        assert snapshot() is None

    def test_copy_context_carries_declaration_into_a_pool_thread(self):

        with ThreadPoolExecutor(max_workers=1) as pool:
            with with_context(workload={"key": "W"}):
                bare = pool.submit(snapshot).result()
                copied = pool.submit(contextvars.copy_context().run, snapshot).result()
        assert bare is None
        assert copied == {"workload": {"key": "W"}}

    @pytest.mark.asyncio
    async def test_to_thread_carries_declaration(self):
        with with_context(workload={"key": "W"}):
            assert await asyncio.to_thread(snapshot) == {"workload": {"key": "W"}}

    def test_dropped_inner_template_leaves_outer_context_intact(self):
        with with_context(reporter="outer"):
            with with_context(template={"key": "t"}):
                assert snapshot() == {"reporter": "outer"}
            assert snapshot() == {"reporter": "outer"}
        assert snapshot() is None

    def test_template_with_id_and_key_needs_no_workload(self):
        with with_context(template={"id": "t1", "key": "t"}):
            assert snapshot() == {"template": {"id": "t1", "key": "t"}}


def _declared_inside(**kwargs):
    """What a block declaring `kwargs` sees, proving the body ran."""
    ran = []
    with with_context(**kwargs):
        ran.append(snapshot())
    assert len(ran) == 1
    return ran[0]


BAD_KEYS = [
    "",
    " lead",
    "trail ",
    "x" * 256,
    "a\x00b",
    "a\nb",
    "zero\u200bwidth",
    "bad\ud800surrogate",
    "/leading",
    "trailing/",
    "dou//ble",
    5,
]


class TestValidation:
    """A bad workload/template is dropped with a warning; with_context never raises."""

    @pytest.mark.parametrize("bad", ["W", ["key"], 5])
    def test_non_mapping_workload_is_dropped(self, bad):
        assert _declared_inside(workload=bad) is None

    def test_non_mapping_template_is_dropped_but_workload_kept(self):
        assert _declared_inside(workload={"key": "W"}, template="t") == {
            "workload": {"key": "W"}
        }

    @pytest.mark.parametrize("bad", [{}, {"id": ""}, {"id": "  "}, {"name": "n"}])
    def test_needs_id_or_key(self, bad, caplog):
        with caplog.at_level(logging.WARNING, logger="coolhand.declared_context"):
            assert _declared_inside(workload=bad) is None
        assert "needs an 'id' or a 'key'" in caplog.text

    def test_non_string_id(self):
        assert _declared_inside(workload={"id": 5}) is None

    @pytest.mark.parametrize("key", BAD_KEYS)
    def test_invalid_workload_keys(self, key):
        assert _declared_inside(workload={"key": key}) is None

    @pytest.mark.parametrize("key", BAD_KEYS)
    def test_invalid_template_keys(self, key):
        assert _declared_inside(workload={"key": "W"}, template={"key": key}) == {
            "workload": {"key": "W"}
        }

    @pytest.mark.parametrize(
        "key", ["Parser#call", "Parser#call/squish:L2", "a·b", "a/b/c", "x" * 255]
    )
    def test_valid_keys(self, key):
        with with_context(workload={"key": key}):
            assert snapshot()["workload"]["key"] == key

    def test_description_too_long_drops_the_workload(self):
        assert (
            _declared_inside(workload={"key": "W", "description": "d" * 1001}) is None
        )

    def test_mapping_that_raises_on_access_is_dropped(self):
        from collections.abc import Mapping

        class Hostile(Mapping):
            def __getitem__(self, key):
                raise RuntimeError("boom")

            def get(self, key, default=None):
                raise RuntimeError("boom")

            def __iter__(self):
                return iter(())

            def __len__(self):
                return 0

        assert _declared_inside(workload=Hostile()) is None

    def test_non_string_reporter_still_raises(self):
        with pytest.raises(ValueError, match="reporter"):
            with_context(reporter=5)

    def test_blank_reporter_still_raises(self):
        with pytest.raises(ValueError, match="reporter"):
            with_context(reporter=" ")

    def test_template_key_without_workload_is_dropped_on_entry(self):
        assert _declared_inside(reporter="r", template={"key": "t"}) == {
            "reporter": "r"
        }

    def test_template_id_needs_no_workload(self):
        with with_context(template={"id": "t1"}):
            assert snapshot() == {"template": {"id": "t1"}}

    def test_template_key_accepted_with_enclosing_workload(self):
        with with_context(workload={"key": "W"}):
            with with_context(template={"key": "t"}):
                assert snapshot()["template"] == {"key": "t"}

    def test_decorated_function_still_runs_on_invalid_context(self):
        ran = []

        @with_context(template={"key": "t"})
        def run():
            ran.append(snapshot())
            return "result"

        assert run() == "result"
        assert ran == [None]


class TestInvalidDeclarationsNeverRaise:
    def test_invalid_workload_only_keeps_valid_template_id(self):
        assert _declared_inside(
            workload={"key": " bad "}, template={"id": "t1", "name": "N"}
        ) == {"template": {"id": "t1", "name": "N"}}

    def test_invalid_workload_drops_dependent_template_key(self):
        assert _declared_inside(workload={"key": "//"}, template={"key": "t"}) is None

    def test_invalid_template_only_keeps_valid_workload(self):
        assert _declared_inside(
            workload={"key": "W", "name": "Name"}, template={"key": "t//x"}
        ) == {"workload": {"key": "W", "name": "Name"}}

    def test_both_invalid_declares_nothing_but_the_reporter(self):
        assert _declared_inside(
            reporter="app", workload={"key": "x" * 256}, template={"key": "t "}
        ) == {"reporter": "app"}

    def test_invalid_inner_workload_clears_outer_workload_and_template(self):
        with with_context(workload={"key": "A"}, template={"key": "A/t"}):
            with with_context(workload={"key": "bad//key"}):
                assert snapshot() is None
            assert snapshot() == {
                "workload": {"key": "A"},
                "template": {"key": "A/t"},
            }
        assert snapshot() is None

    def test_invalid_inner_workload_keeps_inner_template_id(self):
        with with_context(workload={"key": "A"}, template={"key": "A/t"}):
            with with_context(workload={"key": " "}, template={"id": "t9"}):
                assert snapshot() == {"template": {"id": "t9"}}

    def test_invalid_inner_template_clears_outer_template_keeps_workload(self):
        with with_context(workload={"key": "A"}, template={"key": "A/t"}):
            with with_context(template={"key": "bad//"}):
                assert snapshot() == {"workload": {"key": "A"}}
            assert snapshot()["template"] == {"key": "A/t"}

    def test_valid_inner_replaces_outer_as_a_whole(self):
        with with_context(workload={"key": "bad//"}):
            with with_context(workload={"key": "B"}):
                assert snapshot() == {"workload": {"key": "B"}}

    def test_invalid_outer_does_not_hide_valid_inner_template_id(self):
        with with_context(workload={"key": "bad//"}):
            with with_context(template={"id": "t1"}):
                assert snapshot() == {"template": {"id": "t1"}}

    def test_block_restores_state_after_dropped_declaration(self):
        with with_context(reporter="outer"):
            with with_context(workload={"key": "bad//"}):
                pass
            assert snapshot() == {"reporter": "outer"}
        assert snapshot() is None

    def test_exception_in_body_still_propagates(self):
        with pytest.raises(RuntimeError, match="boom"):
            with with_context(workload={"key": "bad//"}):
                raise RuntimeError("boom")
        assert snapshot() is None

    def test_decorator_forms_all_run_the_body(self):
        bad = {"workload": {"key": " bad"}, "template": {"key": "t"}}
        seen = []

        @with_context(**bad)
        def plain():
            seen.append(snapshot())
            return "plain"

        @with_context(**bad)
        async def coro():
            seen.append(snapshot())
            return "coro"

        @with_context(**bad)
        def gen():
            seen.append(snapshot())
            yield 1
            return "gen"

        @with_context(**bad)
        async def agen():
            seen.append(snapshot())
            yield 2

        async def drive():
            assert await coro() == "coro"
            assert [item async for item in agen()] == [2]

        assert plain() == "plain"
        assert list(gen()) == [1]
        asyncio.run(drive())
        assert seen == [None, None, None, None]

    def test_decorator_keeps_the_valid_declaration(self):
        @with_context(workload={"key": "W"}, template={"key": "bad//"})
        def run():
            return snapshot()

        assert run() == {"workload": {"key": "W"}}

    @pytest.mark.asyncio
    async def test_async_context_and_tasks(self):
        async def body():
            await asyncio.sleep(0)
            return snapshot()

        with with_context(workload={"key": "bad//"}, template={"id": "t1"}):
            assert await body() == {"template": {"id": "t1"}}
            assert await asyncio.create_task(body()) == {"template": {"id": "t1"}}
            assert await asyncio.to_thread(snapshot) == {"template": {"id": "t1"}}
        assert snapshot() is None

    @pytest.mark.asyncio
    async def test_async_nested_invalid_clears_outer(self):
        async def inner():
            with with_context(workload={"key": " bad"}):
                await asyncio.sleep(0)
                return snapshot()

        with with_context(workload={"key": "A"}):
            assert await inner() is None
            assert snapshot() == {"workload": {"key": "A"}}

    def test_never_raises_for_wild_input(self):
        for bad in (object(), 0, b"x", [], {"key": object()}, {"id": object()}):
            with with_context(workload=bad, template=bad):
                pass
        assert snapshot() is None


class TestInvalidDeclarationWarning:
    def _warnings(self, caplog):
        return [
            r
            for r in caplog.records
            if r.name == "coolhand.declared_context" and "ignored" in r.getMessage()
        ]

    def test_warns_once_per_process_per_kind(self, caplog):
        with caplog.at_level(logging.WARNING, logger="coolhand.declared_context"):
            for _ in range(3):
                _declared_inside(workload={"key": "bad//"})
            _declared_inside(workload={"key": " bad"}, template={"key": "t "})
            _declared_inside(workload={"key": "W"}, template={"key": "t//"})
        messages = [r.getMessage() for r in self._warnings(caplog)]
        assert len(messages) == 2
        assert messages[0].startswith("with_context: workload declaration ignored")
        assert messages[1].startswith("with_context: template declaration ignored")

    def test_orphan_template_key_warns_once_under_template(self, caplog):
        with caplog.at_level(logging.WARNING, logger="coolhand.declared_context"):
            for _ in range(3):
                _declared_inside(template={"key": "t"})
        (record,) = self._warnings(caplog)
        assert "needs a workload" in record.getMessage()

    def test_decorator_entered_repeatedly_warns_once(self, caplog):
        @with_context(workload={"key": "bad//"})
        def run():
            return 1

        with caplog.at_level(logging.WARNING, logger="coolhand.declared_context"):
            assert [run(), run(), run()] == [1, 1, 1]
        assert len(self._warnings(caplog)) == 1

    def test_warning_never_contains_the_raw_value(self, caplog):
        secret = "user-supplied-secret-value//"
        with caplog.at_level(logging.WARNING, logger="coolhand.declared_context"):
            _declared_inside(workload={"key": secret})
        assert self._warnings(caplog)
        assert "user-supplied-secret-value" not in caplog.text

    def test_valid_declarations_do_not_warn(self, caplog):
        with caplog.at_level(logging.WARNING, logger="coolhand.declared_context"):
            _declared_inside(workload={"key": "W"}, template={"key": "W/t"})
        assert not caplog.records


def _delivered_payloads(client, opener):
    """Flush, drain the worker thread, and return the JSON bodies POSTed."""
    client.flush()
    client.shutdown()
    return [json.loads(call.args[0].data) for call in opener.call_args_list]


@pytest.fixture
def client_and_opener(reset_global_instance):
    client = CoolhandClient(
        api_key="test-api-key-12345678",
        base_url="https://test.coolhandlabs.com",
        silent=True,
        auto_submit=False,
    )
    with patch("coolhand.client._opener.open") as opener:
        response = MagicMock()
        response.status = 201
        response.read.return_value = b"{}"
        response.__enter__ = MagicMock(return_value=response)
        response.__exit__ = MagicMock(return_value=False)
        opener.return_value = response
        yield client, opener, response


@pytest.fixture
def patched_httpx(client_and_opener):
    import requests

    client, _opener, _response = client_and_opener
    # The package auto-initializes on import, so the class methods are already patched;
    # reset_global_instance only clears the module flags. Put the real methods back
    # first, or patch() would record a patched method as the "original" and recurse.
    for owner, attr, original in (
        (httpx.Client, "send", httpx_interceptor._original_send),
        (httpx.AsyncClient, "send", httpx_interceptor._original_async_send),
        (requests.Session, "send", httpx_interceptor._original_requests_send),
    ):
        if original is not None:
            setattr(owner, attr, original)
    httpx_interceptor.set_handler(client.log_interaction)
    httpx_interceptor.patch()
    yield
    httpx_interceptor.unpatch()
    httpx_interceptor.set_handler(None)


def _ok(_request):
    return httpx.Response(
        200, json={"choices": []}, headers={"content-type": "application/json"}
    )


class TestPayload:
    def test_declared_is_sibling_of_raw_request(self, client_and_opener, patched_httpx):
        client, opener, _ = client_and_opener
        with with_context(
            reporter="app", workload={"key": "W"}, template={"key": "W/t"}
        ):
            httpx.Client(transport=httpx.MockTransport(_ok)).post(LLM_URL, json={})

        (payload,) = _delivered_payloads(client, opener)
        log = payload["llm_request_log"]
        assert log["declared"] == {
            "reporter": "app",
            "workload": {"key": "W"},
            "template": {"key": "W/t"},
        }
        assert "declared" not in log["raw_request"]
        assert "_declared" not in log["raw_request"]
        assert set(log) == {"raw_request", "collector", "declared"}

    def test_omitted_without_context(self, client_and_opener, patched_httpx):
        client, opener, _ = client_and_opener
        httpx.Client(transport=httpx.MockTransport(_ok)).post(LLM_URL, json={})

        (payload,) = _delivered_payloads(client, opener)
        assert set(payload["llm_request_log"]) == {"raw_request", "collector"}

    def test_snapshot_survives_batched_background_send(
        self, client_and_opener, patched_httpx
    ):
        """The context is gone by the time the worker thread delivers the log."""
        client, opener, _ = client_and_opener
        http = httpx.Client(transport=httpx.MockTransport(_ok))

        with with_context(workload={"key": "first"}):
            http.post(LLM_URL, json={})
        with with_context(workload={"key": "second"}):
            http.post(LLM_URL, json={})
        http.post(LLM_URL, json={})
        assert snapshot() is None

        payloads = _delivered_payloads(client, opener)
        assert [p["llm_request_log"].get("declared") for p in payloads] == [
            {"workload": {"key": "first"}},
            {"workload": {"key": "second"}},
            None,
        ]

    @pytest.mark.asyncio
    async def test_async_client_snapshot_survives_deferred_send(
        self, client_and_opener, patched_httpx
    ):
        client, opener, _ = client_and_opener
        async with httpx.AsyncClient(transport=httpx.MockTransport(_ok)) as http:
            with with_context(workload={"key": "W"}):
                await http.post(LLM_URL, json={})

        (payload,) = _delivered_payloads(client, opener)
        assert payload["llm_request_log"]["declared"] == {"workload": {"key": "W"}}

    def test_streamed_response_consumed_after_context_exit(
        self, client_and_opener, patched_httpx
    ):
        """The declaration belongs to the request, not to wherever it is consumed."""
        client, opener, _ = client_and_opener

        def stream(_request):
            return httpx.Response(
                200,
                content=b"data: {}\n\n",
                headers={"content-type": "text/event-stream"},
            )

        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(stream)) as http:
                with with_context(workload={"key": "W"}):
                    request = http.build_request("POST", LLM_URL, json={})
                    response = await http.send(request, stream=True)
                async for _ in response.aiter_bytes():
                    pass

        asyncio.run(run())
        (payload,) = _delivered_payloads(client, opener)
        assert payload["llm_request_log"]["declared"] == {"workload": {"key": "W"}}

    def test_requests_session_snapshot_survives_deferred_send(
        self, client_and_opener, patched_httpx
    ):

        client, opener, _ = client_and_opener
        session = requests.Session()
        canned = requests.Response()
        canned.status_code = 200
        canned.headers["content-type"] = "application/json"
        canned._content = b"{}"
        # The mounted adapter keeps the real network out of the patched send.
        adapter = MagicMock()
        adapter.send.return_value = canned
        session.mount("https://", adapter)

        with with_context(workload={"key": "W"}):
            session.post(LLM_URL, json={})

        (payload,) = _delivered_payloads(client, opener)
        assert payload["llm_request_log"]["declared"] == {"workload": {"key": "W"}}

    def test_warnings_not_read_for_logs_without_a_declaration(
        self, client_and_opener, patched_httpx
    ):
        client, opener, response = client_and_opener
        httpx.Client(transport=httpx.MockTransport(_ok)).post(LLM_URL, json={})
        _delivered_payloads(client, opener)
        response.read.assert_not_called()

    def test_thread_worker_declares_inside_its_own_context(
        self, client_and_opener, patched_httpx
    ):
        """Dramatiq-style: a worker thread enters with_context inside the task body."""

        client, opener, _ = client_and_opener
        http = httpx.Client(transport=httpx.MockTransport(_ok))

        def task():
            with with_context(workload={"key": "actor"}):
                http.post(LLM_URL, json={})

        thread = threading.Thread(target=task)
        thread.start()
        thread.join()

        (payload,) = _delivered_payloads(client, opener)
        assert payload["llm_request_log"]["declared"] == {"workload": {"key": "actor"}}

    def test_response_warnings_are_logged_not_raised(
        self, client_and_opener, patched_httpx, caplog
    ):
        client, opener, response = client_and_opener
        response.read.return_value = json.dumps(
            {"warnings": ["declared workload cap reached"]}
        ).encode()
        with with_context(workload={"key": "W"}):
            httpx.Client(transport=httpx.MockTransport(_ok)).post(LLM_URL, json={})

        with caplog.at_level(logging.WARNING, logger="coolhand.client"):
            _delivered_payloads(client, opener)
        assert "declared workload cap reached" in caplog.text

    @pytest.mark.parametrize("body", [b"", b"not json", b"[]", b'{"warnings": 5}'])
    def test_unreadable_response_body_is_ignored(
        self, client_and_opener, patched_httpx, body
    ):
        client, opener, response = client_and_opener
        response.read.return_value = body
        with with_context(workload={"key": "W"}):
            httpx.Client(transport=httpx.MockTransport(_ok)).post(LLM_URL, json={})
        assert len(_delivered_payloads(client, opener)) == 1
        response.read.assert_called_once()


class TestInvalidDeclarationOnTheWire:
    """The wrapped call still runs and is captured; only the valid part is declared."""

    def test_invalid_workload_sends_the_valid_template_id(
        self, client_and_opener, patched_httpx
    ):
        client, opener, _ = client_and_opener
        with with_context(
            reporter="app", workload={"key": "bad//key"}, template={"id": "t1"}
        ):
            response = httpx.Client(transport=httpx.MockTransport(_ok)).post(
                LLM_URL, json={}
            )
        assert response.status_code == 200

        (payload,) = _delivered_payloads(client, opener)
        assert payload["llm_request_log"]["declared"] == {
            "reporter": "app",
            "template": {"id": "t1"},
        }

    def test_invalid_template_sends_the_valid_workload(
        self, client_and_opener, patched_httpx
    ):
        client, opener, _ = client_and_opener
        with with_context(workload={"key": "W"}, template={"key": " bad"}):
            response = httpx.Client(transport=httpx.MockTransport(_ok)).post(
                LLM_URL, json={}
            )
        assert response.status_code == 200

        (payload,) = _delivered_payloads(client, opener)
        assert payload["llm_request_log"]["declared"] == {"workload": {"key": "W"}}

    def test_both_invalid_sends_the_call_undeclared(
        self, client_and_opener, patched_httpx
    ):
        client, opener, _ = client_and_opener
        with with_context(workload={"key": "x" * 300}, template={"key": "t//"}):
            response = httpx.Client(transport=httpx.MockTransport(_ok)).post(
                LLM_URL, json={}
            )
        assert response.status_code == 200

        (payload,) = _delivered_payloads(client, opener)
        assert "declared" not in payload["llm_request_log"]

    def test_invalid_inner_block_does_not_leak_the_outer_workload(
        self, client_and_opener, patched_httpx
    ):
        client, opener, _ = client_and_opener
        http = httpx.Client(transport=httpx.MockTransport(_ok))
        with with_context(workload={"key": "outer"}):
            with with_context(workload={"key": "bad//"}):
                http.post(LLM_URL, json={})
            http.post(LLM_URL, json={})

        payloads = _delivered_payloads(client, opener)
        assert [p["llm_request_log"].get("declared") for p in payloads] == [
            None,
            {"workload": {"key": "outer"}},
        ]

    def test_decorated_function_runs_and_is_captured(
        self, client_and_opener, patched_httpx
    ):
        client, opener, _ = client_and_opener
        http = httpx.Client(transport=httpx.MockTransport(_ok))

        @with_context(workload={"key": "W"}, template={"key": "bad//"})
        def call():
            return http.post(LLM_URL, json={}).status_code

        assert call() == 200
        (payload,) = _delivered_payloads(client, opener)
        assert payload["llm_request_log"]["declared"] == {"workload": {"key": "W"}}

    @pytest.mark.asyncio
    async def test_async_client_with_invalid_workload(
        self, client_and_opener, patched_httpx
    ):
        client, opener, _ = client_and_opener
        async with httpx.AsyncClient(transport=httpx.MockTransport(_ok)) as http:
            with with_context(workload={"key": "bad//"}, template={"id": "t1"}):
                response = await http.post(LLM_URL, json={})
        assert response.status_code == 200

        (payload,) = _delivered_payloads(client, opener)
        assert payload["llm_request_log"]["declared"] == {"template": {"id": "t1"}}

    def test_requests_session_with_invalid_template(
        self, client_and_opener, patched_httpx
    ):
        client, opener, _ = client_and_opener
        session = requests.Session()
        canned = requests.Response()
        canned.status_code = 200
        canned.headers["content-type"] = "application/json"
        canned._content = b"{}"
        adapter = MagicMock()
        adapter.send.return_value = canned
        session.mount("https://", adapter)

        with with_context(workload={"key": "W"}, template={"key": "t//"}):
            assert session.post(LLM_URL, json={}).status_code == 200

        (payload,) = _delivered_payloads(client, opener)
        assert payload["llm_request_log"]["declared"] == {"workload": {"key": "W"}}


TAG = {"key": "TicketTriage#call/haiku_is_enough", "arm": "challenger"}


@pytest.fixture
def fresh_experiment_warning(monkeypatch):
    from coolhand import declared_context

    monkeypatch.setattr(declared_context, "_warned_invalid_experiment", False)


class TestExperimentTag:
    def test_tag_alone_is_declared(self):
        with with_context(experiment={**TAG, "fingerprint": "3f9a1c2b4d5e"}):
            assert snapshot() == {"experiment": {**TAG, "fingerprint": "3f9a1c2b4d5e"}}

    def test_none_fingerprint_counts_as_not_given(self):
        with with_context(experiment={**TAG, "fingerprint": None}):
            assert snapshot() == {"experiment": TAG}

    def test_only_key_arm_and_fingerprint_are_forwarded(self):
        with with_context(experiment={**TAG, "extra": "x"}):
            assert snapshot() == {"experiment": TAG}

    def test_sits_beside_workload_and_template(self):
        with with_context(workload={"key": "W"}, template={"key": "W/t"}):
            with with_context(experiment=TAG):
                assert snapshot() == {
                    "workload": {"key": "W"},
                    "template": {"key": "W/t"},
                    "experiment": TAG,
                }

    def test_inner_tag_replaces_outer_as_a_whole(self):
        with with_context(experiment={**TAG, "fingerprint": "abc"}):
            with with_context(experiment={"key": "other", "arm": "champion"}):
                assert snapshot()["experiment"] == {"key": "other", "arm": "champion"}
            assert snapshot()["experiment"] == {**TAG, "fingerprint": "abc"}

    @pytest.mark.parametrize("inner", [{}, {"experiment": None}])
    def test_inner_without_tag_inherits_it_even_with_a_new_workload(self, inner):
        with with_context(workload={"key": "A"}, experiment=TAG):
            with with_context(workload={"key": "B"}, **inner):
                assert snapshot() == {"workload": {"key": "B"}, "experiment": TAG}

    def test_invalid_inner_tag_clears_the_outer_one(self, fresh_experiment_warning):
        with with_context(workload={"key": "W"}, experiment=TAG):
            with with_context(experiment={"key": "bad key", "arm": "a"}):
                assert snapshot() == {"workload": {"key": "W"}}
            assert snapshot()["experiment"] == TAG

    def test_invalid_tag_alone_declares_nothing(self, fresh_experiment_warning):
        with with_context(experiment={"key": "k"}):
            assert snapshot() is None

    @pytest.mark.parametrize(
        "bad",
        [
            "TicketTriage#call",
            {"key": "k"},
            {"arm": "a"},
            {"key": "", "arm": "a"},
            {"key": "-leading", "arm": "a"},
            {"key": "k", "arm": "has space"},
            {"key": "k", "arm": "ünïcode"},
            {"key": "k\n", "arm": "a"},
            {"key": "k" * 256, "arm": "a"},
            {"key": "k", "arm": "a" * 101},
            {"key": 1, "arm": "a"},
            {"key": "k", "arm": "a", "fingerprint": "ABC"},
            {"key": "k", "arm": "a", "fingerprint": ""},
            {"key": "k", "arm": "a", "fingerprint": "a" * 65},
            {"key": "k", "arm": "a", "fingerprint": 12},
        ],
    )
    def test_invalid_tag_is_dropped_never_raised(self, bad, fresh_experiment_warning):
        with with_context(workload={"key": "W"}, experiment=bad):
            assert snapshot() == {"workload": {"key": "W"}}

    def test_longest_valid_key_arm_and_fingerprint(self):
        tag = {"key": "K" * 255, "arm": "a" * 100, "fingerprint": "f" * 64}
        with with_context(experiment=tag):
            assert snapshot() == {"experiment": tag}

    def test_every_allowed_character(self):
        tag = {"key": "Aa0_.:#/?!-", "arm": "z9-!?"}
        with with_context(experiment=tag):
            assert snapshot() == {"experiment": tag}

    def test_warns_once_per_process(self, caplog, fresh_experiment_warning):
        with caplog.at_level(logging.WARNING, logger="coolhand.declared_context"):
            with_context(experiment={"key": "k"})
            with_context(experiment={"arm": "a"})
        assert len(caplog.records) == 1
        assert "experiment ignored" in caplog.records[0].getMessage()

    def test_sent_as_declared_experiment(self, client_and_opener, patched_httpx):
        client, opener, _ = client_and_opener
        with with_context(experiment={**TAG, "fingerprint": "abc123"}):
            httpx.Client(transport=httpx.MockTransport(_ok)).post(LLM_URL, json={})

        (payload,) = _delivered_payloads(client, opener)
        assert payload["llm_request_log"]["declared"] == {
            "experiment": {**TAG, "fingerprint": "abc123"}
        }
