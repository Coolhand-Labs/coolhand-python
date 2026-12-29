"""The experiment event service: Squishling's experiment events, batched to Coolhand.

`register`, `expose` and `ended` serialize an event and queue it on the client, whose
background worker sends queued events to `POST /api/v2/experiment_events` with the key
the SDK is configured with (the ingest key is enough). Delivery reuses the client's
dispatch queue, worker thread, byte budget, `flush()` and `atexit` shutdown; the
queueing and draining live on `CoolhandClient`, and the batching and sending here.
"""

import http.client
import json
import logging
import re
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any
from urllib.error import HTTPError, URLError
from urllib.request import OpenerDirector, Request

from ._read_service import (
    _error_body,
    _json_headers,
    _mask_key,
    _timestamp_param,
)
from .types import (
    ExperimentEndedEvent,
    ExperimentEventType,
    ExperimentExposureEvent,
    ExperimentRegisteredEvent,
)

if TYPE_CHECKING:
    from .client import CoolhandClient

logger = logging.getLogger(__name__)

EXPERIMENT_EVENTS_ENDPOINT = "/api/v2/experiment_events"

# The endpoint's per-request limits.
MAX_EVENTS_PER_BATCH = 500
MAX_REGISTRATIONS_AND_ENDINGS_PER_BATCH = 50
# Events held while Coolhand is slow or unreachable; past this, new ones are dropped.
MAX_QUEUED_EVENTS = 10_000
# The server refuses an ingest-key body over 10MB with a 413; stay a little under it.
MAX_BATCH_BYTES = 10 * 1024 * 1024 - 1024
# The server rejects any event over 128KB (131,072 bytes) by its own measure, which
# `_server_event_bytes` never exceeds.
MAX_EVENT_BYTES = 128 * 1024
# Redaction runs on the caller's thread, so its work is bounded before it starts. An
# event serialized to more than this is dropped without being scrubbed. The exact
# per-event check below runs on the redacted event, and the server measures a stripped
# or non-ASCII character by fewer bytes than the six of its `\uXXXX` escape, and
# redaction can grow a value (`k=1` becomes `k=[REDACTED]`), so this leaves room for
# both: six times the limit.
MAX_PRE_REDACTION_BYTES = 6 * MAX_EVENT_BYTES
# A string longer than this is not scanned: it is replaced whole by the client's
# `[REDACTED]` (fail closed, as for a URL-valued header value over 16 KiB).
MAX_SCRUB_STRING_CHARS = 16 * 1024
# The most string characters scanned for one event; once spent, each remaining string
# is replaced by `[REDACTED]`. An event the server could accept (128 KB) never gets
# here, because the characters of its strings are fewer than its bytes.
MAX_SCRUB_TOTAL_CHARS = MAX_EVENT_BYTES


class _ScrubBudget:
    """The scanning left for one event, and whether a bound has been hit."""

    def __init__(self) -> None:
        self.remaining = MAX_SCRUB_TOTAL_CHARS
        # Set when a string was replaced unscanned because of a bound.
        self.masked = False


class _OversizeEvent(Exception):
    """An event over the per-event limit that only a bound-masked string could fit."""


# What the server strips from every string before measuring: control characters
# other than tab, newline and carriage return.
_SERVER_STRIPPED = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_BATCH_ENVELOPE_BYTES = len('{"events":[]}')
# The fields the server validates by shape (identifiers, timestamps, numbers, flags),
# which redaction never touches. Every other top-level field is free-form, caller-
# supplied content: `name`, `hypothesis`, `unit`, `challenger` and `facts`, and any
# field a later server version adds.
_STRUCTURAL_FIELDS = frozenset(
    {
        "type",
        "experiment_key",
        "fingerprint",
        "workload",
        "window",
        "traffic_percent",
        "squawk_on_end",
        "squishling_version",
        "sent_at",
        "arm",
        "unit_bucket",
        "call_id",
        "request_ids",
        "accepted_request_id",
        "occurred_at",
        "ended_at",
        "noticed_at",
    }
)
_RETRY_DELAY_SECONDS = 1.0


