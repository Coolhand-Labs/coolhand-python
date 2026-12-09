"""JSON-RPC interceptor for github-copilot-sdk — patches JsonRpcClient."""

import asyncio
import itertools
import logging
import os
import re
import threading
import time
from collections.abc import Callable
from typing import Any

from .client import (
    _is_sensitive_body_key,
    _is_sensitive_query_param,
    _normalize_key_name,
    _sanitize_url,
)
from .declared_context import attach_snapshot
from .types import RequestData, ResponseData

logger = logging.getLogger(__name__)

COPILOT_INTERCEPTOR_PENDING_TTL_SECONDS = 300
# How long to wait for an assistant.message notification after the session.send
# RPC ack before logging the interaction as an error.  Covers cases where the
# copilot model rejects or drops the request without emitting a notification.
COPILOT_INTERCEPTOR_FALLBACK_TIMEOUT = 60.0

# JSON-RPC methods that carry a prompt.  ``send_and_wait`` in github-copilot-sdk
# sends ``session.sendAndWait`` (falling back to ``session.send`` only on older
# runtimes).  Unlike a plain ``session.send``, the RPC stays open until the whole
# agent turn finishes, so the model can emit many ``assistant.message`` events
# (a tool loop) before it returns.
_SEND_METHOD = "session.send"
_SEND_AND_WAIT_METHOD = "session.sendAndWait"

_patched = False
_original_request: Callable | None = None
_original_handle_message: Callable | None = None
_handler: Callable[[RequestData, ResponseData | None, str | None], None] | None = None

# Per-session FIFO queues keyed by sessionId.  Entries are pushed here BEFORE
# the await in patched_request so that _handle_message can correlate an
# assistant.message notification that arrives on the reader thread before the
# event loop schedules the awaiting coroutine's resumption.
_pre_pending: dict[str | None, list[dict[str, Any]]] = {}

# session.create params keyed by sessionId — provides system prompt and other
# session-level config that is not repeated in subsequent session.send calls.
# Stored as {"params": dict, "start": float} so _sweep_stale can evict them.
# Note: entries are evicted after COPILOT_INTERCEPTOR_PENDING_TTL_SECONDS (300s).
# Sessions longer than this TTL will have their system prompt absent from
# session.send bodies logged after eviction — a logging gap, not a functional bug.
#
# For cloud/remote sessions (CopilotClient(enable_remote_sessions=True)) the
# session id is server-assigned and absent from the session.create request, so
# entries are temporarily keyed by a "__pending__{n}" placeholder and re-keyed
# to the real sessionId once it's known from the session.create response.
_session_params: dict[str | None, dict[str, Any]] = {}

# Counter for temporary "__pending__{n}" keys used above; guarded by _lock.
_pending_key_counter = itertools.count()

# Model name keyed by sessionId, updated on session.model.change notifications.
# Stored as {"model": str, "start": float}; timestamp refreshes on each change.
# Same TTL caveat as _session_params applies.
_session_models: dict[str | None, dict[str, Any]] = {}

# assistant.usage payload keyed by sessionId; merged into the response body on
# assistant.message. Stored as {"data": dict, "start": float} for TTL eviction.
# Entries are consumed (popped) when the paired assistant.message arrives.
_session_usage: dict[str | None, dict[str, Any]] = {}

_lock = threading.Lock()


def _reset_after_fork() -> None:
    """A forked child gets this module's lock in whatever state another parent
    thread left it (a held lock would hang the child's first Copilot call), and
    the parent's in-flight requests, whose timers and event loop belong to the
    parent, which logs them itself."""
    global _lock
    _lock = threading.Lock()
    _pre_pending.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_after_fork)


def _promote_system_prompt(body: dict[str, Any]) -> None:
    """Surface Copilot's nested systemMessage.content as a top-level `system`
    string field, mirroring Anthropic's body.system shape so the backend's
    existing system-prompt extractor recognizes it. Mutates body in place;
    the original systemMessage field is left untouched.
    """
    system_message = body.get("systemMessage")
    if not isinstance(system_message, dict):
        return
    content = system_message.get("content")
    # Copilot's current schema only emits a plain string here; a non-string
    # content (e.g. a content-block list) is left unpromoted rather than guessed at.
    if isinstance(content, str) and content:
        body["system"] = content


