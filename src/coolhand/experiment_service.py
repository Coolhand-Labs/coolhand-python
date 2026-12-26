"""Access to the experiments (A/B tests) endpoints.

Wraps `GET /api/v2/experiments` (list), `GET /api/v2/experiments/{id}`,
`GET /api/v2/experiments/by_key/{key}`, `POST /api/v2/experiments` (register) and
`PATCH /api/v2/experiments/{id}` (update), all with the client's **private** API key and
raising `CoolhandAPIError` on failure, plus `experiment_status`, which works with the
ingest (public) key too and never raises.
"""

import asyncio
import copy
import logging
import os
import threading
import time
import weakref
from datetime import datetime
from typing import Any, cast, get_args

from ._read_service import (
    QueryValue,
    ReadService,
    _by_key_url,
    _encode_path_id,
    _pagination_from_headers,
    _send_json,
    _timestamp_param,
    _with_query,
)
from .types import (
    Config,
    ExperimentDetail,
    ExperimentEndStatus,
    ExperimentKind,
    ExperimentOrigin,
    ExperimentPrimaryMetric,
    ExperimentRevision,
    ExperimentStatus,
    ExperimentStatusInfo,
    ExperimentSummary,
    ListExperimentsResponse,
    RegisterExperimentArm,
    RegisterExperimentKind,
)

logger = logging.getLogger(__name__)

EXPERIMENTS_ENDPOINT = "/api/v2/experiments"

# The server answers the status read with `Cache-Control: max-age=60, private`.
_STATUS_CACHE_SECONDS = 60.0
# Long enough to spare the API a request per caller, short enough that a blip, or an
# experiment this process has just reported, isn't reported unknown for a minute.
_FAILED_STATUS_CACHE_SECONDS = 5.0
# Callers wait on the status read before an assignment, so a hung API must cost them
# seconds, not the SDK-wide 30s request timeout. This is both the per-socket-operation
# timeout and, with `request_timeout` if lower, the total wall-clock deadline of a call.
_STATUS_TIMEOUT_SECONDS = 5.0
# A fetch that outlives its caller's deadline keeps its daemon thread only until the
# fetch notices the same deadline: the body is read in small chunks against it, and each
# `recv` is capped at the time left. What can still hold a thread longer is a hung DNS
# lookup (not interruptible from Python) or a server dripping the response *headers*,
# each byte inside the socket timeout. At most one fetch runs per key, and at most this
# many in the whole process (all services together); past that, calls answer None
# without a request.
_MAX_STATUS_FETCHES = 16
_STATUSES = get_args(ExperimentStatus)

# Fetch threads running right now, across every service in the process.
_active_status_fetches = 0
_active_status_fetches_lock = threading.Lock()


def _acquire_status_fetch_slot() -> bool:
    global _active_status_fetches
    with _active_status_fetches_lock:
        if _active_status_fetches >= _MAX_STATUS_FETCHES:
            return False
        _active_status_fetches += 1
        return True


def _release_status_fetch_slot() -> None:
    global _active_status_fetches
    with _active_status_fetches_lock:
        _active_status_fetches = max(0, _active_status_fetches - 1)


class _StatusEntry:
    def __init__(self, expires_at: float) -> None:
        self.expires_at = expires_at
        self.value: ExperimentStatusInfo | None = None
        self.done = threading.Event()
        # When every caller stops waiting for this entry's fetch (monotonic).
        self.deadline_at = 0.0


# Every live service, so a fork() child can reset all of them (see below).
_live_services: "weakref.WeakSet[ExperimentService]" = weakref.WeakSet()


def _reset_status_caches_after_fork() -> None:
    """Runs in a fork() child. The child inherits each status cache, including any
    entry a parent thread was still fetching, which nothing in the child will ever
    finish, and `_status_lock` in whatever state that thread left it. Those threads do
    not exist in the child either, so its fetch-slot count starts over too."""
    global _active_status_fetches, _active_status_fetches_lock
    _active_status_fetches_lock = threading.Lock()
    _active_status_fetches = 0
    for service in list(_live_services):
        try:
            service._init_status_cache()
        except Exception:
            pass


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_status_caches_after_fork)