@dataclass(frozen=True)
class QueuedEvent:
    encoded: str
    size: int
    # A registration or ending, which count toward the per-request cap of 50.
    capped: bool

    @property
    def label(self) -> str:
        """Names the event in a rejection warning; the server reports only its index.

        Built from `encoded` when asked, so a queued event holds nothing that
        `max_queued_bytes` doesn't count.
        """
        event = json.loads(self.encoded)
        kind = event.get("type")
        ident = (
            f"call_id {event.get('call_id')!r}"
            if kind == "experiment.exposure"
            else f"fingerprint {event.get('fingerprint')!r}"
        )
        return f"{kind} for {event.get('experiment_key')!r} ({ident})"


def _json_default(value: Any) -> str:
    if isinstance(value, datetime):
        return _timestamp_param(value, "event timestamp") or ""
    raise TypeError(f"{type(value).__name__} is not JSON serializable")


def _as_the_server_parses(value: Any) -> Any:
    """`value` as the server measures it: Rails drops `null`s from arrays when it
    parses the request, and the server strips `_SERVER_STRIPPED` from every string."""
    if isinstance(value, str):
        return _SERVER_STRIPPED.sub("", value)
    if isinstance(value, dict):
        return {
            _as_the_server_parses(k): _as_the_server_parses(v) for k, v in value.items()
        }
    if isinstance(value, list):
        return [_as_the_server_parses(v) for v in value if v is not None]
    return value


def _float_lower_bound(text: str) -> int:
    """A stand-in for the float `text` that serializes to at most as many bytes as
    any writer prints it in.

    Ruby's JSON writer can print a float shorter than Python does (`1e+15`, not
    `1000000000000000.0`), but never with fewer characters than its significant
    digits plus a minus sign; an int of that many 1s takes that many bytes.
    """
    mantissa = text.lower().partition("e")[0]
    digits = mantissa.lstrip("-").replace(".", "").strip("0")
    return int("1" * (max(len(digits), 1) + mantissa.startswith("-")))


# Only a `\b`, `\f` or `\uXXXX` escape, a `null` in a list or a float needs the walk
# in `_server_event_bytes`; a match inside a string just costs a slower measure.
_NEEDS_WALK = re.compile(r"\\[bfu]|[\[,]null|[:,\[]-?\d+[.eE]")


def _server_event_bytes(encoded: str) -> int:
    """At most the size the server measures `encoded` at, so no event it would
    accept is dropped.

    The server re-serializes the event with non-ASCII characters raw, where
    `encoded` escapes them, and Rails escapes `<`, `>` and `&`, which only makes its
    copy longer. Parsing keeps the last of two keys `json.dumps` wrote the same (`1`
    and `"1"`), as Rails does. A lone surrogate, which has no UTF-8 form, is counted
    as nothing. An event too deeply nested to walk is counted as sent: the server
    can't parse it either.
    """
    try:
        if not _NEEDS_WALK.search(encoded):
            return len(json.dumps(json.loads(encoded), separators=(",", ":")))
        event = _as_the_server_parses(
            json.loads(encoded, parse_float=_float_lower_bound)
        )
    except RecursionError:
        return len(encoded)
    measured = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
    return len(measured.encode("utf-8", errors="ignore"))