# session.create params carry credentials in the *body* — a top-level gitHubToken,
# BYOK provider apiKey/bearerToken/headers, and MCP server env/headers — which are
# merged into the captured session.send body and would reach Coolhand in cleartext.
# Redaction is scoped to these fields so prompts and other payload stay verbatim.
_SESSION_SECRET_FIELDS = ("gitHubToken",)
_SESSION_CONFIG_FIELDS = ("provider", "mcpServers", "customAgents")
# Maps of credential-bearing values whose names (e.g. "Authorization") don't look
# sensitive, so every value in them is masked.
_SECRET_VALUE_MAPS = ("headers", "env", "environment")
_URL_FIELDS = ("url", "baseUrl", "serverUrl", "server_url")


_AUTH_ARG_NAMES = frozenset({"auth", "authorization", "bearer", "credentials"})
_HEADER_ARG_RE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9-]*)\s*:\s*\S")
_ENV_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_.-]*)=(.*)$", re.DOTALL)
# Flags whose next argument is a ``NAME=value`` environment assignment.
_ENV_FLAGS = frozenset({"-e", "--env", "--env-var"})
# What a flag looks like: ``--name``, ``--name=value`` or a lone ``-x``. Anything
# else starting with ``-`` (``-abc123``) is a value, not a flag.
_FLAG_RE = re.compile(r"^(--[A-Za-z][\w-]*(=|$)|-[A-Za-z]$)")


def _is_sensitive_arg_name(name: str) -> bool:
    """Whether a command-line flag or variable name (``--api-key``, ``GITHUB_TOKEN``)
    is a credential. ``--max-tokens`` and ``--tokenizer`` are not."""
    bare = name.lstrip("-")
    if not bare or _normalize_key_name(bare).endswith(("tokens", "tokenizer")):
        return False
    return (
        _is_sensitive_body_key(bare)
        or _is_sensitive_query_param(bare)
        or bare.lower() in _AUTH_ARG_NAMES
    )


def _redact_arg_value(arg: str) -> str:
    """Redact one argument that is not itself a flag: a ``Name: value`` header, a
    ``NAME=value`` assignment with a credential name, or a URL with secrets."""
    header = _HEADER_ARG_RE.match(arg)
    if header and _is_sensitive_arg_name(header.group(1)):
        return f"{header.group(1)}: [REDACTED]"
    assign = _ENV_ASSIGN_RE.match(arg)
    if assign and _is_sensitive_arg_name(assign.group(1)):
        return f"{assign.group(1)}=[REDACTED]"
    return _sanitize_url(arg) if "://" in arg else arg


def _redact_args(args: list[Any]) -> list[Any]:
    """Redact credentials in an MCP stdio server's ``args`` list.

    Handles ``--token VALUE``, ``--api-key=VALUE``, ``--header=Name: value`` and
    ``--url=https://u:p@host``, ``-e NAME=value`` / ``--env NAME=value``, bare
    ``NAME=value`` and ``Name: value`` header arguments, and URL arguments with
    userinfo or a secret query parameter. A credential-named flag redacts the
    argument after it unless that argument is itself a flag (a value that merely
    begins with ``-``, such as a base64url secret, is still redacted).
    """
    result: list[Any] = []
    redact_next = False
    env_next = False
    for arg in args:
        if not isinstance(arg, str):
            result.append(_redact_session_config(arg))
            redact_next = env_next = False
            continue
        if redact_next and not _FLAG_RE.match(arg):
            result.append("[REDACTED]")
            redact_next = False
            continue
        redact_next = False
        if env_next:
            result.append(_redact_arg_value(arg))
            env_next = False
            continue
        if _FLAG_RE.match(arg):
            name, eq, value = arg.partition("=")
            if eq:
                result.append(
                    f"{name}=[REDACTED]"
                    if _is_sensitive_arg_name(name)
                    else f"{name}={_redact_arg_value(value)}"
                )
            else:
                result.append(arg)
                if arg in _ENV_FLAGS:
                    env_next = True
                elif _is_sensitive_arg_name(arg):
                    redact_next = True
            continue
        result.append(_redact_arg_value(arg))
    return result