def _nullable_str(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _to_revision(raw: Any) -> ExperimentRevision | None:
    if (
        not isinstance(raw, dict)
        or not isinstance(raw.get("fingerprint"), str)
        or raw.get("status") not in _STATUSES
    ):
        return None
    traffic = raw.get("traffic_percent")
    return {
        "fingerprint": raw["fingerprint"],
        "status": raw["status"],
        "traffic_percent": traffic
        if isinstance(traffic, (int, float)) and not isinstance(traffic, bool)
        else None,
        "registered_at": _nullable_str(raw.get("registered_at")),
        "ended_at": _nullable_str(raw.get("ended_at")),
    }


def _to_status_info(raw: Any) -> ExperimentStatusInfo | None:
    """Project the ingest-key status body or the private-key detail body onto the
    status fields, or `None` if it is neither."""
    if (
        not isinstance(raw, dict)
        or not isinstance(raw.get("key"), str)
        or raw.get("status") not in _STATUSES
        or not isinstance(raw.get("started_at"), str)
        or not isinstance(raw.get("evaluate_at"), str)
    ):
        return None
    raw_revisions = raw.get("revisions")
    revisions: list[ExperimentRevision] = []
    for entry in raw_revisions if isinstance(raw_revisions, list) else []:
        revision = _to_revision(entry)
        if revision is None:
            return None
        revisions.append(revision)
    return {
        "key": raw["key"],
        "status": raw["status"],
        "started_at": raw["started_at"],
        "evaluate_at": raw["evaluate_at"],
        "ended_at": _nullable_str(raw.get("ended_at")),
        "revisions": revisions,
    }


class ExperimentService(ReadService):
    """Register, read and end experiments, and check whether one should still run.

    Example:
        >>> from coolhand import ExperimentService
        >>> service = ExperimentService(api_key="your-private-api-key")
        >>> running = service.list_experiments(status="running")["experiments"]
        >>> service.update_experiment(running[0]["id"], status="concluded")
    """

    _resource_label = "Experiment"

    def __init__(self, config: Config | None = None, **kwargs: Any) -> None:
        super().__init__(config, **kwargs)
        self._init_status_cache()
        _live_services.add(self)

    def _init_status_cache(self) -> None:
        self._status_cache: dict[str, _StatusEntry] = {}
        self._status_lock = threading.Lock()
        # Keys whose fetch thread is still running, so a slow fetch is never doubled.
        self._status_inflight: dict[str, threading.Thread] = {}

    def list_experiments(
        self,
        *,
        status: ExperimentStatus | None = None,
        origin: ExperimentOrigin | None = None,
        kind: ExperimentKind | None = None,
        workload_id: str | None = None,
        q: str | None = None,
        page: int | None = None,
        per: int | None = None,
    ) -> ListExperimentsResponse:
        """List the client's experiments, newest first, detected and registered alike.

        Args:
            status: "running", "concluded" or "cancelled".
            origin: "detected", "bakeoff", "api", "admin" or "squishling".
            kind: "model", "temperature", "provider", "mixed", "prompt", "bakeoff" or
                "custom".
            workload_id: Workload hashid.
            q: Case-insensitive substring of the experiment key or name. Blank is
                ignored by the server.
            page: Page number, 1-based.
            per: Page size (default 25, max 100, both enforced server-side).

        Returns:
            A dict with `experiments` and `pagination`, the latter read from the
            response headers.

        Raises:
            CoolhandAPIError: On a non-2xx response, with `status` set — `401` for a
                missing/invalid/public key, `422` for an unknown `status`, `origin` or
                `kind`. Also raised, with `status` left `None`, on a transport failure
                or a body that is not a JSON array.
        """
        filters: dict[str, QueryValue] = {
            "status": status,
            "origin": origin,
            "kind": kind,
            "workload_id": workload_id,
            "q": q,
            "page": page,
            "per": per,
        }
        url = _with_query(f"{self.config['base_url']}{EXPERIMENTS_ENDPOINT}", filters)

        body, headers = self._get_json_array(url, "Experiment list")

        experiments: list[ExperimentSummary] = body
        self._log(f"Fetched {len(experiments)} experiment(s)")
        return {
            "experiments": experiments,
            "pagination": _pagination_from_headers(headers, page, per),
        }

    def get_experiment(self, experiment_id: str) -> ExperimentDetail:
        """Get one experiment by hashid, with its last evaluation and `revisions`.

        Each arm carries `live`, its traffic so far (see `ExperimentArmLive`); the list
        does not.

        Raises:
            ValueError: If `experiment_id` is blank, not a string, or a relative path
                segment, before any request is made.
            CoolhandAPIError: On a non-2xx response, with `status` set — `404` for an
                unknown id or one belonging to another client, `401` for a
                missing/invalid/public key.
        """
        segment = _encode_path_id(experiment_id, "experiment_id", "get_experiment")
        url = f"{self.config['base_url']}{EXPERIMENTS_ENDPOINT}/{segment}"
        body, _headers = self._get_json_object(url, "Experiment")
        return cast(ExperimentDetail, body)

    def get_experiment_by_key(self, key: str) -> ExperimentDetail:
        """Get one experiment by the key it was registered with.

        Same body as `get_experiment` (each arm's `live` included) with the private
        key. With the ingest key the server returns only the status fields; use
        `experiment_status` for that.

        Raises:
            ValueError: If `key` is blank or has an empty, `.` or `..` path segment
                (`a/`, `a//b`, `a/../b`), which this route cannot address, before any
                request is made.
            CoolhandAPIError: On a non-2xx response, with `status` set — `404` for an
                unknown key, `401` for a missing/invalid key.
        """
        url = _by_key_url(
            self.config["base_url"], EXPERIMENTS_ENDPOINT, key, "get_experiment_by_key"
        )
        body, _headers = self._get_json_object(url, "Experiment")
        return cast(ExperimentDetail, body)

    def register_experiment(
        self,
        *,
        key: str,
        name: str,
        evaluate_at: datetime | str,
        arms: list[RegisterExperimentArm],
        hypothesis: str | None = None,
        kind: RegisterExperimentKind | None = None,
        primary_metric: ExperimentPrimaryMetric | None = None,
        started_at: datetime | str | None = None,
        workload_id: str | None = None,
    ) -> ExperimentDetail:
        """Register an A/B test for Coolhand to score nightly.

        Only the fields given are sent. A `datetime` (naive means UTC) is sent as
        ISO-8601 UTC; a string is passed through for the server to validate.

        Args:
            key: Letters, digits and `_.:#/?!-`, at most 255 characters, not starting
                with `auto-`.
            name: Display name.
            evaluate_at: When the test concludes.
            arms: 2-10 arms, exactly one with `role="champion"`. An arm with a
                `template_id` or `template_external_key` is scored on that template's
                traffic; one with neither on the logs you tag with it.
            hypothesis: At most 2000 characters.
            kind: Default "custom".
            primary_metric: Decides the winner. Default "correctness_pass_rate".
            started_at: When traffic starts counting. Default: now.
            workload_id: Workload hashid.

        Returns:
            The registered experiment (detail view).

        Raises:
            ValueError: If `evaluate_at` or `started_at` is neither a `datetime` nor a
                string, before any request is made.
            CoolhandAPIError: On a non-2xx response, with `status` set — `422` (body
                `{"errors": {field: [messages]}}`) for an invalid or taken key, a bad
                arm set or too many running tests, `401` for a missing/invalid/public
                key.
        """
        experiment: dict[str, Any] = {
            "key": key,
            "name": name,
            "evaluate_at": _timestamp_param(evaluate_at, "evaluate_at"),
            "arms": arms,
        }
        optional: dict[str, Any] = {
            "hypothesis": hypothesis,
            "kind": kind,
            "primary_metric": primary_metric,
            "started_at": _timestamp_param(started_at, "started_at"),
            "workload_id": workload_id,
        }
        experiment.update({k: v for k, v in optional.items() if v is not None})

        _status, body = _send_json(
            self._opener,
            f"{self.config['base_url']}{EXPERIMENTS_ENDPOINT}",
            {"experiment": experiment},
            method="POST",
            api_key=self.api_key,
            timeout=self.timeout,
            label=self._resource_label,
        )
        self._log(f"Registered experiment {key}")
        return cast(ExperimentDetail, body)

    def update_experiment(
        self,
        experiment_id: str,
        *,
        name: str | None = None,
        hypothesis: str | None = None,
        primary_metric: ExperimentPrimaryMetric | None = None,
        evaluate_at: datetime | str | None = None,
        status: ExperimentEndStatus | None = None,
    ) -> ExperimentDetail:
        """Change an experiment, or end it by setting `status`.

        Only the fields given are sent. `evaluate_at` and `primary_metric` can only
        change while the test is running.

        Args:
            experiment_id: The experiment hashid.
            name: Display name.
            hypothesis: Free text.
            primary_metric: Re-scores the test.
            evaluate_at: A `datetime` (naive means UTC) or an ISO-8601 string.
            status: "concluded" (scored one last time) or "cancelled". A concluded or
                cancelled test can't be reopened.

        Returns:
            The updated experiment (detail view).

        Raises:
            ValueError: If `experiment_id` is blank or a relative path segment, no field
                is given, or `evaluate_at` is neither a `datetime` nor a string, before
                any request.
            CoolhandAPIError: On a non-2xx response, with `status` set — `422` for
                reopening an ended test or an invalid field, `404` for an unknown id.
        """
        segment = _encode_path_id(experiment_id, "experiment_id", "update_experiment")
        fields: dict[str, Any] = {
            "name": name,
            "hypothesis": hypothesis,
            "primary_metric": primary_metric,
            "evaluate_at": _timestamp_param(evaluate_at, "evaluate_at"),
            "status": status,
        }
        changes = {k: v for k, v in fields.items() if v is not None}
        if not changes:
            raise ValueError("update_experiment needs at least one field to change")

        _status, body = _send_json(
            self._opener,
            f"{self.config['base_url']}{EXPERIMENTS_ENDPOINT}/{segment}",
            {"experiment": changes},
            method="PATCH",
            api_key=self.api_key,
            timeout=self.timeout,
            label=self._resource_label,
        )
        self._log(f"Updated experiment {experiment_id}")
        return cast(ExperimentDetail, body)

    def experiment_status(self, key: str) -> ExperimentStatusInfo | None:
        """Whether an experiment, and each of its fingerprints, should still run.

        Works with the ingest key, which reads only experiments Squishling reported, as
        well as the private key. Each answer is cached per key for 60 seconds (a 404 or
        failure for 5), and concurrent calls for one key share a request. The whole call
        has a deadline of 5 seconds (or `request_timeout`, if lower), covering DNS,
        connecting and reading however slowly the server answers: the request runs on
        a daemon thread, and a caller that reaches the deadline gets `None`. The thread
        stops itself at the same deadline (it reads the body against it), except while
        stuck in DNS or in a response-header drip; until it ends the request is not
        repeated for that key, and at most 16 run in the process.

        Returns:
            `{key, status, started_at, evaluate_at, ended_at, revisions}`, or `None` for
            an unknown key, any error or a timeout. Never raises.
        """
        try:
            deadline = min(self.timeout, _STATUS_TIMEOUT_SECONDS)
            now = time.monotonic()
            fetcher: threading.Thread | None = None
            with self._status_lock:
                cached = self._status_cache.get(key)
                owner = cached is None or cached.expires_at <= now
                if owner:
                    for cached_key, old in list(self._status_cache.items()):
                        if old.expires_at <= now:
                            del self._status_cache[cached_key]
                    entry = _StatusEntry(now + _STATUS_CACHE_SECONDS)
                    entry.deadline_at = now + deadline
                    self._status_cache[key] = entry
                    if key in self._status_inflight or not _acquire_status_fetch_slot():
                        # The previous fetch for this key (or too many in the
                        # process) is still running: answer None for the failure TTL,
                        # start nothing.
                        entry.expires_at = now + _FAILED_STATUS_CACHE_SECONDS
                        entry.done.set()
                    else:
                        fetcher = threading.Thread(
                            target=self._run_status_fetch,
                            args=(key, entry),
                            name="coolhand-experiment-status",
                            daemon=True,
                        )
                        self._status_inflight[key] = fetcher
                else:
                    entry = cast(_StatusEntry, cached)
            if fetcher is not None:
                try:
                    fetcher.start()
                except BaseException:
                    with self._status_lock:
                        self._status_inflight.pop(key, None)
                    _release_status_fetch_slot()
                    self._finish_status(entry, None, interrupted=True)
                    raise
            try:
                finished = entry.done.wait(
                    max(0.0, entry.deadline_at - time.monotonic())
                )
            except BaseException:
                # Interrupted (a worker time limit, KeyboardInterrupt) while waiting.
                # The fetch thread carries on and settles the entry: a call arriving
                # before its deadline shares it, a later one reads its cached answer.
                raise
            if not finished:
                self._expire_status(key, entry, deadline)
            return copy.deepcopy(entry.value)
        except Exception as error:
            logger.warning(
                "experiment_status(%r) failed: %s", key, type(error).__name__
            )
            return None

    def _finish_status(
        self,
        entry: _StatusEntry,
        value: ExperimentStatusInfo | None,
        interrupted: bool = False,
    ) -> bool:
        """Settle `entry` once; False if a deadline already settled it."""
        with self._status_lock:
            if entry.done.is_set():
                return False
            entry.value = value
            if interrupted:
                entry.expires_at = 0.0
            entry.done.set()
            return True

    def _expire_status(self, key: str, entry: _StatusEntry, deadline: float) -> None:
        """Give up on a fetch that overran its deadline: cache the failure briefly."""
        with self._status_lock:
            if entry.done.is_set():
                return
            entry.value = None
            entry.expires_at = min(
                entry.expires_at, time.monotonic() + _FAILED_STATUS_CACHE_SECONDS
            )
            entry.done.set()
        logger.warning("experiment_status(%r) timed out after %gs", key, deadline)

    def _run_status_fetch(self, key: str, entry: _StatusEntry) -> None:
        """The daemon thread behind an `experiment_status` entry."""
        value: ExperimentStatusInfo | None = None
        interrupted = True
        try:
            value = self._fetch_status(key, entry)
            interrupted = False
        except BaseException as error:
            logger.warning(
                "experiment_status(%r) failed: %s", key, type(error).__name__
            )
        finally:
            with self._status_lock:
                if self._status_inflight.get(key) is threading.current_thread():
                    del self._status_inflight[key]
            _release_status_fetch_slot()
            # A fetch that finishes after its deadline is discarded.
            self._finish_status(entry, value, interrupted)

    async def aexperiment_status(self, key: str) -> ExperimentStatusInfo | None:
        """Async `experiment_status`, run on a worker thread via `asyncio.to_thread`."""
        return await asyncio.to_thread(self.experiment_status, key)

    def _fetch_status(
        self, key: str, entry: _StatusEntry
    ) -> ExperimentStatusInfo | None:
        try:
            url = _by_key_url(
                self.config["base_url"], EXPERIMENTS_ENDPOINT, key, "experiment_status"
            )
            # The same deadline the callers wait to: when they give up, so does this.
            body, _headers = self._get_json_object(
                url,
                "Experiment",
                min(self.timeout, _STATUS_TIMEOUT_SECONDS),
                deadline=entry.deadline_at,
            )
            status = _to_status_info(body)
            if status is None:
                logger.warning("experiment_status(%r): unexpected response shape", key)
        except Exception as error:
            status = None
            # A 404 is the normal answer for an experiment the server doesn't know yet.
            if getattr(error, "status", None) != 404:
                logger.warning("experiment_status(%r) failed: %r", key, str(error))
        if status is None:
            entry.expires_at = min(
                entry.expires_at, time.monotonic() + _FAILED_STATUS_CACHE_SECONDS
            )
        return status