def _redact_open_ended(
    value: Any, depth: int = 0, budget: _ScrubBudget | None = None
) -> Any:
    """`value` (parsed JSON) with its credentials masked, by the client's redaction.

    A field named like a credential (`api_key`, `client_secret`, `password`, ...) has
    its value replaced by the client's `[REDACTED]`, unless that value is a number,
    boolean or `null`, so `max_tokens` and `temperature` read as sent; under a
    `headers` dict, the value of any credential-named header is replaced too. Every
    string is scrubbed as prose (`_scrub_secrets(prose=True)`): URLs lose query secrets
    and userinfo, and bearer tokens, `sk-` style keys and credential-named
    `name=value` pairs are masked, while ordinary sentences are left as written.
    Raises `ValueError` past the client's depth bound, for the caller to fail closed.

    The work is bounded: a string over `MAX_SCRUB_STRING_CHARS` is replaced by
    `[REDACTED]` unscanned, and so is each string once `budget` (`MAX_SCRUB_TOTAL_CHARS`
    characters to spend, if not given) cannot cover it.
    """
    from .client import (
        _MAX_REDACT_DEPTH,
        _REDACTED,
        _is_credential_name,
        _is_sensitive_header,
        _may_hold_secret,
        _normalize_key_name,
        _redact_known_secret_fields,
        _scrub_secrets,
    )

    budget = _ScrubBudget() if budget is None else budget

    def walk(node: Any, depth: int, in_headers: bool = False) -> Any:
        if depth > _MAX_REDACT_DEPTH:
            raise ValueError("event nested too deeply to redact")
        if isinstance(node, str):
            if len(node) > MAX_SCRUB_STRING_CHARS:
                if _may_hold_secret(node, prose=True):
                    budget.masked = True
                    return _REDACTED
                return node  # nothing in it for the scrubber to change
            if len(node) > budget.remaining:
                budget.masked = True
                return _REDACTED
            budget.remaining -= len(node)
            return _scrub_secrets(node, prose=True)
        if isinstance(node, list):
            return [walk(item, depth + 1) for item in node]
        if not isinstance(node, dict):
            return node
        out: dict[str, Any] = {}
        for key, item in node.items():
            name = _normalize_key_name(key)
            if isinstance(item, (str, list, dict)) and (
                _is_credential_name(key) or (in_headers and _is_sensitive_header(key))
            ):
                out[key] = _REDACTED
            else:
                out[key] = walk(item, depth + 1, in_headers=name == "headers")
        return out

    # The client's body redactor first (credential-named fields, MCP server headers),
    # then the walk above for the names and strings it does not cover.
    return walk(_redact_known_secret_fields(value, depth), depth)


def _redact_event(encoded: str, event: dict[str, Any]) -> str:
    """`encoded` with the free-form parts of `event` redacted; `encoded` itself if
    there is nothing free-form or nothing to redact. Raises if redaction fails."""
    if all(key in _STRUCTURAL_FIELDS for key in event):
        return encoded
    parsed = json.loads(encoded)
    changed = False
    budget = _ScrubBudget()  # shared by every field of the event
    for key, value in parsed.items():
        if key not in _STRUCTURAL_FIELDS:
            # Through a one-key dict, so the field's own name is checked too: an
            # unknown top-level `api_key` or `password` is masked like a nested one.
            redacted = _redact_open_ended({key: value}, budget=budget)[key]
            if redacted != value:
                parsed[key] = redacted
                changed = True
    if not changed:
        return encoded
    redacted = json.dumps(parsed, allow_nan=False, separators=(",", ":"))
    if (
        budget.masked
        and len(encoded) > MAX_EVENT_BYTES
        and _server_event_bytes(encoded) > MAX_EVENT_BYTES
    ):
        # A string masked for being too long to scan is not what brings an event that
        # was over the limit as sent back under it: that event is dropped, as it was
        # before redaction was bounded.
        raise _OversizeEvent
    return redacted