def _redact_session_config(value: Any) -> Any:
    """Recursively redact credentials inside a Copilot session config subtree."""
    if isinstance(value, dict):
        redacted: dict[str, Any] = {}
        for k, v in value.items():
            if k in _SECRET_VALUE_MAPS and isinstance(v, dict):
                redacted[k] = {name: "[REDACTED]" for name in v}
            elif _is_sensitive_body_key(k):
                redacted[k] = "[REDACTED]"
            elif k in _URL_FIELDS and isinstance(v, str):
                redacted[k] = _sanitize_url(v)
            elif k == "args" and isinstance(v, list):
                redacted[k] = _redact_args(v)
            else:
                redacted[k] = _redact_session_config(v)
        return redacted
    if isinstance(value, list):
        return [_redact_session_config(v) for v in value]
    return value


def _sanitize_session_body(body: dict[str, Any]) -> dict[str, Any]:
    """Redact credentials from a merged session.create/session.send body."""
    sanitized = dict(body)
    for field in _SESSION_SECRET_FIELDS:
        if field in sanitized:
            sanitized[field] = "[REDACTED]"
    for field in _SESSION_CONFIG_FIELDS:
        if field in sanitized:
            try:
                sanitized[field] = _redact_session_config(sanitized[field])
            except Exception:
                # Fail closed, like client._sanitize_body: drop the whole subtree
                # rather than risk forwarding an unredacted credential.
                sanitized[field] = "[REDACTED]"
    return sanitized


def _remove_from_pre_pending(session_id: str | None, entry: dict[str, Any]) -> bool:
    """Remove entry from _pre_pending by object identity. Returns True if removed.

    Caller must hold _lock.
    """
    queue = _pre_pending.get(session_id, [])
    for i, e in enumerate(queue):
        if e is entry:
            queue.pop(i)
            if not queue:
                _pre_pending.pop(session_id, None)
            return True
    return False


def _entry_age_origin(entry: dict[str, Any]) -> float:
    """Time an entry's staleness is measured from.

    A sendAndWait entry stays open across many model calls, so a long agent run
    must not be evicted while it is still producing messages: measure from its
    most recent message rather than from the request.
    """
    return float(entry.get("last_end", entry["start"]))


def _sweep_stale() -> None:
    """Evict stale entries from all session caches.

    Cleans _pre_pending, _session_params, _session_models, and _session_usage.
    Runs unconditionally on every _handle_message call so entries are cleaned up
    even when a session terminates without emitting another assistant.message.
    Stale pre-pending entries are logged via the handler so requests that never
    received an assistant.message notification are not silently dropped.
    """
    now = time.time()
    stale_entries: list[dict[str, Any]] = []
    with _lock:
        for sid, queue in list(_pre_pending.items()):
            while (
                queue
                and now - _entry_age_origin(queue[0])
                > COPILOT_INTERCEPTOR_PENDING_TTL_SECONDS
            ):
                stale_entries.append(queue.pop(0))
            if not queue:
                del _pre_pending[sid]

        stale_sessions = [
            k
            for k, v in _session_params.items()
            if now - v["start"] > COPILOT_INTERCEPTOR_PENDING_TTL_SECONDS
        ]
        for k in stale_sessions:
            del _session_params[k]

        stale_models = [
            k
            for k, v in _session_models.items()
            if now - v["start"] > COPILOT_INTERCEPTOR_PENDING_TTL_SECONDS
        ]
        for k in stale_models:
            del _session_models[k]

        stale_usage = [
            k
            for k, v in _session_usage.items()
            if now - v["start"] > COPILOT_INTERCEPTOR_PENDING_TTL_SECONDS
        ]
        for k in stale_usage:
            del _session_usage[k]

    for entry in stale_entries:
        # A sendAndWait entry that already produced records is not "unanswered".
        if not entry.get("logged") and not entry.get("messages"):
            entry["logged"] = True
            _log_no_response(entry)

    if stale_entries or stale_sessions or stale_models or stale_usage:
        logger.debug(
            "Copilot interceptor: evicted %d stale pre-pending,"
            " %d stale session entries, %d stale model entries, %d stale usage entries",
            len(stale_entries),
            len(stale_sessions),
            len(stale_models),
            len(stale_usage),
        )


def _log_no_response(entry: dict[str, Any]) -> None:
    """Report a pre-pending entry whose assistant.message never (yet) arrived.

    Shared by _sweep_stale and _fallback_log so the error string and
    handler-call/exception-guard aren't duplicated between the two callers.
    """
    if not _handler:
        return
    req_data = entry["req_data"]
    if "started" in entry:
        req_data = {**req_data, "duration": time.perf_counter() - entry["started"]}
    try:
        _handler(req_data, None, "no assistant.message event received")
    except Exception as e:
        logger.warning("Copilot handler error on stale entry: %s", e)


def _cancel_timer(entry: dict[str, Any]) -> None:
    """Best-effort cancellation of a pre-pending entry's fallback timer.

    Uses call_soon_threadsafe because the caller (patched_handle_message, or
    unpatch()) may run on the SDK's reader thread rather than the event-loop
    thread that owns the TimerHandle. A closed loop (RuntimeError) is treated
    as a no-op — if the fallback still fires, _fallback_log's identity/logged
    check makes it harmless.
    """
    timer = entry.get("timer")
    timer_loop = entry.get("loop")
    if timer is not None and timer_loop is not None:
        try:
            timer_loop.call_soon_threadsafe(timer.cancel)
        except RuntimeError:
            pass


def _fallback_log(session_id: str | None, entry: dict[str, Any]) -> None:
    """Scheduled by call_later after COPILOT_INTERCEPTOR_FALLBACK_TIMEOUT seconds.

    Unlike _sweep_stale, this does NOT evict the entry from _pre_pending: the
    real assistant.message may still be a legitimately slow response that
    arrives after this fires, and _handle_message must still be able to find
    and deliver it (see the "assistant.message" branch below, which cancels
    this entry's timer and pops it normally whenever it does arrive). This
    only reports the not-yet-answered request as an error; entry["logged"]
    guards against _sweep_stale reporting the same entry again later.
    """
    with _lock:
        queue = _pre_pending.get(session_id, [])
        still_pending = (
            any(e is entry for e in queue)
            and not entry.get("logged")
            and not entry.get("messages")
        )
        if still_pending:
            entry["logged"] = True
    if still_pending:
        _log_no_response(entry)


def set_handler(
    handler: Callable[[RequestData, ResponseData | None, str | None], None],
) -> None:
    """Set the handler for captured Copilot interactions."""
    global _handler
    _handler = handler