def serialize_event(
    expected: ExperimentEventType, event: Any, *, api_key: str = ""
) -> QueuedEvent | None:
    """Serialize `event` for the queue, or warn and return `None` if it can't be sent.

    Serialized now, so a later change to the caller's object isn't sent and one
    unserializable event can't sink the batch it would have joined. One over the
    server's per-event limit is dropped here too, rather than uploaded to be
    rejected; its warning masks `api_key`, as a rejection warning does.

    The event's free-form parts (`challenger`, `hypothesis`, `facts`, ...) are
    redacted first, with the client's redaction of captured logs, and the size is
    measured on the redacted event. If redaction fails, the event is dropped with a
    warning rather than sent unredacted. Redaction runs on the caller's thread, so it
    is bounded: an event over `MAX_PRE_REDACTION_BYTES` is dropped before any
    scrubbing, and strings over `MAX_SCRUB_STRING_CHARS` (or past
    `MAX_SCRUB_TOTAL_CHARS` for the event) are replaced by `[REDACTED]` unscanned.
    """
    actual = event.get("type") if isinstance(event, dict) else None
    if actual != expected:
        logger.warning(
            "Dropped an experiment event: expected type %r, got %r", expected, actual
        )
        return None
    try:
        encoded = json.dumps(
            event, default=_json_default, allow_nan=False, separators=(",", ":")
        )
    except (TypeError, ValueError, RecursionError) as error:
        logger.warning("Dropped a %s event: %s", expected, error)
        return None
    if len(encoded) + _BATCH_ENVELOPE_BYTES > MAX_BATCH_BYTES:
        # Redaction would only walk more bytes than the server could take.
        logger.warning(
            "Dropped a %s event: larger than the 10MB request limit", expected
        )
        return None
    if len(encoded) > MAX_PRE_REDACTION_BYTES:
        # Scrubbing this much would stall the caller's thread, and what survives
        # redaction could not be under the per-event limit below anyway.
        logger.warning(
            "Dropped a %s event: larger than the server's 128KB per-event limit",
            expected,
        )
        return None
    try:
        encoded = _redact_event(encoded, event)
    except _OversizeEvent:
        logger.warning(
            "Dropped %s: larger than the server's 128KB per-event limit",
            _mask_key(QueuedEvent(encoded, len(encoded), False).label, api_key),
        )
        return None
    except Exception as error:
        # Fail closed, as the client does for a body it cannot redact. The message is
        # the exception type only: it could quote the content.
        logger.warning(
            "Dropped a %s event: its content could not be redacted (%s)",
            expected,
            type(error).__name__,
        )
        return None
    size = len(encoded)  # ensure_ascii output, so characters == UTF-8 bytes
    queued = QueuedEvent(
        encoded=encoded, size=size, capped=expected != "experiment.exposure"
    )
    if size + _BATCH_ENVELOPE_BYTES > MAX_BATCH_BYTES:
        logger.warning(
            "Dropped a %s event: larger than the 10MB request limit", expected
        )
        return None
    # `_server_event_bytes` is never more than `size`, so only a larger event pays
    # for measuring.
    if size > MAX_EVENT_BYTES and _server_event_bytes(encoded) > MAX_EVENT_BYTES:
        logger.warning(
            "Dropped %s: larger than the server's 128KB per-event limit",
            _mask_key(queued.label, api_key),
        )
        return None
    return queued


class PendingEvents:
    """Queued events, in the order they were queued, kept in two deques.

    Registrations and endings wait apart from exposures so `take_batch()` can pass
    over the ones held back by the per-request cap without scanning them.
    """

    def __init__(self) -> None:
        self._capped: deque[tuple[int, QueuedEvent]] = deque()
        self._exposures: deque[tuple[int, QueuedEvent]] = deque()
        self._next_seq = 0

    def append(self, event: QueuedEvent) -> None:
        (self._capped if event.capped else self._exposures).append(
            (self._next_seq, event)
        )
        self._next_seq += 1

    def __len__(self) -> int:
        return len(self._capped) + len(self._exposures)

    def _next(self, take_capped: bool) -> "deque[tuple[int, QueuedEvent]] | None":
        """The deque holding the oldest event this batch may still take."""
        capped = self._capped if take_capped and self._capped else None
        if capped is None or (self._exposures and self._exposures[0] < capped[0]):
            return self._exposures or None
        return capped

    def take_batch(self) -> list[QueuedEvent]:
        """Pop the next request's events, in order.

        Registrations and endings past the per-request cap stay queued, in order, for
        the next request; the body is kept under `MAX_BATCH_BYTES`.
        """
        batch: list[QueuedEvent] = []
        size = _BATCH_ENVELOPE_BYTES
        capped = 0
        while len(batch) < MAX_EVENTS_PER_BATCH:
            source = self._next(capped < MAX_REGISTRATIONS_AND_ENDINGS_PER_BATCH)
            if source is None:
                break
            event = source[0][1]
            added = event.size + (1 if batch else 0)
            if batch and size + added > MAX_BATCH_BYTES:
                break
            source.popleft()
            size += added
            capped += event.capped
            batch.append(event)
        return batch


def _is_retryable(error: Exception) -> bool:
    if isinstance(error, HTTPError):
        return error.code == 429 or error.code >= 500
    # http.client reports a malformed header (which can quote the key) as ValueError.
    return not isinstance(error, ValueError)


def _one_line(text: str) -> str:
    """Escape line breaks so server-controlled text cannot forge extra log lines."""
    return text.replace("\r", "\\r").replace("\n", "\\n")