def patch() -> bool:
    """Patch JsonRpcClient to intercept github-copilot-sdk interactions."""
    global _patched, _original_request, _original_handle_message

    if _patched:
        return True

    try:
        from copilot._jsonrpc import JsonRpcClient
    except ImportError:
        try:
            from copilot.jsonrpc import JsonRpcClient  # type: ignore[no-redef]
        except ImportError:
            logger.debug("github-copilot-sdk not available")
            return False

    _original_request = JsonRpcClient.request
    _original_handle_message = JsonRpcClient._handle_message

    async def patched_request(self, method, params=None, timeout=None, **kwargs):
        if not _handler:
            return await _original_request(self, method, params, timeout, **kwargs)

        if method == "session.create":
            p_create = params or {}
            session_id = p_create.get("sessionId")
            if session_id:
                storage_key = session_id
            else:
                with _lock:
                    storage_key = f"__pending__{next(_pending_key_counter)}"
                logger.debug(
                    "Copilot interceptor: session.create has no sessionId"
                    " (cloud/remote session) — buffering under %s pending"
                    " server-assigned id",
                    storage_key,
                )
            with _lock:
                _session_params[storage_key] = {
                    "params": dict(p_create),
                    "start": time.time(),
                }

            result = await _original_request(self, method, params, timeout, **kwargs)

            resolved_session_id = session_id or (
                result.get("sessionId") if isinstance(result, dict) else None
            )
            if resolved_session_id and resolved_session_id != storage_key:
                with _lock:
                    moved_entry = _session_params.pop(storage_key, None)
                    if moved_entry is not None:
                        _session_params[resolved_session_id] = moved_entry

            if resolved_session_id and isinstance(result, dict):
                model = result.get("model") or result.get("modelId")
                if model:
                    with _lock:
                        _session_models[resolved_session_id] = {
                            "model": model,
                            "start": time.time(),
                        }
                    logger.debug(
                        "Copilot interceptor: session.create response"
                        " — model=%s session=%s",
                        model,
                        resolved_session_id,
                    )
                else:
                    logger.debug(
                        "Copilot interceptor: session.create response keys: %s",
                        list(result.keys()) if result else [],
                    )
            return result

        if method not in (_SEND_METHOD, _SEND_AND_WAIT_METHOD):
            return await _original_request(self, method, params, timeout, **kwargs)
        multi = method == _SEND_AND_WAIT_METHOD

        start = time.time()
        started = time.perf_counter()
        req_data: RequestData | None = None
        try:
            p = params or {}
            session_id = p.get("sessionId")
            with _lock:
                session_ctx = dict(
                    _session_params.get(session_id, {}).get("params", {})
                )
            body = {
                k: v
                for k, v in {**session_ctx, **dict(p)}.items()
                if k != "requestHeaders"
            }
            _promote_system_prompt(body)
            req_data = {
                "method": "POST",
                "url": "copilot://session.send",
                "headers": p.get("requestHeaders") or {},
                # requestHeaders is already carried (and masked) in "headers"; leaving
                # it in the body would ship Authorization/X-API-Key values unmasked.
                "body": _sanitize_session_body(body),
                "timestamp": start,
            }
            attach_snapshot(req_data)
        except Exception:
            logger.debug(
                "Copilot request capture preparation failed; sending uncaptured",
                exc_info=True,
            )
            # Reset: may hold a partially built dict if attach_snapshot raised.
            req_data = None
        # Bypass outside the ``except`` so a provider error is not chained to the
        # capture failure ("during handling of the above exception...").
        if req_data is None:
            return await _original_request(self, method, params, timeout, **kwargs)

        # Push to _pre_pending BEFORE the await.  The reader thread can call
        # _handle_message synchronously between resolving the send-response
        # Future and the event loop scheduling this coroutine's resumption.
        # Storing here ensures _handle_message finds the entry at that moment.
        entry: dict[str, Any] = {
            "req_data": req_data,
            "start": start,
            "started": started,
            "timer": None,
            "logged": False,
            # sendAndWait: the entry stays queued for the whole call and yields
            # one record per assistant.message (see patched_handle_message).
            "multi": multi,
            "messages": 0,
        }
        with _lock:
            queue = _pre_pending.setdefault(session_id, [])
            # A sendAndWait that returned without a single assistant.message is
            # kept briefly for a late message, but once this session starts a new
            # turn that message can no longer be told apart from this turn's: drop
            # the old entry so it cannot consume the new turn's answer.
            abandoned = [
                e
                for e in queue
                if e.get("multi") and e.get("done") and not e["messages"]
            ]
            # Whether the fallback timer already reported each one, so it is not
            # reported twice.
            unreported = [e for e in abandoned if not e.get("logged")]
            for old in abandoned:
                queue.remove(old)
                old["logged"] = True
            queue.append(entry)
        for old in abandoned:
            _cancel_timer(old)
        for old in unreported:
            _log_no_response(old)

        try:
            result = await _original_request(self, method, params, timeout, **kwargs)
        except asyncio.CancelledError:
            # A cancelled turn (user hit stop) is a BaseException, so the handler
            # below misses it. Drop its entry so it cannot sit at the head of the
            # queue and absorb every later message for this session.
            with _lock:
                _remove_from_pre_pending(session_id, entry)
            raise
        except Exception as e:
            with _lock:
                still_owned = _remove_from_pre_pending(session_id, entry)
            # A sendAndWait that already logged some model calls before failing
            # must not also log its request again as an error.
            if still_owned and not entry["messages"]:
                try:
                    _handler(
                        {**req_data, "duration": time.perf_counter() - started},
                        None,
                        str(e),
                    )
                except Exception:
                    logger.debug("Copilot handler error on error path", exc_info=True)
            raise

        # Schedule a fallback in case assistant.message never arrives (e.g. the
        # model rejected the request silently) — unless the reader thread
        # already delivered it via _handle_message while this coroutine was
        # suspended in the await above (the same pre-existing race the
        # exception branch above guards against with _remove_from_pre_pending).
        with _lock:
            if multi:
                # The turn is over.  Close the entry if it produced records;
                # otherwise leave it for the fallback, and let a late message
                # consume it like a plain session.send (see "done").
                entry["done"] = True
                if entry["messages"]:
                    _remove_from_pre_pending(session_id, entry)
            still_pending = any(e is entry for e in _pre_pending.get(session_id, []))
        if still_pending:
            # patched_request only runs as an awaited coroutine, so a running
            # loop is always present here. The loop is stashed on the entry
            # too, since _handle_message may cancel the timer from the SDK's
            # reader thread and TimerHandle.cancel() is only safe to call from
            # the loop's own thread.
            loop = asyncio.get_running_loop()
            entry["loop"] = loop
            entry["timer"] = loop.call_later(
                COPILOT_INTERCEPTOR_FALLBACK_TIMEOUT,
                _fallback_log,
                session_id,
                entry,
            )

        return result

    def patched_handle_message(self, message):
        _original_handle_message(self, message)
        if not _handler:
            return
        try:
            _sweep_stale()
        except Exception:
            logger.debug("Copilot stale sweep failed", exc_info=True)
        try:
            if (
                "method" in message
                and "id" not in message
                and message.get("method") == "session.event"
            ):
                msg_params = message.get("params", {})
                session_id = msg_params.get("sessionId")
                event = msg_params.get("event", {})
                event_type = event.get("type")
                logger.debug(
                    "Copilot interceptor: session.event type=%s session=%s",
                    event_type,
                    session_id,
                )
                if event_type == "session.model_change":
                    model = event.get("data", {}).get("newModel")
                    if model and session_id:
                        with _lock:
                            _session_models[session_id] = {
                                "model": model,
                                "start": time.time(),
                            }
                    else:
                        logger.debug(
                            "Copilot interceptor: session.model_change"
                            " missing model or sessionId — data: %s",
                            event.get("data"),
                        )
                elif event_type == "assistant.usage":
                    usage_data = event.get("data", {})
                    if session_id and usage_data:
                        with _lock:
                            _session_usage[session_id] = {
                                "data": dict(usage_data),
                                "start": time.time(),
                            }
                elif event_type == "assistant.message":
                    data = event.get("data", {})
                    end = time.time()
                    with _lock:
                        queue = _pre_pending.get(session_id, [])
                        call_start = None
                        if queue and queue[0].get("multi") and not queue[0].get("done"):
                            # sendAndWait still running: keep the entry open for
                            # the turn's next model call and log this one.
                            pending = queue[0]
                            call_start = pending.get("last_end", pending["start"])
                            pending["last_end"] = end
                            pending["messages"] += 1
                        elif queue:
                            pending = queue.pop(0)
                            if not queue:
                                del _pre_pending[session_id]
                        else:
                            pending = None
                        cached_model = _session_models.get(session_id, {}).get("model")
                        cached_usage = _session_usage.pop(session_id, {}).get(
                            "data", {}
                        )
                    if pending:
                        _cancel_timer(pending)
                        req_data = pending["req_data"]
                        if call_start is not None and pending["messages"] > 1:
                            # Later model calls of a sendAndWait turn: same
                            # request, timed from the previous message.
                            req_data = {**req_data, "timestamp": call_start}
                        duration_start = (
                            call_start if call_start is not None else pending["start"]
                        )
                        res_body: dict[str, Any] = {
                            **data,
                            **cached_usage,
                            "sessionId": session_id,
                            "model": data.get("model") or cached_model,
                        }
                        # Feedback matches on llm_provider_unique_id, and the
                        # Copilot message id is the closest thing to a provider
                        # request id, so also expose it as "id".
                        message_id = data.get("messageId")
                        if "id" not in res_body and isinstance(message_id, str):
                            res_body["id"] = message_id
                        res_data: ResponseData = {
                            "status_code": 200,
                            "headers": {},
                            "body": res_body,
                            "timestamp": end,
                            "duration": end - duration_start,
                            "is_streaming": False,
                        }
                        try:
                            _handler(req_data, res_data, None)
                        except Exception as e:
                            logger.warning("Copilot handler error: %s", e)
        except Exception as e:
            logger.warning("Copilot message intercept error: %s", e)

    JsonRpcClient.request = patched_request
    JsonRpcClient._handle_message = patched_handle_message
    _patched = True
    logger.info("github-copilot-sdk monitoring enabled")
    return True


def unpatch() -> None:
    """Restore original JsonRpcClient methods."""
    global _patched

    if not _patched:
        return

    try:
        from copilot._jsonrpc import JsonRpcClient
    except ImportError:
        try:
            from copilot.jsonrpc import JsonRpcClient  # type: ignore[no-redef]
        except ImportError:
            JsonRpcClient = None  # type: ignore[assignment]

    if JsonRpcClient is not None:
        if _original_request:
            JsonRpcClient.request = _original_request
        if _original_handle_message:
            JsonRpcClient._handle_message = _original_handle_message

    with _lock:
        for queue in _pre_pending.values():
            for entry in queue:
                _cancel_timer(entry)
        _pre_pending.clear()
        _session_params.clear()
        _session_models.clear()
        _session_usage.clear()

    _patched = False
    logger.info("github-copilot-sdk monitoring disabled")


def is_patched() -> bool:
    """Check if JsonRpcClient is patched."""
    return _patched