def _describe(error: Exception, api_key: str) -> str:
    if isinstance(error, HTTPError):
        return f"({error.code}) {_one_line(_error_body(error, api_key))}"
    if isinstance(error, URLError):
        return _one_line(_mask_key(str(error.reason), api_key))
    if isinstance(error, ValueError):
        # Type only: the message of a malformed-header ValueError embeds the key.
        return type(error).__name__
    return _one_line(_mask_key(str(error) or type(error).__name__, api_key))


_MAX_RESULTS_BYTES = 1024 * 1024


def _post(
    opener: OpenerDirector, url: str, body: bytes, api_key: str, timeout: float
) -> bytes:
    request = Request(
        url=url,
        data=body,
        headers=_json_headers(api_key),
        method="POST",
    )
    with opener.open(request, timeout=timeout) as response:
        # The reply is one small result per event; a server that sends more than this
        # is not answering the protocol. The batch was accepted, so only its results
        # are ignored.
        data: bytes = response.read(_MAX_RESULTS_BYTES + 1)
        if len(data) > _MAX_RESULTS_BYTES:
            logger.warning(
                "Experiment event response exceeded %d bytes; ignoring it",
                _MAX_RESULTS_BYTES,
            )
            return b"{}"
        return data


def send_batch(
    batch: list[QueuedEvent],
    *,
    opener: OpenerDirector,
    base_url: str,
    api_key: str,
    timeout: float,
) -> None:
    """POST one batch, retrying once on a network error, `429` or `5xx`. Never raises.

    The server dedupes exposures and endings and upserts registrations, so a resent
    batch is safe. A batch that still fails is logged as an error and dropped.
    """
    url = f"{base_url}{EXPERIMENT_EVENTS_ENDPOINT}"
    body = ('{"events":[' + ",".join(e.encoded for e in batch) + "]}").encode("utf-8")
    try:
        try:
            raw = _post(opener, url, body, api_key, timeout)
        except (OSError, http.client.HTTPException, ValueError) as error:
            if not _is_retryable(error):
                raise
            time.sleep(_RETRY_DELAY_SECONDS)
            raw = _post(opener, url, body, api_key, timeout)
    except (OSError, http.client.HTTPException, ValueError) as error:
        # Like a failed log submission, but an error: these events are gone.
        logger.error(
            "Dropped %d experiment event(s): %s", len(batch), _describe(error, api_key)
        )
        return
    try:
        _report_rejected(raw, batch, api_key)
    except Exception as error:
        logger.warning(
            "Sent %d experiment event(s) but could not read the results: %s",
            len(batch),
            type(error).__name__,
        )


def _report_rejected(raw: bytes, batch: list[QueuedEvent], api_key: str) -> None:
    results = json.loads(raw).get("results")
    for result in results if isinstance(results, list) else []:
        if not isinstance(result, dict) or result.get("status") != "rejected":
            continue
        index = result.get("index")
        if isinstance(index, int) and 0 <= index < len(batch):
            label = batch[index].label
        else:
            label = f"experiment event {index!r}"
        errors = _mask_key(json.dumps(result.get("errors")), api_key)
        logger.warning("%s was rejected: %s", _mask_key(label, api_key), errors)


class ExperimentEventService:
    """The experiment event service, reached as `Coolhand.experiments`.

    Every method queues and returns at once.

    The event's `type` must match the method, or it is dropped with a warning. Events
    go out in batches of up to 500 (at most 50 registrations and endings each) on the
    client's background worker, and pending ones are sent by `flush()` and at process
    exit. Nothing here ever raises into the caller; failures and rejected events are
    logged. Credentials in an event's free-form parts are masked before it is queued
    (see `serialize_event`).
    """

    def __init__(self, client: "CoolhandClient") -> None:
        self._client = client

    def register(self, event: ExperimentRegisteredEvent) -> None:
        """Queue an `experiment.registered` event. Never raises."""
        self._client._enqueue_experiment_event("experiment.registered", event)

    def expose(self, event: ExperimentExposureEvent) -> None:
        """Queue an `experiment.exposure` event. Never raises."""
        self._client._enqueue_experiment_event("experiment.exposure", event)

    def ended(self, event: ExperimentEndedEvent) -> None:
        """Queue an `experiment.ended` event. Never raises."""
        self._client._enqueue_experiment_event("experiment.ended", event)
